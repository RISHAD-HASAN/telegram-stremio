"""Login mode's library file keeps every change. Run: python -m pytest tests"""

import asyncio
from datetime import datetime

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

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
