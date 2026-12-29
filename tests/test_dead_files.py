"""Files the link checker marked dead are not offered, and do not block a re-upload. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.fastapi.routes.api_routes import pick_streams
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
    assert asyncio.run(DeadLinkChecker(None, None)._dead_messages(clients, messages)) == {(1, 4)}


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
