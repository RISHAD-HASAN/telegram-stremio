"""Metadata lookups: cancelled and empty lookups, map downloads, failed searches."""
import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest

from Backend.helper.metadata import common, episode_maps
from Backend.helper.metadata.providers import anilist, jikan

XML = b'<anime-list><anime anidbid="1" tvdbid="2" imdbid="tt3"><name>x</name></anime></anime-list>'
BRIDGE = {"mal:1": {"tvdb_show:8:s2": {"1-2": "1-2"}}}


@pytest.fixture(autouse=True)
def clean():
    common.forget_lookups()
    common._INFLIGHT.clear()
    yield
    common.forget_lookups()
    common._INFLIGHT.clear()


@pytest.fixture
def clock(monkeypatch):
    """Moves the monotonic and wall clock of the two modules, not of asyncio."""
    now = SimpleNamespace(t=1000.0)
    fake = SimpleNamespace(monotonic=lambda: now.t, time=lambda: time.time() + now.t - 1000.0)
    monkeypatch.setattr(common, "time", fake)
    monkeypatch.setattr(episode_maps, "time", fake)
    return now


def producer(*results):
    calls = []

    async def produce():
        calls.append(None)
        result = results[min(len(calls), len(results)) - 1]
        if isinstance(result, BaseException):
            raise result
        return result

    return produce, calls


def look(store, produce, key="k"):
    return asyncio.run(asyncio.wait_for(common.cached_call(store, key, "ns", produce), 1))


async def hanging():
    """A lookup that runs until released, with one task doing it and two waiting."""
    store, release = {}, asyncio.Event()

    async def produce():
        await release.wait()
        return "found"

    tasks = [asyncio.create_task(common.cached_call(store, "k", "ns", produce)) for _ in range(3)]
    for _ in range(3):
        await asyncio.sleep(0)
    return store, release, tasks


def test_a_cancelled_lookup_does_not_block_the_key():
    async def main():
        store, release, (first, *waiters) = await hanging()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        for waiter in waiters:
            with pytest.raises(ConnectionError, match="lookup was cancelled"):
                await asyncio.wait_for(waiter, 1)
        assert not common._INFLIGHT and not store
        produce, _ = producer("again")
        assert await asyncio.wait_for(common.cached_call(store, "k", "ns", produce), 1) == "again"

    asyncio.run(main())


def test_a_cancelled_waiter_leaves_the_others_alone():
    async def main():
        store, release, (first, cancelled, other) = await hanging()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        assert await asyncio.wait_for(asyncio.gather(first, other), 1) == ["found", "found"]
        assert store == {"k": "found"}

    asyncio.run(main())


def test_an_error_reaches_every_caller_and_is_not_kept():
    async def main():
        store, calls = {}, []

        async def produce():
            calls.append(None)
            await asyncio.sleep(0)
            raise ValueError("boom")

        results = await asyncio.gather(
            *[common.cached_call(store, "k", "ns", produce) for _ in range(3)], return_exceptions=True
        )
        assert [type(r) for r in results] == [ValueError] * 3
        assert len(calls) == 1 and not store and not common._INFLIGHT

    asyncio.run(main())


@pytest.mark.parametrize("empty", [None, {}, []])
def test_an_empty_result_is_asked_again_after_ten_minutes(clock, empty):
    assert common.EMPTY_RESULT_SECONDS == 600
    store = {}
    produce, calls = producer(empty, "found")
    assert look(store, produce) == empty
    assert store == {"k": empty}  # stored raw
    clock.t += 599
    assert look(store, produce) == empty and len(calls) == 1
    clock.t += 2
    assert look(store, produce) == "found" and len(calls) == 2
    clock.t += 10**6
    assert look(store, produce) == "found" and len(calls) == 2


def test_a_stored_empty_value_without_a_time_is_expired():
    produce, calls = producer("found")
    assert look({"k": None}, produce) == "found" and len(calls) == 1


def test_a_stored_real_value_is_used_without_a_lookup():
    produce, calls = producer("new")
    assert look({"k": "kept"}, produce) == "kept" and not calls


def test_forget_lookups_forgets_the_time_of_an_empty_result():
    produce, _ = producer(None)
    look({}, produce)
    assert ("ns", "k") in common._EMPTY_SINCE
    common.forget_lookups()
    assert not common._EMPTY_SINCE


class Client:
    """Answers the downloads with the given files by name; everything else fails."""

    def __init__(self, files=None, status=None):
        self.files, self.status, self.calls = files or {}, status, []

    async def get(self, url):
        self.calls.append(url)
        data = self.files.get(url.rsplit("/", 1)[1])
        if data is None and self.status is None:
            raise OSError("no network")
        return SimpleNamespace(status_code=200 if data else self.status, content=data or b"error")


@pytest.fixture
def maps(monkeypatch, tmp_path, clock):
    for name, value in {
        "_anime_lists": {}, "_anime_lists_by_imdb": {}, "_anime_lists_loaded_at": 0.0,
        "_anime_lists_failed_at": float("-inf"), "_anibridge": {}, "_anibridge_loaded_at": 0.0,
        "_anibridge_failed_at": float("-inf"), "_CACHE_DIR": str(tmp_path),
    }.items():
        monkeypatch.setattr(episode_maps, name, value)

    def use(client):
        async def get_client():
            return client

        monkeypatch.setattr(episode_maps, "_get_client", get_client)
        monkeypatch.setattr(episode_maps, "_anime_lists_lock", asyncio.Lock())
        monkeypatch.setattr(episode_maps, "_anibridge_lock", asyncio.Lock())
        return client

    def old_file(name, data):
        path = tmp_path / name
        path.write_bytes(data)
        then = time.time() - 3 * 24 * 3600
        os.utime(path, (then, then))

    return SimpleNamespace(use=use, old_file=old_file, clock=clock)


# (function, downloads in one attempt)
ENSURE = [("ensure_anime_lists", 1), ("ensure_anibridge", 2)]


@pytest.mark.parametrize("name,downloads", ENSURE)
@pytest.mark.parametrize("status", [None, 503])
def test_a_failed_download_is_not_repeated_for_ten_minutes(maps, name, downloads, status):
    client = maps.use(Client(status=status))
    ensure = getattr(episode_maps, name)

    async def main():
        assert await ensure() == {}
        maps.clock.t += 599
        assert await ensure() == {}
        assert len(client.calls) == downloads
        maps.clock.t += 2
        await ensure()
        assert len(client.calls) == 2 * downloads

    asyncio.run(main())


def test_lookups_waiting_together_share_one_failed_attempt(maps):
    client = maps.use(Client())

    async def main():
        await asyncio.gather(*[episode_maps.ensure_anime_lists() for _ in range(5)])

    asyncio.run(main())
    assert len(client.calls) == 1


def test_an_old_anime_list_on_disk_is_used_when_the_download_fails(maps):
    maps.old_file("anime-list-master.xml", XML)
    client = maps.use(Client())

    async def main():
        assert list(await episode_maps.ensure_anime_lists()) == [1]
        maps.clock.t += 3600  # an old copy counts as loaded for 24 hours
        assert list(await episode_maps.ensure_anime_lists()) == [1]

    asyncio.run(main())
    assert len(client.calls) == 1


def test_a_new_anime_list_is_preferred_to_the_old_copy(maps):
    maps.old_file("anime-list-master.xml", XML)
    maps.use(Client({"anime-list-master.xml": XML.replace(b'anidbid="1"', b'anidbid="9"')}))
    assert list(asyncio.run(episode_maps.ensure_anime_lists())) == [9]


@pytest.mark.parametrize("name", ["mappings.min.json", "mappings.json.zst"])
def test_an_old_anibridge_copy_is_used_when_the_download_fails(maps, name):
    data = json.dumps(BRIDGE).encode()
    if name.endswith("zst"):
        data = pytest.importorskip("zstandard").ZstdCompressor().compress(data)
    maps.old_file(name, data)
    client = maps.use(Client())

    async def main():
        assert await episode_maps.ensure_anibridge() == BRIDGE
        assert await episode_maps.ensure_anibridge() == BRIDGE

    asyncio.run(main())
    assert len(client.calls) == 2


@pytest.mark.parametrize("name,downloads", ENSURE)
def test_maps_in_memory_stay_when_the_refresh_fails(maps, name, downloads):
    ensure = getattr(episode_maps, name)
    maps.use(Client({"anime-list-master.xml": XML, "mappings.min.json": json.dumps(BRIDGE).encode()}))

    async def main():
        loaded = dict(await ensure())
        assert loaded
        for path in os.listdir(episode_maps._CACHE_DIR):
            maps.old_file(path, b"old")
        maps.clock.t += 25 * 3600
        client = maps.use(Client())
        assert await ensure() == loaded
        assert await ensure() == loaded
        assert len(client.calls) == downloads

    asyncio.run(main())


def answers(monkeypatch, *replies):
    calls = []

    async def post(payload):
        calls.append(payload)
        return replies[min(len(calls), len(replies)) - 1]

    monkeypatch.setattr(anilist, "_rate_limited_post", post)
    return calls


def test_a_failed_anilist_search_is_not_cached(monkeypatch):
    found = {"data": {"Page": {"media": [{"id": 5, "title": {"romaji": "Mushishi"}}]}}}
    calls = answers(monkeypatch, None, found)

    async def main():
        assert await anilist.search_anilist("Mushishi") == []
        assert len(await anilist.search_anilist("Mushishi")) == 1
        assert len(await anilist.search_anilist("Mushishi")) == 1

    asyncio.run(main())
    assert len(calls) == 2


def test_an_anilist_answer_without_results_is_cached(monkeypatch):
    calls = answers(monkeypatch, {"data": {"Page": {"media": []}}})

    async def main():
        assert await anilist.search_anilist("Nothing") == []
        assert await anilist.search_anilist("Nothing") == []

    asyncio.run(main())
    assert len(calls) == 1


@pytest.mark.parametrize("query", ["[Group] Mushishi (BD)", "Mushishi [1080p][AB12] (Dual Audio)"])
def test_jikan_query_loses_brackets_and_parentheses(query):
    assert jikan._clean_query(query) == "Mushishi"
