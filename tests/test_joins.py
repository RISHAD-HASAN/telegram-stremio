"""Split videos play as one: they start at once, the joins are found while they play and kept. Run: python -m pytest tests"""

import asyncio
import struct
from types import SimpleNamespace

import pytest

from Backend.fastapi.routes import stream_routes
from Backend.helper import edl
from Backend.helper.encrypt import encode_string
from Backend.helper.file_db import open_file_db

PARTS = [{"chat_id": 1, "msg_id": 5}, {"chat_id": 1, "msg_id": 6}]
MKV = b"\x1a\x45\xdf\xa3"
REAL_READ_AHEAD = edl._read_ahead  # the fixtures replace it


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
    monkeypatch.setattr(edl, "_read_ahead", lambda *spot: None)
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
    assert first == f"# mpv EDL v0\n%1%a,0.000,title=\u2060\n%{len(second_part)}%{second_part},0.000,title=\u2060\n"
    assert jumps == [[90000, 100000, 100500]]
    assert second == f"# mpv EDL v0\n%1%a,0.000,90.000,title=\u2060\n%{len(second_part)}%{second_part},0.500,title=\u2060\n"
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
            "seams": [None], "all_fonts": True, "layouts": [edl.read_layout(mkv(f)) for f in (b"same fonts", second)]}}, upsert=True)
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
    assert sorted(start for _, start in spots) == sorted([0, first + 200, pictures] * 2)  # start, index, pictures after the fonts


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


def frame(track, time, data, group=False):
    block = bytes([0x80 | track]) + time.to_bytes(2, "big", signed=True) + b"\x80" + data
    return element("a0", element("a1", block)) if group else element("a3", block)


def movie(clusters, duration, unit=1_000_000, shared_cue=True):
    """`clusters` are (time, frames); each starts with a frame of the video track."""
    def number(n):
        return n.to_bytes(4, "big")

    tracks = b"".join(element("ae", element("d7", bytes([n])) + element("83", bytes([t]))) for n, t in ((1, 1), (2, 2), (3, 17)))
    info = element("2ad7b1", number(unit)) + element("4489", struct.pack(">d", duration))
    start = 9 + 12 + len(element("114d9b74", element("4dbb", element("53ab", b"1234") + element("53ac", b"1234"))))
    before = element("1549a966", info) + element("1654ae6b", tracks)
    places, body, at = [], b"", start - 21 + len(before)
    for time, frames in clusters:
        places.append((time, at + len(body)))
        body += element("1f43b675", element("e7", number(time)) + b"".join(frames))
    cues = b"".join(element("bb", element("b3", number(time)) + b"".join(
        element("b7", element("f7", bytes([track])) + element("f1", number(place)) + element("f0", b"\x0d"))
        for track in ((1, 3) if shared_cue else (1,)))) for time, place in places)
    seek = element("114d9b74", element("4dbb", element("53ab", bytes.fromhex("1c53bb6b")) + element("53ac", number(at + len(body)))))
    return element("1a45dfa3", b"x") + element("18538067", seek + before + body + element("1c53bb6b", cues))


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("unit", [1_000_000, 100_000])
def test_the_index_of_an_mkv_file_shows_where_the_next_part_begins(monkeypatch, group, unit):
    ms = 1_000_000 // unit
    big = b"picture" * 20_000  # longer than what is compared
    files = {
        "a": movie([(t * ms, [frame(1, 0, p, group)]) for t, p in ((0, b"first"), (5000, big), (9000, big[:-1]))], 10_000 * ms, unit),
        "b": movie([(0, [frame(1, 0, big), frame(3, 0, b"text"), frame(2, 80 * ms, b"sound")])], 20_000 * ms, unit),
        "c": movie([(0, [frame(1, 0, b"new scene"), frame(2, 0, b"sound")])], 5_000 * ms, unit),
    }
    monkeypatch.setattr(edl, "_read", lambda url, start, length: files[url][start:start + length])
    assert edl.find_seams(["a", "b", "c"]) == [pytest.approx((5.08, 0.08, 10.0)), pytest.approx((0.08, 0.0, 20.0))]


def test_a_film_resumes_at_the_keyframe_before(library, monkeypatch):
    part = movie([(t, [frame(1, 0, b"picture")]) for t in (0, 4000, 8000)], 10_000)
    monkeypatch.setattr(edl, "_read", lambda url, start, length: part[start:start + length])
    monkeypatch.setattr(edl, "read_head", lambda url: part)

    async def run():
        single = await encode_string(PARTS[0])
        assert [await edl.keyframe_before(single, t) for t in (3.9, 4.0, 9.5)] == [0, 4, 8]
        assert await edl.keyframe_before(library, 9.5) == 9.5  # its joins are not known yet
        await edl._store().insert_one({"_id": library, "seams": [[9.0, 0.5, 10.0]]})
        # The second part begins at 9 s with its own 0.5 s: its keyframe at 4 s comes at 12.5 s
        assert [await edl.keyframe_before(library, t) for t in (8.5, 10.0, 12.6)] == [8, 9, 12.5]

    asyncio.run(run())


def test_the_stretch_before_the_start_is_empty_for_a_moment(monkeypatch):
    part = movie([(t, [frame(1, 0, b"picture")]) for t in range(0, 60_000, 5000)], 60_000)
    monkeypatch.setattr(edl, "_read", lambda url, start, length: part[start:start + length])
    monkeypatch.setattr(edl, "read_head", lambda url: part)
    monkeypatch.setattr(edl, "_skipped", {})
    monkeypatch.setattr(edl, "_store", lambda: SimpleNamespace(find_one=lambda q: asyncio.sleep(0)))
    monkeypatch.setattr(edl, "addon_token", lambda: "t")
    single = asyncio.run(encode_string(PARTS[0]))
    clusters = [cluster for _, cluster, _, kind in edl._index("", part) if kind == edl.VIDEO]

    assert edl.skipped(single) == []
    assert asyncio.run(edl.keyframe_before(single, 52.0)) == 50
    places = edl.skipped(single)
    # from 25 s, the last keyframe at least 22 s before the start, up to the keyframe before the start
    assert [place for place, _ in places] == clusters[5:9] and sum(places[-1]) == clusters[9]

    async def body(first, last):
        yield part[first:last + 1]

    async def read(first, last):
        return body(first, last)

    async def whole():
        return b"".join([c async for c in stream_routes.hide_elements(read, 0, len(part) - 1, places)])

    played = asyncio.run(whole())
    assert len(played) == len(part) and played[clusters[9]:] == part[clusters[9]:]
    assert [played[place] for place in clusters[4:10]] == [0x1F] + [0xEC] * 4 + [0x1F]

    asyncio.run(edl.keyframe_before(single, 17.0))
    assert [place for place, _ in edl.skipped(single)] == clusters[1:2]  # never the first one, which opens the file
    asyncio.run(edl.keyframe_before(single, 1.0))
    assert edl.skipped(single) == []

    monkeypatch.setattr(edl, "SKIP_SECONDS", 0)
    asyncio.run(edl.keyframe_before(single, 52.0))
    assert edl.skipped(single) == []  # going back in the film shows it again


def test_other_files_are_searched_with_ffprobe(library, monkeypatch):
    def find(urls, how=edl._mkv_seam):
        if how is edl._mkv_seam:
            raise KeyError("no index")
        return [(90.0, 0.5, 100.0)]

    async def run():
        monkeypatch.setattr(edl, "find_seams", find)
        await edl.open_edl(library, ["a", "b"])
        return await searched(library)

    assert asyncio.run(run()) == [[90000, 100000, 100500]]


def test_a_subtitle_after_the_last_picture_does_not_make_the_film_stand_still(monkeypatch):
    last = [frame(1, 0, b"last scene"), frame(2, 900, b"sound"), frame(3, 990, b"text")]
    file = movie([(0, [frame(1, 0, b"first")]), (9000, last)], 14_000)
    files = {"a": file, "b": movie([(0, [frame(1, 0, b"new scene"), frame(2, 0, b"sound")])], 5_000)}
    monkeypatch.setattr(edl, "_read", lambda url, start, length: files[url][start:start + length])
    assert edl.find_seams(["a", "b"]) == [pytest.approx((9.9, 0.0, 14.0))]
    assert edl._end("a", file, file.rindex(bytes.fromhex("1f43b675")), 10.0) == 10.0  # only the length of the last picture
    # An index before the pictures does not say where they end
    assert edl._end("a", file, len(file), 14.0) == 14.0


def test_joins_of_an_older_version_without_an_overlap_are_searched_again(library, monkeypatch):
    searches = []
    monkeypatch.setattr(edl, "find_seams", lambda urls: searches.append(1) or [(97.0, 0.0, 100.0)])

    async def run():
        await edl._store().insert_one({"_id": library, "seams": [[100.0, 0.0, 100.0]]})
        for _ in range(2):
            text = await edl.open_edl(library, ["a", "b"])
            await asyncio.gather(*edl._warming, *edl._searches.values())
        return text

    assert "a,0.000,97.000," in asyncio.run(run()) and len(searches) == 1


@pytest.mark.parametrize("at, found", [(600 * 1024, True), (20 << 20, False)])
def test_fonts_behind_a_long_list_of_tracks_are_found(monkeypatch, at, found):
    fonts = element("1941a469", b"font" * 100)

    def file(place):
        seek = element("114d9b74", element("4dbb", element("53ab", bytes.fromhex("1941a469")) + element("53ac", place.to_bytes(4, "big"))))
        return element("1a45dfa3", b"x") + element("18538067", seek + element("ec", b"\x00" * (at - len(seek))) + fonts), len(seek)

    data, _ = file(0)
    place = data.index(fonts) - next(content for name, _, content, _ in edl._elements(data) if name == edl.SEGMENT)
    data, _ = file(place)
    monkeypatch.setattr(edl, "_read", lambda url, start, length: data[start:start + length])
    layout = edl._layout("a", edl.read_head("a"))
    assert layout["fonts"] == ([data.index(fonts), len(fonts)] if found else None)


def test_a_film_that_was_prepared_is_trimmed_at_the_first_play(library, monkeypatch):
    read = []
    monkeypatch.setattr(edl, "_read_ahead", lambda url, start, length: read.append((start, length)))

    async def run():
        edl.prepare(library)
        await asyncio.gather(*edl._warming)
        await asyncio.gather(*edl._searches.values())
        text = await edl.open_edl(library, ["a", "b"])
        await asyncio.gather(*edl._warming)
        return text, await edl.jumps(library)

    text, jumps = asyncio.run(run())
    assert "a,0.000,90.000," in text and jumps == []
    assert (0, sum(fonts_of(mkv(b"same fonts")))) in read  # the fonts of the first part


def test_a_single_file_is_prepared_and_errors_are_harmless(library, monkeypatch):
    read, ahead = [], []
    monkeypatch.setattr(edl, "_read", lambda url, start, length: read.append(start))
    monkeypatch.setattr(edl, "_read_ahead", lambda url, start, length: ahead.append(start))

    async def run():
        single = await encode_string(PARTS[0])
        edl.prepare(single)
        await asyncio.gather(*edl._warming)
        monkeypatch.setattr(edl, "read_head", None)
        edl.prepare(single)
        await asyncio.gather(*edl._warming)

    asyncio.run(run())
    assert len(read) == 3 and ahead == [0]  # the start, the index, the first pictures; the fonts


# --- preparing: the resume place, and when reading ahead stops ---

MIB = 1 << 20


@pytest.fixture
def reads(library, monkeypatch):
    """What a preparation reads: ("short" or "long", id of the file, start, length)."""
    seen = []
    monkeypatch.setattr(edl, "_ahead", set())
    monkeypatch.setattr(edl, "_skipped", {})
    monkeypatch.setattr(edl, "_read_ahead", lambda url, start, length: seen.append(("long", url.split("/")[-2], start, length)))
    return seen


def serve(monkeypatch, reads, data):
    def read(url, start, length):
        reads.append(("short", url.split("/")[-2], start, length))
        return data[start:start + length]

    monkeypatch.setattr(edl, "_read", read)
    monkeypatch.setattr(edl, "read_head", lambda url: data)


def prepared(stream_id, *at):
    async def run():
        edl.prepare(stream_id, *at)
        await asyncio.gather(*edl._warming)
        await asyncio.gather(*edl._searches.values())
        await asyncio.gather(*edl._warming)

    asyncio.run(run())


def single(part=0):
    return asyncio.run(encode_string(PARTS[part]))


def film(*times):
    return movie([(t, [frame(1, 0, b"picture")]) for t in times], 60_000)


def clusters_of(data):
    return [cluster for _, cluster, _, kind in edl._index("dl/x/video.mkv", data) if kind == edl.VIDEO]


def long_reads(reads):
    return [read[1:] for read in reads if read[0] == "long"]


@pytest.mark.parametrize("at, before, last", [
    (20_000, 1, 2),
    (25_000, 1, 2),
    (600_000, 4, 5),  # behind the end: the last keyframe counts
    (1, 0, 0),  # only one keyframe up to there
])
def test_the_resume_place_is_read_from_the_second_last_keyframe(reads, monkeypatch, at, before, last):
    data = film(0, 10_000, 20_000, 30_000, 40_000, 50_000)
    serve(monkeypatch, reads, data)
    clusters, title = clusters_of(data), single()
    prepared(title, at)
    assert long_reads(reads) == [(title, clusters[before], clusters[last] - clusters[before] + 8 * MIB)]
    assert edl._skipped == {} and edl.skipped(title) == []


@pytest.mark.parametrize("before, last, start, length", [
    (100 * MIB, 103 * MIB, 100 * MIB, 11 * MIB),
    (100 * MIB, 108 * MIB, 100 * MIB, 16 * MIB),
    (100 * MIB, 150 * MIB, 142 * MIB, 16 * MIB),  # never more than 16 MiB
])
def test_the_resume_place_is_at_most_16_mib(reads, monkeypatch, before, last, start, length):
    index = [(0.0, 1000, 0, edl.VIDEO), (10.0, before, 0, edl.VIDEO), (15.0, 5, 0, edl.AUDIO),
             (20.0, last, 0, edl.VIDEO), (20.0, 7, 0, 17), (30.0, 200 * MIB, 0, edl.VIDEO)]
    monkeypatch.setattr(edl, "_index", lambda url, head: index)
    prepared(single(), 25_000)
    assert [read[1:] for read in long_reads(reads) if read[1]] == [(start, length)]


@pytest.mark.parametrize("at", [(), (None,), (0,), (-5000,)])
def test_without_a_position_the_reads_are_as_before(reads, monkeypatch, at):
    data = mkv(b"same fonts")
    serve(monkeypatch, reads, data)
    title, layout = single(), edl.read_layout(data)
    prepared(title, *at)
    assert sorted(read for read in reads if read[0] == "short") == sorted(
        ("short", title, *spot) for spot in [(0, 512 * 1024), (layout["cues"], 4 * MIB), (sum(layout["fonts"]), 512 * 1024)])
    assert long_reads(reads) == [(title, 0, sum(layout["fonts"]))]


def test_a_file_without_an_index_still_gets_its_fonts(reads, monkeypatch):
    lines = []

    def no_index(url, head):
        raise KeyError("mp4")

    monkeypatch.setattr(edl, "_index", no_index)
    monkeypatch.setattr(edl.LOGGER, "info", lines.append)
    title = single()
    prepared(title, 20_000)
    assert long_reads(reads) == [(title, 0, sum(fonts_of(mkv(b"same fonts"))))]
    assert len(lines) == 1 and "http" not in lines[0]


@pytest.mark.parametrize("at, part, before, last", [(24_000, 0, 1, 2), (50_000, 1, 1, 2)])
def test_a_split_film_is_read_in_the_part_that_has_the_position(library, reads, monkeypatch, at, part, before, last):
    data = film(0, 10_000, 20_000, 25_000)
    serve(monkeypatch, reads, data)
    clusters, title = clusters_of(data), single(part)
    asyncio.run(edl._store().insert_one({"_id": library, "seams": [[28.0, 0.0, 30.0]], "all_fonts": True, "ends": True,
                                         "layouts": [edl.read_layout(data)] * 2}))
    # position 50 s is 22 s into the second part, which begins at 28 s
    prepared(library, at)
    assert long_reads(reads) == [(title, clusters[before], clusters[last] - clusters[before] + 8 * MIB)]
    assert edl._ahead == {library, single(0), single(1)} and edl._skipped == {}


@pytest.mark.parametrize("head", [None, b"piece"])  # joins not known yet; byte-split pieces
def test_no_resume_place_while_the_part_is_not_known(library, reads, monkeypatch, head):
    if head:
        monkeypatch.setattr(edl, "read_head", lambda url: head)
    monkeypatch.setattr(edl, "_index", lambda url, data: pytest.fail("no place to look for"))
    monkeypatch.setattr(edl, "find_seams", lambda urls: [(90.0, 0.5, 100.0)])
    prepared(library, 20_000)
    assert [read for read in long_reads(reads) if read[1]] == []


class Download:
    """Stands in for the connection to /dl: 4 pieces, and `during` runs after the first one."""

    def __init__(self, during=lambda: None):
        self.during, self.sizes, self.range, self.closed = during, [], None, False

    def __call__(self, request, timeout):
        self.range = request.get_header("Range")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def read(self, size=-1):
        if len(self.sizes) == 4:
            return b""
        self.sizes.append(size)
        if len(self.sizes) == 1:
            self.during()
        return b"x"


@pytest.mark.parametrize("watched, pieces", [("other", 1), ("first", 4), ("second", 4)])
def test_only_another_video_stops_reading_ahead(monkeypatch, watched, pieces):
    monkeypatch.setattr(edl, "_ahead", {"first", "second"})
    download = Download(lambda: edl.playing(watched))
    monkeypatch.setattr(edl, "_open_own", download)
    edl._read_ahead("http://127.0.0.1/dl/t/first/video.mkv", 100, 4 * MIB)
    assert download.sizes == [MIB] * pieces and download.closed
    assert download.range == f"bytes=100-{100 + 4 * MIB - 1}"


@pytest.mark.parametrize("next_title, pieces", [(1, 1), (0, 4)])
def test_a_newer_preparation_ends_the_long_reads_of_another_title(library, monkeypatch, next_title, pieces):
    import threading

    monkeypatch.setattr(edl, "_ahead", set())
    titles, started, go = [single(0), single(1)], threading.Event(), threading.Event()
    download = Download(lambda: (started.set(), go.wait(10)))
    monkeypatch.setattr(edl, "_open_own", download)
    real = REAL_READ_AHEAD

    def read_ahead(url, start, length):
        if not started.is_set():  # the first long read is the one under test
            real(url, start, length)

    monkeypatch.setattr(edl, "_read_ahead", read_ahead)

    async def run():
        edl.prepare(titles[0])
        assert await asyncio.to_thread(started.wait, 10)
        edl.prepare(titles[next_title])
        for _ in range(500):
            if titles[next_title] in edl._ahead and len(edl._warming) == 1:
                break
            await asyncio.sleep(0.01)
        go.set()
        await asyncio.gather(*edl._warming)

    asyncio.run(run())
    assert len(download.sizes) == pieces and edl._ahead == {titles[next_title]}


OTHER_PARTS = [{"chat_id": 1, "msg_id": 7}, {"chat_id": 1, "msg_id": 8}]


def ids_of(parts):
    """The link of the group, then the links of its parts."""
    return [asyncio.run(encode_string(ids)) for ids in ({"parts": parts}, *parts)]


@pytest.mark.parametrize("link", [0, 1, 2], ids=["group", "first part", "second part"])
def test_a_prepared_split_film_keeps_reading_ahead_when_it_is_played(library, reads, monkeypatch, link):
    prepared(library)
    client, _ = title_server(monkeypatch)
    monkeypatch.setattr(stream_routes, "playing", edl.playing)  # the real one, behind the real route
    url = f"/dl/t/{ids_of(PARTS)[link]}/video.mkv"
    assert client.get(url, headers={"User-Agent": "libmpv"}).status_code == 200
    assert edl._ahead == set(ids_of(PARTS))
    download = Download()
    monkeypatch.setattr(edl, "_open_own", download)
    REAL_READ_AHEAD(f"http://127.0.0.1/dl/t/{single()}/video.mkv", 0, 4 * MIB)
    assert download.sizes == [MIB] * 4


def test_playing_the_group_during_a_long_read_does_not_stop_it(library, reads, monkeypatch):
    prepared(library)
    download = Download(lambda: edl.playing(library))
    monkeypatch.setattr(edl, "_open_own", download)
    REAL_READ_AHEAD(f"http://127.0.0.1/dl/t/{single()}/video.mkv", 0, 4 * MIB)
    assert download.sizes == [MIB] * 4 and download.closed


def test_another_video_takes_the_place_of_a_prepared_split_film(library, reads):
    prepared(library)
    assert edl._ahead == set(ids_of(PARTS))
    prepared(ids_of(OTHER_PARTS)[0])
    assert edl._ahead == set(ids_of(OTHER_PARTS))
    edl.playing(library)
    assert edl._ahead == set()


def test_a_prepared_single_file_is_the_only_one_read_ahead(library, reads):
    prepared(library)
    prepared(single())
    assert edl._ahead == {single()}


def test_no_connection_is_opened_for_a_read_that_is_not_wanted(monkeypatch):
    monkeypatch.setattr(edl, "_ahead", {"new"})
    monkeypatch.setattr(edl, "_open_own", lambda *_, **__: pytest.fail("opened a connection"))
    assert REAL_READ_AHEAD("http://127.0.0.1/dl/t/old/video.mkv", 0, 4 * MIB) is None


def test_another_video_played_before_the_long_read_means_no_connection(library, reads, monkeypatch):
    opened = []

    async def warm(urls, layouts):
        edl.playing("other")  # while the start is still being read

    monkeypatch.setattr(edl, "_warm", warm)
    monkeypatch.setattr(edl, "_read_ahead", REAL_READ_AHEAD)
    monkeypatch.setattr(edl, "_open_own", lambda *_, **__: opened.append(1) or Download())
    prepared(single())
    assert opened == []


def title_server(monkeypatch, found=True, allowed=True):
    """The app's two routes over HTTP; returns (client, what `prepare` and `playing` were called with)."""
    from fastapi import FastAPI
    from fastapi.responses import Response
    from fastapi.testclient import TestClient

    from Backend.fastapi.routes import stremio_routes

    calls = {"prepare": [], "playing": []}

    async def details(**_):
        return {"telegram": [{"id": "abc", "name": "Big.Buck.Bunny.2008.1080p.mkv", "quality": "1080p", "size": "4 GB"}]} if found else None

    async def title_allowed(**_):
        return allowed

    async def number(*wanted):
        return wanted

    async def nothing(*_, **__):
        pass

    async def stream(**_):
        return Response()

    monkeypatch.setattr(stremio_routes, "db", SimpleNamespace(get_media_details=details))
    monkeypatch.setattr(stremio_routes, "_title_allowed", title_allowed)
    monkeypatch.setattr(stremio_routes, "_file_number", number)
    monkeypatch.setattr(stremio_routes, "record_client", nothing)
    monkeypatch.setattr(stremio_routes, "prepare", lambda *args: calls["prepare"].append(args))
    monkeypatch.setattr(stream_routes, "record_stream_start", nothing)
    monkeypatch.setattr(stream_routes, "media_streamer", stream)
    monkeypatch.setattr(stream_routes, "virtual_media_streamer", stream)
    monkeypatch.setattr(stream_routes, "playing", calls["playing"].append)
    app = FastAPI()
    app.include_router(stremio_routes.router)
    app.include_router(stream_routes.router)
    app.dependency_overrides[stremio_routes.resolve_token] = lambda: {}
    app.dependency_overrides[stream_routes.resolve_token] = lambda: {}
    return TestClient(app), calls


def test_the_stream_list_passes_the_position_on(monkeypatch):
    client, calls = title_server(monkeypatch)
    plain = client.get("/stremio/t/stream/movie/tt1254207.json")
    resumed = client.get("/stremio/t/stream/movie/tt1254207.json?at=1200000")
    assert plain.status_code == resumed.status_code == 200 and plain.json() == resumed.json() and plain.json()["streams"]
    assert calls["prepare"] == [("abc", None), ("abc", 1200000)]
    assert client.get("/stremio/t/stream/movie/tt1254207.json?at=soon").status_code == 422
    assert len(calls["prepare"]) == 2


@pytest.mark.parametrize("found, allowed", [(False, True), (True, False)])
def test_a_title_without_streams_is_not_prepared(monkeypatch, found, allowed):
    client, calls = title_server(monkeypatch, found, allowed)
    assert client.get("/stremio/t/stream/movie/tt1254207.json?at=5000").json() == {"streams": []}
    assert calls["prepare"] == []


def test_a_refused_id_is_not_prepared(monkeypatch):
    client, calls = title_server(monkeypatch)  # the title is there and allowed: only the id is wrong
    assert client.get("/stremio/t/stream/anime/kitsu:nonsense.json?at=5000").status_code == 400
    assert calls["prepare"] == []


@pytest.mark.parametrize("ids", [PARTS[0], {"parts": PARTS}])
def test_only_a_player_counts_as_playing(monkeypatch, ids):
    client, calls = title_server(monkeypatch)
    stream_id = asyncio.run(encode_string(ids))
    url = f"/dl/t/{stream_id}/video.mkv"
    assert client.head(url).status_code == 200
    assert client.get(url, headers={"User-Agent": "Python-urllib/3.12"}).status_code == 200
    assert calls["playing"] == []
    assert client.get(url, headers={"User-Agent": "libmpv"}).status_code == 200
    assert calls["playing"] == [stream_id]
    assert client.get(url, headers={"User-Agent": "Lavf/61.7.100"}).status_code == 200  # a player built on FFmpeg
    assert calls["playing"] == [stream_id] * 2


def test_the_ffprobe_search_of_the_server_does_not_count_as_playing(monkeypatch):
    commands = []
    monkeypatch.setattr(edl.subprocess, "run", lambda cmd, **_: commands.append(cmd) or SimpleNamespace(stdout=b"{}"))
    edl._probe("http://127.0.0.1/dl/t/first/video.mkv", "-show_entries", "format=duration")
    [cmd] = commands
    agent = cmd[cmd.index("-user_agent") + 1] if "-user_agent" in cmd else "Lavf/61.7.100"  # what ffprobe sends by itself
    client, calls = title_server(monkeypatch)
    client.get(f"/dl/t/{single()}/video.mkv", headers={"User-Agent": agent})
    assert calls["playing"] == []
