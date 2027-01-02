import asyncio
import random
import re
import secrets
import statistics
import sys
import time
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Union

from fastapi import Request
from pyrogram import Client, raw
from pyrogram.errors import AuthBytesInvalid
from pyrogram.file_id import FileId
from pyrogram.session import Auth, Session

from Backend import db
from Backend.helper.bounded import BoundedDict
from Backend.helper.exceptions import FileNotFound
from Backend.helper.pyro import get_file_ids
from Backend.helper.stream_container import split_video_content_type
from Backend.logger import LOGGER
from Backend.pyrofork.bot import client_avg_mbps, client_dc_map, client_failures, multi_clients, work_loads

ACTIVE_STREAMS: Dict[str, Dict] = {}
RECENT_STREAMS = deque(maxlen=20)
STALE_STREAM_IDLE = 180
_STALE_CLEANER_STARTED = False
_MULTI_READ_AHEAD_CHUNKS = 16
# On a slow line all requests of all readers share it. After 15 s everything they had loaded was thrown away, again and
# again, and the video never went on.
ANSWER_SECONDS = 60

# Keep at most 128 MiB of recently fetched Direct chunks per process, 64 MiB on a phone. What edl.prepare read must
# still be there when the user has chosen a stream.
_RECENT_CHUNKS = BoundedDict(64 if hasattr(sys, "getandroidapilevel") else 128)
_RECENT_CHUNK_TTL = 300
_SPLIT_TYPES = BoundedDict(128)
_CONTAINER_PROBE_BYTES = 4096
_CONTAINER_PROBE_TIMEOUT = 1.0
_joining: set = set()  # keeps late joins alive until they are done


@dataclass
class _PendingPageRead:
    task: asyncio.Task[bytes | None]
    readers: int = 0


def _media_identity(file_id: FileId) -> tuple[int, int, int]:
    return file_id.dc_id, file_id.media_id, file_id.file_size


async def _persist_stream_stats(entry: dict, title_task: Optional[asyncio.Task[None]]) -> None:
    if title_task is not None:
        await asyncio.shield(title_task)
    await db.log_stream_stats(entry)


async def _cleanup_stale_streams():
    while True:
        try:
            await asyncio.sleep(30)
            now = time.time()
            stale = []
            for sid, entry in list(ACTIVE_STREAMS.items()):
                last = entry.get("last_ts") or entry.get("start_ts") or 0
                status = entry.get("status") or "active"
                total = entry.get("total_bytes") or 0
                idle = now - last
                if status != "active" or idle > STALE_STREAM_IDLE or (total == 0 and idle > 60):
                    stale.append(sid)
            for sid in stale:
                try:
                    entry = ACTIVE_STREAMS.pop(sid, None)
                    if entry:
                        entry["status"] = "stale"
                        entry["end_ts"] = now
                        RECENT_STREAMS.appendleft(entry)
                        idx = entry.get("client_index")
                        # A client can be stopped while one of its streams is being
                        # retired, and then its entry in work_loads is already gone
                        if entry.pop("load_held", False) and idx in work_loads:
                            work_loads[idx] = max(0, work_loads.get(idx, 0) - 1)
                except Exception:
                    pass
        except Exception:
            pass


def _ensure_stale_cleaner():
    global _STALE_CLEANER_STARTED
    if not _STALE_CLEANER_STARTED:
        _STALE_CLEANER_STARTED = True
        asyncio.create_task(_cleanup_stale_streams())


# Telegram file byte streamer with prefetch, multi-client parallelism, and telemetry
class ByteStreamer:
    CHUNK_SIZE = 1024 * 1024
    CLEAN_INTERVAL = 30 * 60
    _instances: Dict[int, "ByteStreamer"] = {}
    _pending_page_reads: dict[tuple, _PendingPageRead] = {}  # of all clients

    def __init__(self, client: Client, client_index: int = -1):
        self.client = client
        self.client_index = client_index
        self._file_id_cache = BoundedDict(2000)
        self._session_lock = asyncio.Lock()
        self._opening: dict = {}  # DC -> task that opens its session late
        # Of the streamer, not of a stream: a player opens a new stream for every jump
        self._answered: dict[int, tuple[float, float]] = {}  # DC -> (time of the last full piece, seconds it took)
        self._silent: dict[int, float] = {}  # DC -> time from which the silent connection may be tried again
        if client_index >= 0:
            ByteStreamer._instances[client_index] = self
        self._tasks = [
            asyncio.create_task(self._clean_cache()),
            asyncio.create_task(self._prewarm_sessions()),
        ]
        _ensure_stale_cleaner()

    # Only the background tasks end; running streams keep working
    def close(self) -> None:
        for task in (*self._tasks, *self._opening.values()):
            task.cancel()

    # A started and authorised media session for a DC, or an error
    async def _open_media_session(self, dc: int) -> Session:
        test_mode = await self.client.storage.test_mode()
        current_dc = await self.client.storage.dc_id()

        if dc != current_dc:
            auth_key = await Auth(self.client, dc, test_mode).create()
        else:
            auth_key = await self.client.storage.auth_key()

        session = Session(self.client, dc, auth_key, test_mode, is_media=True)
        session.no_updates = True
        session.timeout = 30
        session.sleep_threshold = 60

        try:
            await session.start()
            if dc == current_dc:
                return session
            for _ in range(6):
                try:
                    if getattr(self.client, "is_bot", False):
                        await session.send(
                            raw.functions.auth.ImportBotAuthorization(
                                flags=0,
                                api_id=await self.client.storage.api_id(),
                                api_hash=await self.client.storage.api_hash(),
                                bot_auth_token=self.client.bot_token,
                            )
                        )
                    else:
                        exported = await self.client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc))
                        await session.send(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))
                    return session
                except AuthBytesInvalid:
                    await asyncio.sleep(0.5)
                except OSError:
                    await asyncio.sleep(1)
                except Exception as exc:
                    LOGGER.warning(f"[MEDIA_SESSION] DC {dc} auth import error: {exc}")
                    break
            raise ConnectionError(f"Media session auth import failed for DC {dc}")
        except BaseException:
            with suppress(Exception):
                await session.stop()
            raise

    async def _prewarm_sessions(self):
        common_dcs = [1, 2, 4, 5]
        for dc in common_dcs:
            if dc in self.client.media_sessions:
                continue
            try:
                session = await self._open_media_session(dc)
                if dc in self.client.media_sessions:
                    await session.stop()
                else:
                    self.client.media_sessions[dc] = session
            except Exception:
                continue

    # Fetch (and cache) Telegram FileId properties for a message
    async def get_file_properties(self, chat_id: int, message_id: int) -> FileId:
        cache_key = (int(chat_id), int(message_id))
        if cache_key not in self._file_id_cache:
            file_id = await get_file_ids(self.client, int(chat_id), int(message_id))
            if not file_id:
                LOGGER.warning("Message %s not found in chat %s", message_id, chat_id)
                raise FileNotFound
            self._file_id_cache[cache_key] = file_id
        return self._file_id_cache[cache_key]

    async def _share_page_read(self, key: tuple, download: Callable[[], Coroutine[Any, Any, bytes | None]]) -> bytes | None:
        pending = self._pending_page_reads.get(key)
        if pending is None:
            pending = _PendingPageRead(asyncio.create_task(download()))
            self._pending_page_reads[key] = pending
        pending.readers += 1
        try:
            return await asyncio.shield(pending.task)
        finally:
            pending.readers -= 1
            if pending.readers == 0:
                self._pending_page_reads.pop(key, None)
                if not pending.task.done():
                    pending.task.cancel()
                    await asyncio.gather(pending.task, return_exceptions=True)

    async def get_split_video_type(self, file_id: FileId) -> str | None:
        key = _media_identity(file_id)
        if key in _SPLIT_TYPES:
            return _SPLIT_TYPES[key]

        async def read_header() -> bytes | None:
            try:
                session = await self._get_media_session(file_id)
                location = await self._get_location(file_id)
                response = await asyncio.wait_for(session.send(raw.functions.upload.GetFile(
                    location=location, offset=0, limit=_CONTAINER_PROBE_BYTES,
                )), timeout=_CONTAINER_PROBE_TIMEOUT)
            except Exception:
                # Stream normally if Telegram cannot answer the optional probe.
                return None
            prefix = getattr(response, "bytes", None)
            if isinstance(prefix, bytes) and prefix and len(prefix) == min(_CONTAINER_PROBE_BYTES, file_id.file_size):
                _SPLIT_TYPES[key] = split_video_content_type(prefix)
                return prefix
            return None

        await self._share_page_read(("split-type", *key), read_header)
        return _SPLIT_TYPES.get(key)

    # Build a prefetching, range-aware streaming generator for a file
    async def prefetch_stream(
        self,
        file_id: FileId,
        client_index: int,
        offset: int,
        first_part_cut: int,
        last_part_cut: int,
        part_count: int,
        chunk_size: int,
        prefetch: int,
        parallelism: int,
        stream_id: Optional[str] = None,
        meta: Optional[dict] = None,
        request: Optional[Request] = None,
        chat_id: Optional[int] = None,
        message_id: Optional[int] = None,
        extra_clients: Optional[List] = None,
        rewind_scope: Optional[str] = None,
        title_task: Optional[asyncio.Task[None]] = None,
        report_playback: bool = True,
    ):
        if not stream_id:
            stream_id = secrets.token_hex(8)

        if meta is None:
            meta = {}
        meta["source"] = "direct"
        now = time.time()
        stream_entry = {
            "stream_id": stream_id,
            "msg_id": getattr(file_id, "local_id", None) or None,
            "chat_id": getattr(file_id, "chat_id", None),
            "dc_id": file_id.dc_id,
            "client_index": client_index,
            "start_ts": now,
            "last_ts": now,
            "total_bytes": 0,
            "avg_mbps": 0.0,
            "instant_mbps": 0.0,
            "peak_mbps": 0.0,
            "recent_measurements": deque(maxlen=3),
            "status": "active",
            "part_count": part_count,
            "prefetch": prefetch,
            "meta": meta,
            "load_held": True,
        }

        queue_maxsize = max(1, prefetch)
        q: asyncio.Queue = asyncio.Queue(maxsize=queue_maxsize)
        stop_event = asyncio.Event()
        taken = 0

        media_identity = _media_identity(file_id)
        media_session = await self._get_media_session(file_id)
        location_box: List[object] = [await self._get_location(file_id)]

        async def refresh_location(loc_box, streamer) -> bool:
            if chat_id is not None and message_id is not None:
                try:
                    cache_key = (int(chat_id), int(message_id))
                    streamer._file_id_cache.pop(cache_key, None)
                    fresh = await get_file_ids(streamer.client, chat_id, message_id)
                    if fresh:
                        streamer._file_id_cache[cache_key] = fresh
                        if _media_identity(fresh) != media_identity:
                            LOGGER.warning("Telegram media changed during stream %s", stream_id)
                            return False
                        loc_box[0] = await ByteStreamer._get_location(fresh)
                except Exception as exc:
                    LOGGER.warning("Location refresh failed for chat=%s msg_id=%s: %s", chat_id, message_id, exc)
            return True

        session_pool = [(client_index, media_session, location_box, self)]

        async def join_pool(ec_idx, ec_streamer, ec_file_id):
            try:
                if _media_identity(ec_file_id) != media_identity:
                    return
                ec_session = ec_streamer.client.media_sessions.get(ec_file_id.dc_id) or await ec_streamer._late_session(ec_file_id)
                ec_loc_box = [await ByteStreamer._get_location(ec_file_id)]
                session_pool.append((ec_idx, ec_session, ec_loc_box, ec_streamer))
            except Exception as e:
                LOGGER.warning("Skipping extra client %s (session setup failed): %s", ec_idx, e)

        if extra_clients:
            for ec_idx, ec_streamer, ec_file_id in extra_clients:
                if ec_file_id.dc_id in ec_streamer.client.media_sessions:
                    await join_pool(ec_idx, ec_streamer, ec_file_id)
                else:  # opening a session takes seconds; the first byte must not wait for it
                    task = asyncio.create_task(join_pool(ec_idx, ec_streamer, ec_file_id))
                    _joining.add(task)
                    task.add_done_callback(_joining.discard)

        cache_identity = None
        if rewind_scope and chat_id is not None and message_id is not None and chunk_size in (self.CHUNK_SIZE, 512 * 1024):
            cache_identity = (rewind_scope, chat_id, message_id, chunk_size, *media_identity)

        async def fetch_chunk_with_retries(seq_idx: int, off: int) -> Tuple[int, Optional[bytes]]:
            cache_key = (*cache_identity, off) if cache_identity is not None else None
            if cache_key is not None:
                cached = _RECENT_CHUNKS.pop(cache_key, None)
                if cached and cached[0] > time.monotonic():
                    _RECENT_CHUNKS[cache_key] = cached
                    return seq_idx, cached[1]

            if cache_key is not None:
                # A download can outlive the request that started it when another
                # request for the same token and media page joins.
                return seq_idx, await self._share_page_read(
                    cache_key, lambda: download_chunk(seq_idx, off, cache_key, shared=True),
                )
            return seq_idx, await download_chunk(seq_idx, off, cache_key)

        async def ask(connection: tuple, off: int, expected: int, cache_key: tuple | None) -> bytes:
            _, c_session, c_loc_box, c_streamer = connection
            started = time.monotonic()
            location = c_loc_box[0]
            r = await asyncio.wait_for(
                c_session.send(
                    raw.functions.upload.GetFile(
                        location=location, offset=off, limit=chunk_size
                    ),
                    timeout=ANSWER_SECONDS,
                ),
                timeout=ANSWER_SECONDS,
            )
            chunk_bytes = getattr(r, "bytes", None) if r else None
            actual = len(chunk_bytes) if chunk_bytes is not None else 0

            if chunk_bytes is None or actual != expected:
                LOGGER.warning(
                    "Unexpected Telegram chunk length at offset %s: expected %s, received %s",
                    off, expected, actual,
                )
                raise OSError("Unexpected Telegram chunk length")

            if cache_key is not None and location.id == file_id.media_id:
                _RECENT_CHUNKS[cache_key] = (time.monotonic() + _RECENT_CHUNK_TTL, chunk_bytes)

            now = time.monotonic()
            c_streamer._answered[file_id.dc_id] = (now, now - started)
            c_streamer._silent.pop(file_id.dc_id, None)
            return chunk_bytes

        extra_taken = False  # only one piece of a stream at a time has more than its first request

        async def ask_until_answered(first: tuple, off: int, expected: int, cache_key: tuple | None) -> bytes:
            nonlocal extra_taken
            dc = file_id.dc_id
            connections, tasks, asked_at = [], [], []
            mine = False
            replaced = False

            def start(connection):
                if dc in connection[3]._silent:  # one piece per ANSWER_SECONDS tries it, not all at once
                    connection[3]._silent[dc] = time.monotonic() + ANSWER_SECONDS
                connections.append(connection)
                asked_at.append(time.monotonic())
                tasks.append(asyncio.create_task(ask(connection, off, expected, cache_key)))

            try:
                start(first)
                while True:
                    await asyncio.wait(
                        [t for t in tasks if not t.done()],
                        timeout=ANSWER_SECONDS / 60, return_when=asyncio.FIRST_COMPLETED,
                    )
                    for n, task in enumerate(tasks):
                        if task.done() and not task.cancelled() and task.exception() is None:
                            if n:
                                for connection, other, since in zip(connections, tasks, asked_at):
                                    c_idx, _, _, c_streamer = connection
                                    # One asked a moment ago had no time to answer
                                    if (not other.done() and c_streamer._answered.get(dc, (0, 0))[0] <= since
                                            and time.monotonic() - since >= ANSWER_SECONDS / 12):
                                        c_streamer._silent[dc] = time.monotonic() + ANSWER_SECONDS
                                        client_failures[c_idx] = client_failures.get(c_idx, 0) + 1
                                        LOGGER.warning("Connection %s does not answer, trying others first", c_idx)
                            return task.result()
                    if all(t.done() for t in tasks):
                        return tasks[0].result()  # raises what the first connection raised

                    others = [c for c in session_pool if c not in connections]
                    spare = [c for c in others if dc not in c[3]._silent]
                    # Before anyone has answered, the last one: the first ones already wait for the first pieces
                    best = max(reversed(spare), key=lambda c: c[3]._answered.get(dc, (0, 0))[0], default=None)

                    # The first request gave up while later ones still run: ask again now. When those give up too, the
                    # reader's 90 s are over.
                    if (mine and not replaced and tasks[0].done() and not tasks[0].cancelled()
                            and isinstance(tasks[0].exception(), (asyncio.TimeoutError, OSError))):
                        replaced = True
                        start(best or first)
                        continue

                    # A silent connection holds up every later piece, so a late piece is asked from another one too.
                    # Late is measured against the others: a line that is slow as a whole must not get extra requests.
                    since = asked_at[-1]
                    seconds = [a[1] for c in others if (a := c[3]._answered.get(dc)) and a[0] > since]
                    limit = max(ANSWER_SECONDS / 12, 3 * statistics.median(seconds)) if seconds else ANSWER_SECONDS / 4
                    if time.monotonic() - since < limit or len(tasks) >= 3 or (extra_taken and not mine):
                        continue
                    if best:
                        mine = extra_taken = True
                        start(best)
            finally:
                if mine:
                    extra_taken = False
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                if len(tasks) > 1:  # download_chunk sees at most the error of the first
                    for connection, result in zip(connections, results):
                        if isinstance(result, Exception):  # not CancelledError, which is a request that lost
                            LOGGER.warning("Connection %s failed on a late piece: %s", connection[0], type(result).__name__)

        async def download_chunk(seq_idx: int, off: int, cache_key: tuple | None, shared: bool = False) -> bytes | None:
            tries = 0
            flood_tries = 0
            expected = min(chunk_size, file_id.file_size - off)
            while tries < 3 and flood_tries < 5 and (shared or not stop_event.is_set()):
                now = time.monotonic()
                usable = [c for c in session_pool if c[3]._silent.get(file_id.dc_id, 0) <= now] or session_pool
                connection = usable[(seq_idx + tries) % len(usable)]
                c_idx, _, c_loc_box, c_streamer = connection
                try:
                    return await ask_until_answered(connection, off, expected, cache_key)

                except asyncio.TimeoutError:
                    tries += 1
                    client_failures[c_idx] = client_failures.get(c_idx, 0) + 1
                    await asyncio.sleep(min(0.5 * (2 ** (tries - 1)), 10.0))

                except Exception as e:
                    err_str = str(e)
                    LOGGER.warning(f"[CHUNK FETCH] seq={seq_idx} off={off} dc={file_id.dc_id} error: {e}")

                    if "FILE_REFERENCE" in err_str or "file_reference" in err_str.lower():
                        if not await refresh_location(c_loc_box, c_streamer):
                            return None

                    flood_m = re.search(r'wait of (\d+) second', err_str, re.IGNORECASE)
                    if flood_m:
                        required = float(flood_m.group(1))
                        jitter = random.uniform(0.5, 2.0)
                        wait = required + jitter
                        flood_tries += 1
                        await asyncio.sleep(wait)
                    else:
                        tries += 1
                        backoff = min(0.5 * (2 ** (tries - 1)), 10.0)
                        await asyncio.sleep(backoff)
            return None

        async def producer():
            scheduled_tasks = deque()
            next_to_schedule = 0
            max_parallel = max(1, parallelism)
            # Keep free slots fetching while a slow chunk holds up ordered delivery.
            window_size = _MULTI_READ_AHEAD_CHUNKS if max_parallel > 1 else 1

            # A player opens every part of a split film but reads on in one: load far ahead only for a reader that goes on.
            def may_schedule():
                return len(scheduled_tasks) < min(window_size, 2 + taken) and next_to_schedule < part_count

            def fill_window():
                nonlocal next_to_schedule
                in_flight = {task for task in scheduled_tasks if not task.done()}
                while len(in_flight) < max_parallel and may_schedule():
                    off = offset + next_to_schedule * chunk_size
                    task = asyncio.create_task(fetch_chunk_with_retries(next_to_schedule, off))
                    scheduled_tasks.append(task)
                    in_flight.add(task)
                    next_to_schedule += 1
                return in_flight

            try:
                in_flight = fill_window()
                while scheduled_tasks and not stop_event.is_set():
                    next_task = scheduled_tasks[0]
                    if not next_task.done() and may_schedule():
                        await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
                        if not next_task.done():
                            in_flight = fill_window()
                            continue

                    seq_idx, chunk_bytes = await next_task
                    scheduled_tasks.popleft()
                    if chunk_bytes is None:
                        stream_entry["status"] = "error"
                        break
                    in_flight = fill_window()
                    await q.put((offset + seq_idx * chunk_size, chunk_bytes))
            except Exception as e:
                stream_entry["status"] = "error"
                LOGGER.exception("Producer unexpected error for stream %s: %s", stream_id, e)
            finally:
                stop_event.set()
                for task in scheduled_tasks:
                    task.cancel()
                if scheduled_tasks:
                    await asyncio.gather(*scheduled_tasks, return_exceptions=True)

            await q.put((None, None))

        async def consumer_generator():
            nonlocal taken
            stream_entry["last_ts"] = time.time()
            if report_playback:
                ACTIVE_STREAMS[stream_id] = stream_entry
            # A client stopped between being chosen and this stream starting has no
            # entry left; counting it must not end the stream before it begins
            work_loads[client_index] = work_loads.get(client_index, 0) + 1
            producer_task = asyncio.create_task(producer())
            current_part_idx = 1
            _disconnect_check_counter = 0

            try:
                while True:
                    _disconnect_check_counter += 1
                    # Poll for client disconnect every 2 chunks so cancelled sessions free their slots faster
                    if _disconnect_check_counter % 2 == 0:
                        try:
                            if request and await request.is_disconnected():
                                stop_event.set()
                                stream_entry["status"] = "cancelled"
                                break
                        except Exception:
                            pass

                    try:
                        off_chunk = await asyncio.wait_for(q.get(), timeout=90.0)
                    except asyncio.TimeoutError:
                        LOGGER.error("Producer stall (90 s) for stream %s — aborting", stream_id)
                        stop_event.set()
                        stream_entry["status"] = "error"
                        break

                    if off_chunk is None:
                        break

                    off, chunk = off_chunk
                    taken += 1
                    if off is None and chunk is None:
                        break

                    if part_count == 1:
                        out_chunk = chunk[first_part_cut:last_part_cut]
                    elif current_part_idx == 1:
                        out_chunk = chunk[first_part_cut:]
                    elif current_part_idx == part_count:
                        out_chunk = chunk[:last_part_cut]
                    else:
                        out_chunk = chunk

                    try:
                        chunk_len = len(out_chunk)
                    except Exception:
                        chunk_len = 0

                    now_ts = time.time()
                    last_ts = stream_entry.get("last_ts") or stream_entry.get("start_ts") or now_ts
                    elapsed = now_ts - last_ts
                    if elapsed <= 0:
                        elapsed = 1e-6

                    recent = stream_entry.setdefault("recent_measurements", deque(maxlen=3))
                    recent.append((chunk_len, elapsed))

                    if len(recent) >= 2:
                        total_bytes = sum(b for b, _ in recent)
                        total_time = sum(t for _, t in recent)
                        instant_mbps = min((total_bytes / (1024 * 1024)) / max(total_time, 0.01), 1000.0)
                    else:
                        instant_mbps = 0.0

                    stream_entry["total_bytes"] = stream_entry.get("total_bytes", 0) + chunk_len
                    stream_entry["last_ts"] = now_ts

                    start_ts = stream_entry.get("start_ts") or now_ts
                    total_time = now_ts - start_ts
                    if total_time <= 0:
                        total_time = 1e-6

                    stream_entry["avg_mbps"] = (stream_entry["total_bytes"] / (1024 * 1024)) / total_time
                    stream_entry["instant_mbps"] = instant_mbps

                    if instant_mbps > stream_entry.get("peak_mbps", 0.0):
                        stream_entry["peak_mbps"] = instant_mbps

                    yield out_chunk

                    current_part_idx += 1

            except asyncio.CancelledError:
                stream_entry["status"] = "cancelled"
                raise
            except Exception as e:
                LOGGER.exception("Consumer error for stream %s: %s", stream_id, e)
                stream_entry["status"] = "error"
            finally:
                stop_event.set()
                if not producer_task.done():
                    try:
                        producer_task.cancel()
                        await asyncio.wait_for(producer_task, timeout=2.0)
                    except (Exception, asyncio.CancelledError):
                        pass

                try:
                    if report_playback:
                        end_ts = time.time()
                        total_bytes = stream_entry.get("total_bytes", 0)
                        start_ts = stream_entry.get("start_ts") or end_ts
                        duration = end_ts - start_ts if end_ts > start_ts else 0.0
                        avg_mbps = (total_bytes / (1024 * 1024)) / (duration if duration > 0 else 1e-6)

                        stream_entry.update({
                            "end_ts": end_ts,
                            "duration": duration,
                            "avg_mbps": avg_mbps,
                            "status": "finished" if stream_entry.get("status") == "active" else stream_entry.get("status", "finished"),
                            "parallelism": parallelism,
                            "chunk_size": chunk_size,
                        })

                        prev = client_avg_mbps.get(client_index, 0.0)
                        if prev == 0.0:
                            client_avg_mbps[client_index] = avg_mbps
                        else:
                            client_avg_mbps[client_index] = 0.5 * prev + 0.5 * avg_mbps

                        asyncio.create_task(_persist_stream_stats(stream_entry, title_task))

                        async def delayed_pop():
                            await asyncio.sleep(3)
                            try:
                                if stream_id in ACTIVE_STREAMS:
                                    RECENT_STREAMS.appendleft(ACTIVE_STREAMS.pop(stream_id))
                            except Exception:
                                pass

                        asyncio.create_task(delayed_pop())
                finally:
                    if stream_entry.pop("load_held", False):
                        work_loads[client_index] = max(0, work_loads.get(client_index, 0) - 1)

                stop_event.set()

        return consumer_generator()

    async def _get_media_session(self, file_id: FileId) -> Session:
        dc = file_id.dc_id
        media_session = self.client.media_sessions.get(dc)

        if media_session:
            return media_session

        async with self._session_lock:
            media_session = self.client.media_sessions.get(dc)
            if media_session:
                return media_session

            session = await self._open_media_session(dc)
            media_session = self.client.media_sessions.get(dc)
            if media_session:  # prewarm was faster
                with suppress(Exception):
                    await session.stop()
                return media_session

            self.client.media_sessions[dc] = session
            return session

    # One late opening per DC: every stream that waits shares it, and close() ends it
    async def _late_session(self, file_id: FileId) -> Session:
        dc = file_id.dc_id
        if dc not in self._opening:
            self._opening[dc] = task = asyncio.create_task(self._get_media_session(file_id))
            task.add_done_callback(lambda _: self._opening.pop(dc, None))
        return await asyncio.shield(self._opening[dc])

    @staticmethod
    async def _get_location(file_id: FileId) -> Union[
        raw.types.InputDocumentFileLocation,
    ]:
        return raw.types.InputDocumentFileLocation(
            id=file_id.media_id,
            access_hash=file_id.access_hash,
            file_reference=file_id.file_reference,
            thumb_size=file_id.thumbnail_size,
        )

    async def _clean_cache(self) -> None:
        while True:
            await asyncio.sleep(self.CLEAN_INTERVAL)
            self._file_id_cache.clear()
            LOGGER.debug("ByteStreamer: cleared file_id cache")


# Speed test helper (runs independently, on-demand per file)
TEST_CHUNK_SIZE = 100 * 1024 * 1024


# Download a fixed slice from one client and measure throughput
async def _speed_test_single_client(
    client: Client,
    client_index: int,
    chat_id: int,
    message_id: int,
    progress_callback=None,
) -> dict:
    dc_id = client_dc_map.get(client_index, "?")
    result = {
        "client_index": client_index,
        "dc_id": dc_id,
        "ping_ms": None,
        "speed_mbps": None,
        "time_taken_sec": None,
        "bytes_downloaded": 0,
        "error": None,
    }
    try:
        # A new streamer per test would leave its background tasks running
        streamer = ByteStreamer._instances.get(client_index)
        if streamer is None or streamer.client is not client:
            streamer = ByteStreamer(client, client_index)
        file_id = await streamer.get_file_properties(chat_id, message_id)

        media_session = await streamer._get_media_session(file_id)
        location = await ByteStreamer._get_location(file_id)
        ping_start = time.perf_counter()
        tiny = await media_session.send(
            raw.functions.upload.GetFile(location=location, offset=0, limit=4096)
        )
        ping_end = time.perf_counter()
        ping_ms = (ping_end - ping_start) * 1000
        result["ping_ms"] = round(ping_ms, 2)

        if not getattr(tiny, "bytes", None):
            result["error"] = "No data on ping probe"
            return result
        dl_start = time.perf_counter()
        last_progress_time = dl_start
        total_bytes = 0
        chunk_size = 512 * 1024  
        max_concurrent_chunks = 8
        queue = asyncio.Queue()
        target_offsets = list(range(0, TEST_CHUNK_SIZE, chunk_size))
        for off in target_offsets:
            queue.put_nowait(off)
        eof_reached = False
        
        async def fetch_chunk_worker():
            nonlocal total_bytes, last_progress_time, eof_reached
            while not queue.empty() and not eof_reached:
                offset = queue.get_nowait()
                fetch_size = min(chunk_size, TEST_CHUNK_SIZE - offset)
                try:
                    r = await asyncio.wait_for(
                        media_session.send(
                            raw.functions.upload.GetFile(
                                location=location, offset=offset, limit=fetch_size
                            )
                        ),
                        timeout=15.0,
                    )
                    chunk = getattr(r, "bytes", None)
                    if not chunk:
                        eof_reached = True
                        continue
                    bytes_got = len(chunk)
                    total_bytes += bytes_got
                    if bytes_got < fetch_size:
                        eof_reached = True
                    now = time.perf_counter()
                    if progress_callback and (now - last_progress_time) >= 1.0:
                        elapsed_so_far = now - dl_start
                        if elapsed_so_far > 0:
                            current_speed = (total_bytes / (1024 * 1024)) / elapsed_so_far
                            prog_res = dict(result)
                            prog_res["bytes_downloaded"] = total_bytes
                            prog_res["time_taken_sec"] = round(elapsed_so_far, 3)
                            prog_res["speed_mbps"] = round(current_speed, 3)
                            if asyncio.iscoroutinefunction(progress_callback):
                                asyncio.create_task(progress_callback(prog_res))
                            else:
                                progress_callback(prog_res)
                        last_progress_time = now

                except asyncio.TimeoutError:
                    LOGGER.debug(
                        "Speed-test chunk timeout client=%s offset=%s (skipping)",
                        client_index, offset,
                    )
                except Exception as e:
                    LOGGER.debug(
                        "Speed-test fetch error client=%s offset=%s: %s",
                        client_index, offset, e,
                    )

        # Not queue.join(): the workers leave offsets past the end of the file in the queue
        await asyncio.gather(*(fetch_chunk_worker() for _ in range(max_concurrent_chunks)))

        dl_end = time.perf_counter()
        elapsed = dl_end - dl_start
        if elapsed <= 0:
            elapsed = 1e-6

        speed_mbps = (total_bytes / (1024 * 1024)) / elapsed
        result["bytes_downloaded"] = total_bytes
        result["time_taken_sec"] = round(elapsed, 3)
        result["speed_mbps"] = round(speed_mbps, 3)

    except Exception as exc:
        result["error"] = str(exc)
        LOGGER.warning("Speed test failed for client %s (DC %s): %s", client_index, dc_id, exc)

    return result


# Run the speed test across every connected client, fastest first
async def run_speed_test(chat_id: int, message_id: int) -> List[dict]:
    if not multi_clients:
        return [{"error": "No bot clients connected"}]

    tasks = [
        _speed_test_single_client(client, idx, chat_id, message_id)
        for idx, client in multi_clients.items()
    ]

    results = await asyncio.gather(*tasks, return_exceptions=False)
    results.sort(
        key=lambda r: r.get("speed_mbps") or -1,
        reverse=True,
    )
    return list(results)
