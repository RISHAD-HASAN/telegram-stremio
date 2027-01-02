"""What an uploader or a visitor chooses must stay text. Run: python -m pytest tests"""

import asyncio
import re
from pathlib import Path

import pytest

from Backend.fastapi.routes.stream_routes import _build_stream_headers
from Backend.helper import analytics
from Backend.helper.passwords import hash_password, verify_password

TEMPLATES = Path(__file__).parents[1] / "Backend" / "fastapi" / "templates"


@pytest.mark.parametrize("sent, served", [
    ("video/x-matroska", "video/x-matroska"),
    ("audio/mp4", "audio/mp4"),
    ("text/html", "application/octet-stream"),
    ("image/svg+xml", "application/octet-stream"),
    ("video/mp4\r\nSet-Cookie: a=b", "application/octet-stream"),
    ("", "application/octet-stream"),
    (None, "application/octet-stream"),
])
def test_a_file_is_never_served_as_a_page(sent, served):
    headers, _ = _build_stream_headers(sent, "a.mkv", 1, "", 0, 0, 1)
    assert headers["Content-Type"] == served


def test_names_from_telegram_are_escaped_on_the_edit_page():
    page = (TEMPLATES / "media_edit.html").read_text(encoding="utf-8")
    shown = re.findall(r"\$\{[^{}]*\b(?:s\.(?:name|source|lang_label)|r\.error|item\.poster)\b[^{}]*\}", page)
    assert len(shown) == 5
    assert all("escapeHtml(" in value for value in shown), shown


@pytest.mark.parametrize("stored", ["pässword", hash_password("pässword")])
def test_a_password_can_have_any_letters(stored):
    assert verify_password("pässword", stored)
    assert not verify_password("password", stored) and not verify_password("пароль", stored)


def test_only_a_public_address_is_looked_up(monkeypatch):
    asked = []

    class Client:
        def __init__(self, **_): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass
        async def get(self, url, **_):
            asked.append(url)
            raise OSError("no internet")

    monkeypatch.setattr(analytics.httpx, "AsyncClient", Client)
    monkeypatch.setattr(analytics, "_IP_CACHE", {})

    def country(ip):
        return asyncio.run(analytics.lookup_ip(ip))["country"]

    assert {country(ip) for ip in ("", "127.0.0.1", "10.1.2.3", "192.168.1.5", "172.16.0.9", "::1", "localhost")} == {"Local"}
    assert country("../batch?x=") == country("8.8.8.8/../../x") == ""
    assert asked == []
    country("172.217.0.1")  # Google's, outside the private 172.16-31 range
    assert asked == ["http://ip-api.com/json/172.217.0.1"]
