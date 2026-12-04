"""Settings > Cloudflare > Test connection: one signed request, a plain verdict, nothing saved."""

import httpx
import pytest

from Backend.helper import cf_stream

SECRET = "worker-secret"


@pytest.fixture
def worker(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "down.example":
            raise httpx.ConnectError("connection refused")
        if request.url.path != "/api/sync":
            return httpx.Response(404)
        signed = cf_stream.verify_worker_request(
            "POST", "/api/sync", request.content,
            request.headers.get("x-cf-time", ""), request.headers.get("x-cf-sig", ""), secret=SECRET,
        )
        return httpx.Response(200 if signed else 401)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(cf_stream.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    return seen


async def test_right_url_and_secret(worker):
    result = await cf_stream.test_worker("https://worker.example/", SECRET)

    assert result["ok"] is True
    assert len(worker) == 1 and str(worker[0].url) == "https://worker.example/api/sync"


async def test_wrong_secret_is_named(worker):
    result = await cf_stream.test_worker("https://worker.example", "not-the-secret")

    assert result["ok"] is False
    assert "secret" in result["message"]


async def test_wrong_address_is_named(worker):
    result = await cf_stream.test_worker("https://worker.example/some/page", SECRET)

    assert result["ok"] is False
    assert "404" in result["message"]


async def test_unreachable_worker(worker):
    result = await cf_stream.test_worker("https://down.example", SECRET)

    assert result["ok"] is False
    assert result["message"].startswith("Could not reach the Worker")


@pytest.mark.parametrize("url, secret", [("", SECRET), ("https://worker.example", ""), ("worker.example", SECRET)])
async def test_incomplete_input_sends_nothing(worker, monkeypatch, url, secret):
    monkeypatch.setattr(cf_stream.SettingsManager, "current",
                        staticmethod(lambda: type("S", (), {"cf_stream_url": "", "cf_stream_secret": ""})()))

    result = await cf_stream.test_worker(url, secret)

    assert result["ok"] is False
    assert worker == []
