from asyncio import sleep
from typing import List

from pyrogram.errors import (
    FloodWait,
    ChatAdminRequired,
    ChannelPrivate,
    MessageDeleteForbidden,
    MessageAuthorRequired,
    PeerIdInvalid,
    UserNotParticipant,
    AuthKeyUnregistered,
    SessionRevoked,
    RPCError,
)

from Backend.config import Telegram
from Backend.logger import LOGGER
import Backend.pyrofork.bot as botmod
from Backend.pyrofork.bot import StreamBot

DELETE_BATCH_SIZE = 10
_FALLBACK_WORTHY = (
    ChatAdminRequired,
    ChannelPrivate,
    MessageDeleteForbidden,
    MessageAuthorRequired,
    UserNotParticipant,
    RPCError,
)
_SESSION_DEAD = (AuthKeyUnregistered, SessionRevoked)
_userbot_session_dead = False


def _userbot_usable() -> bool:
    return botmod.Userbot is not None and not _userbot_session_dead


async def _resolve_peer(client, chat_id) -> bool:
    try:
        await client.get_chat(chat_id)
        return True
    except Exception:
        return False


def _bot_pool():
    """Every configured bot as (label, client): main bot first, then the
    multi-token bots in index order. The Userbot is deliberately NOT included —
    it stays the last-resort fallback because it is the precious account."""
    pool = []

    def _add(label, client):
        if client is not None and all(client is not c for _, c in pool):
            pool.append((label, client))

    _add("StreamBot", StreamBot)
    try:
        for idx in sorted(botmod.multi_clients.keys()):
            _add(f"Bot{idx}", botmod.multi_clients[idx])
    except Exception:
        pass
    return pool


async def _try_bot_edit(client, label: str, chat_id: int, msg_id: int, new_caption: str) -> str:
    """One caption-edit attempt on one bot. Returns "ok", "fallback" (try the
    next bot) or "fatal" (stop, matching the old single-bot behaviour)."""
    try:
        await client.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=new_caption)
        await sleep(2)
        return "ok"
    except FloodWait as e:
        LOGGER.warning(f"[{label.upper()}] FloodWait for {e.value}s while editing message {msg_id} in {chat_id}")
        await sleep(e.value)
        try:
            await client.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=new_caption)
            return "ok"
        except _SESSION_DEAD as e2:
            LOGGER.error(f"[{label.upper()}] Session invalid ({type(e2).__name__}) while editing {msg_id} in {chat_id}: {e2}")
            return "fallback"
        except Exception as e2:
            LOGGER.error(f"[{label.upper()}] Retry after FloodWait failed while editing {msg_id} in {chat_id}: {e2}")
            return "fallback"
    except PeerIdInvalid as e:
        if await _resolve_peer(client, chat_id):
            try:
                await client.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=new_caption)
                return "ok"
            except _SESSION_DEAD as e2:
                LOGGER.error(f"[{label.upper()}] Session invalid ({type(e2).__name__}) while editing {msg_id} in {chat_id}: {e2}")
                return "fallback"
            except Exception as e2:
                LOGGER.error(f"[{label.upper()}] Retry after peer resolve failed while editing {msg_id} in {chat_id}: {e2}")
                return "fallback"
        LOGGER.info(f"[{label.upper()}] Peer unresolved while editing {msg_id} in {chat_id}: {e} — trying next bot")
        return "fallback"
    except _SESSION_DEAD as e:
        LOGGER.error(f"[{label.upper()}] Session invalid ({type(e).__name__}) while editing {msg_id} in {chat_id}: {e}")
        return "fallback"
    except _FALLBACK_WORTHY as e:
        LOGGER.info(f"[{label.upper()}] Cannot edit {msg_id} in {chat_id} ({type(e).__name__}) — trying next bot")
        return "fallback"
    except Exception as e:
        LOGGER.error(f"[{label.upper()}] Error while editing message {msg_id} in {chat_id}: {e}")
        return "fatal"


async def edit_message(chat_id: int, msg_id: int, new_caption: str):
    pool = _bot_pool()
    for label, client in pool:
        outcome = await _try_bot_edit(client, label, chat_id, msg_id, new_caption)
        if outcome in ("ok", "fatal"):
            return
    if _userbot_usable():
        LOGGER.info(f"[USERBOT] Fallback triggered: edit_message {msg_id} in {chat_id} (all {len(pool)} bot(s) failed)")
        await _userbot_edit(chat_id, msg_id, new_caption)
    else:
        LOGGER.error(f"Error while editing message {msg_id} in {chat_id}: every bot failed and no usable Userbot fallback")



async def _userbot_edit(chat_id: int, msg_id: int, new_caption: str):
    global _userbot_session_dead
    try:
        await botmod.Userbot.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=new_caption)
        await sleep(2)
    except FloodWait as e:
        LOGGER.warning(f"[USERBOT] FloodWait detected: sleeping {e.value}s (edit {msg_id} in {chat_id})")
        await sleep(e.value)
        try:
            await botmod.Userbot.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=new_caption)
        except Exception as e2:
            LOGGER.error(f"[USERBOT] Retry after FloodWait failed while editing {msg_id} in {chat_id}: {e2}")
    except PeerIdInvalid as e:
        if await _resolve_peer(botmod.Userbot, chat_id):
            try:
                await botmod.Userbot.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=new_caption)
                return
            except Exception as e2:
                LOGGER.error(f"[USERBOT] Retry after peer resolve failed while editing {msg_id} in {chat_id}: {e2}")
                return
        LOGGER.error(f"[USERBOT] Peer unresolved while editing {msg_id} in {chat_id}: {e}")
    except _SESSION_DEAD as e:
        _userbot_session_dead = True
        LOGGER.error(f"[USERBOT] Session invalid ({type(e).__name__}): {e}. Disabling Userbot fallback for this run.")
    except Exception as e:
        LOGGER.error(f"[USERBOT] Error while editing message {msg_id} in {chat_id}: {e}")


async def delete_message(chat_id: int, msg_id: int):
    await delete_messages_batch(chat_id, [msg_id])


async def delete_messages_batch(chat_id: int, msg_ids: List[int]):
    # In login mode the only client is the user's own account: the library must not delete from their chats.
    if not msg_ids or Telegram.LOGIN_MODE:
        return

    pool = _bot_pool()
    for i in range(0, len(msg_ids), DELETE_BATCH_SIZE):
        chunk = msg_ids[i:i + DELETE_BATCH_SIZE]
        remaining = chunk

        # Try every bot in turn; a bot that is not an admin of this chat
        # simply hands the remaining ids to the next one.
        for label, client in pool:
            if not remaining:
                break
            remaining = await _delete_chunk(client, label, chat_id, remaining)

        if remaining and _userbot_usable():
            LOGGER.info(f"[USERBOT] Fallback triggered: deleting {len(remaining)} message(s) in {chat_id}")
            remaining = await _delete_chunk(botmod.Userbot, "Userbot", chat_id, remaining)

        if remaining:
            LOGGER.error(
                f"Could not delete {len(remaining)} message(s) in {chat_id} "
                f"(tried every bot{' and the Userbot fallback' if _userbot_usable() else '; no usable Userbot fallback'})"
            )

        await sleep(1)



async def _delete_chunk(client, client_label: str, chat_id: int, msg_ids: List[int]) -> List[int]:
    global _userbot_session_dead
    try:
        await client.delete_messages(chat_id=chat_id, message_ids=msg_ids)
        LOGGER.info(f"[{client_label.upper()}] Deleted {len(msg_ids)} message(s) in {chat_id}")
        return []
    except FloodWait as e:
        LOGGER.warning(f"[{client_label.upper()}] FloodWait detected: sleeping {e.value}s ({len(msg_ids)} msg(s) in {chat_id})")
        await sleep(e.value)
        try:
            await client.delete_messages(chat_id=chat_id, message_ids=msg_ids)
            LOGGER.info(f"[{client_label.upper()}] Deleted {len(msg_ids)} message(s) in {chat_id} after FloodWait retry")
            return []
        except Exception as e2:
            LOGGER.error(f"[{client_label.upper()}] Retry after FloodWait failed in {chat_id}: {e2}")
            return msg_ids
    except PeerIdInvalid as e:
        if await _resolve_peer(client, chat_id):
            try:
                await client.delete_messages(chat_id=chat_id, message_ids=msg_ids)
                LOGGER.info(f"[{client_label.upper()}] Deleted {len(msg_ids)} message(s) in {chat_id} after peer resolve")
                return []
            except Exception as e2:
                LOGGER.error(f"[{client_label.upper()}] Retry after peer resolve failed in {chat_id}: {e2}")
                return msg_ids
        LOGGER.warning(f"[{client_label.upper()}] Peer unresolved in {chat_id}: {e}")
        return msg_ids
    except _SESSION_DEAD as e:
        if client_label == "Userbot":
            _userbot_session_dead = True
        LOGGER.error(f"[{client_label.upper()}] Session invalid ({type(e).__name__}): {e}")
        return msg_ids
    except _FALLBACK_WORTHY as e:
        LOGGER.debug(f"[{client_label.upper()}] Cannot delete in {chat_id} ({type(e).__name__}): {e}")
        return msg_ids
    except Exception as e:
        LOGGER.error(f"[{client_label.upper()}] Unexpected error deleting in {chat_id}: {e}")
        return msg_ids
