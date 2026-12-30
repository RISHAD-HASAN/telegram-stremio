"""Files the link checker marked dead are not offered, and do not block a re-upload. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.fastapi.routes.api_routes import pick_streams
from Backend.helper import database, link_checker
from Backend.helper.database import Database
from Backend.helper.encrypt import encode_string
from Backend.helper.link_checker import DeadLinkChecker
from Backend.helper.settings_manager import Settings, SettingsManager


def test_playlist_skips_dead():
    dead, live = {"id": "a", "is_dead": True}, {"id": "b"}
    assert pick_streams([dead, live]) == [live]
    assert pick_streams([dead, live], "a", every=True) == [live]
    assert pick_streams([dead]) == []


def test_same_file_uploaded_again_is_kept():
    SettingsManager._current = Settings({"duplicate_protection": True, "replace_mode": False})
    old = {"id": "a", "quality": "1080p", "name": "f.mkv", "size": "1GB", "is_dead": True}
    new = {"id": "b", "quality": "1080p", "name": "f.mkv", "size": "1GB"}
    db = Database.__new__(Database)  # no connection needed
    assert asyncio.run(db._apply_quality_update([old], new)) == [old, new]


def test_split_part_uploaded_again_clears_the_mark():
    SettingsManager._current = Settings({"replace_mode": False})
    part = {"part_number": 1, "chat_id": 1, "msg_id": 2, "size_bytes": 10}
    old = {"group_key": "k", "quality": "1080p", "parts": [part], "is_dead": True}
    new = {"group_key": "k", "quality": "1080p", "parts": [{**part, "msg_id": 9}]}
    db = Database.__new__(Database)
    assert "is_dead" not in asyncio.run(db._apply_quality_update([old], new))[0]


class Reader:
    """A client that finds `alive` in chat 1 and cannot read any other chat."""

    def __init__(self, is_bot, alive, hidden=()):
        self.me, self.alive, self.hidden = SimpleNamespace(is_bot=is_bot), alive, hidden

    def message(self, i):
        kinds = dict.fromkeys(["photo", "video", "audio", "voice", "video_note", "sticker", "animation"])
        return SimpleNamespace(id=i, document="file" if i in self.alive else None, **kinds)

    async def get_messages(self, chat_id, ids, replies):
        if chat_id != -1001:
            raise ConnectionError("not a member")
        return [self.message(i) for i in ids]

    async def get_chat_history(self, chat_id, offset_id, min_id):
        if chat_id != -1001:
            raise ConnectionError("not a member")
        for i in range(offset_id - 1, min_id, -1):
            if i in self.alive and i not in self.hidden:
                yield self.message(i)


@pytest.mark.parametrize("clients", [
    [Reader(True, {1, 5}), Reader(True, {3})],
    [Reader(False, {1, 3, 5}, hidden={1})],
])
def test_only_files_that_nobody_can_read_are_dead(clients):
    messages = {(1, 1), (1, 3), (1, 4), (1, 5), (2, 9)}
    dead, found = asyncio.run(DeadLinkChecker(None, None)._look_up(clients, messages))
    assert dead == {(1, 4)} and found == {(1, 1), (1, 3), (1, 5)}  # chat 2 cannot be read


def test_an_account_that_did_not_start_is_passed_over():
    account, bot = Reader(False, {1}), Reader(True, {1})
    account.me = None  # pyrogram knows it only after a start
    account.get_chat_history = None
    assert asyncio.run(DeadLinkChecker(None, None)._look_up([bot, account], {(1, 1), (1, 2)}))[0] == {(1, 2)}


def test_the_bots_only_look_for_what_the_account_misses():
    bot, asked = Reader(True, {1, 3}), []

    async def get_messages(chat_id, ids, replies):
        asked.extend(ids)
        return [bot.message(i) for i in ids]
    bot.get_messages = get_messages
    dead = DeadLinkChecker(None, None)._look_up([bot, Reader(False, {1})], {(1, 1), (1, 3), (1, 4)})
    assert asyncio.run(dead)[0] == {(1, 4)} and asked == [3, 4]


class Logged(Reader):
    """A Reader that notes every id it is asked for."""

    def __init__(self, is_bot, alive):
        super().__init__(is_bot, alive)
        self.asked = []

    async def get_messages(self, chat_id, ids, replies):
        self.asked.extend(ids)
        return await super().get_messages(chat_id, ids, replies)

    async def get_chat_history(self, chat_id, offset_id, min_id):
        self.asked.extend(range(min_id + 1, offset_id))
        async for message in super().get_chat_history(chat_id, offset_id, min_id):
            yield message


def test_the_account_reads_every_batch_first(monkeypatch):
    monkeypatch.setattr(link_checker, "BATCH_SIZE", 1)
    bot, account = Logged(True, {1, 2, 3}), Logged(False, {1, 2, 3})
    dead = DeadLinkChecker(None, None)._look_up([bot, account], {(1, 1), (1, 2), (1, 3)})
    assert asyncio.run(dead)[0] == set() and bot.asked == [] and {1, 2, 3} <= set(account.asked)


def test_bots_alone_share_the_batches(monkeypatch):
    monkeypatch.setattr(link_checker, "BATCH_SIZE", 1)
    bots = [Logged(True, {1, 2}), Logged(True, {1, 2})]
    assert asyncio.run(DeadLinkChecker(None, None)._look_up(bots, {(1, 1), (1, 2)}))[0] == set()
    assert [b.asked for b in bots] == [[1], [2]]


def test_a_split_file_is_dead_without_one_part():
    async def go():
        parts = [{"chat_id": 1, "msg_id": 3}, {"chat_id": 1, "msg_id": 4}]
        split, whole = await encode_string({"parts": parts}), await encode_string({"chat_id": 1, "msg_id": 3})
        store, flagged = AsyncMongoMockClient()["storage"], []
        await store["movie"].insert_one({"tmdb_id": 7, "telegram": [{"id": split}, {"id": whole}]})
        await store["tv"].insert_one({"tmdb_id": 8, "seasons": [{"episodes": [{"telegram": [{"id": split}]}]}]})

        async def flag(*file):
            flagged.append(file)

        checker = DeadLinkChecker(SimpleNamespace(dbs={"storage_1": store}, flag_dead_link=flag), None)
        for kind in ("movie", "tv"):
            await checker._scan_titles([Reader(True, {3})], kind, 1)
        assert flagged == [("movie", 7, 1, split), ("tv", 8, 1, split)]
    asyncio.run(go())


@pytest.fixture
def library(monkeypatch):
    """marks(clients, played) plays a link without a file, or runs the weekly check, and returns what is marked."""
    ids = {name: asyncio.run(encode_string(value)) for name, value in {
        "whole": {"chat_id": 1, "msg_id": 3},
        "part": {"chat_id": 1, "msg_id": 4},
        "split": {"parts": [{"chat_id": 1, "msg_id": 3}, {"chat_id": 1, "msg_id": 4}]},
    }.items()}
    monkeypatch.setattr(database, "library_lock", asyncio.Lock())
    db = Database.__new__(Database)
    db.current_db_index, db.dbs = 1, {"storage_1": AsyncMongoMockClient()["storage"]}
    split = {"id": ids["split"], "parts": [{"chat_id": 1, "msg_id": i, "part_number": i} for i in (3, 4)]}

    async def fill():
        await db.dbs["storage_1"]["movie"].insert_one({"tmdb_id": 7, "telegram": [{"id": ids["whole"]}, split]})
        await db.dbs["storage_1"]["tv"].insert_one({"tmdb_id": 8, "seasons": [{"episodes": [{"telegram": [split]}]}]})
    asyncio.run(fill())

    def marks(clients, played=None):
        monkeypatch.setattr(link_checker, "multi_clients", dict(enumerate(clients)))
        monkeypatch.setattr(link_checker.botmod, "Userbot", None)
        checker = DeadLinkChecker(db, None)

        async def go():
            await (checker.check_played(ids[played]) if played else checker._scan_all_media())
            return [(link["type"], link["quality_id"]) for link in await db.get_all_dead_links()]
        return asyncio.run(go())
    return SimpleNamespace(marks=marks, split=[("movie", ids["split"]), ("tv", ids["split"])])


@pytest.mark.parametrize("played", ["split", "part"])
def test_a_deleted_file_is_marked_when_it_is_played(library, played):
    """Also when only one part of it was asked for, as an /edl link does."""
    assert library.marks([Reader(False, {3})], played) == library.split


def test_only_a_definite_answer_marks_a_played_file(library):
    account = Reader(False, {3, 4})
    assert library.marks([account, Reader(True, set())], "split") == []  # a bot that sees nothing

    async def offline(*args, **kwargs):
        raise ConnectionError("offline")
    account.get_chat_history = account.get_messages = offline
    assert library.marks([account, Reader(True, set())], "split") == []


def test_a_wrong_mark_is_taken_back(library):
    assert library.marks([Reader(False, {3})]) == library.split

    async def offline(*args, **kwargs):
        raise ConnectionError("offline")
    unreachable = Reader(False, set())
    unreachable.get_messages = offline
    assert library.marks([unreachable]) == library.split  # says nothing about the file
    assert library.marks([Reader(False, {3, 4})]) == []


def test_links_are_checked_once_a_week(monkeypatch):
    async def go():
        now, scans, connected = [1_000_000.0], [], [False]
        monkeypatch.setattr(link_checker.time, "time", lambda: now[0])
        tracking = AsyncMongoMockClient()["tracking"]

        async def open_app(after_days):
            async def scan():
                scans.append(now[0])
                return connected[0]

            now[0] += after_days * 86400
            checker = DeadLinkChecker(SimpleNamespace(dbs={"tracking": tracking}), None)
            monkeypatch.setattr(checker, "_scan_all_media", scan)
            await checker._scan_if_due()
            return len(scans)

        assert await open_app(0) == 1  # not logged in yet, so it does not count
        connected[0] = True
        assert await open_app(0) == 2
        assert await open_app(1) == 2
        assert await open_app(5.9) == 2
        assert await open_app(0.2) == 3
    asyncio.run(go())
