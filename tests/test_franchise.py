"""Franchise orders: what a saved order plays, what the automatic ones play, and what detection keeps."""

from datetime import datetime

import pytest

from Backend.helper import franchise as fr
from Backend.helper.franchise import FranchiseError

NOW = datetime(2026, 1, 1)


def stream(name, quality="1080p", dead=False):
    record = {"id": name, "name": f"{name}.mkv", "quality": quality, "size": "1 GB"}
    if dead:
        record["is_dead"] = True
    return record


def series(tmdb_id, title, seasons, **extra):
    """seasons: {season number: [(episode number, air date or None), ...]}"""
    return {
        "tmdb_id": tmdb_id, "media_type": "tv", "db_index": 1, "title": title,
        "seasons": [
            {"season_number": number, "episodes": [
                {"episode_number": ep, "title": f"{title} {number}x{ep}", "released": date,
                 "telegram": [stream(f"{tmdb_id}-{number}-{ep}"), stream(f"{tmdb_id}-{number}-{ep}-sd", "480p")]}
                for ep, date in episodes
            ]}
            for number, episodes in seasons.items()
        ],
        **extra,
    }


def movie(tmdb_id, title, year=None, **extra):
    return {"tmdb_id": tmdb_id, "media_type": "movie", "db_index": 1, "title": title, "release_year": year,
            "telegram": [stream(f"movie-{tmdb_id}", "720p")], **extra}


def member(doc, **extra):
    return {"media_type": doc["media_type"], "tmdb_id": doc["tmdb_id"], "db_index": 1, "title": doc["title"], **extra}


def docs_of(*docs):
    return {(d["media_type"], d["tmdb_id"]): d for d in docs}


def keys(items):
    return [(i["tmdb_id"], i["season"], i["episode"]) for i in items]


@pytest.fixture
def naruto():
    show = series(1, "Naruto", {1: [(1, "2002-10-03"), (2, "2002-10-10"), (3, "2004-09-01")], 0: [(1, "2003-05-24")]})
    film = movie(2, "Naruto the Movie", 2004)
    sequel = series(3, "Shippuden", {1: [(1, "2007-02-15"), (2, None)]})
    franchise = {
        "_id": "anilist-20", "name": "Naruto", "default_order": "recommended", "orders": {},
        "members": [member(show, start_date="2002-10-03"), member(film, start_date="2004-08-21"), member(sequel, start_date="2007-02-15")],
    }
    return franchise, docs_of(show, film, sequel)


# ----- entries -----

def test_entries_are_checked_before_they_are_stored():
    entries = fr.normalize_entries([
        {"kind": "title", "media_type": "series", "tmdb_id": "5"},
        {"kind": "episode", "media_type": "tv", "tmdb_id": 5, "season": "1", "episode": 2},
        {"kind": "range", "media_type": "tv", "tmdb_id": 5, "from_season": 1, "from_episode": 3, "to_season": 2, "to_episode": 1},
    ])
    assert [e["kind"] for e in entries] == ["title", "episode", "range"]
    assert entries[0]["media_type"] == "tv" and entries[0]["tmdb_id"] == 5
    assert (entries[1]["season"], entries[1]["episode"]) == (1, 2)


@pytest.mark.parametrize("bad", [
    {"kind": "range", "media_type": "movie", "tmdb_id": 1},
    {"kind": "episode", "media_type": "tv", "tmdb_id": 1},
    {"kind": "range", "media_type": "tv", "tmdb_id": 1, "from_season": 2, "from_episode": 1, "to_season": 1, "to_episode": 1},
    {"kind": "nonsense", "media_type": "tv", "tmdb_id": 1},
    {"kind": "title", "media_type": "tv"},
    "not an entry",
])
def test_a_bad_entry_is_refused(bad):
    with pytest.raises(FranchiseError):
        fr.normalize_entries([bad])


def test_entries_must_be_a_list():
    with pytest.raises(FranchiseError):
        fr.normalize_entries({"kind": "title"})


# ----- the automatic recommended order -----

def test_the_automatic_order_plays_whole_titles_with_specials_after_their_series(naruto):
    franchise, docs = naruto
    order = fr.resolve_order(franchise, None, docs)
    assert order["used"] == "recommended" and not order["curated"] and not order["fallback"]
    assert keys(order["items"]) == [
        (1, 1, 1), (1, 1, 2), (1, 1, 3), (1, 0, 1),
        (2, None, None),
        (3, 1, 1), (3, 1, 2),
    ]
    assert order["problems"] == [] and order["unplaced"] == []


# ----- a saved order -----

def test_a_saved_order_can_put_a_movie_between_two_episodes(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "recommended", [
        {"kind": "range", "media_type": "tv", "tmdb_id": 1, "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 2},
        {"kind": "title", "media_type": "movie", "tmdb_id": 2},
        {"kind": "episode", "media_type": "tv", "tmdb_id": 1, "season": 1, "episode": 3},
        {"kind": "title", "media_type": "tv", "tmdb_id": 3},
    ], docs, NOW)
    order = fr.resolve_order(franchise, "recommended", docs)
    assert order["curated"] is True
    assert keys(order["items"]) == [(1, 1, 1), (1, 1, 2), (2, None, None), (1, 1, 3), (3, 1, 1), (3, 1, 2)]
    assert order["problems"] == []


def test_a_whole_title_after_single_episodes_means_the_rest_of_it(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "custom", [
        {"kind": "episode", "media_type": "tv", "tmdb_id": 1, "season": 1, "episode": 3},
        {"kind": "title", "media_type": "tv", "tmdb_id": 1},
    ], docs, NOW)
    order = fr.resolve_order(franchise, "custom", docs)
    assert keys(order["items"]) == [(1, 1, 3), (1, 1, 1), (1, 1, 2)]
    assert order["problems"] == []


def test_an_episode_placed_twice_plays_once_and_is_reported(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "custom", [
        {"kind": "title", "media_type": "tv", "tmdb_id": 1},
        {"kind": "episode", "media_type": "tv", "tmdb_id": 1, "season": 1, "episode": 2},
    ], docs, NOW)
    order = fr.resolve_order(franchise, "custom", docs)
    assert keys(order["items"]) == [(1, 1, 1), (1, 1, 2), (1, 1, 3)]
    assert [(p["type"], p["entry"]) for p in order["problems"]] == [("duplicate", 1)]


def test_a_saved_order_reports_what_is_gone(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "custom", [
        {"kind": "episode", "media_type": "tv", "tmdb_id": 1, "season": 7, "episode": 7},
        {"kind": "title", "media_type": "movie", "tmdb_id": 2},
        {"kind": "title", "media_type": "tv", "tmdb_id": 3},
    ], docs, NOW)
    docs[("movie", 2)] = None                                              # deleted from the library
    docs[("tv", 3)]["seasons"][0]["episodes"][0]["telegram"] = []           # no file
    docs[("tv", 3)]["seasons"][0]["episodes"][1]["telegram"] = [stream("gone", dead=True)]  # message removed
    order = fr.resolve_order(franchise, "custom", docs)
    assert order["items"] == []
    assert sorted(p["type"] for p in order["problems"]) == ["missing_episode", "missing_media", "no_streams", "removed"]
    assert "Naruto the Movie" in next(p["detail"] for p in order["problems"] if p["type"] == "missing_media")


def test_a_saved_order_names_the_titles_it_leaves_out(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "recommended", [{"kind": "title", "media_type": "tv", "tmdb_id": 1}], docs, NOW)
    order = fr.resolve_order(franchise, None, docs)
    assert [(u["media_type"], u["tmdb_id"]) for u in order["unplaced"]] == [("movie", 2), ("tv", 3)]


def test_an_order_that_was_never_saved_falls_back_and_says_so(naruto):
    franchise, docs = naruto
    order = fr.resolve_order(franchise, "chronological", docs)
    assert order["order"] == "chronological" and order["used"] == "recommended" and order["fallback"] is True
    assert "chronological" in order["notice"]
    assert len(order["items"]) == 7


def test_the_default_order_is_the_one_the_franchise_names(naruto):
    franchise, docs = naruto
    franchise["default_order"] = "release"
    assert fr.resolve_order(franchise, None, docs)["used"] == "release"
    assert fr.resolve_order(franchise, "default", docs)["used"] == "release"


def test_an_unknown_order_is_refused(naruto):
    franchise, docs = naruto
    with pytest.raises(FranchiseError):
        fr.resolve_order(franchise, "alphabetical", docs)


def test_the_release_order_cannot_be_saved_over(naruto):
    franchise, docs = naruto
    with pytest.raises(FranchiseError):
        fr.save_order(franchise, "release", [], docs, NOW)


def test_resetting_brings_the_automatic_order_back(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "recommended", [{"kind": "title", "media_type": "movie", "tmdb_id": 2}], docs, NOW)
    assert fr.reset_order(franchise, "recommended") is True
    assert fr.reset_order(franchise, "recommended") is False
    assert len(fr.resolve_order(franchise, None, docs)["items"]) == 7


# ----- release order -----

def test_the_release_order_interleaves_by_air_date(naruto):
    franchise, docs = naruto
    order = fr.resolve_order(franchise, "release", docs)
    # The special (2003) and the movie (2004-08) air before episode 3 (2004-09)
    assert keys(order["items"]) == [
        (1, 1, 1), (1, 1, 2), (1, 0, 1), (2, None, None), (1, 1, 3), (3, 1, 1), (3, 1, 2),
    ]


def test_the_release_order_says_when_dates_were_guessed(naruto):
    franchise, docs = naruto
    order = fr.resolve_order(franchise, "release", docs)
    assert order["approximate"] is True and order["estimated_dates"] == 1
    guessed = [i for i in order["items"] if i["date_estimated"]]
    assert keys(guessed) == [(3, 1, 2)]
    assert guessed[0]["released"] == "2007-02-15", "an undated episode follows the one before it"
    assert "Approximate" in order["notice"]


def test_the_release_order_with_every_date_known_is_exact():
    show = series(1, "A", {1: [(1, "2001-01-01"), (2, "2001-01-08")]})
    other = series(2, "B", {1: [(1, "2001-01-05")]})
    franchise = {"_id": "x", "name": "X", "members": [member(show), member(other)], "orders": {}}
    order = fr.resolve_order(franchise, "release", docs_of(show, other))
    assert order["approximate"] is False and order["notice"] == ""
    assert keys(order["items"]) == [(1, 1, 1), (2, 1, 1), (1, 1, 2)]


def test_the_release_order_folds_back_into_entries_that_reproduce_it(naruto):
    franchise, docs = naruto
    order = fr.resolve_order(franchise, "release", docs)
    replayed, problems = fr.expand_entries(fr.normalize_entries(order["entries"]), docs)
    assert keys(replayed) == keys(order["items"]) and problems == []
    assert [i["entry"] for i in order["items"]] == sorted(i["entry"] for i in order["items"])


# ----- files -----

def test_files_removed_from_telegram_are_not_offered():
    record = {"telegram": [stream("a"), stream("b", dead=True), {"quality": "x"}]}
    assert [s["id"] for s in fr.live_streams(record)] == ["a"]


# ----- the franchise as one series -----

def test_each_stretch_of_one_title_becomes_a_season(naruto):
    franchise, docs = naruto
    items = fr.resolve_order(franchise, "release", docs)["items"]
    numbered = [(season, episode, item["tmdb_id"]) for season, episode, item in fr.number_items(items)]
    assert numbered == [(1, 1, 1), (1, 2, 1), (1, 3, 1), (2, 1, 2), (3, 1, 1), (4, 1, 3), (4, 2, 3)]


@pytest.mark.parametrize("value, expected", [
    ("tgfr:anilist-20", ("anilist-20", None, None)),
    ("tgfr:anilist-20:3:12", ("anilist-20", 3, 12)),
    ("tgfr:custom-ab12cd34:1:1", ("custom-ab12cd34", 1, 1)),
    ("tt0409591:1:2", None),
    ("tg:anilist-20", None),
    ("tgfr:anilist-20:0:1", None),
    ("tgfr:anilist-20:1", None),
    ("tgfr:bad id:1:1", None),
    ("tgfr:anilist-20:a:b", None),
    ("", None),
    (None, None),
])
def test_add_on_ids_are_recognised(value, expected):
    assert fr.parse_addon_id(value) == expected


def test_titles_are_listed_in_the_order_the_saved_order_reaches_them(naruto):
    franchise, docs = naruto
    assert fr.title_order(franchise) == [("tv", 1), ("movie", 2), ("tv", 3)]
    fr.save_order(franchise, "recommended", [
        {"kind": "title", "media_type": "tv", "tmdb_id": 3},
        {"kind": "title", "media_type": "tv", "tmdb_id": 1},
    ], docs, NOW)
    assert fr.title_order(franchise) == [("tv", 3), ("tv", 1), ("movie", 2)]


# ----- editing -----

def test_a_removed_title_leaves_the_orders_and_is_remembered(naruto):
    franchise, docs = naruto
    fr.save_order(franchise, "recommended", [
        {"kind": "title", "media_type": "tv", "tmdb_id": 1},
        {"kind": "title", "media_type": "movie", "tmdb_id": 2},
    ], docs, NOW)
    assert fr.remove_member(franchise, "movie", 2) is True
    assert [fr.ref_of(m) for m in franchise["members"]] == [("tv", 1), ("tv", 3)]
    assert franchise["excluded"] == [{"media_type": "movie", "tmdb_id": 2}]
    assert [e["tmdb_id"] for e in franchise["orders"]["recommended"]["entries"]] == [1]


def test_adding_a_title_back_forgets_that_it_was_removed(naruto):
    franchise, docs = naruto
    fr.remove_member(franchise, "movie", 2)
    assert fr.add_member(franchise, docs[("movie", 2)]) is True
    assert franchise["excluded"] == []
    assert franchise["members"][-1]["manual"] is True
    assert fr.add_member(franchise, docs[("movie", 2)]) is False


def test_a_hand_made_franchise_needs_a_name():
    made = fr.new_franchise("  My   Mix ", NOW)
    assert made["name"] == "My Mix" and made["source"] == "manual" and made["_id"].startswith("custom-")
    assert fr.valid_franchise_id(made["_id"])
    with pytest.raises(FranchiseError):
        fr.new_franchise("   ")


def test_the_franchises_of_a_title_are_found(naruto):
    franchise, _ = naruto
    other = {"_id": "o", "members": [{"media_type": "tv", "tmdb_id": 99}]}
    assert fr.franchises_of([franchise, other], "series", 3) == [franchise]
    assert fr.franchises_of([franchise, other], "movie", 3) == []


# ----- detection -----

class FakeDb:
    """The few database calls detection makes."""

    def __init__(self, titles, relations=None, franchises=None):
        self.titles = titles
        self.fresh = dict(relations or {})
        self.old = {}
        self.franchises = {f["_id"]: f for f in franchises or []}

    async def list_anime_titles(self):
        return [dict(t) for t in self.titles]

    async def get_anilist_relations(self, max_age=None):
        return dict(self.fresh) if max_age is not None else {**self.old, **self.fresh}

    async def save_anilist_relations(self, relations):
        self.fresh.update(relations)

    async def list_franchises(self):
        return list(self.franchises.values())

    async def save_franchise(self, franchise):
        self.franchises[franchise["_id"]] = franchise


def anime(anilist_id, title, media_type="tv"):
    return {"media_type": media_type, "tmdb_id": anilist_id * 10, "db_index": 1, "title": title, "anilist_id": anilist_id, "year": 2000 + anilist_id}


def relation(kind, anilist_id, title=""):
    return {"relation_type": kind, "anilist_id": anilist_id, "mal_id": anilist_id, "title": title or f"T{anilist_id}",
            "type": "ANIME", "format": "TV", "start_date": f"{2000 + anilist_id}-01-01"}


CHAIN = {1: [relation("SEQUEL", 2)], 2: [relation("PREQUEL", 1), relation("SEQUEL", 3)], 3: [relation("PREQUEL", 2)]}


def fetcher(table, calls=None):
    async def fetch(anilist_id):
        if calls is not None:
            calls.append(anilist_id)
        return table.get(anilist_id)
    return fetch


async def test_detection_creates_a_franchise_from_relations():
    db = FakeDb([anime(1, "First"), anime(2, "Second"), {"media_type": "tv", "tmdb_id": 5, "db_index": 1, "title": "No id"}])
    result = await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    assert (result["created"], result["updated"], result["unchanged"]) == (1, 0, 0)
    assert [w["title"] for w in result["without_id"]] == ["No id"]
    [franchise] = db.franchises.values()
    assert franchise["_id"] == "anilist-1" and franchise["source"] == "anilist"
    assert franchise["addon_visible"] is False, "nothing reaches the add-on until the admin says so"
    assert [m["tmdb_id"] for m in franchise["members"]] == [10, 20]
    assert [m["anilist_id"] for m in franchise["missing"]] == [3]


async def test_a_second_detection_reads_nothing_and_changes_nothing():
    db = FakeDb([anime(1, "First"), anime(2, "Second")])
    await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    calls = []
    result = await fr.detect_franchises(db, fetcher=fetcher(CHAIN, calls))
    assert calls == [] and result["requests"] == 0
    assert (result["created"], result["updated"], result["unchanged"]) == (0, 0, 1)


async def test_detection_keeps_what_the_admin_did():
    db = FakeDb([anime(1, "First"), anime(2, "Second"), anime(3, "Third")])
    await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    franchise = db.franchises["anilist-1"]
    saved = [{"kind": "title", "media_type": "tv", "tmdb_id": 20, "db_index": 1}, {"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]
    franchise["orders"]["recommended"] = {"entries": saved, "updated_at": NOW}
    franchise["name"], franchise["name_locked"] = "My Name", True
    franchise["addon_visible"] = True
    fr.remove_member(franchise, "tv", 30)
    fr.add_member(franchise, {"media_type": "movie", "tmdb_id": 777, "db_index": 1, "title": "Hand-picked"})

    await fr.detect_franchises(db, fetcher=fetcher(CHAIN), refresh_all=True)

    franchise = db.franchises["anilist-1"]
    assert franchise["name"] == "My Name"
    assert franchise["addon_visible"] is True
    assert franchise["orders"]["recommended"]["entries"] == [e for e in saved if e["tmdb_id"] != 30]
    refs = [fr.ref_of(m) for m in franchise["members"]]
    assert ("tv", 30) not in refs, "a title the admin removed is not added back"
    assert ("movie", 777) in refs, "a title the admin added stays"


async def test_a_new_library_title_joins_its_franchise():
    db = FakeDb([anime(1, "First"), anime(2, "Second")])
    await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    db.titles.append(anime(3, "Third"))
    result = await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    assert result["updated"] == 1 and len(db.franchises) == 1
    franchise = db.franchises["anilist-1"]
    assert [m["tmdb_id"] for m in franchise["members"]] == [10, 20, 30]
    assert franchise["missing"] == []


async def test_a_franchise_with_sync_switched_off_is_left_alone():
    db = FakeDb([anime(1, "First"), anime(2, "Second")])
    await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    db.franchises["anilist-1"]["auto_sync"] = False
    db.titles.append(anime(3, "Third"))
    result = await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    assert result["unchanged"] == 1 and result["created"] == 0
    assert len(db.franchises["anilist-1"]["members"]) == 2


async def test_an_unreachable_anilist_does_not_empty_a_franchise():
    db = FakeDb([anime(1, "First"), anime(2, "Second"), anime(3, "Third")])
    await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    assert len(db.franchises["anilist-1"]["members"]) == 3
    # The stored relations age out and AniList stops answering
    db.old, db.fresh = db.fresh, {}
    result = await fr.detect_franchises(db, fetcher=fetcher({}))
    assert result["failed"] == []
    assert len(db.franchises["anilist-1"]["members"]) == 3


async def test_a_half_read_library_never_drops_titles():
    db = FakeDb([anime(1, "First"), anime(2, "Second"), anime(3, "Third")])
    await fr.detect_franchises(db, fetcher=fetcher(CHAIN))
    db.fresh = {}
    # Only the first title answers this time, so the chain to the third cannot be confirmed
    result = await fr.detect_franchises(db, fetcher=fetcher({1: CHAIN[1]}), refresh_all=True)
    assert result["failed"]
    assert len(db.franchises["anilist-1"]["members"]) == 3


async def test_the_request_limit_is_reported():
    db = FakeDb([anime(n, f"T{n}") for n in (1, 2, 3)])
    result = await fr.detect_franchises(db, fetcher=fetcher(CHAIN), max_requests=1)
    assert result["requests"] == 1 and result["incomplete"] is True and result["pending"] >= 1
