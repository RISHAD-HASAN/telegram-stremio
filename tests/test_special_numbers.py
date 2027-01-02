"""The one-time pass moves TMDB-named specials to their page numbers. Run: python -m pytest tests"""

import asyncio
import copy
import re
from datetime import datetime
from pathlib import Path

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.helper import database, special_numbers, subtitles
from Backend.helper.database import Database
from Backend.helper.metadata import resolvers
from Backend.helper.metadata.providers import cinemeta
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.helper.special_numbers import correct_special_numbers

PAGE = {1: "Tea at Midnight", 2: "The Long Ferry (1)", 3: "The Long Ferry (2)", 4: "Copper Moon",
        5: "Making of Silver Rain", 6: "Paper Lantern Club: Snow Day", 7: "Encore Night", 8: "Encore Night",
        9: "Salt & Café"}
UPDATED = datetime(2020, 1, 2, 3, 4, 5)
TEXT_FIELDS = ("title", "episode_backdrop", "overview", "released")


def page_entry(n):
    return {"title": PAGE[n], "image": f"img{n}", "plot": f"plot{n}", "released": f"2020-01-0{n}"}


def page_text(n):
    return {"title": PAGE[n], "episode_backdrop": f"img{n}", "overview": f"plot{n}", "released": f"2020-01-0{n}"}


def tmdb_name(title, number, extra=""):
    return f"Paper.Lantern.Club.(2020).S00E{number:02d}.{title.replace(' ', '.')}.1080p.WEB-DL{extra}.mkv"


def entry(file_id, title, number, **more):
    return {"quality": "1080p", "id": file_id, "name": tmdb_name(title, number, f".{file_id}"),
            "size": "1GB", **more}


def other(file_id, name=None):
    return {"quality": "1080p", "id": file_id, "name": name or f"Paper Lantern Club - S00E05 - {file_id}.mkv",
            "size": "1GB"}


def episode(number, *files, **text):
    return {"episode_number": number, "title": f"old title {number}", "episode_backdrop": f"old img {number}",
            "overview": f"old plot {number}", "released": "1999-01-01", "absolute_episode": None,
            "telegram": list(files), **text}


def show(_id, *episodes, imdb="tt1", regular=None):
    seasons = [{"season_number": 0, "episodes": list(episodes)}]
    if regular:
        seasons.append({"season_number": 1, "episodes": regular})
    return {"_id": _id, "tmdb_id": _id, "imdb_id": imdb, "title": "Paper Lantern Club", "updated_on": UPDATED,
            "seasons": seasons}


def sub(_id, title, named, stored, source="auto", imdb="tt1"):
    name = f"Paper.Lantern.Club.(2020).S00E{named:02d}.{title.replace(' ', '.')}.1080p.English.srt"
    return {"_id": _id, "imdb_id": imdb, "season": 0, "episode": stored, "source": source, "name": name}


def words(text):
    return " " + " ".join(re.findall(r"[a-z0-9]+", text.lower())) + " "


async def fake_on_page(name, imdb_id, title):
    assert not special_numbers.library_lock.locked()
    if "(2020)" not in name or not imdb_id.startswith("tt"):
        return None
    fits = [(n, t) for n, t in PAGE.items() if words(t) in words(name)]
    return fits[0] if len(fits) == 1 else None


class Lookups:
    """Records every request of the pass and can act inside one."""

    def __init__(self):
        self.calls = []
        self.hook = None

    async def on_page(self, name, imdb_id, title):
        self.calls.append(("page", imdb_id, name))
        return await fake_on_page(name, imdb_id, title)

    async def season(self, imdb_id, season, number):
        assert not special_numbers.library_lock.locked()
        assert season == 0
        self.calls.append(("season", imdb_id, number))
        if self.hook:
            await self.hook(imdb_id, number)
        return page_entry(number) if number in PAGE else None


@pytest.fixture
def lookups(monkeypatch):
    fake = Lookups()
    monkeypatch.setattr(resolvers, "special_on_page", fake.on_page, raising=False)
    monkeypatch.setattr(cinemeta, "cached_season", fake.season)
    monkeypatch.setattr(cinemeta, "failed_requests", 0)
    return fake


@pytest.fixture
def db(monkeypatch):
    # A fresh lock per test: an asyncio.Lock stays bound to the event loop that first waited for it
    lock = asyncio.Lock()
    monkeypatch.setattr(database, "library_lock", lock)
    monkeypatch.setattr(special_numbers, "library_lock", lock)
    SettingsManager._current = Settings({"replace_mode": False, "duplicate_protection": False})
    client = AsyncMongoMockClient()
    db = Database.__new__(Database)
    db.current_db_index = 1
    db.dbs = {"tracking": client["tracking"], "storage_1": client["library"]}
    monkeypatch.setattr(subtitles, "db", db)
    return db


async def put(db, shows=(), subs=(), storage="storage_1"):
    for doc in shows:
        await db.dbs[storage]["tv"].insert_one(copy.deepcopy(doc))
    for doc in subs:
        await db.dbs["tracking"]["subtitles"].insert_one(dict(doc))


async def get(db, _id=1, storage="storage_1"):
    return await db.dbs[storage]["tv"].find_one({"_id": _id})


async def snapshot(db):
    return (await db.dbs["storage_1"]["tv"].find({}).to_list(None),
            await db.dbs["tracking"]["subtitles"].find({}).to_list(None))


async def marker(db):
    return await db.dbs["tracking"]["state"].find_one({"_id": "special_numbers"})


def season0(doc):
    return {e["episode_number"]: e for e in next(s for s in doc["seasons"] if s["season_number"] == 0)["episodes"]}


def ids(doc):
    return sorted(f["id"] for s in doc["seasons"] for e in s["episodes"] for f in e["telegram"])


def text(ep):
    return {k: ep[k] for k in TEXT_FIELDS}


def run_pass(db, shows=(), subs=()):
    async def run():
        await put(db, shows, subs)
        await correct_special_numbers(db)
        return await get(db), await marker(db)

    return asyncio.run(run())


# 1
def test_two_specials_under_one_number(db, lookups):
    copper, rain = entry("a", "Copper Moon", 5), entry("b", "Making of Silver Rain", 5)
    doc, mark = run_pass(db, [show(1, episode(5, copper, rain))])
    eps = season0(doc)
    assert sorted(eps) == [4, 5]
    assert eps[4]["telegram"] == [copper] and eps[5]["telegram"] == [rain]
    assert text(eps[5]) == page_text(5)
    assert eps[4] == {"episode_number": 4, **page_text(4), "absolute_episode": None, "telegram": [copper]}
    assert mark


# 2
def test_target_number_taken(db, lookups):
    there, moved = entry("a", "Copper Moon", 4), entry("b", "Copper Moon", 5)
    four = episode(4, there)
    doc, _ = run_pass(db, [show(1, four, episode(5, moved))])
    assert season0(doc) == {4: {**four, "telegram": [there, moved]}}


def test_same_id_at_target_is_kept_once(db, lookups):
    there = entry("a", "Copper Moon", 4)
    doc, _ = run_pass(db, [show(1, episode(4, there), episode(5, entry("a", "Copper Moon", 5)))])
    assert season0(doc)[4]["telegram"] == [there]
    assert sorted(season0(doc)) == [4]


# 3
def test_swap(db, lookups):
    a, b = entry("a", "Copper Moon", 5), entry("b", "Making of Silver Rain", 4)
    doc, _ = run_pass(db, [show(1, episode(4, b), episode(5, a))])
    eps = season0(doc)
    assert eps[4]["telegram"] == [a] and eps[5]["telegram"] == [b]
    assert text(eps[4]) == page_text(4) and text(eps[5]) == page_text(5)
    assert [e["episode_number"] for e in doc["seasons"][0]["episodes"]] == [4, 5]
    assert ids(doc) == ["a", "b"]


def test_new_target_empty_episodes_split_and_dead(db, lookups):
    split = entry("a", "Tea at Midnight", 9, group_key="k",
                  parts=[{"part_number": 1, "msg_id": 1}, {"part_number": 2, "msg_id": 2}])
    dead = entry("b", "Copper Moon", 7, is_dead=True)
    empty_before = episode(8)
    stays = other("c")
    doc, _ = run_pass(db, [show(1, episode(9, split), empty_before, episode(7, dead), episode(5, stays))])
    eps = season0(doc)
    assert [e["episode_number"] for e in doc["seasons"][0]["episodes"]] == [1, 4, 5, 8]
    assert eps[1]["telegram"] == [split] and eps[4]["telegram"] == [dead]
    assert eps[8] == empty_before
    assert eps[5] == episode(5, stays)
    assert ids(doc) == ["a", "b", "c"]


@pytest.mark.parametrize("title, expected", [
    ("old title 5", page_text(5)),
    ("Extra, watch after episode 3", None),
])
def test_text_of_episode_that_lost_a_file(db, lookups, title, expected):
    five = episode(5, entry("a", "Copper Moon", 5), other("c"), title=title)
    doc, _ = run_pass(db, [show(1, five)])
    assert text(season0(doc)[5]) == (expected or text(five))


def test_text_stays_if_page_lacks_the_number(db, lookups):
    forty = episode(40, entry("a", "Copper Moon", 40), other("c"))
    doc, mark = run_pass(db, [show(1, forty)])
    assert season0(doc)[40] == {**forty, "telegram": [other("c")]}
    assert season0(doc)[4]["telegram"] and mark


# 4
def test_second_start_does_nothing(db, lookups):
    async def run():
        await put(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))], [sub(1, "Copper Moon", 5, 5)])
        await correct_special_numbers(db)
        assert await marker(db)
        # moved by hand
        doc = await get(db)
        doc["seasons"][0]["episodes"][0]["episode_number"] = 7
        await db.dbs["storage_1"]["tv"].replace_one({"_id": 1}, doc)
        before = await snapshot(db)
        lookups.calls.clear()
        await correct_special_numbers(db)
        assert lookups.calls == []
        assert await snapshot(db) == before

    asyncio.run(run())


# 5
def test_stopped_half_way(db, lookups):
    shows = [show(n, episode(5, entry(f"f{n}", "Copper Moon", 5)), imdb=f"tt{n}") for n in (1, 2, 3)]

    async def run():
        await put(db, shows, [sub(n, "Copper Moon", 5, 5, imdb=f"tt{n}") for n in (1, 2, 3)])
        before = [await get(db, n) for n in (1, 2, 3)]
        waiting = asyncio.Event()

        async def hang(imdb_id, number):
            if imdb_id == "tt2":
                waiting.set()
                await asyncio.Event().wait()
        lookups.hook = hang
        task = asyncio.create_task(correct_special_numbers(db))
        await asyncio.wait_for(waiting.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(season0(await get(db, 1))) == [4]
        assert [await get(db, n) for n in (2, 3)] == before[1:]
        assert not await marker(db)
        assert not special_numbers.library_lock.locked()

        lookups.hook = None
        await correct_special_numbers(db)
        for n in (1, 2, 3):
            doc = await get(db, n)
            assert list(season0(doc)) == [4] and ids(doc) == [f"f{n}"]
        assert [s["episode"] for s in (await snapshot(db))[1]] == [4, 4, 4]
        assert await marker(db)

    asyncio.run(run())


# 6
def test_stopped_between_files_and_subtitles(db, lookups):
    class Stopping:
        def __init__(self, real):
            self.real = real

        def find(self, *args, **kwargs):
            return self.real.find(*args, **kwargs)

        async def update_one(self, *args, **kwargs):
            raise asyncio.CancelledError

    async def run():
        await put(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))], [sub(1, "Copper Moon", 5, 5)])
        tracking = db.dbs["tracking"]
        db.dbs["tracking"] = {"state": tracking["state"], "subtitles": Stopping(tracking["subtitles"])}
        with pytest.raises(asyncio.CancelledError):
            await correct_special_numbers(db)
        db.dbs["tracking"] = tracking
        assert list(season0(await get(db))) == [4]
        assert (await snapshot(db))[1][0]["episode"] == 5 and not await marker(db)
        await correct_special_numbers(db)
        assert (await snapshot(db))[1][0]["episode"] == 4 and await marker(db)

    asyncio.run(run())


# 7
def test_cinemeta_not_reachable(db, lookups, monkeypatch):
    async def down(name, imdb_id, title):
        cinemeta.failed_requests = 1
        return None

    async def run():
        await put(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))], [sub(1, "Copper Moon", 5, 5)])
        before = await snapshot(db)
        monkeypatch.setattr(resolvers, "special_on_page", down, raising=False)
        await correct_special_numbers(db)
        assert await snapshot(db) == before and not await marker(db)
        # a new start
        cinemeta.failed_requests = 0
        monkeypatch.setattr(resolvers, "special_on_page", lookups.on_page, raising=False)
        await correct_special_numbers(db)
        assert list(season0(await get(db))) == [4]
        assert (await snapshot(db))[1][0]["episode"] == 4 and await marker(db)

    asyncio.run(run())


# 8
def test_an_error_in_one_show(db, lookups, monkeypatch):
    warnings = []
    monkeypatch.setattr(special_numbers.LOGGER, "warning", lambda message, *a: warnings.append(message))

    async def broken(imdb_id, number):
        if imdb_id == "tt1":
            raise KeyError("secret detail")
    lookups.hook = broken
    shows = [show(n, episode(5, entry(f"f{n}", "Copper Moon", 5)), imdb=f"tt{n}") for n in (1, 2)]

    async def run():
        await put(db, shows)
        before = await get(db, 1)
        await correct_special_numbers(db)
        assert await get(db, 1) == before
        assert list(season0(await get(db, 2))) == [4]
        assert not await marker(db)

    asyncio.run(run())
    assert len(warnings) == 1 and "KeyError" in warnings[0] and "secret" not in warnings[0]


def test_database_error_is_one_warning(db, lookups, monkeypatch):
    warnings = []
    monkeypatch.setattr(special_numbers.LOGGER, "warning", lambda message, *a: warnings.append(message))
    db.dbs = {}
    asyncio.run(correct_special_numbers(db))
    assert len(warnings) == 1 and "KeyError" in warnings[0]


# 9
def test_file_added_while_a_lookup_waits(db, lookups):
    added = other("new")

    async def add(imdb_id, number):
        lookups.hook = None
        doc = await get(db)
        doc["seasons"][0]["episodes"][0]["telegram"].append(added)
        await db.dbs["storage_1"]["tv"].replace_one({"_id": 1}, doc)
    lookups.hook = add
    moved = entry("a", "Copper Moon", 5)
    doc, mark = run_pass(db, [show(1, episode(5, moved))])
    assert season0(doc)[5]["telegram"] == [added] and season0(doc)[4]["telegram"] == [moved]
    assert mark


def test_writes_wait_for_the_library_lock(db, lookups, monkeypatch):
    # The test itself holds the lock, so these fakes do not assert that it is free
    async def on_page(name, imdb_id, title):
        return 4, PAGE[4]

    async def season(imdb_id, season_number, number):
        return page_entry(number)
    monkeypatch.setattr(resolvers, "special_on_page", on_page, raising=False)
    monkeypatch.setattr(cinemeta, "cached_season", season)

    async def run():
        await put(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))])
        before = await get(db)
        async with special_numbers.library_lock:
            task = asyncio.create_task(correct_special_numbers(db))
            await asyncio.sleep(0.2)
            assert await get(db) == before and not task.done()
        await asyncio.wait_for(task, 5)
        assert list(season0(await get(db))) == [4]

    asyncio.run(run())


def test_title_gone_when_read_again(db, lookups):
    async def delete(imdb_id, number):
        await db.dbs["storage_1"]["tv"].delete_one({"_id": 1})
    lookups.hook = delete
    doc, mark = run_pass(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))])
    assert doc is None and not mark


# 10
def test_what_does_not_change(db, lookups):
    regular = [episode(5, entry("r", "Copper Moon", 5))]
    no_target = other("n")
    main = show(1, episode(5, entry("a", "Copper Moon", 5), no_target), regular=regular)
    right = show(2, episode(4, entry("b", "Copper Moon", 4)), imdb="tt2")
    no_tt = show(3, episode(5, entry("c", "Copper Moon", 5)), imdb="tg3")
    film = {"_id": 9, "imdb_id": "tt9", "title": "Film", "updated_on": UPDATED,
            "telegram": [entry("m", "Copper Moon", 5)]}
    subs = [sub(1, "Copper Moon", 5, 5), sub(2, "Copper Moon", 5, 5, source="manual")]
    added = db.added

    async def run():
        await put(db, [main, right, no_tt], subs)
        await db.dbs["storage_1"]["movie"].insert_one(copy.deepcopy(film))
        before = [await get(db, n) for n in (2, 3)]
        film_before = await db.dbs["storage_1"]["movie"].find_one({"_id": 9})
        await correct_special_numbers(db)
        doc = await get(db)
        assert doc["updated_on"] == UPDATED and db.added == added
        assert doc["seasons"][1] == main["seasons"][1]
        assert season0(doc)[5]["telegram"] == [no_target]
        assert [await get(db, n) for n in (2, 3)] == before
        assert await db.dbs["storage_1"]["movie"].find_one({"_id": 9}) == film_before
        assert [s["episode"] for s in (await snapshot(db))[1]] == [4, 5]
        assert [s["_id"] for s in await subtitles.get_subtitles_for("tt1", "tv", 0, 4)] == [1]
        assert [s["_id"] for s in await subtitles.get_subtitles_for("tt1", "tv", 0, 5)] == [2]
        assert await marker(db)

    asyncio.run(run())


def test_log_has_numbers_only(db, lookups, monkeypatch):
    lines = []
    monkeypatch.setattr(special_numbers.LOGGER, "info", lambda message, *a: lines.append(message))
    run_pass(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))], [sub(1, "Copper Moon", 5, 5)])
    assert len(lines) == 1 and "1" in lines[0]
    assert "Copper" not in lines[0] and "Lantern" not in lines[0] and ".mkv" not in lines[0]


def test_every_storage_database_is_checked(db, lookups):
    db.current_db_index = 2
    db.dbs["storage_2"] = AsyncMongoMockClient()["library2"]

    async def run():
        await put(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))], storage="storage_2")
        await correct_special_numbers(db)
        assert list(season0(await get(db, storage="storage_2"))) == [4]

    asyncio.run(run())


# 11
def test_with_the_real_special_on_page(db, monkeypatch):
    async def titles(imdb_id):
        return sorted(PAGE.items())

    async def season(imdb_id, season_number, number):
        return page_entry(number)
    monkeypatch.setattr(cinemeta, "season_zero_titles", titles)
    monkeypatch.setattr(cinemeta, "cached_season", season)
    monkeypatch.setattr(cinemeta, "failed_requests", 0)
    moved = entry("a", "Copper Moon", 5)
    stays = other("b", "Paper Lantern Club - S00E05 - Copper Moon.mkv")
    doc, mark = run_pass(db, [show(1, episode(5, moved, stays))])
    assert season0(doc)[4]["telegram"] == [moved] and season0(doc)[5]["telegram"] == [stays]
    assert mark


def test_started_with_the_services_after_resume_pending():
    source = (Path(__file__).parent.parent / "Backend" / "__main__.py").read_text(encoding="utf-8")
    assert "from Backend.helper.special_numbers import correct_special_numbers" in source
    assert source.index("create_task(resume_pending(") < source.index("create_task(correct_special_numbers(db))")


# The title list arrives, but the request for the texts fails
def failing_texts(lookups, monkeypatch, counts, only=None):
    async def season(imdb_id, season_number, number):
        if only and imdb_id != only:
            return await lookups.season(imdb_id, season_number, number)
        cinemeta.failed_requests += counts
        return {}
    monkeypatch.setattr(cinemeta, "cached_season", season)


def two_files():
    return show(1, episode(5, entry("a", "Copper Moon", 5), other("c")))


def test_texts_fail_then_the_next_start_corrects(db, lookups, monkeypatch):
    warnings = []
    monkeypatch.setattr(special_numbers.LOGGER, "warning", lambda message, *a: warnings.append(message))

    async def run():
        await put(db, [two_files()], [sub(1, "Copper Moon", 5, 5)])
        before = await snapshot(db)
        failing_texts(lookups, monkeypatch, 1)
        await correct_special_numbers(db)
        assert await snapshot(db) == before and not await marker(db)
        assert len(warnings) == 1 and "LookupError" in warnings[0]

        # a new start, Cinemeta works
        cinemeta.failed_requests = 0
        monkeypatch.setattr(cinemeta, "cached_season", lookups.season)
        await correct_special_numbers(db)
        eps = season0(await get(db))
        assert sorted(eps) == [4, 5]
        assert eps[4]["telegram"] == [entry("a", "Copper Moon", 5)] and eps[5]["telegram"] == [other("c")]
        assert text(eps[4]) == page_text(4) and text(eps[5]) == page_text(5)
        assert (await snapshot(db))[1][0]["episode"] == 4 and await marker(db)

    asyncio.run(run())


def test_empty_texts_from_the_cache(db, lookups, monkeypatch):
    async def run():
        await put(db, [two_files()], [sub(1, "Copper Moon", 5, 5)])
        before = await snapshot(db)
        failing_texts(lookups, monkeypatch, 0)
        await correct_special_numbers(db)
        assert cinemeta.failed_requests == 0
        assert await snapshot(db) == before and not await marker(db)

    asyncio.run(run())


def test_other_shows_go_on_when_texts_fail(db, lookups, monkeypatch):
    shows = [show(n, episode(5, entry(f"f{n}", "Copper Moon", 5)), imdb=f"tt{n}") for n in (1, 2)]

    async def run():
        await put(db, shows, [sub(n, "Copper Moon", 5, 5, imdb=f"tt{n}") for n in (1, 2)])
        before = await get(db, 1)
        failing_texts(lookups, monkeypatch, 0, only="tt1")
        await correct_special_numbers(db)
        assert await get(db, 1) == before
        assert list(season0(await get(db, 2))) == [4]
        assert [s["episode"] for s in (await snapshot(db))[1]] == [5, 4]
        assert not await marker(db)

    asyncio.run(run())


def test_nothing_to_move_asks_no_texts_and_checks_subtitles(db, lookups, monkeypatch):
    failing_texts(lookups, monkeypatch, 1)

    async def run():
        await put(db, [show(1, episode(4, entry("a", "Copper Moon", 4)))], [sub(1, "Copper Moon", 4, 5)])
        before = await get(db)
        await correct_special_numbers(db)
        assert cinemeta.failed_requests == 0
        assert await get(db) == before
        assert (await snapshot(db))[1][0]["episode"] == 4 and await marker(db)

    asyncio.run(run())


def test_target_without_a_request_for_its_texts(db, lookups):
    rain, moved = entry("b", "Making of Silver Rain", 5), entry("a", "Copper Moon", 7)
    stays = entry("d", "Tea at Midnight", 1)
    doc, mark = run_pass(db, [show(1, episode(1, stays), episode(5, rain), episode(7, moved))])
    assert season0(doc)[1]["telegram"] == [stays] and season0(doc)[4]["telegram"] == [moved]
    assert ("season", "tt1", 1) not in lookups.calls and mark


def test_subtitle_set_by_hand_during_the_pass(db, lookups, monkeypatch):
    async def on_page(name, imdb_id, title):
        if not name.endswith(".mkv"):  # the subtitle: its ".srt" is cut off before the lookup
            await db.dbs["tracking"]["subtitles"].update_one({"_id": 1}, {"$set": {"source": "manual", "episode": 7}})
        return await lookups.on_page(name, imdb_id, title)
    monkeypatch.setattr(resolvers, "special_on_page", on_page, raising=False)

    async def run():
        await put(db, [show(1, episode(5, entry("a", "Copper Moon", 5)))], [sub(1, "Copper Moon", 5, 5)])
        await correct_special_numbers(db)
        stored = (await snapshot(db))[1][0]
        assert stored["source"] == "manual" and stored["episode"] == 7

    asyncio.run(run())
