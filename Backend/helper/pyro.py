from pyrogram.file_id import FileId
from typing import Optional
from Backend.logger import LOGGER
from Backend import __version__, now, timezone
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.exceptions import FileNotFound
from aiofiles import open as aiopen
from aiofiles.os import path as aiopath, remove as aioremove
from pyrogram import Client
from Backend.pyrofork.bot import StreamBot
from pyrogram.types import BotCommand
from pyrogram import enums


# Re-exported from name_cleaning for existing importers.
from Backend.helper.name_cleaning import (  # noqa: E402,F401
    _CHANNEL_TAG_PATTERN,
    _CODEC_WORD_PATTERN,
    _DECORATION_PATTERN,
    _DOMAIN_TAG_PATTERN,
    _EMOJI_PATTERN,
    clean_filename,
    finalize_media_name,
    remove_urls,
)


def is_media(message):
    return next(
        (
            getattr(message, attr)
            for attr in [
                "document", "photo", "video", "audio",
                "voice", "video_note", "sticker", "animation",
            ]
            if getattr(message, attr)
        ),
        None,
    )


def get_video_cover(message):
    media = getattr(message, "video", None) or getattr(message, "document", None)
    if not media:
        return None
    return getattr(media, "cover", None) or getattr(media, "video_cover", None) or getattr(message, "video_cover", None)


def message_has_thumb(message) -> bool:
    media = getattr(message, "video", None) or getattr(message, "document", None)
    if not media:
        return False
    if get_video_cover(message):
        return True
    return bool(getattr(media, "thumbs", None))


def get_thumb_download_target(message):
    cover = get_video_cover(message)
    if cover is not None:
        return cover
    media = getattr(message, "video", None) or getattr(message, "document", None)
    thumbs = getattr(media, "thumbs", None) if media else None
    if thumbs:
        return thumbs[-1]
    return None


def apply_video_thumb_to_metadata(metadata_info: dict, message, encoded: str) -> None:
    needs = False
    if metadata_info.get("media_type") == "tv":
        needs = not metadata_info.get("episode_backdrop")
    else:
        needs = not metadata_info.get("backdrop")
    if not needs or not message_has_thumb(message):
        return
    thumb_url = f"/thumb/{encoded}"
    if metadata_info.get("media_type") == "tv":
        metadata_info["episode_backdrop"] = thumb_url
    else:
        metadata_info["backdrop"] = thumb_url


# The messages with these ids (ascending). Opening a file needs get_messages, and Telegram limits it per account.
# Reading many would use that up, so a user's account reads the history of the whole range instead, without the
# deleted ones. replies=0: replied-to messages are one more request.
async def read_messages(client: Client, chat_id: int, ids: list) -> list:
    if client.me.is_bot:
        return await client.get_messages(chat_id, ids, replies=0)
    history = client.get_chat_history(chat_id, offset_id=ids[-1] + 1, min_id=ids[0] - 1)
    return [message async for message in history][::-1]


async def get_file_ids(client: Client, chat_id: int, message_id: int) -> Optional[FileId]:
    try:
        try:
            message = await client.get_messages(chat_id, message_id, replies=0)
        except Exception:
            # The peer may not be cached yet on a fresh in-memory session:
            # import it via get_chat (marked -100 form for channels) and
            # retry once before giving up.
            marked = chat_id if str(chat_id).startswith("-") else int(f"-100{chat_id}")
            await client.get_chat(marked)
            message = await client.get_messages(marked, message_id, replies=0)
        if message.empty:
            raise FileNotFound("Message not found or empty")

        if media := is_media(message):
            file_id_obj = FileId.decode(media.file_id)
            file_unique_id = media.file_unique_id

            file_id_obj.file_name = getattr(media, 'file_name', '')
            file_id_obj.file_size = getattr(media, 'file_size', 0)
            file_id_obj.mime_type = getattr(media, 'mime_type', '')
            file_id_obj.unique_id = file_unique_id

            return file_id_obj
        else:
            raise FileNotFound("No supported media found in message")
    except Exception as e:
        LOGGER.error(f"Error getting file IDs: {e}")
        raise


def get_readable_file_size(size_in_bytes):
    size_in_bytes = int(size_in_bytes) if str(size_in_bytes).isdigit() else 0
    if not size_in_bytes:
        return '0B'

    index, SIZE_UNITS = 0, ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
    while size_in_bytes >= 1024 and index < len(SIZE_UNITS) - 1:
        size_in_bytes /= 1024
        index += 1

    return f'{size_in_bytes:.2f}{SIZE_UNITS[index]}' if index > 0 else f'{size_in_bytes:.0f}B'


def get_readable_time(seconds: int) -> str:
    count = 0
    readable_time = ""
    time_list = []
    time_suffix_list = ["s", "m", "h", " days"]

    while count < 4:
        count += 1
        if count < 3:
            remainder, result = divmod(seconds, 60)
        else:
            remainder, result = divmod(seconds, 24)

        if seconds == 0 and remainder == 0:
            break

        time_list.append(int(result))
        seconds = int(remainder)

    for x in range(len(time_list)):
        time_list[x] = str(time_list[x]) + time_suffix_list[x]

    if len(time_list) == 4:
        readable_time += time_list.pop() + ", "

    time_list.reverse()
    readable_time += ": ".join(time_list)

    return readable_time


async def restart_notification():
    chat_id, msg_id = 0, 0
    try:
        if await aiopath.exists(".restartmsg"):
            async with aiopen(".restartmsg", "r") as f:
                data = await f.readlines()
                chat_id, msg_id = map(int, data)

            try:
                await StreamBot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=(
                        f"... ♻️ Restart Successfully...! \n\n"
                        f"Date: {now.strftime('%d/%m/%y')}\n"
                        f"Time: {now.strftime('%I:%M:%S %p')}\n"
                        f"TimeZone: {timezone.zone}\n\n"
                        f"Version: {__version__}"
                    ),
                    parse_mode=enums.ParseMode.HTML
                )
            except Exception as e:
                LOGGER.error(f"Failed to edit restart message: {e}")

            await aioremove(".restartmsg")

    except Exception as e:
        LOGGER.error(f"Error in restart_notification: {e}")


VIDEO_EXTENSIONS = (
    '.mkv', '.mp4', '.avi', '.ts', '.m4v', '.mov', '.wmv', '.webm',
    '.flv', '.m2ts', '.mpg', '.mpeg', '.3gp', '.ogv', '.divx', '.vob',
)

def has_video_extension(filename: str) -> bool:
    if not filename:
        return False
    fn_lower = filename.lower()
    return any(fn_lower.endswith(ext) for ext in VIDEO_EXTENSIONS)


# Bot commands (stats, log and restart moved to the web app)
commands = [
    BotCommand("start", "Get the addon link for this library"),
    BotCommand("tidy", "Remove dead streams and empty entries"),
]


async def setup_bot_commands(bot: Client):
    try:
        current_commands = await bot.get_bot_commands()
        if current_commands:
            LOGGER.info(f"Found {len(current_commands)} existing commands. Deleting them...")
            await bot.set_bot_commands([])

        await bot.set_bot_commands(commands)
        LOGGER.info("Bot commands updated successfully.")
    except Exception as e:
        LOGGER.error(f"Error setting up bot commands: {e}")
