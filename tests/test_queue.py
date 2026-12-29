"""Files waiting to be indexed survive failures and restarts. Run: python -m pytest tests"""

import asyncio
from types import SimpleNamespace

from pyrogram.errors import FloodWait

from Backend.helper.settings_manager import Settings, SettingsManager
from Backend.pyrofork.plugins import receiver


class Pending:
    def __init__(self):
        self.docs = {}

    async def update_one(self, key, update, upsert):
        self.docs[key["_id"]] = dict(update["$set"])

    async def delete_one(self, key):
        self.docs.pop(key["_id"], None)

    def find(self, _):
        async def to_list(_, docs=list(self.docs.values())):
            return docs

        return SimpleNamespace(to_list=to_list)


def fake_db(monkeypatch, *, indexed=None, saved="id"):
    pending, inserts = Pending(), []

    async def get_ids(channel, msg_id):
        return indexed

    async def insert(*args, **kw):
        inserts.append(kw["msg_id"])
        return saved

    monkeypatch.setattr(receiver, "db", SimpleNamespace(
        dbs={"tracking": {"pending_files": pending}}, get_media_ids_by_part=get_ids, insert_media=insert))
    asyncio.run(receiver._remember(-1001, 5))
    return pending, inserts


ITEM = ({"media_type": "movie"}, 1, 5, "1GB", 1, "f.mkv")


def test_saved_file_is_forgotten_and_failed_one_is_kept(monkeypatch):
    pending, inserts = fake_db(monkeypatch)
    asyncio.run(receiver._index_queued(ITEM))
    assert inserts == [5] and not pending.docs

    pending, _ = fake_db(monkeypatch, saved=None)
    asyncio.run(receiver._index_queued(ITEM))
    assert pending.docs


def test_already_indexed_post_is_not_inserted_again(monkeypatch):
    pending, inserts = fake_db(monkeypatch, indexed=("tt1", 1))
    asyncio.run(receiver._index_queued(ITEM))
    assert not inserts and not pending.docs


def test_restart_resumes_and_drops_deleted_posts(monkeypatch):
    pending, _ = fake_db(monkeypatch)
    asyncio.run(receiver._remember(-1001, 6))
    SettingsManager._current = Settings({"auth_channels": ["-1001"]})
    handled = []

    async def handle(client, message):
        handled.append(message.id)

    async def get_messages(chat_id, msg_id):
        return SimpleNamespace(id=msg_id, empty=msg_id == 6)

    monkeypatch.setattr(receiver, "file_receive_handler", handle)
    asyncio.run(receiver.resume_pending([SimpleNamespace(get_messages=get_messages)]))
    assert handled == [5] and list(pending.docs) == ["1:5"]


def test_flood_wait_is_retried(monkeypatch):
    pending, _ = fake_db(monkeypatch)
    SettingsManager._current = Settings({"auth_channels": ["-1001"]})
    calls, slept = [], []

    async def lookup(*args, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise FloodWait(value=3)
        return {"encoded_string": "x", "media_type": "movie"}

    async def nothing(*args, **kw):
        slept.extend(args[:1])

    monkeypatch.setattr(receiver, "metadata", lookup)
    monkeypatch.setattr(receiver, "asleep", nothing)
    monkeypatch.setattr(receiver, "apply_video_thumb_to_metadata", lambda *args: None)
    monkeypatch.setattr(receiver, "_ensure_process_file", lambda: None)
    monkeypatch.setattr(receiver, "file_queue", asyncio.Queue())
    video = SimpleNamespace(file_name="Film 2020.mkv", file_size=10, width=0, height=0, duration=0)
    message = SimpleNamespace(id=77, chat=SimpleNamespace(id=-1001, username=None), video=video,
                              document=None, animation=None, caption=None, forward_date=None)
    asyncio.run(receiver.file_receive_handler(None, message))
    assert len(calls) == 2 and slept[-1] != 0 and receiver.file_queue.qsize() == 1
    assert "1:77" in pending.docs  # cleared only once the worker has saved it
