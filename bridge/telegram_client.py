"""
bridge/telegram_client.py

Telegram Bot API client. Drop-in replacement for whatsapp_client.py —
same send_message(text, to, media_path) interface used throughout the harness.

Requires:
  TELEGRAM_BOT_TOKEN      — from @BotFather
  TELEGRAM_ADMIN_CHAT_ID  — your numeric user ID (from @userinfobot)
"""

import logging
import os

from telegram import Bot
from telegram.error import TelegramError

logger = logging.getLogger(__name__)

_MAX_TEXT_LENGTH = 4096  # Telegram hard limit


def _split_message(text: str) -> list[str]:
    """Split long messages into chunks that fit Telegram's 4096-char limit."""
    if len(text) <= _MAX_TEXT_LENGTH:
        return [text]
    chunks = []
    while text:
        chunks.append(text[:_MAX_TEXT_LENGTH])
        text = text[_MAX_TEXT_LENGTH:]
    return chunks


class TelegramClient:
    def __init__(self):
        self.token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.admin_chat_id = int(os.environ["TELEGRAM_ADMIN_CHAT_ID"])
        self._bot = Bot(token=self.token)

    async def send_message(self, text: str, to: str | int = None, media_path: str = None):
        """
        Send a text or photo message.

        Args:
            text:       Message text (split automatically if >4096 chars)
            to:         Chat ID to send to. Defaults to TELEGRAM_ADMIN_CHAT_ID.
            media_path: If set, sends a photo with text as caption.
        """
        chat_id = int(to) if to else self.admin_chat_id

        try:
            if media_path:
                with open(media_path, "rb") as photo:
                    await self._bot.send_photo(
                        chat_id=chat_id,
                        photo=photo,
                        caption=text[:1024],  # Telegram caption limit
                    )
                logger.debug("Sent photo to chat_id=%s", chat_id)
            else:
                for chunk in _split_message(text):
                    await self._bot.send_message(chat_id=chat_id, text=chunk)
                logger.debug("Sent message to chat_id=%s", chat_id)

        except TelegramError as e:
            logger.error("Failed to send Telegram message to %s: %s", chat_id, e)
            raise
