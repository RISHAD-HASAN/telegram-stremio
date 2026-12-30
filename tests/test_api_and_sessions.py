"""Admin API, subtitles, Userbot session and stream order. Run: python -m pytest tests"""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from Backend.config import Telegram
from Backend.fastapi.routes import api_routes, stream_routes, stremio_routes
from Backend.helper import session_auth, subtitles, task_manager
from Backend.helper.encrypt import encode_string
from Backend.pyrofork import bot


# ---- admin API -------------------------------------------------------------

def test_details_of_an_unknown_title_are_a_404(monkeypatch):
    async def nothing(*args):
        return None

    monkeypatch.setattr(api_routes.db, "get_document", nothing)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api_routes.get_media_details_api(123, 1, "movie"))
    assert error.value.status_code == 404


def test_a_database_error_in_the_details_is_still_a_500(monkeypatch):
    async def broken(*args):
        raise RuntimeError("down")

    monkeypatch.setattr(api_routes.db, "get_document", broken)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api_routes.get_media_details_api(123, 1, "movie"))
    assert error.value.status_code == 500


def test_the_speed_test_reuses_the_streamer_of_the_client(monkeypatch):
    made = []

    class Streamer:
        _instances = {}

        def __init__(self, client, index):
            made.append((client, index))

        async def get_file_properties(self, chat_id, msg_id):
            return SimpleNamespace(dc_id=4)

    async def speed(client, idx, chat_id, msg_id, progress_callback=None):
        return {"client_index": idx}

    primary = type("Bot", (), {})()  # hashable, like a pyrogram client
    monkeypatch.setattr(stream_routes, "ByteStreamer", Streamer)
    monkeypatch.setattr(stream_routes, "_streamer_by_client", {})
    # Client 0 is missing, so the index passed on must be the client's own
    monkeypatch.setattr(api_routes, "multi_clients", {2: primary})
    monkeypatch.setattr(api_routes, "_speed_test_single_client", speed)

    async def run():
        quality = await encode_string({"chat_id": 1001, "msg_id": 5})
        events = []
        for _ in range(2):
            response = await api_routes.speed_test_stream_api(quality, 123, 1, "movie")
            events.append([json.loads(chunk[6:]) async for chunk in response.body_iterator])
        return events

    events = asyncio.run(run())
    assert made == [(primary, 2)]
    assert [e["target_dc"] for run in events for e in run if e["type"] == "start"] == [4, 4]
    assert events[1][-1]["type"] == "done"


# ---- subtitles -------------------------------------------------------------

@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(subtitles.db, "dbs", {"tracking": AsyncMongoMockClient()["tracking"]}, raising=False)

    async def movie(*args):
        return {"imdb_id": "tt2", "media_type": "movie"}

    async def tv(title, season, episode, *args):
        return {"imdb_id": "tt1", "media_type": "tv"}

    monkeypatch.setattr(subtitles, "fetch_movie_metadata", movie)
    monkeypatch.setattr(subtitles, "fetch_tv_metadata", tv)


@pytest.mark.parametrize("episode", [0, 1])
def test_a_posted_subtitle_of_an_episode_is_found(store, episode):
    async def run():
        assert await subtitles.ingest_subtitle(f"Some Show S01E{episode:02d} English.srt", -1001, 7)
        return await subtitles.get_subtitles_for("tt1", "tv", 1, episode)

    found = asyncio.run(run())
    assert [(s["season"], s["episode"], s["lang_label"]) for s in found] == [(1, episode, "English")]


def test_a_film_subtitle_has_no_season_or_episode(store):
    async def run():
        assert await subtitles.ingest_subtitle("Some Film 2020 English.srt", -1001, 8)
        return await subtitles.get_subtitles_for("tt2", "movie", None, None)

    found = asyncio.run(run())
    assert [(s["season"], s["episode"]) for s in found] == [(None, None)]


@pytest.mark.parametrize("episode", [0, "0"])
def test_a_manual_subtitle_for_episode_0_is_stored_and_found(store, episode):
    async def run():
        doc = await subtitles.manual_ingest_subtitle("tt1", "tv", 1, episode, "eng", "1001", 9, "a.srt")
        other = await subtitles.manual_ingest_subtitle("tt1", "tv", 1, 1, "eng", "1001", 10, "b.srt")
        return doc, other, await subtitles.get_subtitles_for("tt1", "tv", 1, 0)

    doc, _, found = asyncio.run(run())
    assert doc["episode"] == 0
    assert [s["msg_id"] for s in found] == [9]


def test_the_player_gets_the_subtitle_of_episode_0_only(store, monkeypatch):
    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)

    async def run():
        await subtitles.manual_ingest_subtitle("tt1", "tv", 1, 0, "eng", "1001", 9, "a.srt")
        await subtitles.manual_ingest_subtitle("tt1", "tv", 1, 1, "eng", "1001", 10, "b.srt")
        return await stremio_routes.get_subtitles("t", "series", "tt1:1:0", None, {})

    assert [s["id"] for s in asyncio.run(run())["subtitles"]] == ["tg-9"]


@pytest.fixture
def add_api(store, monkeypatch):
    async def imdb(*args):
        return "tt1"

    async def resolve(call):
        return {"chat_id": "1001", "msg_id": 9, "name": "a.srt", "lang_code": "eng"}

    monkeypatch.setattr(api_routes, "_resolve_imdb_id", imdb)
    monkeypatch.setattr(api_routes, "_telegram_client_pool", lambda: [object()])
    monkeypatch.setattr(api_routes, "_resolve_with_pool", resolve)

    def add(**item):
        return asyncio.run(api_routes.add_subtitles_api(
            {"media_type": "tv", "tmdb_id": 1, "db_index": 1, "items": [item]}
        ))
    return add


@pytest.mark.parametrize("episode", [0, "0"])
def test_the_panel_adds_a_subtitle_for_episode_0(add_api, episode):
    result = add_api(season=1, episode=episode)
    assert result["errors"] == []
    assert [(a["season"], a["episode"]) for a in result["added"]] == [(1, 0)]


@pytest.mark.parametrize("item", [{"season": 1}, {"season": 1, "episode": ""}, {"episode": 0}])
def test_the_panel_still_asks_for_season_and_episode(add_api, item):
    with pytest.raises(HTTPException) as error:
        add_api(**item)
    assert error.value.status_code == 400


# ---- Userbot session -------------------------------------------------------

@pytest.fixture
def userbot(monkeypatch):
    """build_userbot gives a client whose start() raises each error in `errors`, then works."""
    built, errors = [], []

    class Client:
        is_connected = False
        me = SimpleNamespace(username="person")
        username = None

        async def start(self):
            if errors:
                raise errors.pop(0)

    def build(session):
        built.append(session)
        bot.Userbot = Client()

    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)
    monkeypatch.setattr(bot, "Userbot", None)
    monkeypatch.setattr(bot, "build_userbot", build)
    monkeypatch.setattr(task_manager, "_userbot_session_dead", True, raising=False)
    return SimpleNamespace(built=built, errors=errors)


def test_a_refused_userbot_session_leaves_no_userbot_and_can_be_retried(userbot, monkeypatch):
    from pyrogram.errors import AuthKeyUnregistered
    warnings = []
    monkeypatch.setattr(session_auth.LOGGER, "warning", warnings.append)
    userbot.errors.append(AuthKeyUnregistered())

    asyncio.run(session_auth._activate("stored"))
    assert bot.Userbot is None
    assert len(warnings) == 1 and "bots" in warnings[0].lower()
    assert task_manager._userbot_session_dead is True

    asyncio.run(session_auth._activate("stored"))  # Reconnect
    assert userbot.built == ["stored", "stored"]
    assert bot.Userbot.username == "person"
    assert task_manager._userbot_session_dead is False


def test_a_failed_userbot_leaves_the_streams_to_the_bots(userbot, monkeypatch):
    userbot.errors.append(ConnectionError("offline"))
    asyncio.run(session_auth._activate("stored"))
    assert stream_routes._get_userbot_streamer() is None


def test_login_mode_failure_does_not_touch_the_userbot(userbot, monkeypatch):
    from Backend.pyrofork import clients

    async def refuse(session):
        raise ConnectionError("offline")

    kept = object()
    monkeypatch.setattr(bot, "Userbot", kept)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    monkeypatch.setattr(clients, "start_login", refuse)
    asyncio.run(session_auth._activate("stored"))
    assert bot.Userbot is kept and userbot.built == []


def _start_bots_from_source(stored_session, log):
    """Backend.__main__ must not be imported, so only _start_bots is compiled, with stubs."""
    path = Path(session_auth.__file__).parent.parent / "__main__.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_start_bots")

    async def nothing(*args, **kwargs):
        pass

    async def session():
        return stored_session

    main_bot = SimpleNamespace(start=nothing, me=SimpleNamespace(username="main"))
    env = {
        "StreamBot": main_bot, "botmod": bot, "_activate": session_auth._activate,
        "get_active_session_string": session, "initialize_clients": nothing,
        "setup_bot_commands": nothing, "asyncio": SimpleNamespace(sleep=nothing),
        "LOGGER": SimpleNamespace(info=log.append, warning=log.append, error=log.append),
    }
    exec(compile(ast.Module([function], []), str(path), "exec"), env)
    return env["_start_bots"]


@pytest.mark.parametrize("stored, refused, runs", [("stored", True, False), ("stored", False, True), ("", False, False)])
def test_the_server_starts_with_and_without_a_working_userbot(userbot, monkeypatch, stored, refused, runs):
    from pyrogram.errors import AuthKeyUnregistered
    log = []
    monkeypatch.setattr(stream_routes, "warm_streamers", lambda: None)
    monkeypatch.setattr(bot, "multi_clients", {})
    if refused:
        userbot.errors.append(AuthKeyUnregistered())

    asyncio.run(_start_bots_from_source(stored, log)())

    assert (bot.Userbot is not None) == runs
    assert any("StreamBot only" in line for line in log) == (not runs)
    assert any("@person" in line for line in log) == runs
    assert userbot.built == ([stored] if stored else [])


# ---- stream order ----------------------------------------------------------

@pytest.mark.parametrize("name, height", [
    ("Telegram 480p HDRip", 480), ("480p HDTV", 480), ("1080p60", 1080), ("576p", 480), ("540p", 480),
    ("1440p", 1080), ("480i", 480), ("1080i", 1080), ("2160p UHD", 2160), ("720p", 720), ("360p SD", 360),
    ("1080p HDRip", 1080), ("720P HD", 720), ("4K", 2160), ("UHD", 2160), ("FHD", 1080), ("HD", 720),
    ("SD", 480), ("Telegram", 1),
])
def test_stream_resolution(name, height):
    assert stremio_routes.get_resolution_priority(name) == height


def test_480p_hdrip_sorts_below_720p():
    names = ["Telegram 480p HDRip", "Telegram 720p"]
    assert sorted(names, key=stremio_routes.get_resolution_priority, reverse=True)[0] == "Telegram 720p"
