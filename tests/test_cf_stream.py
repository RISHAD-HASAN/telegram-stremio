"""Cloudflare stream links: signing, expiry, and the Worker -> app handshake."""

import hashlib
import hmac
import time

import pytest

from Backend.helper import cf_stream
from Backend.helper.settings_manager import SettingsManager


class Settings:
    """The handful of settings the Cloudflare helpers read."""

    def __init__(self, url="https://cf.example", secret="s3cret", mode="proxy"):
        self.cf_stream_url = url
        self.cf_stream_secret = secret
        self.cf_stream_mode = mode


@pytest.fixture
def settings(monkeypatch):
    current = Settings()
    monkeypatch.setattr(SettingsManager, "current", classmethod(lambda cls: current))
    return current


def sign(secret, message):
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def test_nothing_is_signed_while_the_feature_is_off(settings):
    settings.cf_stream_mode = "off"
    assert cf_stream.cf_enabled() is False


def test_a_url_and_a_secret_are_both_needed(settings):
    settings.cf_stream_url = ""
    assert cf_stream.cf_enabled() is False
    settings.cf_stream_url, settings.cf_stream_secret = "https://cf.example", ""
    assert cf_stream.cf_enabled() is False
    settings.cf_stream_secret = "s3cret"
    assert cf_stream.cf_enabled() is True


def test_a_link_signs_only_the_path_and_the_expiry(settings):
    url = cf_stream.cf_stream_url("tok", "fileid", "video.mkv")
    assert url.startswith("https://cf.example/dl/tok/fileid/video.mkv?e=")
    exp = int(url.split("e=")[1].split("&")[0])
    sig = url.split("s=")[1]
    assert sig == sign("s3cret", f"/dl/tok/fileid:{exp}")[:32]


def test_the_file_name_can_change_without_breaking_the_link(settings):
    first = cf_stream.cf_stream_url("tok", "fileid", "video.mkv")
    second = cf_stream.cf_stream_url("tok", "fileid", "Video.mkv")
    assert first.split("?")[1] == second.split("?")[1]


def test_a_link_for_another_file_or_token_has_another_signature(settings):
    a = cf_stream.cf_stream_url("tok", "one", "v.mkv")
    b = cf_stream.cf_stream_url("tok", "two", "v.mkv")
    c = cf_stream.cf_stream_url("other", "one", "v.mkv")
    assert len({a.split("s=")[1], b.split("s=")[1], c.split("s=")[1]}) == 3


def test_a_link_is_valid_for_the_documented_two_days(settings):
    before = int(time.time())
    exp = int(cf_stream.cf_stream_url("t", "f", "v.mkv").split("e=")[1].split("&")[0])
    assert abs(exp - (before + cf_stream.LINK_TTL)) <= 1
    assert cf_stream.LINK_TTL == 48 * 3600


def test_another_secret_makes_another_signature(settings):
    assert cf_stream.cf_stream_url("t", "f", "v.mkv", secret="a").split("s=")[1] != \
           cf_stream.cf_stream_url("t", "f", "v.mkv", secret="b").split("s=")[1]


# --------------------------------------------------------------------------
# Requests the Worker signs
# --------------------------------------------------------------------------

def test_a_freshly_signed_worker_request_is_accepted(settings):
    ts = str(int(time.time()))
    sig = sign("s3cret", f'{ts}\nPOST /api/sync\n{{"a": 1}}')
    assert cf_stream.verify_worker_request("POST", "/api/sync", b'{"a": 1}', ts, sig) is True


def test_a_stale_request_is_refused(settings):
    ts = str(int(time.time()) - cf_stream.REQUEST_MAX_AGE - 5)
    sig = sign("s3cret", f"{ts}\nGET /dl/t/1\n")
    assert cf_stream.verify_worker_request("GET", "/dl/t/1", b"", ts, sig) is False


def test_a_request_claiming_to_be_from_the_future_is_refused(settings):
    ts = str(int(time.time()) + cf_stream.REQUEST_MAX_AGE + 5)
    sig = sign("s3cret", f"{ts}\nGET /dl/t/1\n")
    assert cf_stream.verify_worker_request("GET", "/dl/t/1", b"", ts, sig) is False


def test_the_method_path_and_body_are_all_signed(settings):
    ts = str(int(time.time()))
    sig = sign("s3cret", f"{ts}\nPOST /api/sync\n{{}}")
    assert cf_stream.verify_worker_request("POST", "/api/sync", b"{}", ts, sig) is True
    # any of the three changing invalidates it
    assert cf_stream.verify_worker_request("GET", "/api/sync", b"{}", ts, sig) is False
    assert cf_stream.verify_worker_request("POST", "/api/sync/x", b"{}", ts, sig) is False
    assert cf_stream.verify_worker_request("POST", "/api/sync", b'{"a":1}', ts, sig) is False


def test_a_signature_from_another_secret_is_refused(settings):
    ts = str(int(time.time()))
    sig = sign("wrong", f"{ts}\nPOST /api/sync\n{{}}")
    assert cf_stream.verify_worker_request("POST", "/api/sync", b"{}", ts, sig) is False


@pytest.mark.parametrize("ts, sig", [
    ("", "abc"), ("abc", "abc"), ("0", ""), (str(int(time.time())), ""),
    (str(int(time.time())), "not-the-signature"),
])
def test_a_missing_or_unreadable_header_is_refused(settings, ts, sig):
    assert cf_stream.verify_worker_request("POST", "/api/sync", b"{}", ts, sig) is False


def test_no_secret_configured_refuses_everything(settings):
    settings.cf_stream_secret = ""
    ts = str(int(time.time()))
    assert cf_stream.verify_worker_request("POST", "/api/sync", b"{}", ts, sign("", f"{ts}\nPOST /api/sync\n{{}}")) is False


def test_a_body_that_is_not_utf8_does_not_raise(settings):
    ts = str(int(time.time()))
    decoded = b"\xff\xfe".decode("utf-8", "replace")       # what the check signs
    sig = sign("s3cret", f"{ts}\nPOST /api/sync\n{decoded}")
    assert cf_stream.verify_worker_request("POST", "/api/sync", b"\xff\xfe", ts, sig) is True


# --------------------------------------------------------------------------
# Testing the Worker from the settings page
# --------------------------------------------------------------------------

class Responder:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def install_transport(monkeypatch, responder=None, raises=None, recorded=None):
    class Client:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, content=None, headers=None):
            if recorded is not None:
                recorded.update(url=url, content=content, headers=headers or {}, kwargs=self.kwargs)
            if raises is not None:
                raise raises
            return responder

    monkeypatch.setattr(cf_stream.httpx, "AsyncClient", Client)


async def test_a_worker_that_accepts_the_secret(settings, monkeypatch):
    recorded = {}
    install_transport(monkeypatch, Responder(200), recorded=recorded)
    result = await cf_stream.test_worker()
    assert result["ok"] is True
    assert "accepted" in result["message"]
    assert recorded["url"] == "https://cf.example/api/sync"
    assert recorded["headers"]["content-type"] == "application/json"
    # the probe is signed exactly like a real sync
    assert recorded["headers"]["x-cf-sig"] == sign(
        "s3cret", f'{recorded["headers"]["x-cf-time"]}\nPOST /api/sync\n{{}}')


async def test_a_reachable_worker_with_the_wrong_secret(settings, monkeypatch):
    install_transport(monkeypatch, Responder(403), None)
    result = await cf_stream.test_worker()
    assert result["ok"] is False
    assert "secret is wrong" in result["message"]


async def test_a_worker_answering_an_error_is_reported_with_the_code(settings, monkeypatch):
    install_transport(monkeypatch, Responder(502), None)
    result = await cf_stream.test_worker()
    assert result["ok"] is False
    assert "502" in result["message"]


async def test_a_worker_that_cannot_be_reached(settings, monkeypatch):
    install_transport(monkeypatch, raises=OSError("no route to host"))
    result = await cf_stream.test_worker()
    assert result["ok"] is False
    assert "Could not reach" in result["message"]


async def test_a_url_that_is_not_http_is_refused_before_any_request(settings, monkeypatch):
    install_transport(monkeypatch, Responder(200), recorded={})
    result = await cf_stream.test_worker(url="cf.example")
    assert result["ok"] is False
    assert "https://" in result["message"]


async def test_a_missing_url_is_refused(settings, monkeypatch):
    settings.cf_stream_url = ""
    install_transport(monkeypatch, Responder(200))
    assert (await cf_stream.test_worker())["ok"] is False


async def test_a_missing_secret_is_refused(settings, monkeypatch):
    settings.cf_stream_secret = ""
    install_transport(monkeypatch, Responder(200))
    assert (await cf_stream.test_worker())["ok"] is False


async def test_a_trailing_slash_in_the_url_does_not_double(settings, monkeypatch):
    recorded = {}
    install_transport(monkeypatch, Responder(200), recorded=recorded)
    await cf_stream.test_worker(url="https://cf.example/")
    assert recorded["url"] == "https://cf.example/api/sync"


async def test_the_worker_is_notified_only_when_the_feature_is_on(settings, monkeypatch):
    recorded = {}
    install_transport(monkeypatch, Responder(200), recorded=recorded)
    settings.cf_stream_mode = "off"
    await cf_stream.notify_worker()
    assert recorded == {}
    settings.cf_stream_mode = "proxy"
    await cf_stream.notify_worker()
    assert recorded["url"] == "https://cf.example/api/sync"


async def test_a_failing_notification_is_logged_not_raised(settings, monkeypatch):
    install_transport(monkeypatch, Responder(500, "boom"))
    await cf_stream.notify_worker()           # must not raise
