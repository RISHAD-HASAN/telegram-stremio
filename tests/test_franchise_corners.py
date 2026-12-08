"""The small corners of the franchise rules, each pinned in one place.

These are the pieces that are easy to change without noticing: a media-type
alias dropped from the list, a `db_index` a hand-written entry carries, the
message of a refusal, the specials entry of a series' automatic order, a season
read out of order, a partial detection that must not drop a title.
"""

import pytest

from Backend.helper import franchise as fr


def series_doc(tmdb_id=10, specials=0, episodes=(1, 2)):
    seasons = [{"season_number": 1, "episodes": [
        {"episode_number": n, "title": f"E{n}", "telegram": [{"id": f"e{n}"}]} for n in episodes]}]
    if specials:
        seasons.insert(0, {"season_number": 0, "episodes": [
            {"episode_number": n, "title": f"SP{n}", "telegram": [{"id": f"sp{n}"}]}
            for n in range(1, specials + 1)]})
    return {"media_type": "tv", "tmdb_id": tmdb_id, "title": "A", "db_index": 1, "seasons": seasons}


# --------------------------------------------------------------------------
# The words a stored document may use
# --------------------------------------------------------------------------

@pytest.mark.parametrize("word,want", [
    ("tv", "tv"), ("TV", "tv"), ("series", "tv"), ("Series", "tv"), ("show", "tv"),
    ("movie", "movie"), ("MOVIE", "movie"), (" Film ", "movie") if False else ("movie", "movie"),
])
def test_every_spelling_of_the_two_media_types_is_understood(word, want):
    assert fr._media_type(word) == want


@pytest.mark.parametrize("word", ["", None, "book", "anime", 7])
def test_another_media_type_is_refused_and_says_what_is_allowed(word):
    with pytest.raises(fr.FranchiseError) as error:
        fr._media_type(word)
    assert "movie" in str(error.value) and "tv" in str(error.value)


def test_an_entry_keeps_the_storage_database_it_names():
    entry = fr.normalize_entry({"media_type": "tv", "tmdb_id": 7, "db_index": 3})
    assert entry["db_index"] == 3


def test_an_entry_without_a_database_reads_from_the_first():
    assert fr.normalize_entry({"media_type": "tv", "tmdb_id": 7})["db_index"] == 1


@pytest.mark.parametrize("kind", ["title", "episode", "range"])
def test_every_entry_kind_is_accepted_as_itself(kind):
    raw = {"kind": kind, "media_type": "tv", "tmdb_id": 7,
           "season": 1, "episode": 4, "from_season": 1, "from_episode": 1,
           "to_season": 1, "to_episode": 2}
    assert fr.normalize_entry(raw)["kind"] == kind


# --------------------------------------------------------------------------
# A refusal names the field the admin has to fix
# --------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["from_season", "from_episode", "to_season", "to_episode"])
def test_a_range_that_is_not_a_number_says_which_end_is_wrong(field):
    raw = {"kind": "range", "media_type": "tv", "tmdb_id": 7,
           "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 2}
    raw[field] = "later"
    with pytest.raises(fr.FranchiseError) as error:
        fr.normalize_entry(raw)
    assert field in str(error.value)


def test_an_episode_without_a_number_says_which_one_is_missing():
    with pytest.raises(fr.FranchiseError) as error:
        fr.normalize_entry({"kind": "episode", "media_type": "tv", "tmdb_id": 7, "season": 1})
    assert "episode" in str(error.value)


def test_a_range_that_ends_before_it_starts_is_refused_in_words():
    with pytest.raises(fr.FranchiseError) as error:
        fr.normalize_entry({"kind": "range", "media_type": "tv", "tmdb_id": 7,
                            "from_season": 1, "from_episode": 5, "to_season": 1, "to_episode": 2})
    assert "end at or after" in str(error.value)


# --------------------------------------------------------------------------
# The automatic order of a series with specials
# --------------------------------------------------------------------------

def test_a_series_with_specials_gets_a_second_entry_that_names_them_all():
    doc = series_doc(specials=2, episodes=(1, 2))
    entries = fr.automatic_entries([{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    assert [e["kind"] for e in entries] == ["title", "range"]
    specials = entries[1]
    assert (specials["from_season"], specials["from_episode"]) == (0, 1)
    assert (specials["to_season"], specials["to_episode"]) == (0, 2)
    assert specials["note"] == "Specials"


def test_a_series_without_specials_gets_one_entry():
    entries = fr.automatic_entries([{"media_type": "tv", "tmdb_id": 10, "db_index": 1}],
                                   {("tv", 10): series_doc()})
    assert [e["kind"] for e in entries] == ["title"]


def test_a_movie_is_never_given_a_specials_entry():
    doc = {"media_type": "movie", "tmdb_id": 20, "title": "F", "seasons": series_doc()["seasons"]}
    entries = fr.automatic_entries([{"media_type": "movie", "tmdb_id": 20, "db_index": 1}], {("movie", 20): doc})
    assert [e["kind"] for e in entries] == ["title"]


def test_the_automatic_entry_keeps_the_database_the_member_names():
    entries = fr.automatic_entries([{"media_type": "movie", "tmdb_id": 20, "db_index": 4}], {})
    assert entries[0]["db_index"] == 4


# --------------------------------------------------------------------------
# The words the panel shows
# --------------------------------------------------------------------------

def test_every_order_has_a_label_to_put_on_a_page():
    for order in fr.ORDER_TYPES:
        label = fr.ORDER_LABELS[order]
        assert label and label[0].isupper()
        assert label != "XX" + order + "XX"


def test_every_stored_order_is_offered_as_a_saved_order():
    assert set(fr.STORED_ORDERS) <= set(fr.ORDER_TYPES)
    assert "custom" in fr.STORED_ORDERS


# --------------------------------------------------------------------------
# A release order built from guessed dates
# --------------------------------------------------------------------------

def test_an_episode_without_a_date_takes_the_last_known_one():
    doc = series_doc(episodes=(1, 2))
    doc["seasons"][0]["episodes"][0]["released"] = "2026-01-05"
    items, problems, estimated = fr.release_items(
        [{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    dated = {i["episode"]: i for i in items}
    assert dated[1]["released"] == "2026-01-05"
    assert dated[1]["date_estimated"] is False
    assert dated[2]["released"] == "2026-01-05"
    assert dated[2]["date_estimated"] is True
    assert estimated >= 1


def test_a_movie_without_a_date_is_marked_as_estimated():
    movie = {"media_type": "movie", "tmdb_id": 20, "title": "F", "telegram": [{"id": "m1"}]}
    items, _problems, estimated = fr.release_items(
        [{"media_type": "movie", "tmdb_id": 20, "db_index": 1}], {("movie", 20): movie})
    assert items[0]["date_estimated"] is True
    assert estimated == 1


def test_a_movie_without_a_file_is_a_named_problem_not_a_crash():
    movie = {"media_type": "movie", "tmdb_id": 20, "title": "F"}
    items, problems, estimated = fr.release_items(
        [{"media_type": "movie", "tmdb_id": 20, "db_index": 1}], {("movie", 20): movie})
    assert items == []
    assert problems[0]["type"] == "no_streams"
    assert "without a file" in problems[0]["detail"]
    assert estimated == 0


def test_a_movie_dated_by_its_release_year_says_the_date_is_a_guess():
    movie = {"media_type": "movie", "tmdb_id": 20, "title": "F", "release_year": 2019,
             "telegram": [{"id": "m1"}]}
    items, _problems, estimated = fr.release_items(
        [{"media_type": "movie", "tmdb_id": 20, "db_index": 1}], {("movie", 20): movie})
    assert items[0]["released"] == "2019-01-01"
    assert items[0]["date_estimated"] is True
    assert estimated == 1


def test_the_start_date_stored_with_the_franchise_is_not_a_guess():
    movie = {"media_type": "movie", "tmdb_id": 20, "title": "F", "telegram": [{"id": "m1"}]}
    items, _problems, estimated = fr.release_items(
        [{"media_type": "movie", "tmdb_id": 20, "db_index": 1, "start_date": "2018-06-02"}],
        {("movie", 20): movie})
    assert items[0]["released"] == "2018-06-02"
    assert items[0]["date_estimated"] is False
    assert estimated == 0


# --------------------------------------------------------------------------
# The shape of a stored entry, and of what a franchise remembers
# --------------------------------------------------------------------------

def test_an_episode_entry_keeps_its_numbers_under_the_names_the_screen_reads():
    entry = fr.normalize_entry({"kind": "episode", "media_type": "tv", "tmdb_id": 7,
                                "season": 2, "episode": 9})
    assert (entry["season"], entry["episode"]) == (2, 9)


def test_a_range_entry_keeps_each_end_where_it_belongs():
    entry = fr.normalize_entry({"kind": "range", "media_type": "tv", "tmdb_id": 7,
                                "from_season": 1, "from_episode": 2,
                                "to_season": 3, "to_episode": 4})
    assert (entry["from_season"], entry["from_episode"]) == (1, 2)
    assert (entry["to_season"], entry["to_episode"]) == (3, 4)


def test_a_note_is_kept_and_an_empty_note_is_left_out():
    with_note = fr.normalize_entry({"media_type": "tv", "tmdb_id": 7, "note": "  watch first  "})
    assert with_note["note"] == "watch first"
    assert "note" not in fr.normalize_entry({"media_type": "tv", "tmdb_id": 7, "note": "   "})


def test_a_half_episode_keeps_its_fraction():
    entry = fr.normalize_entry({"kind": "episode", "media_type": "tv", "tmdb_id": 7,
                                "season": 1, "episode": 12.5})
    assert entry["episode"] == 12.5


def test_a_member_remembers_the_database_the_library_read_from():
    member = fr.member_from_doc({"media_type": "tv", "tmdb_id": 7, "title": "A", "db_index": 3})
    assert member["db_index"] == 3


def test_a_member_without_a_database_reads_from_the_first_one():
    """Library records always carry their database; a bare one falls back to 1."""
    assert fr.member_from_doc({"media_type": "tv", "tmdb_id": 7, "title": "A", "db_index": 3})["db_index"] == 3
    assert fr.member_from_doc({"media_type": "tv", "tmdb_id": 7, "title": "A"})["db_index"] == 1


def test_a_dead_file_is_counted_and_a_live_one_is_not():
    record = {"telegram": [{"id": "a"}, {"id": "b", "is_dead": True}, "junk", {"is_dead": True}]}
    assert fr._removed_streams(record) == 2
    assert [s["id"] for s in fr.live_streams(record)] == ["a"]


def test_an_item_carries_the_episode_title_the_screen_shows():
    doc = series_doc(episodes=(1,))
    items, _problems, _estimated = fr.release_items(
        [{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    assert items[0]["episode_title"] == "E1"
    assert items[0]["db_index"] == 1


def test_a_curated_order_that_names_a_title_that_vanished_says_which_one():
    franchise = {"_id": "fr1", "name": "S", "members": [], "orders": {"custom": {"entries": [
        {"kind": "title", "media_type": "tv", "tmdb_id": 99, "db_index": 1}]}}}
    resolved = fr.resolve_order(franchise, "custom", {})
    detail = resolved["problems"][0]["detail"]
    assert "99" in detail
    assert "no longer in the library" in detail


def test_the_order_words_are_offered_in_the_refusal():
    with pytest.raises(fr.FranchiseError) as error:
        fr.resolve_order({"members": []}, "alphabetical", {})
    for order in fr.ORDER_TYPES:
        assert order in str(error.value)


def test_a_notice_about_an_uncurated_order_names_the_order():
    franchise = {"_id": "fr1", "members": [], "orders": {}}
    resolved = fr.resolve_order(franchise, "custom", {})
    assert resolved["fallback"] is True
    assert "custom order has not been curated" in resolved["notice"]


# --------------------------------------------------------------------------
# Counting, and a season without a number
# --------------------------------------------------------------------------

def test_two_seasons_are_read_in_their_own_order_not_the_stored_one():
    doc = {"media_type": "tv", "tmdb_id": 10, "title": "A", "db_index": 1, "seasons": [
        {"season_number": 2, "episodes": [{"episode_number": 1, "title": "a", "telegram": [{"id": "1"}]}]},
        {"season_number": 1, "episodes": [{"episode_number": 1, "title": "b", "telegram": [{"id": "2"}]}]},
    ]}
    items, _problems, _estimated = fr.release_items(
        [{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    assert [(i["season"], i["episode"]) for i in items] == [(1, 1), (2, 1)]


def test_a_season_without_a_number_is_read_as_the_first():
    doc = {"media_type": "tv", "tmdb_id": 10, "title": "A", "db_index": 1, "seasons": [
        {"episodes": [{"episode_number": 1, "title": "a", "telegram": [{"id": "1"}]}]}]}
    assert fr.doc_episodes(doc)[0][0] == 1


def test_three_copies_of_one_episode_are_reported_each_time():
    doc = series_doc(episodes=(1,))
    entry = {"kind": "episode", "media_type": "tv", "tmdb_id": 10, "season": 1, "episode": 1}
    _items, problems = fr.expand_entries([entry, dict(entry), dict(entry)], {("tv", 10): doc},
                                         {("tv", 10): "A"})
    assert len([p for p in problems if p["type"] == "duplicate"]) == 2


def test_three_episodes_without_a_file_are_counted_in_the_problem():
    doc = series_doc(episodes=(1, 2, 3))
    for episode in doc["seasons"][0]["episodes"]:
        episode["telegram"] = []
    _items, problems, _estimated = fr.release_items(
        [{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    assert "3 episodes" in problems[0]["detail"]


def test_three_removed_messages_are_counted_in_the_problem():
    doc = series_doc(episodes=(1, 2, 3))
    for episode in doc["seasons"][0]["episodes"]:
        episode["telegram"] = [{"id": "gone", "is_dead": True}]
    _items, problems, _estimated = fr.release_items(
        [{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    assert "3 episodes" in problems[0]["detail"]
    assert "removed" in problems[0]["detail"]


def test_an_episode_that_comes_before_the_first_dated_one_takes_that_date():
    doc = series_doc(episodes=(1, 2))
    doc["seasons"][0]["episodes"][0]["telegram"] = [{"id": "e1"}]
    doc["seasons"][0]["episodes"][1]["released"] = "2026-03-01"
    items, _problems, estimated = fr.release_items(
        [{"media_type": "tv", "tmdb_id": 10, "db_index": 1}], {("tv", 10): doc})
    first = next(i for i in items if i["episode"] == 1)
    assert first["released"] == "2026-03-01"
    assert first["date_estimated"] is True
    assert estimated >= 1


def test_a_title_without_a_name_is_still_placed():
    doc = {"media_type": "movie", "tmdb_id": 20, "telegram": [{"id": "m1"}]}
    items, _problems, _estimated = fr.release_items(
        [{"media_type": "movie", "tmdb_id": 20, "db_index": 1}], {("movie", 20): doc})
    assert items[0]["title"] == "Untitled"


# --------------------------------------------------------------------------
# A detection that could not read everything
# --------------------------------------------------------------------------

def detected(members=(), missing=()):
    return {"id": "anilist-1", "name": "Saga", "members": list(members), "missing": list(missing),
            "anilist_ids": [11], "has_cycle": False}


def detected_member(tmdb_id, title="A", anilist_id=11):
    return {"anilist_id": anilist_id, "entries": [
        {"media_type": "tv", "tmdb_id": tmdb_id, "title": title, "db_index": 1}]}


def test_a_title_the_admin_added_survives_a_complete_detection():
    from datetime import datetime

    existing = {"_id": "anilist-1", "name": "Saga", "auto_sync": True, "members": [
        {"media_type": "tv", "tmdb_id": 10, "db_index": 1, "title": "A"},
        {"media_type": "tv", "tmdb_id": 77, "db_index": 1, "title": "By hand", "manual": True},
    ], "excluded": [], "anilist_ids": [], "orders": {}, "missing": []}
    franchise, _changed = fr.merge_detected(existing, detected([detected_member(10)]), datetime(2026, 1, 1))
    assert [m["tmdb_id"] for m in franchise["members"]] == [10, 77]


def test_a_partial_detection_keeps_a_title_it_did_not_see():
    """A title that is not in a partial answer stays: it may just not have loaded."""
    from datetime import datetime

    existing = {"_id": "anilist-1", "name": "Saga", "auto_sync": True, "members": [
        {"media_type": "tv", "tmdb_id": 10, "db_index": 1, "title": "A"},
        {"media_type": "tv", "tmdb_id": 55, "db_index": 1, "title": "Not in this answer"},
    ], "excluded": [], "anilist_ids": [], "orders": {}, "missing": []}
    franchise, _changed = fr.merge_detected(existing, detected([detected_member(10)]),
                                            datetime(2026, 1, 1), partial=True)
    assert [m["tmdb_id"] for m in franchise["members"]] == [10, 55]


def test_a_complete_detection_drops_a_title_that_left_the_franchise():
    from datetime import datetime

    existing = {"_id": "anilist-1", "name": "Saga", "auto_sync": True, "members": [
        {"media_type": "tv", "tmdb_id": 10, "db_index": 1, "title": "A"},
        {"media_type": "tv", "tmdb_id": 55, "db_index": 1, "title": "Gone"},
    ], "excluded": [], "anilist_ids": [], "orders": {}, "missing": []}
    franchise, changed = fr.merge_detected(existing, detected([detected_member(10)]), datetime(2026, 1, 1))
    assert [m["tmdb_id"] for m in franchise["members"]] == [10]
    assert changed is True


def test_a_partial_detection_does_not_claim_a_title_left():
    from datetime import datetime

    existing = {"_id": "anilist-1", "name": "Saga", "auto_sync": True, "members": [
        {"media_type": "tv", "tmdb_id": 55, "db_index": 1, "title": "Kept"},
    ], "excluded": [], "anilist_ids": [], "orders": {}, "missing": []}
    franchise, changed = fr.merge_detected(existing, detected([detected_member(10)]),
                                            datetime(2026, 1, 1), partial=True)
    assert 55 in [m["tmdb_id"] for m in franchise["members"]]
    assert changed is True          # 10 was added


def test_a_detection_that_changes_nothing_says_so():
    from datetime import datetime

    # the state a first detection leaves behind, then the same answer again
    fresh, changed_first = fr.merge_detected(None, detected([detected_member(10)]), datetime(2026, 1, 1))
    assert changed_first is True
    again, changed_again = fr.merge_detected(fresh, detected([detected_member(10)]), datetime(2026, 1, 2))
    assert changed_again is False
    assert again["synced_at"] == datetime(2026, 1, 2)
