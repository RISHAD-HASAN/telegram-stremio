"""A plain number is searched as a TMDB id and as a title. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest

from Backend.fastapi.routes import api_routes
from Backend.helper.metadata import entry


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """TMDB knows a series with id 82739, a film with id 1917, and the film titled "1917"."""
    async def titles(query, media_type, year=None):
        return [SimpleNamespace(id=530915)] if (query, media_type) == ("1917", "movie") else []

    async def details(media_type, item_id):
        name = {("tv", "82739"): "Show", ("movie", "1917"): "Other film"}.get((media_type, str(item_id)))
        return SimpleNamespace(name=name) if name else None

    async def nothing(*args, **kw):
        return None

    monkeypatch.setattr(entry.cinemeta, "search_title_multi", nothing)
    monkeypatch.setattr(entry.tmdb, "raw_search", titles)
    monkeypatch.setattr(entry.tmdb, "details", details)
    monkeypatch.setattr(entry.tmdb, "external_imdb_id", nothing)
    monkeypatch.setattr(entry.tmdb, "tmdb_title_year", lambda item, kind: (getattr(item, "name", "1917"), 2019))


def test_number_finds_the_id_and_the_title():
    def found(query):
        return [(r["title"], r["media_type"]) for r in asyncio.run(entry.search_any_candidates(query))]

    assert found("82739") == [("Show", "tv")]
    assert found("1917") == [("1917", "movie"), ("Other film", "movie")]  # the title comes first
    assert found("nothing") == []
    assert [r["title"] for r in asyncio.run(entry.search_rescan_candidates("82739", "tv"))] == ["Show"]


def test_number_finds_a_title_of_the_library(monkeypatch):
    async def find(kind, tmdb_id):
        return ({"tmdb_id": 82739, "title": "Show"}, 1) if (kind, tmdb_id) == ("tv", 82739) else None

    async def search(*args):
        return {"results": []}

    monkeypatch.setattr(api_routes, "db", SimpleNamespace(find_media_doc=find, search_documents=search))
    [result, *_] = asyncio.run(api_routes.search_manual_session_api("82739"))["results"]
    assert result["title"] == "Show" and result["in_library"]
