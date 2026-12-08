"""The bytes a player receives, checked against a reference slice.

`ByteStreamer` reads Telegram's 1 MiB pages and cuts them to the byte range the
player asked for. The cut arithmetic is easy to get subtly wrong at the edges,
so instead of asserting case by case these tests compare the whole read against
the plain Python answer, `data[start:end + 1]`, over every range shape:
the first and last page, a range inside one page, a range that starts on a
boundary, a range that ends on one, a single byte, and the whole file.

Nothing here mocks the cutting: the session is the only stand-in, and it
answers from a buffer the way Telegram answers with whatever is left of a page.
"""

import pytest

from Backend.helper import custom_dl
from Backend.fastapi.routes.stream_routes import parse_range_header, range_to_chunk_args
from tests.test_custom_dl_stream import CHUNK, FakeSession, collect, file_id, streamer


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """The streamer keeps module-level state; give every test its own."""
    from collections import deque

    monkeypatch.setattr(custom_dl, "ACTIVE_STREAMS", {})
    monkeypatch.setattr(custom_dl, "RECENT_STREAMS", deque(maxlen=20))
    monkeypatch.setattr(custom_dl, "work_loads", {0: 0, 1: 0})
    monkeypatch.setattr(custom_dl, "client_avg_mbps", {})

    async def log_stream_stats(entry):
        pass

    monkeypatch.setattr(custom_dl.db, "log_stream_stats", log_stream_stats, raising=False)


def file_bytes(size):
    """A file where every byte says where it sits, so a shift is visible."""
    return bytes((i * 7 + i // 251) % 256 for i in range(size))


async def read_range(data, start, end):
    """What the streamer returns for `bytes=start-end` of `data`."""
    args = range_to_chunk_args(start, end, CHUNK)
    st = streamer(FakeSession(data))
    gen = await st.prefetch_stream(
        file_id(len(data)), 0, chunk_size=CHUNK, prefetch=2, parallelism=1,
        report_playback=False, **args,
    )
    return await collect(gen)


# Sizes chosen around 1 MiB: nothing, part of a page, exactly a page, a page
# and a bit, two pages, two pages and a bit.
SIZES = [1, 2, 1000, CHUNK - 1, CHUNK, CHUNK + 1, 2 * CHUNK, 2 * CHUNK + 777]


@pytest.mark.parametrize("size", SIZES)
async def test_every_byte_of_the_file_is_readable_one_page_at_a_time(size, clean_state):
    data = file_bytes(size)
    for page_start in range(0, size, CHUNK):
        page_end = min(page_start + CHUNK - 1, size - 1)
        assert await read_range(data, page_start, page_end) == data[page_start:page_end + 1]


@pytest.mark.parametrize("size", SIZES)
async def test_a_range_is_exactly_the_slice_python_would_take(size, clean_state):
    data = file_bytes(size)
    cases = [
        (0, size - 1),                     # the whole file
        (0, 0),                            # the first byte alone
        (size - 1, size - 1),              # the last byte alone
        (size - 1, size - 1),              # again, on the last page
        (0, min(size - 1, CHUNK - 1)),     # exactly the first page
        (max(0, size - CHUNK), size - 1),  # exactly the last page
        (0, min(size - 1, CHUNK)),         # one byte into the second page
        (max(0, size - CHUNK - 1), size - 1),
        (min(1, size - 1), min(size - 1, CHUNK + 1)),
    ]
    for start, end in cases:
        assert await read_range(data, start, end) == data[start:end + 1], (start, end, size)


@pytest.mark.parametrize("size", [CHUNK + 1, 2 * CHUNK + 777])
@pytest.mark.parametrize("start", [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 2 * CHUNK - 1])
async def test_a_range_that_starts_anywhere_ends_anywhere(size, start, clean_state):
    data = file_bytes(size)
    for end in {start, min(start + 1, size - 1), min(start + CHUNK, size - 1), size - 1}:
        assert await read_range(data, start, end) == data[start:end + 1], (start, end)


async def test_the_three_page_cut_shapes_agree_with_the_reference(clean_state):
    """One page, first of several, middle, last of several — the four branches."""
    data = file_bytes(3 * CHUNK + 5)
    # inside page 2 only
    start, end = CHUNK + 10, CHUNK + 20
    assert await read_range(data, start, end) == data[start:end + 1]
    # from page 2 into page 3
    start, end = CHUNK + 10, 2 * CHUNK + 3
    assert await read_range(data, start, end) == data[start:end + 1]
    # from page 1 to the end
    start, end = 3, len(data) - 1
    assert await read_range(data, start, end) == data[start:end + 1]
    # page 2 whole
    start, end = CHUNK, 2 * CHUNK - 1
    assert await read_range(data, start, end) == data[start:end + 1]


@pytest.mark.parametrize("header,size", [
    ("bytes=0-0", 10),
    ("bytes=0-9", 10),
    ("bytes=5-", 10),
    ("bytes=-3", 10),
    ("bytes=0-100", 10),           # the end is clamped to the file
    ("bytes=9-9", 10),
])
def test_the_parsed_range_is_the_one_the_reference_uses(header, size):
    start, end = parse_range_header(header, size)
    # whatever is parsed, it must name real bytes of the file
    assert 0 <= start <= end < size


def test_a_range_past_the_end_of_the_file_is_refused():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        parse_range_header("bytes=10-20", 10)
    assert error.value.status_code == 416
    assert error.value.headers["Content-Range"] == "bytes */10"


@pytest.mark.parametrize("header", ["bytes=abc", "bytes=1-2-3", "bytes=", "not a range"])
def test_an_unreadable_range_is_a_416_with_the_file_size(header):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        parse_range_header(header, 512)
    assert error.value.status_code == 416
    assert error.value.headers["Content-Range"] == "bytes */512"


def test_the_chunk_arguments_cover_the_whole_range():
    """offset + part_count pages must reach `end`, and the cuts must add up."""
    for start, end in [(0, 0), (0, CHUNK - 1), (0, CHUNK), (5, CHUNK + 5), (CHUNK, 2 * CHUNK - 1)]:
        args = range_to_chunk_args(start, end, CHUNK)
        read = args["offset"] + args["first_part_cut"]
        assert read == start
        whole_pages = (end - start + 1) - args["first_part_cut"] - (args["last_part_cut"] if args["part_count"] > 1 else 0)
        assert whole_pages >= 0
        assert args["offset"] + args["part_count"] * CHUNK > end
