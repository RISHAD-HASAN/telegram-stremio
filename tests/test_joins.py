"""Split videos play as one: they start at once, the joins are found while they play and kept. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest

from Backend.fastapi.routes import stream_routes
from Backend.helper import edl
from Backend.helper.encrypt import encode_string
from Backend.helper.file_db import open_file_db

PARTS = [{"chat_id": 1, "msg_id": 5}, {"chat_id": 1, "msg_id": 6}]
MKV = b"\x1a\x45\xdf\xa3"


def element(name, data):
    return bytes.fromhex(name) + (len(data) | 1 << 56).to_bytes(8, "big") + data


def mkv(fonts: bytes):
    contents = b"".join(element("4dbb", element("53ab", bytes.fromhex(name)) + element("53ac", bytes([at])))
                        for name, at in (("1941a469", 99), ("1c53bb6b", 200)))
    tail = element("1941a469", fonts) if fonts else b""
    return element("1a45dfa3", b"x") + element("18538067", element("114d9b74", contents) + tail + element("1f43b675", b"pictures"))


def fonts_of(head):
    return edl.read_layout(head)["fonts"]


def hidden(url, head):
    layout = edl.read_layout(head)
    return "{}?hide={}-{},{}-{}".format(url, *layout["entry"], *layout["fonts"])


@pytest.fixture
def library(tmp_path, monkeypatch):
    stream_id = asyncio.run(encode_string({"parts": PARTS}))
    client = open_file_db(str(tmp_path / "library.db"))
    monkeypatch.setattr(edl, "db", SimpleNamespace(dbs={"tracking": client["tracking"]}))
    monkeypatch.setattr(edl, "addon_token", lambda: "t")
    monkeypatch.setattr(edl, "FFPROBE", "ffprobe")
    monkeypatch.setattr(edl, "SEARCH_DELAY", 0)
    monkeypatch.setattr(edl, "read_head", lambda url: mkv(b"same fonts"))
    monkeypatch.setattr(edl, "_read", lambda *spot: None)
    monkeypatch.setattr(edl, "find_seams", lambda urls: [(90.0, 0.5, 100.0)])
    return stream_id


async def searched(stream_id):
    await asyncio.gather(*edl._searches.values())
    return await edl.jumps(stream_id)


def test_the_first_play_starts_without_the_joins_and_learns_them(library):
    async def run():
        assert await edl.jumps(library) is None  # not opened yet
        first = await edl.open_edl(library, ["a", "b"])
        assert await edl.jumps(library) is None  # being searched
        jumps = await searched(library)
        second = await edl.open_edl(library, ["a", "b"])
        return first, jumps, second, await edl.jumps(library), dict(edl._searches)

    first, jumps, second, later, running = asyncio.run(run())
    second_part = hidden("b", mkv(b"same fonts"))
    assert first == f"# mpv EDL v0\n%1%a,0.000,title=Part 1\n%{len(second_part)}%{second_part},0.000,title=Part 2\n"
    assert jumps == [[90000, 100000, 100500]]
    assert second == f"# mpv EDL v0\n%1%a,0.000,90.000,title=Part 1\n%{len(second_part)}%{second_part},0.500,title=Part 2\n"
    assert later == [] and running == {}  # nothing repeats in a trimmed file


def test_a_failed_search_is_tried_again_by_the_next_play(library, monkeypatch):
    def offline(urls):
        raise OSError("offline")

    async def run():
        monkeypatch.setattr(edl, "find_seams", offline)
        await edl.open_edl(library, ["a", "b"])
        assert await searched(library) == []
        monkeypatch.setattr(edl, "find_seams", lambda urls: [(90.0, 0.5, 100.0)])
        await edl.open_edl(library, ["a", "b"])
        assert await searched(library) == [[90000, 100000, 100500]]

    asyncio.run(run())


def test_jumps_count_from_the_start_of_the_film(library, monkeypatch):
    seams = [(90.0, 0.5, 100.0), (50.0, 0.0, 50.0), (20.0, 1.0, 25.0)]  # the second pair does not overlap
    monkeypatch.setattr(edl, "find_seams", lambda urls: seams)

    async def run():
        await edl.open_edl(library, ["a", "b", "c", "d"])
        return await searched(library)

    assert asyncio.run(run()) == [[90000, 100000, 100500], [170000, 175000, 176000]]


def test_pieces_without_their_own_header_are_not_chained(library, monkeypatch):
    monkeypatch.setattr(edl, "read_head", lambda url: b"piece")
    assert asyncio.run(edl.open_edl(library, ["a", "b"])) is None
    monkeypatch.setattr(edl, "read_head", None)  # known from now on
    assert asyncio.run(edl.open_edl(library, ["a", "b"])) is None


def test_joins_saved_by_an_older_version_still_work(library):
    async def run():
        await edl._store().update_one({"_id": library}, {"$set": {"seams": [[90.0, 0.5]]}}, upsert=True)
        return await edl.open_edl(library, ["a", "b"])

    assert "a,0.000,90.000," in asyncio.run(run()) and edl._searches == {}


@pytest.mark.parametrize("second", [b"", b"other fonts"])
def test_only_fonts_that_the_first_part_has_are_hidden(library, second):
    async def run():
        await edl._store().update_one({"_id": library}, {"$set": {
            "seams": [None], "layouts": [edl.read_layout(mkv(f)) for f in (b"same fonts", second)]}}, upsert=True)
        return await edl.open_edl(library, ["a", "b"])

    assert "hide" not in asyncio.run(run())


@pytest.mark.parametrize("size", [1, 7, 100])
@pytest.mark.parametrize("name", ["fonts", "entry"])
def test_a_hidden_element_becomes_an_empty_one(size, name):
    file = mkv(b"f" * 300)
    offset, length = edl.read_layout(file)[name]
    fetched = set()

    async def body(first, last):
        for at in range(first, last + 1, size):
            fetched.update(range(at, min(at + size, last + 1)))
            yield file[at:min(at + size, last + 1)]

    async def fetch(first, last):
        return body(first, last)

    async def read(start, end=len(file) - 1):
        return b"".join([c async for c in stream_routes.hide_elements(fetch, start, end, [(offset, length)])])

    whole = asyncio.run(read(0))
    assert fetched.isdisjoint(range(offset, offset + length))  # it costs no download
    assert len(whole) == len(file) and whole[:offset] == file[:offset] and whole[offset + length:] == file[offset + length:]
    assert whole[offset] == 0xEC and next(edl._elements(whole[offset:]))[3] == length
    for start, end in [(offset + 1, None), (offset + 4, None), (offset + length, None), (0, offset - 1), (3, offset + 5)]:
        end = len(file) - 1 if end is None else end
        assert asyncio.run(read(start, end)) == whole[start:end + 1]


def test_both_places_of_the_fonts_are_hidden_in_one_go():
    file = mkv(b"f" * (3 << 20))
    layout = edl.read_layout(file)

    async def fetch(first, last):
        async def body():
            yield file[first:last + 1]
        return body()

    async def read():
        return b"".join([c async for c in stream_routes.hide_elements(
            fetch, 0, len(file) - 1, [layout["entry"], layout["fonts"]])])

    seen = asyncio.run(read())
    assert len(seen) == len(file) and edl.read_layout(seen) == {**layout, "fonts": None, "entry": None}


def test_what_the_player_asks_for_next_is_read_at_once(library, monkeypatch):
    spots, first = [], len(element("1a45dfa3", b"x")) + 12  # where the segment's content starts
    monkeypatch.setattr(edl, "_read", lambda url, start, length: spots.append((url[-9:], start)))

    async def run():
        await edl.open_edl(library, ["a", "b"])
        await asyncio.gather(*edl._warming)

    asyncio.run(run())
    pictures = mkv(b"same fonts").index(bytes.fromhex("1f43b675"))
    assert sorted(start for _, start in spots) == sorted([first + 200, pictures] * 2)


@pytest.mark.parametrize("head", [b"", MKV, MKV + b"\x00" * 40, b"\x00\x00\x00\x20ftypisom" + b"\x00" * 40, mkv(b"")])
def test_files_without_fonts(head):
    assert fonts_of(head) is None


@pytest.mark.parametrize("last_frames, seam, reads", [
    ([("90.0", "K__", "same"), ("99.0", "___", "x")], (90.5, 0.5, 100.0), 1),
    ([("92.0", "K__", "x")], (100.0, 0.0, 100.0), 1),  # cut without an overlap
    ([("92.0", "___", "x")], (100.0, 0.0, 100.0), 2),  # no keyframe in sight: look further back
])
def test_the_end_is_read_again_only_when_that_can_help(monkeypatch, last_frames, seam, reads):
    tails = []

    def probe(url, *args):
        if "format=duration" in args:
            return {"format": {"duration": "100"}}
        if url == "next":
            return {"packets": [{"codec_type": "video", "pts_time": "0.0", "data_hash": "same"},
                                {"codec_type": "audio", "pts_time": "0.5", "data_hash": "a"}]}
        tails.append(url)
        return {"packets": [{"pts_time": t, "flags": f, "data_hash": h} for t, f, h in last_frames]}

    monkeypatch.setattr(edl, "_probe", probe)
    assert edl._seam("current", "next") == seam
    assert len(tails) == reads
