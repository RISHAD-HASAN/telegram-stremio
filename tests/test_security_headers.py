"""Browser-side hardening: the fixed response headers, on every route."""

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from Backend.fastapi.main import app

EXPECTED = {
    "x-frame-options": "SAMEORIGIN",
    "x-content-type-options": "nosniff",
    "referrer-policy": "strict-origin-when-cross-origin",
}


@pytest.fixture
def client():
    # SessionMiddleware is added at start-up in production, see __main__.py.
    wrapped = SessionMiddleware(app, secret_key="k" * 32)
    return AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://testserver")


@pytest.mark.parametrize("path", ["/status", "/login", "/manifest.webmanifest", "/pwa-icon.svg"])
async def test_fixed_headers_are_on_every_kind_of_response(client, path):
    async with client:
        response = await client.get(path)
    assert response.status_code < 500
    for name, value in EXPECTED.items():
        assert response.headers.get(name) == value, (path, name)


async def test_headers_survive_a_redirect(client):
    async with client:
        response = await client.get("/logout", follow_redirects=False)
    assert response.status_code in (302, 303)
    for name, value in EXPECTED.items():
        assert response.headers.get(name) == value


async def test_an_error_response_carries_them_too(client):
    async with client:
        response = await client.get("/no-such-page", follow_redirects=False)
    # A browser is sent to /login; the redirect itself carries the headers.
    assert response.status_code in (302, 303, 404)
    assert response.headers.get("x-content-type-options") == "nosniff"


async def test_a_route_keeps_the_value_it_set_itself():
    """The middleware fills gaps, it does not overwrite a route's own choice."""
    from Backend.fastapi.main import SettleHeadersMiddleware

    captured = {}

    async def app_returning_own_header(scope, receive, send):
        response = PlainTextResponse("x", headers={"X-Frame-Options": "DENY"})
        await response(Request(scope), receive, send)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            captured["headers"] = dict(message["headers"])

    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}
    await SettleHeadersMiddleware(app_returning_own_header)(scope, receive, send)

    assert captured["headers"][b"x-frame-options"] == b"DENY"
    assert captured["headers"][b"x-content-type-options"] == b"nosniff"
