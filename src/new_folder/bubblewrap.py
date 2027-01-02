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


async def choose_language(page: Page, choice: str = "random", timeout_ms: int = 2000) -> bool:
    """Selects English or தமிழ் on the BubbleRap language gate if it is open."""
    selected = choice if choice in ("English", "தமிழ்") else random.choice(["English", "தமிழ்"])
    try:
        lang_btn = page.get_by_role("button", name=selected, exact=True).first
        await lang_btn.wait_for(state="visible", timeout=timeout_ms)
        await lang_btn.click()
        add_log(f"  [LANG] Selected '{selected}'")
        return True
    except Exception:
        return False


async def pop_bubbles_for_duration(
    page: Page,
    duration_seconds: int | None = None,
    end_dt: datetime | None = None,
) -> int:
    """Randomly pops bubbles on the BubbleRap board for 10s-50s (or duration_seconds)."""
    if duration_seconds is None:
        duration_seconds = random.randint(10, 50)
    pops = 0
    start_ts = asyncio.get_event_loop().time()
    add_log(f"  [BUBBLEWRAP] Popping bubbles randomly for {duration_seconds}s...")

    # Locate the main game area for coordinate fallback if bubbles are canvas/div-based
    viewport = page.viewport_size or {"width": 1280, "height": 800}

    while state["running"]:
        elapsed = asyncio.get_event_loop().time() - start_ts
        if elapsed >= duration_seconds:
            break
        if end_dt and datetime.now() >= end_dt:
            add_log("[SCHEDULE] End time reached. Stopping bubble popping.")
            break

        try:
            # Try clicking an unpopped bubble element if rendered as DOM elements
            bubbles = page.locator('[data-popped="false"], button.bubble:not([disabled])')
            count = await bubbles.count()
            if count > 0:
                await bubbles.nth(random.randrange(count)).click(timeout=1500)
            else:
                # Fallback: click random positions within the central bubble field
                x = random.randint(int(viewport["width"] * 0.25), int(viewport["width"] * 0.75))
                y = random.randint(int(viewport["height"] * 0.25), int(viewport["height"] * 0.80))
                await page.mouse.click(x, y)
            pops += 1
        except Exception:
            pass

        await asyncio.sleep(random.uniform(0.15, 0.45))

    add_log(f"  [BUBBLEWRAP] Finished popping ({pops} clicks in {duration_seconds}s)")
    return pops

