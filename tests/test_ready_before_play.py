"""The parts of "ready before the click" together, over real HTTP: the address the app asks, the stream list, the
server reading its own /dl links, and who counts as playing. Telegram is replaced by a file in memory."""

import asyncio
import socket
import threading
import time
from types import SimpleNamespace
from urllib.request import ProxyHandler, Request, build_opener

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from Backend.fastapi.routes import stream_routes, stremio_routes
from Backend.helper import edl
from Backend.helper.encrypt import encode_string
from Backend.helper.file_db import open_file_db
from test_joins import element, frame, movie

MIB = 1 << 20
PLAIN = build_opener(ProxyHandler({})).open
FILM = movie([(t, [frame(1, 0, b"picture")]) for t in range(0, 60_000, 10_000)], 60_000)


def get(url, agent="libmpv"):
    with PLAIN(Request(url, headers={"User-Agent": agent}), timeout=30) as r:
        return r.status, r.read()


@pytest.fixture
def server(tmp_path, monkeypatch):
    """The two real routers on a free port. `seen` gets every /dl request and every call of `playing`."""
    seen = SimpleNamespace(dl=[], playing=[], asked=[], hold=None, started=threading.Event(), go=threading.Event())
    titles = [asyncio.run(encode_string({"chat_id": 1, "msg_id": n})) for n in (5, 6)]

    async def media(request, stream_id_hash, **_):
        wanted = request.headers.get("range", "bytes=0-").split("=")[1]
        start, end = wanted.split("-")
        start, end = int(start), int(end) if end else len(FILM) - 1
        seen.dl.append((request.headers.get("user-agent", ""), stream_id_hash, start, end - start + 1))
        held = seen.hold == stream_id_hash and end - start + 1 > 4 * MIB  # the long read of the resume place

        async def body():
            if not held:
                yield FILM[start:end + 1]
                return
            yield bytes(MIB)
            seen.started.set()
            await asyncio.to_thread(seen.go.wait, 10)
            for _ in range(3):
                yield bytes(MIB)

        return StreamingResponse(body(), status_code=206)

    async def nothing(*_, **__):
        pass

    async def details(**wanted):
        seen.asked.append(wanted)
        return {"telegram": [{"id": titles[0], "name": "Big.Buck.Bunny.2008.1080p.mkv", "quality": "1080p", "size": "4 GB"}]}

    async def allowed(**_):
        return True

    async def number(*wanted):
        return wanted

    def playing(file_id):
        seen.playing.append(file_id)
        real_playing(file_id)

    real_playing = edl.playing
    opened = []

    def store():  # SQLite must be opened on the server's thread, as in the server
        if not opened:
            opened.append(open_file_db(str(tmp_path / "library.db"))["tracking"]["joins"])
        return opened[0]

    monkeypatch.setattr(edl, "_store", store)
    monkeypatch.setattr(edl, "addon_token", lambda: "t")
    monkeypatch.setattr(edl, "_ahead", set())
    monkeypatch.setattr(edl, "_skipped", {})
    monkeypatch.setattr(stremio_routes, "db", SimpleNamespace(get_media_details=details))
    monkeypatch.setattr(stremio_routes, "_title_allowed", allowed)
    monkeypatch.setattr(stremio_routes, "_file_number", number)
    monkeypatch.setattr(stremio_routes, "record_client", nothing)
    monkeypatch.setattr(stream_routes, "record_stream_start", nothing)
    monkeypatch.setattr(stream_routes, "media_streamer", media)
    monkeypatch.setattr(stream_routes, "playing", playing)

    app = FastAPI()
    app.include_router(stremio_routes.router)
    app.include_router(stream_routes.router)
    app.dependency_overrides[stremio_routes.resolve_token] = lambda: {}
    app.dependency_overrides[stream_routes.resolve_token] = lambda: {}
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="off"))
    thread = threading.Thread(target=web.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not web.started:
        time.sleep(0.01)
    monkeypatch.setattr(edl.Telegram, "PORT", port)

    seen.base, seen.titles = f"http://127.0.0.1:{port}", titles
    yield seen
    seen.go.set()
    web.should_exit = True
    thread.join(10)
    sock.close()


def settle():
    for _ in range(1000):
        if not edl._warming:
            return
        time.sleep(0.01)
    pytest.fail("the preparation did not end")


def clusters():
    return [cluster for _, cluster, _, kind in edl._index("dl/x/video.mkv", FILM) if kind == edl.VIDEO]


@pytest.fixture
def places(server):
    """(where the reading ahead for 25 s begins, how long it is): the keyframes at 10 s and 20 s."""
    def read(url, start, length):
        return FILM[start:start + length]

    real, edl._read = edl._read, read
    found = clusters()
    edl._read = real
    return found[1], found[2] - found[1] + 8 * MIB


# the addresses that streamPreparationUrl builds (StreamPreparationTest.kt has the same shapes)
@pytest.mark.parametrize("path", [
    "stream/movie/tt1254207.json?at=25000",
    "stream/movie/tt1254207.json?lang=en&at=25000",
    "stream/series/tt0000002%3A1%3A2.json?at=25000",
])
def test_the_address_of_the_app_gets_the_resume_place_read(server, places, path):
    status, answer = get(f"{server.base}/stremio/t/{path}", "Ktor client")
    settle()
    assert status == 200
    own = server.dl[:]
    assert [read[2:] for read in own if read[3] > 4 * MIB] == [places]
    assert all(agent.startswith("Python-urllib") and title == server.titles[0] for agent, title, *_ in own)
    assert server.playing == [] and edl._skipped == {}
    assert get(f"{server.base}/stremio/t/{path.replace('at=25000', 'x=1')}", "Ktor client") == (200, answer)
    settle()
    assert [read for read in server.dl[len(own):] if read[3] > 4 * MIB] == []
    if "series" in path:
        assert (server.asked[0]["season_number"], server.asked[0]["episode_number"]) == (1, 2)


def probe_agent(monkeypatch):
    """The name that _probe gives ffprobe."""
    commands = []
    with monkeypatch.context() as patch:
        patch.setattr(edl.subprocess, "run", lambda cmd, **_: commands.append(cmd) or SimpleNamespace(stdout=b"{}"))
        edl._probe("http://127.0.0.1/x")
    return commands[0][commands[0].index("-user_agent") + 1]


@pytest.mark.parametrize("reader, goes_on", [("ffprobe of the server", True), ("Lavf/61.7.100", False), ("libmpv", False)])
def test_who_stops_a_running_preparation(server, monkeypatch, reader, goes_on):
    agent = probe_agent(monkeypatch) if reader.startswith("ffprobe") else reader
    taken, open_own = [], edl._open_own

    class Counted:
        def __init__(self, response):
            self.response = response

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.response.close()

        def read(self, *size):
            data = self.response.read(*size)
            if size:
                taken.append(len(data))
            return data

    monkeypatch.setattr(edl, "_open_own", lambda request, timeout: Counted(open_own(request, timeout=timeout)))
    first, other = server.titles
    server.hold = first
    get(f"{server.base}/stremio/t/stream/movie/tt1254207.json?at=25000", "Ktor client")
    assert server.started.wait(10)
    assert get(f"{server.base}/dl/t/{other}/video.mkv", agent)[0] == 206
    server.go.set()
    settle()
    # stopped: within 1 MiB of the request, which can arrive while the second piece is being read
    assert sum(taken) == 4 * MIB if goes_on else sum(taken) <= 2 * MIB
    assert server.playing == ([] if goes_on else [other])
