from __future__ import annotations

import asyncio
import sys
import time
from typing import Any, Dict, List, Optional

from pyrogram.enums import ChatType
from pyrogram.errors import FloodWait, ChannelPrivate, ChatAdminRequired

from Backend.config import Telegram
from Backend.logger import LOGGER
from Backend.helper.database import library_lock
from Backend.helper.encrypt import encode_string, decode_string
from Backend.helper.metadata import metadata, extract_default_id
from Backend.helper.metadata.providers import cinemeta
from Backend.helper.metadata.common import forget_lookups
from Backend.helper.metadata.parse import quality_hint_from_media
from Backend.helper.pyro import clean_filename, finalize_media_name, get_readable_file_size, read_messages
from Backend.helper.skip_channel import is_skip_channel, route_to_skip_channel
from Backend.helper.split_files import is_supported_media
from Backend.helper.subtitles import ingest_subtitle, is_subtitle_file

SCAN_BATCH_SIZE = 200          
SCAN_MAX_EMPTY_BATCHES = 10    
SCAN_MAX_ID_CAP = 1_000_000    
SCAN_BATCH_DELAY = 0.5         
SCAN_FETCH_TRIES = 3
SCAN_RETRY_DELAY = 5
SCAN_PERSIST_EVERY = 1         
SCAN_PROBE_TEXT = "🔄"         
SCAN_PROCESS_CONCURRENCY = 24   

DBCHECK_CONCURRENCY = 5        
DBCHECK_BATCH_DELAY = 0.3      
DBCHECK_PAGE_SIZE = 100        

_STATE_COLLECTION = "scan_state"
_SCAN_DOC_ID = "scan"
# Raise this when name reading or title lookup finds more files: every channel is then read once more,
# and nothing is taken out.
READING = 1


def _now() -> float:
    return time.time()


def _fmt_elapsed(seconds: float) -> str:
    s = int(seconds)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


# How often the library file could not be written. Only login mode has one, and only then its module is loaded.
def _failed_saves() -> int:
    return getattr(sys.modules.get("Backend.helper.file_db"), "failed_saves", 0)


class ScanManager:
    def __init__(self) -> None:
        self._db = None
        self._task: Optional[asyncio.Task] = None
        self._cancel = False
        self._busy: set = set()  # messages whose title could not be looked up in this batch
        self._lock = asyncio.Lock()
        self._persist_lock = asyncio.Lock()
        self._scan_new_lock = asyncio.Lock()
        self._process_sem = asyncio.Semaphore(SCAN_PROCESS_CONCURRENCY)
        self.state: Dict[str, Any] = self._blank_state()

    # State helpers
    @staticmethod
    def _blank_state() -> Dict[str, Any]:
        return {
            "status": "idle",            
            "mode": "scan",              
            "selected_channels": [],     
            "pending": [],               
            "current_channel": None,
            "current_channel_name": "",
            "current_id": 0,             
            "current_target_id": 0,      
            "range_start": None,
            "range_end": None,
            "cursors": {},               
            "reading": READING,
            "channel_progress": {},
            "parallel_clients": 1,
            "counters": {
                "total_found": 0,
                "processed": 0,
                "indexed": 0,
                "skipped_dup": 0,
                "skipped_existing": 0,
                "skipped_meta": 0,
                "skipped_nonvid": 0,
                "subtitles_added": 0,
                "subtitles_skipped": 0,
                "errors": 0,
            },
            "started_at": 0.0,
            "updated_at": 0.0,
            "finished_at": 0.0,
            "error": None,
        }

    @staticmethod
    def _blank_counters() -> Dict[str, int]:
        return {
            "total_found": 0,
            "processed": 0,
            "indexed": 0,
            "skipped_dup": 0,
            "skipped_existing": 0,
            "skipped_meta": 0,
            "skipped_nonvid": 0,
            "subtitles_added": 0,
            "subtitles_skipped": 0,
            "errors": 0,
        }

    def bind_db(self, db) -> None:
        self._db = db

    async def load(self, db) -> None:
        self._db = db
        try:
            doc = await db.dbs["tracking"][_STATE_COLLECTION].find_one({"_id": _SCAN_DOC_ID})
        except Exception as e:
            LOGGER.error(f"[ScanManager] load failed: {e}")
            doc = None

        if doc:
            doc.pop("_id", None)
            merged = self._blank_state()
            merged.update(doc)
            merged["counters"] = {**self._blank_counters(), **(merged.get("counters") or {})}
            merged["cursors"] = {str(k): int(v) for k, v in (merged.get("cursors") or {}).items()}
            if merged["status"] == "running":
                merged["status"] = "paused"
            if doc.get("reading") != READING:
                merged["cursors"] = {}
                merged["reading"] = READING
            self.state = merged
            if self.state["status"] == "paused":
                LOGGER.info("[ScanManager] Found an interrupted scan — marked as paused (resumable).")
            await self._persist()
        else:
            self.state = self._blank_state()

    async def _persist(self) -> None:
        if self._db is None:
            return
        async with self._persist_lock:
            self.state["updated_at"] = _now()
            try:
                doc = dict(self.state)
                doc["_id"] = _SCAN_DOC_ID
                await self._db.dbs["tracking"][_STATE_COLLECTION].update_one(
                    {"_id": _SCAN_DOC_ID}, {"$set": doc}, upsert=True
                )
            except Exception as e:
                LOGGER.error(f"[ScanManager] persist failed: {e}")

    def get_status(self) -> Dict[str, Any]:
        s = self.state
        elapsed = 0.0
        if s["started_at"]:
            end = s["finished_at"] or _now()
            elapsed = max(0.0, end - s["started_at"])

        target = int(s.get("current_target_id", 0) or 0)
        cur = int(s.get("current_id", 0) or 0)
        progress = max(0, min(100, round(cur / target * 100))) if target > 0 else 0

        return {
            "status": s["status"],
            "mode": s["mode"],
            "is_running": s["status"] == "running",
            "resumable": s["status"] in ("paused", "cancelled") and bool(s["pending"]),
            "selected_channels": list(s["selected_channels"]),
            "pending": list(s["pending"]),
            "current_channel": s["current_channel"],
            "current_channel_name": s["current_channel_name"],
            "current_id": cur,
            "current_target_id": target,
            "progress": progress,
            "has_progress": target > 0,
            "counters": dict(s["counters"]),
            "elapsed": _fmt_elapsed(elapsed),
            "elapsed_seconds": int(elapsed),
            "error": s["error"],
            "channel_progress": dict(s.get("channel_progress") or {}),
            "parallel_clients": int(s.get("parallel_clients", 1) or 1),
            "added": getattr(self._db, "added", 0),
        }

    async def _stream_id_exists(self, channel: int, msg_id: int) -> bool:
        db = self._db
        try:
            stream_hash = await encode_string({"chat_id": channel, "msg_id": msg_id})
        except Exception:
            stream_hash = None
        part_match = {"$elemMatch": {"chat_id": channel, "msg_id": msg_id}}
        for i in range(1, db.current_db_index + 1):
            storage = db.dbs.get(f"storage_{i}")
            if storage is None:
                continue
            if stream_hash:
                if await storage["movie"].find_one({"telegram.id": stream_hash}):
                    return True
                if await storage["tv"].find_one({"seasons.episodes.telegram.id": stream_hash}):
                    return True
            if await storage["movie"].find_one({"telegram.parts": part_match}):
                return True
            if await storage["tv"].find_one({"seasons.episodes.telegram.parts": part_match}):
                return True
        return False

    def _client_pool(self, primary) -> list:
        """All clients that can read channel history: the passed client first,
        then every streaming bot, then the userbot (last — most flood-sensitive)."""
        if Telegram.LOGIN_MODE:  # a bot may not be in the chat, and it posts there to find the newest message; see _readers
            return [primary]
        pool = []
        def _add(c):
            if c is not None and all(c is not x for x in pool):
                pool.append(c)
        _add(primary)
        try:
            from Backend.pyrofork.bot import multi_clients
            for c in list(multi_clients.values()):
                _add(c)
        except Exception:
            pass
        try:
            import Backend.pyrofork.bot as botmod
            _add(getattr(botmod, "Userbot", None))
        except Exception:
            pass
        return pool or [primary]

    async def _stream_ids_exist_bulk(self, channel: int, msg_ids) -> set:
        """Existing msg_ids (for this channel) among msg_ids — one query per
        storage collection instead of up to four per file. Mirrors
        _stream_id_exists. Stored ``telegram`` is a LIST of quality entries,
        each carrying its own ``id`` and optional ``parts`` — iterate the
        entries, never treat the list as a dict."""
        db = self._db
        found = set()
        ids = [int(m) for m in msg_ids]
        if not ids:
            return found
        encoded = await asyncio.gather(
            *[encode_string({"chat_id": channel, "msg_id": mid}) for mid in ids],
            return_exceptions=True,
        )
        hash_to_id = {enc: mid for mid, enc in zip(ids, encoded) if isinstance(enc, str)}
        id_set = set(ids)

        def _collect_ids(qualities):
            for q in qualities or []:
                if isinstance(q, dict):
                    h = q.get("id")
                    if h in hash_to_id:
                        found.add(hash_to_id[h])

        def _collect_parts(qualities):
            for q in qualities or []:
                if not isinstance(q, dict):
                    continue
                for part in q.get("parts") or []:
                    if part.get("chat_id") == channel and int(part.get("msg_id", 0) or 0) in id_set:
                        found.add(int(part["msg_id"]))

        for i in range(1, db.current_db_index + 1):
            storage = db.dbs.get(f"storage_{i}")
            if storage is None:
                continue
            if hash_to_id:
                hashes = list(hash_to_id)
                async for doc in storage["movie"].find({"telegram.id": {"$in": hashes}}, {"telegram.id": 1}):
                    _collect_ids(doc.get("telegram"))
                async for doc in storage["tv"].find({"seasons.episodes.telegram.id": {"$in": hashes}}, {"seasons.episodes.telegram.id": 1}):
                    for season in doc.get("seasons") or []:
                        for ep in season.get("episodes") or []:
                            _collect_ids(ep.get("telegram"))
            async for doc in storage["movie"].find({"telegram.parts": {"$elemMatch": {"chat_id": channel, "msg_id": {"$in": ids}}}}, {"telegram.parts": 1}):
                _collect_parts(doc.get("telegram"))
            async for doc in storage["tv"].find({"seasons.episodes.telegram.parts": {"$elemMatch": {"chat_id": channel, "msg_id": {"$in": ids}}}}, {"seasons.episodes.telegram.parts": 1}):
                for season in doc.get("seasons") or []:
                    for ep in season.get("episodes") or []:
                        _collect_parts(ep.get("telegram"))
        return found

    async def start(self, client, channels: List[str], mode: str = "scan") -> Dict[str, Any]:
        async with self._lock:
            if self.state["status"] == "running":
                return {"ok": False, "message": "A scan is already running."}

            channels = [str(c).strip() for c in (channels or []) if str(c).strip()]

            if mode == "scan" and not channels and self.state["pending"]:
                channels = list(self.state["pending"])

            if not channels:
                return {"ok": False, "message": "No channels selected."}

            if mode == "rescan":
                for ch in channels:
                    try:
                        ch_int = int(str(ch).replace("-100", ""))
                    except ValueError:
                        continue
                    try:
                        async with library_lock:
                            await self._purge_channel_entries(ch_int)
                    except Exception as e:
                        LOGGER.error(f"[ScanManager] purge failed for {ch}: {e}")
                    self.state["cursors"].pop(str(ch), None)
                self.state["selected_channels"] = list(channels)
                self.state["pending"] = list(channels)
                self.state["counters"] = self._blank_counters()
            else:
                resuming = self.state["status"] in ("paused", "cancelled") and self.state["pending"]
                if resuming:
                    merged_pending = list(self.state["pending"])
                    for ch in channels:
                        if ch not in merged_pending:
                            merged_pending.append(ch)
                    self.state["pending"] = merged_pending
                    self.state["selected_channels"] = list(
                        dict.fromkeys(self.state["selected_channels"] + channels)
                    )
                else:
                    self.state["selected_channels"] = list(channels)
                    self.state["pending"] = list(channels)
                    self.state["counters"] = self._blank_counters()

            self.state["mode"] = mode
            self.state["status"] = "running"
            self.state["error"] = None
            self.state["finished_at"] = 0.0
            self.state["started_at"] = _now()
            self._cancel = False

            # Clear any range bounds so full scans always cover the full channel
            self.state.pop("range_start", None)
            self.state.pop("range_end", None)

            await self._persist()

            self._task = asyncio.create_task(self._run(client))
            return {"ok": True, "message": f"{'Rescan' if mode == 'rescan' else 'Scan'} started.",
                    "status": self.get_status()}

    async def reset(self, channel: Optional[str | int] = None) -> Dict[str, Any]:
        async with self._lock:
            if self.state.get("status") == "running":
                self._cancel = True
                await asyncio.sleep(0.5)

            self.state.pop("range_start", None)
            self.state.pop("range_end", None)
            self.state["status"] = "idle"
            self.state["error"] = None
            self.state["current_channel"] = None
            self.state["current_channel_name"] = ""
            self.state["current_id"] = 0
            self.state["current_target_id"] = 0
            self.state["pending"] = []
            self.state["selected_channels"] = []
            self.state["counters"] = self._blank_counters()

            if channel:
                ch_str = str(channel).strip()
                self.state["cursors"].pop(ch_str, None)
                self.state["cursors"].pop(ch_str.replace("-100", ""), None)
                self.state["cursors"].pop(f"-100{ch_str}", None)
            else:
                self.state["cursors"] = {}

            await self._persist()
            LOGGER.info("[ScanManager] Scan state, range limits, and pointers reset successfully.")
            return {
                "ok": True,
                "message": "Scan state, range limits, and channel pointers have been reset successfully.",
                "status": self.get_status(),
            }

    async def cancel(self) -> Dict[str, Any]:
        if self.state["status"] != "running":
            return {"ok": False, "message": "No scan is currently running."}
        self._cancel = True
        return {"ok": True, "message": "Stop requested — the scan will pause after the current batch."}

    async def _run(self, client) -> None:
        pool = self._client_pool(client)
        self.state["parallel_clients"] = len(pool)
        # Many chats read at once by one account would hit Telegram's limits
        one_chat = {id(c): asyncio.Lock() for c in pool}
        try:
            async def _scan_one(ch, cli):
                try:
                    ch_id = int(ch)
                except ValueError:
                    LOGGER.warning(f"[ScanManager] invalid channel id: {ch}")
                    if ch in self.state["pending"]:
                        self.state["pending"].remove(ch)
                    await self._persist()
                    return None
                prog = self.state.setdefault("channel_progress", {}).setdefault(str(ch), {})
                prog.update({"name": str(ch_id), "current_id": int(self.state["cursors"].get(str(ch), 1) or 1), "target_id": 0, "done": False})
                async with one_chat[id(cli)]:
                    if self._cancel:
                        return False
                    reads: Dict[int, asyncio.Task] = {}
                    try:
                        completed = await self._scan_channel(cli, ch_id, ch, reads)
                    finally:
                        for read in reads.values():
                            read.cancel()
                if completed and not self._cancel:
                    if ch in self.state["pending"]:
                        self.state["pending"].remove(ch)
                    prog["done"] = True
                await self._persist()
                return completed

            channels = list(self.state["pending"])
            if channels:
                LOGGER.info(f"[ScanManager] Scanning {len(channels)} channel(s) with {len(pool)} client(s) in parallel.")
                results = await asyncio.gather(
                    *(_scan_one(ch, pool[i % len(pool)]) for i, ch in enumerate(channels)),
                    return_exceptions=True,
                )
                for res in results:
                    if isinstance(res, (ChannelPrivate, ChatAdminRequired)):
                        raise res
                    if isinstance(res, Exception):
                        self.state["error"] = str(res)
                        LOGGER.error(f"[ScanManager] channel scan failed: {res}")

            if self._cancel:
                self.state["status"] = "cancelled"
                LOGGER.info("[ScanManager] Scan cancelled by user (resumable).")
            elif self.state["error"]:
                self.state["status"] = "error"
            else:
                self.state["status"] = "completed"
                self.state["current_channel"] = None
                self.state["current_channel_name"] = ""
                LOGGER.info("[ScanManager] Scan completed.")
            self.state["finished_at"] = _now()
            await self._persist()

        except (ChannelPrivate, ChatAdminRequired) as e:
            self.state["status"] = "error"
            self.state["error"] = f"Access denied to channel — make sure the bot is an admin there, or your account a member. ({e})"
            self.state["finished_at"] = _now()
            LOGGER.error(f"[ScanManager] {self.state['error']}")
            await self._persist()
        except asyncio.CancelledError:
            await self._persist()
            raise
        except Exception as e:
            self.state["status"] = "error"
            self.state["error"] = str(e)
            self.state["finished_at"] = _now()
            LOGGER.error(f"[ScanManager] Unexpected error: {e}")
            await self._persist()

    # Login mode: the bots help the account to read a channel. Not a group: there a bot may not see every message.
    @staticmethod
    def _readers(client, chat) -> list:
        from Backend.pyrofork.bot import multi_clients
        if not Telegram.LOGIN_MODE or getattr(chat, "type", None) != ChatType.CHANNEL:
            return [client]
        return [client, *(c for c in multi_clients.values() if c is not client)]

    # The messages with these ids, or None when they cannot be read. What a bot cannot read, the account reads.
    async def _read_batch(self, readers: list, locks: list, number: int, chat_id: int, ids: list):
        turn = number % len(readers)
        for reader in [turn] * (turn > 0) + [0] * SCAN_FETCH_TRIES:
            async with locks[reader]:
                try:
                    messages = await read_messages(readers[reader], chat_id, ids)
                    await asyncio.sleep(SCAN_BATCH_DELAY)
                    if reader == 0 or any(not m.empty for m in messages):
                        return messages
                except FloodWait as e:
                    LOGGER.info(f"[ScanManager] FloodWait {e.value}s — sleeping…")
                    if reader == 0:  # instead of waiting for a bot, the account reads the batch
                        await asyncio.sleep(e.value)
                except Exception as e:
                    LOGGER.error(f"[ScanManager] Batch fetch error at {ids[0]}: {e}")
                    if reader == 0:
                        await asyncio.sleep(SCAN_RETRY_DELAY)
        return None

    # `reads` holds the batches that are read ahead (first id: task); the caller cancels what is left
    async def _scan_channel(self, client, chat_id: int, ch_key: str, reads: Dict[int, asyncio.Task]) -> bool:
        s = self.state

        chat = None
        try:
            chat = await client.get_chat(chat_id)
            s["current_channel_name"] = getattr(chat, "title", str(chat_id))
        except (ChannelPrivate, ChatAdminRequired):
            raise
        except Exception as e:
            s["current_channel_name"] = str(chat_id)
            LOGGER.warning(f"[ScanManager] Could not resolve channel name for {chat_id}: {e}")

        s["current_channel"] = ch_key

        range_start = s.get("range_start")
        range_end = s.get("range_end")
        if range_start and range_end:
            current = int(range_start)
            last_id = int(range_end)
            use_probe = True
            s["current_target_id"] = last_id
        else:
            try:
                last_id = await self._probe_last_message_id(client, chat_id)
            except Exception as e:
                return self._stop_channel(f"could not read the newest message: {e}")
            if last_id == 0:  # an empty chat
                return True
            use_probe = last_id is not None and last_id >= 1
            s["current_target_id"] = last_id if use_probe else 0
            current = int(s["cursors"].get(str(ch_key), 1) or 1)

        LOGGER.info(
            f"[ScanManager] Scanning {s['current_channel_name']} ({chat_id}) from id {current}"
            + (f" up to {last_id}" if use_probe else " (heuristic mode - probe unavailable)")
        )
        _prog = self.state.setdefault("channel_progress", {}).setdefault(str(ch_key), {})
        _prog.update({"name": s.get("current_channel_name", ""), "current_id": int(current), "target_id": int(last_id or 0)})

        empty_streak = 0
        batch_count = 0
        offline = 0
        readers = self._readers(client, chat) if use_probe else [client]
        locks = [asyncio.Lock() for _ in readers]

        def ids_from(start: int) -> list:
            return list(range(start, min(start + SCAN_BATCH_SIZE, last_id + 1 if use_probe else SCAN_MAX_ID_CAP)))

        while not self._cancel and (use_probe or current < SCAN_MAX_ID_CAP):
            # Stop condition
            if use_probe:
                if current > last_id:
                    break
            elif empty_streak >= SCAN_MAX_EMPTY_BATCHES:
                break

            batch_ids = ids_from(current)
            if not batch_ids:
                break

            # One batch per reader is on its way while this one is indexed
            for start in range(current, current + len(readers) * SCAN_BATCH_SIZE, SCAN_BATCH_SIZE):
                if start not in reads and (ids := ids_from(start)):
                    reads[start] = asyncio.create_task(self._read_batch(readers, locks, start // SCAN_BATCH_SIZE, chat_id, ids))
            messages = await reads.pop(current)
            if messages is None:
                return self._stop_channel(f"could not read messages from id {current}")

            to_process = [m for m in messages if m is not None and not m.empty]
            batch_had_content = bool(to_process)

            unmatched, failed, unsaved = s["counters"]["skipped_meta"], cinemeta.failed_requests, _failed_saves()
            self._busy = set()
            if to_process:
                s["counters"]["total_found"] += len(to_process)
                known_existing = None
                try:
                    _ch_int = int(str(chat_id).replace("-100", ""))
                    known_existing = await self._stream_ids_exist_bulk(_ch_int, [m.id for m in to_process])
                except Exception as e:
                    LOGGER.warning(f"[ScanManager] Bulk dup-check failed at {current}: {e}")

                async def _worker(msg, s=s):
                    async with self._process_sem:
                        if self._cancel:
                            return
                        await self._process_message(client, msg, chat_id, known_existing=known_existing)
                        s["counters"]["processed"] += 1

                await asyncio.gather(*(_worker(m) for m in to_process))

            if self._cancel:
                s["cursors"][str(ch_key)] = current
                s["current_id"] = current
                await self._persist()
                return False

            if _failed_saves() > unsaved:
                return self._stop_channel(f"the disk is full or cannot be written to, files from id {current} are not saved")

            # Without internet every title lookup fails like an unknown title does
            if s["counters"]["skipped_meta"] > unmatched:
                online = await cinemeta.reachable()
                if not online or cinemeta.failed_requests > failed:
                    forget_lookups()
                    offline += 1
                    if offline < SCAN_FETCH_TRIES:  # a short break: index this batch again
                        await asyncio.sleep(SCAN_RETRY_DELAY)
                        continue
                    if not online:
                        return self._stop_channel(f"could not look up titles from id {current}")
                    from Backend.pyrofork.plugins.receiver import _remember
                    for msg_id in self._busy:  # still too busy: tried again at the next start
                        await _remember(int(chat_id), msg_id)
            offline = 0

            empty_streak = 0 if batch_had_content else empty_streak + 1
            current = batch_ids[-1] + 1
            s["cursors"][str(ch_key)] = current
            s["current_id"] = current
            _prog["current_id"] = int(current)

            batch_count += 1
            if batch_count % SCAN_PERSIST_EVERY == 0:
                await self._persist()

        await self._persist()
        LOGGER.info(f"[ScanManager] Finished {s['current_channel_name']} at id {current}")
        return True

    # The cursor stays where it is, so the next scan reads these messages again
    def _stop_channel(self, reason: str) -> bool:
        s = self.state
        s["counters"]["errors"] += 1
        s["error"] = f"{s['current_channel_name']}: {reason}. The next scan continues there."
        LOGGER.error(f"[ScanManager] {s['error']}")
        return False

    # Login mode: scan the ticked chats from where the last scan ended. Runs at
    # every start and when the ticks change; a running scan is stopped first.
    async def scan_new(self) -> None:
        from Backend.helper.settings_manager import SettingsManager
        from Backend.pyrofork.bot import multi_clients
        async with self._scan_new_lock:
            if self.state["status"] == "running" and self._task:
                self._cancel = True
                await asyncio.wait({self._task})
            chats = SettingsManager.current().auth_channels
            self.state["pending"] = [c for c in self.state["pending"] if c in chats]
            if chats and 0 in multi_clients:
                await self.start(multi_clients[0], chats)

    # Takes the files of a channel that is no longer scanned out of the library; Telegram keeps them
    async def remove_channel(self, channel: str) -> int:
        async with self._scan_new_lock:  # scan_new ends the scan that may still read this channel
            self.state["cursors"].pop(channel, None)  # if it is added again, it is read from its first message
            await self._persist()
            async with library_lock:
                return await self._purge_channel_entries(int(channel.replace("-100", "")))

    async def _probe_last_message_id(self, client, chat_id: int):
        # A bot cannot read history, so it posts and deletes a message. A user's
        # account can, and must never post in the chat.
        if not client.me.is_bot:
            async for message in client.get_chat_history(chat_id, limit=1):
                return message.id
            return 0

        probe = None
        try:
            probe = await client.send_message(chat_id, SCAN_PROBE_TEXT)
        except FloodWait as e:
            LOGGER.info(f"[ScanManager] FloodWait {e.value}s during probe — sleeping…")
            await asyncio.sleep(e.value)
            try:
                probe = await client.send_message(chat_id, SCAN_PROBE_TEXT)
            except Exception as ex:
                LOGGER.warning(f"[ScanManager] Probe send failed for {chat_id}: {ex}")
                return None
        except Exception as e:
            LOGGER.warning(f"[ScanManager] Could not send probe to {chat_id}: {e}")
            return None

        last_id = getattr(probe, "id", None)
        try:
            await client.delete_messages(chat_id, probe.id)
        except Exception as e:
            LOGGER.warning(
                f"[ScanManager] Could not delete probe message "
                f"{getattr(probe, 'id', None)} in {chat_id}: {e}"
            )
        return last_id

    async def _process_message(self, client, message, chat_id: int, known_existing=None) -> None:
        s = self.state
        db = self._db

        if is_skip_channel(message):
            s["counters"]["skipped_meta"] += 1
            return

        # Subtitle files: match to a title and store, don't treat as media
        sub_name = message.document.file_name if message.document else ""
        if sub_name and is_subtitle_file(sub_name):
            channel_int = int(str(chat_id).replace("-100", ""))
            if await ingest_subtitle(sub_name, channel_int, message.id):
                s["counters"]["subtitles_added"] += 1
            else:
                s["counters"]["subtitles_skipped"] += 1
            return

        if not is_supported_media(message):
            s["counters"]["skipped_nonvid"] += 1
            return

        file = message.video or message.document
        title = message.caption or getattr(file, "file_name", "") or ""
        msg_id = message.id
        raw_size = file.file_size
        size = get_readable_file_size(file.file_size)
        channel_int = int(str(chat_id).replace("-100", ""))

        if known_existing is not None:
            if msg_id in known_existing:
                s["counters"]["skipped_existing"] = s["counters"].get("skipped_existing", 0) + 1
                return
        else:
            try:
                if await self._stream_id_exists(channel_int, msg_id):
                    s["counters"]["skipped_existing"] = s["counters"].get("skipped_existing", 0) + 1
                    return
            except Exception as e:
                LOGGER.warning(f"[ScanManager] Dup-check error msg {msg_id}: {e}")

        quality_hint = None
        if message.video:
            w = getattr(message.video, "width", 0) or 0
            h = getattr(message.video, "height", 0) or 0
            quality_hint = quality_hint_from_media(
                w, h,
                getattr(message.video, "file_size", 0) or 0,
                getattr(message.video, "duration", 0) or 0,
            )
        elif message.animation:
            w = getattr(message.animation, "width", 0) or 0
            h = getattr(message.animation, "height", 0) or 0
            quality_hint = quality_hint_from_media(
                w, h,
                getattr(message.animation, "file_size", 0) or 0,
                getattr(message.animation, "duration", 0) or 0,
            )

        failed = cinemeta.failed_requests
        try:
            metadata_info = await metadata(
                clean_filename(title), channel_int, msg_id,
                override_id=extract_default_id(message.caption or ""),
                quality_hint=quality_hint,
            )
            # Fallback: if metadata failed and caption was used as title, try raw file_name
            if metadata_info is None and message.caption and getattr(file, "file_name", None):
                raw_fn = getattr(file, "file_name", None)
                if raw_fn and raw_fn != message.caption:
                    metadata_info = await metadata(
                        clean_filename(raw_fn), channel_int, msg_id,
                        override_id=extract_default_id(message.caption or ""),
                        quality_hint=quality_hint,
                    )
                    if metadata_info is not None:
                        title = raw_fn
        except Exception as e:
            LOGGER.warning(f"[ScanManager] Metadata exception for msg {msg_id}: {e}")
            metadata_info = None

        if metadata_info is None:
            s["counters"]["skipped_meta"] += 1
            if cinemeta.failed_requests > failed:
                self._busy.add(msg_id)
            try:
                await route_to_skip_channel(client, message)
            except Exception as e:
                LOGGER.warning(f"[ScanManager] Skip-channel route failed for msg {msg_id}: {e}")
            return

        title_clean = finalize_media_name(title, bool(metadata_info.get('group_key')))
        encoded = metadata_info.get("encoded_string") or await encode_string({"chat_id": channel_int, "msg_id": msg_id})
        # Thumbnails are generated on demand by /thumb; fetching them per file slows bulk scans.

        insert_status: dict = {}
        try:
            async with library_lock:
                # It can have arrived as a new post during the lookup above
                if await self._stream_id_exists(channel_int, msg_id):
                    s["counters"]["skipped_existing"] = s["counters"].get("skipped_existing", 0) + 1
                    return
                updated_id = await db.insert_media(
                    metadata_info,
                    channel=channel_int,
                    msg_id=msg_id,
                    size=size,
                    name=title_clean,
                    raw_size=raw_size,
                    status=insert_status,
                )
            if updated_id:
                if insert_status.get("duplicate_skipped") or insert_status.get("newer_part_kept"):
                    s["counters"]["skipped_dup"] += 1
                else:
                    s["counters"]["indexed"] += 1
            else:
                s["counters"]["skipped_meta"] += 1
        except Exception as e:
            LOGGER.error(f"[ScanManager] DB insert error msg {msg_id}: {e}")
            s["counters"]["errors"] += 1

    # Purge (rescan helper)
    async def _strip_channel_from_quality(self, q: dict, channel_int: int):
        """Remove one channel's messages from a stored file entry.

        Returns (entry, changed). The entry is None when nothing is left.
        Multi-part files keep their messages under "parts" and have no
        top-level chat_id, so both layouts are handled.
        """
        try:
            decoded = await decode_string(q["id"])
        except Exception:
            decoded = None
        if not isinstance(decoded, dict):
            decoded = {}

        def _same(value) -> bool:
            try:
                return int(str(value).replace("-100", "", 1)) == channel_int
            except (TypeError, ValueError):
                return False

        if decoded.get("chat_id") is not None:
            return (None, True) if _same(decoded["chat_id"]) else (q, False)

        parts = q.get("parts") or decoded.get("parts") or []
        if not parts or not any(_same(p.get("chat_id")) for p in parts):
            return q, False
        remaining = [p for p in parts if not _same(p.get("chat_id"))]
        if not remaining:
            return None, True
        # Parts from other channels stay until the rescan adds the rest back.
        if q.get("parts"):
            try:
                archive = "zip" if decoded.get("zip") else None
                q["id"], q["size"] = await self._db._build_part_id_and_size(remaining, archive=archive)
                q["parts"] = remaining
            except Exception as e:
                LOGGER.warning(f"[ScanManager] could not rebuild multi-part entry: {e}")
                return None, True
            return q, True
        return None, True

    async def _purge_channel_entries(self, channel_int: int) -> int:
        db = self._db
        purged = 0
        try:
            await db.dbs["tracking"]["subtitles"].delete_many({"chat_id": channel_int})
        except Exception as e:
            LOGGER.warning(f"[ScanManager] subtitle purge failed for {channel_int}: {e}")
        for i in range(1, db.current_db_index + 1):
            storage = db.dbs.get(f"storage_{i}")
            if storage is None:
                continue

            async for movie in storage["movie"].find({}):
                remaining = []
                changed = False
                for q in movie.get("telegram", []):
                    kept, removed = await self._strip_channel_from_quality(q, channel_int)
                    if removed:
                        purged += 1
                        changed = True
                    if kept is not None:
                        remaining.append(kept)
                if changed:
                    if remaining:
                        movie["telegram"] = remaining
                        await storage["movie"].replace_one({"_id": movie["_id"]}, movie)
                    else:
                        await storage["movie"].delete_one({"_id": movie["_id"]})

            async for tv in storage["tv"].find({}):
                tv_changed = False
                for season in tv.get("seasons", []):
                    for episode in season.get("episodes", []):
                        remaining = []
                        for q in episode.get("telegram", []):
                            kept, removed = await self._strip_channel_from_quality(q, channel_int)
                            if removed:
                                purged += 1
                                tv_changed = True
                            if kept is not None:
                                remaining.append(kept)
                        episode["telegram"] = remaining
                    season["episodes"] = [ep for ep in season["episodes"] if ep.get("telegram")]
                tv["seasons"] = [se for se in tv["seasons"] if se.get("episodes")]
                if tv_changed:
                    if tv["seasons"]:
                        await storage["tv"].replace_one({"_id": tv["_id"]}, tv)
                    else:
                        await storage["tv"].delete_one({"_id": tv["_id"]})
        return purged


class DbCheckManager:
    def __init__(self) -> None:
        self._db = None
        self._task: Optional[asyncio.Task] = None
        self._cancel = False
        self._lock = asyncio.Lock()
        self.state: Dict[str, Any] = self._blank_state()

    @staticmethod
    def _blank_state() -> Dict[str, Any]:
        return {
            "status": "idle",   
            "checked": 0,
            "alive": 0,
            "dead": 0,
            "errors": 0,
            "purged": 0,
            "speed": 0,
            "dead_entries": [],   
            "started_at": 0.0,
            "finished_at": 0.0,
            "error": None,
        }

    def bind_db(self, db) -> None:
        self._db = db

    def get_status(self) -> Dict[str, Any]:
        s = self.state
        elapsed = 0.0
        if s["started_at"]:
            end = s["finished_at"] or _now()
            elapsed = max(0.0, end - s["started_at"])
        return {
            "status": s["status"],
            "is_running": s["status"] == "running",
            "checked": s["checked"],
            "alive": s["alive"],
            "dead": s["dead"],
            "errors": s["errors"],
            "purged": s["purged"],
            "speed": s["speed"],
            "dead_count": len(s["dead_entries"]),
            "dead_entries": list(s["dead_entries"]),
            "elapsed": _fmt_elapsed(elapsed),
            "elapsed_seconds": int(elapsed),
            "error": s["error"],
        }

    # Control
    async def start(self, client) -> Dict[str, Any]:
        async with self._lock:
            if self.state["status"] == "running":
                return {"ok": False, "message": "A DB check is already running."}
            self.state = self._blank_state()
            self.state["status"] = "running"
            self.state["started_at"] = _now()
            self._cancel = False
            self._task = asyncio.create_task(self._run(client))
            return {"ok": True, "message": "DB check started.", "status": self.get_status()}

    async def cancel(self) -> Dict[str, Any]:
        if self.state["status"] != "running":
            return {"ok": False, "message": "No DB check is currently running."}
        self._cancel = True
        return {"ok": True, "message": "Stop requested — finishing the current batch."}

    # Single-message check
    def _client_pool(self, primary) -> list:
        """All clients that can check messages: the passed client first, then
        every streaming bot, then the userbot (last — most flood-sensitive)."""
        pool = []

        def _add(c):
            if c is not None and all(c is not x for x in pool):
                pool.append(c)

        _add(primary)
        try:
            import Backend.pyrofork.bot as botmod
            for c in list(botmod.multi_clients.values()):
                _add(c)
            _add(getattr(botmod, "Userbot", None))
        except Exception:
            pass
        return pool or [primary]

    # Multi-client message check: the first client that can answer decides.
    # None (unknown) only when no client could reach the chat at all.
    async def _check_message(self, clients, stream_hash: str):
        try:
            decoded = await decode_string(stream_hash)
            if isinstance(decoded, dict) and "parts" in decoded:
                parts = decoded.get("parts") or []
                if not parts:
                    return False
                for part in parts:
                    alive = await self._check_one(clients, part.get("chat_id"), part.get("msg_id"))
                    if alive is None:
                        return None
                    if not alive:
                        return False
                return True
            return await self._check_one(clients, decoded.get("chat_id"), decoded.get("msg_id"))
        except Exception:
            return None

    async def _check_one(self, clients, chat_id, msg_id):
        if chat_id is None or msg_id is None:
            return False
        chat_id = int(f"-100{chat_id}")
        msg_id = int(msg_id)
        for client in clients:
            try:
                msg = await client.get_messages(chat_id, msg_id)
                return not (msg is None or msg.empty)
            except FloodWait as e:
                await asyncio.sleep(e.value)
                try:
                    msg = await client.get_messages(chat_id, msg_id)
                    return not (msg is None or msg.empty)
                except Exception:
                    continue
            except Exception:
                continue
        return None


    async def _process_batch(self, clients, batch: List[str]):
        tasks = [self._check_message(clients, h) for h in batch]
        return await asyncio.gather(*tasks, return_exceptions=True)


    async def _record_results(self, batch: List[str], results) -> None:
        s = self.state
        for stream_hash, result in zip(batch, results):
            s["checked"] += 1
            if result is True:
                s["alive"] += 1
            elif result is False:
                s["dead"] += 1
                title = None
                try:
                    title = await self._db.get_title_by_stream_id(stream_hash)
                except Exception:
                    pass
                s["dead_entries"].append({"id": stream_hash, "title": title or "Unknown"})
            else:
                s["errors"] += 1
        elapsed = max(1, int(_now() - s["started_at"]))
        s["speed"] = s["checked"] // elapsed

    # Worker
    async def _run(self, client) -> None:
        db = self._db
        s = self.state
        clients = self._client_pool(client)
        try:
            for i in range(1, db.current_db_index + 1):
                storage = db.dbs.get(f"storage_{i}")
                if storage is None:
                    continue

                # Movies
                last_id = None
                while not self._cancel:
                    query = {"_id": {"$gt": last_id}} if last_id else {}
                    docs = await storage["movie"].find(query).sort("_id", 1) \
                        .limit(DBCHECK_PAGE_SIZE).to_list(length=DBCHECK_PAGE_SIZE)
                    if not docs:
                        break
                    for movie in docs:
                        last_id = movie["_id"]
                        stream_ids = [q.get("id") for q in movie.get("telegram", []) if q.get("id")]
                        for x in range(0, len(stream_ids), DBCHECK_CONCURRENCY):
                            if self._cancel:
                                break
                            batch = stream_ids[x:x + DBCHECK_CONCURRENCY]
                            results = await self._process_batch(clients, batch)
                            await self._record_results(batch, results)
                            await asyncio.sleep(DBCHECK_BATCH_DELAY)

                # TV
                last_id = None
                while not self._cancel:
                    query = {"_id": {"$gt": last_id}} if last_id else {}
                    docs = await storage["tv"].find(query).sort("_id", 1) \
                        .limit(DBCHECK_PAGE_SIZE).to_list(length=DBCHECK_PAGE_SIZE)
                    if not docs:
                        break
                    for show in docs:
                        last_id = show["_id"]
                        stream_ids = []
                        for season in show.get("seasons", []):
                            for episode in season.get("episodes", []):
                                for q in episode.get("telegram", []):
                                    if q.get("id"):
                                        stream_ids.append(q["id"])
                        for x in range(0, len(stream_ids), DBCHECK_CONCURRENCY):
                            if self._cancel:
                                break
                            batch = stream_ids[x:x + DBCHECK_CONCURRENCY]
                            results = await self._process_batch(clients, batch)
                            await self._record_results(batch, results)
                            await asyncio.sleep(DBCHECK_BATCH_DELAY)

            s["status"] = "cancelled" if self._cancel else "completed"
            s["finished_at"] = _now()
            LOGGER.info(f"[DbCheck] {s['status']} — checked {s['checked']}, dead {s['dead']}")
        except asyncio.CancelledError:
            s["status"] = "cancelled"
            s["finished_at"] = _now()
            raise
        except Exception as e:
            s["status"] = "error"
            s["error"] = str(e)
            s["finished_at"] = _now()
            LOGGER.error(f"[DbCheck] Error: {e}")

    # Purge
    async def purge(self, stream_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        # Delete the given dead stream entries (defaults to the last check's); returns count purged
        db = self._db
        if stream_ids is None:
            stream_ids = [d["id"] for d in self.state.get("dead_entries", [])]
        stream_ids = [h for h in stream_ids if h]
        if not stream_ids:
            return {"ok": False, "message": "No dead links to purge.", "purged": 0}

        purged = 0
        for x in range(0, len(stream_ids), DBCHECK_CONCURRENCY):
            batch = stream_ids[x:x + DBCHECK_CONCURRENCY]
            results = await asyncio.gather(
                *[db.delete_media_by_stream_id(h) for h in batch],
                return_exceptions=True,
            )
            purged += sum(1 for r in results if r is True)

        # Drop purged ids from the in-memory dead list
        purged_set = set(stream_ids)
        self.state["dead_entries"] = [
            d for d in self.state.get("dead_entries", []) if d["id"] not in purged_set
        ]
        self.state["purged"] = self.state.get("purged", 0) + purged
        return {"ok": True, "message": f"Purged {purged} dead entr{'y' if purged == 1 else 'ies'}.",
                "purged": purged}


class DuplicateManager:
    def __init__(self) -> None:
        self._db = None
        self._task: Optional[asyncio.Task] = None
        self._purge_task: Optional[asyncio.Task] = None
        self._cancel = False
        self._lock = asyncio.Lock()
        self.state: Dict[str, Any] = self._blank_state()

    @staticmethod
    def _blank_state() -> Dict[str, Any]:
        return {
            "status": "idle",
            "scanned": 0,
            "groups": [],
            "duplicate_count": 0,
            "purged": 0,
            "started_at": 0.0,
            "finished_at": 0.0,
            "error": None,
            "purge_status": "idle",
            "purge_total": 0,
            "purge_done": 0,
            "purge_started_at": 0.0,
            "purge_finished_at": 0.0,
        }

    def bind_db(self, db) -> None:
        self._db = db

    def get_status(self) -> Dict[str, Any]:
        s = self.state
        elapsed = 0.0
        if s["started_at"]:
            end = s["finished_at"] or _now()
            elapsed = max(0.0, end - s["started_at"])

        # Cleanup (purge) progress + ETA
        p_total = int(s.get("purge_total", 0) or 0)
        p_done = int(s.get("purge_done", 0) or 0)
        p_status = s.get("purge_status", "idle")
        p_elapsed = 0.0
        if s.get("purge_started_at"):
            p_end = s.get("purge_finished_at") or _now()
            p_elapsed = max(0.0, p_end - s["purge_started_at"])
        p_progress = round(p_done / p_total * 100) if p_total else 0
        p_eta = 0
        if p_status == "running" and p_done and p_elapsed > 0:
            rate = p_done / p_elapsed
            if rate > 0:
                p_eta = int(max(0, (p_total - p_done)) / rate)

        return {
            "status": s["status"],
            "is_running": s["status"] == "running",
            "scanned": s["scanned"],
            "group_count": len(s["groups"]),
            "duplicate_count": s["duplicate_count"],
            "purged": s["purged"],
            "groups": list(s["groups"]),
            "elapsed": _fmt_elapsed(elapsed),
            "elapsed_seconds": int(elapsed),
            "error": s["error"],
            "purge_status": p_status,
            "purge_running": p_status == "running",
            "purge_total": p_total,
            "purge_done": p_done,
            "purge_progress": p_progress,
            "purge_elapsed": _fmt_elapsed(p_elapsed),
            "purge_eta": _fmt_elapsed(p_eta) if p_eta else "—",
        }

    async def start(self) -> Dict[str, Any]:
        async with self._lock:
            if self.state["status"] == "running":
                return {"ok": False, "message": "A duplicate scan is already running."}
            if self.state.get("purge_status") == "running":
                return {"ok": False, "message": "A cleanup is currently running."}
            self.state = self._blank_state()
            self.state["status"] = "running"
            self.state["started_at"] = _now()
            self._cancel = False
            self._task = asyncio.create_task(self._run())
            return {"ok": True, "message": "Duplicate scan started.", "status": self.get_status()}

    async def cancel(self) -> Dict[str, Any]:
        if self.state["status"] != "running":
            return {"ok": False, "message": "No duplicate scan is currently running."}
        self._cancel = True
        return {"ok": True, "message": "Stop requested."}

    # Group a telegram list by (quality, name, size); record groups with 2+ entries
    def _collect(self, qualities: List[dict], label: str, media_type: str, gid: int) -> int:
        buckets: Dict[tuple, List[dict]] = {}
        for q in qualities:
            if not q.get("id") or q.get("is_dead"):  # a deleted file must not be the copy that stays
                continue
            buckets.setdefault(self._db._dup_key(q), []).append(q)
        for items in buckets.values():
            if len(items) < 2:
                continue
            gid += 1
            self.state["groups"].append({
                "group_id": gid,
                "title": label,
                "quality": items[0].get("quality"),
                "media_type": media_type,
                "entries": [
                    {"id": it["id"], "name": it.get("name"), "size": it.get("size")}
                    for it in items
                ],
            })
            self.state["duplicate_count"] += len(items) - 1
        return gid

    async def _run(self) -> None:
        db = self._db
        s = self.state
        try:
            gid = 0
            for i in range(1, db.current_db_index + 1):
                storage = db.dbs.get(f"storage_{i}")
                if storage is None:
                    continue

                async for movie in storage["movie"].find({}):
                    if self._cancel:
                        break
                    s["scanned"] += 1
                    year = movie.get("release_year")
                    label = f"{movie.get('title') or 'Unknown'}{f' ({year})' if year else ''}"
                    gid = self._collect(movie.get("telegram", []), label, "movie", gid)

                async for show in storage["tv"].find({}):
                    if self._cancel:
                        break
                    s["scanned"] += 1
                    title = show.get("title") or "Unknown"
                    for season in show.get("seasons", []):
                        for ep in season.get("episodes", []):
                            label = f"{title} S{season.get('season_number', 0):02d}E{ep.get('episode_number', 0):02d}"
                            gid = self._collect(ep.get("telegram", []), label, "tv", gid)

            s["status"] = "cancelled" if self._cancel else "completed"
            s["finished_at"] = _now()
            LOGGER.info(f"[Duplicates] {s['status']} — {len(s['groups'])} group(s), {s['duplicate_count']} redundant")
        except asyncio.CancelledError:
            s["status"] = "cancelled"
            s["finished_at"] = _now()
            raise
        except Exception as e:
            s["status"] = "error"
            s["error"] = str(e)
            s["finished_at"] = _now()
            LOGGER.error(f"[Duplicates] Error: {e}")

    # Delete duplicates: explicit ids, or (delete_all) keep the newest per group.
    # Runs in the background so the UI can poll deletion progress.
    async def purge(self, stream_ids: Optional[List[str]] = None, delete_all: bool = False) -> Dict[str, Any]:
        async with self._lock:
            if self.state.get("purge_status") == "running":
                return {"ok": False, "message": "A cleanup is already running."}

            ids: List[str] = []
            if delete_all:
                for g in self.state.get("groups", []):
                    ids.extend(e["id"] for e in g.get("entries", [])[:-1])
            elif stream_ids:
                ids = list(stream_ids)
            ids = [h for h in ids if h]
            if not ids:
                return {"ok": False, "message": "No duplicates selected to remove.", "purged": 0}

            self.state["purge_status"] = "running"
            self.state["purge_total"] = len(ids)
            self.state["purge_done"] = 0
            self.state["purge_started_at"] = _now()
            self.state["purge_finished_at"] = 0.0
            self._purge_task = asyncio.create_task(self._run_purge(ids))
            return {"ok": True, "message": f"Removing {len(ids)} duplicate(s)…",
                    "total": len(ids), "status": self.get_status()}

    async def _run_purge(self, ids: List[str]) -> None:
        db = self._db
        s = self.state
        purged = 0
        try:
            for h in ids:
                try:
                    if await db.delete_media_by_stream_id(h, delete_file=True):
                        purged += 1
                except Exception as e:
                    LOGGER.error(f"[Duplicates] purge failed for {h}: {e}")
                s["purge_done"] += 1

            purged_set = set(ids)
            new_groups = []
            for g in s.get("groups", []):
                remaining = [e for e in g.get("entries", []) if e["id"] not in purged_set]
                if len(remaining) >= 2:
                    g["entries"] = remaining
                    new_groups.append(g)
            s["groups"] = new_groups
            s["duplicate_count"] = sum(len(g["entries"]) - 1 for g in new_groups)
            s["purged"] = s.get("purged", 0) + purged
            s["purge_status"] = "completed"
            LOGGER.info(f"[Duplicates] cleanup completed — removed {purged}")
        except Exception as e:
            s["purge_status"] = "error"
            s["error"] = str(e)
            LOGGER.error(f"[Duplicates] cleanup error: {e}")
        finally:
            s["purge_finished_at"] = _now()


# Singletons
scan_manager = ScanManager()
dbcheck_manager = DbCheckManager()
duplicate_manager = DuplicateManager()
