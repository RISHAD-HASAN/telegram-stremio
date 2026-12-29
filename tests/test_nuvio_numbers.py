"""The number of an episode on the page in Nuvio leads to the right file. Run: python -m pytest tests"""

import asyncio
from datetime import date, timedelta

import pytest

from Backend.helper.metadata import page_numbers

START = date(2020, 1, 1)


def aired(week):
    return str(START + timedelta(weeks=week))


class Library:
    def __init__(self, **shows):
        self.shows = shows

    async def get_media_details(self, imdb_id):
        return self.shows.get(imdb_id)


def show(*episodes):
    """show((season, episode, title, week), ...)"""
    return {"seasons": [{"season_number": s, "episodes": [{"episode_number": e, "title": t, "released": aired(w)}]}
                        for s, e, t, w in episodes]}


def ask(monkeypatch, library, page, season, episode, imdb_id="tt1"):
    async def nuvio_page(_):
        return [{"season": s, "episode": e, "title": t, "released": aired(w)} for s, e, t, w in page]

    async def regular_episodes(_):
        return [(s, e, aired(w), t) for s, e, t, w in imdb]

    imdb = [(1, 1, "", 0), (1, 2, "", 1), (2, 1, "", 60), (2, 2, "", 61)]
    monkeypatch.setattr(page_numbers, "_nuvio_page", nuvio_page)
    monkeypatch.setattr(page_numbers.cinemeta, "regular_episodes", regular_episodes)
    return asyncio.run(page_numbers.library_number(library, imdb_id, season, episode))


TWO_SEASONS = show((1, 1, "One", 0), (1, 2, "Two", 1), (2, 1, "Three", 60), (2, 2, "Four", 61))
ONE_SEASON = [(1, 1, "One", 0), (1, 2, "Two", 1), (1, 3, "Drei", 60), (1, 4, "Four", 63)]


@pytest.mark.parametrize("asked, found", [
    ((1, 2), (1, 2)),
    ((1, 3), (2, 1)),  # by its air date, the title is another translation
    ((1, 4), (2, 2)),  # by its title, the air date is two weeks off
    ((2, 1), (2, 1)),  # a number that Nuvio's page does not have comes from another page
])
def test_two_seasons_are_one_on_the_page(monkeypatch, asked, found):
    assert ask(monkeypatch, Library(tt1=TWO_SEASONS), ONE_SEASON, *asked) == ("tt1", *found)


def test_no_file_instead_of_the_wrong_one(monkeypatch):
    page = [(1, 1, "One", 0), (2, 1, "The sequel", 900)]
    assert ask(monkeypatch, Library(tt1=TWO_SEASONS), page, 2, 1) is None


def test_a_season_that_the_library_has_as_its_own_show(monkeypatch):
    library = Library(tt0434665=TWO_SEASONS, tt14986406=show((1, 1, "The Blood Warfare", 900)))
    page = [*ONE_SEASON, (2, 1, "The Blood Warfare", 900)]
    assert ask(monkeypatch, library, page, 2, 1, "tt0434665") == ("tt14986406", 1, 1)


def test_a_show_that_is_not_on_nuvios_page(monkeypatch):
    assert ask(monkeypatch, Library(tt1=TWO_SEASONS), [], 2, 1) == ("tt1", 2, 1)


def test_what_the_page_does_not_list(monkeypatch):
    library = Library(tt1=show((0, 1, "Special", 5), (1, 1, "One", 0), (1, 2, "Two", 1), (2, 1, "Three", 60), (3, 1, "New", 300)))
    ask(monkeypatch, library, ONE_SEASON, 1, 1)  # sets the pages
    numbers = {(0, 1), (1, 1), (1, 2), (2, 1), (3, 1)}
    # Season 2 is episode 3 of the page, so it is there already
    assert asyncio.run(page_numbers.not_on_page(library, "tt1", numbers)) == {(0, 1), (3, 1)}


def entry(season, episode, title, week, name=""):
    return {"imdb_id": "tt1", "season": season, "episode": episode, "title": title, "released": aired(week), "name": name}


def page_of(*episodes):
    return [{"season": 1, "episode": n, "title": t, "released": aired(w)} for n, (t, w) in enumerate(episodes, 1)]


def match(page, files):
    imdb = [(1, n, "") for n in range(1, len(page) + 1)]
    return [f and (f["season"], f["episode"]) for f in page_numbers.match_page(page, files, imdb)]


def test_two_episodes_do_not_get_the_same_file():
    # "Naruto Shippuden" 327 and 328: the library has the title of 328 at 327
    files = [entry(1, 1, "Kurama", 0), entry(1, 2, "Kyuubi", 0)]
    assert match(page_of(("Nine Tails", 0), ("Kurama", 0)), files) == [(1, 1), (1, 2)]


def test_a_title_finds_its_file_in_spite_of_a_wrong_air_date():
    # "Cowboy Bebop": the page has the order of the first broadcast
    files = [entry(1, 1, "Asteroid Blues", 0), entry(1, 2, "Stray Dog Strut", 0), entry(1, 3, "Honky Tonk Women", 1)]
    page = page_of(("Stray Dog Strut", 0), ("Honky Tonk Women", 1), ("Asteroid Blues", 29))
    assert match(page, files) == [(1, 2), (1, 3), (1, 1)]


def test_an_episode_that_the_library_has_as_a_special():
    files = [entry(1, 1, "To Kyoto", 1), entry(0, 18, "Rossweisse-sensei", 0, "DxD - S00E18 - Holiness Behind the Gym (BD).mkv")]
    assert match(page_of(("Holiness Behind the Gym", 0), ("To Kyoto", 1)), files) == [(0, 18), (1, 1)]


def test_an_episode_without_a_file_stays_without():
    files = [entry(1, 1, "To Kyoto", 1), entry(0, 1, "Short 1", 0, "Show - S00E01 - Short 1.mkv")]
    assert match(page_of(("Holiness Behind the Gym", 0), ("To Kyoto", 1)), files) == [None, (1, 1)]
