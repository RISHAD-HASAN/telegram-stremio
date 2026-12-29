"""Titles are found, and new episodes kept, across several storage databases. Run: python -m pytest tests"""

import asyncio
import copy

import pytest

from Backend.helper.database import Database
from Backend.helper.modal import MovieSchema, TVShowSchema
from Backend.helper.settings_manager import Settings, SettingsManager


class Collection:
    def __init__(self, *docs, full=False):
        self.docs, self.full = list(docs), full

    async def find_one(self, query):
        found = next((d for d in self.docs if all(d.get(k) == v for k, v in query.items())), None)
        return copy.deepcopy(found)

    async def insert_one(self, doc):
        if self.full:
            raise RuntimeError("over your space quota")
        self.docs.append(copy.deepcopy(doc))

    async def delete_one(self, query):
        self.docs = [d for d in self.docs if d["_id"] != query["_id"]]

    async def replace_one(self, query, doc):
        self.docs = [copy.deepcopy(doc) if d["_id"] == query["_id"] else d for d in self.docs]


def file(id):
    return {"quality": "1080p", "id": id, "name": f"{id}.mkv", "size": "1GB"}


def show(episode):
    return {"tmdb_id": 7, "imdb_id": "tt7", "title": "Show", "release_year": 2020, "db_index": 1, "media_type": "tv",
            "seasons": [{"season_number": 1, "episodes": [
                {"episode_number": episode, "title": "", "telegram": [file(f"e{episode}")]}]}]}


def film(id):
    return {"tmdb_id": 8, "imdb_id": "tt8", "title": "Film", "release_year": 2020, "db_index": 1,
            "media_type": "movie", "telegram": [file(id)]}


def database(full):
    """The library is in storage 1; storage 2 is the active one."""
    SettingsManager._current = Settings({"replace_mode": False, "duplicate_protection": True})
    db = Database.__new__(Database)
    db.current_db_index = 2
    db.dbs = {
        "tracking": {},
        "storage_1": {"tv": Collection({"_id": 1, **show(1)}), "movie": Collection({"_id": 2, **film("a")})},
        "storage_2": {"tv": Collection(full=full), "movie": Collection(full=full)},
    }
    return db


@pytest.mark.parametrize("full, home, other", [(True, 1, 2), (False, 2, 1)])
def test_new_file_is_saved_whether_or_not_the_title_can_move(full, home, other):
    db = database(full)
    assert asyncio.run(db.update_tv_show(TVShowSchema(**show(2)))) == 1
    assert asyncio.run(db.update_movie(MovieSchema(**film("b")))) == 2

    [tv], [movie] = db.dbs[f"storage_{home}"]["tv"].docs, db.dbs[f"storage_{home}"]["movie"].docs
    assert [e["episode_number"] for e in tv["seasons"][0]["episodes"]] == [1, 2]
    assert [q["id"] for q in movie["telegram"]] == ["a", "b"]
    assert tv["db_index"] == movie["db_index"] == home  # the web UI edits a title by this number
    assert not db.dbs[f"storage_{other}"]["tv"].docs and not db.dbs[f"storage_{other}"]["movie"].docs


def test_find_media_doc_looks_in_every_storage_database():
    db = database(full=False)
    db.dbs["storage_2"]["movie"].docs.append({"_id": 3, "tmdb_id": -5, "title": "Personal"})
    doc, db_index = asyncio.run(db.find_media_doc("tv", 7))
    assert doc["title"] == "Show" and db_index == 1
    doc, db_index = asyncio.run(db.find_media_doc("movie", -5))
    assert doc["title"] == "Personal" and db_index == 2
    assert asyncio.run(db.find_media_doc("movie", 7)) is None
