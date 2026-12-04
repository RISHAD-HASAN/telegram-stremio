"""A helper bot that cannot start is left out; the server and the other bots carry on."""

import pytest

from Backend.pyrofork import clients


class Storage:
    async def dc_id(self):
        return 4


class FakeBot:
    storage = Storage()


@pytest.fixture
def registries(monkeypatch):
    for name in ("multi_clients", "work_loads", "client_dc_map", "client_tokens"):
        monkeypatch.setattr(clients, name, {})
    monkeypatch.setattr(clients, "StreamBot", FakeBot())

    async def start_client(client_id, token):
        if token == "broken":
            return None                      # what start_client returns after logging the failure
        return client_id, FakeBot()

    monkeypatch.setattr(clients, "start_client", start_client)


async def test_startup_survives_a_helper_bot_that_fails(registries, monkeypatch):
    monkeypatch.setattr(clients.TokenParser, "parse_from_settings", staticmethod(lambda: {1: "good", 2: "broken", 3: "good"}))

    await clients.initialize_clients()

    assert sorted(clients.multi_clients) == [0, 1, 3]
    assert clients.client_tokens == {1: "good", 3: "good"}


async def test_reload_survives_a_helper_bot_that_fails(registries, monkeypatch):
    monkeypatch.setattr(clients.TokenParser, "parse_from_settings", staticmethod(lambda: {1: "broken", 2: "good"}))

    result = await clients.reload_multi_token_clients()

    assert sorted(clients.multi_clients) == [2]
    assert clients.client_tokens == {2: "good"}
    assert result["total_clients"] == 1
