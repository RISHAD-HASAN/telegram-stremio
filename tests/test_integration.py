"""Streaming, the library, the admin API and the lookups work together. Run: python -m pytest tests"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from Backend.config import Telegram
from Backend.fastapi.main import app
from Backend.fastapi.routes import api_routes, stream_routes, stremio_routes
from Backend.helper import custom_dl, database, session_auth, subtitles
from Backend.helper.custom_dl import ByteStreamer
from Backend.helper.database import Database
from Backend.helper.encrypt import decode_string, encode_string
from Backend.helper.metadata import common
from Backend.helper.personal import addon_token
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.pyrofork import bot as botmod
from Backend.pyrofork import clients
from Backend.pyrofork.plugins import receiver

http = TestClient(app)  # no `with`: startup (database, Telegram) must not run
SECRET = "c" * 64


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    SettingsManager._current = Settings(
        {"session_secret": SECRET, "replace_mode": False, "duplicate_protection": False, "auth_channels": ["-1001"]})
    monkeypatch.setattr(ByteStreamer, "_instances", {})
    monkeypatch.setattr(stream_routes, "_streamer_by_client", {})
    monkeypatch.setattr(clients, "_streamer_by_client", stream_routes._streamer_by_client)
    monkeypatch.setattr(stream_routes, "_userbot_streamer", None)


# ---- speed test, streaming and stopping a bot ------------------------------

class Client:
    """A bot whose media sessions are already open and answer every read with a few bytes."""

    def __init__(self):
        async def send(request):
            return SimpleNamespace(bytes=b"x" * 16)

        session = SimpleNamespace(send=send)
        self.media_sessions = {dc: session for dc in (1, 2, 4, 5)}

    async def stop(self):
        pass


@pytest.fixture
def made(monkeypatch):
    """Every ByteStreamer built during the test."""
    streamers = []
    init = ByteStreamer.__init__

    def record(self, *args, **kwargs):
        init(self, *args, **kwargs)
        streamers.append(self)

    async def properties(self, chat_id, msg_id):
        return SimpleNamespace(dc_id=4)

    async def location(file_id):
        return None

    monkeypatch.setattr(ByteStreamer, "__init__", record)
    monkeypatch.setattr(ByteStreamer, "get_file_properties", properties)
    monkeypatch.setattr(ByteStreamer, "_get_location", staticmethod(location))
    monkeypatch.setattr(custom_dl.raw.functions.upload, "GetFile", lambda **kwargs: kwargs)
    return streamers


def pool(monkeypatch, *ids):
    running = {i: Client() for i in ids}
    monkeypatch.setattr(api_routes, "multi_clients", running)
    monkeypatch.setattr(custom_dl, "multi_clients", running)
    monkeypatch.setattr(clients, "multi_clients", running)
    return running


async def panel_speed_test():
    quality = await encode_string({"chat_id": 1, "msg_id": 7})
    response = await api_routes.speed_test_stream_api(quality, 1, 1, "movie")
    events = [json.loads(chunk[6:]) async for chunk in response.body_iterator]
    results = [e["data"] for e in events if e["type"] == "result"]
    assert events[-1]["type"] == "done" and all(r["error"] is None for r in results), events
    return results


async def stop(client_id):
    await clients.stop_client(client_id)
    await asyncio.sleep(0.05)


def test_speed_test_and_streams_share_one_streamer_per_warmed_bot(monkeypatch, made):
    async def run():
        running = pool(monkeypatch, 0, 1)
        for index, client in running.items():
            stream_routes._get_streamer(client, index)  # as warm_streamers does at startup
        await panel_speed_test()
        await panel_speed_test()
        assert len(made) == 2
        for index in (0, 1):
            client = running[index]
            await stop(index)
            assert client not in stream_routes._streamer_by_client and index not in ByteStreamer._instances
        assert all(task.done() for streamer in made for task in streamer._tasks)

    asyncio.run(run())


def test_stopping_a_bot_added_while_running_ends_all_its_tasks(monkeypatch, made):
    """reload_multi_token_clients does not warm new bots, so the speed test can be the first to use one."""

    async def run():
        running = pool(monkeypatch, 0, 1)
        stream_routes._get_streamer(running[0], 0)
        added = running[1]
        await panel_speed_test()
        stream_routes._get_streamer(added, 1)  # the first stream the new bot serves
        await stop(1)
        theirs = [s for s in made if s.client is added]
        left = [task for s in theirs for task in s._tasks if not task.done()]
        for streamer in made:
            streamer.close()
        assert not left, f"{len(theirs)} streamers for one bot, {len(left)} task(s) still running after stop_client"

    asyncio.run(run())


def test_a_bot_first_used_by_a_speed_test_keeps_that_one_streamer(monkeypatch, made):
    async def run():
        added = pool(monkeypatch, 1)[1]
        await panel_speed_test()
        streamer = stream_routes._get_streamer(added, 1)
        assert stream_routes._get_streamer(added, 1) is streamer
        assert made == [streamer]
        assert stream_routes._streamer_by_client[added] is streamer is ByteStreamer._instances[1]
        await stop(1)
        assert added not in stream_routes._streamer_by_client and 1 not in ByteStreamer._instances
        assert all(task.done() for task in streamer._tasks)

    asyncio.run(run())


def test_the_streamer_of_another_client_at_that_index_is_not_reused(made):
    async def run():
        old, new = Client(), Client()
        stale = ByteStreamer(old, 1)
        streamer = stream_routes._get_streamer(new, 1)
        assert streamer is not stale and streamer.client is new
        assert stream_routes._get_streamer(new, 1) is streamer
        assert made == [stale, streamer]
        assert stream_routes._streamer_by_client == {new: streamer} and ByteStreamer._instances[1] is streamer
        for each in made:
            each.close()

    asyncio.run(run())


def test_a_refused_userbot_leaves_the_reads_to_the_bots(monkeypatch, made):
    class Refused:
        is_connected = False

        async def start(self):
            raise ConnectionError("refused")

    async def run():
        SettingsManager._current = Settings({"default_streaming": "userbot"})
        running = pool(monkeypatch, 0)
        monkeypatch.setattr(stream_routes, "multi_clients", running)
        monkeypatch.setattr(Telegram, "LOGIN_MODE", False)
        monkeypatch.setattr(botmod, "Userbot", None)
        monkeypatch.setattr(botmod, "build_userbot", lambda session: setattr(botmod, "Userbot", Refused()))
        await session_auth._activate("stored")

        async def fetch(streamer):
            return streamer.client

        index, _, client = await stream_routes._db_client(fetch)
        assert index == 0 and client is running[0] and len(made) == 1
        made[0].close()

    asyncio.run(run())


# ---- library ids and the links made from them ------------------------------

@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(database, "SAVE_SECONDS", 0)
    lock = asyncio.Lock()
    for module in (database, receiver):
        monkeypatch.setattr(module, "library_lock", lock)

    async def delete_message(chat_id, msg_id):
        pass

    monkeypatch.setattr(database, "delete_message", delete_message)
    client = AsyncMongoMockClient()
    db = Database.__new__(Database)
    db.current_db_index = 1
    db.dbs = {"tracking": client["tracking"], "storage_1": client["library"]}
    monkeypatch.setattr(receiver, "db", db)
    return db


def info(file, kind="movie", **extra):
    base = dict.fromkeys(["description", "poster", "backdrop", "logo", "runtime", "episode_title", "episode_backdrop",
                          "episode_overview", "episode_released"], "")
    return {**base, "media_type": kind, "title": "Same", "year": 2020, "imdb_id": "tt1", "tmdb_id": 1, "rate": 0,
            "genres": [], "cast": [], "quality": "1080p", "encoded_string": file, "season_number": 1,
            "episode_number": 1, **extra}


async def save(db, msg_id, **meta):
    file = await encode_string({"chat_id": 1, "msg_id": msg_id})
    assert await db.insert_media(info(file, **meta), channel=1, msg_id=msg_id, size="1GB",
                                 name=f"Same.2020.1080p.{msg_id}.mkv", raw_size=100)
    return file


async def qualities(db, kind="movie"):
    found = []
    for doc in await db.dbs["storage_1"][kind].find({}).to_list(None):
        if kind == "movie":
            found += doc["telegram"]
        else:
            found += [q for s in doc["seasons"] for e in s["episodes"] for q in e["telegram"]]
    return found


@pytest.fixture
def served(monkeypatch):
    """What /dl hands to each streamer."""
    calls = []
    for name in ("media_streamer", "virtual_media_streamer", "db_zip_media_streamer"):
        def fake(name=name):
            async def streamer(**kwargs):
                from fastapi.responses import PlainTextResponse
                calls.append((name, kwargs))
                return PlainTextResponse("ok")
            return streamer

        monkeypatch.setattr(stream_routes, name, fake())

    async def record(*args):
        pass

    monkeypatch.setattr(stream_routes, "record_stream_start", record)
    return calls


@pytest.mark.parametrize("group_key, streamer", [
    ("1:1080p:same.zip", "db_zip_media_streamer"),
    ("1:1080p:same.mkv", "virtual_media_streamer"),
])
def test_the_link_of_a_split_file_that_lost_a_part_still_plays(db, served, group_key, streamer):
    async def run():
        for n in (1, 2, 3):
            await save(db, n, group_key=group_key, part_number=n)
        assert await db.remove_media_part(1, 2)
        return (await qualities(db))[0]["id"]

    file = asyncio.run(run())
    assert http.get(f"/dl/{addon_token()}/{file}/video.mkv").status_code == 200
    name, kwargs = served[0]
    assert name == streamer
    assert [p["msg_id"] for p in kwargs["parts_payload"]] == [1, 3]


def test_a_split_file_left_with_one_part_redirects_edl_to_dl(db):
    async def run():
        for n in (1, 2):
            await save(db, n, group_key="1:1080p:same.mkv", part_number=n)
        assert await db.remove_media_part(1, 2)
        return (await qualities(db))[0]["id"]

    file = asyncio.run(run())
    response = http.get(f"/edl/{addon_token()}/{file}/video.mkv", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == f"/dl/{addon_token()}/{file}/video.mkv"


def test_the_link_of_an_indexed_file_is_served(db, served):
    file = asyncio.run(save(db, 7))
    assert http.get(f"/dl/{addon_token()}/{file}/video.mkv").status_code == 200
    name, kwargs = served[0]
    assert (name, kwargs["chat_id"], kwargs["msg_id"]) == ("media_streamer", -1001, 7)


def test_a_delete_while_a_file_is_indexed_loses_neither_change(db, monkeypatch):
    collection = type(db.dbs["storage_1"]["movie"])
    for name in ("find_one", "replace_one"):
        real = getattr(collection, name)

        async def slow(self, *args, _real=real, **kw):
            await asyncio.sleep(0.02)  # a real database gives up the event loop, mongomock does not
            result = await _real(self, *args, **kw)
            await asyncio.sleep(0.02)
            return result

        monkeypatch.setattr(collection, name, slow)

    async def run():
        first = await save(db, 1)
        await save(db, 2)
        file = await encode_string({"chat_id": 1, "msg_id": 3})
        item = (info(file), 1, 3, "1GB", 100, "Same.2020.1080p.3.mkv")
        await asyncio.wait_for(asyncio.gather(receiver._index_queued(item), db.delete_media_by_stream_id(first)), 5)
        return [q["name"] for q in await qualities(db)]

    assert sorted(asyncio.run(run())) == ["Same.2020.1080p.2.mkv", "Same.2020.1080p.3.mkv"]


def test_episode_zero_from_indexing_to_the_player(db, monkeypatch):
    monkeypatch.setattr(subtitles, "db", db)
    monkeypatch.setattr(stremio_routes, "db", db)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)

    async def run():
        await save(db, 1, kind="tv", episode_number=0)
        await save(db, 2, kind="tv", episode_number=1)  # a second save must not renumber episode 0
        for episode, msg_id in ((0, 8), (1, 9)):
            await subtitles.manual_ingest_subtitle("tt1", "tv", 1, episode, "eng", "1001", msg_id, "a.srt")
        episodes = (await db.dbs["storage_1"]["tv"].find_one({}))["seasons"][0]["episodes"]
        return episodes, await stremio_routes.get_subtitles("t", "series", "tt1:1:0", None, {})

    episodes, reply = asyncio.run(run())
    assert sorted(e["episode_number"] for e in episodes) == [0, 1]
    assert [s["id"] for s in reply["subtitles"]] == ["tg-8"]


# ---- an edited caption and the lookup cache --------------------------------

def test_an_edit_whose_lookup_was_empty_moves_the_file_once_the_lookup_works(db, monkeypatch):
    monkeypatch.setattr(common, "_INFLIGHT", {})
    monkeypatch.setattr(receiver, "file_queue", asyncio.Queue())
    monkeypatch.setattr(receiver, "_seen_events", {})
    now = [1000.0]
    monkeypatch.setattr(common.time, "monotonic", lambda: now[0])
    store, answers = {}, [None]

    async def metadata(title, channel, msg_id, override_id=None, **kwargs):
        async def produce():
            return answers.pop(0)

        found = await common.cached_call(store, override_id, "test", produce)
        return found and info(await encode_string({"chat_id": channel, "msg_id": msg_id}), **found)

    monkeypatch.setattr(receiver, "metadata", metadata)
    post = SimpleNamespace(
        id=1, chat=SimpleNamespace(id=-1001), caption="Other https://www.imdb.com/title/tt0000002/", video=None,
        animation=None, document=SimpleNamespace(file_name="Same.2020.1080p.mkv", file_size=100,
                                                 mime_type="video/x-matroska"))

    async def run():
        await save(db, 1)
        await receiver.file_edited_handler(None, post)
        assert len(await qualities(db)) == 1 and receiver.file_queue.empty()
        answers.append({"imdb_id": "tt0000002", "tmdb_id": 2, "title": "Other"})
        now[0] += common.EMPTY_RESULT_SECONDS + 1
        receiver._seen_events.clear()  # the dedup window has passed too
        await receiver.file_edited_handler(None, post)
        assert receiver.file_queue.qsize() == 1
        await receiver._index_queued(receiver.file_queue.get_nowait())
        docs = await db.dbs["storage_1"]["movie"].find({}).to_list(None)
        return [(d["imdb_id"], len(d["telegram"])) for d in docs]

    assert asyncio.run(run()) == [("tt0000002", 1)]
