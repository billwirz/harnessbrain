"""
bridge/mock_telegram.py

Drop-in replacements for TelegramClient and TelegramBot that work without
any Telegram credentials. Used for local debugging and automated tests.

Activation:
  BRIDGE_MODE=console python3 orchestrator/main.py serve
  python3 orchestrator/main.py serve --mock

In automated tests, instantiate MockTelegramClient directly and inspect
.sent_messages after the fact.
"""

import asyncio
import logging
import time

from bridge.schemas import InboundMessage

logger = logging.getLogger(__name__)

MOCK_SENDER = "console_user"
MOCK_SESSION = "console_session"


class MockTelegramClient:
    """
    Drop-in for TelegramClient. Requires no environment variables.

    Outbound messages are printed to stdout and recorded in .sent_messages
    so tests can assert on them.

    Interface is identical to TelegramClient:
      await client.send_message(text, to=None, media_path=None)
    """

    def __init__(self):
        self.sent_messages: list[dict] = []

    async def send_message(self, text: str, to=None, media_path: str = None):
        entry = {"text": text, "to": to, "media_path": media_path}
        self.sent_messages.append(entry)

        prefix = "[BOT→USER]"
        if media_path:
            print(f"\n{prefix} [photo: {media_path}]")
            print(f"{prefix} {text[:200]}")
        else:
            # Print each line so long messages are readable
            print(f"\n{prefix} {text}")


class ConsoleTelegramBot:
    """
    Drop-in for TelegramBot. Reads messages from stdin instead of Telegram.

    How the approval flow works in console mode:
      1. An agent triggers an approval gate.
      2. The gate calls client.send_message() which prints the APPROVE/DENY
         prompt to stdout via MockTelegramClient.
      3. The user types "APPROVE XXXXXXXX" at the >> prompt.
      4. ConsoleTelegramBot routes that line through router.handle_message().
      5. router.py already matches APPROVAL_PATTERN and calls
         gate.resolve_approval() — no special handling needed here.

    Interface is identical to TelegramBot:
      await bot.start()   ← blocks until Ctrl-C or EOF
    """

    def __init__(self, router):
        self.router = router

    async def start(self):
        print("=" * 60)
        print("Console bridge active — no Telegram credentials needed.")
        print("Type a task and press Enter. Ctrl-C or Ctrl-D to quit.")
        print("To respond to approval gates: APPROVE <TOKEN> or DENY <TOKEN>")
        print("=" * 60)

        loop = asyncio.get_running_loop()

        while True:
            try:
                line = await loop.run_in_executor(None, self._prompt)
            except (EOFError, KeyboardInterrupt):
                print("\nConsole bridge shutting down.")
                break

            text = line.strip()
            if not text:
                continue

            msg = InboundMessage(
                sender=MOCK_SENDER,
                text=text,
                session_id=MOCK_SESSION,
                timestamp=time.time(),
            )
            logger.info("Console inbound: %s", text[:80])
            await self.router.handle_message(msg)

    @staticmethod
    def _prompt() -> str:
        return input(">> ")
