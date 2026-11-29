"""What the addon tells Stremio and Nuvio, and how much it reads to do so."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.requests import Request

import Backend.fastapi.routes.stremio_routes as sr
from Backend.helper.bounded import BoundedDict
from Backend.helper.database import META_PROJECTION, Database
from Backend.helper.settings_manager import Settings, SettingsManager

TOKEN = {"token": "abc", "name": "tester", "is_admin": True}


def request_for(path="/"):
    return Request({
        "type": "http", "method": "GET", "path": path, "headers": [],
        "query_string": b"", "client": ("127.0.0.1", 50000),
    })


@pytest.fixture
def library(monkeypatch):
    """The routes with a stand-in database; returns the stand-in."""
    db = MagicMock()
    db.get_hidden_catalogs = AsyncMock(return_value=[])
    db.sort_movies = AsyncMock(return_value={"movies": []})
    db.sort_tv_shows = AsyncMock(return_value={"tv_shows": []})
    db.search_documents = AsyncMock(return_value={"results": []})
    db.get_documents = AsyncMock(return_value=[])
    db.get_custom_catalog = AsyncMock(return_value=None)
    db.get_media_details = AsyncMock(return_value=None)
    monkeypatch.setattr(sr, "db", db)
    monkeypatch.setattr(sr, "record_client", AsyncMock())
    return db


def episode(*files):
    return {
        "type": "tv", "title": "The Long Road", "is_anime": True,
        "telegram": [
            {"id": f"id{i}", "name": name, "quality": quality, "size": "1.20 GB"}
            for i, (name, quality) in enumerate(files)
        ],
    }


# Hints for the player

def test_the_autoplay_group_names_the_quality_and_the_route():
    assert sr._binge_group("1080p") == "telegram-stremio-1080p"
    assert sr._binge_group("1080p", "(Proxy)") == "telegram-stremio-1080p-proxy"
    assert sr._binge_group("720p", "(Cloudflare)") == "telegram-stremio-720p-cloudflare"
    assert sr._binge_group("1080p", "") == sr._binge_group("1080p")


def test_hints_leave_out_an_unknown_file_name():
    assert sr._stream_hints("g") == {"bingeGroup": "g"}
    assert sr._stream_hints("g", "a.mkv") == {"bingeGroup": "g", "filename": "a.mkv"}


async def test_every_library_stream_carries_the_hints(library):
    library.get_media_details.return_value = episode(
        ("[Grp] The Long Road - 02 [1080p].mkv", "1080p"),
        ("[Grp] The Long Road - 02 [480p].mkv", "480p"),
    )

    answer = await sr.get_streams("abc", "series", "tt0000201:1:2", request_for(), token_data=dict(TOKEN))

    streams = answer["streams"]
    assert len(streams) == 2
    assert [s["behaviorHints"] for s in streams] == [
        {"bingeGroup": "telegram-stremio-1080p", "filename": "[Grp] The Long Road - 02 [1080p].mkv"},
        {"bingeGroup": "telegram-stremio-480p", "filename": "[Grp] The Long Road - 02 [480p].mkv"},
    ]


async def test_the_same_quality_of_two_episodes_shares_one_group(library):
    groups = []
    for number in (2, 3):
        library.get_media_details.return_value = episode((f"The Long Road - {number:02d} [1080p].mkv", "1080p"))
        answer = await sr.get_streams("abc", "series", f"tt0000201:1:{number}", request_for(), token_data=dict(TOKEN))
        groups.append(answer["streams"][0]["behaviorHints"]["bingeGroup"])
    assert groups[0] == groups[1]


async def test_proxy_and_direct_streams_get_separate_groups(library):
    library.get_media_details.return_value = episode(("The Long Road - 02 [1080p].mkv", "1080p"))
    before = SettingsManager.current()
    data = before.to_dict()
    data["http_proxy_url"] = "https://proxy.example/"
    data["show_proxy_and_non_proxy_both"] = True
    SettingsManager._current = Settings(data)
    try:
        answer = await sr.get_streams("abc", "series", "tt0000201:1:2", request_for(), token_data=dict(TOKEN))
    finally:
        SettingsManager._current = before

    groups = {s["behaviorHints"]["bingeGroup"] for s in answer["streams"]}
    assert groups == {"telegram-stremio-1080p-proxy", "telegram-stremio-1080p-direct"}


def test_global_results_carry_the_hints():
    streams = sr._streams_from_global_results("abc", [{
        "token": "enc", "title": "Harbor.Lights.1080p.mkv", "quality": "1080p",
        "size": "1.00 GB", "source_chat": "Somewhere",
    }])
    assert streams[-1]["behaviorHints"] == {
        "bingeGroup": "telegram-stremio-global-1080p", "filename": "Harbor.Lights.1080p.mkv",
    }


# Catalog pages read only what a row shows

async def test_catalog_lists_do_not_load_file_lists(library):
    await sr.get_catalog("abc", "movie", "latest_movies", token_data=dict(TOKEN))
    await sr.get_catalog("abc", "series", "top_series", token_data=dict(TOKEN))

    assert library.sort_movies.await_args.kwargs["projection"] == META_PROJECTION
    assert library.sort_tv_shows.await_args.kwargs["projection"] == META_PROJECTION
    assert META_PROJECTION == {"telegram": 0, "seasons": 0}


async def test_custom_catalog_pages_do_not_load_file_lists(library):
    library.get_custom_catalog.return_value = {
        "_id": "c1", "visible": True, "visibility": "public",
        "items": [{"tmdb_id": 1, "media_type": "movie", "db_index": 1}],
    }

    await sr.get_catalog("abc", "movie", "custom_c1", token_data=dict(TOKEN))

    assert library.get_documents.await_args.kwargs["projection"] == META_PROJECTION


@pytest.mark.parametrize("asked, stored", [("series", "tv"), ("movie", "movie")])
async def test_a_search_asks_only_for_the_type_of_its_row(library, asked, stored):
    catalog = "latest_series" if asked == "series" else "latest_movies"

    await sr.get_catalog("abc", asked, catalog, extra="search=road", token_data=dict(TOKEN))

    assert library.search_documents.await_args.kwargs["media_type"] == stored


async def test_the_details_page_does_not_load_file_lists(library):
    library.get_media_details.return_value = {
        "media_type": "tv", "imdb_id": "tt0000201", "title": "The Long Road",
        "seasons": [{"season_number": 1, "episodes": [{"episode_number": 1, "title": "One"}]}],
    }

    answer = await sr.get_meta("abc", "series", "tt0000201", token_data=dict(TOKEN))

    assert library.get_media_details.await_args.kwargs["projection"] == {
        "telegram": 0, "seasons.episodes.telegram": 0,
    }
    assert [v["id"] for v in answer["meta"]["videos"]] == ["tt0000201:1:1"]


async def test_the_permission_check_reads_two_fields(library):
    library.get_media_details.return_value = {"visibility": "public"}

    assert await sr._title_allowed(imdb_id="tt0000201", token_data=dict(TOKEN)) is True
    assert library.get_media_details.await_args.kwargs["projection"] == {"visibility": 1, "allowed_tokens": 1}


class RecordingCollection:
    def __init__(self, doc):
        self.doc = doc
        self.projections = []

    async def find_one(self, query, projection=None):
        self.projections.append(projection)
        return dict(self.doc) if self.doc else None


async def test_the_database_hands_the_projection_to_mongodb():
    tv = RecordingCollection({"imdb_id": "tt0000201", "title": "The Long Road"})
    movie = RecordingCollection(None)
    database = Database.__new__(Database)
    database.current_db_index = 1
    database.dbs = {"storage_1": {"tv": tv, "movie": movie}}

    found = await database.get_media_details(imdb_id="tt0000201", projection={"telegram": 0})
    assert found["title"] == "The Long Road"
    assert tv.projections == [{"telegram": 0}]

    await database.get_media_details(imdb_id="tt0000201")
    assert tv.projections[-1] is None


# Posters

def test_a_series_row_asks_the_poster_service_for_a_series():
    before = SettingsManager.current()
    data = before.to_dict()
    data["spatial_poster_enabled"] = True
    data["spatial_poster"] = "https://posters.example/{type}/{imdb_id}"
    SettingsManager._current = Settings(data)
    try:
        show = sr.convert_to_stremio_meta({"media_type": "tv", "imdb_id": "tt0000201", "title": "The Long Road"})
        film = sr.convert_to_stremio_meta({"media_type": "movie", "imdb_id": "tt0000101", "title": "Harbor Lights"})
    finally:
        SettingsManager._current = before

    assert show["poster"] == "https://posters.example/series/tt0000201"
    assert film["poster"] == "https://posters.example/movie/tt0000101"


# Caches that fill while people browse and play stay bounded

def test_browse_and_play_caches_have_a_size_limit():
    from Backend.fastapi.routes import stream_routes
    from Backend.helper import analytics

    for cache in (stream_routes._thumb_cache, stream_routes._title_cache,
                  analytics._IP_CACHE, analytics._LAST_FULL):
        assert isinstance(cache, BoundedDict)
        assert cache.maxlen > 0


def test_a_full_cache_drops_its_oldest_entry():
    cache = BoundedDict(2)
    cache["a"], cache["b"], cache["c"] = 1, 2, 3
    assert list(cache) == ["b", "c"]
