"""Which anime are grouped into a franchise, and in what order."""

from Backend.helper.watch_order import WatchOrderBuilder, franchise_id_for


def title(anilist_id, name, year=None, media_type="tv", tmdb_id=None):
    return {
        "anilist_id": anilist_id, "title": name, "year": year,
        "media_type": media_type, "tmdb_id": tmdb_id or anilist_id, "db_index": 1,
    }


def rel(kind, anilist_id, name="", start_date=None, media="ANIME", fmt="TV"):
    return {
        "relation_type": kind, "anilist_id": anilist_id, "mal_id": anilist_id, "title": name or f"Title {anilist_id}",
        "type": media, "format": fmt, "start_date": start_date, "season_year": int(start_date[:4]) if start_date else None,
    }


def fetcher_for(table, calls=None):
    async def fetch(anilist_id):
        if calls is not None:
            calls.append(anilist_id)
        return table.get(anilist_id)
    return fetch


async def built(entries, table, **options):
    builder = WatchOrderBuilder(entries, relations_fetcher=fetcher_for(table), **options)
    await builder.fetch_relations()
    return builder


def member_ids(franchise):
    return [m["anilist_id"] for m in franchise["members"]]


async def test_sequels_are_grouped_in_story_order():
    table = {
        1: [rel("SEQUEL", 2, start_date="2007-02-15")],
        2: [rel("PREQUEL", 1, start_date="2002-10-03"), rel("SEQUEL", 3, start_date="2017-04-05")],
        3: [rel("PREQUEL", 2, start_date="2007-02-15")],
    }
    # The library lists them out of order on purpose
    builder = await built([title(3, "Boruto"), title(1, "Naruto"), title(2, "Shippuden")], table)
    [franchise] = builder.franchises()
    assert franchise["id"] == "anilist-1"
    assert member_ids(franchise) == [1, 2, 3]
    assert franchise["has_cycle"] is False
    assert builder.build()[("anilist", "2")] == {"watch_order_group": "anilist-1", "watch_order_index": 2}


async def test_similar_names_alone_do_not_group():
    builder = await built([title(1, "Fate/Zero"), title(2, "Fate/Zero 2")], {1: [], 2: []})
    assert builder.franchises() == []


async def test_a_single_library_title_is_not_a_franchise():
    table = {1: [rel("SEQUEL", 2)], 2: [rel("PREQUEL", 1)]}
    builder = await built([title(1, "One Piece")], table)
    assert builder.franchises() == []
    assert len(builder.franchises(min_library_entries=1)) == 1


async def test_a_title_outside_the_library_connects_two_that_are_in_it():
    # 1 -> 2 -> 3, and the library has only 1 and 3
    table = {
        1: [rel("SEQUEL", 2, "Middle", "2010-01-01")],
        2: [rel("PREQUEL", 1, start_date="2005-01-01"), rel("SEQUEL", 3, start_date="2015-01-01")],
        3: [rel("PREQUEL", 2, "Middle", "2010-01-01")],
    }
    builder = await built([title(1, "First"), title(3, "Third")], table)
    [franchise] = builder.franchises()
    assert member_ids(franchise) == [1, 3]
    assert [m["anilist_id"] for m in franchise["missing"]] == [2]
    assert franchise["missing"][0]["title"] == "Middle"


async def test_side_stories_and_movies_join_but_adaptations_do_not():
    table = {
        1: [rel("SIDE_STORY", 2, fmt="MOVIE"), rel("ADAPTATION", 3, media="MANGA", fmt="MANGA"), rel("CHARACTER", 4)],
        2: [rel("PARENT", 1)],
        4: [rel("CHARACTER", 1)],
    }
    builder = await built([title(1, "Show"), title(2, "Show the Movie", media_type="movie"), title(4, "Crossover")], table)
    [franchise] = builder.franchises()
    assert sorted(member_ids(franchise)) == [1, 2]


async def test_music_videos_are_left_out():
    table = {1: [rel("OTHER", 2, fmt="MUSIC"), rel("SEQUEL", 3)], 3: [rel("PREQUEL", 1)]}
    builder = await built([title(1, "Show"), title(2, "Show PV"), title(3, "Show 2")], table)
    [franchise] = builder.franchises()
    assert sorted(member_ids(franchise)) == [1, 3]


async def test_other_attaches_a_title_but_never_bridges_two_franchises():
    # 5 is "other" to both 1 and 3; that must not merge the two series
    table = {
        1: [rel("SEQUEL", 2), rel("OTHER", 5)],
        2: [rel("PREQUEL", 1)],
        3: [rel("SEQUEL", 4), rel("OTHER", 5)],
        4: [rel("PREQUEL", 3)],
        5: [rel("OTHER", 1), rel("OTHER", 3)],
    }
    builder = await built([title(n, f"T{n}") for n in (1, 2, 3, 4, 5)], table)
    groups = sorted(sorted(member_ids(f)) for f in builder.franchises())
    assert len(groups) == 2
    assert {1, 2} <= set(groups[0]) and {3, 4} <= set(groups[1])
    assert not ({1, 2} & set(groups[1])) and not ({3, 4} & set(groups[0]))


async def test_a_loop_in_the_relations_still_gives_an_order():
    table = {
        1: [rel("SEQUEL", 2, start_date="2001-01-01"), rel("PREQUEL", 2, start_date="2001-01-01")],
        2: [rel("SEQUEL", 1, start_date="2000-01-01"), rel("PREQUEL", 1, start_date="2000-01-01")],
    }
    builder = await built([title(1, "A", 2000), title(2, "B", 2001)], table)
    [franchise] = builder.franchises()
    assert franchise["has_cycle"] is True
    assert sorted(member_ids(franchise)) == [1, 2]


async def test_the_request_limit_leaves_the_rest_pending():
    table = {n: [rel("SEQUEL", n + 1)] for n in range(1, 6)}
    calls = []
    builder = WatchOrderBuilder([title(n, f"T{n}") for n in range(1, 6)], relations_fetcher=fetcher_for(table, calls), max_requests=2)
    await builder.fetch_relations()
    assert builder.requests_made == 2 and len(calls) == 2
    assert builder.incomplete and builder.pending


async def test_known_relations_cost_no_request():
    table = {1: [rel("SEQUEL", 2)], 2: [rel("PREQUEL", 1)]}
    calls = []
    builder = WatchOrderBuilder(
        [title(1, "A"), title(2, "B")], relations_fetcher=fetcher_for({}, calls), relations_cache=dict(table),
    )
    await builder.fetch_relations()
    assert calls == [] and builder.requests_made == 0
    assert len(builder.franchises()) == 1


async def test_an_unanswered_title_falls_back_to_what_was_known_before():
    old = {1: [rel("SEQUEL", 2)], 2: [rel("PREQUEL", 1)]}
    builder = WatchOrderBuilder(
        [title(1, "A"), title(2, "B")], relations_fetcher=fetcher_for({}), stale_cache=old,
    )
    await builder.fetch_relations()
    assert builder.failed == set() and builder.stale_used == {1, 2}
    assert builder.fetched == {}, "an old answer must not be stored as a fresh one"
    assert len(builder.franchises()) == 1


async def test_an_unanswered_title_without_history_is_reported():
    builder = await built([title(1, "A"), title(2, "B")], {1: [rel("SEQUEL", 2)]})
    assert builder.failed == {2}


async def test_two_library_titles_with_one_id_are_both_kept():
    table = {1: [rel("SEQUEL", 2)], 2: [rel("PREQUEL", 1)]}
    entries = [title(1, "Show", tmdb_id=10), title(1, "Show (other copy)", tmdb_id=11), title(2, "Show 2", tmdb_id=12)]
    builder = await built(entries, table)
    [franchise] = builder.franchises()
    assert sorted(e["tmdb_id"] for m in franchise["members"] for e in m["entries"]) == [10, 11, 12]


def test_the_franchise_id_does_not_depend_on_the_order_titles_are_found():
    assert franchise_id_for([("anilist", "1735"), ("anilist", "20")]) == "anilist-20"
    assert franchise_id_for([("anilist", "20"), ("anilist", "1735")]) == "anilist-20"
    assert franchise_id_for([]) is None


# ----- reading relations from AniList -----

def anilist_answer(*edges):
    return {"data": {"Media": {"relations": {"edges": [
        {"relationType": kind, "node": {
            "id": anilist_id, "idMal": anilist_id, "title": {"english": f"T{anilist_id}"}, "type": "ANIME", "format": "TV",
            "startDate": start,
        }}
        for kind, anilist_id, start in edges
    ]}}}}


async def test_relations_carry_the_start_date(monkeypatch):
    from Backend.helper.metadata.providers import anilist

    async def post(payload):
        return anilist_answer(("SEQUEL", 2, {"year": 2007, "month": 2, "day": 15}), ("PREQUEL", 3, {"year": 1999, "month": None, "day": None}), ("OTHER", 4, None))

    monkeypatch.setattr(anilist, "_rate_limited_post", post)
    monkeypatch.setattr(anilist, "_ID_CACHE", {})
    found = await anilist.get_anilist_relations(900001)
    assert [r["start_date"] for r in found] == ["2007-02-15", "1999", None]


async def test_a_failed_read_is_tried_again_and_an_empty_answer_is_not_a_failure(monkeypatch):
    from Backend.helper.metadata.providers import anilist

    answers = [None, anilist_answer(), anilist_answer(("SEQUEL", 2, None))]
    asked = []

    async def post(payload):
        asked.append(payload["variables"]["id"])
        return answers[len(asked) - 1]

    monkeypatch.setattr(anilist, "_rate_limited_post", post)
    monkeypatch.setattr(anilist, "_ID_CACHE", {})

    assert await anilist.get_anilist_relations(900002) is None, "AniList did not answer"
    assert await anilist.get_anilist_relations(900002) == [], "asked again; the title has no relations"
    assert await anilist.get_anilist_relations(900002) == [], "remembered"
    assert len(asked) == 2
    fresh = await anilist.get_anilist_relations(900002, fresh=True)
    assert len(asked) == 3 and [r["anilist_id"] for r in fresh] == [2]
