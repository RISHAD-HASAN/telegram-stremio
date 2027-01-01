"""A failed media session is not kept, stopped bots leave nothing behind, bad links are a 400. Run: python -m pytest tests"""

import asyncio
import gc
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from fastapi.responses import PlainTextResponse
from pyrogram.errors import AuthBytesInvalid

from Backend.fastapi.main import app
from Backend.fastapi.routes import stream_routes
from Backend.helper import custom_dl, personal
from Backend.helper.bounded import BoundedDict
from Backend.helper.custom_dl import ByteStreamer
from Backend.helper.database import Database
from Backend.helper.encrypt import encode_string
from Backend.helper.exceptions import FileNotFound
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.pyrofork import clients

http = TestClient(app)  # no `with`: startup (database, Telegram) must not run
_sleep = asyncio.sleep


def setup_function():
    SettingsManager._current = Settings({"session_secret": "c" * 64})


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(ByteStreamer, "_instances", {})
    monkeypatch.setattr(stream_routes, "_streamer_by_client", {})
    monkeypatch.setattr(clients, "_streamer_by_client", stream_routes._streamer_by_client)
    monkeypatch.setattr(stream_routes, "_userbot_streamer", None)


class Telegram:
    """Fake Auth and Session: `fail` is raised by the auth import, `start_fail` by start()."""

    def __init__(self, monkeypatch):
        self.sessions, self.fail, self.start_fail, self.stop_fail, self.gate = [], None, None, None, None
        telegram = self

        class Session:
            def __init__(self, client, dc, auth_key, test_mode, is_media=False):
                self.dc, self.started, self.stopped, self.sends = dc, False, 0, 0
                telegram.sessions.append(self)

            async def start(self):
                if telegram.gate:
                    await telegram.gate.wait()
                if telegram.start_fail:
                    raise telegram.start_fail
                self.started = True

            async def stop(self):
                self.stopped += 1
                if telegram.stop_fail:
                    raise telegram.stop_fail

            async def send(self, request):
                self.sends += 1
                if telegram.fail:
                    raise telegram.fail

        class Auth:
            def __init__(self, *args):
                pass

            async def create(self):
                return b"new"

        async def no_wait(seconds, *args):
            await _sleep(0 if seconds <= 1 else seconds)

        monkeypatch.setattr(custom_dl, "Session", Session)
        monkeypatch.setattr(custom_dl, "Auth", Auth)
        monkeypatch.setattr(asyncio, "sleep", no_wait)


class Bot(SimpleNamespace):
    __hash__ = object.__hash__  # real clients are dictionary keys


def bot(sessions=None, is_bot=True):
    async def value(v):
        return v

    async def invoke(query):
        return SimpleNamespace(id=1, bytes=b"x")

    storage = SimpleNamespace(
        test_mode=lambda: value(False), dc_id=lambda: value(2), auth_key=lambda: value(b"own"),
        api_id=lambda: value(1), api_hash=lambda: value("h"),
    )
    return Bot(is_bot=is_bot, bot_token="1:t", storage=storage, invoke=invoke,
                           media_sessions={} if sessions is None else sessions)


def quiet(client):
    """A streamer whose prewarm has nothing to do."""
    client.media_sessions.update({dc: "warm" for dc in (1, 2, 4, 5)})
    return client


DC4 = SimpleNamespace(dc_id=4)


# media sessions

@pytest.mark.parametrize("is_bot", [True, False])
@pytest.mark.parametrize("error", [AuthBytesInvalid(), OSError("reset"), RuntimeError("no")])
def test_a_failed_import_caches_nothing_and_is_retried(monkeypatch, is_bot, error):
    telegram = Telegram(monkeypatch)

    async def run():
        client = quiet(bot(is_bot=is_bot))
        streamer = ByteStreamer(client)
        await _sleep(0.01)
        client.media_sessions.clear()
        telegram.fail = error
        for calls in (1, 2):
            with pytest.raises(ConnectionError, match="Media session auth import failed for DC 4"):
                await streamer._get_media_session(DC4)
            assert client.media_sessions == {} and len(telegram.sessions) == calls
            assert telegram.sessions[-1].stopped == 1
        assert telegram.sessions[0].sends == (1 if isinstance(error, RuntimeError) else 6)
        telegram.fail = None
        session = await streamer._get_media_session(DC4)
        assert session.started and not session.stopped and client.media_sessions == {4: session}
        assert await streamer._get_media_session(DC4) is session and len(telegram.sessions) == 3
        streamer.close()

    asyncio.run(run())


def test_own_dc_needs_no_import(monkeypatch):
    telegram = Telegram(monkeypatch)

    async def run():
        client = quiet(bot())
        streamer = ByteStreamer(client)
        session = await streamer._open_media_session(2)
        assert session.started and session.sends == 0 and not session.stopped
        assert session.no_updates is True and session.timeout == 30 and session.sleep_threshold == 60
        streamer.close()

    asyncio.run(run())


@pytest.mark.parametrize("stop_fail", [None, RuntimeError("stop")])
def test_a_session_that_cannot_start_is_stopped(monkeypatch, stop_fail):
    telegram = Telegram(monkeypatch)
    telegram.start_fail, telegram.stop_fail = ValueError("start"), stop_fail

    async def run():
        streamer = ByteStreamer(quiet(bot()))
        with pytest.raises(ValueError, match="start"):  # an error of stop() does not replace it
            await streamer._open_media_session(4)
        assert telegram.sessions[-1].stopped == 1
        streamer.close()

    asyncio.run(run())


def test_a_cancelled_request_stops_its_session(monkeypatch):
    telegram = Telegram(monkeypatch)

    async def run():
        client = quiet(bot())
        streamer = ByteStreamer(client)
        await _sleep(0.01)
        client.media_sessions.clear()
        telegram.gate = asyncio.Event()
        task = asyncio.create_task(streamer._get_media_session(DC4))
        await _sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert telegram.sessions[-1].stopped == 1 and client.media_sessions == {}
        streamer.close()

    asyncio.run(run())


def test_prewarm_and_a_stream_at_once_keep_one_session(monkeypatch):
    telegram = Telegram(monkeypatch)

    async def run():
        telegram.gate = asyncio.Event()
        client = bot({1: "warm", 2: "warm", 5: "warm"})
        streamer = ByteStreamer(client)  # prewarms DC 4
        request = asyncio.create_task(streamer._get_media_session(DC4))
        await _sleep(0.01)
        assert len(telegram.sessions) == 2
        telegram.gate.set()
        got = await request
        await _sleep(0.01)
        assert client.media_sessions[4] is got
        assert sorted(s.stopped for s in telegram.sessions) == [0, 1] and not got.stopped
        streamer.close()

    asyncio.run(run())


def test_prewarm_stops_failed_sessions_and_goes_on(monkeypatch):
    telegram = Telegram(monkeypatch)
    telegram.fail = RuntimeError("no")

    async def run():
        client = bot()
        streamer = ByteStreamer(client)
        await _sleep(0.05)
        assert list(client.media_sessions) == [2]  # the client's own DC needs no import
        assert {s.dc: s.stopped for s in telegram.sessions} == {1: 1, 2: 0, 4: 1, 5: 1}
        streamer.close()

    asyncio.run(run())


def test_close_ends_the_background_tasks(monkeypatch):
    telegram = Telegram(monkeypatch)

    async def run():
        telegram.gate = asyncio.Event()  # prewarm is in the middle of a session
        client = bot()
        streamer = ByteStreamer(client)
        await _sleep(0.01)
        streamer.close()
        streamer.close()
        await _sleep(0.01)
        assert len(streamer._tasks) == 2 and all(t.cancelled() for t in streamer._tasks)
        assert telegram.sessions[0].stopped == 1 and client.media_sessions == {}

    asyncio.run(run())


def test_close_does_not_stop_a_running_stream():
    size = 3 * 1024 * 1024

    class Session:
        async def send(self, request, timeout):
            await _sleep(0.01)
            return SimpleNamespace(bytes=bytes(max(0, min(request.limit, size - request.offset))))

    async def run():
        client = quiet(bot())
        client.media_sessions[4] = Session()
        streamer = ByteStreamer(client)
        file_id = SimpleNamespace(dc_id=4, media_id=1, file_size=size, access_hash=1, file_reference=b"", thumbnail_size="")
        body = await streamer.prefetch_stream(
            file_id, 0, 0, 0, 1024 * 1024, 3, 1024 * 1024, prefetch=1, parallelism=1, report_playback=False,
        )
        got = len(await anext(body))
        streamer.close()
        async for chunk in body:
            got += len(chunk)
        assert got == size

    asyncio.run(run())


def test_two_streams_share_what_they_download_at_the_same_time(monkeypatch):
    monkeypatch.setattr(custom_dl, "_RECENT_CHUNKS", BoundedDict(64))
    size, asked = 3 * 1024 * 1024, []

    class Session:
        async def send(self, request, timeout):
            asked.append(request.offset)
            await _sleep(0.05)
            return SimpleNamespace(bytes=bytes(size - request.offset if size - request.offset < request.limit else request.limit))

    async def run():
        streamers = [ByteStreamer(quiet(bot())) for _ in range(2)]
        file_id = SimpleNamespace(dc_id=4, media_id=1, file_size=size, access_hash=1, file_reference=b"", thumbnail_size="")

        async def open_stream(streamer):
            streamer.client.media_sessions[4] = Session()
            return await streamer.prefetch_stream(
                file_id, 0, 0, 0, 1024 * 1024, 3, 1024 * 1024, prefetch=3, parallelism=3, report_playback=False,
                chat_id=1, message_id=2, rewind_scope="t",
            )

        async def read(body):
            return sum([len(chunk) async for chunk in body])

        first, second = [await open_stream(s) for s in streamers]
        reading = asyncio.create_task(read(second))
        stopped = asyncio.create_task(read(first))
        await _sleep(0.02)
        stopped.cancel()  # the other one goes on
        assert await reading == size
        assert sorted(asked) == [0, 1024 * 1024, 2 * 1024 * 1024]
        assert not ByteStreamer._pending_page_reads

    asyncio.run(run())


def test_only_a_reader_that_goes_on_is_loaded_far_ahead():
    """A player opens every part of a split film; on a slow line the others must leave it to the part that plays."""
    size, asked = 40 * 1024 * 1024, []

    class Session:
        async def send(self, request, timeout):
            assert timeout >= 60  # pyrogram's own limit of 15 s is too short for a slow line
            asked.append(request.offset)
            await _sleep(0.001)
            return SimpleNamespace(bytes=bytes(request.limit))

    async def run():
        client = quiet(bot())
        client.media_sessions[4] = Session()
        streamer = ByteStreamer(client)
        file_id = SimpleNamespace(dc_id=4, media_id=1, file_size=size, access_hash=1, file_reference=b"", thumbnail_size="")
        body = await streamer.prefetch_stream(
            file_id, 0, 0, 0, 1024 * 1024, 40, 1024 * 1024, prefetch=2, parallelism=8, report_playback=False,
        )
        await anext(body)
        await _sleep(0.1)
        assert len(asked) <= 7
        for _ in range(15):
            await anext(body)
        await _sleep(0.1)
        assert len(asked) >= 28
        await body.aclose()
        streamer.close()

    asyncio.run(run())


# one streamer per client

def test_two_speed_tests_use_one_streamer(monkeypatch):
    made = []
    init = ByteStreamer.__init__

    def counting(self, *args, **kwargs):
        made.append(self)
        init(self, *args, **kwargs)

    async def properties(self, chat_id, message_id):
        raise RuntimeError("enough")

    monkeypatch.setattr(ByteStreamer, "__init__", counting)
    monkeypatch.setattr(ByteStreamer, "get_file_properties", properties)

    async def run():
        first, second = quiet(bot()), quiet(bot())
        for _ in range(2):
            assert (await custom_dl._speed_test_single_client(first, 1, 1, 1))["error"]
        assert len(made) == 1
        await custom_dl._speed_test_single_client(second, 1, 1, 1)  # the bot at this index was replaced
        assert len(made) == 2 and made[1].client is second
        for streamer in made:
            streamer.close()

    asyncio.run(run())


@pytest.mark.parametrize("same", [True, False])
def test_stop_client_removes_and_closes_the_streamer(monkeypatch, same):
    async def run():
        client = quiet(bot())

        async def stop():
            pass

        client.stop = stop
        monkeypatch.setitem(clients.multi_clients, 7, client)
        by_client = stream_routes._get_streamer(client, 7)
        other = by_client
        if not same:
            other = ByteStreamer(client, 7)
        await clients.stop_client(7)
        await _sleep(0.01)
        assert client not in stream_routes._streamer_by_client and 7 not in ByteStreamer._instances
        assert all(t.done() for s in (by_client, other) for t in s._tasks)
        assert all(s._tasks[0].cancelled() for s in (by_client, other))  # the endless cache cleaner
        await clients.stop_client(7)  # already gone

    asyncio.run(run())


def test_a_new_userbot_closes_the_old_streamer(monkeypatch):
    async def run():
        old_bot, new_bot = quiet(bot(is_bot=False)), quiet(bot(is_bot=False))
        monkeypatch.setattr(stream_routes.botmod, "Userbot", old_bot)
        old = stream_routes._get_userbot_streamer()
        assert stream_routes._get_userbot_streamer() is old
        await _sleep(0.01)
        monkeypatch.setattr(stream_routes.botmod, "Userbot", new_bot)
        new = stream_routes._get_userbot_streamer()
        await _sleep(0.01)
        assert new is not old and new.client is new_bot
        assert all(t.done() for t in old._tasks) and old._tasks[0].cancelled() and not new._tasks[0].done()
        new.close()

    asyncio.run(run())


# links

def url(route, identifier, token=None):
    return f"/{route}/{token or personal.addon_token()}/{identifier}/video.mkv"


def encoded(payload):
    return asyncio.run(encode_string(payload))


@pytest.fixture
def started(monkeypatch):
    """Stream starts that were recorded."""
    calls = []

    async def record(*args):
        calls.append(args)

    async def gone(fetch):
        raise FileNotFound("Message not found or empty")

    monkeypatch.setattr(stream_routes, "record_stream_start", record)
    monkeypatch.setattr(stream_routes, "_db_client", gone)
    return calls


BAD = ["garbage", "a", "0", "zzzzzzzzzzzzzzzz", "not-base62!", "%C3%A9"]
NOT_A_DICT = [[1, 2], 5, "text", None, True]
BAD_FIELDS = [
    {}, {"msg_id": 2}, {"chat_id": 1}, {"chat_id": 1, "msg_id": "x"},
    {"chat_id": 1, "msg_id": None}, {"chat_id": 1, "msg_id": [2]},
]


def is_refused(response):
    assert response.status_code == 400 and response.json()["detail"] == "Invalid stream id", response.text


@pytest.mark.parametrize("identifier", BAD)
def test_random_text_is_a_400(started, identifier):
    for route in ("dl", "edl"):
        is_refused(http.get(url(route, identifier), follow_redirects=False))
        assert http.head(url(route, identifier), follow_redirects=False).status_code == 400
    assert started == []


@pytest.mark.parametrize("payload", NOT_A_DICT)
def test_an_id_that_is_no_dict_is_a_400(started, payload):
    for route in ("dl", "edl"):
        is_refused(http.get(url(route, encoded(payload)), follow_redirects=False))
    assert started == []


@pytest.mark.parametrize("payload", BAD_FIELDS)
def test_a_dl_id_without_its_fields_is_a_400(started, payload):
    is_refused(http.get(url("dl", encoded(payload))))
    assert started == []


@pytest.mark.parametrize("msg_id", [2, "2"])
def test_a_deleted_message_stays_404(started, msg_id):
    link = url("dl", encoded({"chat_id": 1, "msg_id": msg_id}))
    assert http.get(link).status_code == 404 and http.head(link).status_code == 404


def test_a_wrong_token_is_refused_before_decoding(monkeypatch, started):
    decoded = []

    async def decode(value):
        decoded.append(value)
        return {}

    monkeypatch.setattr(stream_routes, "decode_string", decode)
    for route in ("dl", "edl"):
        assert http.get(url(route, "garbage", token="me"), follow_redirects=False).status_code == 403
    assert decoded == [] and started == []


@pytest.mark.parametrize("payload", [
    {"chat_id": 1, "msg_id": 2}, {"parts": []}, {"parts": [{"chat_id": 1, "msg_id": 2}]},
])
def test_edl_of_less_than_two_parts_goes_to_dl(payload):
    identifier = encoded(payload)
    response = http.get(url("edl", identifier), follow_redirects=False)
    assert response.status_code in (302, 307) and response.headers["location"] == url("dl", identifier)


# subtitles

@pytest.mark.parametrize("document, status", [
    (None, 404),
    (SimpleNamespace(file_size=10 * 1024 * 1024 + 1), 404),
    (SimpleNamespace(file_size=10 * 1024 * 1024), 200),
    (SimpleNamespace(file_size=3), 200),
])
def test_only_small_documents_are_downloaded_as_subtitles(monkeypatch, document, status):
    downloads = []

    class Client:
        async def get_messages(self, chat_id, msg_id):
            return SimpleNamespace(document=document, video="file")

        async def download_media(self, message, in_memory):
            downloads.append(message)
            return SimpleNamespace(getvalue=lambda: b"sub")

    async def db_client(fetch):
        streamer = SimpleNamespace(client=Client())
        return 0, streamer, await fetch(streamer)

    monkeypatch.setattr(stream_routes, "_db_client", db_client)
    monkeypatch.setitem(stream_routes.multi_clients, 0, Client())
    response = http.get(f"/sub/{personal.addon_token()}/{encoded({'chat_id': 1, 'msg_id': 2})}/a.srt")
    assert response.status_code == status
    assert len(downloads) == (status == 200)
    if status == 404:
        assert response.json()["detail"] == "Subtitle unavailable"


# malformed parts

PART = {"chat_id": 1, "msg_id": 2}
BAD_PARTS = [
    5, "text", "", None, True, {}, PART, [{}], [5], ["x"], [None], [[1, 2]],
    [{"msg_id": 2}], [{"chat_id": 1}], [{"chat_id": "abc", "msg_id": 2}], [{"chat_id": 1, "msg_id": "x"}],
    [{"chat_id": 0, "msg_id": 2}], [{"chat_id": 1, "msg_id": 0}], [{"chat_id": "0", "msg_id": 2}],
    [{"chat_id": None, "msg_id": 2}], [{"chat_id": 1, "msg_id": None}], [{"chat_id": 1, "msg_id": [2]}],
    [PART, {"chat_id": 1}], [{}, PART],
]


@pytest.mark.parametrize("extra", [{}, {"zip": True}])
@pytest.mark.parametrize("parts", BAD_PARTS)
def test_malformed_parts_are_a_400(started, parts, extra):
    identifier = encoded({"parts": parts, **extra})
    for route in ("dl", "edl"):
        is_refused(http.get(url(route, identifier), follow_redirects=False))
        assert http.head(url(route, identifier), follow_redirects=False).status_code == 400
    assert started == []


@pytest.mark.parametrize("chat_id", ["abc", 0, None])
def test_a_dl_id_with_no_chat_is_a_400(started, chat_id):
    identifier = encoded({"chat_id": chat_id, "msg_id": 2})
    is_refused(http.get(url("dl", identifier)))
    assert http.head(url("dl", identifier)).status_code == 400 and started == []


def test_empty_parts_stay_a_404_on_dl(started):
    identifier = encoded({"parts": []})
    assert http.get(url("dl", identifier)).status_code == 404
    assert http.head(url("dl", identifier)).status_code == 404


def test_parts_numbers_given_as_text_are_accepted(started):
    identifier = encoded({"parts": [{"chat_id": "1", "msg_id": "2"}]})
    assert http.get(url("dl", identifier)).status_code == 404  # the message is gone, the link is fine
    assert len(started) == 1


@pytest.mark.parametrize("archive, streamer", [(None, "virtual_media_streamer"), ("zip", "db_zip_media_streamer")])
def test_the_link_of_an_indexed_split_or_zip_file_still_plays(monkeypatch, started, archive, streamer):
    parts = [{"chat_id": 1, "msg_id": n, "part_number": n, "size": "1GB", "raw_size": 100} for n in (1, 2)]
    identifier = asyncio.run(Database._build_part_id_and_size(None, parts, archive))[0]
    served = []

    async def serve(**kw):
        served.append([p["msg_id"] for p in kw["parts_payload"]])
        return PlainTextResponse("played")

    async def no_playlist(*args):
        return None

    monkeypatch.setattr(stream_routes, streamer, serve)
    monkeypatch.setattr(stream_routes, "open_edl", no_playlist)
    assert http.get(url("dl", identifier)).text == "played"
    assert http.head(url("dl", identifier)).status_code == 200
    assert served == [[1, 2], [1, 2]] and len(started) == 1
    response = http.get(url("edl", identifier), follow_redirects=False)
    assert response.status_code in (302, 307) and response.headers["location"] == url("dl", identifier)


def test_what_was_asked_before_an_outage_is_asked_again_when_the_connection_is_back():
    from Backend.pyrofork import bot as pyrofork_bot
    old, new = SimpleNamespace(event=asyncio.Event()), SimpleNamespace(event=asyncio.Event())
    session = SimpleNamespace(results={1: old})

    async def stop():
        pass

    async def start():
        assert not old.event.is_set()
        session.results[2] = new

    session.stop, session.start = stop, start
    asyncio.run(pyrofork_bot._restart(session))
    assert old.event.is_set() and not new.event.is_set()


# extra clients

KIB = 1024
PIECES = 12


def media(media_id=1):
    return SimpleNamespace(dc_id=4, media_id=media_id, file_size=PIECES * KIB, access_hash=1,
                           file_reference=b"", thumbnail_size="")


class Pieces:
    """A media session that notes which pieces it was asked for."""

    def __init__(self):
        self.asked = []

    async def send(self, request, timeout):
        self.asked.append(request.offset // KIB)
        await _sleep(0.001)
        return SimpleNamespace(bytes=bytes([request.offset // KIB]) * request.limit)


def extra_client(opens, error=None):
    """A streamer with no session yet for DC 4; opening one waits for `opens`."""
    client = quiet(bot())
    del client.media_sessions[4]
    streamer = ByteStreamer(client)
    session = Pieces()

    async def open_session(dc_id):
        await opens.wait()
        if error:
            raise error
        return session

    streamer._open_media_session = open_session
    return streamer, session


async def stream_with(*extra_clients):
    client = quiet(bot())
    client.media_sessions[4] = main = Pieces()
    body = await asyncio.wait_for(ByteStreamer(client).prefetch_stream(
        media(), 0, 0, 0, KIB, PIECES, KIB, prefetch=1, parallelism=1, report_playback=False,
        extra_clients=list(extra_clients),
    ), 5)
    return body, main


WHOLE = b"".join(bytes([n]) * KIB for n in range(PIECES))


async def rest(body):
    return b"".join([chunk async for chunk in body])


def test_an_extra_client_with_an_open_session_joins_before_the_first_piece():
    async def run():
        streamer = ByteStreamer(quiet(bot()))
        streamer.client.media_sessions[4] = extra = Pieces()
        body, main = await stream_with((1, streamer, media()))
        assert not custom_dl._joining  # joined already, not in the background
        assert await rest(body) == WHOLE
        assert main.asked == list(range(0, PIECES, 2)) and extra.asked == list(range(1, PIECES, 2))

    asyncio.run(run())


def test_the_first_bytes_do_not_wait_for_a_session_that_never_opens():
    async def run():
        streamer, extra = extra_client(asyncio.Event())
        body, main = await stream_with((1, streamer, media()))
        assert await asyncio.wait_for(rest(body), 5) == WHOLE
        assert main.asked == list(range(PIECES)) and extra.asked == []
        assert len(custom_dl._joining) == 1 and len(streamer._tasks) == 2
        task = next(iter(custom_dl._joining))
        assert not task.done()  # the end of the stream does not cancel it
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not custom_dl._joining

    asyncio.run(run())


def test_an_extra_client_whose_session_opens_later_loads_later_pieces():
    async def run():
        opens = asyncio.Event()
        streamer, extra = extra_client(opens)
        body, main = await stream_with((1, streamer, media()))
        first = await asyncio.wait_for(anext(body), 5)
        opens.set()
        assert first + await rest(body) == WHOLE
        assert extra.asked and min(extra.asked) > 0
        assert sorted(main.asked + extra.asked) == list(range(PIECES))
        assert streamer.client.media_sessions[4] is extra and not custom_dl._joining

    asyncio.run(run())


@pytest.mark.parametrize("after_the_stream", [False, True])
def test_an_extra_client_whose_session_fails_only_warns(monkeypatch, after_the_stream):
    warnings, unhandled = [], []
    monkeypatch.setattr(custom_dl.LOGGER, "warning", lambda *args, **kwargs: warnings.append(args))

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: unhandled.append(context))
        opens = asyncio.Event()
        streamer, extra = extra_client(opens, OSError("no session"))
        body, main = await stream_with((1, streamer, media()))
        got = await asyncio.wait_for(anext(body), 5)
        if not after_the_stream:
            opens.set()
        got += await rest(body)
        opens.set()
        await _sleep(0.01)
        gc.collect()
        assert got == WHOLE and main.asked == list(range(PIECES)) and extra.asked == []
        assert not custom_dl._joining

    asyncio.run(run())
    assert len(warnings) == 1 and warnings[0][0].startswith("Skipping extra client")
    assert unhandled == []


@pytest.mark.parametrize("is_open", [True, False])
def test_an_extra_client_with_other_media_never_joins(is_open):
    async def run():
        opens = asyncio.Event()
        opens.set()
        streamer, extra = extra_client(opens)
        if is_open:
            streamer.client.media_sessions[4] = extra
        body, main = await stream_with((1, streamer, media(media_id=2)))
        await _sleep(0.01)
        assert await rest(body) == WHOLE
        assert main.asked == list(range(PIECES)) and extra.asked == [] and not custom_dl._joining

    asyncio.run(run())


# one late opening per bot and DC


async def late_bot(opens, error=None):
    """Like extra_client, but its prewarm is over first: `calls` counts only what streams open."""
    client = quiet(bot())
    streamer = ByteStreamer(client)
    await _sleep(0.01)
    del client.media_sessions[4]
    session, calls = Pieces(), []

    async def open_session(dc_id):
        calls.append(dc_id)
        await opens.wait()
        if error:
            raise error
        return session

    streamer._open_media_session = open_session
    return streamer, session, calls


def catch_unhandled():
    unhandled = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: unhandled.append(context))
    return unhandled


def test_streams_that_wait_share_one_opening_and_all_get_the_bot():
    async def run():
        opens = asyncio.Event()
        streamer, extra, calls = await late_bot(opens)
        streams = [await stream_with((1, streamer, media())) for _ in range(3)]
        firsts = [await asyncio.wait_for(anext(body), 5) for body, _ in streams]
        assert calls == [4] and len(custom_dl._joining) == 3 and list(streamer._opening) == [4]
        opens.set()
        await _sleep(0.01)
        assert not custom_dl._joining and streamer._opening == {}
        for first, (body, main) in zip(firsts, streams):
            assert first + await rest(body) == WHOLE
            assert len(main.asked) < PIECES  # the late bot took some of this stream's pieces
        assert calls == [4] and extra.asked and streamer.client.media_sessions[4] is extra

    asyncio.run(run())


def test_a_failed_opening_is_not_tried_again_for_those_that_waited(monkeypatch):
    warnings = []
    monkeypatch.setattr(custom_dl.LOGGER, "warning", lambda *args, **kwargs: warnings.append(args))

    async def run():
        unhandled = catch_unhandled()
        opens = asyncio.Event()
        streamer, extra, calls = await late_bot(opens, OSError("no session"))
        streams = [await stream_with((1, streamer, media())) for _ in range(3)]
        await _sleep(0.01)
        opens.set()
        await _sleep(0.01)
        assert calls == [4]
        assert len(warnings) == 3 and all(w[0].startswith("Skipping extra client") for w in warnings)
        assert not custom_dl._joining and streamer._opening == {}
        for body, main in streams:
            assert await rest(body) == WHOLE and main.asked == list(range(PIECES))
        assert extra.asked == [] and 4 not in streamer.client.media_sessions

        body, _ = await stream_with((1, streamer, media()))  # a later stream tries again
        await _sleep(0.01)
        assert calls == [4, 4] and len(warnings) == 4
        assert await rest(body) == WHOLE
        gc.collect()
        assert unhandled == []

    asyncio.run(run())


@pytest.mark.parametrize("how", ["close", "stop_client"])
def test_stopping_the_bot_ends_its_opening(monkeypatch, how):
    telegram = Telegram(monkeypatch)

    async def run():
        unhandled = catch_unhandled()
        client = quiet(bot())
        streamer = ByteStreamer(client, 7)
        await _sleep(0.01)
        del client.media_sessions[4]
        telegram.gate = asyncio.Event()  # never set: the session stays half open

        async def stop():
            pass

        client.stop = stop
        monkeypatch.setitem(clients.multi_clients, 7, client)
        streams = [await stream_with((1, streamer, media())) for _ in range(2)]
        await _sleep(0.01)
        assert len(telegram.sessions) == 1 and telegram.sessions[0].stopped == 0

        async def end():
            if how == "close":
                streamer.close()
            else:
                await clients.stop_client(7)

        await end()
        await _sleep(0.01)
        assert telegram.sessions[0].stopped == 1
        assert len(telegram.sessions) == 1 and client.media_sessions == {1: "warm", 2: "warm", 5: "warm"}
        assert not custom_dl._joining and streamer._opening == {}
        await end()  # a second time is fine
        for body, main in streams:
            assert await rest(body) == WHOLE and main.asked == list(range(PIECES))
        gc.collect()
        assert unhandled == []

    asyncio.run(run())


def test_a_cancelled_waiter_leaves_the_opening_to_the_others():
    async def run():
        unhandled = catch_unhandled()
        opens = asyncio.Event()
        streamer, extra, calls = await late_bot(opens)
        one, one_main = await stream_with((1, streamer, media()))
        cancelled = next(iter(custom_dl._joining))
        two, two_main = await stream_with((1, streamer, media()))
        await _sleep(0.01)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        assert cancelled.cancelled() and not streamer._opening[4].done()
        opens.set()
        await _sleep(0.01)
        assert await rest(one) == WHOLE and one_main.asked == list(range(PIECES))
        assert await rest(two) == WHOLE and len(two_main.asked) < PIECES
        assert calls == [4] and streamer.client.media_sessions[4] is extra and not custom_dl._joining
        gc.collect()
        assert unhandled == []

    asyncio.run(run())


def test_the_end_of_a_stream_leaves_the_opening_for_the_next_one():
    async def run():
        opens = asyncio.Event()
        streamer, extra, calls = await late_bot(opens)
        body, _ = await stream_with((1, streamer, media()))
        assert await rest(body) == WHOLE
        assert not streamer._opening[4].done() and len(custom_dl._joining) == 1
        opens.set()
        await _sleep(0.01)
        assert calls == [4] and streamer.client.media_sessions[4] is extra
        assert streamer._opening == {} and not custom_dl._joining

    asyncio.run(run())


def test_a_session_stored_meanwhile_is_used_without_waiting_for_the_opening():
    async def run():
        streamer, _, calls = await late_bot(asyncio.Event())  # the late opening never ends
        waiting, _ = await stream_with((1, streamer, media()))
        await _sleep(0.01)
        streamer.client.media_sessions[4] = warm = Pieces()  # what the prewarm does
        body, main = await stream_with((1, streamer, media()))
        assert len(custom_dl._joining) == 1  # only the earlier stream still waits
        assert await asyncio.wait_for(rest(body), 5) == WHOLE
        assert main.asked == list(range(0, PIECES, 2)) and warm.asked == list(range(1, PIECES, 2))
        assert calls == [4]
        assert await rest(waiting) == WHOLE
        streamer.close()
        await _sleep(0.01)
        assert not custom_dl._joining and streamer._opening == {}

    asyncio.run(run())


def test_each_dc_of_a_bot_has_its_own_opening(monkeypatch):
    telegram = Telegram(monkeypatch)

    async def run():
        client = quiet(bot())
        streamer = ByteStreamer(client)
        await _sleep(0.01)
        client.media_sessions.clear()
        telegram.gate = asyncio.Event()
        waiting = [asyncio.create_task(streamer._late_session(SimpleNamespace(dc_id=dc))) for dc in (4, 5, 4, 5)]
        await _sleep(0.01)
        assert sorted(streamer._opening) == [4, 5] and len(streamer._tasks) == 2
        telegram.gate.set()
        got = await asyncio.gather(*waiting)
        assert got[0] is got[2] is client.media_sessions[4] and got[1] is got[3] is client.media_sessions[5]
        assert len(telegram.sessions) == 2 and streamer._opening == {}
        streamer.close()

    asyncio.run(run())
