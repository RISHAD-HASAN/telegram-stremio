import asyncio

from Backend.helper.metadata import entry, episode_maps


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


def test_ranges_that_join_or_split_episodes():
    joined, split = {"1-10": "1-2|5"}, {"1-3": "1-12|-4"}
    assert [episode_maps._map_through_ranges(n, joined) for n in (1, 5, 6, 10, 11)] == [1, 1, 2, 2, None]
    assert [episode_maps._map_through_ranges(n, split) for n in (1, 2, 3, 4)] == [1, 5, 9, None]
