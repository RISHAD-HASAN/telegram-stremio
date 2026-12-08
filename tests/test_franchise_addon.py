"""What Stremio and Nuvio receive for a franchise: the catalog rows, the single
series it is offered as, its episodes and its streams."""

import pytest
from httpx import ASGITransport, AsyncClient

from Backend.config import Telegram
from Backend.fastapi.main import app
from Backend.fastapi.routes import stremio_routes
from Backend.helper import franchise as fr


def episode(number, title=None, streams=1):
    return {
        "episode_number": number,
        "title": title or f"Episode {number}",
        # real file ids are the base62 of the message the playlist export decodes
        "telegram": [{"id": f"encoded-{number}-{i}", "quality": "1080p", "size": 1000}
                     for i in range(streams)],
    }


def series_doc(tmdb_id, seasons, imdb="tt10", visibility="public"):
    return {
        "media_type": "tv", "tmdb_id": tmdb_id, "title": f"Series {tmdb_id}",
        "db_index": 1, "imdb_id": imdb, "visibility": visibility,
        "seasons": [{"season_number": s, "episodes": list(e)} for s, e in seasons.items()],
    }


CATALOG = {
    "_id": "abc123", "name": "Monogatari", "addon_visible": True,
    "default_order": "recommended", "orders": {},
    "members": [
        {"media_type": "tv", "tmdb_id": 10, "db_index": 1, "title": "Series 10"},
        {"media_type": "movie", "tmdb_id": 20, "db_index": 1, "title": "Film 20"},
    ],
}
DOCS = [
    series_doc(10, {1: [episode(1), episode(2)]}),
    {"media_type": "movie", "tmdb_id": 20, "title": "Film 20", "db_index": 1,
     "visibility": "public", "telegram": [{"id": "m1", "quality": "1080p"}]},
]


@pytest.fixture
def library(monkeypatch):
    async def franchises():
        return [CATALOG]

    async def documents(refs, projection=None):
        return [dict(d) for d in DOCS]

    async def nothing():
        return []

    async def one_franchise(franchise_id):
        return CATALOG if franchise_id == CATALOG["_id"] else None

    monkeypatch.setattr(stremio_routes.db, "list_franchises", franchises)
    monkeypatch.setattr(stremio_routes.db, "get_franchise", one_franchise)
    monkeypatch.setattr(stremio_routes.db, "get_documents", documents)
    monkeypatch.setattr(stremio_routes.db, "get_custom_catalogs", nothing)
    monkeypatch.setattr(stremio_routes.db, "get_hidden_catalogs", nothing)
    yield


async def _no_record(*args, **kwargs):
    return None


async def _library_details(imdb_id=None, kitsu_id=None, tmdb_id=None, media_type=None, **kwargs):
    """The permission check and the stream lookup both read through this."""
    return next((d for d in DOCS if d["tmdb_id"] == tmdb_id), None)


@pytest.fixture
def personal_mode(monkeypatch):
    monkeypatch.setattr(Telegram, "PERSONAL", True)
    yield
    monkeypatch.setattr(Telegram, "PERSONAL", False)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as made:
        yield made


async def test_a_franchise_switched_on_lists_its_catalogs(library, personal_mode, client):
    c = client
    manifest = (await c.get("/stremio/me/manifest.json")).json()
    ids = [(cat["type"], cat["id"]) for cat in manifest["catalogs"]]
    # the series row lists the franchises themselves ...
    assert ("series", "franchise") in ids
    # ... and the movie row is kept off the home screen by a required genre
    movie_row = next(cat for cat in manifest["catalogs"] if cat["id"] == "franchise" and cat["type"] == "movie")
    genre = next(e for e in movie_row["extra"] if e["name"] == "genre")
    assert genre["isRequired"] is True
    assert genre["options"] == ["Monogatari"]


async def test_a_franchise_switched_off_is_not_listed(library, personal_mode, monkeypatch, client):
    off = dict(CATALOG, addon_visible=False)

    async def franchises():
        return [off]

    monkeypatch.setattr(stremio_routes.db, "list_franchises", franchises)
    c = client
    manifest = (await c.get("/stremio/me/manifest.json")).json()
    assert "franchise" not in {cat["id"] for cat in manifest["catalogs"]}


async def test_the_franchise_catalog_lists_the_franchise_once(library, personal_mode, client):
    c = client
    response = await c.get("/stremio/me/catalog/series/franchise.json")
    metas = response.json()["metas"]
    assert [m["id"] for m in metas] == ["tgfr:abc123"]
    assert metas[0]["type"] == "series"
    assert metas[0]["name"] == "Monogatari"


async def test_the_movie_row_stays_empty_without_a_genre(library, personal_mode, client):
    c = client
    response = await c.get("/stremio/me/catalog/movie/franchise.json")
    assert response.json()["metas"] == []


async def test_a_franchise_plays_as_one_series_in_watch_order(library, personal_mode, client, monkeypatch):
    # the franchise series is built from the order, not from a converted TMDb record
    monkeypatch.setattr(stremio_routes.db, "get_document", _no_record)
    monkeypatch.setattr(stremio_routes.db, "get_media_details", _library_details)
    c = client
    meta = (await c.get("/stremio/me/meta/series/tgfr:abc123.json")).json()["meta"]
    # two episodes of the series, then the film, as three seasons of one series
    assert [v["season"] for v in meta["videos"]] == [1, 1, 2]
    assert [v["episode"] for v in meta["videos"]] == [1, 2, 1]
    assert all(v["id"].startswith("tgfr:abc123:") for v in meta["videos"])


async def test_an_episode_of_the_franchise_series_points_at_its_own_title(library, personal_mode, client):
    """The stream answer is asked for the library title the episode comes from."""
    c = client
    meta = (await c.get("/stremio/me/meta/series/tgfr:abc123.json")).json()["meta"]
    episode_id = meta["videos"][0]["id"]
    target = await stremio_routes._franchise_target(episode_id, None)
    # tmdb:<kind>:<id>:<season>:<episode> of the library title, never the franchise
    assert target == ("tmdb:tv:10:1:1", "series")


async def test_the_film_of_the_franchise_points_at_its_own_title(library, personal_mode, client):
    c = client
    meta = (await c.get("/stremio/me/meta/series/tgfr:abc123.json")).json()["meta"]
    film = [v for v in meta["videos"] if v["season"] == 2][0]
    target = await stremio_routes._franchise_target(film["id"], None)
    assert target == ("tmdb:movie:20", "movie")


@pytest.mark.parametrize("series_id", ["tgfr:abc123", "tgfr:abc123:1:1", "tgfr:abc123:2:1"])
async def test_a_franchise_never_answers_with_an_error_page(library, personal_mode, series_id, client, monkeypatch):
    monkeypatch.setattr(stremio_routes.db, "get_document", _no_record)
    monkeypatch.setattr(stremio_routes.db, "get_media_details", _library_details)
    c = client
    if series_id.count(":") == 1:
        response = await c.get(f"/stremio/me/meta/series/{series_id}.json")
    else:
        response = await c.get(f"/stremio/me/stream/series/{series_id}.json")
    assert response.status_code == 200
    assert isinstance(response.json(), dict)


async def test_a_franchise_that_does_not_exist_is_an_empty_answer_not_a_crash(library, personal_mode, client):
    c = client
    response = await c.get("/stremio/me/meta/series/tgfr:nosuch.json")
    # an unknown franchise is "no such title", never a wrong one or a crash
    assert response.status_code == 200
    assert not response.json().get("meta")


@pytest.mark.parametrize("bad", ["tgfr", "tgfr:", "tt123", "kitsu:1", "tt123:1:1"])
async def test_ids_that_only_look_like_franchise_ids_fall_through(library, personal_mode, client, bad, monkeypatch):
    monkeypatch.setattr(stremio_routes.db, "get_document", _no_record)
    monkeypatch.setattr(stremio_routes.db, "get_media_details", _library_details)
    c = client
    response = await c.get(f"/stremio/me/meta/series/{bad}.json")
    assert response.status_code == 200
    assert not fr.parse_addon_id(bad)


async def test_the_franchise_playlist_needs_no_token_on_a_personal_server(library, personal_mode):
    from Backend.fastapi.main import require_playlist_access

    assert await require_playlist_access(request=None, token=None) is True


async def test_a_franchise_playlist_lists_the_titles_it_names(library, personal_mode):
    from Backend.fastapi.routes import franchise_routes

    response = await franchise_routes.export_franchise_m3u_api("abc123", "recommended", None, None, None)
    text = response.body.decode() if hasattr(response, "body") else str(response)
    assert "EXTM3U" in text
    assert "Series 10" in text
    assert "Film 20" in text
    assert "/dl/me/" in text
