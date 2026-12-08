"""The franchise admin endpoints: what the panel can do, and what it refuses.

The database is a small in-memory stand-in, so these tests describe the contract
(400 for bad input, 404 for a title that is gone) rather than MongoDB details.
"""

from datetime import datetime

import pytest
from fastapi import HTTPException, Response

from Backend.fastapi.routes import franchise_routes as routes


class FakeDb:
    def __init__(self, franchises=None, docs=None):
        self.franchises = {f["_id"]: dict(f) for f in franchises or []}
        self.docs = docs or {}
        self.saved = []
        self.deleted = []

    async def list_franchises(self):
        return [dict(f) for f in self.franchises.values()]

    async def get_franchise(self, franchise_id):
        found = self.franchises.get(franchise_id)
        return dict(found) if found else None

    async def save_franchise(self, franchise):
        self.franchises[franchise["_id"]] = dict(franchise)
        self.saved.append(dict(franchise))

    async def delete_franchise(self, franchise_id):
        self.franchises.pop(franchise_id, None)
        self.deleted.append(franchise_id)

    async def get_documents(self, refs, projection=None):
        found = []
        for ref in refs:
            doc = self.docs.get((ref.get("media_type"), ref.get("tmdb_id")))
            if doc:
                found.append(dict(doc))
        return found

    async def find_media_doc(self, media_type, tmdb_id):
        doc = self.docs.get((media_type, tmdb_id))
        return (dict(doc), 1) if doc else None


def series(tmdb_id=10, title="Series", episodes=(1, 2)):
    return {
        "media_type": "tv", "tmdb_id": tmdb_id, "title": title, "db_index": 1,
        "visibility": "public",
        "seasons": [{"season_number": 1, "episodes": [
            {"episode_number": n, "title": f"Episode {n}",
             "telegram": [{"id": f"f{tmdb_id}-{n}", "quality": "1080p"}]} for n in episodes
        ]}],
    }


def movie(tmdb_id=20, title="Film"):
    return {"media_type": "movie", "tmdb_id": tmdb_id, "title": title, "db_index": 1,
            "visibility": "public", "telegram": [{"id": f"m{tmdb_id}", "quality": "1080p"}]}


def stored(identifier="fr1", name="Saga", members=None, **extra):
    franchise = {
        "_id": identifier, "name": name, "source": "manual", "name_locked": True,
        "addon_visible": False, "default_order": "recommended", "orders": {},
        "members": members if members is not None else [
            {"media_type": "tv", "tmdb_id": 10, "db_index": 1, "title": "Series"},
            {"media_type": "movie", "tmdb_id": 20, "db_index": 1, "title": "Film"},
        ],
        "missing": [], "excluded": [], "anilist_ids": [],
        "created_at": datetime(2026, 1, 1), "updated_at": datetime(2026, 1, 1),
    }
    franchise.update(extra)
    return franchise


@pytest.fixture
def library(monkeypatch):
    database = FakeDb([stored()], {("tv", 10): series(), ("movie", 20): movie()})
    monkeypatch.setattr(routes, "db", database)
    return database


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------

async def test_listing_returns_a_summary_of_every_franchise(library):
    result = await routes.list_franchises_api()
    assert len(result["franchises"]) == 1
    assert result["franchises"][0]["name"] == "Saga"
    assert result["franchises"][0]["titles"] == 2
    assert "detection" in result


async def test_searching_matches_the_name_and_the_titles_in_it(library):
    assert len((await routes.list_franchises_api("sag"))["franchises"]) == 1
    assert len((await routes.list_franchises_api("film"))["franchises"]) == 1
    assert (await routes.list_franchises_api("nothing here"))["franchises"] == []


async def test_the_detail_lists_titles_in_watch_order_and_what_it_would_play(library):
    result = await routes.get_franchise_api("fr1")
    assert [t["title"] for t in result["titles"]] == ["Series", "Film"]
    assert result["order"]["items"]
    assert result["qualities"] == ["1080p"]
    assert result["playlist_url"].startswith("/api/media/playlist/franchise.m3u8")


async def test_an_unknown_franchise_is_a_404(library):
    with pytest.raises(HTTPException) as error:
        await routes.get_franchise_api("nosuch")
    assert error.value.status_code == 404


@pytest.mark.parametrize("bad", ["../../etc", "a b", "", "x" * 200])
async def test_a_malformed_franchise_id_is_refused_before_the_database(library, bad):
    with pytest.raises(HTTPException) as error:
        await routes.get_franchise_api(bad)
    assert error.value.status_code == 400


async def test_an_unknown_order_is_a_400_not_a_crash(library):
    with pytest.raises(HTTPException) as error:
        await routes.get_franchise_api("fr1", order="alphabetical")
    assert error.value.status_code == 400


async def test_the_franchises_of_one_library_title(library):
    result = await routes.media_franchises_api(10, "tv")
    assert [f["id"] for f in result["franchises"]] == ["fr1"]
    assert result["franchises"][0]["playlist_url"]
    assert (await routes.media_franchises_api(99, "movie"))["franchises"] == []


async def test_a_title_that_is_not_in_the_library_is_a_404(library):
    with pytest.raises(HTTPException) as error:
        await routes.add_franchise_member_api("fr1", {"media_type": "movie", "tmdb_id": 77})
    assert error.value.status_code == 404


# --------------------------------------------------------------------------
# Creating, editing, deleting
# --------------------------------------------------------------------------

async def test_creating_a_franchise_saves_and_returns_it(library):
    result = await routes.create_franchise_api({"name": "  New   Saga "})
    assert result["franchise"]["name"] == "New Saga"
    assert len(library.saved) == 1
    assert library.saved[0]["addon_visible"] is False


async def test_a_franchise_without_a_name_is_a_400(library):
    with pytest.raises(HTTPException) as error:
        await routes.create_franchise_api({"name": "   "})
    assert error.value.status_code == 400
    assert library.saved == []


async def test_renaming_locks_the_name_against_detection(library):
    result = await routes.update_franchise_api("fr1", {"name": "My Own Name"})
    assert result["franchise"]["name"] == "My Own Name"
    assert library.saved[-1]["name_locked"] is True


async def test_an_unknown_default_order_is_refused(library):
    with pytest.raises(HTTPException) as error:
        await routes.update_franchise_api("fr1", {"default_order": "alphabetical"})
    assert error.value.status_code == 400


async def test_switching_a_franchise_into_the_addon(library):
    result = await routes.update_franchise_api("fr1", {"addon_visible": True})
    assert result["franchise"]["addon_visible"] is True
    assert library.saved[-1]["addon_visible"] is True


async def test_deleting_a_franchise_leaves_the_library_alone(library):
    result = await routes.delete_franchise_api("fr1")
    assert library.deleted == ["fr1"]
    assert "untouched" in result["message"]
    assert len(library.docs) == 2


# --------------------------------------------------------------------------
# Orders
# --------------------------------------------------------------------------

async def test_previewing_an_order_saves_nothing(library):
    entries = [{"kind": "title", "media_type": "movie", "tmdb_id": 20}]
    result = await routes.preview_franchise_order_api("fr1", {"entries": entries})
    assert result["count"] == 1
    assert result["items"][0]["media_type"] == "movie"
    assert library.saved == []


async def test_previewing_a_bad_order_is_a_400(library):
    with pytest.raises(HTTPException) as error:
        await routes.preview_franchise_order_api("fr1", {"entries": [{"media_type": "movie"}]})
    assert error.value.status_code == 400


async def test_saving_an_order_stores_it_and_returns_the_new_detail(library):
    entries = [{"kind": "title", "media_type": "movie", "tmdb_id": 20},
               {"kind": "title", "media_type": "tv", "tmdb_id": 10}]
    result = await routes.save_franchise_order_api("fr1", "custom", {"entries": entries})
    assert library.saved[-1]["orders"]["custom"]["entries"] == \
        [{"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1},
         {"kind": "title", "media_type": "tv", "tmdb_id": 10, "db_index": 1}]
    assert result["order"]["used"] == "custom"


async def test_an_order_naming_a_title_outside_the_library_is_refused(library):
    entries = [{"kind": "title", "media_type": "movie", "tmdb_id": 777}]
    with pytest.raises(HTTPException) as error:
        await routes.save_franchise_order_api("fr1", "custom", {"entries": entries})
    assert error.value.status_code == 400
    assert "not in the library" in error.value.detail


async def test_the_release_order_cannot_be_saved(library):
    with pytest.raises(HTTPException) as error:
        await routes.save_franchise_order_api("fr1", "release", {"entries": []})
    assert error.value.status_code == 400


async def test_resetting_an_order_says_what_happened(library):
    library.franchises["fr1"]["orders"] = {"custom": {"entries": [
        {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1}]}}
    result = await routes.reset_franchise_order_api("fr1", "custom")
    assert "cleared" in result["message"]
    assert "custom" not in library.saved[-1]["orders"]


async def test_resetting_a_never_curated_recommended_order_still_answers(library):
    result = await routes.reset_franchise_order_api("fr1", "recommended")
    assert "automatic" in result["message"]
    with pytest.raises(HTTPException) as error:
        await routes.reset_franchise_order_api("fr1", "release")
    assert error.value.status_code == 400


# --------------------------------------------------------------------------
# Members by hand
# --------------------------------------------------------------------------

async def test_adding_a_title_from_the_library(library):
    result = await routes.add_franchise_member_api("fr1", {"media_type": "tv", "tmdb_id": 10})
    assert "already in this franchise" in result["message"]
    library.docs[("tv", 11)] = series(11, "Another series")
    result = await routes.add_franchise_member_api("fr1", {"media_type": "tv", "tmdb_id": 11})
    assert "added" in result["message"]
    assert any(m["tmdb_id"] == 11 for m in library.saved[-1]["members"])


async def test_removing_a_title_keeps_it_in_the_library(library):
    result = await routes.remove_franchise_member_api("fr1", "movie", 20)
    assert [m["tmdb_id"] for m in library.saved[-1]["members"]] == [10]
    assert ("movie", 20) in library.docs
    assert result["message"]


async def test_removing_a_title_with_a_bad_id_is_a_400(library):
    with pytest.raises(HTTPException) as error:
        await routes.remove_franchise_member_api("fr1", "book", 20)
    assert error.value.status_code == 400


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

async def test_detection_can_be_started_for_everything(library, monkeypatch):
    started = {}

    def fake_start(database, **options):
        started.update(options)
        return True

    monkeypatch.setattr(routes.fr, "start_detection", fake_start)
    result = await routes.detect_franchises_api({"refresh": True})
    assert result["started"] is True
    assert started == {"refresh_all": True}


async def test_detection_of_one_franchise_uses_its_anilist_ids(library, monkeypatch):
    library.franchises["fr1"]["anilist_ids"] = [20, "21", "not a number"]
    started = {}

    def fake_start(database, **options):
        started.update(options)
        return True

    monkeypatch.setattr(routes.fr, "start_detection", fake_start)
    await routes.detect_franchises_api({"franchise_id": "fr1"})
    assert started == {"refresh_ids": [20, 21]}


async def test_a_second_detection_says_one_is_already_running(library, monkeypatch):
    monkeypatch.setattr(routes.fr, "start_detection", lambda database, **kw: False)
    result = await routes.detect_franchises_api({})
    assert result["started"] is False
    assert "already running" in result["message"]


async def test_the_detection_status_is_readable(library):
    assert "detection" in await routes.detect_status_api()


# --------------------------------------------------------------------------
# The playlist, and who may see what in it
# --------------------------------------------------------------------------

def test_an_admin_session_may_play_anything():
    assert routes._viewer_may_play(None, {"visibility": "owner"}) is True


def test_a_token_only_gets_what_its_addon_shows():
    assert routes._viewer_may_play({"user_id": 5}, {"visibility": "owner"}) is False
    assert routes._viewer_may_play({"user_id": 5}, {"visibility": "public"}) is True


def test_the_owner_token_may_play_an_owner_only_title(monkeypatch):
    from Backend.config import Telegram

    monkeypatch.setattr(Telegram, "OWNER_ID", 5)
    assert routes._viewer_may_play({"user_id": 5}, {"visibility": "owner"}) is True


def test_the_wanted_quality_is_used_when_it_is_there():
    streams = [{"id": "a", "quality": "1080p"}, {"id": "b", "quality": "720p"}]
    assert routes._stream_for(streams, "720p") == ({"id": "b", "quality": "720p"}, True)


def test_a_missing_quality_falls_back_to_the_usual_first_file():
    streams = [{"id": "a", "quality": "1080p"}]
    # asked for a quality that is not there: the default file is used, and the
    # caller is told the wanted one was not found
    assert routes._stream_for(streams, "4K") == ({"id": "a", "quality": "1080p"}, False)
    assert routes._stream_for(streams, None) == ({"id": "a", "quality": "1080p"}, True)
    assert routes._stream_for([], None) == (None, True)


async def test_a_playlist_for_an_unknown_franchise_is_a_404(library):
    with pytest.raises(HTTPException) as error:
        await routes.export_franchise_m3u_api("nosuch")
    assert error.value.status_code == 404


async def test_a_playlist_holds_back_titles_a_token_may_not_see(library, monkeypatch):
    library.docs[("movie", 20)]["visibility"] = "owner"

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1", token=None, viewer={"user_id": 7})
    text = result.body.decode()
    assert "Film 20" not in text.replace("#", "")
    assert "may not see" in text


async def test_a_playlist_with_nothing_playable_is_a_404(library, monkeypatch):
    library.docs[("movie", 20)]["visibility"] = "owner"
    library.docs[("tv", 10)]["visibility"] = "owner"

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    with pytest.raises(HTTPException) as error:
        await routes.export_franchise_m3u_api("fr1", viewer={"user_id": 7})
    assert error.value.status_code == 404


async def test_a_token_that_cannot_stream_right_now_is_a_403(library):
    with pytest.raises(HTTPException) as error:
        await routes.export_franchise_m3u_api("fr1", viewer={"subscription_expired": True})
    assert error.value.status_code == 403


async def test_the_playlist_is_a_response_of_the_playlist_type(library, monkeypatch):
    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1")
    assert isinstance(result, Response)
    assert result.body.decode().startswith("#EXTM3U")


# --------------------------------------------------------------------------
# Playlist edge cases
# --------------------------------------------------------------------------

async def test_a_playlist_for_a_curated_order_mentions_what_it_left_out(library, monkeypatch):
    library.franchises["fr1"]["orders"] = {"custom": {"entries": [
        {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1}]}}

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1", order="custom")
    text = result.body.decode()
    assert "Not in this saved order: Series" in text
    assert result.headers["X-Franchise-Order"] == "custom"
    assert result.headers["X-Franchise-Items"] == "1"


async def test_an_uncurated_order_in_a_playlist_says_which_one_was_used(library, monkeypatch):
    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1", order="custom")
    text = result.body.decode()
    assert "has not been curated" in text
    assert result.headers["X-Franchise-Order"] == "recommended"


async def test_a_playlist_with_an_unknown_order_is_a_400(library):
    with pytest.raises(HTTPException) as error:
        await routes.export_franchise_m3u_api("fr1", order="alphabetical")
    assert error.value.status_code == 400


async def test_a_playlist_survives_a_season_number_that_is_not_a_number(library, monkeypatch):
    library.docs[("tv", 10)] = series(10, "Odd series")
    library.docs[("tv", 10)]["seasons"][0]["season_number"] = "special"
    library.docs[("tv", 10)]["seasons"][0]["episodes"] = [
        {"episode_number": "x", "title": "", "telegram": [{"id": "odd", "quality": "720p"}]}]

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1")
    text = result.body.decode()
    assert 'tvg-season="special"' in text
    assert "Odd series - SspecialEx" in text
    # the episodes without a title fall back to their tag, and no quality was asked for
    assert "Episode x" in text


# --------------------------------------------------------------------------
# More refusals
# --------------------------------------------------------------------------

async def test_setting_a_valid_default_order_sticks(library):
    result = await routes.update_franchise_api("fr1", {"default_order": "release"})
    assert result["franchise"]["default_order"] == "release"
    assert library.saved[-1]["default_order"] == "release"


async def test_adding_a_title_that_is_not_in_the_library_is_a_404(library):
    with pytest.raises(HTTPException) as error:
        await routes.add_franchise_member_api("fr1", {"media_type": "tv", "tmdb_id": 999})
    assert error.value.status_code == 404


async def test_adding_a_malformed_title_is_a_400(library, monkeypatch):
    async def broken(database, refs):
        raise ValueError("bad reference")

    monkeypatch.setattr(routes.fr, "load_docs", broken)
    with pytest.raises(HTTPException) as error:
        await routes.add_franchise_member_api("fr1", {"media_type": "tv"})
    assert error.value.status_code == 400


async def test_the_franchises_of_a_title_with_a_bad_type_is_a_400(library):
    with pytest.raises(HTTPException) as error:
        await routes.media_franchises_api("not a number", "tv")
    assert error.value.status_code == 400


async def test_a_playlist_names_the_quality_and_sanitises_the_name(library, monkeypatch):
    library.franchises["fr1"]["name"] = "Saga: Part/One?"
    library.franchises["fr1"]["members"][0]["title"] = "Series"

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1", quality="4K")
    text = result.body.decode()
    assert "items have no 4K file; their default files are used." in text
    # the filename is quoted for the browser and stripped of path characters
    assert "Saga_ Part_One_" in result.headers["content-disposition"]
    assert "[4K].m3u8" in result.headers["content-disposition"]


async def test_a_single_fallback_is_worded_in_the_singular(library, monkeypatch):
    library.franchises["fr1"]["members"] = [{"media_type": "movie", "tmdb_id": 20, "db_index": 1, "title": "Film"}]

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    text = (await routes.export_franchise_m3u_api("fr1", quality="4K")).body.decode()
    assert "# 1 item has no 4K file; its default file is used." in text


async def test_a_title_with_no_file_at_all_is_left_out_of_the_playlist(library, monkeypatch):
    library.docs[("movie", 20)] = {"media_type": "movie", "tmdb_id": 20, "title": "Film",
                                   "db_index": 1, "visibility": "public", "telegram": []}

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    result = await routes.export_franchise_m3u_api("fr1")
    text = result.body.decode()
    # the title is named in an explanatory comment, but never as an entry
    assert 'tvg-name="Film"' not in text
    assert "# Left out: Film has no file." in text
    assert "Series" in text
    # the count reports what the playlist really holds, not what it wanted to hold
    assert result.headers["X-Franchise-Items"] == "2"


async def test_a_stale_saved_order_explains_a_missing_title(library, monkeypatch):
    library.franchises["fr1"]["orders"] = {"custom": {"entries": [
        {"kind": "title", "media_type": "tv", "tmdb_id": 77, "db_index": 1},
        {"kind": "title", "media_type": "movie", "tmdb_id": 20, "db_index": 1}]}}

    async def contexts(token=None):
        return ("tok", "http://base")

    monkeypatch.setattr(routes, "playlist_context", contexts)
    text = (await routes.export_franchise_m3u_api("fr1", order="custom")).body.decode()
    assert "# Left out: " in text


def test_a_playlist_url_carries_the_order_and_quality():
    url = routes.playlist_url("fr1", order="custom", quality="4K")
    assert "franchise_id=fr1" in url
    assert "order=custom" in url
    assert "quality=4K" in url
    assert routes.playlist_url("fr1") == routes.playlist_url("fr1", "", "")


# --------------------------------------------------------------------------
# Stored documents whose shape is wrong
# --------------------------------------------------------------------------

def broken(members, **extra):
    """A franchise as an old document or a hand edit can leave it."""
    return stored(identifier="fr9", name="Broken", members=members, **extra)


@pytest.fixture
def broken_library(monkeypatch):
    database = FakeDb(
        [broken([None, {"media_type": "tv", "tmdb_id": 10}, {"media_type": "tv"}])],
        {("tv", 10): series()},
    )
    monkeypatch.setattr(routes, "db", database)
    return database


async def test_a_null_member_does_not_break_the_list(broken_library):
    """It used to raise AttributeError on `m.get('title')`, so the page was empty."""
    result = await routes.list_franchises_api()
    assert [f["titles"] for f in result["franchises"]] == [2]


async def test_a_null_member_does_not_break_the_detail_page(broken_library):
    result = await routes.get_franchise_api("fr9")
    assert [t["title"] for t in result["titles"]] == ["Series"]


async def test_a_saved_order_ignores_a_member_without_ids(broken_library):
    """A member that names no library record is not "not in the library"."""
    result = await routes.preview_franchise_order_api(
        "fr9", {"entries": [{"kind": "title", "media_type": "tv", "tmdb_id": 10}]}
    )
    assert result["count"] == 2  # the two episodes of the series
    assert result["problems"] == []


async def test_a_member_can_be_removed_from_a_franchise_with_bad_orders(monkeypatch):
    """`orders` that is not an object used to raise on `.values()`."""
    database = FakeDb(
        [broken([{"media_type": "tv", "tmdb_id": 10}], orders=[{"custom": {}}], excluded="nope")],
        {("tv", 10): series()},
    )
    monkeypatch.setattr(routes, "db", database)
    result = await routes.remove_franchise_member_api("fr9", "tv", 10)
    assert result["titles"] == []
    saved = database.saved[-1]
    assert saved["members"] == []
    assert saved["excluded"] == [{"media_type": "tv", "tmdb_id": 10}]
