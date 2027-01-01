"""Reading ahead through a real stream with a helper bot that joins late. Run: python -m pytest tests"""

import asyncio
import gc

import pytest

from Backend.helper import custom_dl, edl
from Backend.pyrofork import clients
from test_joins import PARTS, REAL_READ_AHEAD, ids_of, library  # noqa: F401 (fixture)
from test_stream_sessions import (PIECES, WHOLE, catch_unhandled, clean, late_bot, media, rest,  # noqa: F401
                                  stream_with)

_sleep = asyncio.sleep


class Reading:
    """Stands for the HTTP request to this server itself: every request is a real stream with the extra bot."""

    def __init__(self, loop, streamer):
        self.loop, self.streamer = loop, streamer
        self.urls, self.pieces, self.closed, self.after_two = [], [], 0, lambda: None

    def run(self, work):  # read_ahead runs in a worker thread, the stream on the event loop
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(10)

    def __call__(self, request, timeout):
        self.urls.append(request.full_url)
        self.body, self.main = self.run(stream_with((1, self.streamer, media())))
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.run(self.body.aclose())
        self.closed += 1

    def read(self, size):
        piece = self.run(anext(self.body, b""))
        if piece:
            self.pieces.append(piece)
            if len(self.pieces) == 2:
                self.after_two()
        return piece


async def prepared_with_a_late_bot(monkeypatch, library):
    monkeypatch.setattr(edl, "_ahead", set())
    monkeypatch.setattr(edl, "_read_ahead", REAL_READ_AHEAD)
    opens = asyncio.Event()
    streamer, extra, calls = await late_bot(opens)
    reading = Reading(asyncio.get_running_loop(), streamer)
    monkeypatch.setattr(edl, "_open_own", reading)
    return reading, streamer, extra, calls, opens


@pytest.mark.parametrize("link", [0, 1, 2], ids=["group", "first part", "second part"])
def test_the_reading_goes_on_when_the_film_is_played_and_both_streams_share_one_opening(library, monkeypatch, link):
    played = ids_of(PARTS)[link]

    async def run():
        reading, streamer, extra, calls, opens = await prepared_with_a_late_bot(monkeypatch, library)
        player = []

        def play():
            edl.playing(played)
            player.extend(reading.run(stream_with((1, streamer, media()))))
            assert calls == [4] and len(custom_dl._joining) == 2 and list(streamer._opening) == [4]

        reading.after_two = play
        await edl._prepare(library, None)
        assert b"".join(reading.pieces) == WHOLE and reading.closed == 1
        assert await rest(player[0]) == WHOLE
        opens.set()
        await _sleep(0.01)
        assert calls == [4] and streamer.client.media_sessions[4] is extra
        assert streamer._opening == {} and not custom_dl._joining
        await asyncio.gather(*edl._warming, *edl._searches.values())

    asyncio.run(run())


def test_another_video_ends_the_reading_and_stopping_the_bot_ends_the_opening(library, monkeypatch):
    async def run():
        unhandled = catch_unhandled()
        reading, streamer, _, calls, _ = await prepared_with_a_late_bot(monkeypatch, library)
        reading.after_two = lambda: edl.playing("other")

        async def stop():
            pass

        streamer.client.stop = stop
        monkeypatch.setitem(clients.multi_clients, 7, streamer.client)
        monkeypatch.setitem(clients._streamer_by_client, streamer.client, streamer)
        await edl._prepare(library, None)
        assert len(reading.pieces) == 2 and reading.closed == 1 and len(reading.urls) == 1
        assert calls == [4] and not streamer._opening[4].done()  # the next stream can use it
        body, main = await stream_with((1, streamer, media()))
        await clients.stop_client(7)
        await _sleep(0.01)
        assert streamer._opening == {} and not custom_dl._joining
        assert 4 not in streamer.client.media_sessions
        assert await rest(body) == WHOLE and main.asked == list(range(PIECES)) and calls == [4]
        await asyncio.gather(*edl._warming, *edl._searches.values())
        gc.collect()
        assert unhandled == []

    asyncio.run(run())
