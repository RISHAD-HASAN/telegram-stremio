"""Cover picture tracks are hidden, and a file that is shorter than it says is named damaged. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest

from Backend.fastapi.routes import stream_routes
from Backend.helper import edl
from Backend.helper.encrypt import decode_string, encode_string
from Backend.helper.file_db import open_file_db

PARTS = [{"chat_id": 1, "msg_id": n} for n in (5, 6, 7)]
MB = 1 << 20


def element(name, data):
    return bytes.fromhex(name) + (len(data) | 1 << 56).to_bytes(8, "big") + data


def track(kind=1, codec=b"V_MPEG4/ISO/AVC", private=None):
    return element("ae", element("83", bytes([kind])) + element("86", codec)
                   + (element("63a2", private) if private is not None else b""))


def vfw(fourcc):
    return {"codec": b"V_MS/VFW/FOURCC", "private": bytes(16) + fourcc + bytes(20)}


FILM, SOUND, COVER = track(), track(2, b"A_AAC"), track(**vfw(b"MPNG"))


def mkv(tracks, fonts=b""):
    seeks = element("4dbb", element("53ab", bytes.fromhex("1941a469")) + element("53ac", b"\x63")) if fonts else b""
    return element("1a45dfa3", b"x") + element("18538067", (element("114d9b74", seeks) if fonts else b"")
                   + element("1654ae6b", b"".join(tracks)) + (element("1941a469", fonts) if fonts else b"")
                   + element("1f43b675", b"pictures"))


def place(data, entry):
    return [data.index(entry), len(entry)]


def covers(*tracks):
    return edl.read_layout(mkv(tracks))["covers"]


# --- which tracks are covers

@pytest.mark.parametrize("cover", [
    track(codec=b"V_MJPEG"), track(codec=b"V_MJPEG\0"), COVER, track(**vfw(b"MJPG")), track(**vfw(b"mpng")),
    track(**vfw(b"mjpg")),
])
def test_a_second_still_picture_track_is_a_cover(cover):
    data = mkv([FILM, SOUND, cover])
    assert edl.read_layout(data)["covers"] == [place(data, cover)]


@pytest.mark.parametrize("second", [
    track(), track(codec=b"V_MPEGH/ISO/HEVC"), track(**vfw(b"XVID")), track(codec=b"V_MS/VFW/FOURCC"),
    track(kind=2, codec=b"V_MJPEG"), track(codec=b"V_OTHER", private=bytes(16) + b"MPNG"),
])
def test_other_tracks_are_no_cover(second):
    assert covers(FILM, SOUND, second) == []


def test_the_first_video_track_is_never_hidden():
    assert covers(COVER, SOUND) == []
    assert covers(COVER, FILM) == []  # a cover before the film: nothing unless a second still follows
    later = track(codec=b"V_MJPEG")
    data = mkv([SOUND, COVER, FILM, later])
    assert edl.read_layout(data)["covers"] == [place(data, later)]


def test_several_covers_are_all_found():
    other = track(codec=b"V_MJPEG")
    data = mkv([FILM, COVER, other])
    assert edl.read_layout(data)["covers"] == [place(data, COVER), place(data, other)]


def test_only_an_entry_that_is_completely_inside_the_head_counts():
    data = mkv([FILM, COVER])
    end = sum(place(data, COVER))
    assert edl.read_layout(data[:end])["covers"] == [place(data, COVER)]
    for cut in (end - 1, data.index(COVER) + 12, data.index(COVER) + 3):
        assert edl.read_layout(data[:cut])["covers"] == []


@pytest.mark.parametrize("head", [b"", b"piece", b"\0\0\0\x18ftypisom", b"PK\x03\x04"])
def test_other_files_have_no_covers(head):
    assert edl.read_layout(head)["covers"] == []


# --- hiding them

def hidden_url(url, *places):
    return url + "?hide=" + ",".join(f"{a}-{b}" for a, b in sorted(places)) if places else url


def timeline(*urls):
    return "# mpv EDL v0\n" + "".join(f"%{len(url)}%{url},0.000,title=\u2060\n" for url in urls)


@pytest.fixture
def library(tmp_path, monkeypatch):
    stream_id = asyncio.run(encode_string({"parts": PARTS[:2]}))
    client = open_file_db(str(tmp_path / "library.db"))
    monkeypatch.setattr(edl, "db", SimpleNamespace(dbs={"tracking": client["tracking"]}))
    monkeypatch.setattr(edl, "addon_token", lambda: "t")
    monkeypatch.setattr(edl, "FFPROBE", "ffprobe")
    monkeypatch.setattr(edl, "SEARCH_DELAY", 0)
    monkeypatch.setattr(edl, "_read", lambda *spot: None)
    monkeypatch.setattr(edl, "_read_ahead", lambda *spot: None)
    monkeypatch.setattr(edl, "find_seams", lambda urls: [None])
    monkeypatch.setattr(edl, "_untrimmed", {})  # other test files use the same stream id
    return stream_id


def opened(stream_id, urls=("a", "b")):
    async def run():
        text = await edl.open_edl(stream_id, list(urls))
        await asyncio.gather(*edl._searches.values())
        return text

    return asyncio.run(run())


def stored(stream_id):
    return asyncio.run(edl._store().find_one({"_id": stream_id}))


@pytest.mark.parametrize("fonts", [b"", b"same fonts"])
def test_covers_are_hidden_in_every_part_and_the_first_keeps_its_fonts(library, monkeypatch, fonts):
    data, searched = mkv([FILM, SOUND, COVER], fonts), []
    layout = edl.read_layout(data)
    monkeypatch.setattr(edl, "read_head", lambda url: data)
    monkeypatch.setattr(edl, "find_seams", lambda urls: searched.extend(urls) or [None])
    cover = place(data, COVER)
    rest = [cover, layout["entry"], layout["fonts"]] if fonts else [cover]

    assert opened(library) == timeline(hidden_url("a", cover), hidden_url("b", *rest))
    # the search for the joins reads the parts without covers and fonts
    assert [url.partition("?")[2] for url in searched] == [hidden_url("", *rest)[1:]] * 2


def test_a_part_with_other_fonts_keeps_them_and_loses_its_cover(library, monkeypatch):
    first, second = mkv([FILM, COVER], b"same fonts"), mkv([FILM, COVER], b"other fonts!!")
    asyncio.run(edl._store().update_one({"_id": library}, {"$set": {
        "seams": [None], "layouts": [edl.read_layout(first), edl.read_layout(second)]}}, upsert=True))
    assert opened(library) == timeline(hidden_url("a", place(first, COVER)), hidden_url("b", place(second, COVER)))


def test_without_covers_the_timeline_is_as_before(library, monkeypatch):
    data = mkv([FILM, SOUND], b"same fonts")
    layout = edl.read_layout(data)
    monkeypatch.setattr(edl, "read_head", lambda url: data)
    assert opened(library) == timeline("a", "b?hide={}-{},{}-{}".format(*layout["entry"], *layout["fonts"]))


def test_reading_through_the_hidden_place_leaves_the_film_without_that_track():
    data = mkv([FILM, SOUND, COVER], b"f" * 300)
    layout = edl.read_layout(data)
    places = sorted(layout["covers"] + [layout["entry"], layout["fonts"]])

    async def fetch(first, last):
        async def body():
            yield data[first:last + 1]
        return body()

    async def read():
        return b"".join([c async for c in stream_routes.hide_elements(fetch, 0, len(data) - 1, places)])

    seen = asyncio.run(read())
    offset, length = layout["covers"][0]
    assert len(seen) == len(data) and seen[offset] == 0xEC and next(edl._elements(seen[offset:]))[3] == length
    assert COVER not in seen and FILM in seen and SOUND in seen
    assert edl.read_layout(seen)["covers"] == []


def test_layouts_without_covers_are_read_again_once_and_the_joins_stay(library, monkeypatch):
    data, reads = mkv([FILM, COVER]), []
    old = {"fonts": None, "entry": None, "cues": None}
    seams = [[90.0, 0.5, 100.0]]
    asyncio.run(edl._store().update_one({"_id": library}, {"$set": {
        "seams": seams, "ends": True, "all_fonts": True, "layouts": [old, old]}}, upsert=True))
    monkeypatch.setattr(edl, "read_head", lambda url: reads.append(url) or data)
    monkeypatch.setattr(edl, "find_seams", None)  # the joins are not searched again

    first = opened(library)
    assert len(reads) == 2 and hidden_url("", place(data, COVER)) in first and "a?hide" in first
    assert ",0.000,90.000," in first
    assert stored(library)["seams"] == seams
    assert [layout["covers"] for layout in stored(library)["layouts"]] == [[place(data, COVER)]] * 2
    assert opened(library) == first and len(reads) == 2


def test_new_layouts_carry_no_marker_and_are_kept_even_without_covers(library, monkeypatch):
    reads = []
    monkeypatch.setattr(edl, "read_head", lambda url: reads.append(url) or mkv([FILM]))
    opened(library)
    opened(library)
    assert len(reads) == 2 and "all_fonts" not in stored(library)


def test_byte_split_pieces_are_not_read_again(library, monkeypatch):
    asyncio.run(edl._store().update_one({"_id": library}, {"$set": {"seams": None}}, upsert=True))
    monkeypatch.setattr(edl, "read_head", None)
    assert opened(library) is None


# --- damaged files

def movie(declared, size_bytes=8):
    """The head of an MKV file whose segment ends at byte `declared` of the file; None: of unknown size."""
    start = element("1a45dfa3", b"x") + bytes.fromhex("18538067")
    size = (1 << 7 * size_bytes) - 1 if declared is None else declared - len(start) - size_bytes
    return start + (size | 1 << 7 * size_bytes).to_bytes(size_bytes, "big") + element("1f43b675", b"pictures")


def telegram(monkeypatch, *files):
    """`files`: (head, real size) of each part, served as this server answers a range."""
    stream_id = asyncio.run(encode_string({"parts": PARTS[:len(files)]} if len(files) > 1 else PARTS[0]))
    monkeypatch.setattr(edl, "addon_token", lambda: "t")
    asked = []

    class Answer:
        def __init__(self, head, size):
            self.head, self.headers = head, {"Content-Range": f"bytes 0-{min(size, 65536) - 1}/{size}"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self):
            return self.head

    def open_own(request, timeout):
        asked.append((request.get_header("Range"), request.get_header("User-agent"), timeout))
        number = asyncio.run(decode_string(request.full_url.split("/")[-2]))["msg_id"] - 5
        return Answer(*files[number])

    monkeypatch.setattr(edl, "_open_own", open_own)
    return stream_id, asked


def damaged(monkeypatch, *files):
    stream_id, _ = telegram(monkeypatch, *files)
    return asyncio.run(edl.damaged(stream_id))


TOTAL = 700 * MB


@pytest.mark.parametrize("real, expected", [
    (TOTAL, False), (TOTAL - 3, False), (TOTAL + 3, False), (TOTAL - MB, False), (TOTAL + 5 * MB, False),
    (TOTAL - MB - 1, True), (TOTAL // 2, True), (30_000, True),
])
def test_a_single_file_is_damaged_when_more_than_a_mib_is_missing(monkeypatch, real, expected):
    assert damaged(monkeypatch, (movie(TOTAL), real)) is expected


@pytest.mark.parametrize("size_bytes", [1, 4, 8])
def test_a_segment_of_unknown_size_is_not_damaged(monkeypatch, size_bytes):
    assert damaged(monkeypatch, (movie(None, size_bytes), 100)) is False


@pytest.mark.parametrize("head", [b"\0\0\0\x18ftypisom" + bytes(100), b"PK\x03\x04" + bytes(100), b"", b"piece"])
def test_other_files_are_not_damaged(monkeypatch, head):
    assert damaged(monkeypatch, (head, 1000)) is False


def test_one_request_for_each_part_as_the_server_itself(monkeypatch):
    stream_id, asked = telegram(monkeypatch, (movie(TOTAL), TOTAL), (movie(TOTAL), TOTAL))
    assert asyncio.run(edl.damaged(stream_id)) is False
    assert asked == [("bytes=0-65535", None, 60)] * 2


@pytest.mark.parametrize("bad", [0, 1, 2])
def test_one_bad_part_among_good_ones_is_reported(monkeypatch, bad):
    files = [(movie(TOTAL), TOTAL - 10 * MB if n == bad else TOTAL) for n in range(3)]
    assert damaged(monkeypatch, *files) is True


def test_parts_with_their_own_header_do_not_make_up_for_each_other(monkeypatch):
    assert damaged(monkeypatch, (movie(TOTAL), TOTAL - 10 * MB), (movie(TOTAL), TOTAL + 10 * MB)) is True


@pytest.mark.parametrize("last, expected", [(100 * MB, False), (100 * MB - 5, False), (90 * MB, True)])
def test_byte_split_pieces_are_counted_together(monkeypatch, last, expected):
    files = (movie(TOTAL), 300 * MB), (b"piece", 300 * MB), (b"piece", last)
    assert damaged(monkeypatch, *files) is expected


def test_pieces_count_to_the_part_before_them(monkeypatch):
    files = (movie(500 * MB), 300 * MB), (b"piece", 200 * MB), (movie(TOTAL), 100 * MB)
    assert damaged(monkeypatch, *files) is True
    assert damaged(monkeypatch, files[0], files[1], (movie(TOTAL), TOTAL)) is False


def test_the_route_answers_and_says_false_when_reading_fails(monkeypatch):
    def ask(stream_id):
        return asyncio.run(stream_routes.damaged_handler("t", stream_id, token_data={}))

    stream_id, _ = telegram(monkeypatch, (movie(TOTAL), MB))
    assert ask(stream_id) == {"damaged": True}
    stream_id, _ = telegram(monkeypatch, (movie(TOTAL), TOTAL))
    assert ask(stream_id) == {"damaged": False}

    def offline(request, timeout):
        raise OSError("offline")

    monkeypatch.setattr(edl, "_open_own", offline)
    assert ask(stream_id) == {"damaged": False}
    assert ask("not an id") == {"damaged": False}


def test_the_route_checks_the_token():
    route = next(r for r in stream_routes.router.routes if r.path == "/damaged/{token}/{id}")
    assert route.methods == {"GET"}
    assert [d.call for d in route.dependant.dependencies] == [stream_routes.resolve_token]
