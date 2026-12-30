"""Changing the library, merging titles and ingesting posts does not lose files. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from Backend.fastapi.routes import api_routes
from Backend.helper import database, scan_manager
from Backend.helper.database import Database
from Backend.helper.encrypt import decode_string, encode_string
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.helper.split_files import is_supported_media
from Backend.pyrofork.plugins import receiver


def settings(replace=False):
    SettingsManager._current = Settings(
        {"replace_mode": replace, "duplicate_protection": False, "auth_channels": ["-1001"]})


@pytest.fixture
def gone(monkeypatch):
    """Message ids deleted from Telegram."""
    deleted = []

    async def delete_message(chat_id, msg_id):
        deleted.append(msg_id)

    monkeypatch.setattr(database, "delete_message", delete_message)
    return deleted


@pytest.fixture
def db(monkeypatch, gone):
    monkeypatch.setattr(database, "SAVE_SECONDS", 0.02)  # not 0: the deletion must run after the save, as in the app
    lock = asyncio.Lock()
    for module in (database, scan_manager, receiver):
        monkeypatch.setattr(module, "library_lock", lock)
    settings()
    client = AsyncMongoMockClient()
    db = Database.__new__(Database)
    db.current_db_index = 1
    db.dbs = {"tracking": client["tracking"], "storage_1": client["library"]}
    return db


def info(kind="movie", imdb="tt1", tmdb=1, file="a", **extra):
    base = dict.fromkeys(["description", "poster", "backdrop", "logo", "runtime", "episode_title", "episode_backdrop",
                          "episode_overview", "episode_released"], "")
    return {**base, "media_type": kind, "title": "Same", "year": 2020, "imdb_id": imdb, "tmdb_id": tmdb, "rate": 0,
            "genres": [], "cast": [], "quality": "1080p", "encoded_string": file, "season_number": 1,
            "episode_number": 1, **extra}


async def save(db, msg_id, name=None, **meta):
    """Index one message of channel 1 and return its stream id."""
    meta.setdefault("file", await encode_string({"chat_id": 1, "msg_id": msg_id}))
    assert await db.insert_media(info(**meta), channel=1, msg_id=msg_id, size="1GB",
                                 name=name or f"Same.2020.1080p.{msg_id}.mkv", raw_size=100)
    return meta["file"]


def docs(db, kind="movie"):
    return db.dbs["storage_1"][kind].find({}).to_list(None)


def entries(doc):
    if "seasons" in doc:
        return [q for s in doc["seasons"] for e in s["episodes"] for q in e["telegram"]]
    return doc["telegram"]


def messages(doc):
    """Message ids a title still holds."""
    found = []
    for q in entries(doc):
        if q.get("parts"):
            found += [p["msg_id"] for p in q["parts"]]
        else:
            found.append(q["name"])
    return found


async def settle():
    await asyncio.sleep(0.1)  # Telegram deletions run as their own tasks


def yield_in_database(monkeypatch, db):
    """mongomock never gives up the event loop, a real database does: without this nothing can interleave."""
    collection = type(db.dbs["storage_1"]["movie"])
    for name in ("find_one", "replace_one", "update_one", "delete_one"):
        real = getattr(collection, name)

        async def slow(self, *args, _real=real, **kw):
            await asyncio.sleep(0.02)  # long enough for every concurrent change to read
            result = await _real(self, *args, **kw)
            await asyncio.sleep(0.02)  # long enough for every concurrent change to read
            return result

        monkeypatch.setattr(collection, name, slow)


# 1. Lost updates

@pytest.mark.parametrize("kind", ["movie", "tv"])
def test_two_files_of_one_title_deleted_at_once(db, monkeypatch, kind):
    async def run():
        first, second, _ = [await save(db, n, kind=kind) for n in (1, 2, 3)]
        yield_in_database(monkeypatch, db)
        done = await asyncio.wait_for(asyncio.gather(
            db.delete_media_by_stream_id(first), db.delete_media_by_stream_id(second)), 5)
        return done, await docs(db, kind)

    done, found = asyncio.run(run())
    assert done == [True, True]
    assert [q["name"] for q in entries(found[0])] == ["Same.2020.1080p.3.mkv"]


def test_two_parts_of_one_split_file_removed_at_once(db, monkeypatch):
    async def run():
        for n in (1, 2, 3):
            await save(db, n, group_key="k.mkv", part_number=n)
        yield_in_database(monkeypatch, db)
        await asyncio.wait_for(asyncio.gather(db.remove_media_part(1, 1), db.remove_media_part(1, 2)), 5)
        return await docs(db)

    assert messages(asyncio.run(run())[0]) == [3]


CHANGES = {
    "_edit_media_doc": lambda db, file: db.delete_movie_quality(1, 1, file),
    "remove_media_part": lambda db, file: db.remove_media_part(1, 1),
    "update_document": lambda db, file: db.update_document("movie", 1, 1, {"title": "New"}),
    "delete_document": lambda db, file: db.delete_document("movie", 1, 1),
    "delete_media_by_stream_id": lambda db, file: db.delete_media_by_stream_id(file),
    "flag_dead_link": lambda db, file: db.flag_dead_link("movie", 1, 1, file),
    "replace_media_metadata": lambda db, file: db.replace_media_metadata("movie", 1, 1, {"title": "New"}),
}


@pytest.mark.parametrize("method", CHANGES)
def test_a_change_waits_for_the_library_lock(db, method):
    async def run():
        file = await save(db, 1)
        before = await docs(db)
        async with database.library_lock:
            task = asyncio.create_task(CHANGES[method](db, file))
            await asyncio.sleep(0.05)
            waited = not task.done() and await docs(db) == before
        await asyncio.wait_for(task, 5)
        return waited, task.result()

    waited, result = asyncio.run(run())
    assert waited and result


def test_what_callers_use_under_the_lock_does_not_take_it(db):
    async def run():
        async with database.library_lock:
            await asyncio.wait_for(save(db, 1), 5)
            await asyncio.wait_for(save(db, 2), 5)
            await asyncio.wait_for(db.get_media_ids_by_part(1, 1), 5)
            await asyncio.wait_for(db.find_media_doc("movie", 1), 5)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["movie", "tv"])
@pytest.mark.parametrize("split", [False, True])
def test_removing_a_message_does_not_deadlock(db, kind, split):
    async def run():
        for n in (1, 2):
            await save(db, n, kind=kind, **({"group_key": "k.mkv", "part_number": n} if split else {}))
        assert await asyncio.wait_for(db.remove_media_part(1, 1), 5)
        left = messages((await docs(db, kind))[0])
        assert await asyncio.wait_for(db.remove_media_part(1, 2), 5)
        assert not await asyncio.wait_for(db.remove_media_part(1, 99), 5)
        return left, await docs(db, kind)

    left, after = asyncio.run(run())
    assert left == ([2] if split else ["Same.2020.1080p.2.mkv"]) and after == []


# 2. Zip flag

@pytest.mark.parametrize("kind", ["movie", "tv"])
@pytest.mark.parametrize("group_key, zipped", [("1:1080p:same.zip", True), ("1:1080p:same.mkv", False)])
def test_zip_flag_after_removing_a_part(db, kind, group_key, zipped):
    async def run():
        for n in (1, 2, 3):
            await save(db, n, kind=kind, group_key=group_key, part_number=n)
        await db.remove_media_part(1, 2)
        return await decode_string(entries((await docs(db, kind))[0])[0]["id"])

    decoded = asyncio.run(run())
    assert [p["msg_id"] for p in decoded["parts"]] == [1, 3]
    assert decoded.get("zip") is True if zipped else "zip" not in decoded


# 3. Episode 0

def test_episode_zero_keeps_its_number(db):
    async def run():
        for msg_id, episode in ((1, 0), (2, 1), (3, 2), (4, 0)):
            await save(db, msg_id, kind="tv", episode_number=episode)
        return (await docs(db, "tv"))[0]["seasons"][0]["episodes"]

    episodes = asyncio.run(run())
    assert {e["episode_number"]: len(e["telegram"]) for e in episodes} == {0: 2, 1: 1, 2: 1}


def test_an_old_episode_without_a_number_is_repaired(db):
    async def run():
        await save(db, 1, kind="tv")
        doc = (await docs(db, "tv"))[0]
        del doc["seasons"][0]["episodes"][0]["episode_number"]
        await db.dbs["storage_1"]["tv"].replace_one({"_id": doc["_id"]}, doc)
        await save(db, 2, kind="tv", episode_number=2)
        return (await docs(db, "tv"))[0]["seasons"][0]["episodes"]

    assert [e["episode_number"] for e in asyncio.run(run())] == [1, 2]


# 4. Replace Mode

WORSE, NEW, BETTER = "Same.2020.1080p.CAM.mkv", "Same.2020.1080p.WEB-DL.mkv", "Same.2020.1080p.BluRay.REMUX.mkv"


def replace(db, names, kind="movie", split=False, dead=(), new=NEW):
    async def run():
        for msg_id, name in enumerate(names, 1):
            await save(db, msg_id, name, kind=kind)
        if dead:
            doc = (await docs(db, kind))[0]
            for q in entries(doc):
                if q["name"] in dead:
                    q["is_dead"] = True
            await db.dbs["storage_1"][kind].replace_one({"_id": doc["_id"]}, doc)
        settings(replace=True)
        await save(db, 9, new, kind=kind, **({"group_key": "new.mkv", "part_number": 1} if split else {}))
        await settle()
        return [q["name"] for q in entries((await docs(db, kind))[0])]

    return asyncio.run(run())


@pytest.fixture
def logged(monkeypatch):
    lines = []
    monkeypatch.setattr(database.LOGGER, "warning", lambda text, *a, **k: lines.append(str(text)))
    return lines


@pytest.mark.parametrize("kind", ["movie", "tv"])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("names", [[WORSE, BETTER], [BETTER, WORSE]])
def test_one_refusal_keeps_every_file(db, gone, logged, kind, split, names):
    name = (lambda n: n) if kind == "movie" else (lambda n: n.replace("2020", "S01E01"))
    names = [name(n) for n in names]
    assert replace(db, names, kind, split, new=name(NEW)) == names
    assert gone == [] and not [line for line in logged if "Replace Mode" in line]


@pytest.mark.parametrize("kind", ["movie", "tv"])
@pytest.mark.parametrize("split", [False, True])
def test_all_approved_are_replaced_and_logged(db, gone, logged, split, kind):
    name = (lambda n: n) if kind == "movie" else (lambda n: n.replace("2020", "S01E01"))
    other = WORSE.replace("CAM", "HDCAM")
    assert replace(db, [name(WORSE), name(other)], kind, split, new=name(NEW)) == [name(NEW)]
    assert sorted(gone) == [1, 2]
    assert len([line for line in logged if "Replace Mode" in line]) == 2


@pytest.mark.parametrize("split", [False, True])
def test_dead_files_are_always_replaceable(db, gone, split):
    assert replace(db, [WORSE, BETTER], split=split, dead=(BETTER,)) == [NEW]
    assert sorted(gone) == [1, 2]


# 5. Storage databases

def storages(db, monkeypatch, count, connects=True):
    async def connect(uri, index):
        if connects:
            db.dbs[f"storage_{index}"] = AsyncMongoMockClient()["library"]
        return connects

    async def disconnect(index):
        db.dbs.pop(f"storage_{index}", None)

    monkeypatch.setattr(db, "connect_storage_db", connect)
    monkeypatch.setattr(db, "disconnect_storage_db", disconnect)
    db.db_uris = ["tracking"] + [f"storage{n}" for n in range(1, count + 1)]
    for n in range(2, count + 1):
        db.dbs[f"storage_{n}"] = AsyncMongoMockClient()["library"]
    db.current_db_index = count


def saved_index(db):
    return db.dbs["tracking"]["state"].find_one({"_id": "db_index"})


def test_removing_the_active_storage_lowers_the_index(db, monkeypatch):
    storages(db, monkeypatch, 3)

    async def run():
        await db.reload_extra_databases([])
        await db.sort_movies([], 1, 10)  # was KeyError: 'storage_3'
        return await saved_index(db)

    state = asyncio.run(run())
    assert db.current_db_index == 1 and state["current_index"] == 1


@pytest.mark.parametrize("new", [["storage2"], ["storage2", "storage3"]])
def test_adding_or_no_change_keeps_the_index(db, monkeypatch, new):
    storages(db, monkeypatch, 2)
    db.current_db_index = 1
    asyncio.run(db.reload_extra_databases(new))
    assert db.current_db_index == 1


def test_a_failed_connection_changes_nothing(db, monkeypatch):
    storages(db, monkeypatch, 2, connects=False)
    uris = list(db.db_uris)

    async def run():
        with pytest.raises(ValueError):
            await db.reload_extra_databases(["storage2", "broken"])
        return await saved_index(db)

    assert asyncio.run(run()) is None and db.current_db_index == 2 and db.db_uris == uris


# 6. Merging titles

@pytest.mark.parametrize("kind", ["movie", "tv"])
@pytest.mark.parametrize("group_key, zipped", [("1:1080p:same.zip", True), ("1:1080p:same.mkv", False)])
def test_merging_two_titles_keeps_every_part(db, kind, group_key, zipped):
    async def run():
        for msg_id, part in ((12, 2), (13, 3)):
            await save(db, msg_id, kind=kind, imdb="tt2", tmdb=2, title="Kept", group_key=group_key, part_number=part)
        for msg_id, part in ((1, 1), (2, 2)):
            await save(db, msg_id, kind=kind, group_key=group_key, part_number=part)
        assert len(await docs(db, kind)) == 2
        kept = next(d for d in await docs(db, kind) if d["tmdb_id"] == 2)
        entries(kept)[0]["is_dead"] = True
        await db.dbs["storage_1"][kind].replace_one({"_id": kept["_id"]}, kept)
        await db.replace_media_metadata(kind, 1, 1, {"tmdb_id": 2, "imdb_id": "tt2"})
        found = await docs(db, kind)
        assert len(found) == 1 and len(entries(found[0])) == 1
        entry = entries(found[0])[0]
        return entry, await decode_string(entry["id"])

    entry, decoded = asyncio.run(run())
    assert {p["part_number"]: p["msg_id"] for p in entry["parts"]} == {1: 1, 2: 12, 3: 13}
    assert [p["msg_id"] for p in decoded["parts"]] == [1, 12, 13]
    assert decoded.get("zip") is True if zipped else "zip" not in decoded
    assert not entry.get("is_dead")


# 7. Dead link list

def test_dead_link_list(db):
    async def run():
        movie = await save(db, 1)
        await db.flag_dead_link("movie", 1, 1, movie)
        show = await save(db, 2, kind="tv", imdb="tt2", tmdb=2)
        await db.flag_dead_link("tv", 2, 1, show)
        doc = (await docs(db, "tv"))[0]
        doc["seasons"][0]["season_number"] = None
        doc["seasons"][0]["episodes"][0]["episode_number"] = None
        await db.dbs["storage_1"]["tv"].replace_one({"_id": doc["_id"]}, doc)
        return await db.get_all_dead_links()

    movie, show = asyncio.run(run())
    assert movie["year"] == 2020 and show["year"] == 2020
    assert show["title"] == "Same (S00E00)"


# Ingestion

def document(name, mime="application/octet-stream", caption=None):
    file = SimpleNamespace(file_name=name, mime_type=mime, file_size=10)
    return SimpleNamespace(id=5, video=None, animation=None, document=file, caption=caption,
                           chat=SimpleNamespace(id=-1001))


@pytest.mark.parametrize("name, mime, wanted", [
    ("Same 2020.zip", "application/zip", True),
    ("Same 2020.zip.001", "application/octet-stream", True),
    ("Same 2020.mkv", "video/x-matroska", True),
    ("Same 2020.rar", "application/vnd.rar", False),
    ("Same 2020.pdf", "application/pdf", False),
])
def test_supported_media(name, mime, wanted):
    assert is_supported_media(document(name, mime)) is wanted


@pytest.mark.parametrize("name, mime, stored", [
    ("Same 2020.zip", "application/zip", 1),
    ("Same 2020.pdf", "application/pdf", 0),
])
def test_a_scan_indexes_a_single_zip(db, monkeypatch, name, mime, stored):
    async def lookup(title, channel, msg_id, **kw):
        return info(file=await encode_string({"chat_id": channel, "msg_id": msg_id}))

    monkeypatch.setattr(scan_manager, "metadata", lookup)
    monkeypatch.setattr(scan_manager, "is_skip_channel", lambda message: False)
    manager = scan_manager.ScanManager()
    manager._db = db

    async def run():
        await manager._process_message(None, document(name, mime), -1001, known_existing=set())
        return await docs(db)

    assert len(asyncio.run(run())) == stored


def test_the_rescan_purge_holds_the_lock(db, monkeypatch):
    held = []

    async def purge(channel):
        held.append(database.library_lock.locked())
        return 0

    async def nothing(*args):
        pass

    manager = scan_manager.ScanManager()
    manager._db = db
    monkeypatch.setattr(manager, "_purge_channel_entries", purge)
    monkeypatch.setattr(manager, "_persist", nothing)
    monkeypatch.setattr(manager, "_run", nothing)

    async def run():
        result = await asyncio.wait_for(manager.start(None, ["-1001"], mode="rescan"), 5)
        assert result["ok"] and not database.library_lock.locked()

    asyncio.run(run())
    assert held == [True]


def test_removing_a_channel_with_its_titles(db, monkeypatch):
    manager = scan_manager.ScanManager()
    manager._db = db
    monkeypatch.setattr(api_routes, "scan_manager", manager)

    async def run():
        await save(db, 1)
        await save(db, 2, kind="tv", imdb="tt2", tmdb=2)
        await save(db, 3, imdb="tt3", tmdb=3)
        other = await encode_string({"chat_id": 22222, "msg_id": 4})
        await save(db, 4, imdb="tt3", tmdb=3, file=other)
        manager.state["cursors"] = {"-1001": 9, "-10022222": 5}

        with pytest.raises(HTTPException) as refused:  # still one of the channels
            await api_routes.purge_channel_api({"channel": "-1001"})
        assert refused.value.status_code == 409 and len(await docs(db)) == 2
        with pytest.raises(HTTPException):
            await api_routes.purge_channel_api({})

        SettingsManager._current = Settings({"auth_channels": ["-10022222"]})
        assert (await api_routes.purge_channel_api({"channel": "-1001"}))["purged"] == 3
        assert manager.state["cursors"] == {"-10022222": 5}
        assert not database.library_lock.locked()
        return await docs(db), await docs(db, "tv"), other

    movies, shows, other = asyncio.run(run())
    assert [q["id"] for m in movies for q in m["telegram"]] == [other] and shows == []


def edit(db, monkeypatch, lookup):
    """Edit the caption of an indexed post so that it names another title."""
    queue, pending = asyncio.Queue(), []

    async def remember(chat_id, msg_id):
        pending.append((msg_id, len(await docs(db))))  # titles in the library when it was noted

    monkeypatch.setattr(receiver, "db", db)
    monkeypatch.setattr(receiver, "file_queue", queue)
    monkeypatch.setattr(receiver, "metadata", lookup)
    monkeypatch.setattr(receiver, "extract_default_id", lambda caption: "tt2")
    monkeypatch.setattr(receiver, "_remember", remember)
    receiver._seen_events.clear()

    async def run():
        await save(db, 5)
        message = document("Same 2020.mkv", "video/x-matroska", caption="Other 2021 tt2")
        await asyncio.wait_for(receiver.file_edited_handler(None, message), 5)
        return await docs(db)

    return asyncio.run(run()), queue, pending


@pytest.mark.parametrize("fails", ["returns None", "raises"])
def test_a_failed_lookup_of_an_edit_keeps_the_old_entry(db, monkeypatch, gone, fails):
    async def lookup(*args, **kw):
        if fails == "raises":
            raise ConnectionError("down")

    found, queue, pending = edit(db, monkeypatch, lookup)
    assert [d["imdb_id"] for d in found] == ["tt1"] and queue.empty() and gone == []


def test_an_edit_replaces_the_entry(db, monkeypatch, gone):
    in_library_during_lookup = []

    async def lookup(*args, **kw):
        in_library_during_lookup.append(len(await docs(db)))
        return info(imdb="tt2", tmdb=2)

    found, queue, pending = edit(db, monkeypatch, lookup)
    assert in_library_during_lookup == [1]
    assert found == [] and gone == []
    assert pending == [(5, 1)]  # noted while the old entry was still there
    assert queue.qsize() == 1 and queue.get_nowait()[0]["imdb_id"] == "tt2"


# Edited posts and their retry note

def noted(db):
    return db.dbs["tracking"]["pending_files"].find({}, {"_id": 0}).to_list(None)


NOTE = [{"chat_id": -1001, "msg_id": 5}]


def edit_post(db, monkeypatch, lookup, in_library=False, caption="Other 2021 tt2", override="tt2"):
    """Edit a post's caption, with the real retry notes."""
    queue = asyncio.Queue()
    monkeypatch.setattr(receiver, "db", db)
    monkeypatch.setattr(receiver, "file_queue", queue)
    monkeypatch.setattr(receiver, "metadata", lookup)
    monkeypatch.setattr(receiver, "extract_default_id", lambda text: override)
    receiver._seen_events.clear()

    async def run():
        if in_library:
            await save(db, 5)
        await asyncio.wait_for(receiver.file_edited_handler(
            None, document("Same 2020.mkv", "video/x-matroska", caption=caption)), 5)
        return await noted(db), await docs(db)

    notes, found = asyncio.run(run())
    return notes, found, queue


@pytest.mark.parametrize("fails", ["returns None", "raises"])
@pytest.mark.parametrize("in_library", [False, True])
def test_a_failed_lookup_of_an_edit_notes_only_a_post_without_an_entry(db, monkeypatch, gone, fails, in_library):
    during = []

    async def lookup(*args, **kw):
        during.append(await noted(db))
        if fails == "raises":
            raise ConnectionError("down")

    notes, found, queue = edit_post(db, monkeypatch, lookup, in_library)
    assert notes == ([] if in_library else NOTE) and during == [notes]
    assert [d["imdb_id"] for d in found] == (["tt1"] if in_library else [])
    assert queue.empty() and gone == []


def test_a_new_post_is_noted_until_the_worker_saved_it(db, monkeypatch, gone):
    during = []

    async def lookup(*args, **kw):
        during.append(await noted(db))
        return info(imdb="tt2", tmdb=2)

    notes, _, queue = edit_post(db, monkeypatch, lookup)
    assert during == [NOTE] and notes == NOTE and queue.qsize() == 1

    async def work():
        await receiver._index_queued(queue.get_nowait())
        return await noted(db), await docs(db)

    notes, found = asyncio.run(work())
    assert notes == [] and [d["imdb_id"] for d in found] == ["tt2"] and gone == []


def test_an_edit_naming_the_same_title_does_nothing(db, monkeypatch):
    looked = []

    async def lookup(*args, **kw):
        looked.append(args)

    notes, found, queue = edit_post(db, monkeypatch, lookup, in_library=True, override="tt1")
    assert looked == [] and notes == [] and queue.empty() and len(found) == 1


# Adding a storage database again

def kept_storages(db, monkeypatch, broken=()):
    """Storage databases that keep their content when they are removed and added again."""
    client = AsyncMongoMockClient()
    stores = {1: db.dbs["storage_1"], 2: client["second"], 3: client["third"]}

    async def connect(uri, index):
        if index in broken:
            return False
        db.dbs[f"storage_{index}"] = stores[index]
        return True

    async def disconnect(index):
        db.dbs.pop(f"storage_{index}", None)

    saves = []
    real = db.update_current_db_index

    async def update():
        saves.append(db.current_db_index)
        await real()

    monkeypatch.setattr(db, "connect_storage_db", connect)
    monkeypatch.setattr(db, "disconnect_storage_db", disconnect)
    monkeypatch.setattr(db, "update_current_db_index", update)
    db.db_uris = ["tracking", "storage1"]
    return stores, saves


@pytest.mark.parametrize("kind", ["movie", "tv"])
@pytest.mark.parametrize("holder", [2, 3])
def test_titles_of_a_storage_added_again_are_visible(db, monkeypatch, kind, holder):
    _, saves = kept_storages(db, monkeypatch)

    async def run():
        await db.reload_extra_databases(["storage2", "storage3"])
        db.current_db_index = holder
        await save(db, 7, kind=kind)
        db.current_db_index = 3
        await db.reload_extra_databases([])
        assert db.current_db_index == 1 and await db.get_media_ids_by_part(1, 7) is None
        saves.clear()
        await db.reload_extra_databases(["storage2", "storage3"])
        listing = await (db.sort_movies if kind == "movie" else db.sort_tv_shows)([], 1, 10)
        return listing, await db.get_media_ids_by_part(1, 7), await saved_index(db)

    listing, ids, state = asyncio.run(run())
    assert db.current_db_index == holder and state["current_index"] == holder and saves == [holder]
    assert listing["total_count"] == 1 and ids == ("tt1", 1)


def test_empty_storages_leave_the_index(db, monkeypatch):
    _, saves = kept_storages(db, monkeypatch)

    async def run():
        await db.reload_extra_databases(["storage2", "storage3"])
        return await saved_index(db)

    assert asyncio.run(run()) is None and db.current_db_index == 1 and saves == []


@pytest.mark.parametrize("holders", [[2], [3], [2, 3]])
def test_a_storage_at_or_below_the_index_leaves_it(db, monkeypatch, holders):
    stores, saves = kept_storages(db, monkeypatch)
    db.current_db_index = 3  # at startup the saved index is already high

    async def run():
        for n in holders:
            await stores[n]["movie"].insert_one({"tmdb_id": n})
        await db.reload_extra_databases(["storage2", "storage3"])

    asyncio.run(run())
    assert db.current_db_index == 3 and saves == []


def test_startup_shows_hidden_titles(db, monkeypatch):
    stores, saves = kept_storages(db, monkeypatch)
    db.current_db_index = 2

    async def run():
        await stores[3]["tv"].insert_one({"tmdb_id": 3})
        await db.reload_extra_databases(["storage2", "storage3"])
        return await saved_index(db)

    assert asyncio.run(run())["current_index"] == 3 and db.current_db_index == 3 and saves == [3]


@pytest.mark.parametrize("fails", ["connect", "check"])
def test_a_failure_after_a_filled_storage_changes_nothing(db, monkeypatch, fails):
    stores, saves = kept_storages(db, monkeypatch, broken=(3,) if fails == "connect" else ())

    class Unreadable:
        def __getitem__(self, name):
            raise ConnectionError("down")

    if fails == "check":
        stores[3] = Unreadable()

    async def run():
        await stores[2]["movie"].insert_one({"tmdb_id": 2})
        with pytest.raises(ValueError if fails == "connect" else ConnectionError):
            await db.reload_extra_databases(["storage2", "storage3"])
        return await saved_index(db)

    assert asyncio.run(run()) is None
    assert db.current_db_index == 1 and db.db_uris == ["tracking", "storage1"] and saves == []
