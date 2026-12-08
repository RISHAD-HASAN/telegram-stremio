"""The playlist a title exports: one file, or one entry per episode and quality.

`api_routes.export_m3u_playlist_api` turns a library record into an .m3u8 the way
the franchise playlist does, sharing `playlist_stream_lines`. A split upload is
listed part by part; a link that cannot be built is skipped rather than breaking
the playlist. Everything here is pure: the database, the subtitles and the token
lookup are stand-ins.
"""

import pytest
from fastapi import HTTPException

from Backend.fastapi.routes import api_routes as routes
from Backend.helper.encrypt import encode_string


class FakeDb:
    def __init__(self, docs=None):
        self.docs = docs or {}
        self.current_db_index = 2

    async def get_document(self, media_type, tmdb_id, db_index):
        return self.docs.get((media_type, tmdb_id, db_index))


@pytest.fixture
def server(monkeypatch):
    """A stand-in database and a fixed token/address for every link."""
    database = FakeDb()
    monkeypatch.setattr(routes, "db", database)

    async def context(token=None):
        return ("tok", "http://base")

    async def no_subtitles(*args, **kwargs):
        return []

    monkeypatch.setattr(routes, "playlist_context", context)
    monkeypatch.setattr(routes, "playlist_subtitles", no_subtitles)
    return database


def series(tmdb_id=10, title="Series", seasons=None):
    return {
        "media_type": "tv", "tmdb_id": tmdb_id, "title": title,
        "seasons": seasons if seasons is not None else [
            {"season_number": 1, "episodes": [
                {"episode_number": 1, "title": "Pilot", "telegram": [{"id": "e1", "quality": "1080p"}]},
                {"episode_number": 2, "title": "", "telegram": [{"id": "e2", "quality": "720p"}]},
                {"episode_number": 3, "title": "No file", "telegram": []},
            ]},
        ],
    }


def movie(tmdb_id=20, title="Film", streams=None):
    return {"media_type": "movie", "tmdb_id": tmdb_id, "title": title,
            "poster_path": "/poster.jpg",
            "telegram": streams if streams is not None else [
                {"id": "m1", "quality": "1080p"}, {"id": "m2", "quality": "720p"}]}


def name_of(extinf_line):
    return extinf_line.split(",", 1)[1]


async def test_a_series_playlist_lists_every_episode_that_has_a_file(server):
    server.docs[("tv", 10, 1)] = series()
    result = await routes.export_m3u_playlist_api(10)
    text = result.body.decode()
    assert text.startswith("#EXTM3U")
    assert "Series - S01E01 - Pilot [1080p]" in text
    # an episode without a title of its own is named by its number
    assert "Series - S01E02 - Episode 02 [720p]" in text
    # an episode without a file is not announced
    assert "S01E03" not in text
    assert text.count("#EXTINF:-1") == 2


async def test_the_series_playlist_uses_the_one_file_asked_for(server):
    server.docs[("tv", 10, 1)] = series(seasons=[{"season_number": 1, "episodes": [
        {"episode_number": 1, "title": "Pilot", "telegram": [
            {"id": "sd", "quality": "480p"}, {"id": "hd", "quality": "1080p"}]}]}])
    text = (await routes.export_m3u_playlist_api(10, quality_id="hd")).body.decode()
    assert "1080p" in text
    assert "480p" not in text
    assert "http://base/dl/tok/hd/video.mkv" in text


async def test_the_playlist_can_be_narrowed_to_one_season_or_episode(server):
    server.docs[("tv", 10, 1)] = series(seasons=[
        {"season_number": 1, "episodes": [{"episode_number": 1, "title": "Pilot",
                                           "telegram": [{"id": "a", "quality": "1080p"}]}]},
        {"season_number": 2, "episodes": [{"episode_number": 1, "title": "Return",
                                           "telegram": [{"id": "b", "quality": "1080p"}]}]},
    ])
    text = (await routes.export_m3u_playlist_api(10, season=2)).body.decode()
    assert "Return" in text
    assert "Pilot" not in text
    assert "Season 2.m3u8" in (
        await routes.export_m3u_playlist_api(10, season=2)).headers["content-disposition"]

    one = await routes.export_m3u_playlist_api(10, season=1, episode=1)
    assert "Pilot" in one.body.decode()
    assert "S01E01.m3u8" in one.headers["content-disposition"]


async def test_a_series_without_any_file_is_an_empty_playlist(server):
    server.docs[("tv", 10, 1)] = series(seasons=[{"season_number": 1, "episodes": []}])
    result = await routes.export_m3u_playlist_api(10)
    assert "#EXTINF" not in result.body.decode()


async def test_a_series_is_found_in_another_storage_database(server):
    server.docs[("tv", 10, 2)] = series(title="Stored elsewhere")
    text = (await routes.export_m3u_playlist_api(10)).body.decode()
    assert "Stored elsewhere" in text


async def test_an_unknown_title_is_a_404(server):
    with pytest.raises(HTTPException) as error:
        await routes.export_m3u_playlist_api(10)
    assert error.value.status_code == 404


@pytest.mark.parametrize("bad", ["", "abc", None])
async def test_a_title_without_a_number_is_a_400(server, bad):
    with pytest.raises(HTTPException) as error:
        await routes.export_m3u_playlist_api(bad)
    assert error.value.status_code == 400


async def test_a_movie_playlist_lists_every_quality(server):
    server.docs[("movie", 20, 1)] = movie()
    result = await routes.export_m3u_playlist_api(20, media_type="movie")
    text = result.body.decode()
    assert "Film [1080p]" in text
    assert "Film [720p]" in text
    assert 'tvg-logo="https://image.tmdb.org/t/p/w500/poster.jpg"' in text
    assert "http://base/dl/tok/m1/video.mkv" in text


async def test_a_movie_playlist_for_one_quality_names_it_in_the_file(server):
    server.docs[("movie", 20, 1)] = movie()
    result = await routes.export_m3u_playlist_api(20, media_type="movie", quality_id="m2")
    text = result.body.decode()
    assert "Film [720p]" in text
    assert "Film [1080p]" not in text
    assert "Film [720p].m3u8" in result.headers["content-disposition"]


async def test_a_movie_without_a_file_is_a_404(server):
    server.docs[("movie", 20, 1)] = movie(streams=[])
    with pytest.raises(HTTPException) as error:
        await routes.export_m3u_playlist_api(20, media_type="movie")
    assert error.value.status_code == 404


async def test_a_split_upload_is_listed_part_by_part_in_order(server):
    server.docs[("movie", 20, 1)] = movie(streams=[{"id": "split", "quality": "1080p", "parts": [
        {"part_number": 2, "chat_id": -100, "msg_id": 22},
        {"part_number": 1, "chat_id": -100, "msg_id": 21},
    ]}])
    text = (await routes.export_m3u_playlist_api(20, media_type="movie")).body.decode()
    first = await encode_string({"chat_id": -100, "msg_id": 21})
    second = await encode_string({"chat_id": -100, "msg_id": 22})
    assert "Film (Part 1/2) [1080p]" in text
    assert "Film (Part 2/2) [1080p]" in text
    assert text.index(first) < text.index(second)


async def test_a_part_without_a_message_is_left_out(server):
    server.docs[("movie", 20, 1)] = movie(streams=[{"id": "split", "quality": "1080p", "parts": [
        {"chat_id": -100, "msg_id": 21},
        {"not": "a part"},
    ]}])
    text = (await routes.export_m3u_playlist_api(20, media_type="movie")).body.decode()
    assert "(Part 1/2)" in text
    assert "(Part 2/2)" not in text


async def test_a_stream_without_an_id_adds_no_line(server):
    lines = await routes.playlist_stream_lines({"quality": "1080p"}, "tok", "http://base", [],
                                               lambda part: ("x", "name"))
    assert lines == []


async def test_each_character_a_player_cannot_read_is_replaced_in_the_file_name(server):
    server.docs[("movie", 20, 1)] = movie(title='Fil:m/1?*"<>|')
    result = await routes.export_m3u_playlist_api(20, media_type="movie")
    disposition = result.headers["content-disposition"]
    assert "Fil_m_1______.m3u8" in disposition


async def test_the_playlist_is_not_cached_and_is_the_playlist_type(server):
    server.docs[("movie", 20, 1)] = movie()
    result = await routes.export_m3u_playlist_api(20, media_type="movie")
    assert result.media_type.startswith("application/vnd.apple.mpegurl")
    assert result.headers["cache-control"] == "no-cache, no-store, must-revalidate"


async def test_subtitles_are_attached_to_every_entry(server, monkeypatch):
    async def with_subtitles(*args, **kwargs):
        return [{"url": "http://base/sub.vtt"}]

    monkeypatch.setattr(routes, "playlist_subtitles", with_subtitles)
    server.docs[("tv", 10, 1)] = series()
    text = (await routes.export_m3u_playlist_api(10)).body.decode()
    assert "#EXTVLCOPT:sub-file=http://base/sub.vtt" in text


async def test_parts_may_live_inside_an_encoded_stream_id(server):
    server.docs[("movie", 20, 1)] = movie(streams=[{
        "id": {"parts": [{"part_number": 1, "chat_id": -100, "msg_id": 31}]},
        "quality": "1080p"}])
    text = (await routes.export_m3u_playlist_api(20, media_type="movie")).body.decode()
    assert "(Part 1/1)" not in text  # a dict of one part is not a split upload
    assert "Film [1080p]" in text


async def test_an_encoded_split_upload_is_decoded_and_listed(server):
    encoded = await encode_string({"parts": [
        {"part_number": 1, "chat_id": -100, "msg_id": 41},
        {"part_number": 2, "chat_id": -100, "msg_id": 42},
    ]})
    server.docs[("movie", 20, 1)] = movie(streams=[{"id": encoded, "quality": "1080p"}])
    text = (await routes.export_m3u_playlist_api(20, media_type="movie")).body.decode()
    assert "Film (Part 1/2) [1080p]" in text
    assert "Film (Part 2/2) [1080p]" in text


async def test_a_part_naming_no_real_message_is_skipped_not_fatal(server):
    server.docs[("movie", 20, 1)] = movie(streams=[{"id": "m1", "quality": "1080p", "parts": [
        {"part_number": 1, "chat_id": "not a number", "msg_id": 1},
        {"part_number": 2, "chat_id": -100, "msg_id": 42},
    ]}])
    text = (await routes.export_m3u_playlist_api(20, media_type="movie")).body.decode()
    assert "(Part 2/2)" in text
    assert "(Part 1/2)" not in text
