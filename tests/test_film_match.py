"""A film file gets its own page, not that of a film with a similar name. Run: python -m pytest tests"""

import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.helper.database import Database
from Backend.helper.metadata.common import KITSU_CACHE
from Backend.helper.metadata.parse import extract_absolute_episode, parse_media_name
from Backend.helper.metadata.providers import kitsu


@pytest.mark.parametrize("name, title, year", [
    ("Suzume.2022.1080p.BluRay.10bit.H.265-yolerejiju.mkv", "Suzume", 2022),
    ("THE.GHOST.IN.THE.SHELL.2026.S01E01.1080p.WEB-DL.mkv", "THE GHOST IN THE SHELL", 2026),
    ("Akira.1988.1080p.BluRay.mkv", "Akira", 1988),
    ("Blade.Runner.2049.2017.1080p.BluRay.mkv", "Blade Runner 2049", 2017),
    ("Suzume.2022.4K.2160p.SDR.NF.WEB-DL.DDP5.1.x265-GRP.part004.mkv", "Suzume", 2022),
    ("Suzume.2022.4K.SDR.NF.WEB-DL.mkv", "Suzume", 2022),
    ("Suzume 2022 UHD 2160p BluRay.mkv", "Suzume", 2022),
    ("Suzume 2022 10bit 1080p.mkv", "Suzume", 2022),
    ("Blade Runner 2049 2022 4K 2160p.mkv", "Blade Runner 2049", 2022),
    ("Wonder.Woman.1984.2020.4K.2160p.mkv", "Wonder Woman 1984", 2020),
])
def test_the_year_is_not_part_of_the_title(name, title, year):
    parsed = parse_media_name(name)
    assert (parsed["title"], parsed["year"]) == (title, year)


@pytest.mark.parametrize("name, episode", [
    ("Before Sunrise 1995 1080p AMZN WEB-DL DDP2 0 H 264-GPRS.mkv", None),
    ("Heat 1995 1080p WEB-DL H-264-GRP.mkv", None),
    ("Heat 1995 1080p DDP5.1H.265-GRP.mkv", None),
    ("Bleach 264 1080p H 265.mkv", 264),
    ("heat 1995 1080p h 265-grp.mkv", None),
    ("Heat 1995 1080p - H 264-GRP.mkv", None),  # the codec right after a dash
    ("Bleach.264.1080p.mkv", 264),
])
def test_the_codec_is_not_an_episode(name, episode):
    assert extract_absolute_episode(name, parse_media_name(name)) == episode


def film(number, year, **titles):
    return {"id": str(number), "attributes": {"subtype": "movie", "startDate": f"{year}-11-11", "titles": titles,
                                              "canonicalTitle": titles["en_jp"], "abbreviatedTitles": ["Suzume"]}}


def test_a_film_of_another_year_is_not_taken(monkeypatch):
    old = film(7357, 1959, en_jp="Hyoutan Suzume")
    new = film(45597, 2022, en_jp="Suzume no Tojimari", en="Sparrow's Door Tightening")
    found = [old, new]

    async def search(query, subtype=None, year=None):
        return found

    async def mappings(kitsu_id):
        return {"titles": {"en": "Suzume"} if kitsu_id == 45597 else {}, "mappings": {"themoviedb_id": 1}}

    monkeypatch.setattr(kitsu, "_kitsu_search", search)
    monkeypatch.setattr(kitsu, "get_anizip_mappings", mappings)
    KITSU_CACHE.clear()
    match = asyncio.run(kitsu.fetch_anime_movie("Suzume", None, year=2022))
    assert (match["kitsu_id"], match["title"]) == (45597, "Suzume")
    KITSU_CACHE.clear()
    found.remove(new)
    assert asyncio.run(kitsu.fetch_anime_movie("Suzume", None, year=2022)) is None  # the next provider is asked
    KITSU_CACHE.clear()


@pytest.mark.parametrize("year, found", [(1941, False), (2022, True), (2024, True)])
def test_a_series_newer_than_its_file_is_not_taken(monkeypatch, year, found):
    anime = film(46900, 2022, en_jp="Tom to Jerry", en="Tom and Jerry")
    anime["attributes"]["subtype"] = "TV"

    async def search(query, subtype=None, year=None):
        return [anime]

    monkeypatch.setattr(kitsu, "_kitsu_search", search)
    KITSU_CACHE.clear()
    assert bool(asyncio.run(kitsu.search_anime("Tom and Jerry", year=year))) is found
    KITSU_CACHE.clear()


@pytest.mark.parametrize("old_imdb, kitsu_id", [("tt0422446", None), ("tg7357", 7357)])
def test_a_corrected_title_loses_the_ids_of_the_wrong_one(old_imdb, kitsu_id):
    async def go():
        db = Database()
        db.dbs = {"storage_1": AsyncMongoMockClient()["storage"]}
        await db.dbs["storage_1"]["movie"].insert_one({
            "tmdb_id": 1, "imdb_id": old_imdb, "kitsu_id": 7357, "title": "Hyoutan Suzume", "telegram": [{"id": "a"}]})
        return await db.replace_media_metadata("movie", 1, 1, {"tmdb_id": 916224, "imdb_id": "tt16428256", "title": "Suzume"})

    fixed = asyncio.run(go())
    # Without an IMDb ID the title was not wrong, only incomplete
    assert (fixed["title"], fixed["kitsu_id"], len(fixed["telegram"])) == ("Suzume", kitsu_id, 1)
