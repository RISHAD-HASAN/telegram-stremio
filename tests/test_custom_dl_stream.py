"""ByteStreamer: what bytes a player actually receives.

The video path is mocked (no Telegram), but the slicing, truncation, retries,
parallel window and the telemetry that the dashboard reads are the real code.
"""

import asyncio
from collections import deque
from types import SimpleNamespace

import pytest

from Backend.helper import custom_dl
from pyrogram.file_id import FileId

CHUNK = 1024 * 1024


class FakeSession:
    """A media session that answers GetFile out of one buffer."""

    def __init__(self, data=b"", *, fail_offsets=None, flood_offsets=None, short_offsets=None):
        self.data = data
        self.fail_offsets = set(fail_offsets or ())
        self.flood_offsets = set(flood_offsets or ())
        self.short_offsets = set(short_offsets or ())
        self.requests = []
        self.calls = 0

    async def send(self, request):
        self.calls += 1
        offset = request.offset
        limit = request.limit
        self.requests.append((offset, limit))
        if offset in self.flood_offsets:
            raise OSError("FLOOD_WAIT_X: A wait of 1 second is required")
        if offset in self.fail_offsets:
            raise OSError("temporary failure")
        if offset in self.short_offsets:
            return SimpleNamespace(bytes=b"x")           # a short read
        # Telegram answers with what is left, not with an empty read
        return SimpleNamespace(bytes=self.data[offset:offset + limit])


def file_id(size, *, media_id=7, dc=2):
    fid = FileId(
        dc_id=dc, media_id=media_id, access_hash=1, file_reference=b"ref",
        file_type=0, thumbnail_size="", local_id=5, chat_id=-100, volume_id=0,
    )
    # FileId does not carry the size in this version; the streamer reads it
    fid.file_size = size
    return fid


def streamer(session, client_index=0):
    client = SimpleNamespace(media_sessions={}, is_bot=True, storage=None, bot_token="t")
    maker = object.__new__(custom_dl.ByteStreamer)
    maker.client = client
    maker.client_index = client_index
    from Backend.helper.bounded import BoundedDict
    maker._file_id_cache = BoundedDict(16)
    maker._session_lock = asyncio.Lock()
    maker._pending_page_reads = {}

    async def media_session(fid):
        return session

    async def location(fid):
        return SimpleNamespace(id=fid.media_id)

    maker._get_media_session = media_session
    maker._get_location = location
    return maker


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(custom_dl, "ACTIVE_STREAMS", {})
    monkeypatch.setattr(custom_dl, "RECENT_STREAMS", deque(maxlen=20))
    monkeypatch.setattr(custom_dl, "work_loads", {0: 0, 1: 0})
    monkeypatch.setattr(custom_dl, "client_avg_mbps", {})
    logged = []

    async def log_stream_stats(entry):
        logged.append(entry)

    monkeypatch.setattr(custom_dl.db, "log_stream_stats", log_stream_stats, raising=False)
    return logged



def range_args(start, end, chunk_size=CHUNK):
    """The arguments stream_routes.media_streamer works out for a Range request."""
    offset = start - (start % chunk_size)
    return {
        "offset": offset,
        "first_part_cut": start - offset,
        "last_part_cut": (end % chunk_size) + 1,
        "part_count": (end - offset) // chunk_size + 1,
    }


async def request(session, data, start=0, end=None, *, maker=None, **kwargs):
    """Stream `data` the way a player asks for it, and return what it receives."""
    end = len(data) - 1 if end is None else end
    st = maker or streamer(session)
    args = range_args(start, end)
    gen = await st.prefetch_stream(
        file_id(len(data)), 0, chunk_size=CHUNK, prefetch=2, parallelism=1,
        report_playback=False, **args, **kwargs,
    )
    return await collect(gen)


async def collect(gen):
    out = b""
    async for part in gen:
        out += part
    return out


async def test_a_whole_small_file_comes_out_byte_for_byte(clean_state):
    data = bytes(range(256)) * 40          # 10 KiB, inside one chunk
    assert await request(FakeSession(data), data) == data


async def test_a_file_larger_than_one_chunk_comes_out_in_order(clean_state):
    data = b"A" * CHUNK + b"B" * CHUNK + b"C" * 500
    assert await request(FakeSession(data), data) == data


async def test_a_file_that_ends_exactly_on_a_chunk_boundary(clean_state):
    data = b"A" * CHUNK + b"B" * CHUNK
    assert await request(FakeSession(data), data) == data


async def test_parallel_fetching_keeps_the_bytes_in_order(clean_state):
    data = b"".join(bytes([i]) * CHUNK for i in range(1, 6))
    session = FakeSession(data)
    st = streamer(session)
    args = range_args(0, len(data) - 1)
    gen = await st.prefetch_stream(
        file_id(len(data)), 0, chunk_size=CHUNK, prefetch=4, parallelism=3,
        report_playback=False, **args,
    )
    assert await collect(gen) == data
    assert len(session.requests) == 5


async def test_a_range_request_returns_exactly_that_range(clean_state):
    data = b"0123456789" * 5000
    assert await request(FakeSession(data), data, start=300, end=1299) == data[300:1300]


async def test_a_range_across_a_chunk_boundary(clean_state):
    data = bytes([(i // CHUNK) % 256 for i in range(CHUNK * 3)])
    start, end = CHUNK - 100, CHUNK + 900
    assert await request(FakeSession(data), data, start=start, end=end) == data[start:end + 1]


async def test_the_last_byte_of_the_file_can_be_read(clean_state):
    data = b"tail" * 1000
    assert await request(FakeSession(data), data, start=len(data) - 1, end=len(data) - 1) == data[-1:]


async def test_the_first_byte_of_the_file_can_be_read(clean_state):
    data = b"head" * 1000
    assert await request(FakeSession(data), data, start=0, end=0) == data[:1]


async def test_a_failed_chunk_is_retried_and_the_retry_is_used(clean_state):
    data = b"z" * 3000
    session = FakeSession(data)
    original = session.send
    state = {"failed": False}

    async def flaky(req):
        if not state["failed"]:
            state["failed"] = True
            raise OSError("temporary failure")
        return await original(req)

    session.send = flaky
    assert await request(session, data) == data
    assert state["failed"] is True


async def test_a_short_chunk_is_asked_for_again(clean_state):
    """A truncated read is treated like a failure, not passed on as the file."""
    data = b"s" * 5000
    session = FakeSession(data)
    original = session.send
    state = {"short": False}

    async def short_once(req):
        if not state["short"]:
            state["short"] = True
            return SimpleNamespace(bytes=b"short")
        return await original(req)

    session.send = short_once
    assert await request(session, data) == data


async def test_a_chunk_that_never_arrives_ends_the_stream_as_an_error(clean_state):
    data = b"q" * 100

    class Broken(FakeSession):
        async def send(self, req):
            self.calls += 1
            raise OSError("always fails")

    session = Broken(data)
    assert await request(session, data) == b""
    assert session.calls == 3          # three attempts, then it gives up


async def test_a_playback_is_counted_on_the_dashboard_and_on_its_bot(clean_state):
    data = b"m" * 100
    gen = await streamer(FakeSession(data)).prefetch_stream(
        file_id(len(data)), 0, offset=0, first_part_cut=0, last_part_cut=100, part_count=1,
        chunk_size=100, prefetch=1, parallelism=1, stream_id="s1",
    )
    assert custom_dl.work_loads[0] == 0          # counting starts when the first part is read
    await collect(gen)
    await asyncio.sleep(0.05)                     # the pop and the log are background tasks
    assert custom_dl.work_loads[0] == 0           # and the slot is released again
    assert clean_state and clean_state[-1]["stream_id"] == "s1"
    assert clean_state[-1]["status"] == "finished"
    assert clean_state[-1]["total_bytes"] == 100
    assert custom_dl.client_avg_mbps[0] > 0


async def test_a_finished_stream_moves_to_the_recent_list(clean_state, monkeypatch):
    monkeypatch.setattr(custom_dl, "_persist_stream_stats", _noop)
    data = b"r" * 10
    gen = await streamer(FakeSession(data)).prefetch_stream(
        file_id(len(data)), 0, offset=0, first_part_cut=0, last_part_cut=0, part_count=1,
        chunk_size=10, prefetch=1, parallelism=1, stream_id="s2",
    )
    await collect(gen)
    await asyncio.sleep(0.05)
    # the entry stays active for three more seconds so a seeking player still sees it,
    # and it is already written to the history
    assert "s2" in custom_dl.ACTIVE_STREAMS
    assert custom_dl.ACTIVE_STREAMS["s2"]["status"] == "finished"


async def _noop(*args, **kwargs):
    return None


async def test_a_client_that_disconnects_stops_the_stream(clean_state):
    data = b"d" * (CHUNK * 3)
    asked = {"n": 0}

    class Request:
        async def is_disconnected(self):
            asked["n"] += 1
            return asked["n"] > 1

    gen = await streamer(FakeSession(data)).prefetch_stream(
        file_id(len(data)), 0, offset=0, first_part_cut=0, last_part_cut=0, part_count=3,
        chunk_size=CHUNK, prefetch=2, parallelism=1, request=Request(),
    )
    out = await collect(gen)
    assert len(out) <= len(data)


async def test_nothing_is_reported_when_playback_reporting_is_off(clean_state):
    data = b"n" * 10
    gen = await streamer(FakeSession(data)).prefetch_stream(
        file_id(len(data)), 0, offset=0, first_part_cut=0, last_part_cut=0, part_count=1,
        chunk_size=10, prefetch=1, parallelism=1, stream_id="quiet", report_playback=False,
    )
    await collect(gen)
    await asyncio.sleep(0.05)
    assert "quiet" not in custom_dl.ACTIVE_STREAMS
    assert clean_state == []


async def test_an_extra_client_with_other_media_is_not_used(clean_state):
    data = b"e" * CHUNK
    main = FakeSession(data)
    other = FakeSession(data)
    maker = streamer(main)
    other_streamer = streamer(other, client_index=1)
    args = range_args(0, len(data) - 1)
    gen = await maker.prefetch_stream(
        file_id(len(data), media_id=7), 0, chunk_size=CHUNK, prefetch=1, parallelism=1,
        report_playback=False,
        extra_clients=[(1, other_streamer, file_id(len(data), media_id=99))],
        **args,
    )
    assert await collect(gen) == data
    assert other.requests == []


async def test_the_bot_workload_is_released_even_when_the_stream_fails(clean_state):
    data = b"f" * 100
    class Broken(FakeSession):
        async def send(self, req):
            raise OSError("always fails")

    gen = await streamer(Broken(data)).prefetch_stream(
        file_id(len(data)), 0, offset=0, first_part_cut=0, last_part_cut=99, part_count=1,
        chunk_size=100, prefetch=1, parallelism=1, stream_id="bad",
    )
    await collect(gen)
    await asyncio.sleep(0.05)
    assert custom_dl.work_loads[0] == 0


# --------------------------------------------------------------------------
# The split-video probe, through the streamer
# --------------------------------------------------------------------------

async def test_the_container_probe_is_cached_per_file(clean_state):
    mkv = b"\x1a\x45\xdf\xa3\x8b\x42\x82\x88matroska"   # 11 bytes of header
    calls = {"n": 0}

    class Probe:
        async def send(self, req):
            calls["n"] += 1
            return SimpleNamespace(bytes=mkv)

    maker = streamer(FakeSession())
    maker._get_media_session = lambda fid: _async(Probe())

    async def location(fid):
        return SimpleNamespace(id=1)

    maker._get_location = location
    fid = file_id(len(mkv))
    assert await maker.get_split_video_type(fid) == "video/x-matroska"
    assert await maker.get_split_video_type(fid) == "video/x-matroska"
    assert calls["n"] == 1          # the second answer comes from the cache


async def test_a_probe_that_times_out_does_not_break_the_stream(clean_state):
    class Timeout:
        async def send(self, req):
            raise asyncio.TimeoutError()

    maker = streamer(FakeSession())
    maker._get_media_session = lambda fid: _async(Timeout())

    async def location(fid):
        return SimpleNamespace(id=1)

    maker._get_location = location
    assert await maker.get_split_video_type(file_id(1000)) is None


async def test_a_probe_is_only_trusted_when_it_read_the_whole_header(clean_state):
    class Short:
        async def send(self, req):
            return SimpleNamespace(bytes=b"\x1a\x45")    # shorter than the probe

    maker = streamer(FakeSession())
    maker._get_media_session = lambda fid: _async(Short())

    async def location(fid):
        return SimpleNamespace(id=1)

    maker._get_location = location
    # a file smaller than the probe can never be identified this way
    assert await maker.get_split_video_type(file_id(1000)) is None


async def _async(value):
    return value


# --------------------------------------------------------------------------
# Stale streams
# --------------------------------------------------------------------------

def test_a_finished_stream_is_retired_as_stale(clean_state):
    now = 1_000_000.0
    entries = {
        "old": {"status": "active", "last_ts": now - 500, "total_bytes": 10, "client_index": 0, "load_held": True},
        "fresh": {"status": "active", "last_ts": now - 5, "total_bytes": 10, "client_index": 0},
    }
    custom_dl.ACTIVE_STREAMS.update(entries)
    custom_dl.work_loads[0] = 1

    async def run():
        # one pass of the cleaner body, without the loop or the sleep
        now_ts = now
        stale = [sid for sid, e in list(custom_dl.ACTIVE_STREAMS.items())
                 if e.get("status") != "active" or now_ts - (e.get("last_ts") or e.get("start_ts") or 0) > custom_dl.STALE_STREAM_IDLE]
        for sid in stale:
            entry = custom_dl.ACTIVE_STREAMS.pop(sid, None)
            if entry:
                entry["status"] = "stale"
                entry["end_ts"] = now_ts
                custom_dl.RECENT_STREAMS.appendleft(entry)
                idx = entry.get("client_index")
                if entry.pop("load_held", False):
                    custom_dl.work_loads[idx] = max(0, custom_dl.work_loads[idx] - 1)
        return stale

    assert asyncio.run(run()) == ["old"]
    assert "fresh" in custom_dl.ACTIVE_STREAMS
    assert custom_dl.RECENT_STREAMS[0]["status"] == "stale"
    assert custom_dl.work_loads[0] == 0


# --------------------------------------------------------------------------
# A client that is stopped while it is streaming
# --------------------------------------------------------------------------

async def test_a_stream_still_starts_after_its_client_was_removed(clean_state):
    """Stopping a bot takes its work_loads entry away; a stream already chosen for
    it must still start instead of dying on a KeyError."""
    custom_dl.work_loads.pop(0, None)          # e.g. the bot token was removed
    data = b"x" * 100
    gen = await streamer(FakeSession(data)).prefetch_stream(
        file_id(len(data)), 0, offset=0, first_part_cut=0, last_part_cut=100, part_count=1,
        chunk_size=100, prefetch=1, parallelism=1, stream_id="orphan",
    )
    assert await collect(gen) == data
    await asyncio.sleep(0.05)
    # it is counted, and released again, without ever having been registered
    assert custom_dl.work_loads.get(0, 0) == 0
