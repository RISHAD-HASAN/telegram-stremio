import asyncio
import secrets
import time
from contextlib import contextmanager

from pyrogram import Client, raw
from pyrogram.errors import (
    ApiIdInvalid,
    AuthKeyDuplicated,
    BadRequest,
    FloodWait,
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberBanned,
    PhoneNumberFlood,
    PhoneNumberInvalid,
    PhonePasswordFlood,
    SessionPasswordNeeded,
    Unauthorized,
)
from pyrogram.types import User

import Backend.pyrofork.bot as botmod
from Backend import db
from Backend.config import Telegram
from Backend.helper import task_manager
from Backend.helper.encrypt import decode_string, encode_string
from Backend.logger import LOGGER

_PENDING = {}
_PENDING_TTL = 600
LOG_OUT_SECONDS = 5
CONNECT_SECONDS = 25


# What can go wrong at every step of a login, in words that help the person logging in
@contextmanager
def _plain_errors():
    try:
        yield
    except FloodWait as e:
        wait = f"{e.value} seconds" if e.value < 120 else f"{e.value // 60 + 1} minutes" if e.value < 7200 else f"{e.value // 3600 + 1} hours"
        raise ValueError(f"Too many attempts. Try again in {wait}.")
    except (PhoneNumberFlood, PhonePasswordFlood):
        raise ValueError("Too many attempts with this number. Try again tomorrow.")
    except PhoneNumberBanned:
        raise ValueError("Telegram has banned this phone number.")
    except (OSError, asyncio.TimeoutError):
        raise ValueError("Telegram cannot be reached. Check your internet connection, and the date and time of this device. If your network blocks Telegram, use a VPN.")


async def _cleanup_pending():
    now = time.time()
    for lid in [k for k, v in _PENDING.items() if now - v["ts"] > _PENDING_TTL]:
        entry = _PENDING.pop(lid, None)
        if entry:
            try:
                await entry["client"].disconnect()
            except Exception:
                pass


def _profile(me) -> dict:
    name = " ".join(p for p in [me.first_name, me.last_name] if p) or "Telegram User"
    phone = me.phone_number or ""
    if phone and not phone.startswith("+"):
        phone = "+" + phone
    return {
        "name": name,
        "username": me.username or "",
        "phone": phone,
        "user_id": me.id,
    }


async def _store_session(session_string: str, profile: dict) -> None:
    encoded = await encode_string(session_string)
    doc = {
        "session": encoded,
        "active": True,
        "created_at": time.time(),
        **profile,
    }
    await db.dbs["tracking"]["state"].update_one(
        {"_id": "user_session"}, {"$set": doc}, upsert=True
    )


async def _read_stored() -> dict:
    return await db.dbs["tracking"]["state"].find_one({"_id": "user_session"}) or {}


async def get_active_session_string() -> str:
    doc = await _read_stored()
    if not doc or not doc.get("active") or not doc.get("session"):
        return ""
    try:
        return await decode_string(doc["session"])
    except Exception:
        return ""


async def _activate(session_string: str) -> None:
    try:
        if Telegram.LOGIN_MODE:
            from Backend.pyrofork.clients import start_login as start_login_client
            await start_login_client(session_string)
        elif botmod.Userbot is None:
            botmod.build_userbot(session_string)
            try:
                await botmod.Userbot.start()
            except Exception as e:
                # A client that never started must not stay set: streams would use it
                botmod.Userbot = None
                LOGGER.warning(f"[SESSION] Userbot could not be started, streaming goes on with the bots: {e}")
                return
            botmod.Userbot.username = getattr(botmod.Userbot.me, "username", None)
            LOGGER.info("Userbot session activated live from stored session.")
        for mod in (task_manager,):
            try:
                mod._userbot_session_dead = False
            except Exception:
                pass
    except Exception as e:
        LOGGER.warning(f"[SESSION] Live Userbot activation failed (restart to apply): {e}")


async def _deactivate() -> None:
    if Telegram.LOGIN_MODE:
        from Backend.pyrofork.clients import stop_all_clients
        await stop_all_clients()
        return
    try:
        if botmod.Userbot is not None:
            await botmod.Userbot.stop()
    except Exception:
        pass
    botmod.Userbot = None


# Login mode at startup. Without a usable login the server still runs, so that
# the user can log in; a network error is raised, because the login is fine.
async def start_stored_login() -> None:
    from Backend.pyrofork.clients import start_login as start_login_client
    session_string = await get_active_session_string()
    if not session_string:
        LOGGER.info("Not logged in to Telegram yet: log in under Settings.")
        return
    try:
        await start_login_client(session_string)
        LOGGER.info("Logged in to Telegram with the stored login.")
    except (Unauthorized, AuthKeyDuplicated) as e:
        LOGGER.warning(f"Telegram ended this login, log in again: {e}")
        await remove_session()


async def start_login(phone: str) -> dict:
    await _cleanup_pending()
    phone = (phone or "").strip()
    if not phone:
        raise ValueError("Enter a valid phone number with country code (e.g. +12025550123).")
    if not Telegram.API_ID or not Telegram.API_HASH:
        raise ValueError("API_ID / API_HASH are not configured.")

    client = Client(f"login_{secrets.token_hex(6)}", api_id=Telegram.API_ID, api_hash=Telegram.API_HASH, in_memory=True)
    try:
        with _plain_errors():
            # Without a connection pyrogram tries forever
            await asyncio.wait_for(client.connect(), CONNECT_SECONDS)
            sent = await client.send_code(phone)
    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        if isinstance(e, ApiIdInvalid):
            raise ValueError("Telegram does not know this API ID and API hash. Copy both again from https://my.telegram.org.")
        if isinstance(e, (PhoneNumberInvalid, BadRequest)):
            raise ValueError("That phone number was rejected by Telegram. Check the country code and try again.")
        raise

    login_id = secrets.token_hex(12)
    _PENDING[login_id] = {"client": client, "phone": phone, "hash": sent.phone_code_hash, "ts": time.time()}
    return {"login_id": login_id}


async def submit_code(login_id: str, code: str) -> dict:
    entry = _PENDING.get(login_id)
    if not entry:
        raise ValueError("Login session expired. Start again.")
    client = entry["client"]
    code = (code or "").strip().replace(" ", "")
    try:
        with _plain_errors():
            user = await client.sign_in(entry["phone"], entry["hash"], code)
    except SessionPasswordNeeded:
        return {"status": "password_needed"}
    except PhoneCodeInvalid:
        raise ValueError("The code you entered is incorrect.")
    except PhoneCodeExpired:
        _PENDING.pop(login_id, None)
        try:
            await client.disconnect()
        except Exception:
            pass
        raise ValueError("The code has expired. Please request a new one.")
    if not isinstance(user, User):
        raise ValueError("There is no Telegram account with this number. Create it in the Telegram app first.")
    return await _finalize(login_id)


async def submit_password(login_id: str, password: str) -> dict:
    entry = _PENDING.get(login_id)
    if not entry:
        raise ValueError("Login session expired. Start again.")
    client = entry["client"]
    try:
        with _plain_errors():
            await client.check_password((password or "").strip())
    except PasswordHashInvalid:
        raise ValueError("Incorrect two-step verification password.")
    return await _finalize(login_id)


async def _finalize(login_id: str) -> dict:
    entry = _PENDING.pop(login_id, None)
    client = entry["client"]
    me = await client.get_me()
    profile = _profile(me)
    session_string = await client.export_session_string()
    try:
        await client.disconnect()
    except Exception:
        pass
    await _store_session(session_string, profile)
    await _activate(session_string)
    return {"status": "ok", "profile": profile}


async def get_session_status() -> dict:
    client = botmod.multi_clients.get(0) if Telegram.LOGIN_MODE else None
    if client:
        try:
            await asyncio.wait_for(client.invoke(raw.functions.updates.GetState()), LOG_OUT_SECONDS)
        except (Unauthorized, AuthKeyDuplicated):  # ended in Telegram under Settings > Devices
            await remove_session()
        except Exception as e:  # offline does not mean logged out
            LOGGER.info(f"[SESSION] login not checked: {e!r}")
    doc = await _read_stored()
    if not doc:
        return {"connected": False, "profile": None}
    return {
        "connected": bool(doc.get("active")),
        "live": 0 in botmod.multi_clients if Telegram.LOGIN_MODE else botmod.Userbot is not None,
        "profile": {
            "name": doc.get("name"),
            "username": doc.get("username"),
            "phone": doc.get("phone"),
            "user_id": doc.get("user_id"),
        },
    }


async def disconnect_session() -> dict:
    await db.dbs["tracking"]["state"].update_one({"_id": "user_session"}, {"$set": {"active": False}})
    await _deactivate()
    return {"ok": True}


async def reconnect_session() -> dict:
    session_string = None
    doc = await _read_stored()
    if doc and doc.get("session"):
        try:
            session_string = await decode_string(doc["session"])
        except Exception:
            session_string = None
    if not session_string:
        raise ValueError("No stored session to reconnect.")
    await db.dbs["tracking"]["state"].update_one({"_id": "user_session"}, {"$set": {"active": True}})
    await _activate(session_string)
    return {"ok": True}


# Ends the login at Telegram too, so that it leaves the list of devices and a copy of it stops working. Only for a real
# logout: closing the app, restarting and disconnecting keep the login.
async def _log_out() -> None:
    # Outside login mode client 0 is the main bot
    client = botmod.multi_clients.get(0) if Telegram.LOGIN_MODE else botmod.Userbot
    if client is None:
        return
    try:
        await asyncio.wait_for(client.invoke(raw.functions.auth.LogOut()), LOG_OUT_SECONDS)
    except Exception as e:
        LOGGER.warning(f"[SESSION] Telegram did not end the login, remove it there under Settings > Devices: {e!r}")


async def remove_session() -> dict:
    await _log_out()
    await db.dbs["tracking"]["state"].delete_one({"_id": "user_session"})
    await _deactivate()
    return {"ok": True}
