"""
tools/screenshot_tools.py

Playwright-based full-page screenshot capture.
Returns the file path of the saved PNG for the agent to attach to WhatsApp.
"""

import logging
import os
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).parent.parent
SCREENSHOT_DIR = Path(os.environ.get("SCREENSHOT_DIR", str(_REPO_ROOT / "runtime" / "screenshots")))


async def take_screenshot(url: str, output_path: str = None) -> dict:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {
            "error": (
                "playwright is not installed. "
                "Run: pip install playwright && playwright install chromium"
            )
        }

    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

    # Always save to SCREENSHOT_DIR regardless of what path the agent suggests.
    # Screenshots must survive workspace teardown, so they live outside the workspace.
    if output_path:
        # Accept just the filename hint (ignore any directory component the agent supplied)
        filename = Path(output_path).name
        if not filename.endswith(".png"):
            filename += ".png"
        output_path = str(SCREENSHOT_DIR / filename)
    else:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        output_path = str(SCREENSHOT_DIR / f"screenshot_{ts}.png")

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            await page.goto(url, wait_until="networkidle", timeout=30000)
            await page.screenshot(path=output_path, full_page=True)
            await browser.close()
        logger.info("Screenshot saved: %s", output_path)
        return {"path": output_path, "url": url, "status": "ok"}
    except Exception as e:
        return {"error": str(e), "url": url}
