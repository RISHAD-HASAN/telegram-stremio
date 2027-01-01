"""Saving, merging and looking up titles does not lose or mix up files. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from Backend.config import Telegram
from Backend.fastapi.routes import api_routes
from Backend.helper import custom_dl, database, pyro, scan_manager, subtitles, task_manager
from Backend.helper.database import Database
from Backend.helper.metadata.providers import cinemeta, tvdb
from Backend.helper.settings_manager import Settings, SettingsManager


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(database, "SAVE_SECONDS", 0)
    SettingsManager._current = Settings({"replace_mode": False, "duplicate_protection": False})
    client = AsyncMongoMockClient()
    db = Database.__new__(Database)
    db.current_db_index = 1
    db.dbs = {"tracking": client["tracking"], "storage_1": client["library"]}
    return db


def info(kind, imdb, tmdb, id="a"):
    base = dict.fromkeys(["description", "poster", "backdrop", "logo", "runtime", "episode_title", "episode_backdrop",
                          "episode_overview", "episode_released"], "")
    return {**base, "media_type": kind, "title": "Same", "year": 2020, "imdb_id": imdb, "tmdb_id": tmdb, "rate": 0,
            "genres": [], "cast": [], "quality": "1080p", "encoded_string": id, "season_number": 1, "episode_number": 1}


def save(db, metadata, msg_id=1):
    return db.insert_media(metadata, channel=1, msg_id=msg_id, size="1GB", name=f"{msg_id}.mkv")


def titles(db, kind):
    return db.dbs["storage_1"][kind].find({}).to_list(None)


@pytest.mark.parametrize("kind, first, second, count", [
    ("movie", "tt1", "tt2", 2),  # a remake or a namesake
    ("movie", "tg1", "tt2", 1),  # the first one had no IMDb id
    ("movie", "tt1", "tg2", 1),
    ("tv", "tt1", "tt2", 1),  # sources disagree on the id of a show
])
def test_same_name_and_year(db, kind, first, second, count):
    async def run():
        await save(db, info(kind, first, 1, "a"), 1)
        await save(db, info(kind, second, 2, "b"), 2)
        return await titles(db, kind)

    assert len(asyncio.run(run())) == count


@pytest.mark.parametrize("split", [False, True])
def test_a_file_filed_twice_is_deleted_with_its_last_title(db, monkeypatch, split):
    gone = []

    async def delete_message(chat_id, msg_id):
        gone.append((chat_id, msg_id))
    monkeypatch.setattr(database, "delete_message", delete_message)

    async def run():
        file = await scan_manager.encode_string({"chat_id": 1, "msg_id": 7})
        part = {"group_key": "k", "part_number": 1} if split else {}
        await save(db, {**info("tv", "tt1", 1, file), **part}, 7)  # the wrong match
        await save(db, {**info("movie", "tt2", 2, file), **part}, 7)
        await db.delete_document("tv", 1, 1)
        await asyncio.sleep(0.1)  # the delete runs as its own task
        assert gone == [] and len(await titles(db, "movie")) == 1 and await titles(db, "tv") == []
        await db.delete_document("movie", 2, 1)
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert gone == [(-1001, 7)]


def test_a_file_of_two_episodes_is_deleted_with_the_last_one(db, monkeypatch):
    gone = []

    async def delete_message(chat_id, msg_id):
        gone.append(msg_id)
    monkeypatch.setattr(database, "delete_message", delete_message)

    async def run():
        file = await scan_manager.encode_string({"chat_id": 1, "msg_id": 7})
        for episode in (1, 2):
            await save(db, {**info("tv", "tt1", 1, file), "episode_number": episode}, 7)
        for episode in (1, 2):
            assert gone == []
            assert await db.delete_tv_episode(1, 1, 1, episode)
            await asyncio.sleep(0.1)

    asyncio.run(run())
    assert gone == [7]


@pytest.mark.parametrize("login, deleted", [(True, []), (False, [(-1001, [7])])])
def test_login_mode_never_deletes_from_telegram(db, monkeypatch, login, deleted):
    gone = []

    async def delete_chunk(client, label, chat_id, ids):
        gone.append((chat_id, ids))
        return []
    monkeypatch.setattr(Telegram, "LOGIN_MODE", login)
    monkeypatch.setattr(task_manager, "_bot_pool", lambda: [("bot", None)])
    monkeypatch.setattr(task_manager, "_delete_chunk", delete_chunk)

    async def run():
        await save(db, info("movie", "tt2", 2, await scan_manager.encode_string({"chat_id": 1, "msg_id": 7})), 7)
        await db.delete_document("movie", 2, 1)
        await asyncio.sleep(0.1)  # the delete runs as its own task
        assert await titles(db, "movie") == []

    asyncio.run(run())
    assert gone == deleted


def test_a_failed_merge_keeps_the_files(db, monkeypatch):
    async def fail(*args, **kw):
        raise ConnectionError

    async def run():
        await save(db, info("movie", "tt1", 1, "a"), 1)
        await save(db, info("movie", "tt2", 2, "b"), 2)
        monkeypatch.setattr(type(db.dbs["storage_1"]["movie"]), "replace_one", fail)
        with pytest.raises(ConnectionError):
            await db.replace_media_metadata("movie", 1, 1, {"tmdb_id": 2, "imdb_id": "tt2"})
        return await titles(db, "movie")

    assert {f["id"] for doc in asyncio.run(run()) for f in doc["telegram"]} == {"a", "b"}


def test_a_post_that_arrives_during_a_scan_is_stored_once(db, monkeypatch):
    async def lookup(name, channel, msg_id, **kw):
        found = info("movie", "tt1", 1, await scan_manager.encode_string({"chat_id": channel, "msg_id": msg_id}))
        await save(db, found, msg_id)  # the receiver was faster
        return found

    monkeypatch.setattr(scan_manager, "metadata", lookup)
    monkeypatch.setattr(scan_manager, "is_skip_channel", lambda message: False)
    manager = scan_manager.ScanManager()
    manager._db = db
    video = SimpleNamespace(file_name="Same 2020.mkv", file_size=10, width=0, height=0, duration=0)
    message = SimpleNamespace(id=5, video=video, document=None, animation=None, caption=None)

    async def run():
        await manager._process_message(None, message, -1001, known_existing=set())
        return await titles(db, "movie")

    assert [len(doc["telegram"]) for doc in asyncio.run(run())] == [1]


def test_an_unknown_title_is_not_a_server_error(db, monkeypatch):
    monkeypatch.setattr(api_routes, "db", db)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api_routes.delete_movie_quality_api(9, 1, "x"))
    assert error.value.status_code == 404


def test_subtitles_of_a_special(db, monkeypatch):
    async def show(*args):
        return {"imdb_id": "tt1", "media_type": "tv"}

    monkeypatch.setattr(subtitles, "fetch_tv_metadata", show)
    monkeypatch.setattr(subtitles, "db", db)

    async def run():
        assert await subtitles.ingest_subtitle("Show S00E01 English.srt", 1, 2)
        return await subtitles.get_subtitles_for("tt1", "tv", 0, 1), await subtitles.get_subtitles_for("tt1", "tv", 1, 1)

    special, other = asyncio.run(run())
    assert len(special) == 1 and not other


def test_tvdb_episode_on_a_later_page(monkeypatch):
    async def get(path, params):
        first = params["page"] * 500 + 1
        return {"data": {"episodes": [{"seasonNumber": 1, "number": n} for n in range(first, first + 500)]},
                "links": {"next": None if params["page"] else "more"}}

    monkeypatch.setattr(tvdb, "_get", get)
    assert asyncio.run(tvdb.episode_by_number(-1, 1, 700))["number"] == 700


def test_a_missing_tmdb_id_is_not_the_imdb_number():
    assert cinemeta.build_movie_payload({}, "tt0388629", "Film", None, None)["tmdb_id"] < 0
    assert cinemeta.build_movie_payload({"moviedb_id": 5}, "tt0388629", "Film", None, None)["tmdb_id"] == 5


def test_a_video_thumbnail_stays_on_this_server():
    message = SimpleNamespace(video=SimpleNamespace(cover=None, video_cover=None, thumbs=["t"]), document=None, video_cover=None)
    found = {"media_type": "tv", "episode_backdrop": ""}
    pyro.apply_video_thumb_to_metadata(found, message, "abc")
    assert found["episode_backdrop"] == "/thumb/abc"


def test_the_speed_test_of_a_small_file_ends(monkeypatch):
    size = 20 * 1024 * 1024

    class Session:
        async def send(self, request):
            await asyncio.sleep(0)
            return SimpleNamespace(bytes=bytes(max(0, min(request.limit, size - request.offset))))

    class Streamer:
        _instances = {}

        def __init__(self, client, client_index=-1):
            pass

        async def get_file_properties(self, *args):
            pass

        async def _get_media_session(self, file_id):
            return Session()

        async def _get_location(file_id):
            pass

    monkeypatch.setattr(custom_dl, "ByteStreamer", Streamer)
    monkeypatch.setattr(custom_dl.raw.functions.upload, "GetFile", lambda location, offset, limit: SimpleNamespace(offset=offset, limit=limit))
    result = asyncio.run(asyncio.wait_for(custom_dl._speed_test_single_client(None, 0, 1, 1), 10))
    assert result["bytes_downloaded"] == size and result["error"] is None
