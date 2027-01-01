"""A special named "Show.S00E05.Title" gets the number its title has on the IMDb page. Run: python -m pytest tests"""

import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

from Backend.helper import subtitles
from Backend.helper.metadata import entry, resolvers
from Backend.helper.metadata.common import logo_from_imdb
from Backend.helper.metadata.providers import cinemeta
from Backend.helper.name_cleaning import clean_filename

SHOW = "Paper Lantern Club"
PAGE = [(1, "Tea at Midnight"), (2, "The Long Ferry (1)"), (3, "The Long Ferry (2)"), (4, "Copper Moon"),
        (5, "Making of Silver Rain"), (6, "Paper Lantern Club: Snow Day"), (7, "Encore Night"),
        (8, "Encore Night"), (9, "Salt & Café")]
CINEMETA = ("season_zero_titles", "cached_season", "safe_search", "cached_detail", "regular_episodes")


def special(title, show="Paper.Lantern.Club.(2020)", marker="S00E05"):
    return f"{show}.{marker}.{title}.1080p.WEB-DL.x264.mkv"


COPPER = special("Copper.Moon")


def texts(number):
    return {"title": f"Page title {number}", "plot": f"Plot {number}", "image": f"image-{number}",
            "released": f"2020-02-{number:02d}"}


def fake(monkeypatch, page=PAGE, found_show=SHOW, found_year=2020, found_id="tt1234567"):
    """Fake Cinemeta; returns the calls made to it."""
    calls = []

    async def season_zero_titles(imdb_id):
        calls.append(("titles", imdb_id))
        return list(page)

    async def cached_season(imdb_id, season, episode):
        calls.append(("season", imdb_id, season, episode))
        return texts(episode)

    async def safe_search(title, type_, year=None):
        calls.append(("search", title))
        return found_id

    async def cached_detail(imdb_id, media_type):
        calls.append(("detail", imdb_id))
        return {"title": found_show, "releaseDetailed": {"year": found_year}}

    async def regular_episodes(imdb_id):
        return []

    for f in (season_zero_titles, cached_season, safe_search, cached_detail, regular_episodes):
        monkeypatch.setattr(cinemeta, f.__name__, f)
    return calls


def broken(monkeypatch, *names):
    async def fail(*args, **kwargs):
        raise OSError("Cinemeta is down")

    for name in names:
        monkeypatch.setattr(cinemeta, name, fail)


def on_page(name, imdb_id="tt1234567", show=SHOW):
    return asyncio.run(resolvers.special_on_page(clean_filename(name), imdb_id, show))


# special_on_page

@pytest.mark.parametrize("title, expected", [
    ("Copper.Moon", (4, "Copper Moon")),
    ("copper.moon", (4, "Copper Moon")),
    ("The.Copper.Moon", (4, "Copper Moon")),  # an article
    ("The.Long.Ferry.(1)", (2, "The Long Ferry (1)")),
    ("The.Long.Ferry.(2)", (3, "The Long Ferry (2)")),
    ("Snow.Day", (6, "Paper Lantern Club: Snow Day")),  # show name on the page only
    ("Paper.Lantern.Club.Snow.Day", (6, "Paper Lantern Club: Snow Day")),  # on both
    ("Paper.Lantern.Club.Copper.Moon", (4, "Copper Moon")),  # in the file only
    ("Salt.and.Cafe", (9, "Salt & Café")),
    ("Salt.&.Café", (9, "Salt & Café")),
    ("Silver.Rain", None),
    ("Encore.Night", None),  # two entries with this title
    ("Kupfermond", None),
    ("The.Long.Ferry", None),
    ("Copper.Moon.Extended", None),
])
def test_the_title_picks_the_page_entry(monkeypatch, title, expected):
    fake(monkeypatch)
    assert on_page(special(title)) == expected


@pytest.mark.parametrize("name", [
    special("Copper.Moon", marker="S00E02"),  # the number in the name does not count
    "Paper Lantern Club (2020) S00E05 Copper Moon 1080p WEB-DL.mkv",
    special("tt1234567.Copper.Moon"),
    special("Copper.Moon.tt1234567"),
    "[Group] Paper Lantern Club (2020) S00E05 Copper Moon 1080p.mkv",
    "(Group) Paper Lantern Club (2020) S00E05 Copper Moon 1080p.mkv",
])
def test_other_ways_to_write_the_name(monkeypatch, name):
    fake(monkeypatch)
    assert on_page(name) == (4, "Copper Moon")


@pytest.mark.parametrize("page_title, file_title", [
    ("The Baker's Secret: A Dawn", "Bakers.Secret.Dawn"),
    ("Déjà Vu at the Harbour", "Deja.Vu.at.the.Harbour"),
    ("Baker’s Secret", "Baker's.Secret"),
])
def test_punctuation_accents_and_articles_make_no_difference(monkeypatch, page_title, file_title):
    fake(monkeypatch, page=[(3, page_title)])
    assert on_page(special(file_title)) == (3, page_title)


@pytest.mark.parametrize("title, expected", [
    ("Lost.Kite.Part.1", (1, "Lost Kite Part 1")),
    ("Lost.Kite.Part.2", (2, "Lost Kite Part 2")),
    ("Lost.Kite", None),
    ("Lost.Kite.Part.3", None),
])
def test_numbered_parts_are_told_apart(monkeypatch, title, expected):
    fake(monkeypatch, page=[(1, "Lost Kite Part 1"), (2, "Lost Kite Part 2")])
    assert on_page(special(title)) == expected


def test_a_making_of_does_not_take_the_place_of_the_special(monkeypatch):
    fake(monkeypatch, page=[(1, "Making of The Seven Silver Lanterns over Quiet Harbour")])
    assert on_page(special("The.Seven.Silver.Lanterns.over.Quiet.Harbour")) is None


@pytest.mark.parametrize("name, imdb_id", [
    ("Paper Lantern Club - S00E05 - Copper Moon.mkv", "tt1234567"),
    ("Paper Lantern Club SP1.mkv", "tt1234567"),
    ("Paper Lantern Club OVA - Copper Moon.mkv", "tt1234567"),
    ("Paper Lantern Club - 05.5 - S00E01 - Copper Moon.mkv", "tt1234567"),
    ("S00E05.Copper.Moon.mkv", "tt1234567"),
    ("[Group] S00E05 Copper Moon.mkv", "tt1234567"),
    ("[Group][BD] S00E05 Copper Moon.mkv", "tt1234567"),
    ("(Group) S00E05 Copper Moon.mkv", "tt1234567"),
    ("[Group].(BD).S00E05.Copper.Moon.mkv", "tt1234567"),
    ("Paper.Lantern.Club.S00E05.mkv", "tt1234567"),
    ("Paper.Lantern.Club.S00E05.1080p.mkv", "tt1234567"),
    (special("Special.2"), "tt1234567"),
    (special("Episode.5"), "tt1234567"),
    (special("Copper.Moon", marker="S01E05"), "tt1234567"),
    (special("Copper.Moon", marker="S00E05E06"), "tt1234567"),
    (COPPER, "tg12345"),
    (COPPER, ""),
])
def test_other_names_are_left_alone_without_a_request(monkeypatch, name, imdb_id):
    calls = fake(monkeypatch)
    assert on_page(name, imdb_id) is None
    assert calls == []


@pytest.mark.parametrize("title, expected", [
    ("Snow.Day", (6, "Paper Lantern Club: Snow Day")),
    ("Copper.Moon", (4, "Copper Moon")),
])
def test_a_year_in_the_show_title_does_not_stop_a_match(monkeypatch, title, expected):
    fake(monkeypatch)
    assert on_page(special(title), show="Paper Lantern Club (2020)") == expected


@pytest.mark.parametrize("show", ["Paper Lantern Club 2020", "Paper (2020) Lantern Club"])
def test_only_a_year_tag_at_the_end_is_dropped(monkeypatch, show):
    fake(monkeypatch)
    assert on_page(special("Snow.Day"), show=show) is None


def test_an_empty_page_gives_nothing(monkeypatch):
    fake(monkeypatch, page=[])
    assert on_page(COPPER) is None


def test_cinemeta_down_gives_nothing_and_one_warning(monkeypatch):
    warnings = []
    monkeypatch.setattr(resolvers.LOGGER, "warning", lambda *args: warnings.append(args))
    broken(monkeypatch, "season_zero_titles")
    assert on_page(COPPER) is None
    assert len(warnings) == 1


def test_a_cancelled_lookup_stays_cancelled(monkeypatch):
    async def cancelled(imdb_id):
        raise asyncio.CancelledError

    monkeypatch.setattr(cinemeta, "season_zero_titles", cancelled)
    with pytest.raises(asyncio.CancelledError):
        on_page(COPPER)


# New files, through entry.resolve_name

def resolve(monkeypatch, name, anime=False, imdb_id="tt1234567", season=None, logo="logo"):
    """resolve_name with resolvers that file every name under the number it has."""
    async def found(title, number_season, episode, encoded_string, *args, **kwargs):
        return {"media_type": "tv", "imdb_id": kwargs.get("default_id") or imdb_id,
                "tmdb_id": 77 if imdb_id else None, "title": SHOW, "logo": logo, "quality": "1080p",
                "encoded_string": encoded_string, "season_number": number_season, "episode_number": episode,
                "episode_title": "Old title", "episode_overview": "Old plot", "episode_backdrop": "old-image",
                "episode_released": "2020-01-05", "absolute_episode": 5}

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(entry, "resolve_series", found)
    monkeypatch.setattr(entry, "resolve_anime_tv", found)
    for other in ("resolve_titled_special", "resolve_movie", "resolve_anime_movie"):
        monkeypatch.setattr(entry, other, nothing)
    monkeypatch.setattr(entry.tmdb, "external_imdb_id", nothing)
    return asyncio.run(entry.resolve_name(clean_filename(name), 1, 2, anime_channel=anime, encoded_string="x"))


def placed(result):
    return tuple(result[k] for k in ("season_number", "episode_number", "episode_title", "episode_overview",
                                     "episode_backdrop", "episode_released"))


ENTRY_4 = (0, 4, "Copper Moon", "Plot 4", "image-4", "2020-02-04")
AS_BEFORE = (0, 5, "Old title", "Old plot", "old-image", "2020-01-05")


@pytest.mark.parametrize("name, anime", [
    (COPPER, False),
    (COPPER, True),
    (special("Copper.Moon", show="Paper.Lantern.Club.(2020).tt1234567"), False),
    (special("Copper.Moon.tt1234567"), False),
    (special("Copper.Moon", show="Paper.Lantern.Club.(2020).tt1234567"), True),
    (special("Copper.Moon.tt1234567"), True),
])
def test_a_new_file_gets_the_number_and_texts_of_the_page(monkeypatch, name, anime):
    fake(monkeypatch)
    result = resolve(monkeypatch, name, anime=anime)
    assert placed(result) == ENTRY_4
    assert result["imdb_id"] == "tt1234567"
    assert result["absolute_episode"] is None


@pytest.mark.parametrize("year", [2020, 2021, 0])
def test_anime_channel_without_an_id_looks_the_show_up(monkeypatch, year):
    fake(monkeypatch, found_year=year)
    result = resolve(monkeypatch, COPPER, anime=True, imdb_id=None)
    assert placed(result) == ENTRY_4
    assert result["imdb_id"] == "tt1234567"


@pytest.mark.parametrize("given, expected", [
    ("", logo_from_imdb("tt1234567")),
    (None, logo_from_imdb("tt1234567")),
    ("provider-logo", "provider-logo"),
])
def test_the_logo_of_a_looked_up_show(monkeypatch, given, expected):
    fake(monkeypatch)
    result = resolve(monkeypatch, COPPER, anime=True, imdb_id=None, logo=given)
    assert result["imdb_id"] == "tt1234567"
    assert result["logo"] == expected


@pytest.mark.parametrize("cinemeta_says", [
    {"found_show": "Iron Orchard"},
    {"found_year": 2030},
    {"found_year": 2022},
    {"page": [(1, "Tea at Midnight")]},
    {"found_id": None},
])
def test_anime_channel_without_an_id_does_not_guess(monkeypatch, cinemeta_says):
    fake(monkeypatch, **cinemeta_says)
    result = resolve(monkeypatch, COPPER, anime=True, imdb_id=None)
    assert result["imdb_id"].startswith("tg")
    assert placed(result) == AS_BEFORE


def test_a_right_number_keeps_texts_and_gets_the_page_title(monkeypatch):
    calls = fake(monkeypatch)
    result = resolve(monkeypatch, special("Copper.Moon", marker="S00E04"))
    assert placed(result) == (0, 4, "Copper Moon", "Old plot", "old-image", "2020-01-05")
    assert result["absolute_episode"] == 5
    assert not [c for c in calls if c[0] == "season"]


def test_a_page_without_texts_leaves_none_of_the_old_ones(monkeypatch):
    fake(monkeypatch)

    async def cached_season(imdb_id, season, episode):
        return {}

    monkeypatch.setattr(cinemeta, "cached_season", cached_season)
    assert placed(resolve(monkeypatch, COPPER)) == (0, 4, "Copper Moon", "", "", "")


@pytest.mark.parametrize("failing", [CINEMETA, ("cached_season",)])
@pytest.mark.parametrize("anime", [False, True])
def test_cinemeta_down_keeps_the_file_as_it_was(monkeypatch, failing, anime):
    fake(monkeypatch)
    broken(monkeypatch, *failing)
    result = resolve(monkeypatch, COPPER, anime=anime)
    assert placed(result) == AS_BEFORE
    assert result["absolute_episode"] == 5


@pytest.mark.parametrize("name", [
    special("Kupfermond"),
    "Paper Lantern Club - S00E05 - Copper Moon.mkv",
    special("Copper.Moon", marker="S01E05"),
])
def test_other_files_keep_their_number(monkeypatch, name):
    fake(monkeypatch)
    result = resolve(monkeypatch, name)
    assert result["episode_number"] == 5
    assert result["episode_title"] != "Copper Moon"


def test_a_combined_file_is_not_looked_up(monkeypatch):
    calls = fake(monkeypatch)
    result = resolve(monkeypatch, special("Copper.Moon", marker="S00E05E06"))
    assert result["episode_title"] != "Copper Moon"
    assert calls == []


def test_parts_of_a_split_file_stay_together(monkeypatch):
    fake(monkeypatch)
    first, second = (resolve(monkeypatch, f"{COPPER}.00{n}") for n in (1, 2))
    assert placed(first) == placed(second) == ENTRY_4
    assert first["group_key"] and first["group_key"] == second["group_key"]
    assert (first["part_number"], second["part_number"]) == (1, 2)


# Subtitles

@pytest.mark.parametrize("name, episode", [
    ("Paper.Lantern.Club.(2020).S00E05.Copper.Moon.1080p.English.srt", 4),
    ("Paper.Lantern.Club.(2020).S00E05.Kupfermond.1080p.English.srt", 5),
    ("Paper.Lantern.Club.(2020).S01E05.Copper.Moon.1080p.English.srt", 5),
])
def test_a_subtitle_gets_the_number_of_its_video(monkeypatch, name, episode):
    fake(monkeypatch)
    collection = AsyncMongoMockClient()["tracking"]["subtitles"]

    async def metadata(title, season, number, *args):
        return {"imdb_id": "tt1234567", "media_type": "tv", "title": SHOW}

    async def encode(data):
        return "x"

    monkeypatch.setattr(subtitles, "fetch_tv_metadata", metadata)
    monkeypatch.setattr(subtitles, "encode_string", encode)
    monkeypatch.setattr(subtitles, "db", type("Db", (), {"dbs": {"tracking": {"subtitles": collection}}})())

    async def run():
        assert await subtitles.ingest_subtitle(name, 1, 2)
        return await collection.find_one({})

    assert asyncio.run(run())["episode"] == episode
