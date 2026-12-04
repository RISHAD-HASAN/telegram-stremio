"""What the Nuvio app does with the addon's answers.

Each rule below comes from the Nuvio source (NuvioMedia/NuvioDesktop, branch Dev):
  * core/time/EpisodeReleaseDateParser.kt and features/watchprogress/AirDateUtils.kt:
    an episode's "released" is taken as its real air date. One inside the last 60 days
    and after the previous episode was watched makes the next episode "New episode".
  * features/watchprogress/WatchProgressModels.kt: the next episode's "thumbnail" is
    the picture of its Continue Watching card.
  * features/home/HomeCatalogDefinitions.kt: every catalog of the manifest without a
    required extra is a home row, titled "<catalog name> - <type>".
  * features/collection/CollectionCatalogResolver.kt: a collection source is looked up
    by catalog id and type in the addon's manifest; one not found is an error tab.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

import Backend.fastapi.routes.stremio_routes as sr
from Backend.helper.settings_manager import Settings, SettingsManager

TOKEN = {"token": "abcdefgh1234", "name": "tester", "is_admin": True}


@pytest.fixture
def library(monkeypatch):
    db = MagicMock()
    db.get_hidden_catalogs = AsyncMock(return_value=[])
    db.get_catalog_order = AsyncMock(return_value=[])
    db.get_custom_catalogs = AsyncMock(return_value=[])
    db.get_media_details = AsyncMock(return_value=None)
    monkeypatch.setattr(sr, "db", db)
    return db


def show(*episodes, backdrop="https://img.example/show.jpg"):
    return {
        "media_type": "tv", "imdb_id": "tt0000201", "title": "The Long Road", "backdrop": backdrop,
        "seasons": [{"season_number": 1, "episodes": [
            dict(ep, episode_number=number) for number, ep in enumerate(episodes, start=1)
        ]}],
    }


async def videos_of(library, media):
    library.get_media_details.return_value = media
    answer = await sr.get_meta("abc", "series", "tt0000201", token_data=dict(TOKEN))
    return answer["meta"]["videos"]


# Home rows

async def test_the_home_rows_say_whose_library_they_are(library):
    """Nuvio titles a row "<catalog name> - Movie"; the addon's name is not in it."""
    manifest = await sr.get_manifest(TOKEN["token"], dict(TOKEN))

    assert [(c["type"], c["id"], c["name"]) for c in manifest["catalogs"]] == [
        ("movie", "latest_movies", "Telegram Recently Added"),
        ("movie", "top_movies", "Telegram Popular"),
        ("series", "latest_series", "Telegram Recently Added"),
        ("series", "top_series", "Telegram Popular"),
    ]


@pytest.fixture
def named(monkeypatch):
    """Sets Settings > Catalog Name for one test."""
    def set_name(value):
        data = SettingsManager.current().to_dict()
        data["catalog_name"] = value
        monkeypatch.setattr(SettingsManager, "_current", Settings(data))
    return set_name


async def test_a_name_of_your_own_is_the_catalog_for_films_and_for_series(library, named):
    named("RISHAD'S ANIME DUMP")

    manifest = await sr.get_manifest(TOKEN["token"], dict(TOKEN))

    assert [(c["type"], c["id"], c["name"]) for c in manifest["catalogs"]] == [
        ("movie", "latest_movies", "RISHAD'S ANIME DUMP"),
        ("movie", "top_movies", "RISHAD'S ANIME DUMP Popular"),
        ("series", "latest_series", "RISHAD'S ANIME DUMP"),
        ("series", "top_series", "RISHAD'S ANIME DUMP Popular"),
    ]
    assert manifest["name"] == "Telegram"
    assert manifest["id"] == "telegram.media.abcdefgh"


@pytest.mark.parametrize("stored", ["", "   ", None, 7])
async def test_without_a_name_of_your_own_the_built_in_names_stay(library, named, stored):
    named(stored)

    manifest = await sr.get_manifest(TOKEN["token"], dict(TOKEN))

    assert [c["name"] for c in manifest["catalogs"]][:2] == ["Telegram Recently Added", "Telegram Popular"]


async def test_a_name_of_your_own_is_one_short_line(library, named):
    named("  My\n  library \t" + "x" * 80)

    manifest = await sr.get_manifest(TOKEN["token"], dict(TOKEN))

    assert manifest["catalogs"][0]["name"] == "My library " + "x" * 29
    assert len(manifest["catalogs"][0]["name"]) == 40


async def test_the_settings_page_stores_the_name_as_one_short_line(monkeypatch):
    import Backend.fastapi.routes.api_routes as api

    saved = {}

    async def update(db, values):
        saved.update(values)
        return {}

    monkeypatch.setattr(api.SettingsManager, "update", update)

    await api.update_settings_api({"catalog_name": "  RISHAD'S   ANIME DUMP \n"})

    assert saved == {"catalog_name": "RISHAD'S ANIME DUMP"}


async def test_a_name_of_your_own_does_not_change_the_collection_files(library, named):
    before = await sr.build_nuvio_collection_data(TOKEN["token"], "full", dict(TOKEN))
    named("RISHAD'S ANIME DUMP")

    assert await sr.build_nuvio_collection_data(TOKEN["token"], "full", dict(TOKEN)) == before
    assert before


async def test_every_home_row_can_be_shown_without_a_search_or_a_genre(library):
    """Nuvio leaves a catalog with a required extra off the home screen."""
    manifest = await sr.get_manifest(TOKEN["token"], dict(TOKEN))

    for catalog in manifest["catalogs"]:
        assert not any(extra.get("isRequired") for extra in catalog["extra"])
        assert "skip" in [extra["name"] for extra in catalog["extra"]]


async def test_a_catalog_of_your_own_keeps_its_name(library):
    library.get_custom_catalogs.return_value = [
        {"_id": "n1", "name": "Netflix", "items": [{"media_type": "movie"}]},
    ]

    manifest = await sr.get_manifest(TOKEN["token"], dict(TOKEN))

    assert ("movie", "custom_n1", "Netflix") in [(c["type"], c["id"], c["name"]) for c in manifest["catalogs"]]


# Air dates

@pytest.mark.parametrize("stored", [
    "2011-04-17T05:00:00.000Z", "2011-04-17T00:00:00.000Z", "2011-04-17", "2011-04-17 00:00:00",
])
def test_a_stored_air_date_is_passed_on_as_it_is(stored):
    assert sr.episode_air_date({"released": stored}) == stored
    assert sr.episode_air_date({"episode_released": stored}) == stored


@pytest.mark.parametrize("stored", [None, "", "  ", "None", "TBA", "2011", "2011-13-45", "17/04/2011"])
def test_a_missing_or_unreadable_air_date_is_none(stored):
    assert sr.episode_air_date({"released": stored}) is None
    assert sr.episode_air_date({}) is None


async def test_an_episode_without_an_air_date_is_sent_without_one(library):
    videos = await videos_of(library, show(
        {"title": "One", "released": "2011-04-17T05:00:00.000Z"},
        {"title": "Two", "released": ""},
        {"title": "Three"},
        {"title": "Four", "released": "None"},
    ))

    assert videos[0]["released"] == "2011-04-17T05:00:00.000Z"
    for video in videos[1:]:
        assert "released" not in video
    assert [v["id"] for v in videos] == [f"tt0000201:1:{n}" for n in (1, 2, 3, 4)]


async def test_no_episode_is_dated_by_the_clock(library):
    """The same library gives the same answer on any day."""
    media = show({"title": "One"}, {"title": "Two", "released": "2011-04-24"})

    first = await videos_of(library, media)
    second = await videos_of(library, media)

    assert first == second


# Episode pictures

async def test_an_episode_without_a_still_shows_the_series_picture(library):
    videos = await videos_of(library, show(
        {"title": "One", "episode_backdrop": "https://img.example/one.jpg"},
        {"title": "Two", "episode_backdrop": ""},
        {"title": "Three"},
    ))

    assert [v["thumbnail"] for v in videos] == [
        "https://img.example/one.jpg", "https://img.example/show.jpg", "https://img.example/show.jpg",
    ]


async def test_a_series_without_any_picture_keeps_the_placeholder(library):
    videos = await videos_of(library, show({"title": "One"}, backdrop=""))

    assert videos[0]["thumbnail"] == sr.NO_EPISODE_IMAGE


# Collection files

def sources_of(collections):
    return [
        (folder["title"], source["type"], source["catalogId"])
        for collection in collections for folder in collection["folders"] for source in folder["sources"]
    ]


async def listed_catalogs(token_data):
    manifest = await sr.get_manifest(token_data["token"], dict(token_data))
    return {(c["type"], c["id"]) for c in manifest["catalogs"]}


async def test_every_collection_source_is_a_catalog_of_the_manifest(library):
    library.get_custom_catalogs.return_value = [
        {"_id": "n1", "name": "Netflix", "items": [{"media_type": "movie"}, {"media_type": "tv"}]},
        {"_id": "a1", "name": "Anime", "items": [{"media_type": "tv"}]},
    ]

    collections = await sr.build_nuvio_collection_data(TOKEN["token"], "full", dict(TOKEN))
    listed = await listed_catalogs(TOKEN)

    found = sources_of(collections)
    assert found, "the collection file is empty"
    assert [s for s in found if (s[1], s[2]) not in listed] == []
    assert ("Netflix", "movie", "custom_n1") in found
    for collection in collections:
        for folder in collection["folders"]:
            for source in folder["catalogSources"]:
                assert (source["type"], source["catalogId"]) in listed


async def test_a_folder_of_catalogs_the_addon_does_not_have_is_left_out(library):
    collections = await sr.build_nuvio_collection_data(TOKEN["token"], "discover", dict(TOKEN))

    titles = [folder["title"] for folder in collections[0]["folders"]]
    assert "Trending Now" not in titles
    assert titles == ["Popular Hits", "Recently Added"]


async def test_a_catalog_hidden_for_everyone_leaves_the_collection(library):
    library.get_hidden_catalogs.return_value = ["top_series::series"]

    collections = await sr.build_nuvio_collection_data(TOKEN["token"], "discover", dict(TOKEN))

    found = sources_of(collections)
    assert ("Popular Hits", "movie", "top_movies") in found
    assert ("Popular Hits", "series", "top_series") not in found


async def test_a_catalog_hidden_for_this_token_leaves_the_collection(library):
    token = dict(TOKEN, config={"hidden_catalogs": ["latest_movies::movie", "latest_series::series"]})

    collections = await sr.build_nuvio_collection_data(token["token"], "discover", token)

    assert [folder["title"] for folder in collections[0]["folders"]] == ["Popular Hits"]


async def test_with_the_catalogs_switched_off_there_is_no_collection(library):
    before = SettingsManager.current()
    data = before.to_dict()
    data["hide_catalog"] = True
    SettingsManager._current = Settings(data)
    try:
        collections = await sr.build_nuvio_collection_data(TOKEN["token"], "full", dict(TOKEN))
    finally:
        SettingsManager._current = before

    assert collections == []


async def test_a_failed_catalog_lookup_keeps_the_collection(library, monkeypatch):
    monkeypatch.setattr(sr, "get_manifest", AsyncMock(side_effect=RuntimeError("database away")))

    collections = await sr.build_nuvio_collection_data(TOKEN["token"], "discover", dict(TOKEN))

    assert "Popular Hits" in [folder["title"] for folder in collections[0]["folders"]]
