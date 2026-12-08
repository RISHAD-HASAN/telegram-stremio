"""One channel of a library scan: batching, empties, a flood wait and a cancel.

The scan walks message ids in batches and hands the video ones to the indexer.
What matters to a user is that a scan of a big channel stops, that a flood wait
does not lose the batch, that an empty stretch ends a scan when the channel does
not report its last message, and that pressing stop takes effect promptly.
"""

from types import SimpleNamespace

import pytest
from pyrogram.errors import FloodWait

from Backend.helper import scan_manager as sm


class Message:
    def __init__(self, mid, empty=False):
        self.id = mid
        self.empty = empty
        self.media = None if empty else object()


class Client:
    """A channel whose messages are the ids in `had`; `last` is what the probe says."""

    def __init__(self, had=(), last=10, flood_at=None):
        self.had = set(had)
        self.last = last
        self.flood_at = flood_at
        self.batches = []

    async def get_chat(self, chat_id):
        return SimpleNamespace(title="Channel")

    async def get_messages(self, chat_id, ids):
        self.batches.append(ids)
        if self.flood_at is not None and self.flood_at in ids:
            self.flood_at = None
            raise FloodWait(0)
        return [Message(i, empty=i not in self.had) for i in ids]

    async def send_message(self, chat_id, text):
        if self.last is None:
            raise RuntimeError("cannot post a probe here")
        return Message(self.last)

    async def delete_messages(self, chat_id, ids):
        return True


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(sm, "SCAN_BATCH_SIZE", 4)
    monkeypatch.setattr(sm, "SCAN_MAX_EMPTY_BATCHES", 2)
    monkeypatch.setattr(sm, "SCAN_MAX_ID_CAP", 100)
    monkeypatch.setattr(sm, "SCAN_PERSIST_EVERY", 1000)
    m = sm.ScanManager()
    processed = []

    async def process(client, message, chat_id):
        processed.append(message.id)

    async def persist():
        pass

    m._process_message = process
    m._persist = persist
    m.state.update(status="scanning", counters=sm.ScanManager._blank_state()["counters"])
    m.processed = processed
    return m


async def test_every_video_message_of_a_channel_is_processed(manager):
    client = Client(had={2, 5, 9}, last=10)
    await manager._scan_channel(client, -1001, "-100:1")
    assert manager.processed == [2, 5, 9]
    assert manager.state["counters"]["total_found"] == 3
    assert manager.state["counters"]["processed"] == 3


async def test_the_scan_stops_at_the_last_message_of_the_channel(manager):
    client = Client(had={1}, last=3)
    await manager._scan_channel(client, -1001, "-100:1")
    assert max(max(b) for b in client.batches) == 3


async def test_a_channel_that_cannot_report_its_end_stops_after_empty_batches(manager):
    client = Client(had={}, last=None)
    await manager._scan_channel(client, -1001, "-100:1")
    # two empty batches of four, then the loop gives up
    assert len(client.batches) == 2


async def test_a_flood_wait_retries_the_same_batch(manager):
    client = Client(had={1, 2}, last=8, flood_at=5)
    await manager._scan_channel(client, -1001, "-100:1")
    assert manager.processed == [1, 2]
    assert client.batches.count([5, 6, 7, 8]) == 2


async def test_a_failed_batch_is_counted_and_the_scan_goes_on(manager):
    client = Client(had={1, 9}, last=9)

    async def once_broken(chat_id, ids):
        if ids and ids[0] == 5:
            raise RuntimeError("network")
        return [Message(i, empty=i not in client.had) for i in ids]

    client.get_messages = once_broken
    await manager._scan_channel(client, -1001, "-100:1")
    assert manager.state["counters"]["errors"] == 1
    assert manager.processed == [1, 9]


async def test_a_cancel_takes_effect_between_messages(manager):
    client = Client(had={1, 2}, last=10)
    original = client.get_messages

    async def stop_after_first(chat_id, ids):
        manager._cancel = True          # the button is pressed mid-batch
        return await original(chat_id, ids)

    client.get_messages = stop_after_first
    stopped = await manager._scan_channel(client, -1001, "-100:1")
    assert stopped is False
    assert manager.processed == []
    assert manager.state["cursors"]["-100:1"] == 1


async def test_a_private_channel_stops_the_scan_with_its_error(manager):
    from pyrogram.errors import ChannelPrivate

    client = Client(last=5)

    async def private(chat_id):
        raise ChannelPrivate("nope")

    client.get_chat = private
    with pytest.raises(ChannelPrivate):
        await manager._scan_channel(client, -1001, "-100:1")


async def test_the_resume_cursor_is_used_for_the_next_run(manager):
    manager.state["cursors"] = {"-100:1": 7}
    client = Client(had={7, 9}, last=10)
    await manager._scan_channel(client, -1001, "-100:1")
    assert min(min(b) for b in client.batches) >= 7
