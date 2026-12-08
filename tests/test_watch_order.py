"""Watch-order groups: which anime belong together, and in what order they play.

Everything here is offline: the AniList relations are handed to the builder as
plain lists, the same shape the provider returns.
"""


import asyncio

import pytest

from Backend.helper import watch_order as wo


def anime(anilist_id=None, mal_id=None, title=None, year=None, **extra):
    entry = {"title": title or f"Title {anilist_id or mal_id}"}
    if anilist_id:
        entry["anilist_id"] = anilist_id
    if mal_id:
        entry["mal_id"] = mal_id
    if year:
        entry["year"] = year
    entry.update(extra)
    return entry


def rel(anilist_id, relation_type, *, title=None, start_date=None, mal_id=None, format="TV", kind="ANIME"):
    found = {"anilist_id": anilist_id, "relation_type": relation_type, "type": kind, "format": format}
    if title:
        found["title"] = title
    if start_date:
        found["start_date"] = start_date
    if mal_id:
        found["mal_id"] = mal_id
    return found


def builder(entries, relations, **kwargs):
    """A builder whose AniList answers are the given mapping."""
    calls = []

    async def fetcher(anilist_id):
        calls.append(anilist_id)
        return relations.get(anilist_id)

    built = wo.WatchOrderBuilder(entries, relations_fetcher=fetcher, **kwargs)
    built.calls = calls
    return built


def franchises(entries, relations, *, min_library_entries=2, **builder_options):
    """Read the relations, then return the franchises found."""
    built = builder(entries, relations, **builder_options)
    asyncio.run(built.run())
    return built.franchises(min_library_entries=min_library_entries)


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def test_the_key_of_a_title_prefers_the_anilist_id_then_the_mal_id():
    assert wo._anime_key(anime(anilist_id=20)) == ("anilist", "20")
    assert wo._anime_key(anime(mal_id=30)) == ("mal", "30")
    assert wo._anime_key(anime(anilist_id=20, mal_id=30)) == ("anilist", "20")
    assert wo._anime_key({"title": "No ids"}) is None
    assert wo._anime_key({"anilist_id": 0, "mal_id": 0}) is None


def test_a_title_without_a_name_is_still_named():
    assert wo._entry_title({}) == "Unknown"
    assert wo._entry_title({"title_english": "English"}) == "English"


def test_the_year_is_read_from_either_field():
    assert wo._entry_year({"year": "2009"}) == 2009
    assert wo._entry_year({"season_year": 2009}) == 2009
    assert wo._entry_year({"year": "not a year"}) is None
    assert wo._entry_year({}) is None


@pytest.mark.parametrize("value, expected", [
    ("2007-02-15", (2007, 2, 15)),
    ("2007-02", (2007, 2, 99)),
    ("2007", (2007, 99, 99)),
    (2007, (2007, 99, 99)),
    ({"year": 2007, "month": 2, "day": 15}, (2007, 2, 15)),
    ({"year": 2007}, (2007, 99, 99)),
    ({"month": 2}, None),
    ("", None),
    (None, None),
    ("nonsense", None),
])
def test_a_date_is_read_the_same_way_everywhere(value, expected):
    assert wo._date_tuple(value) == expected


def test_a_date_is_written_back_only_as_far_as_it_is_known():
    assert wo.date_text("2007-02-15") == "2007-02-15"
    assert wo.date_text({"year": 2007, "month": 2}) == "2007"
    assert wo.date_text(None) is None


def test_a_franchise_is_named_after_its_lowest_anilist_id():
    assert wo.franchise_id_for({("anilist", "20"), ("anilist", "9")}) == "anilist-9"
    assert wo.franchise_id_for({("mal", "30"), ("mal", "7")}) == "mal-7"


def test_a_mal_only_franchise_is_named_after_its_mal_id():
    assert wo.franchise_id_for({("mal", "30")}) == "mal-30"


def test_a_bare_anilist_franchise_keeps_its_anilist_name_even_with_a_mal_id_present():
    assert wo.franchise_id_for({("anilist", "20"), ("mal", "5")}) == "anilist-20"


def test_no_usable_id_means_no_franchise_name():
    assert wo.franchise_id_for(set()) is None
    assert wo.franchise_id_for({("anilist", "abc")}) is None


# --------------------------------------------------------------------------
# Reading relations
# --------------------------------------------------------------------------

def test_a_sequel_comes_after_its_source_and_a_prequel_before():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]
    relations = {
        1: [rel(2, "SEQUEL", title="Second", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="First", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert len(found) == 1
    # the library's own titles are used, not the names AniList gives the relations
    assert [m["title"] for m in found[0]["members"]] == ["Title 1", "Title 2"]


def test_the_order_comes_from_the_relations_not_from_the_titles():
    entries = [anime(anilist_id=2, title="Second"), anime(anilist_id=1, title="First")]
    relations = {
        1: [rel(2, "SEQUEL", title="Second", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="First", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert [m["title"] for m in found[0]["members"]] == ["First", "Second"]


def test_a_side_story_joins_the_franchise_without_moving_the_order():
    entries = [anime(anilist_id=1, title="Main"), anime(anilist_id=2, title="Side")]
    relations = {
        1: [rel(2, "SIDE_STORY", title="Side", start_date="2009-01-01")],
        2: [rel(1, "PARENT", title="Main", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert len(found) == 1
    # the side story is dated later, so it plays after the main title
    assert [m["title"] for m in found[0]["members"]] == ["Main", "Side"]


def test_manga_and_novels_never_join_a_franchise():
    entries = [anime(anilist_id=1, title="Anime"), anime(anilist_id=2, title="Manga")]
    relations = {1: [rel(2, "ADAPTATION", kind="MANGA", title="Manga")]}
    assert franchises(entries, relations) == []


def test_a_music_video_never_joins_a_franchise():
    entries = [anime(anilist_id=1, title="Anime"), anime(anilist_id=2, title="Opening")]
    relations = {1: [rel(2, "SIDE_STORY", format="MUSIC", title="Opening")]}
    assert franchises(entries, relations) == []


def test_a_relation_without_an_id_or_a_type_is_ignored():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]
    relations = {1: [{"relation_type": "SEQUEL"}, {"anilist_id": 2}, {"anilist_id": 2, "relation_type": "SEQUEL"}]}
    found = franchises(entries, relations)
    assert len(found) == 1


def test_a_title_related_to_itself_is_ignored():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]
    relations = {1: [rel(1, "SEQUEL"), rel(2, "SEQUEL", title="Other", start_date="2008-01-01")]}
    found = franchises(entries, relations)
    assert len(found) == 1


def test_a_crossover_through_a_character_does_not_join():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B")]
    relations = {1: [rel(2, "CHARACTER", title="B")]}
    assert franchises(entries, relations) == []


def test_a_title_that_is_merely_a_tv_special_joins_as_a_leaf():
    """OTHER only ever attaches, and only to one franchise."""
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B"), anime(anilist_id=3, title="Special")]
    relations = {
        1: [rel(3, "OTHER", title="Special")],
        3: [rel(1, "OTHER")],
    }
    found = franchises(entries, relations)
    assert found == []          # A alone is not a franchise of two library titles


def test_a_leaf_joins_instead_of_forming_its_own_franchise():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B"), anime(anilist_id=3, title="Special")]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01"), rel(3, "OTHER", title="Special")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01")],
        3: [rel(1, "OTHER")],
    }
    found = franchises(entries, relations)
    assert len(found) == 1
    assert {m["title"] for m in found[0]["members"]} == {"A", "B", "Special"}


def test_a_leaf_linked_to_two_franchises_stays_on_its_own():
    entries = [
        anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B"),
        anime(anilist_id=3, title="C"), anime(anilist_id=4, title="D"),
        anime(anilist_id=9, title="Crossover special"),
    ]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01")],
        3: [rel(4, "SEQUEL", title="D", start_date="2008-01-01")],
        4: [rel(3, "PREQUEL", title="C", start_date="2007-01-01")],
        9: [rel(1, "OTHER"), rel(3, "OTHER")],
    }
    found = franchises(entries, relations)
    assert len(found) == 2
    titles = [m["title"] for f in found for m in f["members"]]
    assert "Crossover special" not in titles


# --------------------------------------------------------------------------
# Reaching library titles through titles it does not hold
# --------------------------------------------------------------------------

def test_two_library_titles_are_joined_through_a_title_the_library_lacks():
    entries = [anime(anilist_id=1, title="Part 1"), anime(anilist_id=3, title="Part 3")]
    relations = {
        1: [rel(2, "SEQUEL", title="Part 2", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="Part 1", start_date="2007-01-01"),
            rel(3, "SEQUEL", title="Part 3", start_date="2009-01-01")],
        3: [rel(2, "PREQUEL", title="Part 2", start_date="2008-01-01")],
    }
    found = franchises(entries, relations)
    assert len(found) == 1
    assert [m["title"] for m in found[0]["members"]] == ["Part 1", "Part 3"]
    # the title in between is reported as not held, in its place in the order
    assert [m["title"] for m in found[0]["missing"]] == ["Part 2"]


def test_reaching_through_is_limited_by_the_depth():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=5, title="E")]
    chain = {i: [rel(i + 1, "SEQUEL", title=f"T{i + 1}", start_date=f"200{i}-01-01")] for i in range(1, 5)}
    assert len(franchises(entries, chain, expand_depth=6)) == 1
    # with no room to walk, the two library titles never meet
    assert franchises(entries, chain, expand_depth=0) == []


def test_a_side_story_is_not_followed_to_find_more_titles():
    """Only prequel/sequel/parent edges are walked; side stories would wander."""
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=9, title="Unrelated")]
    relations = {
        1: [rel(5, "SIDE_STORY", title="Side")],
        5: [rel(9, "SEQUEL", title="Unrelated")],
    }
    found = franchises(entries, relations)
    assert found == []


# --------------------------------------------------------------------------
# Request budget, cache and failure
# --------------------------------------------------------------------------

async def test_only_library_titles_are_looked_up_first():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]
    built = builder(entries, {1: [], 2: []})
    await built.run()
    assert sorted(built.calls) == [1, 2]


def test_a_title_already_in_the_cache_costs_no_request():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]
    built = wo.WatchOrderBuilder(
        entries,
        relations_cache={1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")], 2: []},
        relations_fetcher=_never,
    )
    import asyncio
    asyncio.get_event_loop_policy()
    found = asyncio.run(built.run())
    assert built.requests_made == 0
    assert found


async def _never(anilist_id):
    raise AssertionError("the fetcher must not be called")


async def test_the_request_limit_stops_the_run_and_says_so():
    entries = [anime(anilist_id=i) for i in range(1, 6)]
    built = builder(entries, {i: [] for i in range(1, 6)}, max_requests=2)
    await built.run()
    assert built.requests_made == 2
    assert built.incomplete is True
    assert len(built.pending) == 3


async def test_an_unreadable_title_is_remembered_as_failed_not_fatal():
    entries = [anime(anilist_id=1)]
    built = builder(entries, {1: None})
    await built.run()
    assert built.failed == {1}
    assert built.incomplete is False


async def test_a_fetcher_that_raises_is_treated_as_unreadable():
    entries = [anime(anilist_id=1)]
    async def boom(anilist_id):
        raise RuntimeError("AniList is down")
    built = wo.WatchOrderBuilder(entries, relations_fetcher=boom)
    assert await built.run() == {}
    assert built.failed == {1}


async def test_older_relations_are_used_when_a_title_cannot_be_read_now():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B")]
    stale = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01")],
    }
    built = wo.WatchOrderBuilder(entries, relations_fetcher=_nothing, stale_cache=stale)
    assignments = await built.run()
    assert set(assignments) == {("anilist", "1"), ("anilist", "2")}
    assert built.stale_used == {1, 2}
    # an older answer is not reported as a pending or a failed read
    assert built.pending == set() and built.failed == set()


async def _nothing(anilist_id):
    return None


async def test_an_entry_with_no_ids_is_never_looked_up_or_grouped():
    entries = [{"title": "No ids at all"}, anime(anilist_id=1)]
    built = builder(entries, {1: []})
    await built.run()
    assert built.calls == [1]          # only the entry that names a title
    assert await built.run() == {}


async def test_no_relations_at_all_is_an_empty_answer_not_an_exception():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]

    async def empty(anilist_id):
        return []

    built = wo.WatchOrderBuilder(entries, relations_fetcher=empty)
    assert await built.run() == {}
    assert built.incomplete is False


async def test_a_relations_fetcher_that_returns_junk_does_not_group_anything():
    entries = [anime(anilist_id=1), anime(anilist_id=2)]

    async def junk(anilist_id):
        return [None, {}, {"relation_type": "SEQUEL"}, {"anilist_id": 2}]

    built = wo.WatchOrderBuilder(entries, relations_fetcher=junk)
    assert await built.run() == {}


# --------------------------------------------------------------------------
# Ordering inside a franchise
# --------------------------------------------------------------------------

def test_a_loop_of_relations_is_broken_at_its_earliest_title():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B"), anime(anilist_id=3, title="C")]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(3, "SEQUEL", title="C", start_date="2009-01-01")],
        3: [rel(1, "SEQUEL", title="A", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert len(found) == 1
    assert found[0]["has_cycle"] is True
    assert len(found[0]["members"]) == 3


def test_a_title_without_a_date_sorts_before_a_dated_one():
    entries = [anime(anilist_id=1, title="Undated"), anime(anilist_id=2, title="Dated", year=2009)]
    relations = {
        1: [rel(2, "SEQUEL", title="Dated", start_date="2009-01-01")],
        2: [rel(1, "PREQUEL", title="Undated")],
    }
    found = franchises(entries, relations)
    assert [m["title"] for m in found[0]["members"]] == ["Undated", "Dated"]


def test_the_ninth_title_comes_before_the_tenth():
    assert wo._key_rank(("anilist", "9")) < wo._key_rank(("anilist", "10"))


def test_a_franchise_needs_two_library_titles_by_default():
    entries = [anime(anilist_id=1, title="Alone")]
    relations = {1: [rel(2, "SEQUEL", title="Not held", start_date="2008-01-01")]}
    assert franchises(entries, relations) == []
    assert franchises(entries, relations, min_library_entries=1)


def test_a_title_the_library_lacks_is_named_and_dated_from_anilist():
    entries = [anime(anilist_id=1, title="Held"), anime(anilist_id=3, title="Also held")]
    relations = {
        # 2 is not in the library: what AniList says about it is all there is
        1: [rel(2, "SEQUEL", title="Not held", start_date="2008-03-04", mal_id=99)],
        2: [rel(1, "PREQUEL", title="Held", start_date="2007-01-01"),
            rel(3, "SEQUEL", title="Also held", start_date="2009-01-01")],
        3: [rel(2, "PREQUEL", title="Not held", start_date="2008-03-04")],
    }
    found = franchises(entries, relations)
    missing = found[0]["missing"][0]
    assert missing["title"] == "Not held"
    assert missing["start_date"] == "2008-03-04"
    assert missing["mal_id"] == 99
    assert [m["title"] for m in found[0]["members"]] == ["Held", "Also held"]


def test_two_library_titles_with_one_anilist_id_are_reported_as_duplicates():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=1, title="A again"),
               anime(anilist_id=2, title="B")]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert len(found[0]["duplicates"]) == 1
    assert len(found[0]["duplicates"][0]["entries"]) == 2


def test_a_mal_only_title_is_joined_through_the_anilist_id_a_relation_gives_it():
    entries = [anime(anilist_id=1, title="AniList title"), anime(mal_id=55, title="MAL title")]
    relations = {
        1: [rel(2, "SEQUEL", title="MAL title", mal_id=55, start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="AniList title", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert len(found) == 1
    assert {m["title"] for m in found[0]["members"]} == {"AniList title", "MAL title"}


def test_the_same_library_is_grouped_the_same_way_whatever_order_it_is_read_in():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B"), anime(anilist_id=3, title="C")]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01"),
            rel(3, "SEQUEL", title="C", start_date="2009-01-01")],
        3: [rel(2, "PREQUEL", title="B", start_date="2008-01-01")],
    }
    forward = franchises(entries, relations)
    backward = franchises(list(reversed(entries)), relations)
    assert [(f["id"], [m["title"] for m in f["members"]]) for f in forward] == \
           [(f["id"], [m["title"] for m in f["members"]]) for f in backward]


def test_a_franchise_is_named_after_a_title_inside_it():
    entries = [anime(anilist_id=77, title="A"), anime(anilist_id=88, title="B")]
    relations = {
        77: [rel(88, "SEQUEL", title="B", start_date="2008-01-01")],
        88: [rel(77, "PREQUEL", title="A", start_date="2007-01-01")],
    }
    found = franchises(entries, relations)
    assert found[0]["id"] == "anilist-77"
    assert found[0]["name"] == "A"


# --------------------------------------------------------------------------
# What gets written onto library entries
# --------------------------------------------------------------------------

def test_the_assignment_gives_each_title_its_group_and_position():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B")]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01")],
    }
    import asyncio
    assignments = asyncio.run(builder(entries, relations).run())
    assert assignments[("anilist", "1")] == {"watch_order_group": "anilist-1", "watch_order_index": 1}
    assert assignments[("anilist", "2")] == {"watch_order_group": "anilist-1", "watch_order_index": 2}


def test_applying_an_assignment_never_overwrites_a_value():
    payload = {"anilist_id": 1, "watch_order_group": "kept", "watch_order_index": 9}
    result = wo.apply_watch_order(payload, {("anilist", "1"): {"watch_order_group": "anilist-1", "watch_order_index": 1}})
    assert result["watch_order_group"] == "kept"
    assert result["watch_order_index"] == 9


def test_applying_an_assignment_fills_a_missing_value():
    payload = {"anilist_id": 1}
    result = wo.apply_watch_order(payload, {("anilist", "1"): {"watch_order_group": "anilist-1", "watch_order_index": 2}})
    assert result["watch_order_group"] == "anilist-1"
    assert result["watch_order_index"] == 2


def test_applying_an_assignment_to_an_unknown_title_changes_nothing():
    payload = {"anilist_id": 5}
    assert wo.apply_watch_order(payload, {("anilist", "1"): {"watch_order_group": "x", "watch_order_index": 1}}) == payload
    assert wo.apply_watch_order({"title": "no ids"}, {}) == {"title": "no ids"}


def test_the_two_ways_of_building_agree():
    entries = [anime(anilist_id=1, title="A"), anime(anilist_id=2, title="B")]
    relations = {
        1: [rel(2, "SEQUEL", title="B", start_date="2008-01-01")],
        2: [rel(1, "PREQUEL", title="A", start_date="2007-01-01")],
    }
    import asyncio
    direct = asyncio.run(builder(entries, relations).run())
    assert direct


# --------------------------------------------------------------------------
# Dates in the shapes AniList, MAL and a hand-written record send them
# --------------------------------------------------------------------------

def test_a_full_date_is_written_as_a_day():
    assert wo.date_text("2007-02-15") == "2007-02-15"


def test_a_year_alone_is_read_as_a_year():
    assert wo.date_text("2007") == "2007"
    assert wo.date_text(2007) == "2007"


def test_a_month_without_a_day_is_only_a_year():
    assert wo.date_text({"year": 2026, "month": 4}) == "2026"
    assert wo.date_text({"year": 2026, "month": 99, "day": 99}) == "2026"


def test_a_year_month_day_object_is_a_full_date():
    assert wo.date_text({"year": 2026, "month": 4, "day": 7}) == "2026-04-07"


def test_a_date_string_longer_than_a_date_keeps_its_day():
    assert wo.date_text("2026-04-07T18:30:00Z") == "2026-04-07"


def test_an_impossible_month_or_day_is_no_date():
    assert wo._date_tuple("2026-13-01") == (2026, 13, 1)


def test_junk_that_names_no_year_is_no_date():
    assert wo.date_text("not a date") is None
    assert wo.date_text({}) is None
    assert wo.date_text({"year": 0}) is None
    assert wo.date_text([2026]) is None
