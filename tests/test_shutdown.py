"""Shutdown (Ctrl+C): the Telegram clients are stopped while their worker
tasks still run. pyrogram waits for those workers when a client stops, so
cancelling every task first made the shutdown end in a CancelledError."""
import os

os.environ.setdefault("DATABASE", "mongodb://localhost:27017/db1,mongodb://localhost:27017/db2")

import asyncio

import pytest
from pyrogram import Client

import Backend.__main__ as main


class FakeClient:
    """Stops the way a pyrogram client does: by waiting for its dispatcher workers."""

    def __init__(self, name, connected=True):
        self.name = name
        self.is_connected = connected
        self.stops = 0
        self._real = Client(name, api_id=1, api_hash="x", in_memory=True, skip_updates=True, workers=2)

    async def start(self):
        await self._real.dispatcher.start()
        return self

    async def stop(self):
        self.stops += 1
        await self._real.dispatcher.stop()
        self.is_connected = False


class FakeDb:
    def __init__(self):
        self.disconnected = 0

    async def disconnect(self):
        self.disconnected += 1


@pytest.fixture
def services(monkeypatch):
    database = FakeDb()
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "server_task", None)
    monkeypatch.setattr(main.botmod, "Userbot", None)
    monkeypatch.setattr(main.botmod, "multi_clients", {})
    monkeypatch.setattr(main, "running_clients", lambda: [])
    return database


async def test_clients_stop_while_their_workers_still_run(services, monkeypatch):
    bot = await FakeClient("bot").start()
    userbot = await FakeClient("userbot").start()
    extra = await FakeClient("extra").start()
    helper = await FakeClient("helper").start()
    monkeypatch.setattr(main, "StreamBot", bot)
    monkeypatch.setattr(main.botmod, "Userbot", userbot)
    monkeypatch.setattr(main.botmod, "multi_clients", {0: bot, 1: extra, -1: userbot})
    monkeypatch.setattr(main, "running_clients", lambda: [helper])
    background = asyncio.create_task(asyncio.sleep(3600))

    await main.stop_services()

    # Each client once, also the ones that are registered twice
    assert [c.stops for c in (bot, userbot, extra, helper)] == [1, 1, 1, 1]
    assert background.cancelled()
    assert services.disconnected == 1


async def test_a_client_that_is_not_connected_is_left_alone(services, monkeypatch):
    bot = FakeClient("bot", connected=False)
    monkeypatch.setattr(main, "StreamBot", bot)

    await main.stop_services()

    assert bot.stops == 0
    assert services.disconnected == 1


async def test_a_failing_or_hanging_client_does_not_block_the_rest(services, monkeypatch):
    class Failing(FakeClient):
        async def stop(self):
            self.stops += 1
            raise ConnectionError("Client is already terminated")

    class Hanging(FakeClient):
        async def stop(self):
            self.stops += 1
            await asyncio.sleep(3600)

    good = await FakeClient("good").start()
    failing, hanging = Failing("failing"), Hanging("hanging")
    monkeypatch.setattr(main, "StreamBot", failing)
    monkeypatch.setattr(main.botmod, "multi_clients", {1: hanging, 2: good})
    monkeypatch.setattr(main, "CLIENT_STOP_SECONDS", 0.05)

    await main.stop_services()

    assert (failing.stops, hanging.stops, good.stops) == (1, 1, 1)
    assert services.disconnected == 1


async def test_the_web_server_is_asked_to_stop_and_waited_for(services, monkeypatch):
    class FakeServer:
        should_exit = False

    server = FakeServer()
    order = []

    async def serve():
        while not server.should_exit:
            await asyncio.sleep(0.01)
        order.append("server")

    class Recording(FakeClient):
        async def stop(self):
            order.append("client")
            await super().stop()

    monkeypatch.setattr(main, "server", server)
    monkeypatch.setattr(main, "server_task", asyncio.create_task(serve()))
    monkeypatch.setattr(main, "StreamBot", await Recording("bot").start())

    await main.stop_services()

    assert order == ["server", "client"]
    assert services.disconnected == 1
