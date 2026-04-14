"""
bridge/bot.py

Telegram polling entry point. Replaces bridge/webhook.py for Phase 1.

No public URL or port forwarding needed — the bot polls Telegram's
servers for new messages every few seconds.

Phase 2+ note: if you deploy to AWS Lambda, replace this with a
webhook handler that parses telegram.Update from the POST body.
"""

import asyncio
import logging
import os

from telegram import Update
from telegram.ext import Application, MessageHandler, filters

from bridge.schemas import InboundMessage

logger = logging.getLogger(__name__)


class TelegramBot:
    def __init__(self, router, admin_chat_id: int = None):
        self.router = router
        self.token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.admin_chat_id = admin_chat_id or int(os.environ.get("TELEGRAM_ADMIN_CHAT_ID", 0))

    async def start(self):
        """Build the Application and start long-polling. Blocks until stopped."""
        app = Application.builder().token(self.token).build()

        # Handle all text messages
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text))

        # Handle /start command with a friendly greeting
        from telegram.ext import CommandHandler

        app.add_handler(CommandHandler("start", self._handle_start))

        logger.info("Telegram bot starting (polling)…")
        async with app:
            await app.start()
            await app.updater.start_polling(allowed_updates=["message"])
            logger.info("Telegram bot running — press Ctrl+C to stop.")
            if self.admin_chat_id:
                try:
                    await app.bot.send_message(
                        chat_id=self.admin_chat_id,
                        text="Orchestrator online. Send me a task in plain English.",
                    )
                except Exception as e:
                    logger.warning("Could not send startup message: %s", e)
            try:
                await asyncio.Event().wait()  # block until cancelled
            except asyncio.CancelledError:
                logger.info("Telegram bot shutting down…")
            finally:
                await app.updater.stop()
                await app.stop()

    async def _handle_start(self, update: Update, context):
        try:
            from config.models_loader import get_active_profile

            profile = get_active_profile()
        except Exception:
            profile = "unknown"

        await update.message.reply_text(
            "Hey! I'm your agent coding assistant — a multi-agent pyramid that plans, codes, tests, and reviews.\n\n"
            "Your preferences are stored in bridge/user_prefs.py → runtime/user_prefs.json:\n"
            "  Workspace : not set yet\n"
            "  Mode      : conversational\n"
            f"  Tier      : {profile}  (switch with MODEL_PROFILE env var)\n\n"
            "Raw commands:\n"
            "  APPROVE <token>      confirm a gated action\n"
            "  DENY <token>         reject a gated action\n"
            "  CANCEL               stop the running task\n"
            "  continue             resume an interrupted session\n"
            "  /review              trigger the review agent on the current diff\n"
            "  /note <text>         add a standing instruction to every agent prompt\n"
            "  raw mode             switch to unfiltered technical output\n"
            "  conversational mode  switch back\n\n"
            "Conversational shortcuts (no token needed):\n"
            "  ok / sure / go for it / yep / approve   → approve a pending action\n"
            "  no / nope / deny / don't do it           → deny a pending action\n\n"
            "Just tell me what you want to build or fix and I'll get started."
        )

    async def _handle_text(self, update: Update, context):
        if update.message is None:
            return
        msg = InboundMessage.from_telegram_update(update)
        logger.info("Inbound from chat_id=%s: %s", msg.session_id, msg.text[:80])
        await self.router.handle_message(msg)
