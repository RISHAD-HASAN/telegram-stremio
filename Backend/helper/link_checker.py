import asyncio
import time

from pyrogram.errors import FloodWait

from Backend.helper.encrypt import decode_string
from Backend.helper.pyro import is_media, read_messages
from Backend.logger import LOGGER
import Backend.pyrofork.bot as botmod
from Backend.pyrofork.bot import multi_clients

BATCH_SIZE = 200


# Background task that periodically flags dead Telegram links
class DeadLinkChecker:
    def __init__(self, db, app, check_interval_hours: int = 24 * 7):
        self.db = db
        self.app = app
        self.check_interval_seconds = check_interval_hours * 3600
        self.is_running = False

    async def start(self):
        if self.is_running:
            return
        self.is_running = True
        LOGGER.info(f"Started Dead Link Checker background task (Interval: {self.check_interval_seconds}s)")
        asyncio.create_task(self._run_loop())

    async def _run_loop(self):
        await asyncio.sleep(120)

        while self.is_running:
            try:
                await self._scan_if_due()
            except Exception as e:
                LOGGER.error(f"Error in Dead Link Checker loop: {e}")

            await asyncio.sleep(3600)

    # The time of the last full check is kept: the app is opened far more often than a check is needed, and a check
    # makes Telegram slow down playback.
    async def _scan_if_due(self):
        state = self.db.dbs["tracking"]["state"]
        last = await state.find_one({"_id": "link_check"}) or {}
        if time.time() - last.get("at", 0) < self.check_interval_seconds:
            return
        LOGGER.info("Starting Dead Link Checker scan...")
        if await self._scan_all_media():
            await state.update_one({"_id": "link_check"}, {"$set": {"at": time.time()}}, upsert=True)
            LOGGER.info("Dead Link Checker scan complete.")

    async def _scan_all_media(self) -> bool:
        clients = list(multi_clients.values())
        if botmod.Userbot is not None and all(botmod.Userbot is not c for c in clients):
            clients.append(botmod.Userbot)

        if not clients:
            LOGGER.warning("No Telegram clients available for Dead Link Checker.")
            return False

        for i in range(1, self.db.current_db_index + 1):
            for kind in ("movie", "tv"):
                try:
                    await self._scan_titles(clients, kind, i)
                except Exception as e:
                    LOGGER.error(f"Error scanning {kind} titles in DB {i}: {e}")
        return True

    async def _scan_titles(self, clients, kind: str, db_index: int):
        files = []  # (TMDB id, file, its Telegram messages)
        async for title in self.db.dbs[f"storage_{db_index}"][kind].find({}):
            episodes = [e for s in title.get("seasons") or [] for e in s.get("episodes") or []]
            for file in [f for holder in (title, *episodes) for f in holder.get("telegram") or []]:
                if not file.get("is_dead"):
                    files.append((title.get("tmdb_id"), file, await self._messages_of(file.get("id"))))

        dead = await self._dead_messages(clients, {m for *_, messages in files for m in messages})
        for tmdb_id, file, messages in files:
            if dead.intersection(messages):  # a split file needs every part
                LOGGER.warning(f"Found dead link for {kind} {tmdb_id}: {file.get('name')}")
                await self.db.flag_dead_link(kind, tmdb_id, db_index, file.get("id"))

    # The (chat id, message id) pairs a file consists of
    async def _messages_of(self, file_id: str) -> list:
        try:
            decoded = await decode_string(file_id)
            return [(int(p["chat_id"]), int(p["msg_id"])) for p in decoded.get("parts") or [decoded]]
        except Exception as e:
            LOGGER.error(f"Link checker failed to decode {file_id}: {e}")
            return []

    # Those that are gone. A message counts as gone when a client can read its chat and no client finds a file in it.
    async def _dead_messages(self, clients, messages: set) -> set:
        chats: dict = {}
        for chat, message_id in sorted(messages):
            chats.setdefault(chat, []).append(message_id)

        dead = set()
        locks = [asyncio.Lock() for _ in clients]
        # An account reads without get_messages, which the bots need for opening files (see read_messages)
        readers = [i for i, client in enumerate(clients) if client.me and not client.me.is_bot] or range(len(clients))

        async def check(number: int, chat: int, missing: list):
            readable = False
            first = readers[number % len(readers)]  # they share the batches; the others look for what is missing
            for i in [*range(first, len(clients)), *range(first)]:
                async with locks[i]:
                    try:
                        missing = await self._missing(clients[i], int(f"-100{chat}"), missing)
                        readable = True
                        await asyncio.sleep(1)
                    except FloodWait as e:
                        await asyncio.sleep(getattr(e, "value", 5) + 1)
                    except Exception:
                        continue
                if not missing:
                    break
            if readable:
                dead.update((chat, m) for m in missing)

        batches = [(chat, ids[start:start + BATCH_SIZE]) for chat, ids in chats.items() for start in range(0, len(ids), BATCH_SIZE)]
        await asyncio.gather(*(check(number, *batch) for number, batch in enumerate(batches)))
        return dead

    async def _missing(self, client, chat_id: int, ids: list) -> list:
        found = {m.id for m in await read_messages(client, chat_id, ids) if is_media(m)}
        missing = [i for i in ids if i not in found]
        if missing and not client.me.is_bot:  # the history of a chat can hide old messages that still open
            found = {m.id for m in await client.get_messages(chat_id, missing, replies=0) if is_media(m)}
            missing = [i for i in missing if i not in found]
        return missing
