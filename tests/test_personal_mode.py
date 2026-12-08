"""PERSONAL=true: one owner, no access tokens, no sharing pages."""

import pytest
from httpx import ASGITransport, AsyncClient

from Backend.config import Telegram
from Backend.fastapi.main import app
from Backend.helper import personal
from Backend.helper.settings_manager import SettingsManager


@pytest.fixture
def personal_mode_on(monkeypatch):
    monkeypatch.setattr(Telegram, "PERSONAL", True)
    # SettingsManager is not initialised in tests; the mode decides on its own
    monkeypatch.setattr(SettingsManager, "_current", None)
    yield
    monkeypatch.setattr(Telegram, "PERSONAL", False)


@pytest.fixture
def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def test_the_mode_comes_from_config_env():
    assert personal.personal_mode() is Telegram.PERSONAL


def test_the_addon_url_has_no_token(personal_mode_on):
    assert personal.personal_mode() is True
    assert personal.addon_token() == "me"
    assert personal.addon_url("https://box.example:8000/") == "https://box.example:8000/stremio/me/manifest.json"


def test_without_the_mode_the_url_carries_the_token_it_is_given(monkeypatch):
    """A shared server has tokens: the add-on URL must name the one it is for.

    A bare `/stremio//manifest.json` (no token) is a 404, so this is the link a
    player is handed and the one the configure page shows.
    """
    monkeypatch.setattr(Telegram, "PERSONAL", False)
    assert personal.addon_token() == ""
    assert personal.addon_url("https://box.example", "abc123") == "https://box.example/stremio/abc123/manifest.json"
    assert personal.addon_url("https://box.example/") == "https://box.example/stremio/manifest.json"


async def test_every_token_resolves_to_the_owner(personal_mode_on):
    data = await personal.resolve_token("anything")
    assert data["is_admin"] is True
    assert data["subscription_expired"] is False
    assert data["limit_exceeded"] is None

    # An old installed link with a real token keeps working
    assert (await personal.resolve_token("SomeOldToken123"))["token"] == personal.PERSONAL_TOKEN


async def test_the_owner_has_no_limits(personal_mode_on):
    data = await personal.resolve_token("me")
    assert data["limits"] == {"daily_limit_gb": 0, "monthly_limit_gb": 0}
    assert data["expires_at"] is None


def test_the_shared_pages_follow_the_mode(personal_mode_on):
    assert personal.hide_shared_pages() is True


def test_an_explicit_setting_wins_over_the_mode(monkeypatch):
    monkeypatch.setattr(Telegram, "PERSONAL", True)
    monkeypatch.setattr(SettingsManager, "_current", SettingsManager.__dict__["_current"])
    settings = type("S", (), {"hide_shared_pages": False})()
    monkeypatch.setattr(SettingsManager, "current", classmethod(lambda cls: settings))
    # A shared-capable personal server can still show the pages
    assert personal.hide_shared_pages() is False


@pytest.mark.parametrize("path", [
    "/admin/subscriptions",
    "/api/admin/subscriptions/plans",
    "/api/admin/subscriptions/users",
    "/admin/access",
    "/api/admin/access/tokens",
    "/admin/requests",
    "/api/admin/requests",
    "/request",
    "/api/request/popular",
    "/api/request/search",
])
async def test_the_token_and_plan_pages_are_not_served(personal_mode_on, client, path):
    async with client:
        response = await client.get(path, follow_redirects=False)
    assert response.status_code == 404, (path, response.status_code)


async def test_submitting_a_content_request_is_refused_too(personal_mode_on, client):
    async with client:
        response = await client.post("/api/request/submit", json={"tmdb_id": 1})
    assert response.status_code == 404


async def test_the_manifest_is_served_without_a_token(personal_mode_on):
    """A Stremio install of /stremio/me/manifest.json answers without a database."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        response = await c.get("/stremio/me/manifest.json")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "telegram.media.me"
    assert isinstance(body["resources"], list)


async def test_token_mode_still_asks_for_a_valid_token(monkeypatch):
    """Outside personal mode a made-up token is not accepted."""
    from fastapi import HTTPException

    async def refuse(_):
        raise HTTPException(status_code=401, detail="Invalid or expired API token")

    import Backend.fastapi.security.tokens as tokens_module

    monkeypatch.setattr(Telegram, "PERSONAL", False)
    monkeypatch.setattr(tokens_module, "verify_token", refuse)
    with pytest.raises(HTTPException) as error:
        await personal.resolve_token("made-up")
    assert error.value.status_code == 401


async def test_the_library_pages_still_work(personal_mode_on):
    """Only the sharing pages go away; /status and the login form are untouched."""
    from starlette.middleware.sessions import SessionMiddleware

    wrapped = SessionMiddleware(app, secret_key="k" * 32)
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://testserver") as c:
        status = await c.get("/status")
        login = await c.get("/login", follow_redirects=False)
    assert status.status_code == 200
    assert login.status_code in (200, 302)


# --- Nuvio collections stay usable -------------------------------------------------

async def test_the_nuvio_collections_are_served(personal_mode_on, monkeypatch):
    """Nuvio asks for the collections with the same token-free URLs."""
    from Backend.fastapi.routes import stremio_routes

    async def no_custom_catalogs(slim=True):
        return []

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", no_custom_catalogs)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        for path in (
            "/stremio/me/nuvio-collection.json",
            "/stremio/me/nuvio-discover-collection.json",
            "/stremio/me/nuvio-ott-collection.json",
            "/stremio/me/nuvio-franchises-collection.json",
            "/stremio/me/nuvio-spotlight-collection.json",
        ):
            response = await c.get(path)
            assert response.status_code == 200, path
            collections = response.json()
            assert isinstance(collections, list), path
            # OTT/franchise/spotlight sections are empty without matching
            # catalogs; the full and discover collections always have folders
            assert all("folders" in collection for collection in collections), path
        full = (await c.get("/stremio/me/nuvio-collection.json")).json()
    assert full and full[0]["folders"]


@pytest.mark.parametrize("path", [
    "/stremio/me/nuvio-collection.json",
    "/stremio/me/nuvio-discover-collection.json",
])
async def test_the_collection_names_the_token_free_addon(personal_mode_on, monkeypatch, client, path):
    """Nuvio refers to catalogs by the add-on id of the installed add-on."""
    from Backend.fastapi.routes import stremio_routes

    async def no_custom_catalogs(slim=True):
        return []

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", no_custom_catalogs)

    async with client:
        response = await client.get(path)
    assert response.status_code == 200
    assert "telegram.media.me" in response.text
    # No token of any kind leaks into the collection
    assert "token" not in response.text.lower().replace("tokens", "")


async def test_an_owner_only_catalog_is_not_dropped_on_a_personal_server(personal_mode_on, monkeypatch):
    """A catalog that holds only owner-only titles still appears."""
    from Backend.fastapi.routes import stremio_routes

    catalog = {
        "_id": "abc123",
        "name": "Netflix Private Picks",
        "auto_key": "netflix",
        "visibility": "public",
        "items": [{"media_type": "movie", "visibility": "owner", "allowed_tokens": [], "tmdb_id": 1}],
    }

    async def one_catalog(slim=True):
        return [catalog]

    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", one_catalog)
    collections = await stremio_routes.build_nuvio_collection_data("me", "full", None)
    text = str(collections)
    assert "custom_abc123" in text


def test_the_owner_sees_owner_only_titles_without_a_token(personal_mode_on):
    """Visibility is decided for the owner, so owner-only titles are not lost."""
    from Backend.fastapi.routes import stremio_routes

    assert stremio_routes._token_can_view("owner", [], None) is True
    assert stremio_routes._token_can_view("tokens", ["another-token"], None) is True
    # No query filter, so the library and the catalog pages list them too
    assert stremio_routes._visibility_query(None) == {}


def test_without_the_mode_owner_only_titles_stay_hidden(monkeypatch):
    from Backend.config import Telegram
    from Backend.fastapi.routes import stremio_routes

    monkeypatch.setattr(Telegram, "PERSONAL", False)
    assert stremio_routes._token_can_view("owner", [], None) is False
    assert stremio_routes._visibility_query(None) != {}
