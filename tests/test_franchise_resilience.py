"""A franchise with a broken stored member must not take the add-on down.

Found while testing the personal-mode build against the franchise code: a member
without ``tmdb_id`` raised inside ``title_order``, which runs while the manifest
is built, so ``/stremio/<token>/manifest.json`` answered 500 for every token.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from Backend.config import Telegram
from Backend.fastapi.main import app
from Backend.fastapi.routes import stremio_routes
from Backend.helper import franchise as fr

BROKEN = {
    "_id": "x1bad",
    "name": "Interrupted",
    "addon_visible": True,
    "members": [{"media_type": "tv"}, {"media_type": "movie", "tmdb_id": 2}],
}
HEALTHY = {
    "_id": "x2ok",
    "name": "Healthy",
    "addon_visible": True,
    "members": [{"media_type": "movie", "tmdb_id": 3}],
}


def test_title_order_skips_a_member_without_ids():
    order = fr.title_order(BROKEN)
    assert order == [("movie", 2)]


def test_title_order_ignores_an_entry_it_cannot_read():
    franchise = {"members": [{"media_type": "movie", "tmdb_id": 2}],
                 "default_order": "custom",
                 "custom_order": [{"media_type": "movie"}, {"media_type": "movie", "tmdb_id": 2}]}
    assert fr.title_order(franchise) == [("movie", 2)]


def test_safe_ref_swallows_a_broken_entry():
    """The merge step runs on stored data, so it reads ids through _safe_ref."""
    assert fr._safe_ref({"media_type": "movie", "tmdb_id": 7}) == ("movie", 7)
    assert fr._safe_ref({"media_type": "tv"}) is None
    assert fr._safe_ref({"tmdb_id": 7}) is None
    assert fr._safe_ref({}) is None


@pytest.fixture
def personal(monkeypatch):
    monkeypatch.setattr(Telegram, "PERSONAL", True)
    yield
    monkeypatch.setattr(Telegram, "PERSONAL", False)


async def test_the_manifest_still_answers_with_a_broken_franchise(personal, monkeypatch):
    async def franchises():
        return [BROKEN, HEALTHY]

    async def documents(refs, projection=None):
        return [{"media_type": "movie", "tmdb_id": 3, "visibility": "public"}]

    async def none():
        return []

    monkeypatch.setattr(stremio_routes.db, "list_franchises", franchises)
    monkeypatch.setattr(stremio_routes.db, "get_documents", documents)
    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", none)
    monkeypatch.setattr(stremio_routes.db, "get_hidden_catalogs", none)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get("/stremio/me/manifest.json")
    assert response.status_code == 200
    assert "franchise" in {c["id"] for c in response.json()["catalogs"]}
