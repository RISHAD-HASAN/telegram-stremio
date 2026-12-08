"""Cloudflare Worker streams shown like local ones on the dashboard.

The Worker reports its live streams every few seconds; they have to appear,
count towards the bot workload, and be retired when the reports stop.
"""

import asyncio
import time
from collections import deque

import pytest

from Backend.helper import cf_live


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """Each test starts from an empty dashboard and a stubbed title lookup."""
    monkeypatch.setattr(cf_live, "ACTIVE_STREAMS", {})
    monkeypatch.setattr(cf_live, "RECENT_STREAMS", deque(maxlen=50))
    monkeypatch.setattr(cf_live, "work_loads", {0: 0, 1: 0})
    monkeypatch.setattr(cf_live, "client_avg_mbps", {})

    async def lookup_title(file_ref=None, name=""):
        return f"Title of {name}"

    class Store:
        def __init__(self):
            self.logged = []

        async def log_stream_stats(self, entry):
            self.logged.append(entry)

        async def get_api_token(self, token):
            return {"name": f"user-{token}"} if token else None

    store = Store()

    async def get_api_token(token):
        return await store.get_api_token(token)

    monkeypatch.setattr(cf_live, "db", type("Db", (), {"log_stream_stats": staticmethod(store.log_stream_stats)}))
    monkeypatch.setattr(cf_live.db, "get_api_token", staticmethod(get_api_token), raising=False)
    monkeypatch.setattr(cf_live, "personal_mode", lambda: False)
    yield store

    # the module itself keeps the real dicts, so restore them for the next test
    from Backend.helper import custom_dl
    monkeypatch.setattr(cf_live, "ACTIVE_STREAMS", custom_dl.ACTIVE_STREAMS)
    monkeypatch.setattr(cf_live, "RECENT_STREAMS", custom_dl.RECENT_STREAMS)


class Router:
    """Stand-in for the stream route module, so the title lookup is not touched."""

    @staticmethod
    async def _lookup_title(file_ref, name):
        return f"Title of {name}"


@pytest.fixture(autouse=True)
def stub_lookup(monkeypatch):
    import sys
    import types

    module = types.ModuleType("Backend.fastapi.routes.stream_routes")
    module._lookup_title = Router._lookup_title
    monkeypatch.setitem(sys.modules, "Backend.fastapi.routes.stream_routes", module)


def report(identifier, token="t1", name="episode.mkv", bytes_=0, since=None, last=None, **extra):
    payload = {
        "id": identifier, "token": token, "name": name, "bytes": bytes_,
        "msg": 42, "chat": -100, "ip": "1.2.3.4",
    }
    if since is not None:
        payload["since"] = since
    if last is not None:
        payload["last"] = last
    payload.update(extra)
    return payload


async def test_a_reported_stream_appears_on_the_dashboard(clean_state):
    now = time.time()
    await cf_live.apply_report("worker-1", 0, 2, [report("a", bytes_=5 * 1024 ** 2, since=now * 1000)])
    entry = cf_live.ACTIVE_STREAMS["cf-a"]
    assert entry["status"] == "active"
    assert entry["meta"]["source"] == "cloudflare"
    assert entry["meta"]["cf_member"] == "worker-1"
    assert entry["meta"]["title"] == "Title of episode.mkv"
    assert entry["meta"]["user_name"] == "user-t1"
    assert cf_live.work_loads[0] == 1


async def test_the_transfer_rate_is_worked_out_between_reports(clean_state):
    start = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=0, since=start * 1000, last=start * 1000)])
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=10 * 1024 ** 2, since=start * 1000, last=(start + 2) * 1000)])
    entry = cf_live.ACTIVE_STREAMS["cf-a"]
    assert entry["total_bytes"] == 10 * 1024 ** 2
    assert 4.0 < entry["instant_mbps"] < 6.0        # 10 MiB in 2 s
    assert entry["peak_mbps"] >= entry["instant_mbps"]


async def test_a_single_report_without_elapsed_time_is_not_a_division_by_zero(clean_state):
    now = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=1024, since=now * 1000, last=now * 1000)])
    entry = cf_live.ACTIVE_STREAMS["cf-a"]
    assert entry["instant_mbps"] == 0.0
    assert entry["avg_mbps"] == 0.0


async def test_the_average_uses_the_whole_life_of_the_stream(clean_state):
    start = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=0, since=start * 1000, last=start * 1000)])
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=8 * 1024 ** 2, since=start * 1000, last=(start + 4) * 1000)])
    entry = cf_live.ACTIVE_STREAMS["cf-a"]
    assert 1.9 < entry["avg_mbps"] < 2.1            # 8 MiB over 4 s


async def test_a_report_without_timestamps_still_counts(clean_state):
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=1024)])
    assert "cf-a" in cf_live.ACTIVE_STREAMS


async def test_a_stream_that_stops_being_reported_is_finished(clean_state):
    now = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=1024, since=now * 1000, last=now * 1000)])
    await cf_live.apply_report("w", 0, 2, [])
    assert "cf-a" not in cf_live.ACTIVE_STREAMS
    assert cf_live.RECENT_STREAMS[0]["status"] == "finished"
    assert cf_live.work_loads[0] == 0


async def test_another_worker_ending_its_streams_does_not_touch_this_one(clean_state):
    now = time.time()
    await cf_live.apply_report("w1", 0, 2, [report("a", since=now * 1000, last=now * 1000)])
    await cf_live.apply_report("w2", 1, 2, [report("b", since=now * 1000, last=now * 1000)])
    await cf_live.apply_report("w2", 1, 2, [])
    assert "cf-a" in cf_live.ACTIVE_STREAMS
    assert "cf-b" not in cf_live.ACTIVE_STREAMS


async def test_a_local_stream_is_never_retired_by_a_worker_report(clean_state):
    cf_live.ACTIVE_STREAMS["local-1"] = {
        "status": "active", "meta": {"source": "telegram"}, "last_ts": time.time(), "start_ts": time.time(),
    }
    await cf_live.apply_report("w", 0, 2, [])
    assert "local-1" in cf_live.ACTIVE_STREAMS


async def test_personal_mode_does_not_look_up_a_token(clean_state, monkeypatch):
    monkeypatch.setattr(cf_live, "personal_mode", lambda: True)
    now = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", token="abc", since=now * 1000, last=now * 1000)])
    assert cf_live.ACTIVE_STREAMS["cf-a"]["meta"]["user_name"] == "Unknown"


async def test_a_stream_without_a_token_is_not_looked_up(clean_state):
    now = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", token="", since=now * 1000, last=now * 1000)])
    assert cf_live.ACTIVE_STREAMS["cf-a"]["meta"]["user_name"] == "Unknown"


async def test_the_average_speed_of_a_bot_is_updated_when_a_stream_ends(clean_state):
    now = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=0, since=now * 1000, last=now * 1000)])
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=2 * 1024 ** 2, since=now * 1000, last=(now + 2) * 1000)])
    await cf_live.apply_report("w", 0, 2, [])
    assert cf_live.client_avg_mbps[0] > 0
    # a second stream averages with the first instead of replacing it
    first = cf_live.client_avg_mbps[0]
    await cf_live.apply_report("w", 0, 2, [report("b", bytes_=0, since=now * 1000, last=now * 1000)])
    await cf_live.apply_report("w", 0, 2, [report("b", bytes_=8 * 1024 ** 2, since=now * 1000, last=(now + 2) * 1000)])
    await cf_live.apply_report("w", 0, 2, [])
    assert cf_live.client_avg_mbps[0] != first


async def test_a_finished_stream_is_written_to_the_history(clean_state):
    store = clean_state
    now = time.time()
    await cf_live.apply_report("w", 0, 2, [report("a", bytes_=1024, since=now * 1000, last=now * 1000)])
    await cf_live.apply_report("w", 0, 2, [])
    await asyncio.sleep(0)          # the log is a background task
    assert len(store.logged) == 1
    assert store.logged[0]["stream_id"] == "cf-a"


async def test_a_stream_is_active_while_its_reports_are_fresh():
    now = time.time()
    fresh = {"status": "active", "reported_at": now - 5, "meta": {"source": "cloudflare"}}
    stale = {"status": "active", "reported_at": now - 120, "meta": {"source": "cloudflare"}}
    assert cf_live.is_active_stream(fresh, now) is True
    assert cf_live.is_active_stream(stale, now) is False


def test_a_local_stream_is_active_without_a_report_time():
    entry = {"status": "active", "meta": {"source": "telegram"}}
    assert cf_live.is_active_stream(entry, time.time()) is True


def test_a_finished_stream_is_not_active():
    assert cf_live.is_active_stream({"status": "finished", "meta": {}}, time.time()) is False
