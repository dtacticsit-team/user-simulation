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

app = FastAPI(title="Book Cricket 24/7 Runner")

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
    target_url: str = "https://bookcricket.guessme.co/"
    target_visits: int = 0  # 0 = unlimited (use schedule duration)
    max_turns: int = 0  # 0 = unlimited (play until Out)
    start_time: str = ""  # "HH:MM" (24-hour, optional)
    end_time: str = ""  # "HH:MM" (24-hour, optional)
    language_choice: str = "random"  # "random", "English", "தமிழ்"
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
        # Handle overnight window (e.g., 22:00 -> 06:00)
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        # If the entire window already passed today, schedule for tomorrow
        if end_dt <= now:
            start_dt += timedelta(days=1)
            end_dt += timedelta(days=1)
    elif end_dt and end_dt <= now:
        # Only end_time set and it already passed today -> tomorrow
        end_dt += timedelta(days=1)
    elif start_dt and start_dt <= now:
        # Start time already passed today with no end time -> start immediately
        start_dt = None

    return start_dt, end_dt


async def wait_until(target_dt: datetime) -> bool:
    """Sleeps until target_dt, returning False if stopped by user."""
    add_log(f"[SCHEDULE] Waiting until {target_dt.strftime('%Y-%m-%d %H:%M:%S')} to start...")
    while state["running"]:
        remaining = (target_dt - datetime.now()).total_seconds()
        if remaining <= 0:
            add_log("[SCHEDULE] Start time reached! Launching games...")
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
    if cfg.use_sticky_session:
        session_id = uuid.uuid4().hex[:10]
        username = f"{username}-session-{session_id}-sessTime-10"
    return {
        "server": f"http://{cfg.proxy_host.strip()}:{cfg.proxy_port.strip()}",
        "username": username,
        "password": cfg.proxy_pass.strip(),
    }


# ---------------- GAME FLOW ----------------
async def choose_language(page: Page, choice: str) -> None:
    """Selects English or Tamil on the language gate and confirms."""
    if choice == "random":
        choice = random.choice(["English", "தமிழ்"])

    try:
        option_btn = page.locator("button.gate-option", has_text=choice).first
        await option_btn.wait_for(state="visible", timeout=10000)
        await option_btn.click()
        await asyncio.sleep(random.uniform(0.5, 1.2))

        confirm_btn = page.locator("button.btn-ball").first
        await confirm_btn.wait_for(state="visible", timeout=5000)
        await confirm_btn.click()
        add_log(f"  [LANG] Selected '{choice}'")
        await asyncio.sleep(random.uniform(0.8, 1.5))
    except Exception as e:
        add_log(f"  [LANG] Language gate skipped or failed -> {str(e).splitlines()[0]}")


async def start_game(page: Page) -> bool:
    """Clicks 'Start Playing' (the main btn-ball on the intro screen)."""
    try:
        start_btn = page.locator("button.btn-ball").first
        await start_btn.wait_for(state="visible", timeout=10000)
        await start_btn.click()
        add_log("  [GAME] Started Book Cricket")
        await asyncio.sleep(random.uniform(0.8, 1.5))
        return True
    except Exception as e:
        add_log(f"  [WARN] Could not start game -> {str(e).splitlines()[0]}")
        return False


async def play_until_out(
    page: Page,
    max_turns: int | None = None,
    end_dt: datetime | None = None,
) -> int:
    """Clicks 'Open Book' repeatedly until Out, max_turns, or schedule end_dt."""
    turns = 0
    stop_keywords = (
        "share", "download", "play again", "restart", "result", "scorecard",
        "பகிர்", "மீண்டும்", "பதிவிறக்க",
    )
    end_keywords = (
        "out!", "final score", "game over", "innings over",
        "அவுட்", "இறுதி ஸ்கோர்",
    )

    while state["running"] and (not max_turns or turns < max_turns):
        if end_dt and datetime.now() >= end_dt:
            add_log("[SCHEDULE] End time reached mid-game. Stopping.")
            break

        body_lower = (await page.inner_text("body")).lower()
        if any(word in body_lower for word in end_keywords):
            break

        action_btn = page.locator("button.btn-ball").first
        if await action_btn.count() == 0 or not await action_btn.is_visible():
            break

        btn_text = (await action_btn.inner_text()).strip().lower()
        if any(word in btn_text for word in stop_keywords):
            break

        turns += 1
        await action_btn.click()
        await asyncio.sleep(random.uniform(0.9, 1.6))

        body_after = (await page.inner_text("body")).lower()
        if any(word in body_after for word in end_keywords):
            break

    body_text = await page.inner_text("body")
    summary_line = next(
        (
            line.strip()
            for line in body_text.splitlines()
            if any(word in line.lower() for word in end_keywords)
        ),
        "Game finished",
    )
    add_log(f"  [OUT] Played {turns} balls -> {summary_line}")
    return turns


async def simulate_player(
    browser,
    cfg: JobConfig,
    visit_num: int,
    proxy_cfg: dict | None,
    label: str,
    end_dt: datetime | None,
) -> bool:
    context = await browser.new_context(
        viewport={"width": 1280, "height": 800},
        accept_downloads=False,
        proxy=proxy_cfg,
    )
    page = await context.new_page()
    page.set_default_timeout(15000)

    if cfg.block_heavy_media:
        await page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )

    try:
        total_label = str(cfg.target_visits) if cfg.target_visits > 0 else "∞"
        add_log(f"[Player {visit_num}/{total_label}] Opening {cfg.target_url} via {label}")
        resp = await page.goto(cfg.target_url, timeout=25000, wait_until="domcontentloaded")
        if resp and resp.status >= 400:
            add_log(f"  [SKIP {resp.status}] {cfg.target_url}")
            return False

        await choose_language(page, cfg.language_choice)

        if not await start_game(page):
            return False

        await play_until_out(page, max_turns=cfg.max_turns or None, end_dt=end_dt)
        add_log(f"[OK] Player {visit_num} finished game session.")
        return True
    except Exception as e:
        add_log(f"[FAIL] Player {visit_num} -> {str(e).splitlines()[0]}")
        return False
    finally:
        await context.close()


async def run_job(cfg: JobConfig):
    state["running"] = True
    state["completed"] = 0
    state["failed"] = 0
    state["target_visits"] = cfg.target_visits

    start_dt, end_dt = parse_schedule_window(cfg.start_time, cfg.end_time)
    unlimited_games = cfg.target_visits == 0

    mode_desc = f"{cfg.target_visits} games" if not unlimited_games else "Unlimited games"
    sched_desc = ""
    if start_dt:
        sched_desc += f" | Start: {start_dt.strftime('%Y-%m-%d %H:%M')}"
    if end_dt:
        sched_desc += f" | End: {end_dt.strftime('%Y-%m-%d %H:%M')}"
    add_log(f"Job started ({cfg.proxy_mode.upper()} mode): {mode_desc}{sched_desc}")

    # Wait for scheduled start time if set in the future
    if start_dt and start_dt > datetime.now():
        ok_to_start = await wait_until(start_dt)
        if not ok_to_start:
            state["running"] = False
            state["current_status"] = "Stopped"
            add_log("Scheduled job cancelled before start time.")
            return

    free_pool: list[str] = []
    try:
        if cfg.proxy_mode == "free":
            state["current_status"] = "Fetching free proxies..."
            add_log("Fetching free proxies from ProxyScrape API...")
            raw_proxies = await asyncio.to_thread(fetch_free_proxies)
            if not raw_proxies:
                add_log("[ERROR] No proxies returned from ProxyScrape API.")
                return
            add_log(f"Loaded {len(raw_proxies)} proxies. Testing HTTPS connectivity...")
            state["current_status"] = "Testing free proxies..."
            needed = (cfg.target_visits + 10) if not unlimited_games else 25
            free_pool = await asyncio.to_thread(find_working_proxies, raw_proxies, cfg.target_url, needed)
            if not free_pool:
                add_log("[ERROR] No working free proxies found right now.")
                return
            add_log(f"Found {len(free_pool)} verified free proxies.")

        state["current_status"] = "Starting Chromium..."
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            try:
                proxy_idx = 0
                while state["running"]:
                    if not unlimited_games and state["completed"] >= cfg.target_visits:
                        break
                    if end_dt and datetime.now() >= end_dt:
                        add_log("[SCHEDULE] End time reached. Finishing job.")
                        break

                    attempt_num = state["completed"] + 1
                    total_label = str(cfg.target_visits) if not unlimited_games else "∞"
                    state["current_status"] = f"Playing game {attempt_num}/{total_label}"

                    if cfg.proxy_mode == "free":
                        if not free_pool:
                            add_log("[ERROR] Free proxy pool exhausted.")
                            break
                        proxy_url = free_pool[proxy_idx % len(free_pool)]
                        proxy_idx += 1
                        ok = await simulate_player(
                            browser, cfg, attempt_num, {"server": proxy_url}, proxy_url, end_dt
                        )
                    else:
                        proxy_cfg = build_rainproxy_config(cfg)
                        ok = await simulate_player(
                            browser,
                            cfg,
                            attempt_num,
                            proxy_cfg,
                            f"{cfg.proxy_host}:{cfg.proxy_port}",
                            end_dt,
                        )

                    if ok:
                        state["completed"] += 1
                    else:
                        state["failed"] += 1

                    # Sleep between visits unless done or end time reached
                    if state["running"]:
                        if not unlimited_games and state["completed"] >= cfg.target_visits:
                            break
                        if end_dt and datetime.now() >= end_dt:
                            break
                        await asyncio.sleep(cfg.delay_between_visits)
            finally:
                await browser.close()
    except Exception as e:
        add_log(f"[FATAL] {e}")
    finally:
        state["running"] = False
        if end_dt and datetime.now() >= end_dt:
            state["current_status"] = "Finished (Schedule ended)"
        elif not unlimited_games and state["completed"] >= cfg.target_visits:
            state["current_status"] = "Finished"
        else:
            state["current_status"] = "Stopped"
        add_log(f"Job ended. Completed: {state['completed']}, Failed: {state['failed']}")


