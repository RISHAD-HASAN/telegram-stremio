"""Split videos play as one: the joins are found once and kept. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest

from Backend.helper import edl
from Backend.helper.encrypt import encode_string
from Backend.helper.file_db import open_file_db

PARTS = [{"chat_id": 1, "msg_id": 5}, {"chat_id": 1, "msg_id": 6}]


@pytest.fixture
def library(tmp_path, monkeypatch):
    stream_id = asyncio.run(encode_string({"parts": PARTS}))
    client = open_file_db(str(tmp_path / "library.db"))
    monkeypatch.setattr(edl, "db", SimpleNamespace(dbs={"tracking": client["tracking"]}))
    monkeypatch.setattr(edl, "addon_token", lambda: "t")
    monkeypatch.setattr(edl, "FFPROBE", "ffprobe")
    monkeypatch.setattr(edl, "is_standalone", lambda url: True)
    return stream_id


def test_joins_are_found_once_and_kept(library, monkeypatch):
    searched = []
    monkeypatch.setattr(edl, "find_seams", lambda urls: searched.append(urls) or [(90.0, 0.5)])
    asyncio.run(edl.joins(library))
    seams = asyncio.run(edl.joins(library))
    assert len(searched) == 1 and len(searched[0]) == 2
    assert edl.build_edl(["a", "b"], seams) == "# mpv EDL v0\n%1%a,0.000,90.000\n%1%b,0.500\n"


def test_a_failed_search_is_tried_again(library, monkeypatch):
    def offline(urls):
        raise OSError("offline")

    monkeypatch.setattr(edl, "find_seams", offline)
    assert asyncio.run(edl.joins(library)) == [None]
    monkeypatch.setattr(edl, "find_seams", lambda urls: [(90.0, 0.5)])
    assert list(asyncio.run(edl.joins(library))[0]) == [90.0, 0.5]


def test_pieces_without_their_own_header_are_not_chained(library, monkeypatch):
    monkeypatch.setattr(edl, "is_standalone", lambda url: False)
    assert asyncio.run(edl.joins(library)) is None


@pytest.mark.parametrize("last_frames, seam, reads", [
    ([("90.0", "K__", "same"), ("99.0", "___", "x")], (90.5, 0.5), 1),
    ([("92.0", "K__", "x")], None, 1),  # cut without an overlap
    ([("92.0", "___", "x")], None, 2),  # no keyframe in sight: look further back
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
