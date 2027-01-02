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

import bookcricket
import bubblewrap
import guessme
import light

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

        if "bookcricket" in cfg.target_url:
            bookcricket.state["running"] = state["running"]
            await bookcricket.choose_language(page, cfg.language_choice)

            if not await bookcricket.start_game(page):
                return False

            await bookcricket.play_until_out(page, max_turns=cfg.max_turns or None, end_dt=end_dt)
            add_log(f"[OK] Player {visit_num} finished game session.")
        elif "bubblewrap" in cfg.target_url:
            bubblewrap.state["running"] = state["running"]
            await bubblewrap.choose_language(page, cfg.language_choice)
            pops = await bubblewrap.pop_bubbles_for_duration(page, end_dt=end_dt)
            add_log(f"[OK] Player {visit_num} finished bubblewrap session ({pops} pops).")
        elif "light" in cfg.target_url:
            light.state["running"] = state["running"]
            await light.choose_language(page, cfg.language_choice)
            toggles = await light.toggle_light(page, clicks=5, end_dt=end_dt)
            add_log(f"[OK] Player {visit_num} finished light session ({toggles} toggles).")
        else:
            guessme.state["running"] = state["running"]
            await guessme.choose_language(page, cfg.language_choice)
            actions = await guessme.interact_with_guessme(
                page,
                max_actions=cfg.max_turns or 5,
                open_story_link=True,
                end_dt=end_dt,
            )
            add_log(f"[OK] Player {visit_num} finished guessme.co session ({actions} actions).")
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


# ---------------- API ENDPOINTS ----------------
@app.post("/api/start")
async def start_job(cfg: JobConfig):
    if state["running"]:
        return {"ok": False, "message": "A job is already running."}
    if cfg.target_visits == 0 and not cfg.end_time.strip():
        return {
            "ok": False,
            "message": "Set an End Time when Target Games is 0 (duration mode).",
        }
    state["logs"].clear()
    state["task"] = asyncio.create_task(run_job(cfg))
    return {"ok": True, "message": "Started."}


@app.post("/api/stop")
async def stop_job():
    state["running"] = False
    state["current_status"] = "Stopping..."
    add_log("Stop requested...")
    return {"ok": True, "message": "Stopping."}


@app.get("/api/status")
async def get_status():
    return {
        "running": state["running"],
        "completed": state["completed"],
        "failed": state["failed"],
        "target_visits": state["target_visits"],
        "current_status": state["current_status"],
        "logs": list(state["logs"]),
    }


# ---------------- DASHBOARD UI ----------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>User Simulation</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    /* Ensures native time-picker clock icon matches the active theme */
    html { color-scheme: light; }
    html.dark { color-scheme: dark; }
  </style>
</head>
<body class="bg-slate-50 text-slate-900 min-h-screen p-6 font-sans transition-colors duration-200 dark:bg-slate-950 dark:text-slate-100">
  <div class="max-w-5xl mx-auto space-y-6">
    <!-- Header -->
    <div class="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 pb-4">
      <div>
        <h1 class="text-2xl font-bold text-slate-900 dark:text-white">Book Cricket 24/7 Runner</h1>
        <p class="text-sm text-slate-500 dark:text-slate-400">Local & Contabo Control Panel • ProxyScrape / Rainproxy</p>
      </div>
      <div class="flex items-center gap-3">
        <button id="themeToggle" type="button"
          class="px-3 py-1 rounded-full text-xs font-medium bg-white border border-slate-300 text-slate-700 hover:bg-slate-100 dark:bg-slate-800 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-700 transition">
          Dark Mode
        </button>
        <span id="statusBadge" class="px-3 py-1 rounded-full text-xs font-semibold bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300">
          Idle
        </span>
      </div>
    </div>

    <!-- Stats Row -->
    <div class="grid grid-cols-1 sm:grid-cols-3 gap-4">
      <div class="bg-white border border-slate-200 shadow-sm dark:bg-slate-900 dark:border-slate-800 rounded-xl p-4">
        <div class="text-xs uppercase text-slate-500 dark:text-slate-400">Completed Games</div>
        <div class="text-3xl font-bold text-emerald-600 dark:text-emerald-400 mt-1">
          <span id="completedCount">0</span> <span class="text-lg text-slate-400 dark:text-slate-500">/ <span id="targetCount">∞</span></span>
        </div>
      </div>
      <div class="bg-white border border-slate-200 shadow-sm dark:bg-slate-900 dark:border-slate-800 rounded-xl p-4">
        <div class="text-xs uppercase text-slate-500 dark:text-slate-400">Failed / Skipped</div>
        <div id="failedCount" class="text-3xl font-bold text-rose-600 dark:text-rose-400 mt-1">0</div>
      </div>
      <div class="bg-white border border-slate-200 shadow-sm dark:bg-slate-900 dark:border-slate-800 rounded-xl p-4">
        <div class="text-xs uppercase text-slate-500 dark:text-slate-400">Current Activity</div>
        <div id="currentStatus" class="text-base font-medium text-sky-600 dark:text-sky-400 mt-2 truncate">Idle</div>
      </div>
    </div>

    <!-- Config Form + Logs -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
      <form id="configForm" class="bg-white border border-slate-200 shadow-sm dark:bg-slate-900 dark:border-slate-800 rounded-xl p-5 space-y-4">
        <h2 class="text-lg font-semibold text-slate-900 dark:text-white">Game Settings</h2>

        <div>
          <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Target URL</label>
          <select id="target_url"
            class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm focus:outline-none focus:border-sky-500">
            <option value="https://bookcricket.guessme.co/">https://bookcricket.guessme.co/</option>
            <option value="https://guessme.co/">https://guessme.co/</option>
            <option value="https://bubblewrap.guessme.co/">https://bubblewrap.guessme.co/</option>
            <option value="https://light.guessme.co/">https://light.guessme.co/</option>
          </select>
        </div>

        <div class="grid grid-cols-3 gap-3">
          <div>
            <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Target Games (0 = Sched)</label>
            <input id="target_visits" type="number" min="0" value="0"
              class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
          </div>
          <div>
            <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Max Balls (0 = Out)</label>
            <input id="max_turns" type="number" min="0" value="0" placeholder="0 (until Out)"
              class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
          </div>
          <div>
            <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Delay (sec)</label>
            <input id="delay_between_visits" type="number" min="0" value="3" required
              class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
          </div>
        </div>

        <!-- Scheduler -->
        <div class="grid grid-cols-2 gap-3 border-t border-slate-200 dark:border-slate-800 pt-3">
          <div>
            <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Start Time (optional)</label>
            <input id="start_time" type="time"
              class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
          </div>
          <div>
            <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">End Time (optional)</label>
            <input id="end_time" type="time"
              class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
          </div>
        </div>

        <div>
          <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Language Gate Choice</label>
          <select id="language_choice"
            class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm">
            <option value="random">Random (English / தமிழ்)</option>
            <option value="English">Always English</option>
            <option value="தமிழ்">Always தமிழ்</option>
          </select>
        </div>

        <div class="border-t border-slate-200 dark:border-slate-800 pt-3 space-y-3">
          <div>
            <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Proxy Source</label>
            <select id="proxy_mode"
              class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm">
              <option value="rainproxy" selected>Rainproxy Gateway</option>
              <option value="free">Free ProxyScrape API (Test Mode)</option>
            </select>
          </div>

          <div id="rainproxyFields" class="space-y-3">
            <div class="grid grid-cols-3 gap-3">
              <div class="col-span-2">
                <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Proxy Host</label>
                <input id="proxy_host" type="text" value="74.119.149.10"
                  class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
              </div>
              <div>
                <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">HTTP Port</label>
                <input id="proxy_port" type="text" value="50"
                  class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
              </div>
            </div>
            <div class="grid grid-cols-2 gap-3">
              <div>
                <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Username</label>
                <input id="proxy_user" type="text" placeholder="YOUR_USERNAME"
                  class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
              </div>
              <div>
                <label class="block text-xs text-slate-600 dark:text-slate-400 mb-1">Password</label>
                <input id="proxy_pass" type="password" placeholder="YOUR_PASSWORD"
                  class="w-full bg-white border border-slate-300 text-slate-900 dark:bg-slate-950 dark:border-slate-700 dark:text-slate-100 rounded-lg px-3 py-2 text-sm" />
              </div>
            </div>
            <label class="flex items-center gap-2 text-xs text-slate-700 dark:text-slate-300 cursor-pointer">
              <input id="use_sticky_session" type="checkbox" class="accent-sky-600" />
              Sticky session per player
            </label>
          </div>

          <label class="flex items-center gap-2 text-xs text-slate-700 dark:text-slate-300 cursor-pointer">
            <input id="block_heavy_media" type="checkbox" class="accent-sky-600" />
            Block images/media (faster / save GB)
          </label>
        </div>

        <div id="formError" class="hidden text-xs text-rose-600 bg-rose-50 border border-rose-200 dark:text-rose-400 dark:bg-rose-950/50 dark:border-rose-800 rounded-lg px-3 py-2"></div>

        <div class="flex gap-3 pt-2">
          <button type="submit" id="startBtn"
            class="flex-1 bg-emerald-600 hover:bg-emerald-500 text-white font-semibold py-2.5 rounded-lg text-sm transition">
            Start Run
          </button>
          <button type="button" id="stopBtn"
            class="flex-1 bg-rose-600 hover:bg-rose-500 text-white font-semibold py-2.5 rounded-lg text-sm transition">
            Stop
          </button>
        </div>
      </form>

      <!-- Live Logs -->
      <div class="bg-white border border-slate-200 shadow-sm dark:bg-slate-900 dark:border-slate-800 rounded-xl p-5 flex flex-col">
        <div class="flex items-center justify-between mb-2">
          <h2 class="text-lg font-semibold text-slate-900 dark:text-white">Live Logs</h2>
          <span class="text-xs text-slate-500">Auto-refreshes every 2s</span>
        </div>
        <pre id="logBox"
          class="flex-1 bg-slate-100 border border-slate-200 text-emerald-700 dark:bg-slate-950 dark:border-slate-800 dark:text-emerald-300 rounded-lg p-3 text-xs font-mono overflow-y-auto max-h-[480px] whitespace-pre-wrap">Waiting to start...</pre>
      </div>
    </div>
  </div>

  <script>
    const htmlEl = document.documentElement;
    const themeToggle = document.getElementById('themeToggle');
    const form = document.getElementById('configForm');
    const logBox = document.getElementById('logBox');
    const formError = document.getElementById('formError');
    const proxyModeSelect = document.getElementById('proxy_mode');
    const rainproxyFields = document.getElementById('rainproxyFields');

    // Tailwind class-based dark mode config
    tailwind.config = { darkMode: 'class' };

    function setTheme(isDark) {
      htmlEl.classList.toggle('dark', isDark);
      themeToggle.textContent = isDark ? 'Light Mode' : 'Dark Mode';
      localStorage.setItem('bc_theme', isDark ? 'dark' : 'light');
    }

    // Default to white/light theme unless user switched before
    setTheme(localStorage.getItem('bc_theme') === 'dark');

    themeToggle.addEventListener('click', () => {
      setTheme(!htmlEl.classList.contains('dark'));
    });

    proxyModeSelect.addEventListener('change', () => {
      rainproxyFields.classList.toggle('hidden', proxyModeSelect.value !== 'rainproxy');
    });

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      formError.classList.add('hidden');
      const payload = {
        target_url: document.getElementById('target_url').value,
        target_visits: Number(document.getElementById('target_visits').value) || 0,
        max_turns: Number(document.getElementById('max_turns').value) || 0,
        start_time: document.getElementById('start_time').value,
        end_time: document.getElementById('end_time').value,
        delay_between_visits: Number(document.getElementById('delay_between_visits').value) || 0,
        language_choice: document.getElementById('language_choice').value,
        proxy_mode: proxyModeSelect.value,
        proxy_host: document.getElementById('proxy_host').value,
        proxy_port: document.getElementById('proxy_port').value,
        proxy_user: document.getElementById('proxy_user').value,
        proxy_pass: document.getElementById('proxy_pass').value,
        use_sticky_session: document.getElementById('use_sticky_session').checked,
        block_heavy_media: document.getElementById('block_heavy_media').checked,
      };
      const res = await fetch('/api/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!data.ok) {
        formError.textContent = data.message;
        formError.classList.remove('hidden');
      }
      pollStatus();
    });

    document.getElementById('stopBtn').addEventListener('click', async () => {
      await fetch('/api/stop', { method: 'POST' });
      pollStatus();
    });

    async function pollStatus() {
      try {
        const res = await fetch('/api/status');
        const data = await res.json();
        document.getElementById('completedCount').textContent = data.completed;
        document.getElementById('targetCount').textContent = data.target_visits > 0 ? data.target_visits : '∞';
        document.getElementById('failedCount').textContent = data.failed;
        document.getElementById('currentStatus').textContent = data.current_status;

        const badge = document.getElementById('statusBadge');
        if (data.running) {
          badge.textContent = 'Running';
          badge.className = 'px-3 py-1 rounded-full text-xs font-semibold bg-emerald-100 text-emerald-700 border border-emerald-300 dark:bg-emerald-900/60 dark:text-emerald-300 dark:border-emerald-700';
        } else {
          badge.textContent = 'Idle';
          badge.className = 'px-3 py-1 rounded-full text-xs font-semibold bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300';
        }

        if (data.logs && data.logs.length > 0) {
          logBox.textContent = data.logs.join('\n');
          logBox.scrollTop = logBox.scrollHeight;
        }
      } catch (err) {}
    }

    setInterval(pollStatus, 2000);
    pollStatus();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTML_PAGE