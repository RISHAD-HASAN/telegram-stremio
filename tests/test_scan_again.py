"""Files an older version passed over are read again, added files are counted, and new films are found in
Cinemeta's second catalog. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.helper import database
from Backend.helper import scan_manager as module
from Backend.helper.database import Database
from Backend.helper.metadata import common
from Backend.helper.metadata.providers import cinemeta
from Backend.helper.scan_manager import ScanManager
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.pyrofork import bot
from Backend.pyrofork.plugins import receiver

CHAT, CHANNEL = "-1001111111", 1111111


@pytest.fixture(autouse=True)
def clean():
    common.forget_lookups()
    common._INFLIGHT.clear()
    yield
    common.forget_lookups()
    common._INFLIGHT.clear()


def library(monkeypatch, protect=False):
    monkeypatch.setattr(database, "SAVE_SECONDS", 0)
    monkeypatch.setattr(SettingsManager, "_current", Settings(
        {"replace_mode": False, "duplicate_protection": protect, "auth_channels": [CHAT]}))
    client = AsyncMongoMockClient()
    db = Database.__new__(Database)
    db.current_db_index = 1
    db.dbs = {"tracking": client["tracking"], "storage_1": client["library"]}
    return db


def info(msg_id, kind="movie", encoded=None, title=None, episode=1):
    base = dict.fromkeys(["description", "poster", "backdrop", "logo", "runtime", "episode_title", "episode_backdrop",
                          "episode_overview", "episode_released"], "")
    return {**base, "media_type": kind, "title": title or f"Film {msg_id}", "year": 2020,
            "imdb_id": f"tt{title or msg_id}", "tmdb_id": 1000 + (0 if title else msg_id), "rate": 0, "genres": [],
            "cast": [], "quality": "1080p", "encoded_string": encoded or f"e{msg_id}", "season_number": 1,
            "episode_number": episode}


def save(db, metadata, msg_id, name=None, status=None):
    return db.insert_media(metadata, channel=CHANNEL, msg_id=msg_id, size="1GB",
                           name=name or f"{msg_id}.mkv", status=status)


def status_of(db):
    manager = ScanManager()
    manager.bind_db(db)
    return manager.get_status()


# Added files

def test_nothing_added_is_zero_without_a_library_or_with_a_stand_in():
    assert ScanManager().get_status()["added"] == 0
    assert status_of(SimpleNamespace())["added"] == 0
    assert Database.__new__(Database).added == 0


@pytest.mark.parametrize("kind", ["movie", "tv"])
def test_each_added_file_counts_once_and_a_skipped_duplicate_does_not(monkeypatch, kind):
    db = library(monkeypatch, protect=True)

    async def go():
        assert await save(db, info(1, kind, title="Same"), 1, name="same.mkv", status={})
        assert status_of(db)["added"] == 1
        status = {}
        assert await save(db, info(2, kind, title="Same"), 2, name="same.mkv", status=status)
        assert status["duplicate_skipped"] and status_of(db)["added"] == 1
        # another file of the same title, and one saved without a status
        assert await save(db, info(3, kind, title="Same", episode=2), 3)
        assert status_of(db)["added"] == 2

    asyncio.run(go())


@pytest.mark.parametrize("kind", ["movie", "tv"])
def test_a_file_that_is_not_saved_does_not_count(monkeypatch, kind):
    db = library(monkeypatch)

    async def not_saved(*_):
        return None

    monkeypatch.setattr(db, "update_movie", not_saved)
    monkeypatch.setattr(db, "update_tv_show", not_saved)
    assert asyncio.run(save(db, info(1, kind), 1)) is None
    assert db.added == 0


def test_a_live_post_counts_and_a_live_duplicate_does_not(monkeypatch):
    db, deleted = library(monkeypatch, protect=True), []

    async def delete_message(chat_id, msg_id):
        deleted.append(msg_id)

    monkeypatch.setattr(receiver, "db", db)
    monkeypatch.setattr(receiver, "delete_message", delete_message)

    async def go():
        await receiver._index_queued((info(1, title="Same"), CHANNEL, 1, "1GB", 10, "same.mkv"))
        assert status_of(db)["added"] == 1
        await receiver._index_queued((info(2, title="Same"), CHANNEL, 2, "1GB", 10, "same.mkv"))
        await asyncio.sleep(0.05)
        assert status_of(db)["added"] == 1 and deleted == [2]

    asyncio.run(go())


# Files that were passed over

def stored(db):
    return db.dbs["tracking"][module._STATE_COLLECTION].find_one({"_id": module._SCAN_DOC_ID})


def store(db, **state):
    return db.dbs["tracking"][module._STATE_COLLECTION].insert_one({"_id": module._SCAN_DOC_ID, **state})


@pytest.mark.parametrize("old", [{}, {"reading": module.READING - 1}])
def test_an_older_reading_forgets_the_cursors_once(monkeypatch, old):
    db = library(monkeypatch)

    async def go():
        await store(db, status="completed", cursors={CHAT: 12}, **old)
        manager = ScanManager()
        await manager.load(db)
        assert manager.state["cursors"] == {}
        doc = await stored(db)
        assert doc["reading"] == module.READING and doc["cursors"] == {}
        manager.state["cursors"] = {CHAT: 5}  # an interrupted second reading
        await manager._persist()
        again = ScanManager()
        await again.load(db)
        assert again.state["cursors"] == {CHAT: 5}

    asyncio.run(go())


def test_an_interrupted_scan_of_an_older_version_stays_resumable(monkeypatch):
    db = library(monkeypatch)

    async def go():
        await store(db, status="running", cursors={CHAT: 12}, pending=[CHAT], selected_channels=[CHAT])
        manager = ScanManager()
        await manager.load(db)
        assert manager.state["status"] == "paused" and manager.state["cursors"] == {}
        assert manager.get_status()["resumable"]

    asyncio.run(go())


def test_a_fresh_installation_has_the_current_reading(monkeypatch):
    db = library(monkeypatch)

    async def go():
        manager = ScanManager()
        await manager.load(db)
        assert manager.state["reading"] == module.READING and manager.state["cursors"] == {}

    asyncio.run(go())


class Account:
    """A chat with one video per message id up to `last`."""
    me = SimpleNamespace(is_bot=False)

    def __init__(self, last):
        self.last = last

    async def get_chat(self, chat_id):
        return SimpleNamespace(title="Films")

    async def get_chat_history(self, chat_id, limit=0, offset_id=0, min_id=0):
        if limit:
            yield SimpleNamespace(id=self.last)
            return
        video = SimpleNamespace(file_name="x.mkv", file_size=10, width=0, height=0, duration=0)
        for i in reversed(range(min_id + 1, min(self.last + 1, offset_id))):
            yield SimpleNamespace(id=i, empty=False, document=None, video=video, animation=None, caption=f"f{i}",
                                  chat=SimpleNamespace(id=chat_id))


@pytest.mark.parametrize("by", ["app start", "Start Scan"])
def test_the_next_ordinary_scan_adds_what_was_passed_over_and_removes_nothing(monkeypatch, by):
    db, looked_up = library(monkeypatch), []

    async def metadata(name, channel, msg_id, **_):
        looked_up.append(msg_id)
        return info(msg_id, encoded=await module.encode_string({"chat_id": channel, "msg_id": msg_id}))

    async def reachable():
        return True

    async def nothing(*args, **_):
        return None

    account = Account(6)
    for name, value in {"SCAN_BATCH_SIZE": 5, "SCAN_BATCH_DELAY": 0, "metadata": metadata,
                        "is_skip_channel": lambda m: False, "route_to_skip_channel": nothing}.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(module.cinemeta, "reachable", reachable)
    monkeypatch.setattr(bot, "multi_clients", {0: account})

    async def go():
        monkeypatch.setattr(module, "library_lock", asyncio.Lock())
        # Message 3 was passed over: every other one is in the library and the cursor is past all of them.
        for i in (1, 2, 4, 5, 6):
            encoded = await module.encode_string({"chat_id": CHANNEL, "msg_id": i})
            await save(db, info(i, encoded=encoded), i)
        await store(db, status="completed", cursors={CHAT: 7})
        db.added = 0  # the process has just started
        manager = ScanManager()
        await manager.load(db)
        if by == "app start":
            await manager.scan_new()
        else:
            assert (await manager.start(account, [CHAT], mode="scan"))["ok"]
        await manager._task
        status = manager.get_status()
        assert status["status"] == "completed"
        assert looked_up == [3]
        assert status["counters"]["indexed"] == 1 and status["counters"]["skipped_existing"] == 5
        assert status["added"] == 1
        films = await db.dbs["storage_1"]["movie"].find({}).to_list(None)
        assert sorted(f["title"] for f in films) == [f"Film {i}" for i in range(1, 7)]

    asyncio.run(go())


# Second title lookup

def entry(name, year, imdb="tt1"):
    return {"imdb_id": imdb, "name": name, "releaseInfo": str(year)}


def catalogs(monkeypatch, imdb=(), top=()):
    """Fakes Cinemeta; an exception instance as a catalog makes its requests fail. Returns the catalogs asked."""
    asked = []

    async def fetch(url):
        catalog = url.split("/")[-2]
        asked.append(catalog)
        answer = {"imdb": imdb, "top": top}[catalog]
        if isinstance(answer, BaseException):
            raise answer
        return None if answer is None else {"metas": list(answer)}

    monkeypatch.setattr(cinemeta, "_fetch_json", fetch)
    return asked


def find(title="The Odyssey", kind="movie", year=2026):
    return asyncio.run(cinemeta.safe_search(title, kind, year))


@pytest.mark.parametrize("kind", ["movie", "tvSeries"])
def test_an_accepted_match_in_imdb_asks_nothing_more(monkeypatch, kind):
    asked = catalogs(monkeypatch, imdb=[entry("The Odyssey", 2026)], top=[entry("The Odyssey", 2026, "tt2")])
    assert find(kind=kind) == "tt1"
    assert set(asked) == {"imdb"}


def test_an_outdated_film_in_imdb_gives_the_new_one_from_top(monkeypatch):
    asked = catalogs(monkeypatch, imdb=[entry("The Odyssey", 1997)], top=[entry("The Odyssey", 2026, "tt2")])
    assert find() == "tt2"
    assert asked[0] == "imdb" and "top" in asked


def test_a_series_missing_in_imdb_is_found_in_top(monkeypatch):
    catalogs(monkeypatch, top=[entry("Severance", 2022, "tt2")])
    assert find("Severance", "tvSeries", None) == "tt2"


@pytest.mark.parametrize("kind", ["movie", "tvSeries"])
def test_two_wrong_answers_give_nothing(monkeypatch, kind):
    asked = catalogs(monkeypatch, imdb=[entry("Paddington", 2014)], top=[entry("Casablanca", 2026, "tt2")])
    assert find(kind=kind) is None
    assert set(asked) == {"imdb", "top"}


def test_top_has_the_same_year_rule(monkeypatch):
    catalogs(monkeypatch, top=[entry("The Odyssey", 1997)])
    assert find() is None


def test_an_unknown_title_costs_twice_as_many_requests(monkeypatch):
    asked = catalogs(monkeypatch)
    assert find() is None
    assert asked.count("imdb") == asked.count("top") > 0


@pytest.mark.parametrize("failure", [None, ConnectionError("offline")])
def test_a_failed_imdb_request_does_not_stop_top(monkeypatch, failure):
    catalogs(monkeypatch, imdb=failure, top=[entry("The Odyssey", 2026, "tt2")])
    assert find() == "tt2"


def test_the_other_searches_stay_on_imdb(monkeypatch):
    asked = catalogs(monkeypatch, imdb=[entry("The Odyssey", 2026)])

    async def go():
        assert (await cinemeta.search_title("The Odyssey", "movie"))["id"] == "tt1"
        assert await cinemeta.search_title_multi("The Odyssey", "movie")

    asyncio.run(go())
    assert asked == ["imdb", "imdb"]


# A split part that was uploaded again

def part(msg_id, kind="movie", key="k", number=1, **over):
    return {**info(msg_id, kind, title="Same", **over), "group_key": key, "part_number": number}


async def put(db, msg_id, kind="movie", key="k", number=1, channel=CHANNEL, status=None):
    return await db.insert_media(part(msg_id, kind, key, number), channel=channel, msg_id=msg_id, size="1GB",
                                 raw_size=1000 * msg_id, name=f"same.{msg_id}.mkv", status=status)


async def files(db, kind="movie"):
    docs = await db.dbs["storage_1"]["movie" if kind == "movie" else "tv"].find({}).to_list(None)
    assert len(docs) == 1
    return docs[0]["telegram"] if kind == "movie" else docs[0]["seasons"][0]["episodes"][0]["telegram"]


def posts(entry):
    return [(p["part_number"], p["chat_id"], p["msg_id"]) for p in entry["parts"]]


def kept_fields(entry):
    return entry["parts"], entry["id"], entry["size"], entry["name"]


def replace_on(monkeypatch):
    monkeypatch.setattr(SettingsManager, "_current", Settings(
        {"replace_mode": True, "duplicate_protection": True, "auth_channels": [CHAT]}))


def deletions(monkeypatch):
    """Every message deletion the library or the receiver asks for."""
    asked = []

    async def delete_message(chat_id, msg_id):
        asked.append(msg_id)

    monkeypatch.setattr(database.Telegram, "LOGIN_MODE", False)
    monkeypatch.setattr(database, "SAVE_SECONDS", 0.05)  # a deletion waits until the title is saved
    monkeypatch.setattr(database, "delete_message", delete_message)
    monkeypatch.setattr(receiver, "delete_message", delete_message)
    return asked


class Posts(Account):
    """Only these message ids hold a video."""

    def __init__(self, *ids):
        super().__init__(max(ids))
        self.ids = ids

    async def get_chat_history(self, *args, **kwargs):
        async for message in super().get_chat_history(*args, **kwargs):
            if message.id in self.ids:
                yield message


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("newer", [4, 8], ids=["same batch", "earlier batch"])
@pytest.mark.parametrize("kind", ["movie", "tv"])
def test_a_second_reading_keeps_the_newer_part(monkeypatch, kind, newer, replace):
    db, looked_up = library(monkeypatch), []
    if replace:
        replace_on(monkeypatch)
    deleted = deletions(monkeypatch)

    async def metadata(name, channel, msg_id, **_):
        looked_up.append(msg_id)
        return part(msg_id, kind)

    async def reachable():
        return True

    async def nothing(*args, **_):
        return None

    account = Posts(2, newer)
    for name, value in {"SCAN_BATCH_SIZE": 5, "SCAN_BATCH_DELAY": 0, "metadata": metadata,
                        "is_skip_channel": lambda m: False, "route_to_skip_channel": nothing}.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(module.cinemeta, "reachable", reachable)
    monkeypatch.setattr(bot, "multi_clients", {0: account})

    async def go():
        monkeypatch.setattr(module, "library_lock", asyncio.Lock())
        await put(db, newer, kind)
        before = kept_fields((await files(db, kind))[0])
        await store(db, status="completed", cursors={CHAT: newer + 1})  # no "reading" number
        db.added = 0
        manager = ScanManager()
        await manager.load(db)
        await manager.scan_new()
        await manager._task
        await asyncio.sleep(0.3)
        status = manager.get_status()
        assert status["status"] == "completed" and looked_up == [2]
        [entry] = await files(db, kind)
        assert kept_fields(entry) == before
        assert status["counters"]["indexed"] == 0 and status["counters"]["skipped_dup"] == 1
        assert status["added"] == 0 and deleted == []

    asyncio.run(go())


@pytest.mark.parametrize("key", ["k", "same.zip"])
@pytest.mark.parametrize("kind", ["movie", "tv"])
def test_only_an_older_post_of_the_same_chat_is_refused(monkeypatch, kind, key):
    db = library(monkeypatch)

    async def go():
        async def offer(msg_id, channel=CHANNEL, number=1):
            status = {}
            assert await put(db, msg_id, kind, key, number, channel, status)
            [entry] = await files(db, kind)
            return status.get("newer_part_kept", False), entry

        assert (await offer(3))[0] is False
        refused, entry = await offer(5)  # older read first, newer later
        assert not refused and posts(entry) == [(1, CHANNEL, 5)]
        before = kept_fields(entry)
        refused, entry = await offer(3)
        assert refused and kept_fields(entry) == before
        assert db.added == 2
        assert (await offer(5))[0] is False  # the same post again
        refused, entry = await offer(2, number=2)  # another part number
        assert not refused and posts(entry) == [(1, CHANNEL, 5), (2, CHANNEL, 2)]
        refused, entry = await offer(1, channel=CHANNEL + 1)  # numbers of another chat cannot be compared
        assert not refused and (1, CHANNEL + 1, 1) in posts(entry) and (1, CHANNEL, 5) not in posts(entry)

    asyncio.run(go())


def test_without_a_status_the_newer_part_is_kept_too(monkeypatch):
    db = library(monkeypatch)

    async def go():
        await put(db, 5)
        before = kept_fields((await files(db))[0])
        assert await put(db, 3)
        assert kept_fields((await files(db))[0]) == before

    asyncio.run(go())


def test_replace_mode_deletes_nothing_for_an_older_part(monkeypatch):
    db = library(monkeypatch)
    deleted = deletions(monkeypatch)

    async def go():
        await put(db, 5)
        # another file of the same quality, which Replace Mode would take out for a newer part
        other = await module.encode_string({"chat_id": CHANNEL, "msg_id": 6})
        await save(db, info(6, title="Same", encoded=other), 6, name="same.6.mkv")
        movie = db.dbs["storage_1"]["movie"]
        doc = await movie.find_one({})
        next(q for q in doc["telegram"] if not q.get("group_key"))["is_dead"] = True
        await movie.replace_one({"_id": doc["_id"]}, doc)
        replace_on(monkeypatch)
        before = await files(db)
        status = {}
        await put(db, 3, status=status)
        await asyncio.sleep(0.3)
        assert status["newer_part_kept"] and await files(db) == before and deleted == []
        await put(db, 9)  # control: a newer part does take both out
        await asyncio.sleep(0.3)
        assert sorted(deleted) == [5, 6]

    asyncio.run(go())


def test_a_dead_entry_keeps_its_mark_until_a_newer_part_arrives(monkeypatch):
    db = library(monkeypatch)
    old = {"group_key": "k", "quality": "1080p", "is_dead": True,
           "parts": [{"part_number": 1, "chat_id": CHANNEL, "msg_id": 5}]}

    def incoming(msg_id):
        return {"group_key": "k", "quality": "1080p", "name": "same.mkv",
                "parts": [{"part_number": 1, "chat_id": CHANNEL, "msg_id": msg_id, "size_bytes": 1}]}

    [entry] = asyncio.run(db._apply_quality_update([dict(old)], incoming(3), status={}))
    assert entry == old
    [entry] = asyncio.run(db._apply_quality_update([dict(old)], incoming(7), status={}))
    assert posts(entry) == [(1, CHANNEL, 7)] and "is_dead" not in entry


@pytest.mark.parametrize("missing", [{}, {"parts": []}, {"parts": None}])
def test_missing_parts_on_either_side_do_not_raise(monkeypatch, missing):
    db = library(monkeypatch)
    whole = {"group_key": "k", "quality": "1080p", "name": "same.mkv",
             "parts": [{"part_number": 1, "chat_id": CHANNEL, "msg_id": 3, "size_bytes": 1}]}
    bare = {"group_key": "k", "quality": "1080p", "name": "same.mkv", **missing}
    status = {}
    assert asyncio.run(db._apply_quality_update([dict(bare)], dict(whole), status=status))
    assert asyncio.run(db._apply_quality_update([dict(whole)], dict(bare), status=status))
    assert "newer_part_kept" not in status


@pytest.mark.parametrize("arrives", ["live", "edit", "unfinished"])
def test_an_older_part_from_the_receiver_changes_and_deletes_nothing(monkeypatch, arrives):
    db = library(monkeypatch, protect=True)
    deleted = deletions(monkeypatch)

    async def metadata(name, channel, msg_id, **_):
        return part(msg_id)

    video = SimpleNamespace(file_name="same.3.mkv", file_size=10, width=0, height=0, duration=0)
    message = SimpleNamespace(id=3, empty=False, video=video, document=None, animation=None, caption="tt1",
                              chat=SimpleNamespace(id=int(CHAT)))
    client = SimpleNamespace(me=SimpleNamespace(is_bot=False))

    async def get_messages(chat_id, msg_id):
        return message

    client.get_messages = get_messages
    for name, value in {"db": db, "metadata": metadata, "_ensure_process_file": lambda: None,
                        "is_skip_channel": lambda m: False, "is_repost": lambda m: False,
                        "apply_video_thumb_to_metadata": lambda *a: None, "_seen_events": {},
                        "extract_default_id": lambda caption: "tt1"}.items():
        monkeypatch.setattr(receiver, name, value)

    async def go():
        monkeypatch.setattr(receiver, "library_lock", asyncio.Lock())
        monkeypatch.setattr(receiver, "file_queue", asyncio.Queue())
        await put(db, 5)
        before = await files(db)
        db.added = 0
        if arrives == "live":
            await receiver.file_receive_handler(client, message)
        elif arrives == "edit":
            await receiver.file_edited_handler(client, message)
        else:
            await receiver._remember(int(CHAT), 3)
            await receiver.resume_pending([client])
        await receiver._index_queued(receiver.file_queue.get_nowait())
        await asyncio.sleep(0.3)
        assert await files(db) == before and deleted == [] and db.added == 0
        assert await receiver._pending().find({}).to_list(None) == []

    asyncio.run(go())
