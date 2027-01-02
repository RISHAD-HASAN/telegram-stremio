"""The library's quick lookups give the same answers as before. Run: python -m pytest tests"""

import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.config import Telegram
from Backend.helper.database import Database
from Backend.helper.encrypt import encode_string
from Backend.helper.scan_manager import ScanManager

CHAT = 1234


@pytest.fixture
def library():
    db = Database()
    db.dbs = {"storage_1": AsyncMongoMockClient()["storage_1"]}
    db.current_db_index = 1
    return db


async def fill(db):
    async def post(msg_id, chat=CHAT):
        return {"id": await encode_string({"chat_id": chat, "msg_id": msg_id}), "name": f"The.River (2001) {msg_id}.mkv"}

    async def split(*msg_ids, chat=CHAT):
        return {"id": "split", "name": "split.mkv", "parts": [{"chat_id": chat, "msg_id": i} for i in msg_ids]}

    store = db.dbs["storage_1"]
    await store["movie"].insert_one({"tmdb_id": 1, "title": "Dark River Night", "telegram": [await post(1), await split(2, 3)]})
    await store["movie"].insert_one({"tmdb_id": 2, "title": "No files"})
    await store["tv"].insert_one({"tmdb_id": 3, "title": "Empire", "seasons": [
        {"season_number": 1, "episodes": [{"episode_number": 1, "telegram": [await post(4), await post(5, chat=99)]},
                                          {"episode_number": 2, "telegram": [await split(6, 7), await split(8, chat=99)]}]}]})


@pytest.mark.parametrize("login_mode", [True, False])
def test_a_scan_finds_which_posts_it_already_has(library, monkeypatch, login_mode):
    monkeypatch.setattr(Telegram, "LOGIN_MODE", login_mode)
    manager = ScanManager()
    manager.bind_db(library)

    async def run():
        await fill(library)
        known = await manager._stream_ids_exist_bulk(CHAT, range(1, 12))
        one_by_one = {i for i in range(1, 12) if await manager._stream_id_exists(CHAT, i)}
        return known, one_by_one, await manager._stream_ids_exist_bulk(CHAT, [])

    assert asyncio.run(run()) == ({1, 2, 3, 4, 6, 7}, {1, 2, 3, 4, 6, 7}, set())


@pytest.mark.parametrize("words, found", [
    ("dark night", {1}),  # words in between are skipped
    ("night dark", set()),
    ("RIVER", {1, 3}),  # a title, and a file name inside a show
    ("(2001)", {1, 3}),  # not read as a pattern
    ("(", {1, 3}),
    ("zzz", set()),
    ("  ", set()),
])
def test_search(library, words, found):
    async def run():
        await fill(library)
        return await library.search_documents(words, 1, 20)

    result = asyncio.run(run())
    assert {doc["tmdb_id"] for doc in result["results"]} == found and result["total_count"] == len(found)


def test_a_finished_stream_is_counted_but_not_kept(library):
    library.dbs["tracking"] = AsyncMongoMockClient()["tracking"]

    async def run():
        await library.log_stream_stats({"end_ts": 1_800_000_000, "meta": {"token": "t", "title": "Empire", "user_name": "Me"}})
        await library.log_stream_stats({"meta": {}})
        return await library.dbs["tracking"]["user_activity"].find_one({"_id": "t"}), await library.dbs["tracking"].list_collection_names()

    activity, collections = asyncio.run(run())
    assert (activity["streams"], activity["last_title"], activity["name"]) == (1, "Empire", "Me")
    assert collections == ["user_activity"]
