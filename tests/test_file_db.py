"""Login mode's library file keeps every change. Run: python -m pytest tests"""

import asyncio
import sqlite3
from datetime import datetime

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from Backend.config import Telegram
from Backend.helper import file_db
from Backend.helper.database import Database
from Backend.helper.file_db import open_file_db


def test_changes_survive_a_restart(tmp_path):
    path = tmp_path / "new folder" / "library.db"

    async def write():
        client = open_file_db(path)
        movies = client["x"]["movie"]
        kept = (await movies.insert_one({"tmdb_id": 1, "title": "A", "telegram": [{"id": "f1"}, {"id": "f2"}]})).inserted_id
        await movies.insert_many([{"tmdb_id": 2}, {"tmdb_id": 3}, {"tmdb_id": 4}])
        await movies.update_one({"tmdb_id": 1, "telegram.id": "f2"}, {"$set": {"telegram.$.is_dead": True}})
        await movies.update_one({"tmdb_id": 1}, {"$inc": {"views": 2}})
        await movies.replace_one({"tmdb_id": 2}, {"tmdb_id": 2, "title": "B", "updated_on": datetime(2026, 12, 28, 1, 2, 3)})
        await movies.delete_one({"tmdb_id": 3})
        await movies.delete_many({"tmdb_id": 4})
        await client["x"]["state"].update_one({"_id": "db_index"}, {"$set": {"current_index": 1}}, upsert=True)
        await client["x"]["user"].update_one(
            {"_id": "me"}, [{"$set": {"streams": {"$add": [{"$ifNull": ["$streams", 0]}, 1]}}}], upsert=True)
        await client["x"]["gone"].insert_one({"a": 1})
        await client["x"]["gone"].drop()
        # no close(): the app may be killed
        return kept

    async def read():
        db = open_file_db(path)["x"]
        assert (await db.command("dbstats"))["dataSize"] > 4096 and (await db.command("ping"))["ok"]
        assert await db["state"].find_one({"_id": "db_index"}) == {"_id": "db_index", "current_index": 1}
        assert (await db["user"].find_one({"_id": "me"}))["streams"] == 1
        assert await db["gone"].count_documents({}) == 0
        return await db["movie"].find({}).sort("tmdb_id", 1).to_list(None)

    kept = asyncio.run(write())
    first, second = asyncio.run(read())
    assert isinstance(kept, ObjectId) and first["_id"] == kept
    assert first == {"_id": kept, "tmdb_id": 1, "title": "A", "views": 2,
                     "telegram": [{"id": "f1"}, {"id": "f2", "is_dead": True}]}
    assert second["title"] == "B" and second["updated_on"] == datetime(2026, 12, 28, 1, 2, 3)


def test_a_refused_change_is_not_saved(tmp_path):
    async def run():
        subs = open_file_db(tmp_path / "t.db")["x"]["subtitles"]
        await subs.create_index([("chat_id", 1), ("msg_id", 1)], unique=True)
        await subs.insert_one({"_id": 1, "chat_id": 1, "msg_id": 1})
        await subs.insert_one({"_id": 2, "chat_id": 1, "msg_id": 2})
        with pytest.raises(DuplicateKeyError):
            await subs.insert_one({"_id": 3, "chat_id": 1, "msg_id": 1})
        with pytest.raises(DuplicateKeyError):
            await subs.update_one({"_id": 2}, {"$set": {"msg_id": 1}})
        again = open_file_db(tmp_path / "t.db")["x"]["subtitles"]
        assert await again.find({}).sort("_id", 1).to_list(None) == [
            {"_id": 1, "chat_id": 1, "msg_id": 1}, {"_id": 2, "chat_id": 1, "msg_id": 2}]

    asyncio.run(run())


def test_pages_show_every_title_once(tmp_path):
    from Backend.helper.database import Database

    async def run():
        db = Database()
        db.db_uris = [str(tmp_path / "t.db"), str(tmp_path / "l.db")]
        await db.connect()
        # stored in an order that differs from the ids, all with the same rating
        await db.dbs["storage_1"]["movie"].insert_many([{"_id": i, "rating": 7} for i in (3, 1, 4, 0, 2)])
        pages = [(await db.sort_movies([("rating", "desc")], p, 2))["movies"] for p in (1, 2, 3)]
        assert [m["_id"] for page in pages for m in page] == [0, 1, 2, 3, 4]

    asyncio.run(run())


@pytest.mark.parametrize("damage", [lambda data: b"\x07" * 9000, lambda data: data[:len(data) // 2]])
def test_a_damaged_file_is_put_aside(tmp_path, damage):
    path = tmp_path / "library.db"

    async def titles(add=None):
        client = open_file_db(path)
        movies = client["x"]["movie"]
        if add:
            await movies.insert_many([{"title": add, "text": "a" * 500} for _ in range(100)])
        found = await movies.distinct("title")
        client.close()
        return found, client.was_damaged

    assert asyncio.run(titles(add="A")) == (["A"], False)
    assert asyncio.run(titles()) == (["A"], False)
    broken = damage(path.read_bytes())
    path.write_bytes(broken)
    assert asyncio.run(titles(add="B")) == (["B"], True)
    assert asyncio.run(titles()) == (["B"], False)
    assert (tmp_path / "library.db.damaged").read_bytes() == broken


def test_a_locked_file_is_not_put_aside(tmp_path, monkeypatch):
    def locked(path):
        raise sqlite3.OperationalError("database is locked")

    (tmp_path / "library.db").write_bytes(b"x")
    monkeypatch.setattr(file_db, "_connect", locked)
    with pytest.raises(sqlite3.OperationalError):
        open_file_db(tmp_path / "library.db")
    assert [p.name for p in tmp_path.iterdir()] == ["library.db"]


def test_a_lost_library_is_scanned_from_the_first_message(tmp_path):
    async def start():
        db = Database()
        db.db_uris = [str(tmp_path / "tracking.db"), str(tmp_path / "library.db")]
        await db.connect()
        return db, db.dbs["tracking"]["scan_state"]

    async def run():
        db, scans = await start()
        await scans.insert_one({"_id": "scan", "cursors": {"-1001": 500}})
        await db.disconnect()
        db, scans = await start()
        assert await scans.find_one({"_id": "scan"})
        await db.disconnect()
        (tmp_path / "library.db").write_bytes(b"\x07" * 9000)
        db, scans = await start()
        assert await scans.find_one({"_id": "scan"}) is None
        await db.dbs["storage_1"]["movie"].insert_one({"tmdb_id": 1})
        await db.disconnect()

    asyncio.run(run())


def test_what_a_full_disk_refuses_is_not_in_memory_either(tmp_path):
    async def run():
        client = open_file_db(tmp_path / "t.db")
        films = client["x"]["movie"]
        await films.insert_one({"_id": 1, "title": "A"})
        connection = films.delegate._store._conn
        connection.execute("PRAGMA query_only = ON")  # every write fails, as on a full disk
        before = file_db.failed_saves
        with pytest.raises(DuplicateKeyError):
            await films.insert_one({"_id": 2, "title": "B"})
        with pytest.raises(DuplicateKeyError):
            await films.update_one({"_id": 1}, {"$set": {"title": "C"}})
        assert file_db.failed_saves == before + 2
        assert await films.find({}).to_list(None) == [{"_id": 1, "title": "A"}]
        connection.execute("PRAGMA query_only = OFF")
        await films.insert_one({"_id": 2, "title": "B"})
    asyncio.run(run())


def test_the_helper_does_not_run_without_its_library(tmp_path, monkeypatch):
    def locked(path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(file_db, "open_file_db", locked)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    database = Database()
    database.db_uris = ["tracking.db", "library.db"]
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(database.connect())
