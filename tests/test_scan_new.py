"""Scanning the ticked chats never skips a file. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest
from pyrogram.enums import ChatType

from Backend.config import Telegram
from Backend.helper import file_db
from Backend.helper import scan_manager as module
from Backend.helper.metadata.common import IMDB_CACHE
from Backend.helper.scan_manager import ScanManager
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.pyrofork import bot
from Backend.pyrofork.plugins import receiver

CHAT, OTHER = "-1001111111", "-1002222222"


class Account:
    """Chats with one video per message; `broken` makes reading fail from that message id on."""
    me = SimpleNamespace(is_bot=False)

    def __init__(self, **last):
        self.last, self.broken, self.read = last, None, []

    async def get_chat(self, chat_id):
        return SimpleNamespace(title=str(chat_id))

    async def get_chat_history(self, chat_id, limit=0, offset_id=0, min_id=0):
        newest = self.last.get(str(chat_id), 0)
        if limit:
            if newest:
                yield SimpleNamespace(id=newest)
            return
        ids = range(min_id + 1, min(newest + 1, offset_id))
        await asyncio.sleep(0)
        if self.broken and ids[-1] >= self.broken:
            raise ConnectionError("offline")
        self.read += [(str(chat_id), i) for i in ids]
        video = SimpleNamespace(file_name="x.mkv", file_size=10, width=0, height=0, duration=0)
        for i in reversed(ids):
            yield SimpleNamespace(id=i, empty=False, document=None, video=video, animation=None, caption=f"f{i}",
                                  chat=SimpleNamespace(id=chat_id))


@pytest.fixture
def scan(monkeypatch):
    """run(account, chats) scans like a start of the app and returns the manager."""
    online = SimpleNamespace(lookups=True, looked_up=[])

    async def metadata(name, channel, msg_id, **_):
        online.looked_up.append(msg_id)
        return {"encoded_string": f"{channel}-{msg_id}"} if online.lookups else None

    async def reachable():
        return online.lookups

    async def insert_media(info, msg_id, **_):
        return msg_id

    async def nothing(*args, **_):
        return set()

    for name, value in {"SCAN_BATCH_SIZE": 5, "SCAN_BATCH_DELAY": 0, "SCAN_RETRY_DELAY": 0, "metadata": metadata,
                        "is_skip_channel": lambda m: False, "route_to_skip_channel": nothing}.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(module.cinemeta, "reachable", reachable)
    manager = ScanManager()
    monkeypatch.setattr(manager, "_stream_ids_exist_bulk", nothing)
    monkeypatch.setattr(manager, "_stream_id_exists", nothing)
    monkeypatch.setattr(module, "library_lock", asyncio.Lock())  # a lock belongs to one event loop
    monkeypatch.setattr(manager, "_persist", nothing)
    manager.bind_db(SimpleNamespace(insert_media=insert_media))

    async def run(account, chats, wait=True, bots=()):
        monkeypatch.setattr(bot, "multi_clients", dict(enumerate([account, *bots])))
        monkeypatch.setattr(SettingsManager, "_current", Settings({"auth_channels": chats}))
        await manager.scan_new()
        if wait and manager._task:
            await manager._task
        return manager.state
    return SimpleNamespace(run=run, manager=manager, online=online)


def test_the_next_start_reads_only_new_messages(scan):
    async def go():
        account = Account(**{CHAT: 12, OTHER: 3})
        state = await scan.run(account, [CHAT, OTHER])
        assert state["status"] == "completed" and state["counters"]["indexed"] == 15
        account.last[CHAT], account.read = 14, []
        await scan.run(account, [CHAT, OTHER])
        assert account.read == [(CHAT, 13), (CHAT, 14)]
    asyncio.run(go())


def test_a_lost_connection_skips_nothing(scan):
    async def go():
        account = Account(**{CHAT: 12, OTHER: 3})
        account.broken = 8
        state = await scan.run(account, [CHAT, OTHER])
        assert state["status"] == "error" and "from id 6" in state["error"]
        assert (OTHER, 3) in account.read  # the other chat is still scanned
        account.broken, account.read = None, []
        state = await scan.run(account, [CHAT, OTHER])
        assert state["status"] == "completed" and account.read == [(CHAT, i) for i in range(6, 13)]
    asyncio.run(go())


def test_a_short_break_in_the_connection_does_not_stop_the_scan(scan, monkeypatch):
    async def reachable():
        scan.online.lookups = True  # back again after the first failed batch
        return False

    async def go():
        scan.online.lookups = False
        monkeypatch.setattr(module.cinemeta, "reachable", reachable)
        state = await scan.run(Account(**{CHAT: 12}), [CHAT])
        assert state["status"] == "completed" and state["counters"]["indexed"] == 12
    asyncio.run(go())


@pytest.mark.parametrize("kind, helps", [(ChatType.CHANNEL, True), (ChatType.SUPERGROUP, False)])
def test_bots_help_to_read_a_channel(scan, monkeypatch, kind, helps):
    class Bot:
        """Reads by id only; anything else it would do, such as posting, is an error."""
        me = SimpleNamespace(is_bot=True)

        def __init__(self, works):
            self.works, self.read = works, []

        async def get_messages(self, chat_id, ids, replies):
            if not self.works:
                raise ConnectionError("not in the channel")
            self.read += ids
            return [m async for m in person.get_chat_history(chat_id, offset_id=ids[-1] + 1, min_id=ids[0] - 1)][::-1]

    person, good, outsider = Account(**{CHAT: 43}), Bot(True), Bot(False)

    async def get_chat(chat_id):
        return SimpleNamespace(title="Films", type=kind)

    async def go():
        person.get_chat = get_chat
        monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
        state = await scan.run(person, [CHAT], bots=[good, outsider])
        assert state["status"] == "completed" and state["counters"]["indexed"] == 43
        assert sorted(scan.online.looked_up) == list(range(1, 44))  # each file once
        assert bool(good.read) == helps
    asyncio.run(go())


def test_failed_title_lookups_are_tried_again(scan):
    async def go():
        account = Account(**{CHAT: 7})
        scan.online.lookups = False
        IMDB_CACHE["imdb::movie::f1::None"] = None
        assert (await scan.run(account, [CHAT]))["status"] == "error"
        assert not IMDB_CACHE and max(scan.online.looked_up) == 5  # stopped after the first batch
        scan.online.lookups, scan.online.looked_up = True, []
        state = await scan.run(account, [CHAT])
        assert state["status"] == "completed" and sorted(scan.online.looked_up) == [1, 2, 3, 4, 5, 6, 7]
    asyncio.run(go())


def test_changed_ticks_replace_a_running_scan(scan):
    async def go():
        account = Account(**{CHAT: 20000, OTHER: 5})
        await scan.run(account, [CHAT], wait=False)
        await asyncio.sleep(0.05)
        assert scan.manager.state["status"] == "running"
        account.read = []
        state = await scan.run(account, [OTHER])
        assert state["status"] == "completed" and state["pending"] == []
        assert (OTHER, 5) in account.read and (CHAT, 20000) not in account.read
    asyncio.run(go())


def test_an_empty_chat_and_no_ticks(scan):
    async def go():
        assert (await scan.run(Account(), []))["status"] == "idle"
        assert (await scan.run(Account(), [CHAT]))["status"] == "completed"
    asyncio.run(go())


def test_a_busy_title_server_skips_nothing(scan, monkeypatch):
    """Cinemeta that is there but answers "too many requests" does not mean the titles are unknown."""
    lookup = module.metadata

    async def busy_once(name, channel, msg_id, **_):
        if msg_id == 3 and msg_id not in scan.online.looked_up:
            scan.online.looked_up.append(msg_id)
            monkeypatch.setattr(module.cinemeta, "failed_requests", module.cinemeta.failed_requests + 1)
            return None
        return await lookup(name, channel, msg_id)

    async def go():
        monkeypatch.setattr(module, "metadata", busy_once)
        state = await scan.run(Account(**{CHAT: 7}), [CHAT])
        assert state["status"] == "completed" and scan.online.looked_up.count(3) == 2
        assert set(scan.online.looked_up) == set(range(1, 8))
    asyncio.run(go())


def test_a_chat_is_read_up_to_its_newest_message(scan, monkeypatch):
    async def go():
        monkeypatch.setattr(module, "SCAN_MAX_ID_CAP", 10)
        await scan.run(Account(**{CHAT: 12}), [CHAT])
        assert sorted(scan.online.looked_up) == list(range(1, 13))
    asyncio.run(go())


def test_the_copy_that_stays_is_not_a_deleted_file():
    copies = [{"id": i, "quality": "1080p", "name": "f.mkv", "size": "1GB"} for i in "abc"]
    copies[2]["is_dead"] = True
    scanner = module.DuplicateManager()
    scanner._db = SimpleNamespace(_dup_key=lambda q: q["name"])
    scanner._collect(copies, "Film", "movie", 0)
    assert [e["id"] for e in scanner.state["groups"][0]["entries"]] == ["a", "b"]


def test_a_file_whose_title_server_stays_busy_is_tried_at_the_next_start(scan, monkeypatch):
    lookup, remembered = module.metadata, []

    async def busy(name, channel, msg_id, **_):
        if msg_id != 3:
            return await lookup(name, channel, msg_id)
        monkeypatch.setattr(module.cinemeta, "failed_requests", module.cinemeta.failed_requests + 1)

    async def remember(*message):
        remembered.append(message)

    monkeypatch.setattr(module, "metadata", busy)
    monkeypatch.setattr(receiver, "_remember", remember)
    state = asyncio.run(scan.run(Account(**{CHAT: 7}), [CHAT]))
    assert state["status"] == "completed" and (int(CHAT), 3) in remembered


def test_a_full_disk_stops_the_scan_where_the_files_are_not_saved(scan, monkeypatch):
    async def go():
        async def full(info, msg_id, **_):
            if msg_id == 7:
                monkeypatch.setattr(file_db, "failed_saves", file_db.failed_saves + 1)
                return None
            return msg_id

        save = scan.manager._db.insert_media
        scan.manager._db.insert_media = full
        state = await scan.run(Account(**{CHAT: 12}), [CHAT])
        assert state["status"] == "error" and "from id 6" in state["error"] and "disk" in state["error"]
        scan.manager._db.insert_media = save
        account = Account(**{CHAT: 12})
        state = await scan.run(account, [CHAT])
        assert state["status"] == "completed" and account.read[0] == (CHAT, 6)
    asyncio.run(go())
