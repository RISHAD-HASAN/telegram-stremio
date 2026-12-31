"""What a file name is read as: film or episode, title, numbers. Run: python -m pytest tests"""

import asyncio

import pytest

from Backend.helper.metadata import entry
from Backend.helper.metadata.plan import plan_media
from Backend.helper.name_cleaning import clean_filename


def read(name):
    """(title, season, episode, year), plus the piece number or the range if there is one."""
    plan = plan_media(clean_filename(name))
    extra = ()
    if plan["part_number"]:
        extra = (f"piece {plan['part_number']}",)
    elif plan["combined"]:
        extra = (f"{plan['combined']['start']}-{plan['combined']['end']}",)
    return (plan["title"], plan["season"], plan["episode"], plan["year"], *extra)


@pytest.mark.parametrize("name, expected", [
    # Films with a number
    ("Toy Story 3 (2010) 1080p.mkv", ("Toy Story 3", None, None, 2010)),
    ("Shrek.2.2004.1080p.mkv", ("Shrek 2", None, None, 2004)),
    ("Pushpa 2 The Rule 2024 1080p.mkv", ("Pushpa 2 The Rule", None, None, 2024)),
    ("Rocky III 1982 1080p.mkv", ("Rocky III", None, None, 1982)),
    ("The Godfather Part II (1974) 1080p.mkv", ("The Godfather Part II", None, None, 1974)),
    ("Final Fantasy VII Advent Children 2005 1080p.mkv", ("Final Fantasy VII Advent Children", None, None, 2005)),
    ("Harry Potter and the Deathly Hallows Part 2 2011 1080p.mkv",
     ("Harry Potter and the Deathly Hallows Part 2", None, None, 2011)),
    # Hyphens
    ("Spider-Man No Way Home 2021 1080p.mkv", ("Spider-Man No Way Home", None, None, 2021)),
    ("Ant-Man.and.the.Wasp.2018.1080p.mkv", ("Ant-Man and the Wasp", None, None, 2018)),
    ("WALL-E (2008) 1080p.mkv", ("WALL-E", None, None, 2008)),
    # A season and its episode are not a range
    ("Attack on Titan Season 3 - Episode 12 1080p.mkv", ("Attack on Titan", 3, 12, None)),
    ("[Group] Attack on Titan S02 - 05 (1080p).mkv", ("Attack on Titan", 2, 5, None)),
    # A season without an episode
    ("Loki S02 1080p.mkv", ("Loki", 2, 1, None, "None-None")),
    ("Loki.S02.1080p.WEB-DL.mkv", ("Loki", 2, 1, None, "None-None")),
    ("Attack on Titan Season 02.mkv", ("Attack on Titan", 2, 1, None, "None-None")),
    ("Friends S10 1080p.mkv", ("Friends", 10, 1, None, "None-None")),
    ("Loki S02 DDP 5.1 1080p.mkv", ("Loki", 2, 1, None, "None-None")),
    # Other season words with an episode
    ("Overlord III - 08 1080p.mkv", ("Overlord", 3, 8, None)),
    ("Overlord III - 08 (2018) 1080p.mkv", ("Overlord", 3, 8, 2018)),
    ("Spy x Family Cour 2 - 01 1080p.mkv", ("Spy x Family", 2, 1, None)),
    ("Spy x Family Cour 2 - 05 1080p.mkv", ("Spy x Family", 2, 5, None)),
    ("Mushoku Tensei 2nd Season Episode 05 1080p.mkv", ("Mushoku Tensei", 2, 5, None)),
    ("Dr Stone Part 2 - 13 1080p.mkv", ("Dr Stone", 2, 13, None)),
    ("Friends.S02.05.1080p.mkv", ("Friends", 2, 5, None)),
    # Every episode listed
    ("Friends.S01E01E02.1080p.mkv", ("Friends", 1, 1, None, "1-2")),
    ("Friends S01E01-E02-E03 1080p.mkv", ("Friends", 1, 1, None, "1-3")),
    ("Naruto #45 1080p.mkv", ("Naruto", None, 45, None)),
    # Years and languages
    ("2012 (2009) 1080p.mkv", ("2012", None, None, 2009)),
    ("1917.2019.1080p.BluRay.mkv", ("1917", None, None, 2019)),
    ("2001 A Space Odyssey (1968) 1080p.mkv", ("2001 A Space Odyssey", None, None, 1968)),
    ("Wonder.Woman.1984.2020.1080p.mkv", ("Wonder Woman 1984", None, None, 2020)),
    ("Animal 2023 Hindi 1080p.mkv", ("Animal", None, None, 2023)),
    # Text around the title
    ("Studio Ghibli - Spirited Away 1080p.mkv", ("Spirited Away", None, None, None)),
    ("Loki.S01.E03.1080p.mkv", ("Loki", 1, 3, None)),
    ("Elite Temporada 1 Episodio 3 1080p.mkv", ("Elite", 1, 3, None)),
])
def test_names_that_were_read_wrongly(name, expected):
    assert read(name) == expected


@pytest.mark.parametrize("name, expected", [
    ("One Piece 1223 720p.mkv", ("One Piece", None, 1223, None)),
    ("[Judas] One Piece - 1172.mkv", ("One Piece", None, 1172, None)),
    ("One Piece - 1172 (2024) 1080p.mkv", ("One Piece", None, 1172, 2024)),
    ("One Piece 1015 (2022) 1080p.mkv", ("One Piece", None, 1015, 2022)),
    ("Bleach 366 2012 720p.mkv", ("Bleach", None, 366, 2012)),
    ("Naruto Shippuden 500 [2017] 1080p.mkv", ("Naruto Shippuden", None, 500, 2017)),
    ("Bleach 001 The Day I Became A Shinigami.mkv", ("Bleach", None, 1, None)),
    ("[Raze] Sakamoto Days 11 x265 10bit 143.8561fps.mkv", ("Sakamoto Days", None, 11, None)),
    ("Fruits Basket 2019 12 1080p.mkv", ("Fruits Basket", None, 12, 2019)),
    ("Hunter x Hunter (2011) - 05 1080p.mkv", ("Hunter x Hunter", None, 5, 2011)),
    ("91 Days 01v2 (BDRip 1080p x264 FLACx2).mkv", ("91 Days", None, 1, None)),
    ("Kaguya-sama wa Kokurasetai - 05 1080p.mkv", ("Kaguya-sama wa Kokurasetai", None, 5, None)),
    ("Suzume-GRP.mkv", ("Suzume", None, None, None)),
    ("Blade Runner 2049 (2017) 1080p.mkv", ("Blade Runner 2049", None, None, 2017)),
    ("Tonikaku Kawaii 2nd Season - 06 1080p.mkv", ("Tonikaku Kawaii", 2, 6, None)),
    ("Friends S2 05 1080p.mkv", ("Friends", 2, 5, None)),
    ("Friends S02E01 - 021 - Title 1080p.mkv", ("Friends", 2, 1, None)),
    ("Friends S01E01-E04 1080p.mkv", ("Friends", 1, 1, None, "1-4")),
    ("Naruto - 012-015 1080p.mkv", ("Naruto", 1, 12, None, "12-15")),
    ("Movie Name (2010) #hindi #2023 1080p.mkv", ("Movie Name", None, None, 2010)),
    ("Inception (2010) Part 2 1080p.mkv", ("Inception", None, None, 2010, "piece 2")),
    ("Inception.2010.part01.mkv", ("Inception", None, None, 2010, "piece 1")),
    ("Inception.2010.1080p.mkv.002", ("Inception", None, None, 2010, "piece 2")),
])
def test_names_that_stay_as_they_are(name, expected):
    assert read(name) == expected


@pytest.mark.parametrize("name, found, title", [
    ("Toy Story 3 1080p.mkv", "Toy Story 3", "Toy Story 3"),
    ("300 (2006) 1080p.mkv", "300", "300"),
    ("Fahrenheit 451 (2018) 1080p.mkv", "Fahrenheit 451", "Fahrenheit 451"),
    ("One Piece 1223 1080p.mkv", "One Piece Film Red", None),  # an unknown episode is not some film
    ("One Piece - 3 1080p.mkv", "One Piece 3", None),
])
def test_an_unknown_episode_can_be_a_film(monkeypatch, name, found, title):
    async def nothing(*args, **kwargs):
        return None

    async def film(*args, **kwargs):
        return {"title": found, "media_type": "movie", "imdb_id": "tt0435761", "tmdb_id": 10193}

    monkeypatch.setattr(entry, "resolve_anime_tv", nothing)
    monkeypatch.setattr(entry, "resolve_series", nothing)
    monkeypatch.setattr(entry, "resolve_movie", film)
    result = asyncio.run(entry.resolve_name(clean_filename(name), 1, 1, anime_channel=False, encoded_string="x"))
    assert (result or {}).get("title") == title


@pytest.mark.parametrize("name, cleaned", [
    ("Матрица.mp4", "unknown_file"),  # else the title would be "mp4", which is a real film
    ("Матрица 1999.mp4", "unknown_file"),  # ... or "1999"
    ("Матрица (1999) 1080p BluRay x264.mkv", "unknown_file"),
    ("Сериал S01E05 WEB-DL.mkv", "unknown_file"),
    ("Матрица The Matrix 1999.mkv", "The Matrix 1999.mkv"),
    ("Amélie 2001.mkv", "Amelie 2001.mkv"),
    ("1917.mkv", "1917.mkv"),
    ("Heat.mkv", "Heat.mkv"),
])
def test_what_is_left_of_a_title_in_another_alphabet_is_no_title(name, cleaned):
    assert clean_filename(name) == cleaned
