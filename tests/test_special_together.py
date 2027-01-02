"""New files, the library pass and subtitles agree on the number of a special. Only Cinemeta's HTTP client is fake.
Run: python -m pytest tests"""

import asyncio
import copy
import subprocess
import sys
from pathlib import Path

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.helper import database, special_numbers, subtitles
from Backend.helper.database import Database
from Backend.helper.metadata import entry
from Backend.helper.metadata.common import IMDB_CACHE
from Backend.helper.metadata.providers import cinemeta
from Backend.helper.name_cleaning import clean_filename, finalize_media_name
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.helper.split_files import parse_split_info

IMDB = "tt7654321"
SHOW = "Paper Lantern Club"
PAGE = {1: "Tea at Midnight", 4: "Copper Moon", 5: "Making of Silver Rain", 9: "Salt & Café"}

# caption as posted -> number it belongs to
UPLOADS = [
    ("Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.WEB-DL.mkv", 4),
    ("🔥 Paper Lantern Club (2020) S00E05 Copper Moon 720p WEB-DL.mkv @somechannel", 4),
    ("Paper_Lantern_Club_(2020)_S00E05_Copper_Moon_480p.mkv", 4),
    ("Paper.Lantern.Club.(2020).S00E02.Salt.and.Café.1080p.WEB-DL.mkv", 9),
    (f"Paper.Lantern.Club.(2020).S00E05.Tea.at.Midnight.{IMDB}.1080p.WEB-DL.mkv", 1),
    ("Paper.Lantern.Club.(2020).S00E07.Copper.Moon.2160p.mkv.001", 4),
    ("Paper Lantern Club (2020) S00E05 Copper Moon 360p mkv", 4),
    ("Paper Lantern Club - S00E05 - Copper Moon.mkv", 5),  # another naming style stays
    ("Paper.Lantern.Club.(2020).S00E05.Making.of.Silver.Rain.1080p.WEB-DL.mkv", 5),
]


class Response:
    def __init__(self, status_code, data=None):
        self.status_code, self.data = status_code, data

    def json(self):
        return self.data


class Web:
    """Cinemeta behind the HTTP client, so caching and the failure counter are the real ones."""

    def __init__(self):
        self.down = False
        self.page = PAGE
        self.meta_requests, self.busy_from = 0, None  # the show's own address answers "busy" from this request on

    async def get(self, url):
        assert not special_numbers.library_lock.locked()
        if self.down:
            return Response(503)
        meta = {"imdb_id": IMDB, "id": IMDB, "name": SHOW, "releaseInfo": "2020"}
        if "/catalog/series/" in url:
            return Response(200, {"metas": [meta]})
        if f"/meta/series/{IMDB}.json" in url:
            self.meta_requests += 1
            if self.busy_from and self.meta_requests >= self.busy_from:
                return Response(503)
            videos = [{"season": 0, "episode": n, "name": t, "thumbnail": f"img{n}", "overview": f"plot{n}",
                       "released": f"2020-01-0{n}"} for n, t in self.page.items()]
            videos.append({"season": 1, "episode": 1, "name": "Pilot", "released": "2020-03-01"})
            return Response(200, {"meta": {**meta, "videos": videos}})
        return Response(404)


@pytest.fixture
def web(monkeypatch):
    fake = Web()

    async def client():
        return fake

    monkeypatch.setattr(cinemeta, "_get_client", client)
    monkeypatch.setattr(cinemeta, "failed_requests", 0)
    IMDB_CACHE.clear()
    yield fake
    IMDB_CACHE.clear()


@pytest.fixture
def db(monkeypatch):
    lock = asyncio.Lock()
    monkeypatch.setattr(database, "library_lock", lock)
    monkeypatch.setattr(special_numbers, "library_lock", lock)
    monkeypatch.setattr(database, "SAVE_SECONDS", 0)
    SettingsManager._current = Settings({"replace_mode": False, "duplicate_protection": False})

    def make():
        client = AsyncMongoMockClient()
        made = Database.__new__(Database)
        made.current_db_index = 1
        made.dbs = {"tracking": client["tracking"], "storage_1": client["library"]}
        return made

    made = make()
    made.another = make
    monkeypatch.setattr(subtitles, "db", made)
    return made


async def upload(db, caption, msg_id):
    """As receiver.py does it: look the cleaned name up, then save under the finalized one."""
    info = await entry.resolve_name(
        clean_filename(caption), 1, msg_id, anime_channel=False, override_id=IMDB, encoded_string=f"file{msg_id}",
    )
    assert info, caption
    name = finalize_media_name(caption, bool(info.get("group_key")))
    await db.insert_media(info, channel=1, msg_id=msg_id, size="1GB", name=name)


async def old_upload(db, caption, msg_id):
    """The version before this change: the number in the name was the number stored."""
    async def none(result, plan):
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(entry, "_special_as_on_page", none)
        await upload(db, caption, msg_id)


async def subtitle(db, name, msg_id, old=False):
    async def metadata(title, season, number, *args):
        return {"imdb_id": IMDB, "media_type": "tv", "title": SHOW}

    async def encode(data):
        return f"sub{data['msg_id']}"

    async def none(*args):
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subtitles, "fetch_tv_metadata", metadata)
        patch.setattr(subtitles, "encode_string", encode)
        if old:
            patch.setattr(subtitles, "special_on_page", none)
        assert await subtitles.ingest_subtitle(name, 1, msg_id)


async def episodes(db):
    """{number: episode} of season 0."""
    docs = await db.dbs["storage_1"]["tv"].find({}).to_list(None)
    assert len(docs) == 1
    found = [e for s in docs[0]["seasons"] if s["season_number"] == 0 for e in s["episodes"]]
    assert len({e["episode_number"] for e in found}) == len(found), "a number is there twice"
    return {e["episode_number"]: e for e in found}


def names(eps):
    return {n: sorted(f["name"] for f in e["telegram"]) for n, e in eps.items()}


def expected(uploads):
    want = {}
    for caption, number in uploads:
        split = bool(parse_split_info(clean_filename(caption)))
        want.setdefault(number, []).append(finalize_media_name(caption, split))
    return {n: sorted(v) for n, v in want.items()}


async def sub_numbers(db):
    return {s["msg_id"]: s["episode"] async for s in db.dbs["tracking"]["subtitles"].find({})}


async def marker(db):
    return await db.dbs["tracking"]["state"].find_one({"_id": "special_numbers"})


def test_new_files_and_the_library_pass_put_every_name_at_the_same_number(db, web):
    async def run():
        new, old = db, db.another()
        for msg_id, (caption, _) in enumerate(UPLOADS, 100):
            await upload(new, caption, msg_id)
        for msg_id, (caption, _) in enumerate(UPLOADS, 100):
            await old_upload(old, caption, msg_id)
        assert names(await episodes(new)) == expected(UPLOADS)
        assert names(await episodes(old)) != expected(UPLOADS)

        await special_numbers.correct_special_numbers(old)
        assert names(await episodes(old)) == expected(UPLOADS)
        assert await marker(old)
        # every file entry is the one a new upload makes
        before, after = await episodes(new), await episodes(old)
        for number in before:
            key = lambda f: f["name"]
            assert sorted(after[number]["telegram"], key=key) == sorted(before[number]["telegram"], key=key)
        assert {n: after[n]["title"] for n in (1, 4, 9)} == {n: PAGE[n] for n in (1, 4, 9)}

        # the pass finds nothing to move in a library of new uploads
        stored = await new.dbs["storage_1"]["tv"].find({}).to_list(None)
        await special_numbers.correct_special_numbers(new)
        assert await new.dbs["storage_1"]["tv"].find({}).to_list(None) == stored
        assert await marker(new)

    asyncio.run(run())


def test_upgrade_then_play_and_upload_again(db, web):
    video = "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.WEB-DL.mkv"
    sub = "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.English.srt"
    later = "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.720p.WEB-DL.mkv"

    async def run():
        await old_upload(db, video, 1)
        await subtitle(db, sub, 2, old=True)
        assert list(await episodes(db)) == [5] and await sub_numbers(db) == {2: 5}

        await special_numbers.correct_special_numbers(db)
        found = await db.get_media_details(imdb_id=IMDB, season_number=0, episode_number=4)
        assert [f["name"] for f in found["telegram"]] == [video]
        assert (found["overview"], found["released"]) == ("plot4", "2020-01-04")  # its "title" is the show's
        assert (await episodes(db))[4]["title"] == "Copper Moon"
        assert not await db.get_media_details(imdb_id=IMDB, season_number=0, episode_number=5)
        assert [s["msg_id"] for s in await subtitles.get_subtitles_for(IMDB, "tv", 0, 4)] == [2]
        assert await subtitles.get_subtitles_for(IMDB, "tv", 0, 5) == []

        # the next version of the file and of the subtitle joins them
        await upload(db, later, 3)
        await subtitle(db, sub.replace("English", "French"), 4)
        assert names(await episodes(db)) == {4: sorted([video, later])}
        assert await sub_numbers(db) == {2: 4, 4: 4}

    asyncio.run(run())


def test_a_new_upload_before_the_pass_joins_the_old_file_after_it(db, web):
    old = "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.WEB-DL.mkv"
    new = "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.720p.WEB-DL.mkv"

    async def run():
        await old_upload(db, old, 1)
        await upload(db, new, 2)
        assert names(await episodes(db)) == {4: [new], 5: [old]}
        await special_numbers.correct_special_numbers(db)
        assert names(await episodes(db)) == {4: sorted([old, new])}

    asyncio.run(run())


def test_cinemeta_busy_moves_nothing_and_the_next_start_does(db, web):
    async def run():
        await old_upload(db, UPLOADS[0][0], 1)
        await subtitle(db, "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.English.srt", 2, old=True)
        stored = copy.deepcopy(await db.dbs["storage_1"]["tv"].find({}).to_list(None))

        IMDB_CACHE.clear()  # a new start has no answers yet
        web.down = True
        await special_numbers.correct_special_numbers(db)
        assert await db.dbs["storage_1"]["tv"].find({}).to_list(None) == stored
        assert await sub_numbers(db) == {2: 5}
        assert cinemeta.failed_requests and not await marker(db)

        IMDB_CACHE.clear()
        cinemeta.failed_requests = 0
        web.down = False
        await special_numbers.correct_special_numbers(db)
        assert list(await episodes(db)) == [4] and await sub_numbers(db) == {2: 4}
        assert await marker(db)

    asyncio.run(run())


def test_cinemeta_busy_between_the_two_requests_moves_nothing_and_the_next_start_does(db, web):
    """The title list and the texts are two cached reads of one address; only the second one fails."""
    async def run():
        await old_upload(db, UPLOADS[0][0], 1)
        await subtitle(db, "Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.English.srt", 2, old=True)
        stored = copy.deepcopy(await db.dbs["storage_1"]["tv"].find({}).to_list(None))

        IMDB_CACHE.clear()
        web.meta_requests, web.busy_from = 0, 2
        await special_numbers.correct_special_numbers(db)
        assert web.meta_requests == 2 and cinemeta.failed_requests == 1
        assert await db.dbs["storage_1"]["tv"].find({}).to_list(None) == stored
        assert await sub_numbers(db) == {2: 5}
        assert not await marker(db)

        IMDB_CACHE.clear()
        cinemeta.failed_requests, web.busy_from = 0, None
        await special_numbers.correct_special_numbers(db)
        eps = await episodes(db)
        assert list(eps) == [4] and await sub_numbers(db) == {2: 4}
        assert [eps[4][k] for k in ("title", "overview", "released", "episode_backdrop")] == [
            "Copper Moon", "plot4", "2020-01-04", "img4"]
        assert await marker(db)

    asyncio.run(run())


def test_the_pass_follows_the_matching_rules_for_tags_and_a_year_in_the_show_title(db, web):
    web.page = {**PAGE, 6: f"{SHOW}: Snow Day"}
    tagged = "[Group][BD] S00E05 Copper Moon.mkv"  # no show in the name: left as it was stored
    snow = "Paper.Lantern.Club.(2020).S00E05.Snow.Day.1080p.WEB-DL.mkv"

    async def run():
        await old_upload(db, tagged, 1)
        await old_upload(db, snow, 2)
        await db.dbs["storage_1"]["tv"].update_many({}, {"$set": {"title": f"{SHOW} (2020)"}})
        await special_numbers.correct_special_numbers(db)
        assert names(await episodes(db)) == {5: [finalize_media_name(tagged, False)], 6: [snow]}
        assert await marker(db)

    asyncio.run(run())


def test_the_app_entry_point_imports_with_all_new_modules():
    root = Path(__file__).parent.parent
    done = subprocess.run(
        [sys.executable, "-c", "import Backend.__main__ as m; assert m.correct_special_numbers"],
        cwd=root, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
