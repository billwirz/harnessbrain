"""
bridge/schemas.py

Pydantic models for inbound messages. Parses Telegram Update objects.
"""

from pydantic import BaseModel


class InboundMessage(BaseModel):
    sender: str  # Telegram user ID as string, e.g. "123456789"
    text: str
    session_id: str  # e.g. "tg_123456789"
    media_url: str | None = None
    timestamp: float

    @classmethod
    def from_telegram_update(cls, update) -> "InboundMessage":
        """Parse a python-telegram-bot Update into an InboundMessage."""
        msg = update.message
        user_id = str(msg.from_user.id)
        return cls(
            sender=user_id,
            text=msg.text or "",
            session_id=f"tg_{msg.chat_id}",
            media_url=None,  # photo support is a future enhancement
            timestamp=float(msg.date.timestamp()),
        )
