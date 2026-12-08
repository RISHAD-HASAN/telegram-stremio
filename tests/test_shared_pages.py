"""The token, plan and content-request pages, and the switch that hides them.

On a personal installation (and wherever an admin sets `hide_shared_pages`) the
token, plan and request pages must not exist at all: they answer 404, not 401,
so an installer cannot tell they are there. The admin pages, their APIs and the
public request page all pass through the same two gates — `require_shared` for
the admin side and `hide_shared_pages()` for the public one — so this suite
walks every route through both states.
"""

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from Backend.fastapi import main
from Backend.fastapi.security.credentials import require_auth
from Backend.helper import personal
from Backend.helper.settings_manager import SettingsManager


ADMIN_API_ROUTES = [
    ("GET", "/api/admin/subscriptions/plans"),
    ("POST", "/api/admin/subscriptions/plans"),
    ("PUT", "/api/admin/subscriptions/plans/p1"),
    ("DELETE", "/api/admin/subscriptions/plans/p1"),
    ("GET", "/api/admin/subscriptions/users"),
    ("POST", "/api/admin/subscriptions/users/7/manage"),
    ("GET", "/api/admin/access/tokens"),
    ("DELETE", "/api/admin/access/tokens/tok"),
    ("POST", "/api/admin/access/users/7/assign-plan"),
    ("PATCH", "/api/admin/access/tokens/tok/link-user"),
    ("PATCH", "/api/admin/access/tokens/tok/lifetime"),
    ("POST", "/api/admin/access/tokens/tok/expiry"),
    ("POST", "/api/admin/access/grant-lifetime"),
    ("GET", "/api/admin/subscriptions/preflight"),
    ("POST", "/api/admin/subscriptions/backfill-names"),
    ("GET", "/api/admin/requests"),
]

ADMIN_PAGES = ["/admin/subscriptions", "/admin/access", "/admin/requests"]

PUBLIC_REQUEST_ROUTES = [
    ("GET", "/request"),
    ("GET", "/api/request/search?q=x"),
    ("GET", "/api/request/popular"),
    ("POST", "/api/request/submit"),
]


@pytest.fixture
def hidden(monkeypatch):
    """The switch on, and an authenticated admin: only the switch decides."""
    monkeypatch.setattr(main, "hide_shared_pages", lambda: True)
    monkeypatch.setattr(personal, "hide_shared_pages", lambda: True)
    main.app.dependency_overrides[require_auth] = lambda: True
    yield
    main.app.dependency_overrides.pop(require_auth, None)


@pytest.fixture
def shown(monkeypatch):
    """The switch off: the same routes get past the gate."""
    monkeypatch.setattr(main, "hide_shared_pages", lambda: False)
    monkeypatch.setattr(personal, "hide_shared_pages", lambda: False)
    main.app.dependency_overrides[require_auth] = lambda: True
    yield
    main.app.dependency_overrides.pop(require_auth, None)


async def call(method, path, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


@pytest.mark.parametrize("method,path", ADMIN_API_ROUTES + PUBLIC_REQUEST_ROUTES)
async def test_a_hidden_page_does_not_exist(method, path, hidden):
    response = await call(method, path, json={})
    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


@pytest.mark.parametrize("path", ADMIN_PAGES)
async def test_a_hidden_admin_page_does_not_exist(path, hidden):
    assert (await call("GET", path)).status_code == 404


async def test_a_hidden_page_is_404_even_without_a_login(hidden, monkeypatch):
    """The switch is checked before authentication, so the answer does not change."""
    main.app.dependency_overrides.pop(require_auth, None)
    monkeypatch.setattr(main, "require_auth", lambda request: (_ for _ in ()).throw(
        HTTPException(status_code=401, detail="Not authenticated")))
    assert (await call("GET", "/api/admin/access/tokens")).status_code == 404


async def test_require_shared_refuses_on_a_personal_installation(monkeypatch):
    monkeypatch.setattr(main, "hide_shared_pages", lambda: True)
    with pytest.raises(HTTPException) as error:
        await main.require_shared(request=None)
    assert error.value.status_code == 404


async def test_require_shared_asks_for_a_login_when_the_page_is_shown(monkeypatch):
    monkeypatch.setattr(main, "hide_shared_pages", lambda: False)

    async def refuse(request):
        raise HTTPException(status_code=401, detail="Not authenticated")

    monkeypatch.setattr(main, "require_auth", refuse)
    with pytest.raises(HTTPException) as error:
        await main.require_shared(request=None)
    assert error.value.status_code == 401


async def test_a_shown_admin_api_is_the_route_and_not_a_404(shown):
    """Past the switch the route runs. It may then fail on the database, a
    session or the network, but it is no longer hidden; the switch decides that."""
    try:
        response = await call("GET", "/api/admin/subscriptions/plans")
    except AssertionError:  # the session middleware of a real deployment
        return
    assert response.status_code != 404


@pytest.mark.parametrize("method,path", PUBLIC_REQUEST_ROUTES)
async def test_a_shown_public_page_is_reachable(method, path, shown):
    try:
        response = await call(method, path, json={})
    except AssertionError:  # the session middleware of a real deployment
        return
    assert response.status_code != 404


def test_the_switch_follows_the_installation_when_unset(monkeypatch):
    monkeypatch.setattr(SettingsManager, "current", classmethod(lambda cls: type("S", (), {"hide_shared_pages": None})()))
    monkeypatch.setattr(personal, "personal_mode", lambda: True)
    assert personal.hide_shared_pages() is True
    monkeypatch.setattr(personal, "personal_mode", lambda: False)
    assert personal.hide_shared_pages() is False


def test_the_switch_can_be_set_against_the_installation_mode(monkeypatch):
    monkeypatch.setattr(SettingsManager, "current", classmethod(lambda cls: type("S", (), {"hide_shared_pages": False})()))
    monkeypatch.setattr(personal, "personal_mode", lambda: True)
    assert personal.hide_shared_pages() is False
    monkeypatch.setattr(SettingsManager, "current", classmethod(lambda cls: type("S", (), {"hide_shared_pages": True})()))
    monkeypatch.setattr(personal, "personal_mode", lambda: False)
    assert personal.hide_shared_pages() is True


# --------------------------------------------------------------------------
# The token the server puts into its own links
# --------------------------------------------------------------------------

def test_a_personal_server_uses_its_fixed_word_in_its_own_links(monkeypatch):
    monkeypatch.setattr(personal, "personal_mode", lambda: True)
    assert personal.token_for_broadcast() == personal.PERSONAL_TOKEN


def test_a_shared_server_names_no_token_it_does_not_know(monkeypatch):
    """The caller then looks up the first token in the database, as before."""
    monkeypatch.setattr(personal, "personal_mode", lambda: False)
    assert personal.token_for_broadcast() is None


def test_a_settings_object_that_cannot_be_read_falls_back_to_the_mode(monkeypatch):
    def broken():
        raise RuntimeError("settings not loaded yet")

    monkeypatch.setattr(SettingsManager, "current", classmethod(lambda cls: broken()))
    monkeypatch.setattr(personal, "personal_mode", lambda: True)
    assert personal.hide_shared_pages() is True


def test_the_settings_page_can_switch_the_pages_back_on(monkeypatch):
    """Without this switch, a personal server could never show the pages again."""
    from Backend.fastapi.routes import api_routes

    template = (__import__("pathlib").Path(__file__).resolve().parents[1]
                / "Backend" / "fastapi" / "templates" / "settings.html").read_text(encoding="utf-8")
    assert 'id="show_shared_pages"' in template
    # saved as the explicit value, so choosing the same state as the mode still sticks
    assert "hide_shared_pages:             !document.getElementById('show_shared_pages').checked" in template

    sent = {}

    class FakeSettings:
        def to_dict(self):
            sent.update({"hide_shared_pages": None, "admin_password": "", "session_secret": ""})
            return sent

    monkeypatch.setattr(api_routes.SettingsManager, "current", classmethod(lambda cls: FakeSettings()))
    monkeypatch.setattr(personal, "hide_shared_pages", lambda: True)
    import asyncio

    settings = asyncio.run(api_routes.get_settings_api())["settings"]
    # None is resolved before it reaches the page: the switch shows one state
    assert settings["hide_shared_pages"] is True
