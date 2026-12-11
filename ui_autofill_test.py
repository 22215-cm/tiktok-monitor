"""E2E UI autofill test via Playwright CDP with detached proxy, Edge startup, and session cookie import."""

from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import weakref
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Locator, Page, sync_playwright

import captcha_detector
import maintenance
import proxy_manager
import session_guard
import text_provider
from cdp_helper import (
    CONFIG_PATH,
    DEFAULT_EDGE_EXE,
    DEFAULT_PROFILE_DIR,
    LOCAL_PROXY_HOST,
    start_local_proxy_forwarder,
)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "hook.log"
STATE_PATH = BASE_DIR / "tiktok_state.json"
CDP_HOST = "127.0.0.1"
CDP_PORT = 9222
PROXY_PORT = 18080
CDP_URL = f"http://{CDP_HOST}:{CDP_PORT}"

COMMENT_INPUT_SELECTORS: tuple[str, ...] = (
    '[data-e2e="comment-input"]',
    "div.public-DraftEditor-content",
    '[contenteditable="true"]',
)
BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset({"media", "image", "font"})
BLOCKED_URL_EXTENSIONS: tuple[str, ...] = (
    ".mp4",
    ".m3u8",
    ".mpd",
    ".webm",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
)
_ROUTED_PAGES: weakref.WeakSet[Any] = weakref.WeakSet()


def log_msg(msg: str) -> None:
    """Append a timestamped log entry to hook.log (with 5 MB rotation) and echo to stdout."""
    try:
        maintenance.rotate_log_file(LOG_PATH)
    except Exception:
        pass
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [UI_AUTOFILL_TEST] {msg}"
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    try:
        print(line, flush=True)
    except Exception:
        pass


def is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Return True if a TCP port is accepting connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_port(host: str, port: int, timeout_sec: float = 15.0) -> bool:
    """Wait until a TCP port starts listening or timeout expires."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if is_port_open(host, port):
            return True
        time.sleep(0.3)
    return False


def load_config(config_path: Path = CONFIG_PATH) -> dict:
    """Load config.json."""
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


DEFAULT_FALLBACK_COMMENTS = (
    "красотка ❤️",
    "вау ✨",
    "супер ❤️",
    "очень круто",
)


def load_test_text(config: dict) -> str:
    """Extract the test comment string from config (backward-compatible)."""
    text = str(config.get("comment_text", "")).strip()
    if text:
        return text
    try:
        templates = text_provider.get_templates(config)
        if templates:
            return templates[0]
    except ValueError:
        pass
    return random.choice(DEFAULT_FALLBACK_COMMENTS)


def run_proxy_daemon() -> int:
    """Run the local proxy forwarder as a standalone background process via ProxyManager."""
    config = load_config()
    proxy_port = int(config.get("proxy_forwarder_port") or PROXY_PORT)
    if is_port_open(LOCAL_PROXY_HOST, proxy_port):
        return 0
    pm = proxy_manager.ProxyManager.from_config(
        config, local_host=LOCAL_PROXY_HOST, local_port=proxy_port
    )
    pm.start_forwarder()
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        pm.stop_forwarder()
    return 0


def ensure_proxy_forwarder(config: dict) -> bool:
    """Ensure the local proxy forwarder is running in a detached process that outlives this script."""
    proxies = proxy_manager.resolve_proxies(config)
    if not proxies:
        return False

    proxy_port = int(config.get("proxy_forwarder_port") or PROXY_PORT)
    if is_port_open(LOCAL_PROXY_HOST, proxy_port):
        log_msg(f"Local proxy forwarder already listening on {LOCAL_PROXY_HOST}:{proxy_port}")
        return True

    popen_kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(BASE_DIR),
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
        )

    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--proxy-daemon"],
        **popen_kwargs,
    )
    if not wait_for_port(LOCAL_PROXY_HOST, proxy_port, timeout_sec=5.0):
        raise TimeoutError(
            f"Local proxy forwarder failed to start on {LOCAL_PROXY_HOST}:{proxy_port}"
        )
    log_msg(f"Started detached local proxy forwarder on {LOCAL_PROXY_HOST}:{proxy_port}")
    return True


STEALTH_INIT_SCRIPT = """
window.chrome = window.chrome || { runtime: {} };
Object.defineProperty(navigator, 'languages', { get: () => ['ru-RU', 'ru', 'en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
"""


def _parse_playwright_proxy(proxy_url: str | None = None) -> dict[str, str] | None:
    """Parse RESIDENTIAL_PROXY URL into Playwright proxy dict, or None if unset."""
    raw = str(
        proxy_url if proxy_url is not None else os.environ.get("RESIDENTIAL_PROXY", "")
    ).strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.hostname:
        return None
    raw_scheme = (parsed.scheme or "http").lower()
    has_auth = parsed.username is not None or parsed.password is not None
    if raw_scheme in ("socks5", "socks5h"):
        # Chromium/Playwright does not support username/password auth over socks5://;
        # hybrid proxies share HTTP/HTTPS auth on the same port.
        scheme = "http" if has_auth else "socks5"
    else:
        scheme = raw_scheme
    server = f"{scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    cfg: dict[str, str] = {"server": server}
    if parsed.username is not None:
        cfg["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password is not None:
        cfg["password"] = urllib.parse.unquote(parsed.password)
    return cfg


STALE_ANTIBOT_COOKIES: frozenset[str] = frozenset(
    {
        "mstoken",
        "s_v_web_id",
        "verifyfp",
        "ak_bmsc",
        "bm_sv",
        "bm_sz",
        "_abck",
        "tt_csrf_token",
    }
)


def _apply_stealth_context(context: Any) -> None:
    """No-op: native Chrome under xvfb with AutomationControlled disabled needs no JS prototype overrides."""
    return None


def sanitize_storage_state(data: dict[str, Any]) -> dict[str, Any]:
    """Strip environment-bound anti-bot cookies and localStorage tokens while keeping auth cookies."""
    cleaned = dict(data)
    raw_cookies = data.get("cookies")
    removed_cookies = 0
    if isinstance(raw_cookies, list):
        kept_cookies = []
        for cookie in raw_cookies:
            if not isinstance(cookie, dict):
                continue
            cname = str(cookie.get("name", "")).strip().lower()
            if cname in STALE_ANTIBOT_COOKIES:
                removed_cookies += 1
                continue
            kept_cookies.append(cookie)
        cleaned["cookies"] = kept_cookies

    raw_origins = data.get("origins")
    cleared_ls = 0
    if isinstance(raw_origins, list):
        kept_origins = []
        for origin in raw_origins:
            if not isinstance(origin, dict):
                continue
            ls = origin.get("localStorage")
            if isinstance(ls, list):
                cleared_ls += len(ls)
            new_origin = dict(origin)
            new_origin["localStorage"] = []
            kept_origins.append(new_origin)
        cleaned["origins"] = kept_origins

    log_msg(
        f"Sanitized storage_state: removed {removed_cookies} anti-bot cookies, "
        f"cleared {cleared_ls} localStorage entries."
    )
    return cleaned


def _load_storage_state_arg() -> dict[str, Any] | None:
    """Load and sanitize Playwright storage_state from TIKTOK_STATE_JSON env var or tiktok_state.json."""
    raw_env = os.environ.get("TIKTOK_STATE_JSON", "").strip()
    if raw_env:
        try:
            data = json.loads(raw_env)
            if isinstance(data, dict):
                return sanitize_storage_state(data)
        except Exception:
            pass
    if STATE_PATH.is_file():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return sanitize_storage_state(data)
        except Exception:
            pass
    return None


def launch_edge_if_needed(config: dict) -> None:
    """Start detached proxy forwarder and Edge with cdp_profile on Windows if CDP port is not listening."""
    if os.name != "nt":
        return

    cdp_port = int(config.get("cdp_port") or CDP_PORT)
    proxy_port = int(config.get("proxy_forwarder_port") or PROXY_PORT)

    if is_port_open(CDP_HOST, cdp_port):
        log_msg(f"CDP port {cdp_port} is already listening; attaching to existing Edge.")
        return

    DEFAULT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    args = [
        str(DEFAULT_EDGE_EXE),
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={DEFAULT_PROFILE_DIR}",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ]

    if ensure_proxy_forwarder(config):
        args.append(f"--proxy-server=http://{LOCAL_PROXY_HOST}:{proxy_port}")

    args.append("about:blank")
    popen_kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )

    subprocess.Popen(args, **popen_kwargs)
    log_msg(f"Launched Edge with cdp_profile on port {cdp_port}; waiting for CDP...")
    if not wait_for_port(CDP_HOST, cdp_port, timeout_sec=15.0):
        raise TimeoutError(f"Edge CDP port {cdp_port} did not open within 15s")


def ensure_session_cookies(context: BrowserContext) -> None:
    """Import valid TikTok session cookies from tiktok_state.json if not already logged in."""
    existing = context.cookies("https://www.tiktok.com")
    has_session = any(
        c.get("name") in ("sessionid", "sessionid_ss", "sid_tt") and c.get("value")
        for c in existing
    )
    if has_session:
        log_msg("Active TikTok session cookie already present in cdp_profile.")
        return

    if not STATE_PATH.exists():
        log_msg("WARNING: No session cookie in cdp_profile and tiktok_state.json not found.")
        return

    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    raw_cookies = state.get("cookies", [])
    now = time.time()
    cookies_to_add = []
    for c in raw_cookies:
        exp = c.get("expires", -1)
        if exp not in (-1, None) and float(exp) <= now:
            continue
        cookie = {
            "name": c["name"],
            "value": c["value"],
            "domain": c["domain"],
            "path": c.get("path", "/"),
        }
        if exp not in (-1, None):
            cookie["expires"] = float(exp)
        if "httpOnly" in c:
            cookie["httpOnly"] = bool(c["httpOnly"])
        if "secure" in c:
            cookie["secure"] = bool(c["secure"])
        if c.get("sameSite") in ("Strict", "Lax", "None"):
            cookie["sameSite"] = c["sameSite"]
        cookies_to_add.append(cookie)

    if cookies_to_add:
        context.add_cookies(cookies_to_add)
        log_msg(f"Imported {len(cookies_to_add)} cookies from tiktok_state.json into cdp_profile.")


def _should_block_request(request: Any) -> bool:
    """Return True for heavy media/font requests that should be aborted on autofill tabs."""
    res_type = str(getattr(request, "resource_type", "") or "").strip().lower()
    if res_type in ("document", "script", "xhr", "fetch"):
        return False
    if res_type in BLOCKED_RESOURCE_TYPES:
        return True
    url = str(getattr(request, "url", "") or "").strip().lower()
    if not url:
        return False
    url_path = urllib.parse.urlsplit(url).path.lower()
    for ext in BLOCKED_URL_EXTENSIONS:
        if url_path.endswith(ext):
            return True
    return False


def setup_route_blocking(page: Page) -> None:
    """No-op: global page.route interception is disabled to avoid TikTok Fetch/WAF tampering."""
    return None


def enforce_tab_limit(browser: Browser, keep_page: Page, max_tabs: int = 2) -> int:
    """Close oldest extra tabs across all contexts so total open tabs <= max_tabs."""
    limit = max(1, int(max_tabs))
    all_pages = [pg for ctx in browser.contexts for pg in ctx.pages]
    if len(all_pages) <= limit:
        return 0

    to_close = len(all_pages) - limit
    closed = 0
    for pg in all_pages:
        if closed >= to_close:
            break
        if pg is keep_page:
            continue
        try:
            pg.close()
            closed += 1
        except Exception:
            pass
    if closed > 0:
        log_msg(f"Closed {closed} extra browser tab(s) to maintain max_tabs={limit}.")
    return closed


def _extract_video_id(url: str) -> str:
    """Extract numeric TikTok video ID from a video URL if present."""
    match = re.search(r"/video/(\d+)", str(url or ""))
    return match.group(1) if match else ""


def _switch_proxy_to_direct_fallback() -> None:
    """Switch proxy_manager to direct fallback mode when local proxy returns 502."""
    try:
        cfg = load_config()
        mgr = proxy_manager.ProxyManager.from_config(cfg)
        with mgr._lock:
            mgr.active_index = None
            mgr.direct_mode = True
            mgr.consecutive_failures = 0
        log_msg("Switched proxy_manager to direct fallback mode after 502/HTTP error.")
    except Exception as exc:
        log_msg(f"WARNING: Failed to switch proxy_manager to direct fallback: {exc}")


def find_target_page(browser: Browser, target_url: str) -> Page | None:
    """Find an open tab matching target_url or its video ID across all browser contexts."""
    normalized_target = target_url.rstrip("/")
    video_id = _extract_video_id(target_url)
    pages = [page for ctx in browser.contexts for page in ctx.pages]

    for page in pages:
        if page.url == target_url or page.url.rstrip("/") == normalized_target:
            return page

    for page in pages:
        if target_url in page.url:
            return page

    if video_id:
        for page in pages:
            if video_id in page.url:
                return page

    return None


def _extract_username_and_video_id(url: str) -> tuple[str, str]:
    """Extract (username, video_id) from a TikTok video URL."""
    m = re.search(r"/@([^/?#]+)/video/(\d+)", str(url or ""))
    if m:
        return m.group(1), m.group(2)
    return "", _extract_video_id(url)


def find_profile_page(browser: Browser, username: str) -> Page | None:
    """Find an already-open profile tab https://www.tiktok.com/@<username>."""
    if not username:
        return None
    marker = f"/@{username.lower()}"
    for ctx in browser.contexts:
        for page in ctx.pages:
            url_l = str(getattr(page, "url", "") or "").lower()
            if marker in url_l and "/video/" not in url_l and "/photo/" not in url_l:
                return page
    return None


def _robust_click(locator: Any, label: str, timeout: int = 5000) -> None:
    """Click with fallbacks (scroll, force, JS dispatch); the error names the failing step."""
    attempts = (
        ("обычный клик", lambda: locator.click(timeout=timeout)),
        (
            "прокрутка + клик",
            lambda: (locator.scroll_into_view_if_needed(timeout=2000), locator.click(timeout=timeout)),
        ),
        ("force-клик", lambda: locator.click(timeout=2000, force=True)),
        ("JS-клик", lambda: locator.dispatch_event("click")),
    )
    last_exc: Exception | None = None
    for name, action in attempts:
        try:
            action()
            if last_exc is not None:
                log_msg(f"Клик '{label}' удался способом: {name}")
            return
        except Exception as exc:
            last_exc = exc
            log_msg(f"Клик '{label}' ({name}) не удался: {str(exc).splitlines()[0]}")
    raise RuntimeError(f"Не удалось кликнуть: {label}: {str(last_exc).splitlines()[0]}")


def _open_via_profile_spa(
    page: Page, target_url: str, *, already_on_profile: bool = False
) -> bool:
    """Open @username profile (or reuse already-open profile tab) and click the target video via SPA."""
    username, video_id = _extract_username_and_video_id(target_url)
    if not username:
        return False

    profile_url = f"https://www.tiktok.com/@{username}"
    if already_on_profile:
        log_msg(f"Reusing already-open profile tab without page.goto: {page.url}")
    else:
        log_msg(f"Opening profile for SPA navigation: {profile_url}")
        time.sleep(0.2)
        try:
            resp = page.goto(profile_url, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            time.sleep(0.3)
            resp = page.goto(profile_url, wait_until="domcontentloaded", timeout=45000)
        status = getattr(resp, "status", None) if resp is not None else None
        log_msg(f"Profile HTTP status: {status} ({profile_url})")
        if isinstance(status, int) and status >= 400:
            return False

    post_links = page.locator('[data-e2e="user-post-item"] a')
    post_links.first.wait_for(state="visible", timeout=35000)

    clicked = False
    if video_id:
        exact_link = page.locator(f'[data-e2e="user-post-item"] a[href*="{video_id}"]').first
        cnt = exact_link.count()
        if isinstance(cnt, int) and cnt > 0:
            _robust_click(exact_link, "карточка видео в профиле")
            log_msg(f"Clicked video {video_id} in profile via SPA navigation.")
            clicked = True
        elif already_on_profile:
            # If the new video isn't in the stale profile DOM yet, reload once
            page.reload(wait_until="domcontentloaded", timeout=40000)
            post_links.first.wait_for(state="visible", timeout=35000)
            cnt = exact_link.count()
            if isinstance(cnt, int) and cnt > 0:
                _robust_click(exact_link, "карточка видео после перезагрузки профиля")
                log_msg(f"Clicked video {video_id} after profile reload.")
                clicked = True

    if not clicked:
        _robust_click(post_links.first, "первая карточка в профиле")
        log_msg("Clicked first [data-e2e='user-post-item'] a in profile via SPA navigation.")

    if video_id:
        try:
            page.wait_for_url(f"**/{video_id}*", timeout=35000)
        except Exception:
            pass
    return True


def _goto_with_retries(page: Page, target_url: str, max_attempts: int = 3) -> None:
    """Navigate to target_url with retries and SPA fallback via @username profile on 403/WAF."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            if attempt == 1 or "tiktok.com" not in (page.url or ""):
                resp = page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
            else:
                resp = page.reload(wait_until="domcontentloaded", timeout=45000)

            status = getattr(resp, "status", None) if resp is not None else None
            if isinstance(status, int) and status == 502:
                raise RuntimeError("HTTP 502 Bad Gateway from proxy/upstream")
            if isinstance(status, int) and status == 403:
                raise RuntimeError("HTTP 403 Forbidden from TikTok WAF")
            log_msg(f"Direct navigation HTTP status: {status} ({target_url})")
            return
        except Exception as exc:
            last_exc = exc
            err_text = str(exc)
            log_msg(
                f"Navigation attempt {attempt}/{max_attempts} failed for {target_url}: {err_text}"
            )
            if "403" in err_text or "ERR_HTTP_RESPONSE_CODE_FAILURE" in err_text:
                if _open_via_profile_spa(page, target_url):
                    return
            if "502" in err_text:
                _switch_proxy_to_direct_fallback()
            if attempt < max_attempts:
                time.sleep(1.0)

    if last_exc is not None:
        raise last_exc


def open_or_get_page(browser: Browser, target_url: str) -> Page:
    """Return existing video tab or open video URL directly first (profile SPA as last fallback)."""
    page = find_target_page(browser, target_url)
    if page is not None:
        log_msg(f"Found already-open tab: {page.url}")
        setup_route_blocking(page)
        enforce_tab_limit(browser, page, max_tabs=2)
        return page

    username, video_id = _extract_username_and_video_id(target_url)

    context = browser.contexts[0] if browser.contexts else browser.new_context()
    blank_pages = [pg for pg in context.pages if pg.url in ("about:blank", "")]
    page = blank_pages[0] if blank_pages else context.new_page()
    setup_route_blocking(page)
    log_msg(f"Tab not open yet; opening {target_url}")

    if video_id:
        try:
            _goto_with_retries(page, target_url, max_attempts=3)
            enforce_tab_limit(browser, page, max_tabs=2)
            return page
        except Exception as direct_exc:
            log_msg(f"Direct navigation failed for {target_url} ({direct_exc}); trying profile SPA fallback.")
            if username:
                profile_page = find_profile_page(browser, username)
                if profile_page is not None:
                    setup_route_blocking(profile_page)
                    try:
                        if _open_via_profile_spa(profile_page, target_url, already_on_profile=True):
                            enforce_tab_limit(browser, profile_page, max_tabs=2)
                            return profile_page
                    except Exception as exc:
                        log_msg(f"Reuse of open profile tab failed ({exc}).")
                if _open_via_profile_spa(page, target_url, already_on_profile=False):
                    enforce_tab_limit(browser, page, max_tabs=2)
                    return page
            raise

    opened_via_spa = False
    if username:
        try:
            opened_via_spa = _open_via_profile_spa(page, target_url, already_on_profile=False)
        except Exception as exc:
            log_msg(f"SPA navigation via @{username} failed ({exc}); falling back to direct goto.")
            opened_via_spa = False

    if not opened_via_spa:
        _goto_with_retries(page, target_url, max_attempts=3)

    enforce_tab_limit(browser, page, max_tabs=2)
    return page


def find_visible_comment_input(page: Page) -> Locator | None:
    """Return the first visible Locator matching COMMENT_INPUT_SELECTORS, or None."""
    for selector in COMMENT_INPUT_SELECTORS:
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def wait_for_comment_input(page: Page, timeout_sec: int = 45) -> bool:
    """Wait for any fallback comment input selector with 50ms polling."""
    step_sec = 0.05
    max_steps = max(1, int(timeout_sec / step_sec))
    for step in range(max_steps):
        if find_visible_comment_input(page) is not None:
            log_msg(f"Comment input became visible at {(step + 1) * step_sec:.2f}s")
            return True

        if step % 20 == 10:
            for tab_loc in (
                page.locator('[class*="RightPanelHeader"]').get_by_text("Комментарии").first,
                page.locator('[data-e2e="comment-icon"], [data-e2e="browse-comment-icon"]').first,
            ):
                try:
                    if tab_loc.count() > 0 and tab_loc.is_visible():
                        tab_loc.click(timeout=1000)
                        log_msg(f"Clicked comments toggle at {(step + 1) * step_sec:.2f}s")
                        break
                except Exception:
                    pass

        time.sleep(step_sec)
    return False


def _save_error_screenshot(page: Page | None) -> None:
    if page is None:
        return
    shot_err = os.path.abspath("ui_autofill_error.png")
    try:
        page.screenshot(path=str(shot_err))
    except Exception:
        pass


def run_autofill_test(target_url: str) -> bool:
    """Attach to Edge via CDP, verify session/captcha, fill comment input, and verify publish."""
    log_msg(f"Starting E2E autofill test for URL: {target_url}")
    browser: Browser | None = None

    try:
        config = load_config()
        try:
            test_text = text_provider.choose_comment(config)
        except Exception:
            test_text = load_test_text(config)
        if test_text.strip() in ("Первый! 🔥", "Первый!"):
            replacement = random.choice(DEFAULT_FALLBACK_COMMENTS)
            log_msg(f"Replaced legacy spammed comment {test_text!r} with {replacement!r}")
            test_text = replacement
        log_msg(f"Selected comment text: {test_text!r}")

        launch_edge_if_needed(config)
        cdp_port = int(config.get("cdp_port") or CDP_PORT)
        cdp_url = CDP_URL if cdp_port == CDP_PORT else f"http://{CDP_HOST}:{cdp_port}"

        with sync_playwright() as p:
            comment_list_event = threading.Event()
            if os.name != "nt":
                launch_kwargs: dict[str, Any] = {
                    "headless": False,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                proxy_cfg = _parse_playwright_proxy()
                if proxy_cfg is not None:
                    launch_kwargs["proxy"] = proxy_cfg
                    log_msg(f"Browser launch proxy server: {proxy_cfg['server']} (auth={'yes' if 'username' in proxy_cfg else 'no'})")
                else:
                    log_msg("Browser launch proxy server: none (direct)")

                launched_channel = "chromium"
                try:
                    browser = p.chromium.launch(channel="chrome", **launch_kwargs)
                    launched_channel = "chrome"
                except Exception as chrome_exc:
                    log_msg(f"Google Chrome channel unavailable ({chrome_exc}); falling back to bundled Chromium.")
                    browser = p.chromium.launch(**launch_kwargs)

                native_ua = ""
                try:
                    tmp_ctx = browser.new_context()
                    tmp_page = tmp_ctx.new_page()
                    native_ua = str(tmp_page.evaluate("() => navigator.userAgent") or "")
                    tmp_ctx.close()
                except Exception:
                    native_ua = ""

                ctx_kwargs: dict[str, Any] = {}
                storage_state = _load_storage_state_arg()
                if storage_state is not None:
                    ctx_kwargs["storage_state"] = storage_state
                if native_ua and "HeadlessChrome" in native_ua:
                    ctx_kwargs["user_agent"] = native_ua.replace("HeadlessChrome", "Chrome")

                ctx = browser.new_context(**ctx_kwargs)

                def _attach_comment_list_logger(pg: Any) -> None:
                    def _on_resp(r: Any) -> None:
                        try:
                            r_url = str(getattr(r, "url", "") or "")
                            if "/api/comment/list/" in r_url:
                                hdrs = dict(getattr(r, "headers", None) or {})
                                clen = hdrs.get("content-length", "?")
                                r_status = getattr(r, "status", "?")
                                log_msg(
                                    f"Comment list response: status={r_status}, content-length={clen}"
                                )
                                if r_status == 200 and str(clen) != "0":
                                    comment_list_event.set()
                        except Exception:
                            pass

                    try:
                        pg.on("response", _on_resp)
                    except Exception:
                        pass

                try:
                    ctx.on("page", _attach_comment_list_logger)
                except Exception:
                    pass
                log_msg(
                    f"Launched {launched_channel} (headless=False, native_ua_cleaned={'HeadlessChrome' in native_ua}) for Linux."
                )
            else:
                browser = p.chromium.connect_over_cdp(cdp_url)

            page = open_or_get_page(browser, target_url)
            page.bring_to_front()

            captcha_ok = captcha_detector.wait_until_captcha_solved(
                page,
                on_detected=lambda: log_msg(
                    "WARNING: TikTok captcha detected; waiting for manual solve..."
                ),
            )
            if not captcha_ok:
                _save_error_screenshot(page)
                log_msg("ERROR: TikTok captcha was not solved within timeout")
                return False

            if not wait_for_comment_input(page, timeout_sec=45):
                _save_error_screenshot(page)
                log_msg(
                    "ERROR: Comment input did not become visible within 45s"
                )
                return False

            # Реактивно ждём ответа /api/comment/list/ или видимости комментариев (не более 1.5с)
            def _is_comment_list_visible() -> bool:
                for list_sel in (
                    '[data-e2e="comment-level-1"]',
                    '[data-e2e="comment-item"]',
                ):
                    try:
                        loc = page.locator(list_sel).first
                        if loc.count() > 0 and loc.is_visible():
                            return True
                    except Exception:
                        continue
                return False

            if comment_list_event.is_set() or _is_comment_list_visible():
                log_msg("Comment list already ready; proceeding immediately.")
            else:
                try:
                    page.mouse.wheel(0, 200)
                except Exception:
                    pass
                wait_deadline = time.monotonic() + 1.5
                while time.monotonic() < wait_deadline:
                    if comment_list_event.is_set() or _is_comment_list_visible():
                        log_msg("Comment list became ready reactively.")
                        break
                    time.sleep(0.05)

            comment_input = find_visible_comment_input(page)
            if comment_input is None:
                _save_error_screenshot(page)
                log_msg("ERROR: Comment input disappeared before focus")
                return False

            _robust_click(comment_input, "поле ввода комментария")
            log_msg("Focused comment input")

            # Очистить поле и вставить текст целиком, чтобы не ломать Draft.js state.
            # Посимвольный keyboard.type сбивает курсор в React-поле и портит текст
            # (например, 'Первый! 🔥' превращался в 'Пый! 🔥ев').
            try:
                comment_input.fill("")
            except Exception:
                pass
            page.keyboard.insert_text(test_text)
            log_msg(f"Inserted comment text via keyboard.insert_text: {test_text!r}")

            # События Space + Backspace заставляют React пересчитать внутреннее
            # состояние поля и гарантированно разблокировать кнопку отправки.
            try:
                page.keyboard.press("Space")
                page.keyboard.press("Backspace")
            except Exception:
                pass

            time.sleep(random.uniform(0.3, 0.7))

            post_button = page.locator('[data-e2e="comment-post"]').first
            post_button.wait_for(state="visible", timeout=35000)

            # Убедиться, что кнопка отправки активна (нет disabled / aria-disabled="true")
            try:
                is_disabled = (
                    post_button.get_attribute("disabled") is not None
                    or post_button.get_attribute("aria-disabled") == "true"
                )
            except Exception:
                is_disabled = False
            if is_disabled:
                _save_error_screenshot(page)
                log_msg("ERROR: Comment post button is disabled (aria-disabled/disabled)")
                return False
            log_msg("Comment post button is enabled")

            # Проверка капчи перед ожиданием ответа сервера
            if captcha_detector.has_captcha(page):
                _save_error_screenshot(page)
                log_msg("CAPTCHA_BLOCKED: TikTok captcha appeared before comment publish")
                return False

            # Закрыть возможные баннеры cookies / модалки, которые могут перекрывать кнопку отправки
            for close_sel in (
                '[data-e2e="cookie-accept"], [data-e2e="cookie-accept-all"], [data-e2e="banner-reject"], [data-e2e="banner-accept"]',
                '[class*="cookie-accept"], [class*="cookie-accept-all"]',
                '[aria-label="Закрыть"], [aria-label="Close"]',
            ):
                try:
                    close_loc = page.locator(close_sel).first
                    if close_loc.count() > 0 and close_loc.is_visible():
                        close_loc.click(timeout=2000)
                        log_msg(f"Закрыт перекрывающий элемент: {close_sel}")
                        time.sleep(0.5)
                        break
                except Exception:
                    pass

            # Определить, какой элемент находится под_center_ кнопки (диагностика перекрытия оверлеем)
            overlay_desc = ""
            try:
                box = post_button.bounding_box()
                if box:
                    cx = box["x"] + box["width"] / 2
                    cy = box["y"] + box["height"] / 2
                    overlay_desc = page.evaluate(
                        """(x, y) => {
                            const el = document.elementFromPoint(x, y);
                            if (!el) return null;
                            return {
                                tag: el.tagName,
                                id: el.id || '',
                                cls: el.className || '',
                                'data-e2e': el.getAttribute('data-e2e') || '',
                                text: (el.innerText || '').substring(0, 60)
                            };
                        }""",
                        cx, cy,
                    )
                    if overlay_desc:
                        log_msg(f"Элемент под кнопкой отправки: {overlay_desc}")
            except Exception:
                pass

            # Попытка обычного клика без force — если не проходит, что-то перекрывает кнопку.
            # Клик должен быть внутри expect_response, чтобы перехватить ответ сервера.
            try:
                with page.expect_response(
                    lambda r: "/api/comment/publish/" in r.url
                    and r.request.method.upper() == "POST",
                    timeout=35000,
                ) as resp_info:
                    try:
                        post_button.click(timeout=15000)
                        log_msg("Clicked [data-e2e='comment-post'] (обычный клик)")
                    except Exception as click_exc:
                        _save_error_screenshot(page)
                        log_msg(
                            f"ERROR: Обычный клик по кнопке отправки не проходит: "
                            f"{str(click_exc).splitlines()[0]}. "
                            f"Элемент под кнопкой: {overlay_desc or 'неизвестно'}"
                        )
                        return False
                    log_msg("Clicked [data-e2e='comment-post']")
            except TimeoutError as exc:
                _save_error_screenshot(page)
                try:
                    html_chunk = page.content()
                    dump_path = Path(os.path.abspath("ui_autofill_error.html"))
                    dump_path.write_text(html_chunk, encoding="utf-8")
                    log_msg(f"ERROR: Dumped page HTML to {dump_path}")
                except Exception:
                    pass
                if captcha_detector.has_captcha(page):
                    log_msg("CAPTCHA_BLOCKED: TikTok captcha detected during expect_response timeout")
                else:
                    log_msg(f"ERROR: {exc}")
                return False

            resp = resp_info.value
            status = getattr(resp, "status", None)
            resp_headers = {}
            try:
                resp_headers = dict(getattr(resp, "headers", None) or {})
            except Exception:
                resp_headers = {}
            content_len = resp_headers.get("content-length", "?")
            content_type = resp_headers.get("content-type", "?")
            try:
                raw_body_text = resp.text()
            except Exception:
                raw_body_text = ""
            log_msg(
                f"Publish response meta: status={status}, content-length={content_len}, "
                f"content-type={content_type}, body_prefix={raw_body_text[:300]!r}"
            )
            if status != 200:
                _save_error_screenshot(page)
                log_msg(f"ERROR: Comment publish failed with HTTP status {status}")
                return False

            try:
                payload = json.loads(raw_body_text) if raw_body_text else resp.json()
            except Exception:
                try:
                    payload = resp.json()
                except Exception:
                    payload = None
            comment_obj = payload.get("comment") if isinstance(payload, dict) else None
            comment_cid = (
                str(comment_obj.get("cid") or "").strip()
                if isinstance(comment_obj, dict)
                else ""
            )
            api_status_code = payload.get("status_code") if isinstance(payload, dict) else None
            if not isinstance(payload, dict) or api_status_code != 0 or not comment_cid:
                _save_error_screenshot(page)
                status_msg = (
                    str(payload.get("status_msg", "")).strip()
                    if isinstance(payload, dict)
                    else "non_json_response"
                )
                log_msg(
                    f"SHADOW_FILTERED: Comment publish returned HTTP 200 without valid comment.cid "
                    f"(status_code={api_status_code}, msg={status_msg})"
                )
                return False

            log_msg(f"SUCCESS: Autofill test completed for {page.url}")
            try:
                page.go_back(wait_until="domcontentloaded", timeout=5000)
                log_msg(f"Returned tab to profile via go_back(): {page.url}")
            except Exception:
                pass
            return True
    except Exception as exc:
        log_msg(f"ERROR: {exc}")
        return False
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--proxy-daemon":
        return run_proxy_daemon()

    if len(sys.argv) < 2 or not sys.argv[1].strip():
        log_msg("ERROR: Missing target URL argument (sys.argv[1])")
        return 1

    target_url = sys.argv[1].strip()
    return 0 if run_autofill_test(target_url) else 1


if __name__ == "__main__":
    raise SystemExit(main())
