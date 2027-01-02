import asyncio
import random
from collections import deque
from datetime import datetime

from playwright.async_api import Page

state = {
    "running": False,
    "logs": deque(maxlen=150),
}


def add_log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    state["logs"].append(line)


async def choose_language(page: Page, choice: str = "random") -> bool:
    """Switches language on Slingshot Lamp via the button#lang toggle."""
    want_tamil = choice == "தமிழ்" or (choice == "random" and random.choice([True, False]))
    target_label = "தமிழ்" if want_tamil else "English"
    try:
        lang_btn = page.locator("button#lang").first
        await lang_btn.wait_for(state="visible", timeout=5000)
        is_tamil_now = (await lang_btn.get_attribute("aria-pressed")) == "true"
        if want_tamil != is_tamil_now:
            await lang_btn.click()
            await asyncio.sleep(0.3)
        add_log(f"  [LANG] Selected '{target_label}' via button#lang")
        return True
    except Exception:
        return False


async def toggle_light(
    page: Page,
    clicks: int = 5,
    end_dt: datetime | None = None,
) -> int:
    """Clicks the light on/off switch (button#sw) `clicks` times."""
    done = 0
    sw = page.locator("button#sw").first
    await sw.wait_for(state="visible", timeout=10000)

    for i in range(1, clicks + 1):
        if not state["running"]:
            break
        if end_dt and datetime.now() >= end_dt:
            add_log("[SCHEDULE] End time reached. Stopping light toggles.")
            break

        await sw.click()
        done += 1
        add_log(f"  [LIGHT] Toggled switch ({i}/{clicks})")
        await asyncio.sleep(random.uniform(0.8, 1.6))

    return done

