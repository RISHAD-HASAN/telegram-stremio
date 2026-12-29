import asyncio

from Backend.helper.metadata import entry, episode_maps
from Backend.helper.metadata.providers import cinemeta


def test_imdb_ids_become_mal_ids(monkeypatch):
    maps = {
        "imdb_movie:tt5": {"anilist:1": {"1": "1"}, "mal:32281": {"1": "1"}},
        "tvdb_show:70:s3": {"mal:35760": {"1-12": "1-12"}, "mal:38524": {"13-22": "1-10"}},
        # No TVDB id from Cinemeta: TMDB's season 2 is another show's entry and must not be used.
        "tmdb_show:80:s1": {"mal:269": {"1-366": "1-366"}},
        "mal:269": {"tvdb_show:90:s1": {"1-20": "1-20"}, "tvdb_show:90:s2": {"21-41": "1-21"}},
        "tmdb_show:80:s2": {"mal:41467": {"1-13": "1-13"}},
        "tvdb_show:90:s2": {"mal:269": {"1-21": "21-41"}},
    }
    shows = {"tt1": (70, None), "tt2": (None, 80), "tt3": (None, None)}

    async def loaded():
        return maps

    async def series_ids(imdb_id):
        return shows[imdb_id]

    monkeypatch.setattr(episode_maps, "ensure_anibridge", loaded)
    monkeypatch.setattr(cinemeta, "series_ids", series_ids)

    wanted = ["tt5", "tt1:3:12", "tt1:3:13", "tt1:3:23", "tt2:2:5", "tt3:1:1", "tt6", "tg1:1:1:1"]
    assert asyncio.run(episode_maps.mal_video_ids(wanted)) == {
        "tt5": "mal:32281",
        "tt1:3:12": "mal:35760:12",
        "tt1:3:13": "mal:38524:1",  # one TVDB season, a new MyAnimeList entry
        "tt2:2:5": "mal:269:25",
    }


def test_an_anime_without_imdb_id_gets_it_from_tmdb(monkeypatch):
    async def from_kitsu(title, *args, **_):
        return {"title": title, "media_type": "tv", "tmdb_id": {"Toradora": 42916}.get(title), "imdb_id": None}

    async def external_imdb_id(media_type, tmdb_id):
        return "tt1279024" if (media_type, tmdb_id) == ("tv", 42916) else None

    monkeypatch.setattr(entry, "resolve_anime_tv", from_kitsu)
    monkeypatch.setattr(entry.tmdb, "external_imdb_id", external_imdb_id)
    monkeypatch.setattr(entry, "_is_anime_channel", lambda channel: True)
    found = asyncio.run(entry.metadata("Toradora S01E01 1080p.mkv", 1, 2))
    assert found["imdb_id"] == "tt1279024" and "tt1279024" in found["logo"]
    assert asyncio.run(entry.metadata("Unknown S01E01 1080p.mkv", 1, 2))["imdb_id"].startswith("tg")
