import re
from asyncio import create_task, gather

from pyrogram import Client, raw, utils
from pyrogram.errors import BadRequest, ChannelInvalid, ChannelPrivate, PeerIdInvalid, Unauthorized

from Backend.config import Telegram
from Backend.fastapi.routes.stream_routes import _streamer_by_client, warm_streamers
from Backend.helper.custom_dl import ByteStreamer
from Backend.helper.scan_manager import scan_manager
from Backend.helper.settings_manager import SettingsManager, clean_bot_token
from Backend.logger import LOGGER
from Backend.pyrofork.bot import StreamBot, client_dc_map, multi_clients, work_loads

client_tokens: dict[int, str] = {}

# Read the configured multi-client tokens from settings
class TokenParser:
    @staticmethod
    def parse_from_settings() -> dict[int, str]:
        tokens = SettingsManager.current().multi_tokens
        parsed = {}
        for i, tok in enumerate(tokens):
            cleaned = clean_bot_token(tok)
            if not cleaned:
                continue
            if cleaned != (tok or "").strip():
                # Never log the secret itself — bot_id is public information.
                LOGGER.warning(
                    f"Multi-token #{i + 1} (bot_id {cleaned.split(':', 1)[0]}) "
                    "had stray characters removed before use."
                )
            parsed[i + 1] = cleaned
        return parsed


# Attach the same update handlers the main bot runs (live indexing, caption
# edits/deletes, /tidy, /start) to an extra bot client, so posts in channels
# where only this bot is a member still get indexed. The receiver
# de-duplicates posts that several bots in the same channel all deliver.
def _register_plugin_handlers(client) -> None:
    from pyrogram import filters
    from pyrogram.handlers import DeletedMessagesHandler, EditedMessageHandler, MessageHandler

    from Backend.pyrofork.plugins.receiver import (
        file_deleted_handler,
        file_edited_handler,
        file_receive_handler,
        tidy_cmd,
    )
    from Backend.pyrofork.plugins.start import send_start_message

    media_filter = (filters.channel | filters.group) & (filters.document | filters.video)
    client.add_handler(MessageHandler(file_receive_handler, media_filter))
    client.add_handler(EditedMessageHandler(file_edited_handler, media_filter))
    client.add_handler(DeletedMessagesHandler(file_deleted_handler, filters.channel | filters.group))
    if not client.me.is_bot:  # the user's own account must not answer commands in private chats
        return
    client.add_handler(MessageHandler(tidy_cmd, filters.command("tidy") & filters.private), group=11)
    client.add_handler(MessageHandler(send_start_message, filters.command("start") & filters.private), group=10)


# Start a single bot client and register its DC/workload
async def start_client(client_id: int, token: str):
    try:
        LOGGER.info(f"Starting - Bot Client {client_id}")
        client = await Client(
            name=str(client_id),
            api_id=Telegram.API_ID,
            api_hash=Telegram.API_HASH,
            bot_token=token,
            sleep_threshold=100,
            in_memory=True,
            no_updates=Telegram.LOGIN_MODE,
        ).start()

        try:
            client_dc = await client.storage.dc_id()
            client_dc_map[client_id] = client_dc
            LOGGER.info(f"Client {client_id} connected to DC {client_dc}")
        except Exception as e:
            LOGGER.warning(f"Could not get DC for Client {client_id}: {e}")
            client_dc_map[client_id] = None

        # get_messages waits out any flood wait, however long; the account can take over from a bot
        if Telegram.LOGIN_MODE:
            invoke = client.invoke
            client.invoke = lambda query, *args, **kwargs: invoke(query, *args, **{**kwargs, "sleep_threshold": 3})

        # In login mode the account sees every new file, and the bots only stream
        if not Telegram.LOGIN_MODE:
            try:
                _register_plugin_handlers(client)
            except Exception as e:
                LOGGER.warning(f"Could not register plugin handlers on Client {client_id}: {e}")

        work_loads[client_id] = 0
        return client_id, client
    except Exception as e:
        _tok = str(token or "")
        LOGGER.error(
            f"Client {client_id} token fingerprint: bot_id={_tok.split(':', 1)[0]!r}, "
            f"length={len(_tok)} (a valid token is bot_id digits + ':' + 35 chars). "
            "If this length is correct and Telegram still rejects it, the token "
            "itself has been revoked — issue a new one in BotFather."
        )
        LOGGER.error(f"Failed to start Client - {client_id} Error: {e}", exc_info=True)
        return None


# Stop a client and purge all of its registry entries
async def stop_client(client_id: int) -> None:
    client = multi_clients.pop(client_id, None)
    work_loads.pop(client_id, None)
    client_dc_map.pop(client_id, None)
    client_tokens.pop(client_id, None)
    for streamer in (_streamer_by_client.pop(client, None), ByteStreamer._instances.pop(client_id, None)):
        if streamer:
            streamer.close()

    if client:
        try:
            await client.stop()
            LOGGER.info(f"Stopped Bot Client {client_id}")
        except Exception as e:
            LOGGER.warning(f"Error stopping Client {client_id}: {e}")


async def stop_all_clients() -> None:
    await gather(*(stop_client(client_id) for client_id in list(multi_clients)))


# Whether an update can be a file in one of the library's chats, or one that was deleted there
def _is_wanted(update) -> bool:
    message = getattr(update, "message", None)
    if message is not None and not isinstance(getattr(message, "media", None), raw.types.MessageMediaDocument):
        return False
    channel = getattr(getattr(message, "peer_id", None), "channel_id", None) or getattr(update, "channel_id", None)
    settings = SettingsManager.current()
    return bool(channel) and str(utils.get_channel_id(channel)) in settings.auth_channels + settings.manual_channels


# The library reads everything that arrives in any chat of the account, and for a reply or a topic post it fetches
# another message. In busy groups that uses up Telegram's limit, and opening a file then waits up to 25 seconds.
def _drop_unwanted_updates(client) -> None:
    dispatcher = client.dispatcher
    process = dispatcher._process_packet

    async def process_wanted(packet, lock):
        if _is_wanted(packet[0]):
            await process(packet, lock)
        else:
            dispatcher.updates_queue.task_done()

    dispatcher._process_packet = process_wanted


if Telegram.LOGIN_MODE:
    _drop_unwanted_updates(StreamBot)


# Login mode: the user's own account takes the main bot's place
async def start_login(session_string: str) -> None:
    await stop_all_clients()
    StreamBot.storage.session_string = session_string
    await StreamBot.start()
    StreamBot.username = StreamBot.me.username
    _register_plugin_handlers(StreamBot)
    try:
        await meet_chats()
    except Unauthorized:
        raise
    except Exception as e:  # the chats seen so far still work, can_open() meets the others later
        LOGGER.warning(f"Could not read the whole chat list: {e!r}")
    await initialize_clients()
    warm_streamers()
    create_task(scan_manager.scan_new())


# Telegram accepts a chat's ID only after this session has seen the chat
async def meet_chats() -> None:
    async for _ in StreamBot.get_dialogs():
        pass
    # get_dialogs leaves out the archive
    # shortcut: the first 100 archived chats, add paging if somebody has more
    await StreamBot.invoke(raw.functions.messages.GetDialogs(
        folder_id=1, offset_date=0, offset_id=0, offset_peer=raw.types.InputPeerEmpty(), limit=100, hash=0))


# Whether the account can read a chat, also one that it joined after the start
async def can_open(chat_id: str) -> bool:
    for retry in (False, True):
        if retry:
            await meet_chats()
        try:
            await StreamBot.get_chat(int(chat_id))
            return True
        except (ChannelInvalid, ChannelPrivate, PeerIdInvalid, KeyError, ValueError):
            pass
    return False


_WEB = r"(?:https?://)?web\.telegram\.org/\w+/?#"
_ID_LINK = re.compile(rf"(?:(?:https?://)?t\.me/c/|{_WEB}-(?:100(?=\d{{10}}))?)(\d+)")
_NAME_LINK = re.compile(rf"(?:(?:https?://)?t\.me/(?:s/)?|(?:{_WEB})?@)(\w{{4,}})")


# The ID behind what people copy in Telegram: the link of a post, a web.telegram.org address or an @name.
# Anything else comes back as it is; None when no channel or group has that name.
async def channel_id(text: str) -> str | None:
    text = str(text).strip()
    if link := _ID_LINK.match(text):
        return f"-100{link[1]}"
    if link := _NAME_LINK.match(text):
        try:
            found = (await StreamBot.get_chat(link[1])).id
        except (BadRequest, KeyError, ValueError):
            return None
        return str(found) if str(found).startswith("-100") else None
    return text


# Bring up the main client plus every configured extra client
async def initialize_clients() -> None:
    multi_clients[0], work_loads[0] = StreamBot, 0

    try:
        main_dc = await StreamBot.storage.dc_id()
        client_dc_map[0] = main_dc
        LOGGER.info(f"Main StreamBot connected to DC {main_dc}")
    except Exception as e:
        LOGGER.warning(f"Could not get DC for StreamBot: {e}")
        client_dc_map[0] = None

    all_tokens = TokenParser.parse_from_settings()
    if not all_tokens:
        LOGGER.info("No additional Bot Clients found, Using default client")
        return

    tasks = [create_task(start_client(i, token)) for i, token in all_tokens.items()]
    results = await gather(*tasks)

    # start_client returns None for a bot that failed to start; the others carry on without it.
    started = dict(result for result in results if result and result[1])
    multi_clients.update(started)
    for client_id, token in all_tokens.items():
        if client_id in started:
            client_tokens[client_id] = token

    if len(multi_clients) != 1:
        LOGGER.info(f"Multi-Client Mode Enabled with {len(multi_clients)} clients")
    else:
        LOGGER.info("No additional clients were initialized, using default client")


# Reconcile running clients with the current token settings
async def reload_multi_token_clients() -> dict:
    new_tokens = TokenParser.parse_from_settings()

    old_ids = set(client_tokens.keys())
    new_ids = set(new_tokens.keys())

    to_stop = [cid for cid in old_ids if cid not in new_ids or client_tokens.get(cid) != new_tokens.get(cid)]
    for cid in to_stop:
        await stop_client(cid)

    started = {}
    to_start = {cid: tok for cid, tok in new_tokens.items() if cid not in old_ids or client_tokens.get(cid) != tok}

    if to_start:
        tasks = [create_task(start_client(cid, tok)) for cid, tok in to_start.items()]
        results = await gather(*tasks)
        started = dict(result for result in results if result and result[1])
        multi_clients.update(started)
        for cid, tok in to_start.items():
            if cid in started:
                client_tokens[cid] = tok

    LOGGER.info(
        f"Multi-token reload complete — {len(to_stop)} stopped, "
        f"{len(started)} (re)started, {len(multi_clients)} total clients active."
    )
    return {
        "stopped": len(to_stop),
        "started": len(started),
        "total_clients": len(multi_clients),
    }
