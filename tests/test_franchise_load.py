"""Reading library records for a franchise, including a title that moved between
storage databases, and the detection state machine."""



from Backend.helper import franchise as fr


class FakeDb:
    """Just enough of the database for franchise.load_docs / detection."""

    def __init__(self, batch=None, fallback=None, batch_raises=False):
        self.batch = batch or []
        self.fallback = fallback or {}
        self.batch_raises = batch_raises
        self.batch_calls = []
        self.find_calls = []

    async def get_documents(self, refs, projection=None):
        self.batch_calls.append(list(refs))
        if self.batch_raises:
            raise RuntimeError("database is down")
        return [dict(d) for d in self.batch]

    async def find_media_doc(self, media_type, tmdb_id):
        self.find_calls.append((media_type, tmdb_id))
        found = self.fallback.get((media_type, tmdb_id))
        if found is None:
            return None
        doc, index = found
        return dict(doc), index


def ref(tmdb_id, media_type="tv", db_index=1):
    return {"media_type": media_type, "tmdb_id": tmdb_id, "db_index": db_index}


async def test_a_title_found_in_the_batch_needs_no_second_read():
    db = FakeDb(batch=[{"media_type": "tv", "tmdb_id": 10, "title": "Found"}])
    docs = await fr.load_docs(db, [ref(10)])
    assert docs[("tv", 10)]["title"] == "Found"
    assert db.find_calls == []


async def test_the_media_type_is_inferred_when_the_record_does_not_say():
    db = FakeDb(batch=[{"tmdb_id": 10, "seasons": []}])
    docs = await fr.load_docs(db, [ref(10)])
    assert docs[("tv", 10)]["media_type"] == "tv"

    db = FakeDb(batch=[{"tmdb_id": 20}])
    docs = await fr.load_docs(db, [ref(20, "movie")])
    assert docs[("movie", 20)]["media_type"] == "movie"


async def test_a_title_that_moved_to_another_database_is_still_found():
    db = FakeDb(fallback={("tv", 10): ({"tmdb_id": 10, "title": "Moved", "_id": 7}, 2)})
    docs = await fr.load_docs(db, [ref(10)])
    assert docs[("tv", 10)]["title"] == "Moved"
    assert docs[("tv", 10)]["db_index"] == 2


async def test_a_title_nowhere_is_none_not_an_error():
    docs = await fr.load_docs(FakeDb(), [ref(10)])
    assert docs == {("tv", 10): None}


async def test_a_failing_batch_read_falls_back_to_one_by_one():
    db = FakeDb(batch_raises=True, fallback={("tv", 10): ({"tmdb_id": 10, "title": "Found"}, 1)})
    docs = await fr.load_docs(db, [ref(10)])
    assert docs[("tv", 10)]["title"] == "Found"


async def test_a_broken_reference_is_skipped_not_fatal():
    db = FakeDb(batch=[{"media_type": "tv", "tmdb_id": 10, "title": "Ok"}])
    docs = await fr.load_docs(db, [{"media_type": "tv"}, {"media_type": "movie"}, ref(10)])
    assert docs == {("tv", 10): docs[("tv", 10)]}


async def test_the_database_the_reference_names_is_asked_for_first():
    db = FakeDb()
    await fr.load_docs(db, [ref(10, db_index=3)])
    assert db.batch_calls[0] == [{"media_type": "tv", "tmdb_id": 10, "db_index": 3}]


async def test_a_record_found_in_the_wrong_database_takes_its_own_index():
    db = FakeDb(fallback={("tv", 10): ({"tmdb_id": 10, "_id": "abc"}, 4)})
    docs = await fr.load_docs(db, [ref(10, db_index=1)])
    assert docs[("tv", 10)]["db_index"] == 4


async def test_duplicate_references_are_asked_for_once():
    db = FakeDb()
    await fr.load_docs(db, [ref(10), ref(10), ref(10, db_index=2)])
    assert len(db.batch_calls[0]) == 1


# --------------------------------------------------------------------------
# Detection state
# --------------------------------------------------------------------------

def test_detection_starts_from_a_clean_state():
    assert fr.detect_state["running"] is False
    assert fr.detect_state["status"] == "idle"


def test_an_empty_franchise_is_never_shown_in_the_addon():
    franchise = fr.new_franchise("Empty")
    assert franchise["addon_visible"] is False
    assert franchise["members"] == []


def test_a_manually_made_franchise_has_a_random_id_so_two_never_clash():
    ids = {fr.new_franchise("Same name")["_id"] for _ in range(20)}
    assert len(ids) == 20


def test_member_metadata_is_carried_from_the_library_record():
    doc = {
        "media_type": "tv", "tmdb_id": 10, "db_index": 2, "title": "Bakemonogatari",
        "anilist_id": 5081, "mal_id": 5081, "release_year": 2009,
    }
    saved = fr.member_from_doc(doc, {"manual": True})
    assert saved["tmdb_id"] == 10
    assert saved["db_index"] == 2
    assert saved["anilist_id"] == 5081
    assert saved["year"] == 2009
    assert saved["manual"] is True


def test_an_untitled_record_still_gets_a_name():
    assert fr.member_from_doc({"media_type": "movie", "tmdb_id": 1})["title"] == "Untitled"
