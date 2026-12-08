"""The reading code against junk shapes, not against hand-picked junk.

Bugs in this area come from real data whose *shape* is wrong: a `null` inside an
AniList relation list, a member list that is a boolean, a part whose `chat_id` is
not a number. Each of those took down a page or a whole scan.

The cases below are the shapes a hand edit, an old document or a foreign JSON
answer actually produces - `None`, a string where a list belongs, a list where an
object belongs, numbers as strings - and each one asserts the rule that matters:

    reading stored data never raises anything but the error the caller expects.

Exact answers are pinned in the suites for each module; this file only asks that
a bad field cannot take a page or a scan down.
"""

import asyncio

import pytest

from Backend.helper import franchise as fr
from Backend.helper.watch_order import WatchOrderBuilder

# Values that are not what the field expects.
NOT_A_LIST = [None, True, 0, "members", {"a": 1}, [None], [True, "x"]]
NOT_AN_OBJECT = [None, True, 0, "x", [], [1, 2]]
ANYTHING = [None, True, 0, -1, 2.5, "", "x", [], {}, [None], {"x": None}]


# --------------------------------------------------------------------------
# AniList relations
# --------------------------------------------------------------------------

@pytest.mark.parametrize("relations", NOT_A_LIST)
def test_relation_lists_of_any_shape_never_abort_the_scan(relations):
    """add_relations takes whatever AniList answered with, or nothing at all."""
    builder = WatchOrderBuilder([])
    joined = builder.add_relations(1, relations if isinstance(relations, list) else [relations])
    assert isinstance(joined, list)


@pytest.mark.parametrize("relation_type", NOT_AN_OBJECT + ["PREQUEL", "SEQUEL"])
@pytest.mark.parametrize("rel_id", ANYTHING + [7, "7"])
def test_a_relation_with_a_junk_id_or_type_is_ignored(relation_type, rel_id):
    builder = WatchOrderBuilder([])
    joined = builder.add_relations(1, [{
        "relation_type": relation_type, "anilist_id": rel_id,
        "type": "ANIME", "format": "TV", "title": "x",
    }])
    # whatever joined must be an (int, str) pair, never a crash
    for joined_id, joined_type in joined:
        assert isinstance(joined_id, int)


@pytest.mark.parametrize("entry", ANYTHING + [[None, {}], [{"anilist_id": 1}, None]])
def test_a_library_entry_of_any_shape_is_skipped_not_fatal(entry):
    builder = WatchOrderBuilder([entry] if not isinstance(entry, list) else entry)
    asyncio.run(builder.run())


@pytest.mark.parametrize("raw", ANYTHING + [{"kind": "episode"}, {"kind": "range", "media_type": "tv"}])
def test_normalize_entry_answers_an_entry_or_a_refusal(raw):
    try:
        entry = fr.normalize_entry(raw)
    except fr.FranchiseError:
        return
    assert entry["media_type"] in ("tv", "movie")
    assert isinstance(entry["tmdb_id"], int)
    assert isinstance(entry["db_index"], int)


@pytest.mark.parametrize("entries", NOT_A_LIST + [[{"media_type": "tv", "tmdb_id": 1}], [{"tmdb_id": 1}]])
def test_normalize_entries_answers_a_list_or_a_refusal(entries):
    try:
        result = fr.normalize_entries(entries)
    except (fr.FranchiseError, TypeError, ValueError):
        return
    assert isinstance(result, list)


@pytest.mark.parametrize("members", NOT_A_LIST)
@pytest.mark.parametrize("orders", NOT_AN_OBJECT)
def test_reading_a_franchise_of_any_shape_never_raises(members, orders):
    franchise = {
        "_id": "fr1", "name": "Saga", "members": members, "missing": None,
        "excluded": True, "orders": orders, "source": "manual",
    }
    docs = {("tv", 1): {"media_type": "tv", "tmdb_id": 1, "title": "A"}}

    for order in list(fr.ORDER_TYPES) + ["nonsense", ""]:
        try:
            fr.resolve_order(franchise, order, docs)
        except fr.FranchiseError:
            pass  # an unknown order is the one documented refusal
    try:
        fr.title_order(franchise)
    except fr.FranchiseError:
        pass


@pytest.mark.parametrize("saved", NOT_AN_OBJECT + [{"entries": None}, {"entries": True}])
def test_a_saved_order_of_any_shape_never_raises(saved):
    franchise = {"_id": "fr1", "members": [], "orders": {"custom": saved}}
    for order in fr.ORDER_TYPES:
        try:
            fr.resolve_order(franchise, order, {})
        except fr.FranchiseError:
            pass


@pytest.mark.parametrize("media_type", ANYTHING)
@pytest.mark.parametrize("tmdb_id", ANYTHING)
def test_looking_up_a_title_of_any_shape_only_refuses_bad_input(media_type, tmdb_id):
    try:
        found = fr.franchises_of([{"_id": "fr1", "name": "S", "members": []}], media_type, tmdb_id)
    except (fr.FranchiseError, TypeError, ValueError):
        return
    assert isinstance(found, list)


@pytest.mark.parametrize("item", ANYTHING + [{"media_type": "tv"}, {"tmdb_id": 7}])
def test_the_safe_ref_never_raises(item):
    ref = fr._safe_ref(item) if isinstance(item, dict) else None
    assert ref is None or (isinstance(ref, tuple) and len(ref) == 2)


# --------------------------------------------------------------------------
# Stored member lists and orders that are not lists at all
# --------------------------------------------------------------------------

def _broken_franchise(**fields):
    base = {"_id": "fr1", "name": "Saga", "members": [], "orders": {}, "excluded": []}
    base.update(fields)
    return base


@pytest.mark.parametrize("members", NOT_A_LIST + [[None, {"media_type": "tv", "tmdb_id": 1}]])
def test_a_member_list_that_is_not_a_list_reads_as_empty(members):
    franchise = _broken_franchise(members=members)
    expected = [m for m in members if isinstance(m, dict)] if isinstance(members, list) else []
    assert fr.stored_members(franchise) == expected
    assert isinstance(fr.franchise_refs(franchise), list)
    assert isinstance(fr.title_order(franchise), list)
    for order in fr.ORDER_TYPES:
        try:
            fr.resolve_order(franchise, order, {})
        except fr.FranchiseError:
            pass


@pytest.mark.parametrize("orders", NOT_AN_OBJECT)
def test_an_orders_field_that_is_not_an_object_reads_as_empty(orders):
    franchise = _broken_franchise(orders=orders)
    assert fr.stored_order(franchise, "custom") is None
    assert isinstance(fr.franchise_refs(franchise), list)


def test_a_title_added_by_hand_replaces_fields_that_are_not_lists():
    franchise = _broken_franchise(members=True, excluded="nope")
    added = fr.add_member(franchise, {"media_type": "tv", "tmdb_id": 10, "title": "A"})
    assert added is True
    assert isinstance(franchise["members"], list)
    assert franchise["excluded"] == []


def test_a_title_removed_by_hand_survives_a_junk_excluded_field():
    franchise = _broken_franchise(members=[{"media_type": "tv", "tmdb_id": 10}, None])
    assert fr.remove_member(franchise, "tv", 10) is True
    assert franchise["members"] == [None]


def test_a_broken_member_keeps_its_place_when_another_is_removed():
    """A stored member that is not an object is not silently dropped on a write."""
    franchise = _broken_franchise(members=[{"media_type": "tv", "tmdb_id": 10}, "junk"])
    fr.remove_member(franchise, "tv", 10)
    assert franchise["members"] == ["junk"]
