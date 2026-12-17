from contextlib import contextmanager, suppress
from os import environ
from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error, sync_playwright

from config import BROWSER_PROFILE, GODADDY_URL, MEDIUM_URL, SUBSTACK_URL, TIME_ZONE

START_URLS = {"godaddy": GODADDY_URL, "medium": MEDIUM_URL, "substack": SUBSTACK_URL}
CHROME_DEBUG_SETTINGS = "chrome://inspect/#remote-debugging"
GODADDY_BLOG = urlsplit(GODADDY_URL)
GODADDY_TAB_REQUIRED = "Sign in to GoDaddy and leave the configured Blog's Posts page open in Chrome."


class BrowserConnectionError(RuntimeError):
    pass


def godaddy_blog_path(url):
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if (
        parsed.scheme == GODADDY_BLOG.scheme
        and parsed.netloc == GODADDY_BLOG.netloc
        and path in {GODADDY_BLOG.path + suffix for suffix in ("", "/draft", "/scheduled", "/published")}
    ):
        return path
    return None


def chrome_debug_endpoint():
    local_app_data = environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise BrowserConnectionError("Chrome's Windows Local AppData directory is unavailable.")
    endpoint_file = Path(local_app_data) / "Google" / "Chrome" / "User Data" / "DevToolsActivePort"
    # Chrome publishes the loopback port and browser WebSocket path after the user enables debugging.
    lines = endpoint_file.read_text(encoding="utf-8").splitlines()
    if (
        len(lines) < 2
        or not re.fullmatch(r"[0-9]{1,5}", lines[0])
        or not 1 <= int(lines[0]) <= 65535
        or not re.fullmatch(r"/devtools/browser/[0-9a-f-]+", lines[1], re.I)
    ):
        raise BrowserConnectionError("Chrome reported an invalid local debugging endpoint.")
    return f"ws://127.0.0.1:{lines[0]}{lines[1]}"


def connect_existing_chrome(playwright):
    setup = f"In your signed-in Chrome, open {CHROME_DEBUG_SETTINGS} and enable remote debugging."
    try:
        try:
            endpoint = chrome_debug_endpoint()
        except FileNotFoundError:
            print(setup, flush=True)
            input("Press Enter once Chrome shows that remote debugging is enabled. ")
            endpoint = chrome_debug_endpoint()
    except OSError:
        raise BrowserConnectionError(f"Chrome's connection is unavailable. {setup}") from None

    print("Connecting to your open Chrome. Click Allow if Chrome asks to approve the connection.", flush=True)
    try:
        return playwright.chromium.connect_over_cdp(endpoint, no_defaults=True, timeout=60000)
    except Error:
        raise BrowserConnectionError(
            f"Could not attach to Chrome. Keep the signed-in Chrome open and approve its connection prompt. {setup}"
        ) from None


def needs_login(page):
    url = urlsplit(page.url)
    path = url.path.casefold()
    return (
        url.hostname in {"sso.godaddy.com", "accounts.google.com"}
        or any(part in {"signin", "sign-in", "login", "sign_in"} for part in path.split("/"))
        or (url.hostname == "substack.com" and page.get_by_role("button", name="Sign in", exact=True).is_visible())
    )


def login_state(page):
    if page.is_closed():
        return "The publishing tab closed or disconnected from Chrome.", False
    try:
        if urlsplit(page.url).hostname == "sso.godaddy.com" and page.get_by_text(
            re.compile(r"^Your browser is a bit unusual", re.I)
        ).filter(visible=True).count():
            return "GoDaddy displayed its “Your browser is a bit unusual” sign-in warning.", False
        return None, needs_login(page)
    except Error:
        return "Chrome could not read this site's publishing tab.", False


@contextmanager
def publishing_tabs(context, sites, *, existing=False):
    pages = {}
    opened = []
    try:
        for site in dict.fromkeys(sites):
            reuse_godaddy = existing and site == "godaddy"
            if reuse_godaddy:
                page = next((tab for tab in context.pages if godaddy_blog_path(tab.url)), None)
                if page is None:
                    print(f"GoDaddy skipped. {GODADDY_TAB_REQUIRED}")
                    continue
            else:
                page = context.new_page()
                opened.append(page)
            pages[site] = page
            page.set_default_timeout(8000)
            page.set_default_navigation_timeout(25000)
            if existing:
                zone = page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
                if zone != TIME_ZONE:
                    raise BrowserConnectionError(
                        f"The signed-in Chrome uses {zone}. Run with --browser dedicated to use {TIME_ZONE}."
                    )
            if not reuse_godaddy:
                try:
                    page.goto(START_URLS[site], wait_until="domcontentloaded")
                except Error:
                    print(f"{site}: open the starting page in its browser tab before continuing.")
        if opened:
            input(
                "Confirm the intended accounts and starting pages. "
                "Keep Chrome open and press Enter to continue. "
            )
        yield pages
    finally:
        if existing:
            for page in opened:
                with suppress(Error):
                    page.close()


@contextmanager
def browser(sites, *, mode="dedicated"):
    with sync_playwright() as playwright:
        if mode == "existing":
            connection = connect_existing_chrome(playwright)
            try:
                if not connection.contexts:
                    raise BrowserConnectionError("Chrome did not expose its signed-in browser profile.")
                with publishing_tabs(connection.contexts[0], sites, existing=True) as pages:
                    yield pages
            finally:
                # Closing a CDP connection disconnects Playwright from the running browser.
                with suppress(Error):
                    connection.close()
        else:
            BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
            context = playwright.chromium.launch_persistent_context(
                str(BROWSER_PROFILE), channel="chrome", headless=False,
                locale="en-US", timezone_id=TIME_ZONE, viewport=None,
                permissions=["clipboard-write"],
            )
            try:
                with publishing_tabs(context, sites) as pages:
                    yield pages
            finally:
                context.close()


def resume_login(page, site):
    block, login_required = login_state(page)
    if block:
        return block
    if not login_required:
        return None
    if site == "godaddy":
        return GODADDY_TAB_REQUIRED
    try:
        page.bring_to_front()
    except Error:
        return "Chrome could not open this site's sign-in tab."
    choice = input(f"{site}: sign in, return to the starting page and press Enter, or type skip. ").strip().lower()
    if choice == "skip":
        return "You chose to skip this site's sign-in."
    block, login_required = login_state(page)
    if block:
        return block
    if login_required:
        return "The platform needs manual sign-in."
    return None
