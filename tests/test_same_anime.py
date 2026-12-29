import asyncio

import pytest

from Backend.helper.metadata import episode_maps, same_anime
from Backend.helper.metadata.providers import cinemeta


def episodes(*numbers, day="2024-01-01"):
    return [{"season": s, "episode": e, "released": f"{day}T00:00:00.000Z"} for s, e in numbers]


def run(monkeypatch, ids, entries, maps, pages, imdb_pages, ask=same_anime.same_anime):
    async def loaded_entries():
        return entries

    async def loaded_maps():
        return maps

    async def nuvio_page(tt):
        return pages.get(tt, [])

    async def regular_episodes(tt):
        return [(s, e, "2024-01-01", "") for s, e in imdb_pages.get(tt, [])]

    async def series_ids(tt):
        return 8, 7

    async def cached_detail(tt, media_type):
        return {"moviedb_id": int(tt[2:]) * 100}

    monkeypatch.setattr(cinemeta, "cached_detail", cached_detail)
    monkeypatch.setattr(cinemeta, "series_ids", series_ids)
    monkeypatch.setattr(same_anime, "_load_entries", loaded_entries)
    monkeypatch.setattr(same_anime, "_nuvio_page", nuvio_page)
    monkeypatch.setattr(episode_maps, "ensure_anibridge", loaded_maps)
    monkeypatch.setattr(cinemeta, "regular_episodes", regular_episodes)
    return asyncio.run(ask(ids))


def entry(number, tt, movie=False):
    return {"ids": [f"kitsu:{number}", f"mal:{number}"], "imdb": [tt], "movie": movie}


def test_a_second_season_goes_on_in_the_same_season_of_the_page(monkeypatch):
    # IMDb has two seasons where the page of Nuvio has one
    page = episodes((1, 1), (1, 2), (1, 3)) + episodes((1, 4), day="2999-01-01")
    result = run(
        monkeypatch, ["kitsu:2"], [entry(1, "tt1"), entry(2, "tt1"), entry(3, "tt3")],
        {"mal:1": {"tmdb_show:7:s1": {"1-2": "1-2"}}, "mal:2": {"tvdb_show:8:s2": {"1-2": "1-2"}}},
        {"tt1": page}, {"tt1": [(1, 1), (1, 2), (2, 1), (2, 2)]},
    )
    assert result == {
        "entries": [
            {"ids": ["kitsu:1", "mal:1"], "show": "tt1", "episodes": [[1, 1, 1], [2, 1, 2]]},
            {"ids": ["kitsu:2", "mal:2"], "show": "tt1", "episodes": [[1, 1, 3]]},  # the last one did not air yet
        ],
        "shows": {"tt1": [(1, 1), (1, 2), (1, 3)]},
        "tmdb": {"tt1": "tmdb:7"},
    }


def test_a_movie_has_the_id_of_imdb_only_when_it_is_its_own(monkeypatch):
    result = run(
        monkeypatch, ["mal:5", "tt6", "tt9"], [entry(5, "tt5", movie=True), entry(6, "tt6", movie=True), entry(7, "tt6", movie=True)],
        {"mal:1": {}}, {}, {},
    )
    assert [e["ids"] for e in result["entries"]] == [
        ["kitsu:5", "mal:5", "tt5", "tmdb:500"], ["kitsu:6", "mal:6"], ["kitsu:7", "mal:7"],
        ["tt6", "tmdb:600"], ["tt9", "tmdb:900"],
    ]
    assert result["shows"] == {} == result["tmdb"]


def test_a_spin_off_with_the_imdb_id_of_the_main_show_is_not_its_first_episodes(monkeypatch):
    result = run(
        monkeypatch, ["mal:3"], [entry(1, "tt1"), entry(3, "tt1")],
        {"mal:1": {"tmdb_show:7:s1": {"1-2": "1-2"}}, "mal:3": {"tmdb_show:999:s1": {"1-2": "1-2"}}},
        {"tt1": episodes((1, 1), (1, 2))}, {},
    )
    assert [e["episodes"] for e in result["entries"]] == [[[1, 1, 1], [2, 1, 2]], []]


def test_an_episode_on_which_the_sources_disagree_has_no_link(monkeypatch):
    page = episodes((1, 1)) + episodes((1, 2), day="2024-02-01")
    page[0]["title"], page[1]["title"] = "The second story", "The first story"

    async def by_title(_):
        return [(1, 1, "2024-02-01", "The first story"), (1, 2, "2024-01-01", "The second story")]

    ranges = {"1-2": "1-2"}
    run(monkeypatch, [], [entry(1, "tt1")], {"mal:1": {}}, {"tt1": page}, {})
    monkeypatch.setattr(cinemeta, "regular_episodes", by_title)
    for targets, linked in (
        ({"tvdb_show:8:s1": ranges}, [[1, 1, 2], [2, 1, 1]]),
        ({"tvdb_show:8:s1": ranges, "tmdb_show:7:s1": ranges}, []),
    ):
        monkeypatch.setattr(episode_maps, "ensure_anibridge", lambda targets=targets: asyncio.sleep(0, {"mal:1": targets}))
        assert asyncio.run(same_anime.same_anime(["tt1"]))["entries"][0]["episodes"] == linked


def test_ranges_that_join_or_split_episodes():
    joined, split = {"1-10": "1-2|5"}, {"1-3": "1-12|-4"}
    assert [episode_maps._map_through_ranges(n, joined) for n in (1, 5, 6, 10, 11)] == [1, 1, 2, 2, None]
    assert [episode_maps._map_through_ranges(n, split) for n in (1, 2, 3, 4)] == [1, 5, 9, None]


def test_without_the_id_lists_there_is_no_answer(monkeypatch):
    # An empty one would make the app forget the links that it has
    for entries, maps in ([], {"mal:1": {}}), ([entry(1, "tt1")], {}):
        with pytest.raises(ConnectionError):
            run(monkeypatch, ["tt1"], entries, maps, {}, {})


def test_mal_ids_follow_the_numbers_of_the_page(monkeypatch):
    # Season 2 of the page is another anime than season 2 on TVDB
    maps = {
        "mal:1": {"tmdb_show:7:s1": {"1": "1"}}, "mal:2": {"tmdb_show:7:s2": {"1": "1"}},
        "tvdb_show:8:s2": {"mal:1": {"1-9": "21-29"}}, "tvdb_show:8:s1": {"mal:5": {"1": "1"}},
    }
    found = run(
        monkeypatch, ["tt1:2:1", "tt1:2:2", "tt9:1:1"], [entry(1, "tt1"), entry(2, "tt1")],
        maps, {"tt1": episodes((1, 1), (2, 1))}, {}, ask=same_anime.mal_video_ids,
    )
    assert found == {"tt1:2:1": "mal:2:1", "tt9:1:1": "mal:5:1"}
