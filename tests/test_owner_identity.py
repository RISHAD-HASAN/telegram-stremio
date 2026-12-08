"""One owner, one add-on link: the identity every uncalled route falls back to."""

import pytest
from httpx import ASGITransport, AsyncClient

from Backend.fastapi.main import app
from Backend.helper import personal


def test_the_addon_url_names_the_owner():
    assert personal.addon_token() == "me"
    assert personal.addon_url("https://box.example:8000/") == "https://box.example:8000/stremio/me/manifest.json"
    assert personal.addon_url("https://box.example") == "https://box.example/stremio/me/manifest.json"


async def test_any_token_segment_resolves_to_the_owner():
    data = await personal.resolve_token("anything")
    assert data["is_admin"] is True


async def test_an_installed_link_with_a_real_token_keeps_working():
    """Old installs carry a token that no longer exists; they must still play."""
    assert (await personal.resolve_token("SomeOldToken123"))["token"] == personal.addon_token()
    assert (await personal.resolve_token(None))["token"] == personal.addon_token()


async def test_the_owner_has_no_limits():
    data = await personal.resolve_token("me")
    assert data["limits"] == {"daily_limit_gb": 0, "monthly_limit_gb": 0}
    assert data["expires_at"] is None


def test_only_the_configured_user_is_the_owner(monkeypatch):
    from Backend.config import Telegram

    monkeypatch.setattr(Telegram, "OWNER_ID", 4242)
    assert personal.is_owner(4242) is True
    assert personal.is_owner("4242") is True
    assert personal.is_owner(1) is False
    assert personal.is_owner(None) is False


# The token, plan, subscription and request surface is gone, not disabled.
@pytest.mark.parametrize("path", [
    "/admin/subscriptions",
    "/api/admin/subscriptions/plans",
    "/api/admin/subscriptions/users",
    "/admin/access",
    "/api/admin/access/tokens",
    "/api/admin/access/tokens/tok",
    "/admin/requests",
    "/api/admin/requests",
    "/request",
    "/api/request/popular",
    "/api/request/search",
    "/api/tokens",
])
async def test_the_token_and_plan_routes_do_not_exist(path):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(path, follow_redirects=False)
    assert response.status_code == 404, (path, response.status_code)


async def test_the_manifest_is_served_for_the_owner():
    """A Stremio install of /stremio/me/manifest.json answers without a database."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/stremio/me/manifest.json")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "telegram.media"
    assert isinstance(body["resources"], list)


@pytest.mark.parametrize("segment", ["me", "legacy-token-from-an-old-install"])
async def test_the_addon_answers_under_any_token_segment(segment):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/stremio/{segment}/manifest.json")
    assert response.status_code == 200


async def test_the_library_pages_still_work():
    """The panel and /status are untouched by the removal."""
    from starlette.middleware.sessions import SessionMiddleware

    wrapped = SessionMiddleware(app, secret_key="k" * 32)
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://testserver") as client:
        status = await client.get("/status")
        login = await client.get("/login", follow_redirects=False)
    assert status.status_code == 200
    assert login.status_code in (200, 302)


# --- Nuvio collections stay usable -------------------------------------------------

async def test_the_nuvio_collections_are_served(monkeypatch):
    from Backend.fastapi.routes import stremio_routes

    async def no_custom_catalogs(slim=True):
        return []

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", no_custom_catalogs)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        for path in (
            "/stremio/me/nuvio-collection.json",
            "/stremio/me/nuvio-discover-collection.json",
            "/stremio/me/nuvio-ott-collection.json",
            "/stremio/me/nuvio-franchises-collection.json",
            "/stremio/me/nuvio-spotlight-collection.json",
        ):
            response = await client.get(path)
            assert response.status_code == 200, path
            collections = response.json()
            assert isinstance(collections, list), path
            assert all("folders" in collection for collection in collections), path
        full = (await client.get("/stremio/me/nuvio-collection.json")).json()
    assert full and full[0]["folders"]


@pytest.mark.parametrize("path", [
    "/stremio/me/nuvio-collection.json",
    "/stremio/me/nuvio-discover-collection.json",
])
async def test_the_collection_names_the_token_free_addon(monkeypatch, path):
    from Backend.fastapi.routes import stremio_routes

    async def no_custom_catalogs(slim=True):
        return []

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", no_custom_catalogs)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert "telegram.media" in response.text
    assert "me" not in response.text.split("telegram.media")[1][:6]


async def test_a_custom_catalog_is_offered_when_it_has_a_visible_title(monkeypatch):
    """The owner-only title in it stays out; the catalog itself still appears."""
    from Backend.fastapi.routes import stremio_routes

    catalog = {
        "_id": "abc123",
        "name": "Netflix Private Picks",
        "auto_key": "netflix",
        "visibility": "public",
        "items": [
            {"media_type": "movie", "visibility": "public", "tmdb_id": 1},
            {"media_type": "movie", "visibility": "owner", "tmdb_id": 2},
        ],
    }

    async def one_catalog(slim=True):
        return [catalog]

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", one_catalog)
    collections = await stremio_routes.build_nuvio_collection_data("me", "full", None)
    assert "custom_abc123" in str(collections)


async def test_a_catalog_of_only_hidden_titles_is_not_offered(monkeypatch):
    from Backend.fastapi.routes import stremio_routes

    catalog = {
        "_id": "abc123",
        "name": "Private",
        "visibility": "owner",
        "items": [{"media_type": "movie", "visibility": "owner", "tmdb_id": 1}],
    }

    async def one_catalog(slim=True):
        return [catalog]

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", one_catalog)
    collections = await stremio_routes.build_nuvio_collection_data("me", "full", None)
    assert "custom_abc123" not in str(collections)


def test_owner_only_titles_stay_out_of_the_addon():
    """"Owner only" still hides a title from the add-on; the panel and the
    playlists keep it reachable."""
    from Backend.fastapi.routes import stremio_routes

    assert stremio_routes._visible({"visibility": "public"}) is True
    assert stremio_routes._visible({"visibility": "owner"}) is False
    # A listing query never returns them
    assert stremio_routes._visibility_query() == {"visibility": {"$ne": "owner"}}
