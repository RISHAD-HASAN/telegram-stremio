"""The franchise playlist and the franchise in the add-on: what is listed, in what order, and for whom."""

import copy

import pytest
from fastapi import HTTPException

import Backend.fastapi.routes.api_routes as ar
import Backend.fastapi.routes.franchise_routes as fro
import Backend.fastapi.routes.stremio_routes as sr
from Backend.config import Telegram
from Backend.helper import franchise as fr
from Backend.helper.settings_manager import Settings, SettingsManager

# The owner sees every title; a guest sees only public ones
ADMIN = {"token": "abc", "name": "owner", "is_admin": True, "user_id": Telegram.OWNER_ID}
GUEST = {"token": "guest", "name": "guest"}


def stream(name, quality):
    return {"id": name, "name": f"{name}.mkv", "quality": quality, "size": "1 GB"}


def series(tmdb_id, title, episodes, **extra):
    return {
        "tmdb_id": tmdb_id, "media_type": "tv", "db_index": 1, "title": title,
        "seasons": [{"season_number": 1, "episodes": [
            {"episode_number": n, "title": f"Episode {n}", "released": date,
             "telegram": [stream(f"{tmdb_id}-{n}-hd", "1080p"), stream(f"{tmdb_id}-{n}-sd", "480p")]}
            for n, date in episodes
        ]}],
        **extra,
    }


def movie(tmdb_id, title, **extra):
    return {"tmdb_id": tmdb_id, "media_type": "movie", "db_index": 1, "title": title, "release_year": 2004,
            "telegram": [stream(f"movie-{tmdb_id}", "720p")], **extra}


class Library:
    """A stand-in database holding a few titles and franchises."""

    def __init__(self, docs, franchises):
        self.docs = {(d["media_type"], d["tmdb_id"]): d for d in docs}
        self.franchises = {f["_id"]: f for f in franchises}

    async def get_franchise(self, franchise_id):
        return copy.deepcopy(self.franchises.get(franchise_id))

    async def list_franchises(self):
        return [copy.deepcopy(f) for f in self.franchises.values()]

    async def save_franchise(self, franchise):
        self.franchises[franchise["_id"]] = copy.deepcopy(franchise)

    async def delete_franchise(self, franchise_id):
        return self.franchises.pop(franchise_id, None) is not None

    async def get_documents(self, refs, projection=None):
        found = []
        for ref in refs:
            doc = self.docs.get(("movie" if ref.get("media_type") == "movie" else "tv", int(ref["tmdb_id"])))
            if doc is not None:
                doc = copy.deepcopy(doc)
                for field, keep in (projection or {}).items():
                    if not keep:
                        doc.pop(field, None)
                found.append(doc)
        return found

    async def find_media_doc(self, media_type, tmdb_id):
        return copy.deepcopy(self.docs.get((media_type, int(tmdb_id))))

    async def get_all_api_tokens(self):
        return [{"token": "first-token"}]

    async def get_hidden_catalogs(self):
        return []

    async def get_custom_catalogs(self, slim=False):
        return []

    async def get_catalog_order(self):
        return []


def member(doc):
    return {"media_type": doc["media_type"], "tmdb_id": doc["tmdb_id"], "db_index": 1, "title": doc["title"]}


@pytest.fixture
def library(monkeypatch):
    show = series(1, "Naruto", [(1, "2002-10-03"), (2, "2002-10-10")], imdb_id="tt0409591", backdrop="https://img.example/naruto.jpg")
    film = movie(2, "Naruto the Movie")
    sequel = series(3, "Shippuden", [(1, "2007-02-15")], visibility="owner")
    franchise = {
        "_id": "anilist-20", "name": "Naruto", "source": "anilist", "addon_visible": True, "default_order": "recommended",
        "members": [member(show), member(film), member(sequel)],
        "orders": {"recommended": {"entries": [
            {"kind": "episode", "media_type": "tv", "tmdb_id": 1, "db_index": 1, "season": 1, "episode": 1},
            {"kind": "title", "media_type": "movie", "tmdb_id": 2, "db_index": 1},
            {"kind": "title", "media_type": "tv", "tmdb_id": 1, "db_index": 1},
            {"kind": "title", "media_type": "tv", "tmdb_id": 3, "db_index": 1},
        ]}},
    }
    hidden = {"_id": "anilist-99", "name": "Not Shown", "addon_visible": False, "members": [member(show)], "orders": {}}
    db = Library([show, film, sequel], [franchise, hidden])
    for module in (fro, ar, sr):
        monkeypatch.setattr(module, "db", db)

    before = SettingsManager.current()
    data = dict(before.to_dict())
    data.update(base_url="https://tg.example", hide_catalog=False, subscription=False, fanart_enabled=False)
    SettingsManager._current = Settings(data)
    yield db
    SettingsManager._current = before


def entry_lines(response):
    return [line for line in response.body.decode().splitlines() if line.startswith("#EXTINF")]


def urls(response):
    return [line for line in response.body.decode().splitlines() if line.startswith("http")]


# ----- the playlist -----

async def test_the_playlist_plays_the_franchise_in_the_saved_order(library):
    response = await fro.export_franchise_m3u_api("anilist-20")
    assert urls(response) == [
        "https://tg.example/dl/first-token/1-1-hd/video.mkv",
        "https://tg.example/dl/first-token/movie-2/video.mkv",
        "https://tg.example/dl/first-token/1-2-hd/video.mkv",
        "https://tg.example/dl/first-token/3-1-hd/video.mkv",
    ]
    names = [line.split(",", 1)[1] for line in entry_lines(response)]
    assert names[0] == "Naruto - 001 - Naruto - S01E01 - Episode 1 [1080p]"
    assert names[1] == "Naruto - 002 - Naruto the Movie [720p]"
    assert all('group-title="Naruto"' in line for line in entry_lines(response))
    assert response.headers["X-Franchise-Order"] == "recommended"
    assert response.headers["X-Franchise-Items"] == "4"
    assert "Naruto - Recommended order.m3u8" in response.headers["content-disposition"]


async def test_the_playlist_can_follow_air_dates(library):
    response = await fro.export_franchise_m3u_api("anilist-20", order="release")
    assert [u.rsplit("/", 2)[1] for u in urls(response)] == ["1-1-hd", "1-2-hd", "movie-2", "3-1-hd"]
    assert response.headers["X-Franchise-Order"] == "release"
    assert response.headers["X-Franchise-Approximate"] == "1", "the movie has only a year"


async def test_an_order_that_was_never_saved_is_named_in_the_playlist(library):
    response = await fro.export_franchise_m3u_api("anilist-20", order="chronological")
    text = response.body.decode()
    assert response.headers["X-Franchise-Order"] == "recommended"
    assert "# The chronological order has not been curated; the recommended order is used." in text


async def test_a_quality_is_used_where_it_exists(library):
    response = await fro.export_franchise_m3u_api("anilist-20", quality="480p")
    assert [u.rsplit("/", 2)[1] for u in urls(response)] == ["1-1-sd", "movie-2", "1-2-sd", "3-1-sd"]
    text = response.body.decode()
    assert "# 1 item has no 480p file; its default file is used." in text
    assert "[480p].m3u8" in response.headers["content-disposition"]


async def test_a_token_gets_its_own_links_and_only_what_it_may_see(library):
    response = await fro.export_franchise_m3u_api("anilist-20", token="guest", viewer=GUEST)
    assert [u.split("/dl/")[1] for u in urls(response)] == [
        "guest/1-1-hd/video.mkv", "guest/movie-2/video.mkv", "guest/1-2-hd/video.mkv",
    ]
    text = response.body.decode()
    assert "Shippuden" not in text
    assert "# Left out: 1 item this access token may not see." in text


async def test_a_token_that_cannot_stream_gets_no_playlist(library):
    with pytest.raises(HTTPException) as error:
        await fro.export_franchise_m3u_api("anilist-20", token="guest", viewer={**GUEST, "subscription_expired": True})
    assert error.value.status_code == 403


async def test_problems_in_the_order_are_written_for_the_admin(library):
    library.franchises["anilist-20"]["orders"]["recommended"]["entries"] = [
        {"kind": "episode", "media_type": "tv", "tmdb_id": 1, "db_index": 1, "season": 1, "episode": 9},
        {"kind": "title", "media_type": "tv", "tmdb_id": 1, "db_index": 1},
    ]
    text = (await fro.export_franchise_m3u_api("anilist-20")).body.decode()
    assert "# Left out: Naruto S1E9 has no episode in the library." in text
    assert "# Not in this saved order: Naruto the Movie" in text
    guest_text = (await fro.export_franchise_m3u_api("anilist-20", token="guest", viewer=GUEST)).body.decode()
    assert "Left out: Naruto" not in guest_text and "Not in this saved order" not in guest_text


async def test_an_unknown_franchise_or_order_is_refused(library):
    with pytest.raises(HTTPException) as error:
        await fro.export_franchise_m3u_api("anilist-404")
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await fro.export_franchise_m3u_api("../../etc")
    assert error.value.status_code in (400, 404)
    with pytest.raises(HTTPException) as error:
        await fro.export_franchise_m3u_api("anilist-20", order="sideways")
    assert error.value.status_code == 400


async def test_a_franchise_with_nothing_playable_gives_no_playlist(library):
    library.franchises["anilist-20"]["members"] = []
    library.franchises["anilist-20"]["orders"] = {}
    with pytest.raises(HTTPException) as error:
        await fro.export_franchise_m3u_api("anilist-20")
    assert error.value.status_code == 404


# ----- the admin API -----

async def test_saving_an_order_stores_it_and_returns_the_result(library):
    answer = await fro.save_franchise_order_api("anilist-20", "custom", {"entries": [
        {"kind": "title", "media_type": "movie", "tmdb_id": 2},
        {"kind": "title", "media_type": "tv", "tmdb_id": 1},
    ]})
    assert answer["franchise"]["curated"] == ["recommended", "custom"]
    assert [(i["tmdb_id"], i["episode"]) for i in answer["order"]["items"]] == [(2, None), (1, 1), (1, 2)]
    assert [u["title"] for u in answer["order"]["unplaced"]] == ["Shippuden"]
    assert len(library.franchises["anilist-20"]["orders"]["custom"]["entries"]) == 2
    assert "record" not in answer["order"]["items"][0] and "doc" not in answer["order"]["items"][0]


async def test_a_bad_order_is_refused_and_nothing_is_stored(library):
    with pytest.raises(HTTPException) as error:
        await fro.save_franchise_order_api("anilist-20", "custom", {"entries": [{"kind": "range", "media_type": "movie", "tmdb_id": 2}]})
    assert error.value.status_code == 400
    assert "custom" not in library.franchises["anilist-20"]["orders"]
    with pytest.raises(HTTPException) as error:
        await fro.save_franchise_order_api("anilist-20", "release", {"entries": []})
    assert error.value.status_code == 400


async def test_a_preview_stores_nothing(library):
    before = copy.deepcopy(library.franchises["anilist-20"])
    answer = await fro.preview_franchise_order_api("anilist-20", {"entries": [{"kind": "title", "media_type": "tv", "tmdb_id": 3}]})
    assert answer["count"] == 1
    assert library.franchises["anilist-20"] == before


async def test_the_list_can_be_searched_and_a_title_knows_its_franchises(library):
    assert [f["id"] for f in (await fro.list_franchises_api(""))["franchises"]] == ["anilist-20", "anilist-99"]
    assert [f["id"] for f in (await fro.list_franchises_api("not"))["franchises"]] == ["anilist-99"]
    found = (await fro.media_franchises_api(2, "movie"))["franchises"]
    assert [f["id"] for f in found] == ["anilist-20"]
    assert found[0]["playlist_url"] == "/api/media/playlist/franchise.m3u8?franchise_id=anilist-20"


async def test_settings_of_a_franchise_are_checked(library):
    answer = await fro.update_franchise_api("anilist-99", {"name": "  Shown  Now ", "addon_visible": True, "default_order": "release"})
    assert answer["franchise"]["name"] == "Shown Now" and answer["franchise"]["name_locked"] is True
    assert library.franchises["anilist-99"]["addon_visible"] is True
    with pytest.raises(HTTPException):
        await fro.update_franchise_api("anilist-99", {"default_order": "sideways"})
    with pytest.raises(HTTPException):
        await fro.update_franchise_api("anilist-99", {"name": " "})


# ----- the add-on -----

def franchise_catalogs(manifest):
    return [c for c in manifest["catalogs"] if c["id"] == sr.FRANCHISE_CATALOG_ID]


async def test_only_franchises_switched_on_reach_the_manifest(library):
    catalogs = franchise_catalogs(await sr.get_manifest("abc", dict(ADMIN)))
    assert [c["type"] for c in catalogs] == ["series", "movie"]
    series_genre = catalogs[0]["extra"][0]
    assert series_genre == {"name": "genre", "isRequired": False, "options": ["Naruto"]}
    assert catalogs[1]["extra"][0]["isRequired"] is True, "the movie list must stay off the home screen"


async def test_no_franchise_switched_on_means_no_catalog(library):
    library.franchises["anilist-20"]["addon_visible"] = False
    assert franchise_catalogs(await sr.get_manifest("abc", dict(ADMIN))) == []


async def test_a_franchise_a_token_cannot_see_any_title_of_is_not_named(library):
    for doc in library.docs.values():
        doc["visibility"] = "owner"
    assert franchise_catalogs(await sr.get_manifest("guest", dict(GUEST))) == []


async def test_the_catalog_lists_franchises_then_their_titles_in_watch_order(library):
    every = await sr.get_catalog("abc", "series", "franchise", None, dict(ADMIN))
    assert [(m["id"], m["type"], m["name"]) for m in every["metas"]] == [("tgfr:anilist-20", "series", "Naruto")]

    one = await sr.get_catalog("abc", "series", "franchise", "genre=Naruto", dict(ADMIN))
    assert [m["id"] for m in one["metas"]] == ["tgfr:anilist-20", "tt0409591", "tmdb:tv:3"]

    movies = await sr.get_catalog("abc", "movie", "franchise", "genre=Naruto", dict(ADMIN))
    assert [m["id"] for m in movies["metas"]] == ["tmdb:movie:2"]

    assert (await sr.get_catalog("abc", "movie", "franchise", None, dict(ADMIN)))["metas"] == []
    assert (await sr.get_catalog("abc", "series", "franchise", "genre=Other", dict(ADMIN)))["metas"] == []
    assert (await sr.get_catalog("abc", "series", "franchise", "genre=Naruto&skip=15", dict(ADMIN)))["metas"] == []


async def test_the_catalog_hides_titles_a_token_may_not_see(library):
    one = await sr.get_catalog("guest", "series", "franchise", "genre=Naruto", dict(GUEST))
    assert [m["id"] for m in one["metas"]] == ["tgfr:anilist-20", "tt0409591"]


async def test_the_franchise_is_one_series_in_the_saved_order(library):
    meta = (await sr.get_meta("abc", "series", "tgfr:anilist-20", dict(ADMIN)))["meta"]
    assert meta["id"] == "tgfr:anilist-20" and meta["type"] == "series" and meta["name"] == "Naruto"
    assert [(v["id"], v["season"], v["episode"]) for v in meta["videos"]] == [
        ("tgfr:anilist-20:1:1", 1, 1),      # Naruto episode 1
        ("tgfr:anilist-20:2:1", 2, 1),      # the movie
        ("tgfr:anilist-20:3:1", 3, 1),      # Naruto episode 2
        ("tgfr:anilist-20:4:1", 4, 1),      # Shippuden episode 1
    ]
    assert meta["videos"][0]["title"] == "Naruto S01E01 · Episode 1"
    assert meta["videos"][1]["title"] == "Naruto the Movie"
    assert meta["videos"][0]["released"] == "2002-10-03"
    assert "released" not in meta["videos"][1], "a movie has only a year; no date is invented"
    assert meta["videos"][0]["thumbnail"] == "https://img.example/naruto.jpg"


async def test_the_series_leaves_out_what_a_token_may_not_see(library):
    meta = (await sr.get_meta("guest", "series", "tgfr:anilist-20", dict(GUEST)))["meta"]
    assert [v["title"] for v in meta["videos"]] == ["Naruto S01E01 · Episode 1", "Naruto the Movie", "Naruto S01E02 · Episode 2"]


async def test_a_franchise_that_is_not_shown_has_no_series(library):
    assert (await sr.get_meta("abc", "series", "tgfr:anilist-99", dict(ADMIN)))["meta"] == {}
    assert (await sr.get_meta("abc", "series", "tgfr:anilist-404", dict(ADMIN)))["meta"] == {}


async def test_an_episode_of_the_series_points_at_the_title_it_comes_from(library):
    assert await sr._franchise_target("tgfr:anilist-20:1:1", ADMIN) == ("tmdb:tv:1:1:1", "series")
    assert await sr._franchise_target("tgfr:anilist-20:2:1", ADMIN) == ("tmdb:movie:2", "movie")
    assert await sr._franchise_target("tgfr:anilist-20:3:1", ADMIN) == ("tmdb:tv:1:1:2", "series")
    assert await sr._franchise_target("tgfr:anilist-20:4:1", ADMIN) == ("tmdb:tv:3:1:1", "series")
    assert await sr._franchise_target("tgfr:anilist-20:4:1", GUEST) is None
    assert await sr._franchise_target("tgfr:anilist-20:9:9", ADMIN) is None
    assert await sr._franchise_target("tgfr:anilist-99:1:1", ADMIN) is None
    assert await sr._franchise_target("tgfr:anilist-20", ADMIN) is None


async def test_subtitles_of_an_episode_are_looked_up_under_its_own_title(library):
    assert await sr._franchise_target("tgfr:anilist-20:3:1", ADMIN, for_subtitles=True) == ("tt0409591:1:2", "series")
    assert await sr._franchise_target("tgfr:anilist-20:2:1", ADMIN, for_subtitles=True) is None, "the movie has no IMDb id"


async def test_streams_of_an_unknown_franchise_episode_are_empty(library, monkeypatch):
    from unittest.mock import AsyncMock
    from starlette.requests import Request
    monkeypatch.setattr(sr, "record_client", AsyncMock())
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"", "client": ("127.0.0.1", 5)})
    answer = await sr.get_streams("abc", "series", "tgfr:anilist-20:9:9", request, token_data=dict(ADMIN))
    assert answer == {"streams": []}


async def test_nuvio_gets_a_folder_per_franchise(library):
    collections = await sr.build_nuvio_collection_data("abc", "franchises", dict(ADMIN))
    [collection] = collections
    folder = collection["folders"][0]
    assert folder["id"] == "folder-franchise-anilist-20" and folder["title"] == "Naruto"
    assert [(s["type"], s["catalogId"], s["genre"], s["provider"]) for s in folder["sources"]] == [
        ("series", "franchise", "Naruto", "addon"), ("movie", "franchise", "Naruto", "addon"),
    ]
    assert all(s["addonId"] == "telegram.media.abc" for s in folder["sources"])
    assert all("provider" not in s for s in folder["catalogSources"])


def test_the_catalog_page_of_the_admin_can_order_and_hide_the_row():
    keys = {(e["id"], e["type"]) for e in ar._DEFAULT_CATALOG_ENTRIES}
    assert ("franchise", "series") in keys and ("franchise", "movie") in keys


def test_add_on_ids_do_not_collide_with_library_ids():
    assert fr.parse_addon_id("tt0409591") is None
    assert fr.parse_addon_id("tmdb:tv:1:1:1") is None
    assert fr.parse_addon_id("kitsu:11:5") is None


async def test_the_manifest_claims_the_ids_of_the_franchise_series(library):
    # Stremio and Nuvio ask an add-on only for ids that start with one of its prefixes
    manifest = await sr.get_manifest("abc", dict(ADMIN))
    assert any(fr.addon_meta_id("anilist-20").startswith(prefix) for prefix in manifest["idPrefixes"])
