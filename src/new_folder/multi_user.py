import asyncio
from collections import deque
import concurrent.futures
import random
from urllib.parse import urljoin, urlparse
import requests
from playwright.async_api import Page, Playwright, async_playwright

TARGET_URL = "https://bookcricket.guessme.co/"
TARGET_DOMAIN = urlparse(TARGET_URL).netloc
TARGET_VISITS = 5
MAX_PAGES_PER_VISIT = 4  # How many pages each visitor crawls after opening Book Cricket
SKIP_PATHS = ("privacy-policy", "terms", "cookie-policy", "logout", "login")

PROXY_API = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&proxy_format=protocolipport&format=text"
)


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


def test_https_proxy(proxy_url: str) -> str | None:
    try:
        r = requests.get(
            TARGET_URL,
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=5,
        )
        if r.status_code < 400:
            return proxy_url
    except Exception:
        pass
    return None


def find_working_proxies(proxies: list[str], needed: int = 15) -> list[str]:
    working: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
        futures = {pool.submit(test_https_proxy, proxy): proxy for proxy in proxies}
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            if result:
                print(f"[VERIFIED] {result}")
                working.append(result)
                if len(working) >= needed:
                    for pending in futures:
                        pending.cancel()
                    break
    return working


async def get_internal_links(page: Page, base_url: str) -> list[str]:
    """Collects unique internal links, skipping legal/auth pages."""
    hrefs = await page.eval_on_selector_all(
        "a[href]", "els => els.map(e => e.getAttribute('href'))"
    )
    links = set()
    for href in hrefs:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full_url = urljoin(base_url, href).split("#")[0]
        parsed = urlparse(full_url)
        if parsed.netloc == TARGET_DOMAIN and not any(
            skip in parsed.path.lower() for skip in SKIP_PATHS
        ):
            links.add(full_url)
    return list(links)


async def scroll_like_human(page: Page) -> None:
    for _ in range(random.randint(2, 4)):
        await page.mouse.wheel(0, random.randint(250, 550))
        await asyncio.sleep(random.uniform(1.0, 2.5))


async def choose_language(page: Page, choice: str | None = None) -> None:
    """Selects English or Tamil on the language gate and confirms."""
    if choice is None:
        choice = random.choice(["English", "தமிழ்"])

    try:
        option_btn = page.locator("button.gate-option", has_text=choice).first
        await option_btn.wait_for(state="visible", timeout=10000)
        await option_btn.click()
        await asyncio.sleep(random.uniform(0.5, 1.2))

        confirm_btn = page.locator("button.btn-ball").first
        await confirm_btn.wait_for(state="visible", timeout=5000)
        await confirm_btn.click()
        print(f"  [LANG] Selected '{choice}'")
        await asyncio.sleep(random.uniform(0.8, 1.5))
    except Exception as e:
        print(f"  [LANG] Language gate skipped or failed -> {str(e).splitlines()[0]}")


async def start_game(page: Page) -> bool:
    """Clicks 'Start Playing' (the main btn-ball on the intro screen)."""
    try:
        start_btn = page.locator("button.btn-ball").first
        await start_btn.wait_for(state="visible", timeout=10000)
        await start_btn.click()
        print("  [GAME] Started Book Cricket")
        await asyncio.sleep(random.uniform(0.8, 1.5))
        return True
    except Exception as e:
        print(f"  [WARN] Could not start game -> {str(e).splitlines()[0]}")
        return False


async def play_until_out(page: Page, max_turns: int = 200) -> int:
    """Clicks 'Open Book' repeatedly until the player is Out."""
    turns = 0
    while turns < max_turns:
        body_lower = (await page.inner_text("body")).lower()
        if "out!" in body_lower or "final score" in body_lower:
            break

        action_btn = page.locator("button.btn-ball").first
        if await action_btn.count() == 0 or not await action_btn.is_visible():
            break

        btn_text = (await action_btn.inner_text()).strip().lower()
        if any(word in btn_text for word in ("share", "download", "play again")):
            break

        turns += 1
        await action_btn.click()
        await asyncio.sleep(random.uniform(0.8, 1.6))

    body_text = await page.inner_text("body")
    summary_line = next(
        (line.strip() for line in body_text.splitlines() if "final score" in line.lower() or "out!" in line.lower()),
        "Game finished",
    )
    print(f"  [OUT] Played {turns} balls -> {summary_line}")
    return turns


async def visit_and_crawl(p: Playwright, proxy_url: str) -> bool:
    browser = None
    context = None
    try:
        browser = await p.chromium.launch(
            headless=False,
            proxy={"server": proxy_url},
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            accept_downloads=False,
        )
        page = await context.new_page()
        page.set_default_timeout(15000)

        # 1. Open homepage
        resp = await page.goto(TARGET_URL, timeout=25000, wait_until="domcontentloaded")
        if resp and resp.status >= 400:
            print(f"  [SKIP {resp.status}] {TARGET_URL}")
            return False
        print(f"  [OPENED] {TARGET_URL}")

        # 2. Choose language on the Welcome gate
        await choose_language(page)  # Or pass choice="English"

        # 3. Start Book Cricket and play until Out
        if not await start_game(page):
            return False

        await play_until_out(page)
        print(f"[OK] Finished game session via {proxy_url}")
        return True

    except Exception as e:
        print(f"[FAIL] {proxy_url} -> {str(e).splitlines()[0]}")
        return False
    finally:
        if context:
            await context.close()
        if browser:
            await browser.close()


async def main():
    raw_proxies = fetch_free_proxies()
    if not raw_proxies:
        print("No proxies returned from API.")
        return
    print(f"Loaded {len(raw_proxies)} proxies. Testing HTTPS connectivity...")

    working = find_working_proxies(raw_proxies, needed=TARGET_VISITS + 10)
    print(f"\nFound {len(working)} verified proxies. Starting crawl...\n")

    successful = 0
    async with async_playwright() as p:
        for proxy in working:
            if successful >= TARGET_VISITS:
                break
            if await visit_and_crawl(p, proxy):
                successful += 1

    print(f"\nDone! Completed {successful} crawl sessions.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped by user.")