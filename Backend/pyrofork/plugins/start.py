from pyrogram import Client, enums, filters
from pyrogram.types import Message

from Backend.helper.personal import addon_url, is_owner
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER


# /start: the owner gets the add-on link. Anybody else is ignored, because there
# is one user on this server and no way to share it.
@Client.on_message(filters.command('start') & filters.private, group=10)
async def send_start_message(client: Client, message: Message):
    try:
        user_id = (message.from_user.id if message.from_user else None) or (message.sender_chat.id if message.sender_chat else None) or message.chat.id
        if not is_owner(user_id):
            return

        link = addon_url(SettingsManager.current().base_url)
        await message.reply_text(
            '🎉 <b>Welcome to your Telegram Stremio library!</b>\n\n'
            'This is your own server: this link is the library.\n\n'
            '🎬 <b>Stremio Addon - Install Link:</b>\n'
            f'<code>{link}</code>\n\n'
            'Tap the link above -> <b>Install</b> in Stremio or Nuvio to start watching.',
            quote=True,
            parse_mode=enums.ParseMode.HTML
        )
    except Exception as e:
        LOGGER.error(f"Error in /start handler: {e}")
