"""An episode gets the number that its IMDb page has, which the player asks for. Run: python -m pytest tests"""

import asyncio

import pytest

from Backend.helper.metadata import entry


def page(*seasons):
    """Weekly episodes from 2020-01-01 on: page((1, 2), (2, 1)) has two episodes in season 1 and one in season 2."""
    from datetime import date, timedelta
    numbers = [(s, e + 1) for s, count in seasons for e in range(count)]
    return [(s, e, str(date(2020, 1, 1) + timedelta(weeks=i)), "") for i, (s, e) in enumerate(numbers)]


def number(monkeypatch, episodes, **result):
    async def regular_episodes(imdb_id):
        return episodes

    async def cached_season(imdb_id, season, episode):
        return {"title": f"Name of {season}x{episode}", "released": "2020-01-01"}

    async def resolve_series(title, season, episode, encoded, quality=None, default_id=None):
        return {"imdb_id": default_id, "title": "Own page", "season_number": season, "episode_number": episode}

    monkeypatch.setattr(entry.cinemeta, "regular_episodes", regular_episodes)
    monkeypatch.setattr(entry.cinemeta, "cached_season", cached_season)
    monkeypatch.setattr(entry, "resolve_series", resolve_series)
    return asyncio.run(entry._number_as_on_page(
        {"media_type": "tv", "imdb_id": "tt1", "title": "Show", "encoded_string": "x", "kitsu_id": 244, **result}))


@pytest.mark.parametrize("season, episode, absolute, released, expected", [
    (2, 1, 3, "2020-01-15", (1, 3)),   # the page cuts the seasons elsewhere
    (1, 2, 2, "2020-01-08", (1, 2)),   # the same number
    (2, 1, 1, "2020-01-01", (2, 1)),   # counts from the start of season 2, whatever the air date
    (3, 1, 2, "2020-01-22", (3, 1)),   # counts from another season on
    (2, 1, 1, "", (2, 1)),             # nothing tells which one it is
    (2, 1, None, "2020-01-15", (2, 1)),
    (2, 1, 99, "2020-01-15", (2, 1)),
])
def test_the_air_date_decides(monkeypatch, season, episode, absolute, released, expected):
    found = number(monkeypatch, page((1, 3) if season < 3 else (1, 2), (2, 1), (3, 1)), season_number=season, episode_number=episode,
                   absolute_episode=absolute, episode_released=released, episode_title="Real name")
    assert (found["season_number"], found["episode_number"], found["episode_title"]) == (*expected, "Real name")


def test_seasons_named_after_decades(monkeypatch):
    found = number(monkeypatch, page((1940, 46), (1950, 68)), season_number=1, episode_number=47,
                   absolute_episode=47, episode_title="S01E47")
    assert (found["season_number"], found["episode_number"], found["episode_title"]) == (1950, 1, "Name of 1950x1")


def test_a_season_with_its_own_page_leaves_the_show(monkeypatch):
    found = number(monkeypatch, page((1, 13), (2, 13)), imdb_id="tt0434665", season_number=17, episode_number=17)
    assert (found["imdb_id"], found["season_number"], found["episode_number"]) == ("tt14986406", 2, 4)
    assert found["kitsu_id"] is None and found["encoded_string"] == "x"
