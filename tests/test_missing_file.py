"""A deleted Telegram post is a 404, not a server error. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace
from urllib.error import HTTPError

from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from Backend.fastapi.main import app
from Backend.fastapi.routes import stream_routes
from Backend.helper import edl, personal
from Backend.helper.encrypt import encode_string
from Backend.helper.exceptions import FileNotFound
from Backend.helper.settings_manager import Settings, SettingsManager

client = TestClient(app)


def setup_function():
    SettingsManager._current = Settings({"session_secret": "c" * 64})


def url(route, payload):
    return f"/{route}/{personal.addon_token()}/{asyncio.run(encode_string(payload))}/video.mkv"


def test_stream_link(monkeypatch):
    async def gone(fetch):
        raise FileNotFound("Message not found or empty")

    monkeypatch.setattr(stream_routes, "_db_client", gone)
    assert client.head(url("dl", {"chat_id": 1, "msg_id": 2})).status_code == 404


def test_continuous_link(monkeypatch):
    def gone(link):
        raise HTTPError(link, 404, "Not Found", None, None)

    monkeypatch.setattr(edl, "is_standalone", gone)
    monkeypatch.setattr(edl, "db", SimpleNamespace(dbs={"tracking": AsyncMongoMockClient()["tracking"]}))
    parts = [{"chat_id": 1, "msg_id": 2}, {"chat_id": 1, "msg_id": 3}]
    assert client.head(url("edl", {"parts": parts})).status_code == 404
