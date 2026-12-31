import asyncio
import concurrent.futures
import random
import uuid
from collections import deque
from datetime import datetime, timedelta

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from playwright.async_api import Page, async_playwright
from pydantic import BaseModel

app = FastAPI(title="Guessme.co 24/7 Runner")

PROXY_API = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&proxy_format=protocolipport&format=text"
)

# ---------------- GLOBAL STATE ----------------
state = {
    "running": False,
    "task": None,
    "completed": 0,
    "failed": 0,
    "target_visits": 0,
    "current_status": "Idle",
    "logs": deque(maxlen=150),
}


def add_log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    state["logs"].append(line)


class JobConfig(BaseModel):
    target_url: str = "https://guessme.co/"
    target_visits: int = 0  # 0 = unlimited (use schedule duration)
    max_actions: int = 5  # number of interactions (carousel/video/scroll) per visit
    start_time: str = ""  # "HH:MM" (24-hour, optional)
    end_time: str = ""  # "HH:MM" (24-hour, optional)
    language_choice: str = "random"  # "random", "English", "தமிழ்"
    open_story_link: bool = True  # whether to click an "Open" story link at the end
    proxy_mode: str = "rainproxy"  # "rainproxy" or "free"
    proxy_host: str = "74.119.149.10"
    proxy_port: str = "50"
    proxy_user: str = ""
    proxy_pass: str = ""
    use_sticky_session: bool = False
    block_heavy_media: bool = False
    delay_between_visits: int = 3  # seconds


# ---------------- SCHEDULE HELPERS ----------------
def parse_schedule_window(start_str: str, end_str: str) -> tuple[datetime | None, datetime | None]:
    """Parses optional HH:MM start/end strings into concrete datetimes."""
    now = datetime.now()
    start_dt = None
    end_dt = None

    if start_str.strip():
        h, m = map(int, start_str.strip().split(":"))
        start_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)

    if end_str.strip():
        h, m = map(int, end_str.strip().split(":"))
        end_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)

    if start_dt and end_dt:
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        if end_dt <= now:
            start_dt += timedelta(days=1)
            end_dt += timedelta(days=1)
    elif end_dt and end_dt <= now:
        end_dt += timedelta(days=1)
    elif start_dt and start_dt <= now:
        start_dt = None

    return start_dt, end_dt


async def wait_until(target_dt: datetime) -> bool:
    """Sleeps until target_dt, returning False if stopped by user."""
    add_log(f"[SCHEDULE] Waiting until {target_dt.strftime('%Y-%m-%d %H:%M:%S')} to start...")
    while state["running"]:
        remaining = (target_dt - datetime.now()).total_seconds()
        if remaining <= 0:
            add_log("[SCHEDULE] Start time reached! Launching visits...")
            return True
        state["current_status"] = f"Scheduled: starts at {target_dt.strftime('%H:%M')}"
        await asyncio.sleep(min(remaining, 5))
    return False


# ---------------- PROXY HELPERS ----------------
def fetch_free_proxies() -> list[str]:
    resp = requests.get(PROXY_API, timeout=10)
    resp.raise_for_status()
    proxies = [
        line.strip()
        for line in resp.text.splitlines()
        if line.strip().startswith(("http://", "socks5://", "socks4://"))
    ]
    random.shuffle(proxies)
    return proxies


def test_https_proxy(proxy_url: str, target_url: str) -> str | None:
    try:
        r = requests.get(
            target_url,
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=5,
        )
        if r.status_code < 400:
            return proxy_url
    except Exception:
        pass
    return None


def find_working_proxies(proxies: list[str], target_url: str, needed: int = 10) -> list[str]:
    working: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
        futures = {
            pool.submit(test_https_proxy, proxy, target_url): proxy for proxy in proxies
        }
        for future in concurrent.futures.as_completed(futures):
            if not state["running"]:
                for pending in futures:
                    pending.cancel()
                break
            result = future.result()
            if result:
                add_log(f"  [VERIFIED] {result}")
                working.append(result)
                if len(working) >= needed:
                    for pending in futures:
                        pending.cancel()
                    break
    return working


def build_rainproxy_config(cfg: JobConfig) -> dict:
    username = cfg.proxy_user.strip()
    if cfg.use_sticky_session and username:
        session_id = uuid.uuid4().hex[:8]
        username = f"{username}-session-{session_id}"
    proxy_dict = {"server": f"http://{cfg.proxy_host.strip()}:{cfg.proxy_port.strip()}"}
    if username:
        proxy_dict["username"] = username
    if cfg.proxy_pass:
        proxy_dict["password"] = cfg.proxy_pass
    return proxy_dict


# ---------------- GUESSME.CO AUTOMATION ----------------
async def choose_language(page: Page, choice: str, timeout_ms: int = 5000) -> bool:
    """Selects English or தமிழ் on the guessme.co language dialog if it is open."""
    selected = choice if choice in ("English", "தமிழ்") else random.choice(["English", "தமிழ்"])
    try:
        lang_btn = page.locator(".language-dialog-actions button", has_text=selected).first
        await lang_btn.wait_for(state="visible", timeout=timeout_ms)
        await lang_btn.click()
        add_log(f"  [LANG] Selected '{selected}'")
        await asyncio.sleep(random.uniform(0.5, 1.0))
        return True
    except Exception:
        # Dialog not open or already dismissed — continue without getting stuck
        return False


# ---------------- INDIVIDUAL HUMAN-LIKE ACTIONS ----------------
async def scroll_like_human(page: Page) -> None:
    for _ in range(random.randint(2, 4)):
        await page.mouse.wheel(0, random.randint(250, 550))
        await asyncio.sleep(random.uniform(0.8, 1.8))


async def action_scroll(page: Page) -> bool:
    await scroll_like_human(page)
    add_log("  [ACTION] Scrolled page")
    return True


async def action_switch_language(page: Page) -> bool:
    btn = page.locator("button.language-toggle").first
    if await btn.count() > 0 and await btn.is_visible():
        await btn.click()
        add_log("  [ACTION] Switched header language (EN / தமிழ்)")
        return True
    return False


async def action_join_now(page: Page) -> bool:
    btn = page.locator("button.join-button").first
    if await btn.count() > 0 and await btn.is_visible():
        # Dismiss the confirm dialog so we don't leave the site, or accept & close tab
        page.once("dialog", lambda d: asyncio.create_task(d.dismiss()))
        await btn.click()
        add_log("  [ACTION] Clicked Join Now (WhatsApp)")
        return True
    return False


async def action_start_exploring(page: Page) -> bool:
    btn = page.locator("button.explore-button").first
    if await btn.count() > 0 and await btn.is_visible():
        await btn.click()
        add_log("  [ACTION] Clicked Start Exploring")
        return True
    return False


async def action_toggle_view_all(page: Page) -> bool:
    btn = page.locator("button.view-all").first
    if await btn.count() > 0 and await btn.is_visible():
        await btn.click()
        add_log("  [ACTION] Toggled View All / Show Less")
        return True
    return False


async def action_carousel_next(page: Page) -> bool:
    btn = page.locator('button[aria-label="Next stories"]').first
    if await btn.count() > 0 and await btn.is_visible():
        await btn.click()
        add_log("  [ACTION] Clicked Next stories")
        return True
    return False


async def action_carousel_prev(page: Page) -> bool:
    btn = page.locator('button[aria-label="Previous stories"]').first
    if await btn.count() > 0 and await btn.is_visible():
        await btn.click()
        add_log("  [ACTION] Clicked Previous stories")
        return True
    return False


async def action_preview_video(page: Page) -> bool:
    btns = page.locator("button.story-video")
    count = await btns.count()
    if count > 0:
        await btns.nth(random.randrange(count)).click()
        add_log("  [ACTION] Opened story preview video")
        await asyncio.sleep(random.uniform(2.0, 3.5))
        await page.keyboard.press("Escape")
        return True
    return False


async def action_share_story(page: Page) -> bool:
    btns = page.locator("button.story-share")
    count = await btns.count()
    if count > 0:
        await btns.nth(random.randrange(count)).click()
        add_log("  [ACTION] Clicked Share story")
        return True
    return False


async def action_open_story(page: Page) -> bool:
    links = page.locator("a.story-explore")
    count = await links.count()
    if count > 0:
        chosen = links.nth(random.randrange(count))
        label = (await chosen.get_attribute("aria-label")) or "story"
        async with page.context.expect_page(timeout=10000) as new_page_info:
            await chosen.click()
        new_page = await new_page_info.value
        await new_page.wait_for_load_state("domcontentloaded", timeout=15000)
        add_log(f"  [ACTION] Opened {label} -> {new_page.url}")

        # Choose language on the opened story site if present:
        # 1) One-step: click language button/element directly
        # 2) Two-step (like Book Cricket): click language option, then click confirm
        await asyncio.sleep(2.0)
        selected_pair = random.choice([("English", "EN"), ("தமிழ்", "TA")])
        lang_clicked = False
        for label_text in selected_pair:
            for strategy, loc in (
                (
                    "button/role/a/label",
                    new_page.locator(
                        f'button:has-text("{label_text}"), [role="button"]:has-text("{label_text}"), a:has-text("{label_text}"), label:has-text("{label_text}")'
                    ).first,
                ),
                ("exact-text", new_page.get_by_text(label_text, exact=True).first),
            ):
                try:
                    await loc.wait_for(state="visible", timeout=2500)
                    await loc.click()
                    add_log(f"  [STORY LANG] Selected '{label_text}' ({strategy}) on {new_page.url}")
                    lang_clicked = True
                    break
                except Exception:
                    continue
            if lang_clicked:
                break

        if not lang_clicked:
            add_log(f"  [STORY LANG] No language gate detected on {new_page.url}")
        else:
            await asyncio.sleep(0.5)
            for confirm_sel in ("button.btn-ball", 'button:has-text("Confirm")', 'button:has-text("Continue")'):
                try:
                    confirm_btn = new_page.locator(confirm_sel).first
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        await confirm_btn.click()
                        add_log(f"  [STORY LANG] Confirmed via {confirm_sel}")
                        break
                except Exception:
                    continue

        # Stay on the opened story site for 60s (checking stop flag each second)
        add_log("  [STORY] Staying on story site for 60s...")
        for _ in range(60):
            if not state["running"]:
                break
            await asyncio.sleep(1)

        await new_page.close()
        add_log(f"  [STORY] Closed {label}")
        return True
    return False


async def action_visit_privacy_policy(page: Page) -> bool:
    link = page.locator('a[href="/privacy-policy"]').first
    if await link.count() > 0:
        await link.scroll_into_view_if_needed()
        await link.click()
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
        add_log("  [ACTION] Visited Privacy Policy")
        await asyncio.sleep(random.uniform(1.5, 2.5))
        await page.go_back(wait_until="domcontentloaded")
        return True
    return False


async def action_visit_terms_of_use(page: Page) -> bool:
    link = page.locator('a[href="/terms-of-use"]').first
    if await link.count() > 0:
        await link.scroll_into_view_if_needed()
        await link.click()
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
        add_log("  [ACTION] Visited Terms of Use")
        await asyncio.sleep(random.uniform(1.5, 2.5))
        await page.go_back(wait_until="domcontentloaded")
        return True
    return False


async def action_visit_dtacticsit(page: Page) -> bool:
    link = page.locator("a.footer-credit").first
    if await link.count() > 0:
        await link.scroll_into_view_if_needed()
        async with page.context.expect_page(timeout=10000) as new_page_info:
            await link.click()
        new_page = await new_page_info.value
        await new_page.wait_for_load_state("domcontentloaded", timeout=15000)
        add_log(f"  [ACTION] Visited D'TacticsIT -> {new_page.url}")
        await asyncio.sleep(random.uniform(1.5, 3.0))
        await new_page.close()
        return True
    return False


async def interact_with_guessme(
    page: Page, max_actions: int, open_story_link: bool, end_dt: datetime | None = None
) -> int:
    """Shuffles all individual actions and executes up to max_actions like a human."""
    action_pool = [
        action_scroll,
        action_switch_language,
        action_join_now,
        action_start_exploring,
        action_toggle_view_all,
        action_carousel_next,
        action_carousel_prev,
        action_preview_video,
        action_visit_privacy_policy,
        action_visit_terms_of_use,
    ]

    random.shuffle(action_pool)
    actions_done = 0

    for action_fn in action_pool:
        if actions_done >= max_actions:
            break
        if not state["running"] or (end_dt and datetime.now() >= end_dt):
            break
        try:
            # If the language dialog accidentally opened, dismiss it first
            if await page.locator(".language-dialog-actions button").first.is_visible():
                await choose_language(page, "random", timeout_ms=2000)
            if await action_fn(page):
                actions_done += 1
        except Exception as e:
            add_log(f"  [WARN] {action_fn.__name__} skipped -> {str(e).splitlines()[0]}")
        await asyncio.sleep(random.uniform(0.8, 1.8))

    # Always open one of the stories sites on every run
    if open_story_link and state["running"] and not (end_dt and datetime.now() >= end_dt):
        try:
            if await action_open_story(page):
                actions_done += 1
        except Exception as e:
            add_log(f"  [WARN] action_open_story skipped -> {str(e).splitlines()[0]}")

    return actions_done


async def simulate_visitor(
    p, proxy_config: dict, cfg: JobConfig, visit_num: int, end_dt: datetime | None = None
) -> bool:
    browser = await p.chromium.launch(headless=False, proxy=proxy_config)
    try:
        context = await browser.new_context(
            viewport={"width": random.choice([1280, 1366, 1440]), "height": random.choice([720, 800, 900])},
            locale="en-US",
        )
        page = await context.new_page()

        if cfg.block_heavy_media:
            await page.route(
                "**/*.{png,jpg,jpeg,gif,webp,mp4,webm,woff,woff2}",
                lambda route: route.abort(),
            )

        proxy_label = proxy_config["server"] if proxy_config else "direct (no proxy)"
        add_log(f"[VISIT #{visit_num}] Opening {cfg.target_url} via {proxy_label}")
        await page.goto(cfg.target_url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(random.uniform(1.0, 2.0))

        await choose_language(page, cfg.language_choice)
        actions = await interact_with_guessme(
            page,
            max_actions=cfg.max_actions,
            open_story_link=cfg.open_story_link,
            end_dt=end_dt,
        )
        add_log(f"[VISIT #{visit_num}] Completed ({actions} interactions)")
        return True
    except Exception as e:
        add_log(f"[ERROR] Visit #{visit_num} failed -> {str(e).splitlines()[0]}")
        return False
    finally:
        await browser.close()


# ---------------- BACKGROUND RUNNER ----------------
async def run_job(cfg: JobConfig):
    state["running"] = True
    state["completed"] = 0
    state["failed"] = 0
    state["target_visits"] = cfg.target_visits
    state["current_status"] = "Starting..."

    start_dt, end_dt = parse_schedule_window(cfg.start_time, cfg.end_time)

    if start_dt:
        ok = await wait_until(start_dt)
        if not ok:
            state["current_status"] = "Stopped"
            state["running"] = False
            return

    if end_dt:
        add_log(f"[SCHEDULE] Will stop automatically at {end_dt.strftime('%Y-%m-%d %H:%M:%S')}")

    free_proxies: list[str] = []
    if cfg.proxy_mode == "free":
        state["current_status"] = "Fetching & verifying free proxies..."
        add_log("[PROXY] Fetching free proxies from ProxyScrape...")
        try:
            raw = fetch_free_proxies()
            add_log(f"[PROXY] Testing {len(raw)} proxies against {cfg.target_url}...")
            free_proxies = await asyncio.to_thread(find_working_proxies, raw, cfg.target_url, 15)
        except Exception as e:
            add_log(f"[ERROR] Failed to fetch free proxies: {e}")

        if not free_proxies:
            add_log("[ABORT] No working free proxies found.")
            state["current_status"] = "Failed (No Proxies)"
            state["running"] = False
            return

    state["current_status"] = "Running"
    visit_num = 0
    proxy_idx = 0

    async with async_playwright() as p:
        while state["running"]:
            if cfg.target_visits > 0 and state["completed"] >= cfg.target_visits:
                add_log(f"[DONE] Reached target of {cfg.target_visits} visits.")
                break

            if end_dt and datetime.now() >= end_dt:
                add_log("[SCHEDULE] End time reached. Stopping runner.")
                break

            visit_num += 1
            if cfg.proxy_mode == "rainproxy":
                proxy_config = build_rainproxy_config(cfg)
            else:
                proxy_url = free_proxies[proxy_idx % len(free_proxies)]
                proxy_idx += 1
                proxy_config = {"server": proxy_url}

            ok = await simulate_visitor(p, proxy_config, cfg, visit_num, end_dt=end_dt)
            if ok:
                state["completed"] += 1
            else:
                state["failed"] += 1

            if not state["running"]:
                break
            if cfg.target_visits > 0 and state["completed"] >= cfg.target_visits:
                add_log(f"[DONE] Reached target of {cfg.target_visits} visits.")
                break
            if end_dt and datetime.now() >= end_dt:
                add_log("[SCHEDULE] End time reached. Stopping runner.")
                break

            await asyncio.sleep(max(1, cfg.delay_between_visits))

    state["running"] = False
    state["current_status"] = "Idle"
    add_log(f"[SUMMARY] Finished. Completed: {state['completed']}, Failed: {state['failed']}")


