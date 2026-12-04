"""Rescan with a pasted link: the link is looked up as the kind it names, and
a page of the other kind (a movie page for a series) only lends its title and
artwork to the entry."""
import os

os.environ.setdefault("DATABASE", "mongodb://localhost:27017/db1,mongodb://localhost:27017/db2")

import copy
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import Backend.fastapi.routes.api_routes as api
import Backend.helper.metadata.entry as entry
from Backend.helper.database import Database
from Backend.helper.metadata.common import extract_id_link

MOVIE_LINK = "https://www.themoviedb.org/movie/900100-the-harbour-cat-anthology-1940-1958"
MOVIE_ID = 900100
SHOW_ID = 4100


def fake_movie():
    return SimpleNamespace(
        id=MOVIE_ID, title="The Harbour Cat Anthology", original_title="The Harbour Cat Anthology",
        release_date=date(1940, 2, 10), vote_average=8.1, overview="Every short of the harbour cat.",
        poster_path="/poster.jpg", backdrop_path="/backdrop.jpg", images=None, genres=[SimpleNamespace(name="Animation")],
        runtime=900, original_language="en", external_ids=SimpleNamespace(imdb_id="tt7000001"), credits=None,
    )


def fake_show():
    return SimpleNamespace(
        id=SHOW_ID, name="The Harbour Cat Show", original_name="The Harbour Cat Show",
        first_air_date=date(1980, 9, 6), vote_average=6.0, overview="A later series.",
        poster_path="/show.jpg", backdrop_path="/show-back.jpg", images=None, genres=[SimpleNamespace(name="Comedy")],
        episode_run_time=[22], external_ids=SimpleNamespace(imdb_id="tt7000002"), credits=None,
    )


@pytest.fixture
def tmdb_pages(monkeypatch):
    """TMDB with one movie page and one series page; every other id is unknown."""
    pages = {("movie", MOVIE_ID): fake_movie(), ("tv", SHOW_ID): fake_show()}
    asked = []

    async def details(media_type, item_id):
        asked.append((media_type, int(item_id)))
        return pages.get((media_type, int(item_id)))

    monkeypatch.setattr(entry.tmdb, "details", details)
    return asked


def _matches(doc, filt):
    if "$and" in filt:
        return all(_matches(doc, part) for part in filt["$and"])
    if "$or" in filt:
        return any(_matches(doc, part) for part in filt["$or"])
    for key, cond in filt.items():
        if isinstance(cond, dict) and "$ne" in cond:
            if doc.get(key) == cond["$ne"]:
                return False
        elif doc.get(key) != cond:
            return False
    return True


class _Collection:
    def __init__(self, docs=()):
        self.docs = [copy.deepcopy(d) for d in docs]

    async def find_one(self, filt):
        for doc in self.docs:
            if _matches(doc, filt):
                return copy.deepcopy(doc)
        return None

    async def replace_one(self, filt, new_doc):
        self.docs = [copy.deepcopy(new_doc) if _matches(d, filt) else d for d in self.docs]

    async def delete_one(self, filt):
        self.docs = [d for d in self.docs if not _matches(d, filt)]


def series_doc(doc_id, tmdb_id, imdb_id, episodes):
    return {
        "_id": doc_id, "tmdb_id": tmdb_id, "imdb_id": imdb_id, "title": "The Harbour Cat Show",
        "release_year": 1980, "rating": 6.0, "description": "A later series.", "poster": "old-poster",
        "backdrop": "old-backdrop", "logo": "", "genres": ["Comedy"], "cast": [], "runtime": "22 min",
        "media_type": "tv",
        "seasons": [{
            "season_number": 1,
            "episodes": [
                {"episode_number": n, "title": f"Short {n}", "telegram": [{"quality": "1080p", "id": f"file{n}", "name": f"short {n}.mkv"}]}
                for n in episodes
            ],
        }],
    }


@pytest.fixture
def library(monkeypatch):
    """The real Database code over in-memory collections, wired into the API module."""
    database = Database.__new__(Database)
    database.dbs = {"storage_1": {"tv": _Collection(), "movie": _Collection()}}
    monkeypatch.setattr(api, "db", database)
    return database.dbs["storage_1"]


class _Body:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


def test_a_tmdb_link_says_which_kind_it_is():
    assert extract_id_link(MOVIE_LINK) == (str(MOVIE_ID), "movie")
    assert extract_id_link("https://www.themoviedb.org/tv/4100-the-harbour-cat-show") == ("4100", "tv")
    assert extract_id_link("https://www.imdb.com/title/tt7000001/") == ("tt7000001", None)
    assert extract_id_link("tt7000001") == ("tt7000001", None)
    assert extract_id_link("The Harbour Cat Show 1980") == (None, None)


async def test_a_movie_link_is_found_from_a_series_entry(tmdb_pages):
    results = await entry.search_rescan_candidates(MOVIE_LINK, "tv")
    assert len(results) == 1
    assert results[0]["title"] == "The Harbour Cat Anthology"
    assert results[0]["media_type"] == "movie"
    assert results[0]["tmdb_id"] == MOVIE_ID
    # The number is never read as a series id
    assert ("tv", MOVIE_ID) not in tmdb_pages


async def test_a_link_of_the_entrys_own_kind_works_as_before(tmdb_pages):
    results = await entry.search_rescan_candidates("https://www.themoviedb.org/tv/4100", "tv")
    assert [(r["title"], r["media_type"]) for r in results] == [("The Harbour Cat Show", "tv")]


async def test_an_unknown_link_gives_no_candidate(tmdb_pages):
    assert await entry.search_rescan_candidates("https://www.themoviedb.org/movie/123456", "tv") == []


async def test_an_imdb_id_is_tried_as_the_other_kind(monkeypatch):
    async def get_detail(imdb_id, media_type):
        if media_type == "movie":
            return {"title": "The Harbour Cat Anthology", "releaseDetailed": {"year": 1940}, "moviedb_id": MOVIE_ID}
        return None

    monkeypatch.setattr(entry.cinemeta, "get_detail", get_detail)
    results = await entry.search_rescan_candidates("https://www.imdb.com/title/tt7000001/", "tv")
    assert [(r["title"], r["media_type"], r["imdb_id"]) for r in results] == [
        ("The Harbour Cat Anthology", "movie", "tt7000001")
    ]


async def test_an_imdb_id_nobody_knows_keeps_the_entrys_kind(monkeypatch):
    async def get_detail(imdb_id, media_type):
        return None

    monkeypatch.setattr(entry.cinemeta, "get_detail", get_detail)
    results = await entry.search_rescan_candidates("tt7000009", "tv")
    assert [(r["title"], r["media_type"]) for r in results] == [("", "tv")]


async def test_a_title_goes_to_the_normal_search(monkeypatch):
    seen = []

    async def search(query, media_type, year=None, limit=8):
        seen.append((query, media_type, year))
        return []

    monkeypatch.setattr(entry, "_search_candidates", search)
    await entry.search_rescan_candidates("  The Harbour Cat Show ", "tv", 1980)
    assert seen == [("The Harbour Cat Show", "tv", 1980)]


async def test_search_marks_a_page_of_the_other_kind(tmdb_pages):
    found = await api.search_media_rescan_api("tv", MOVIE_LINK)
    assert found["results"][0]["cross_type"] is True
    assert found["note"] is None

    same = await api.search_media_rescan_api("tv", "https://www.themoviedb.org/tv/4100")
    assert same["results"][0]["cross_type"] is False


async def test_search_explains_a_link_that_gave_nothing(tmdb_pages):
    missing = await api.search_media_rescan_api("tv", "https://www.themoviedb.org/movie/123456")
    assert missing["results"] == []
    assert "TMDB" in missing["note"]

    with pytest.raises(HTTPException):
        await api.search_media_rescan_api("music", MOVIE_LINK)


async def test_a_movie_page_lends_title_and_artwork_to_a_series(tmdb_pages, library):
    library["tv"].docs = [series_doc("a", SHOW_ID, "tt7000002", [1, 2])]

    result = await api.apply_media_rescan_api(
        _Body({"selected_id": str(MOVIE_ID), "selected_type": "movie"}), SHOW_ID, 1, "tv",
    )

    assert len(library["tv"].docs) == 1 and library["movie"].docs == []
    doc = library["tv"].docs[0]
    assert doc["title"] == "The Harbour Cat Anthology"
    assert doc["release_year"] == 1940
    assert doc["description"] == "Every short of the harbour cat."
    assert doc["poster"].endswith("/poster.jpg") and doc["backdrop"].endswith("/backdrop.jpg")
    assert doc["media_type"] == "tv"
    # The movie's ids are not series ids, so the entry gets local ones
    assert doc["tmdb_id"] < 0 and doc["imdb_id"] == f"tg{abs(doc['tmdb_id'])}"
    # The episodes and their files are untouched, and a film's length is not an episode length
    assert [e["episode_number"] for e in doc["seasons"][0]["episodes"]] == [1, 2]
    assert doc["seasons"][0]["episodes"][0]["telegram"][0]["id"] == "file1"
    assert doc["runtime"] == "22 min"

    assert result["redirect_tmdb_id"] == doc["tmdb_id"]
    assert result["media_type"] == "tv"
    assert "movie page" in result["message"] and "Episodes were kept" in result["message"]


async def test_two_entries_given_the_same_page_become_one(tmdb_pages, library):
    library["tv"].docs = [
        series_doc("a", SHOW_ID, "tt7000002", [1, 2]),
        series_doc("b", 5200, "tt7000003", [3]),
    ]
    body = {"selected_id": str(MOVIE_ID), "selected_type": "movie"}

    first = await api.apply_media_rescan_api(_Body(body), SHOW_ID, 1, "tv")
    second = await api.apply_media_rescan_api(_Body(body), 5200, 1, "tv")

    assert first["redirect_tmdb_id"] == second["redirect_tmdb_id"]
    assert len(library["tv"].docs) == 1
    episodes = library["tv"].docs[0]["seasons"][0]["episodes"]
    assert sorted(e["episode_number"] for e in episodes) == [1, 2, 3]


async def test_a_page_of_the_same_kind_keeps_its_real_ids(tmdb_pages, library):
    library["tv"].docs = [series_doc("b", 5200, "tt7000003", [3])]

    result = await api.apply_media_rescan_api(_Body({"selected_id": str(SHOW_ID)}), 5200, 1, "tv")

    doc = library["tv"].docs[0]
    assert (doc["tmdb_id"], doc["imdb_id"], doc["title"]) == (SHOW_ID, "tt7000002", "The Harbour Cat Show")
    assert result["message"] == "Metadata rescanned successfully."


async def test_apply_rejects_an_unknown_kind_and_an_unknown_page(tmdb_pages, library):
    library["tv"].docs = [series_doc("a", SHOW_ID, "tt7000002", [1])]

    with pytest.raises(HTTPException) as bad_kind:
        await api.apply_media_rescan_api(_Body({"selected_id": "1", "selected_type": "music"}), SHOW_ID, 1, "tv")
    assert bad_kind.value.status_code == 400

    # A movie id sent without its kind is read as a series id, which TMDB does not have
    with pytest.raises(HTTPException) as no_page:
        await api.apply_media_rescan_api(_Body({"selected_id": str(MOVIE_ID)}), SHOW_ID, 1, "tv")
    assert no_page.value.status_code == 404
    assert library["tv"].docs[0]["title"] == "The Harbour Cat Show"
