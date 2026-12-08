"""The franchise order engine: entries, expansion, every order, and what the
add-on shows. No database and no AniList: the library records are plain dicts.
"""

from datetime import datetime

import pytest

from Backend.helper import franchise as fr


def episode(number, released=None, streams=1, title=None):
    record = {
        "episode_number": number,
        "title": title or f"Episode {number}",
        "telegram": [{"id": f"f{number}-{i}", "quality": "1080p"} for i in range(streams)],
    }
    if released:
        record["released"] = released
    return record


def series(tmdb_id, episodes_by_season, release_year=2009):
    return {
        "media_type": "tv",
        "tmdb_id": tmdb_id,
        "title": f"Series {tmdb_id}",
        "db_index": 1,
        "release_year": release_year,
        "seasons": [
            {"season_number": season, "episodes": list(eps)}
            for season, eps in episodes_by_season.items()
        ],
    }


def movie(tmdb_id, release_year=2020, streams=1):
    return {
        "media_type": "movie",
        "tmdb_id": tmdb_id,
        "title": f"Movie {tmdb_id}",
        "db_index": 1,
        "release_year": release_year,
        "telegram": [{"id": f"m{tmdb_id}", "quality": "1080p"}] * streams,
    }


def member(doc, **extra):
    return fr.member_from_doc(doc, extra)


# --------------------------------------------------------------------------
# Stored entries are validated before they can reach the play order
# --------------------------------------------------------------------------

def test_an_entry_needs_a_title_the_library_knows():
    with pytest.raises(fr.FranchiseError):
        fr.normalize_entry({"media_type": "movie"})
    with pytest.raises(fr.FranchiseError):
        fr.normalize_entry({"media_type": "book", "tmdb_id": 1})


def test_a_movie_can_only_be_a_whole_title():
    with pytest.raises(fr.FranchiseError):
        fr.normalize_entry({"media_type": "movie", "tmdb_id": 1, "kind": "episode", "season": 1, "episode": 1})


def test_a_range_must_not_end_before_it_starts():
    with pytest.raises(fr.FranchiseError):
        fr.normalize_entry({
            "kind": "range", "media_type": "tv", "tmdb_id": 2,
            "from_season": 2, "from_episode": 1, "to_season": 1, "to_episode": 12,
        })


def test_a_range_that_ends_where_it_starts_is_one_episode():
    entry = fr.normalize_entry({
        "kind": "range", "media_type": "tv", "tmdb_id": 2,
        "from_season": 1, "from_episode": 5, "to_season": 1, "to_episode": 5,
    })
    assert (entry["from_episode"], entry["to_episode"]) == (5, 5)


def test_an_unknown_kind_is_refused():
    with pytest.raises(fr.FranchiseError):
        fr.normalize_entry({"media_type": "tv", "tmdb_id": 2, "kind": "season"})


def test_entries_are_capped():
    with pytest.raises(fr.FranchiseError):
        fr.normalize_entries([{"media_type": "movie", "tmdb_id": 1}] * (fr.MAX_ENTRIES + 1))


def test_a_negative_db_index_becomes_the_first_database():
    entry = fr.normalize_entry({"media_type": "movie", "tmdb_id": 1, "db_index": -4})
    assert entry["db_index"] == 1


# --------------------------------------------------------------------------
# air dates
# --------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("2007-02-15", "2007-02-15"),
    ("2007-02-15T00:00:00", "2007-02-15"),
    (" 2008-12-01 ", "2008-12-01"),
    ("2007", None),
    ("", None),
    (None, None),
    ("2007-13-45", None),          # matches the shape, is not a date
    ("not a date", None),
])
def test_air_date_only_accepts_a_real_date(value, expected):
    assert fr.air_date(value) == expected


def test_a_bare_year_is_estimated_to_its_first_day():
    assert fr._full_date("2007") == ("2007-01-01", True)
    assert fr._full_date("2007-02-15") == ("2007-02-15", False)
    assert fr._full_date(None) == (None, True)


# --------------------------------------------------------------------------
# Expanding entries into what actually plays
# --------------------------------------------------------------------------

def test_a_whole_title_stands_for_every_regular_episode():
    doc = series(10, {1: [episode(1), episode(2)], 2: [episode(1)]})
    entries = [{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert [(i["season"], i["episode"]) for i in items] == [(1, 1), (1, 2), (2, 1)]
    assert problems == []


def test_a_whole_title_skips_specials_unless_that_is_all_there_is():
    with_specials = series(10, {0: [episode(1), episode(2)], 1: [episode(1)]})
    entries = [{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]
    items, _ = fr.expand_entries(entries, {("tv", 10): with_specials})
    assert [(i["season"], i["episode"]) for i in items] == [(1, 1)]

    only_specials = series(11, {0: [episode(1)]})
    entries = [{"kind": "title", "media_type": "tv", "tmdb_id": 11, "db_index": 1}]
    items, _ = fr.expand_entries(entries, {("tv", 11): only_specials})
    assert [(i["season"], i["episode"]) for i in items] == [(0, 1)]


def test_the_rest_of_a_title_after_placed_episodes():
    """\"episodes 1-2, then the whole series\" means the rest, not a repeat."""
    doc = series(10, {1: [episode(1), episode(2), episode(3)]})
    entries = [
        {"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
         "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 2},
        {"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1},
    ]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert [i["episode"] for i in items] == [1, 2, 3]
    # the whole-title entry added one new episode, so it is not reported as a no-op
    assert not [p for p in problems if p["type"] == "duplicate"]


def test_a_fully_repeated_entry_is_reported_not_silently_dropped():
    doc = series(10, {1: [episode(1)]})
    entries = [
        {"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 1},
        {"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 1},
    ]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert len(items) == 1
    assert problems[0]["type"] == "duplicate"
    assert problems[0]["entry"] == 1


def test_a_title_that_left_the_library_is_reported():
    entries = [{"kind": "title", "media_type": "movie", "tmdb_id": 99, "db_index": 1}]
    items, problems = fr.expand_entries(entries, {("movie", 99): None})
    assert items == []
    assert problems[0]["type"] == "missing_media"


def test_an_episode_that_is_not_there_is_reported():
    doc = series(10, {1: [episode(1)]})
    entries = [{"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 7}]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert items == []
    assert problems[0]["type"] == "missing_episode"


def test_a_range_with_nothing_in_it_is_reported():
    doc = series(10, {1: [episode(1)]})
    entries = [{"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
                "from_season": 5, "from_episode": 1, "to_season": 5, "to_episode": 12}]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert items == []
    assert problems[0]["type"] == "empty_range"


def test_an_episode_without_a_file_is_not_played_but_is_reported():
    doc = series(10, {1: [episode(1, streams=0), episode(2)]})
    entries = [{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert [i["episode"] for i in items] == [2]
    assert problems[0]["type"] == "no_streams"


def test_a_file_the_link_checker_found_removed_is_told_apart_from_one_never_uploaded():
    gone = episode(1, streams=0)
    gone["telegram"] = [{"id": "x", "quality": "1080p", "is_dead": True}]
    doc = series(10, {1: [gone]})
    entries = [{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]
    items, problems = fr.expand_entries(entries, {("tv", 10): doc})
    assert items == []
    assert problems[0]["type"] == "removed"


def test_a_movie_between_two_stretches_of_a_series_keeps_its_place():
    doc = series(10, {1: [episode(1), episode(2), episode(3)]})
    film = movie(20)
    docs = {("tv", 10): doc, ("movie", 20): film}
    entries = [
        {"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
         "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 1},
        {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1},
        {"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
         "from_season": 1, "from_episode": 2, "to_season": 1, "to_episode": 3},
    ]
    items, problems = fr.expand_entries(entries, docs)
    assert [(i["media_type"], i["episode"]) for i in items] == [("tv", 1), ("movie", None), ("tv", 2), ("tv", 3)]
    assert problems == []


# --------------------------------------------------------------------------
# The automatic order
# --------------------------------------------------------------------------

def test_the_automatic_order_is_whole_titles_then_their_specials():
    doc = series(10, {0: [episode(1)], 1: [episode(1), episode(2)]})
    entries = fr.automatic_entries([member(doc)], {("tv", 10): doc})
    assert [e["kind"] for e in entries] == ["title", "range"]
    assert entries[1]["note"] == "Specials"
    assert (entries[1]["from_season"], entries[1]["to_season"]) == (0, 0)


def test_a_series_without_specials_gets_no_extra_entry():
    doc = series(10, {1: [episode(1)]})
    entries = fr.automatic_entries([member(doc)], {("tv", 10): doc})
    assert [e["kind"] for e in entries] == ["title"]


def test_a_title_listed_twice_appears_once():
    doc = series(10, {1: [episode(1)]})
    entries = fr.automatic_entries([member(doc), member(doc)], {("tv", 10): doc})
    assert len(entries) == 1


def test_the_automatic_order_survives_a_title_that_is_gone():
    doc = series(10, {1: [episode(1)]})
    entries = fr.automatic_entries(
        [member(doc), {"media_type": "movie", "tmdb_id": 55}],
        {("tv", 10): doc, ("movie", 55): None},
    )
    assert [e["kind"] for e in entries] == ["title", "title"]


# --------------------------------------------------------------------------
# Release order
# --------------------------------------------------------------------------

def test_release_order_sorts_by_air_date_across_titles():
    early = series(10, {1: [episode(1, "2009-07-03"), episode(2, "2009-07-10")]})
    late = movie(20, release_year=2010)
    docs = {("tv", 10): early, ("movie", 20): late}
    members = [member(late), member(early)]     # deliberately reversed
    items, problems, estimated = fr.release_items(members, docs)
    assert [(i["media_type"], i.get("episode")) for i in items] == [("tv", 1), ("tv", 2), ("movie", None)]
    assert problems == []


def test_an_episode_without_a_date_borrows_the_one_before_it_and_is_counted():
    doc = series(10, {1: [episode(1, "2009-07-03"), episode(2), episode(3, "2009-07-17")]})
    items, _, estimated = fr.release_items([member(doc)], {("tv", 10): doc})
    assert [i["released"] for i in items] == ["2009-07-03", "2009-07-03", "2009-07-17"]
    assert items[1]["date_estimated"] is True
    assert estimated == 1


def test_an_episode_before_any_known_date_borrows_the_next_one():
    doc = series(10, {1: [episode(1), episode(2, "2009-07-10")]})
    items, _, _ = fr.release_items([member(doc)], {("tv", 10): doc})
    assert items[0]["released"] == "2009-07-10"
    assert items[0]["date_estimated"] is True


def test_a_movie_dated_by_its_year_is_marked_approximate():
    film = movie(20, release_year=2010)
    items, _, estimated = fr.release_items([member(film)], {("movie", 20): film})
    assert items[0]["released"] == "2010-01-01"
    assert items[0]["date_estimated"] is True
    assert estimated == 1


def test_the_same_date_keeps_the_watch_order_of_the_titles():
    """Two titles out on one day stay in the order the franchise lists them."""
    first = series(10, {1: [episode(1, "2009-01-01")]})
    second = series(11, {1: [episode(1, "2009-01-01")]})
    docs = {("tv", 10): first, ("tv", 11): second}
    forward, _, _ = fr.release_items([member(first), member(second)], docs)
    backward, _, _ = fr.release_items([member(second), member(first)], docs)
    assert [i["tmdb_id"] for i in forward] == [10, 11]
    assert [i["tmdb_id"] for i in backward] == [11, 10]


def test_the_result_does_not_depend_on_the_order_records_were_read_in():
    """The library read order must not leak into the release order."""
    first = series(10, {1: [episode(1, "2009-01-01")]})
    second = series(11, {1: [episode(1, "2009-01-01")]})
    members = [member(first), member(second)]
    as_read, _, _ = fr.release_items(members, {("tv", 10): first, ("tv", 11): second})
    reversed_read, _, _ = fr.release_items(members, {("tv", 11): second, ("tv", 10): first})
    assert [i["tmdb_id"] for i in as_read] == [i["tmdb_id"] for i in reversed_read] == [10, 11]


def test_release_order_reports_a_title_that_left_the_library():
    items, problems, _ = fr.release_items([{"media_type": "movie", "tmdb_id": 99, "title": "Gone"}], {("movie", 99): None})
    assert items == []
    assert problems[0]["type"] == "missing_media"


# --------------------------------------------------------------------------
# Folding items back into entries
# --------------------------------------------------------------------------

def test_consecutive_episodes_fold_into_one_range():
    doc = series(10, {1: [episode(n) for n in range(1, 6)]})
    docs = {("tv", 10): doc}
    items, _ = fr.expand_entries(
        [{"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
          "from_season": 1, "from_episode": 2, "to_season": 1, "to_episode": 4}], docs)
    entries = fr.entries_from_items(items, docs)
    assert len(entries) == 1
    assert (entries[0]["kind"], entries[0]["from_episode"], entries[0]["to_episode"]) == ("range", 2, 4)


def test_a_run_covering_every_episode_folds_to_the_whole_title():
    """1-3 of a three-episode series is the series, not a half-open range."""
    doc = series(10, {1: [episode(1), episode(2), episode(3)]})
    docs = {("tv", 10): doc}
    items, _ = fr.expand_entries(
        [{"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
          "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 3}], docs)
    assert [e["kind"] for e in fr.entries_from_items(items, docs)] == ["title"]


def test_a_single_episode_folds_back_to_an_episode():
    doc = series(10, {1: [episode(1), episode(2)]})
    docs = {("tv", 10): doc}
    items, _ = fr.expand_entries(
        [{"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 2}], docs)
    entries = fr.entries_from_items(items, docs)
    assert (entries[0]["kind"], entries[0]["season"], entries[0]["episode"]) == ("episode", 1, 2)


def test_a_gap_starts_a_new_entry():
    doc = series(10, {1: [episode(1), episode(2), episode(3)]})
    docs = {("tv", 10): doc}
    items, _ = fr.expand_entries(
        [{"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 1},
         {"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 3}], docs)
    entries = fr.entries_from_items(items, docs)
    assert [e["kind"] for e in entries] == ["episode", "episode"]


def test_every_regular_episode_folds_back_to_a_whole_title():
    doc = series(10, {1: [episode(1), episode(2)]})
    docs = {("tv", 10): doc}
    items, _ = fr.expand_entries([{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}], docs)
    entries = fr.entries_from_items(items, docs)
    assert [e["kind"] for e in entries] == ["title"]


def test_items_of_different_titles_never_share_an_entry():
    first = series(10, {1: [episode(1), episode(2)]})
    second = series(11, {1: [episode(1), episode(2)]})
    docs = {("tv", 10): first, ("tv", 11): second}
    items, _ = fr.expand_entries(
        [{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1},
         {"kind": "title", "media_type": "tv", "tmdb_id": 11, "db_index": 1}], docs)
    entries = fr.entries_from_items(items, docs)
    assert [(e["tmdb_id"], e["kind"]) for e in entries] == [(10, "title"), (11, "title")]


def test_specials_never_fold_into_the_regular_run():
    doc = series(10, {0: [episode(1), episode(2)], 1: [episode(1)]})
    docs = {("tv", 10): doc}
    # specials are numbered far away from the regular episodes on purpose
    items, _ = fr.expand_entries([
        {"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 0, "episode": 1},
        {"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 0, "episode": 2},
    ], docs)
    entries = fr.entries_from_items(items, docs)
    assert entries[0]["kind"] == "range"
    assert (entries[0]["from_season"], entries[0]["to_season"]) == (0, 0)


def test_the_entry_number_points_at_the_entry_that_stands_for_the_item():
    doc = series(10, {1: [episode(1), episode(2)]})
    docs = {("tv", 10): doc}
    items, _ = fr.expand_entries([{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}], docs)
    assert {i["entry"] for i in items} == {0}


# --------------------------------------------------------------------------
# Choosing an order
# --------------------------------------------------------------------------

def franchise_with(members, orders=None, default="recommended"):
    return {"members": members, "orders": orders or {}, "default_order": default}


def test_the_recommended_order_is_the_automatic_one_until_it_is_saved():
    doc = series(10, {1: [episode(1), episode(2)]})
    docs = {("tv", 10): doc}
    result = fr.resolve_order(franchise_with([member(doc)]), None, docs)
    assert result["order"] == "recommended"
    assert result["curated"] is False
    assert result["fallback"] is False
    assert [i["episode"] for i in result["items"]] == [1, 2]


def test_an_order_that_was_never_curated_falls_back_and_says_so():
    doc = series(10, {1: [episode(1)]})
    docs = {("tv", 10): doc}
    result = fr.resolve_order(franchise_with([member(doc)]), "custom", docs)
    assert result["used"] == "recommended"
    assert result["fallback"] is True
    assert "not been curated" in result["notice"]


def test_a_saved_order_is_used_and_marked_curated():
    doc = series(10, {1: [episode(1), episode(2)]})
    docs = {("tv", 10): doc}
    saved = {"entries": [{"kind": "episode", "media_type": "tv", "tmdb_id": 10, "db_index": 1, "season": 1, "episode": 2}]}
    result = fr.resolve_order(franchise_with([member(doc)], {"custom": saved}), "custom", docs)
    assert result["curated"] is True
    assert result["used"] == "custom"
    assert [i["episode"] for i in result["items"]] == [2]


def test_a_title_the_curated_order_leaves_out_is_reported_as_unplaced():
    first = series(10, {1: [episode(1)]})
    second = series(11, {1: [episode(1)]})
    docs = {("tv", 10): first, ("tv", 11): second}
    saved = {"entries": [{"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]}
    result = fr.resolve_order(franchise_with([member(first), member(second)], {"custom": saved}), "custom", docs)
    assert [u["tmdb_id"] for u in result["unplaced"]] == [11]


def test_the_release_order_announces_guessed_dates():
    doc = series(10, {1: [episode(1)]})        # no air date anywhere
    docs = {("tv", 10): doc}
    result = fr.resolve_order(franchise_with([member(doc)]), "release", docs)
    assert result["approximate"] is True
    assert result["estimated_dates"] >= 1
    assert result["notice"].startswith("Approximate")


def test_the_default_order_is_whatever_the_franchise_says():
    doc = series(10, {1: [episode(1)]})
    docs = {("tv", 10): doc}
    result = fr.resolve_order(franchise_with([member(doc)], default="release"), None, docs)
    assert result["order"] == "release"


def test_an_unknown_order_is_refused():
    with pytest.raises(fr.FranchiseError):
        fr.resolve_order(franchise_with([]), "alphabetical", {})


# --------------------------------------------------------------------------
# The franchise as one series in the add-on
# --------------------------------------------------------------------------

def test_the_addon_id_round_trips():
    assert fr.parse_addon_id(fr.addon_meta_id("abc123")) == ("abc123", None, None)
    assert fr.parse_addon_id("tgfr:abc123:2:5") == ("abc123", 2, 5)


@pytest.mark.parametrize("value", [
    "", None, "abc123", "tgfr:", "tgfr:abc123:0:5", "tgfr:abc123:2:0",
    "tgfr:abc123:x:5", "tgfr:abc123:2", "other:abc123", "tgfr:bad id!",
])
def test_anything_else_is_not_a_franchise_id(value):
    assert fr.parse_addon_id(value) is None


def test_each_stretch_of_one_title_becomes_a_season():
    doc = series(10, {1: [episode(1), episode(2), episode(3)]})
    film = movie(20)
    docs = {("tv", 10): doc, ("movie", 20): film}
    entries = [
        {"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
         "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 1},
        {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1},
        {"kind": "range", "media_type": "tv", "tmdb_id": 10, "db_index": 1,
         "from_season": 1, "from_episode": 2, "to_season": 1, "to_episode": 3},
    ]
    items, _ = fr.expand_entries(entries, docs)
    numbered = fr.number_items(items)
    assert [(s, e) for s, e, _ in numbered] == [(1, 1), (2, 1), (3, 1), (3, 2)]


def test_the_titles_of_an_order_come_out_in_watch_order_once_each():
    doc = series(10, {1: [episode(1), episode(2)]})
    film = movie(20)
    entries = {
        "entries": [
            {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1},
            {"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1},
        ]
    }
    order = fr.title_order(franchise_with([member(doc), member(film)], {"recommended": entries}))
    assert order == [("movie", 20), ("tv", 10)]


def test_a_member_the_saved_order_ignores_still_comes_last():
    doc = series(10, {1: [episode(1)]})
    film = movie(20)
    entries = {"entries": [{"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1}]}
    order = fr.title_order(franchise_with([member(doc), member(film)], {"recommended": entries}))
    assert order == [("movie", 20), ("tv", 10)]


def test_a_title_only_the_order_knows_is_not_invented_into_the_franchise():
    doc = series(10, {1: [episode(1)]})
    entries = {"entries": [{"kind": "title", "media_type": "tv", "tmdb_id": 77, "db_index": 1}]}
    order = fr.title_order(franchise_with([member(doc)], {"recommended": entries}))
    assert order == [("tv", 10)]


# --------------------------------------------------------------------------
# Curating by hand
# --------------------------------------------------------------------------

def test_a_new_franchise_is_private_and_not_in_the_addon():
    franchise = fr.new_franchise("  My   Franchise  ")
    assert franchise["name"] == "My Franchise"
    assert franchise["addon_visible"] is False
    assert franchise["source"] == "manual"
    assert franchise["auto_sync"] is False
    assert fr.valid_franchise_id(franchise["_id"])


def test_a_franchise_needs_a_name():
    with pytest.raises(fr.FranchiseError):
        fr.new_franchise("   ")


def test_a_long_name_is_cut_not_refused():
    assert len(fr.clean_name("x" * 500)) == fr.MAX_NAME_LENGTH


def test_adding_a_title_takes_it_off_the_excluded_list():
    doc = movie(20)
    franchise = {"members": [], "excluded": [{"media_type": "movie", "tmdb_id": 20}]}
    assert fr.add_member(franchise, doc) is True
    assert franchise["excluded"] == []
    assert franchise["members"][0]["manual"] is True


def test_adding_the_same_title_twice_changes_nothing():
    doc = movie(20)
    franchise = {"members": [], "excluded": []}
    assert fr.add_member(franchise, doc) is True
    assert fr.add_member(franchise, doc) is False
    assert len(franchise["members"]) == 1


def test_removing_a_title_also_takes_it_out_of_the_saved_orders():
    doc = movie(20)
    other = movie(21)
    franchise = {
        "members": [member(doc), member(other)],
        "excluded": [],
        "orders": {"custom": {"entries": [
            {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1},
            {"kind": "title", "media_type": "movie", "tmdb_id": 21, "db_index": 1},
        ]}},
    }
    assert fr.remove_member(franchise, "movie", 20) is True
    assert [m["tmdb_id"] for m in franchise["members"]] == [21]
    assert franchise["orders"]["custom"]["entries"] == [
        {"kind": "title", "media_type": "movie", "tmdb_id": 21, "db_index": 1}
    ]
    # and it stays out when franchises are found again
    assert {"media_type": "movie", "tmdb_id": 20} in franchise["excluded"]


def test_removing_a_title_that_is_not_there_reports_nothing_changed():
    franchise = {"members": [member(movie(20))], "excluded": [], "orders": {}}
    assert fr.remove_member(franchise, "movie", 77) is False


def test_saving_an_order_adds_the_titles_it_names():
    doc = movie(20)
    franchise = {"members": [], "excluded": [], "orders": {}}
    entries = fr.save_order(franchise, "custom", [{"kind": "title", "media_type": "movie", "tmdb_id": 20}],
                            {("movie", 20): doc})
    assert franchise["members"][0]["tmdb_id"] == 20
    assert franchise["orders"]["custom"]["entries"] == entries


def test_the_release_order_cannot_be_saved():
    with pytest.raises(fr.FranchiseError):
        fr.save_order({"members": [], "orders": {}}, "release", [], {})


def test_resetting_forgets_only_the_order_that_was_curated():
    franchise = {"orders": {"custom": {"entries": []}}}
    assert fr.reset_order(franchise, "custom") is True
    assert fr.reset_order(franchise, "custom") is False
    with pytest.raises(fr.FranchiseError):
        fr.reset_order(franchise, "release")


def test_the_franchises_of_a_title():
    first = {"_id": "a", "members": [member(movie(20))]}
    second = {"_id": "b", "members": [member(movie(21))]}
    assert [f["_id"] for f in fr.franchises_of([first, second], "movie", 20)] == ["a"]
    assert fr.franchises_of([first, second], "movie", 99) == []


# --------------------------------------------------------------------------
# Stored data that is not what the code expects
# --------------------------------------------------------------------------

def test_one_broken_member_does_not_stop_the_others():
    good = member(movie(20))
    franchise = {"members": [{"media_type": "tv"}, good], "orders": {}, "excluded": []}
    docs = {("movie", 20): movie(20)}
    result = fr.resolve_order(franchise, None, docs)
    assert [i["tmdb_id"] for i in result["items"]] == [20]


def test_a_broken_member_does_not_stop_a_write():
    franchise = {"members": [{"media_type": "tv"}], "orders": {}, "excluded": [{"media_type": "tv"}]}
    assert fr.add_member(franchise, movie(20)) is True
    assert fr.remove_member(franchise, "movie", 20) is True


# --------------------------------------------------------------------------
# Merging a detection into what is already stored
# --------------------------------------------------------------------------

def detected(name="Detected", ids=("1",), members=None, missing=None, cycle=False):
    return {
        "id": "anilist-1",
        "name": name,
        "anilist_ids": list(ids),
        "members": members or [],
        "missing": missing or [],
        "has_cycle": cycle,
    }


def detected_member(tmdb_id, title="Title", entries=None):
    return {
        "anilist_id": "1",
        "mal_id": None,
        "title": title,
        "format": "TV",
        "start_date": "2009-07-03",
        "entries": entries or [{"media_type": "tv", "tmdb_id": tmdb_id, "db_index": 1}],
    }


def test_a_first_detection_creates_a_private_franchise():
    franchise, changed = fr.merge_detected(None, detected(members=[detected_member(10)]), datetime(2026, 1, 1))
    assert changed is True
    assert franchise["addon_visible"] is False
    assert [m["tmdb_id"] for m in franchise["members"]] == [10]


def test_a_name_the_admin_typed_survives_a_new_detection():
    existing = {"_id": "anilist-1", "name": "My Name", "name_locked": True, "members": [], "orders": {}}
    franchise, _ = fr.merge_detected(existing, detected(name="AniList Name"), datetime(2026, 1, 1))
    assert franchise["name"] == "My Name"


def test_a_title_the_admin_removed_stays_removed():
    existing = {
        "_id": "anilist-1", "name": "F", "members": [], "orders": {},
        "excluded": [{"media_type": "tv", "tmdb_id": 10}],
    }
    franchise, _ = fr.merge_detected(existing, detected(members=[detected_member(10), detected_member(11)]),
                                     datetime(2026, 1, 1))
    assert [m["tmdb_id"] for m in franchise["members"]] == [11]


def test_a_title_the_admin_added_by_hand_stays():
    existing = {"_id": "anilist-1", "name": "F", "orders": {},
                "members": [{"media_type": "movie", "tmdb_id": 99, "manual": True}]}
    franchise, _ = fr.merge_detected(existing, detected(members=[detected_member(10)]), datetime(2026, 1, 1))
    assert {m["tmdb_id"] for m in franchise["members"]} == {10, 99}


def test_an_incomplete_detection_drops_no_title():
    existing = {"_id": "anilist-1", "name": "F", "orders": {},
                "members": [{"media_type": "tv", "tmdb_id": 10}, {"media_type": "tv", "tmdb_id": 11}],
                "missing": [{"anilist_id": "7", "title": "Not in library"}]}
    franchise, _ = fr.merge_detected(existing, detected(members=[detected_member(10)]),
                                     datetime(2026, 1, 1), partial=True)
    assert {m["tmdb_id"] for m in franchise["members"]} == {10, 11}
    assert franchise["missing"]


def test_an_unchanged_franchise_reports_no_change():
    existing = fr.merge_detected(None, detected(members=[detected_member(10)]), datetime(2026, 1, 1))[0]
    _, changed = fr.merge_detected(existing, detected(members=[detected_member(10)]), datetime(2026, 2, 1))
    assert changed is False


def test_two_titles_sharing_one_anilist_id_are_marked_shared():
    shared = detected_member(0, entries=[
        {"media_type": "tv", "tmdb_id": 10, "db_index": 1},
        {"media_type": "movie", "tmdb_id": 11, "db_index": 1},
    ])
    franchise, _ = fr.merge_detected(None, detected(members=[shared]), datetime(2026, 1, 1))
    assert all(m["shared_id"] is True for m in franchise["members"])


def test_a_cycle_is_recorded_from_the_detection():
    franchise, _ = fr.merge_detected(None, detected(cycle=True), datetime(2026, 1, 1))
    assert franchise["has_cycle"] is True
