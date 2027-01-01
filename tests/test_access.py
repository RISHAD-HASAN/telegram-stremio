"""Who gets in without a login or the secret link token. Run: python -m pytest tests"""

from types import SimpleNamespace

from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from Backend.config import Telegram
from Backend.fastapi import main
from Backend.fastapi.main import app
from Backend.fastapi.routes import stremio_routes
from Backend.helper import personal
from Backend.helper.settings_manager import Settings, SettingsManager

SettingsManager._current = Settings({"session_secret": "a" * 64, "admin_username": "u", "admin_password": "p"})
app.add_middleware(SessionMiddleware, secret_key="test")  # __main__ does this at startup
client = TestClient(app)  # no `with`: startup (database, Telegram) must not run


def status(path, **kw):
    return client.get(path, follow_redirects=False, **kw).status_code


def test_links_need_the_secret_token():
    for path in ("/stremio/me/manifest.json", "/dl/me/x/v.mkv", "/sub/me/x/s.srt", "/edl/me/x/v.mkv", "/jumps/me/x", "/keyframe/me/x?at=1",
                 "/thumb/x", "/thumb/x?k=me"):
        assert status(path) == 403, path
    # past the check: the id itself is rejected, before any Telegram call
    assert status(f"/thumb/x?k={personal.addon_token()}") == 400


def test_token_follows_the_secret():
    first = personal.addon_token()
    SettingsManager._current = Settings({**SettingsManager._current.to_dict(), "session_secret": "b" * 64})
    assert len(first) == 32 and first != personal.addon_token()


def test_stats_and_playlist_need_login():
    for path in ("/stream/stats", "/stream/stats/x", "/media/playlist/m3u?tmdb_id=1",
                 "/api/media/playlist/m3u?tmdb_id=1", "/api/media/playlist/export.m3u8?tmdb_id=1"):
        assert status(path) in (401, 302), path


def test_login_limit_ignores_faked_addresses():
    codes = [
        client.post("/login", data={"username": "u", "password": "wrong"},
                    headers={"x-forwarded-for": f"10.0.0.{i}", "x-real-ip": f"10.0.1.{i}"}).status_code
        for i in range(30)
    ]
    assert codes[-1] == 429


def test_only_the_app_key_replaces_the_login(monkeypatch):
    def allowed(app_key, sent):
        monkeypatch.setattr(Telegram, "APP_KEY", app_key)
        return status("/api/admin/addon-url", headers={"X-App-Key": sent}) == 200

    assert allowed("secret", "secret")
    assert not allowed("secret", "wrong") and not allowed("secret", "")
    assert not allowed("", "")


def test_an_outage_of_another_site_is_no_server_error(monkeypatch):
    async def offline(*args):
        raise ConnectionError("no answer")

    async def found(*args, **kw):
        return {"meta": {"videos": []}}

    monkeypatch.setattr(Telegram, "APP_KEY", "secret")
    monkeypatch.setattr(main, "same_anime", offline)
    assert client.post("/api/admin/same-anime", json=["tt1"], headers={"X-App-Key": "secret"}).status_code == 503
    monkeypatch.setattr(stremio_routes, "db", SimpleNamespace(get_media_details=found))
    monkeypatch.setattr(stremio_routes, "get_meta", found)
    monkeypatch.setattr(stremio_routes, "not_on_page", offline)
    assert status(f"/stremio/{personal.addon_token()}/unlisted/series/tt1.json") == 503
