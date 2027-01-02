"""Login mode: the user's own account works in place of the bots. Run: python -m pytest tests"""

import asyncio
import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient
from pyrogram import Client, raw
from pyrogram.errors import (
    ApiIdInvalid,
    AuthKeyDuplicated,
    AuthKeyUnregistered,
    FloodWait,
    PasswordHashInvalid,
    PeerIdInvalid,
    PhoneCodeInvalid,
    PhoneNumberBanned,
    PhoneNumberFlood,
    PhoneNumberInvalid,
    PhonePasswordFlood,
    UsernameNotOccupied,
)

from Backend.config import Telegram, config_problems
from Backend.fastapi.routes import stream_routes
from Backend.fastapi.routes.api_routes import update_settings_api
from Backend.helper import session_auth, task_manager
from Backend.helper.scan_manager import ScanManager
from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.pyrofork import bot, clients


class Account:
    """A Telegram client; everything it would post is a failure when it is a person's account."""

    def __init__(self, is_bot):
        self.me, self.handlers, self.posted = SimpleNamespace(is_bot=is_bot), [], 0

    async def get_chat_history(self, chat_id, limit):
        yield SimpleNamespace(id=77)

    async def send_message(self, chat_id, text):
        self.posted += 1
        return SimpleNamespace(id=78)

    async def delete_messages(self, *args):
        pass

    def add_handler(self, handler, group=0):
        self.handlers.append(handler)


def test_a_scan_never_posts_from_the_users_account():
    person, bot = Account(False), Account(True)
    assert asyncio.run(ScanManager()._probe_last_message_id(person, -1001)) == 77 and person.posted == 0
    assert asyncio.run(ScanManager()._probe_last_message_id(bot, -1001)) == 78 and bot.posted == 1


def test_the_users_account_does_not_answer_commands():
    person, bot = Account(False), Account(True)
    clients._register_plugin_handlers(person)
    clients._register_plugin_handlers(bot)
    assert len(person.handlers) == 3 and len(bot.handlers) == 5


def test_only_the_api_key_is_required(monkeypatch):
    for name, value in {"API_ID": 1, "API_HASH": "x", "BOT_TOKEN": ""}.items():
        monkeypatch.setattr(Telegram, name, value)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    assert config_problems() == []
    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)
    assert any("BOT_TOKEN" in p for p in config_problems())


@pytest.fixture
def stored_login(monkeypatch):
    removed = []

    async def session():
        return "session"

    async def remove():
        removed.append(True)

    monkeypatch.setattr(session_auth, "get_active_session_string", session)
    monkeypatch.setattr(session_auth, "remove_session", remove)

    def run(error):
        async def start(_):
            raise error
        monkeypatch.setattr(clients, "start_login", start)
        asyncio.run(session_auth.start_stored_login())
        return removed
    return run


def test_an_ended_login_asks_to_log_in_again(stored_login):
    assert stored_login(AuthKeyUnregistered()) == [True]
    assert stored_login(AuthKeyDuplicated()) == [True, True]


def test_no_internet_keeps_the_login(stored_login, monkeypatch):
    with pytest.raises(ConnectionError):
        stored_login(ConnectionError("offline"))


def test_logging_in_and_out(monkeypatch):
    """After the login the account is client 0, with its chats known; after the logout it is gone."""
    steps = []

    async def chats():
        steps.append("chats")
        raise AttributeError("a chat that pyrogram cannot read")  # the login works without it

    class User(Account):
        username = None
        storage = SimpleNamespace(session_string=None)

        async def start(self):
            steps.append(self.storage.session_string)
            self.me.username = "me"

        async def stop(self):
            steps.append("stopped")

    user = User(False)

    async def initialize():
        clients.multi_clients[0], clients.work_loads[0] = user, 0

    async def step(name):
        steps.append(name)

    monkeypatch.setattr(clients, "StreamBot", user)
    monkeypatch.setattr(clients, "meet_chats", chats)
    monkeypatch.setattr(clients.scan_manager, "scan_new", lambda: step("scan"))
    monkeypatch.setattr(clients, "initialize_clients", initialize)
    monkeypatch.setattr(clients, "warm_streamers", lambda: None)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)

    async def run():
        await session_auth._activate("one")
        assert clients.multi_clients == {0: user} and user.username == "me"
        await asyncio.sleep(0)
        await session_auth._activate("two")  # logging in again replaces the first login
        await asyncio.sleep(0)
        await session_auth._deactivate()
        assert clients.multi_clients == {} and clients.work_loads == {}

    asyncio.run(run())
    assert steps == ["one", "chats", "scan", "stopped", "two", "chats", "scan", "stopped"]


@pytest.fixture
def live_login(monkeypatch):
    """A running login that notes what happens to it; `answer` is what Telegram does when it is told to log out."""
    login = SimpleNamespace(steps=[], answer=None)

    class User(Account):
        async def invoke(self, query):
            login.steps.append(type(query).__name__)
            if login.answer:
                await login.answer()

        async def stop(self):
            login.steps.append("stopped")

    async def stored():
        return await state.find_one({"_id": "user_session"})

    state = AsyncMongoMockClient()["tracking"]["state"]
    asyncio.run(state.insert_one({"_id": "user_session", "session": "s", "active": True}))
    login.stored = lambda: asyncio.run(stored())
    monkeypatch.setattr(session_auth, "db", SimpleNamespace(dbs={"tracking": {"state": state}}))
    monkeypatch.setattr(session_auth, "LOG_OUT_SECONDS", 0.05)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    clients.multi_clients[0] = User(False)
    yield login
    clients.multi_clients.clear()


async def offline():
    raise ConnectionError("offline")


@pytest.mark.parametrize("answer", [None, offline, lambda: asyncio.sleep(60)])
def test_a_logout_ends_the_login_at_telegram_too(live_login, answer):
    live_login.answer = answer
    asyncio.run(asyncio.wait_for(session_auth.remove_session(), 5))
    assert live_login.steps == ["LogOut", "stopped"] and live_login.stored() is None


def test_stopping_and_disconnecting_keep_the_login_at_telegram(live_login):
    asyncio.run(session_auth.disconnect_session())
    assert live_login.steps == ["stopped"] and live_login.stored()["session"] == "s"


def test_an_end_of_login_at_the_start_sends_no_logout(live_login, monkeypatch):
    user = clients.multi_clients.pop(0)  # it is registered only once it works

    async def refused(_):
        raise AuthKeyUnregistered()

    async def session():
        return "s"

    monkeypatch.setattr(clients, "StreamBot", user)
    monkeypatch.setattr(clients, "start_login", refused)
    monkeypatch.setattr(session_auth, "get_active_session_string", session)
    asyncio.run(session_auth.start_stored_login())
    assert live_login.steps == []


def test_the_main_bot_is_never_logged_out(live_login, monkeypatch):
    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)
    monkeypatch.setattr(bot, "Userbot", None)
    asyncio.run(session_auth.remove_session())
    assert live_login.steps == [] and live_login.stored() is None


def test_library_changes_leave_the_users_messages_alone(monkeypatch):
    def pool():
        raise AssertionError("would delete from the user's own chats")

    monkeypatch.setattr(task_manager, "_bot_pool", pool)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    asyncio.run(task_manager.delete_message(-1001, 5))


def test_a_chat_joined_after_the_start_can_be_added(monkeypatch):
    seen, joined = set(), {-1001111111}

    class User:
        async def get_chat(self, chat_id):
            if chat_id not in seen:
                raise PeerIdInvalid()

    async def meet():
        seen.update(joined)

    monkeypatch.setattr(clients, "StreamBot", User())
    monkeypatch.setattr(clients, "meet_chats", meet)
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    monkeypatch.setattr(SettingsManager, "_current", Settings({}))
    saved = []

    async def update(db, values):
        saved.append(values)
        return {}

    monkeypatch.setattr(SettingsManager, "update", update)
    asyncio.run(update_settings_api({"auth_channels": ["1111111"], "anime_channels": ["-1001111111"]}))
    assert saved == [{"auth_channels": ["-1001111111"], "anime_channels": ["-1001111111"]}]
    with pytest.raises(HTTPException) as refused:
        asyncio.run(update_settings_api({"auth_channels": ["-1002222222"]}))
    assert "-1002222222" in refused.value.detail and len(saved) == 1


@pytest.mark.parametrize("pasted, found", [
    ("https://t.me/c/1234567890/42", "-1001234567890"),
    ("t.me/c/1234567890/7/42", "-1001234567890"),  # a post in a topic
    ("https://web.telegram.org/a/#-1001234567890", "-1001234567890"),
    ("https://web.telegram.org/k/#-1234567890", "-1001234567890"),
    ("https://web.telegram.org/k/#@telegram", "-1001111111111"),
    ("https://t.me/telegram/42", "-1001111111111"),
    ("https://t.me/s/telegram", "-1001111111111"),
    (" @telegram ", "-1001111111111"),
    ("@somebody", None),  # a person
    ("https://t.me/nothing_here", None),
    ("https://t.me/+AbCdEfGh", "https://t.me/+AbCdEfGh"),  # refused later, like any other text
    ("1234567890", "1234567890"),
    ("-1001234567890", "-1001234567890"),
])
def test_a_link_from_telegram_is_as_good_as_the_id(monkeypatch, pasted, found):
    class User:
        async def get_chat(self, name):
            if name == "nothing_here":
                raise UsernameNotOccupied()
            return SimpleNamespace(id={"telegram": -1001111111111, "somebody": 12345}[name])

    monkeypatch.setattr(clients, "StreamBot", User())
    assert asyncio.run(clients.channel_id(pasted)) == found


def test_the_account_reads_what_a_bot_cannot(monkeypatch):
    monkeypatch.setattr(stream_routes, "multi_clients", {0: "account", 1: "bot"})
    monkeypatch.setattr(stream_routes, "_get_streamer", lambda client, index: client)
    monkeypatch.setattr(stream_routes, "select_best_client", lambda dc: 1)
    monkeypatch.setattr(stream_routes, "client_failures", {})

    async def fetch(streamer):
        if streamer == "bot":
            raise ConnectionError("not in the chat")
        return "file"

    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    assert asyncio.run(stream_routes._db_client(fetch)) == (0, "account", "file")
    assert stream_routes.client_failures == {1: 1}
    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)
    with pytest.raises(ConnectionError):
        asyncio.run(stream_routes._db_client(fetch))


def test_bots_never_scan_in_login_mode(monkeypatch):
    person, helper = Account(False), Account(True)
    monkeypatch.setattr(bot, "multi_clients", {0: person, 1: helper})
    monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
    assert ScanManager()._client_pool(person) == [person]
    monkeypatch.setattr(Telegram, "LOGIN_MODE", False)
    assert ScanManager()._client_pool(person)[:2] == [person, helper]


def test_bot_tokens_can_be_added_and_removed(monkeypatch):
    running = {}

    async def start(client_id, token):
        return None if "bad" in token else (client_id, token)

    async def stop(client_id):
        running.pop(client_id), clients.client_tokens.pop(client_id)

    monkeypatch.setattr(clients, "multi_clients", running)
    monkeypatch.setattr(clients, "client_tokens", {})
    monkeypatch.setattr(clients, "start_client", start)
    monkeypatch.setattr(clients, "stop_client", stop)

    def use(*tokens):
        monkeypatch.setattr(SettingsManager, "_current", Settings({"multi_tokens": list(tokens)}))
        return asyncio.run(clients.reload_multi_token_clients())

    assert use("one", "bad") == {"stopped": 0, "started": 1, "total_clients": 1}
    assert use() == {"stopped": 1, "started": 0, "total_clients": 0}


def test_the_helper_starts_and_stops_with_the_app(tmp_path):
    """The real program: an update of pyrofork once broke it while every other test passed."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    env = {**os.environ, "LOGIN_MODE": "true", "APP_KEY": "k", "DATA_DIR": str(tmp_path), "PORT": str(port), "API_ID": "1", "API_HASH": "x"}
    helper = subprocess.Popen([sys.executable, "-m", "Backend"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(120):
            try:
                answer = httpx.get(f"http://127.0.0.1:{port}/api/admin/stats", headers={"X-App-Key": "k"}, trust_env=False)
                break
            except httpx.TransportError:
                assert helper.poll() is None, helper.stdout.read()
                time.sleep(0.25)
        assert answer.status_code == 200
        helper.stdin.close()  # as when the app closes or crashes
        helper.wait(timeout=20)
    finally:
        helper.kill()


def test_updates_from_other_chats_are_dropped_before_they_are_read(monkeypatch):
    monkeypatch.setattr(SettingsManager, "_current", Settings({"auth_channels": ["-1001234567890"]}))

    async def run():
        client = Client("test", api_id=1, api_hash="x", in_memory=True)
        clients._drop_unwanted_updates(client)
        queue = client.dispatcher.updates_queue
        for channel in (1234567890, 2234567890):
            queue.put_nowait((raw.types.UpdateDeleteChannelMessages(channel_id=channel, messages=[1], pts=1, pts_count=1), {}, {}))
        queue.put_nowait(None)  # pyrogram's own sign to stop
        return [queue.get_nowait() for _ in range(queue.qsize())]

    kept, stop = asyncio.run(run())
    assert kept[0].channel_id == 1234567890 and stop is None


def test_the_app_has_no_web_pages():
    code = ("from fastapi.testclient import TestClient; from Backend.fastapi.main import app; c = TestClient(app, headers={'X-App-Key': 'k'}); "
            "print([c.get(p, follow_redirects=False).status_code for p in ('/', '/login', '/admin/settings', '/api/admin/settings', '/dl/x/y/z')])")
    answer = subprocess.run([sys.executable, "-c", code], env={**os.environ, "LOGIN_MODE": "true", "APP_KEY": "k"},
                            capture_output=True, text=True)
    # 503: the library is not open yet
    assert "[404, 404, 404, 200, 503]" in answer.stdout, answer.stdout + answer.stderr


def test_only_files_in_ticked_chats_are_read(monkeypatch):
    monkeypatch.setattr(SettingsManager, "_current", Settings({"auth_channels": ["-1001234567890"]}))
    file, text = raw.types.MessageMediaDocument(), None

    def posted(channel, media):
        return SimpleNamespace(message=SimpleNamespace(peer_id=raw.types.PeerChannel(channel_id=channel), media=media))

    assert clients._is_wanted(posted(1234567890, file))
    assert not clients._is_wanted(posted(1234567890, text))
    assert not clients._is_wanted(posted(2234567890, file))
    assert clients._is_wanted(raw.types.UpdateDeleteChannelMessages(channel_id=1234567890, messages=[1], pts=1, pts_count=1))
    assert not clients._is_wanted(raw.types.UpdateUserTyping(user_id=1, action=raw.types.SendMessageTypingAction()))


class LoginClient:
    """Telegram's answers during a login; an exception is raised."""

    def __init__(self, **answers):
        self.answers, self.disconnected = answers, 0

    async def _answer(self, step):
        answer = self.answers.get(step)
        if isinstance(answer, Exception):
            raise answer
        return answer() if callable(answer) else answer

    async def connect(self):
        if self.answers.get("connect") == "never":
            await asyncio.Event().wait()

    async def send_code(self, phone):
        return await self._answer("send_code")

    async def sign_in(self, *args):
        return await self._answer("sign_in")

    async def check_password(self, password):
        return await self._answer("password")

    async def disconnect(self):
        self.disconnected += 1


@pytest.mark.parametrize("step, answer, message", [
    ("connect", "never", "cannot be reached"),
    ("send_code", ConnectionError(), "cannot be reached"),
    ("send_code", PhoneNumberBanned(), "banned this phone number"),
    ("send_code", PhoneNumberFlood(), "Try again tomorrow"),
    ("send_code", PhonePasswordFlood(), "Try again tomorrow"),
    ("send_code", PhoneNumberInvalid(), "Check the country code"),
    ("send_code", ApiIdInvalid(), "API ID"),
    ("send_code", FloodWait(90), "in 90 seconds"),
    ("sign_in", FloodWait(3600), "in 61 minutes"),
    ("sign_in", TimeoutError(), "cannot be reached"),
    ("sign_in", PhoneCodeInvalid(), "code you entered is incorrect"),
    ("sign_in", False, "no Telegram account"),
    ("password", FloodWait(86400), "in 25 hours"),
    ("password", PasswordHashInvalid(), "Incorrect two-step"),
])
def test_a_failed_login_step_says_why(monkeypatch, step, answer, message):
    client = LoginClient(**{"send_code": SimpleNamespace(phone_code_hash="h"), step: answer})
    monkeypatch.setattr(session_auth, "Client", lambda *args, **kwargs: client)
    monkeypatch.setattr(session_auth, "CONNECT_SECONDS", 0.05)
    monkeypatch.setattr(session_auth, "_PENDING", {})
    monkeypatch.setattr(Telegram, "API_ID", 1)
    monkeypatch.setattr(Telegram, "API_HASH", "x")

    async def log_in():
        login_id = (await session_auth.start_login("+12025550123"))["login_id"]
        await (session_auth.submit_password if step == "password" else session_auth.submit_code)(login_id, "1")

    with pytest.raises(ValueError, match=message):
        asyncio.run(log_in())
    assert client.disconnected == (step in ("connect", "send_code"))


@pytest.mark.parametrize("problem, connected", [
    (None, True),
    (ConnectionError("offline"), True),
    (AuthKeyUnregistered(), False),
])
def test_a_login_that_was_ended_on_another_device_is_noticed(monkeypatch, problem, connected):
    class User:
        async def invoke(self, query):
            if problem:
                raise problem

    async def run():
        monkeypatch.setattr(Telegram, "LOGIN_MODE", True)
        monkeypatch.setattr(session_auth, "db", SimpleNamespace(dbs={"tracking": AsyncMongoMockClient()["tracking"]}))
        monkeypatch.setattr(session_auth.botmod, "multi_clients", {0: User()})

        async def deactivate():
            session_auth.botmod.multi_clients.clear()

        monkeypatch.setattr(session_auth, "_deactivate", deactivate)
        await session_auth.db.dbs["tracking"]["state"].insert_one({"_id": "user_session", "active": True, "name": "A"})
        assert (await session_auth.get_session_status())["connected"] == connected

    asyncio.run(run())


def test_a_cancelled_request_runs_to_its_end(monkeypatch):
    done = []

    async def send(session, wait):
        await asyncio.sleep(wait)
        done.append(session)

    async def run():
        monkeypatch.setattr(session_auth.botmod, "_send", send)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(session_auth.botmod._send_to_the_end("jump", 0.05), 0.01)
        await asyncio.sleep(0.1)
        assert done == ["jump"]  # else pyrogram would keep its answer in memory

    asyncio.run(run())
