import asyncio

from pyrogram import Client
from pyrogram.session import Session

from Backend.config import Telegram
from Backend.logger import LOGGER


async def _restart(self) -> None:
    lock = self.__dict__.setdefault("_restart_lock", asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        delay = 5
        while True:
            try:
                await self.stop()
            except Exception:
                pass
            unanswered = list(self.results.values())
            try:
                await self.start()
                # The new connection does not answer what the old one was asked: ask again now, not after the timeout
                for result in unanswered:
                    result.event.set()
                return
            except Exception as e:
                LOGGER.warning(f"Telegram session restart failed, retrying in {delay}s: {e}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)


Session.restart = _restart

# pyrogram keeps the answer of a cancelled request, up to 1 MB of video, for as long as the session lives. Every jump in a
# film cancels some, so they run to their end.
_send = Session.send


async def _send_to_the_end(self, *args, **kwargs):
    return await asyncio.shield(_send(self, *args, **kwargs))


Session.send = _send_to_the_end

# Primary client: the main bot (loads plugins), or in login mode the user's own
# account (gets its session and handlers in clients.start_login)
StreamBot = Client(
    name='bot',
    api_id=Telegram.API_ID,
    api_hash=Telegram.API_HASH,
    **({"in_memory": True, "device_model": "Telegram Stremio"} if Telegram.LOGIN_MODE else
       {"bot_token": Telegram.BOT_TOKEN, "plugins": {"root": "Backend/pyrofork/plugins"}}),
    sleep_threshold=20,
    workers=6,
    max_concurrent_transmissions=10
)
StreamBot.username = None  # known once it has started

USERBOT_CLIENT_INDEX = -1

# Userbot client, built at runtime via build_userbot() from the stored session
Userbot = None

# Shared multi-client registries
multi_clients = {}
work_loads = {}
client_dc_map = {}
client_failures = {}
client_avg_mbps = {}


# Build (and register) the Userbot client from a session string at runtime
def build_userbot(session_string: str):
    global Userbot
    Userbot = Client(
        name='userbot',
        api_id=Telegram.API_ID,
        api_hash=Telegram.API_HASH,
        session_string=session_string,
        device_model='Telegram Stremio',
        sleep_threshold=20,
        workers=6,
        max_concurrent_transmissions=10,
        no_updates=True,
        in_memory=True,
    )
    work_loads[USERBOT_CLIENT_INDEX] = 0
    client_failures[USERBOT_CLIENT_INDEX] = 0
    client_avg_mbps[USERBOT_CLIENT_INDEX] = 0.0
    return Userbot


# Resolve the bot's public t.me URL from cached username/me
def get_streambot_url() -> str:
    try:
        username = getattr(StreamBot, "username", None)
        if not username:
            me = getattr(StreamBot, "me", None)
            username = getattr(me, "username", None) if me else None
        if username:
            return f"https://t.me/{username}"
    except Exception:
        pass
    return "https://t.me/"


# Per-client workload map ({botN: load}), busiest first; {} when idle
def work_loads_summary() -> dict:
    if not work_loads:
        return {}
    return {
        f"bot{c + 1}": load
        for c, (_, load) in enumerate(sorted(work_loads.items(), key=lambda x: x[1], reverse=True))
    }


if Userbot is not None:
    work_loads[USERBOT_CLIENT_INDEX] = 0
    client_failures[USERBOT_CLIENT_INDEX] = 0
    client_avg_mbps[USERBOT_CLIENT_INDEX] = 0.0
