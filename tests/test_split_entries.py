"""How often a split film is in the source list. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

import pytest

from Backend.config import Telegram
from Backend.fastapi.routes import stremio_routes as routes

PARTS = [{"chat_id": 1, "msg_id": 1}, {"chat_id": 1, "msg_id": 2}]


def sources(monkeypatch, app_key, **file):
    async def details(**_):
        return {"telegram": [{"id": "abc", "name": "Big.Buck.Bunny.2008.1080p.mkv", "quality": "1080p", "size": "4 GB", **file}]}

    async def allowed(**_):
        return True

    async def number(*wanted):
        return wanted

    async def record(*_):
        pass

    monkeypatch.setattr(Telegram, "APP_KEY", app_key)
    monkeypatch.setattr(routes, "db", SimpleNamespace(get_media_details=details))
    monkeypatch.setattr(routes, "_title_allowed", allowed)
    monkeypatch.setattr(routes, "_file_number", number)
    monkeypatch.setattr(routes, "record_client", record)
    monkeypatch.setattr(routes, "client_ip_from", lambda _: "")
    monkeypatch.setattr(routes, "prepare", lambda *_: None)
    answer = asyncio.run(routes.get_streams("t", "movie", "tt1254207", SimpleNamespace(headers={}), {}))
    return [(s["name"], s["title"], s["url"].split("/")[-4]) for s in answer["streams"]]


def test_the_app_shows_a_split_film_like_any_other(monkeypatch):
    [(name, text, link)] = sources(monkeypatch, "key", parts=PARTS, group_key="g")
    [(whole_name, whole_text, whole_link)] = sources(monkeypatch, "key")
    assert (name, text) == (whole_name, whole_text)
    assert (link, whole_link) == ("edl", "dl")


def test_a_split_zip_cannot_be_joined_by_the_player(monkeypatch):
    [(_, _, link)] = sources(monkeypatch, "key", parts=PARTS, group_key="g.zip")
    assert link == "dl"


def test_other_players_can_choose_the_plain_file_on_the_server(monkeypatch):
    assert sorted(link for _, _, link in sources(monkeypatch, "", parts=PARTS, group_key="g")) == ["dl", "edl"]


@pytest.mark.parametrize("numbers, shown", [
    ([1, 2, 3], True),
    ([0, 1, 2], True),
    ([1, 3], False),
    ([2, 3], False),
    ([2], True),  # can be a film with "part 2" in its title
    ([None, None], True),  # saved before the numbers were kept
])
def test_a_split_film_without_one_of_its_parts_is_not_offered(monkeypatch, numbers, shown):
    parts = [{"chat_id": 1, "msg_id": i, "part_number": n} for i, n in enumerate(numbers)]
    assert bool(sources(monkeypatch, "key", parts=parts, group_key="g")) == shown
