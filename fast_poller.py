"""Fast TikTok profile poller via Edge CDP with transparent yt-dlp fallback."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
import weakref
from pathlib import Path
from typing import Any, Callable

import yt_dlp
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset({"media", "image", "font"})
_ROUTED_POLLER_PAGES: weakref.WeakSet[Any] = weakref.WeakSet()

STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = window.chrome || { runtime: {} };
Object.defineProperty(navigator, 'languages', { get: () => ['ru-RU', 'ru', 'en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
"""

logger = logging.getLogger("tiktok_monitor.fast_poller")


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


def _apply_stealth_context(context: Any) -> None:
    """Apply anti-detection init script (and playwright-stealth if installed) to context."""
    try:
        import playwright_stealth  # type: ignore[import-not-found]
        if hasattr(playwright_stealth, "stealth_sync"):
            playwright_stealth.stealth_sync(context)
    except Exception:
        pass
    try:
        context.add_init_script(STEALTH_INIT_SCRIPT)
    except Exception:
        pass


def _attach_poller_route_blocking(page: Any) -> None:
    """Block heavy media/image/font requests on poller tabs while allowing DOM/XHR/scripts."""
    try:
        if page in _ROUTED_POLLER_PAGES:
            return
    except TypeError:
        pass

    def _handle_route(route: Any, request: Any | None = None) -> None:
        req = request if request is not None else getattr(route, "request", None)
        res_type = str(getattr(req, "resource_type", "") or "").strip().lower()
        try:
            if res_type in BLOCKED_RESOURCE_TYPES:
                route.abort()
            else:
                route.continue_()
        except Exception:
            pass

    try:
        page.route("**/*", _handle_route)
        _ROUTED_POLLER_PAGES.add(page)
    except Exception:
        pass


def _load_linux_storage_state() -> dict | str | None:
    """Load Playwright storage_state from TIKTOK_STATE_JSON env var or tiktok_state.json."""
    raw_env = os.environ.get("TIKTOK_STATE_JSON", "").strip()
    if raw_env:
        try:
            data = json.loads(raw_env)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    state_file = Path(__file__).resolve().parent / "tiktok_state.json"
    if state_file.is_file():
        return str(state_file)
    return None


def is_cdp_available(cdp_url: str = DEFAULT_CDP_URL, timeout: float = 1.5) -> bool:
    """Return True if Edge CDP endpoint responds with valid /json/version JSON."""
    base = cdp_url.rstrip("/")
    url = f"{base}/json/version"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return isinstance(data, dict) and bool(
                data.get("Browser") or data.get("webSocketDebuggerUrl")
            )
    except Exception:
        return False


def _normalize_video_entry(
    vid_id: str, username: str, raw_url: str = ""
) -> dict[str, str]:
    clean_id = str(vid_id).strip()
    clean_user = username.lstrip("@").strip()
    url = str(raw_url or "").strip()
    if not url or not url.startswith("http") or f"/video/{clean_id}" not in url:
        url = f"https://www.tiktok.com/@{clean_user}/video/{clean_id}"
    return {"id": clean_id, "url": url}


def parse_profile_api_response(
    data: dict[str, Any] | None, username: str, limit: int = 5
) -> list[dict[str, str]]:
    """Extract normalized recent video items from TikTok profile API JSON payloads."""
    if not isinstance(data, dict) or limit <= 0:
        return []

    raw_items: Any = None
    for key in ("itemList", "items", "aweme_list"):
        candidate = data.get(key)
        if isinstance(candidate, list):
            raw_items = candidate
            break
    if raw_items is None and isinstance(data.get("data"), dict):
        nested = data["data"]
        for key in ("itemList", "items", "aweme_list"):
            candidate = nested.get(key)
            if isinstance(candidate, list):
                raw_items = candidate
                break

    if not isinstance(raw_items, list):
        return []

    videos: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        vid_id = str(
            item.get("id")
            or item.get("aweme_id")
            or (item.get("video") or {}).get("id")
            or ""
        ).strip()
        if not vid_id or vid_id in seen:
            continue
        seen.add(vid_id)
        author = item.get("author")
        author_name = ""
        if isinstance(author, dict):
            author_name = str(author.get("uniqueId") or author.get("unique_id") or "").strip()
        effective_user = author_name or username.lstrip("@").strip()
        raw_url = str(item.get("webpage_url") or item.get("share_url") or item.get("url") or "").strip()
        videos.append(_normalize_video_entry(vid_id, effective_user, raw_url))
        if len(videos) >= limit:
            break
    return videos


def _extract_ids_from_rehydration_json(payload: Any, username: str) -> list[str]:
    """Walk TikTok __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON to collect video IDs."""
    ids: list[str] = []
    seen: set[str] = set()
    clean_user = username.lstrip("@").strip().lower()

    def _add(vid_id: Any) -> None:
        s = str(vid_id or "").strip()
        if s.isdigit() and s not in seen:
            seen.add(s)
            ids.append(s)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            # ItemModule style: {"7123456789": {"id": "7123456789", ...}}
            for key in ("itemList", "items", "aweme_list"):
                val = node.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, dict):
                            _add(item.get("id") or item.get("aweme_id"))
                        elif isinstance(item, (str, int)):
                            _add(item)
            item_module = node.get("ItemModule")
            if isinstance(item_module, dict):
                for key, item in item_module.items():
                    if isinstance(item, dict):
                        author = item.get("author")
                        author_id = (
                            author.get("uniqueId", "")
                            if isinstance(author, dict)
                            else str(author or "")
                        )
                        if not clean_user or not author_id or author_id.lower() == clean_user:
                            _add(item.get("id") or key)
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for elem in node:
                if isinstance(elem, (dict, list)):
                    _walk(elem)

    _walk(payload)
    return ids


def parse_profile_html(
    html: str, username: str, limit: int = 5
) -> list[dict[str, str]]:
    """Extract video IDs from TikTok profile HTML or embedded rehydration JSON."""
    if not html or limit <= 0:
        return []

    clean_user = username.lstrip("@").strip()
    ids: list[str] = []
    seen: set[str] = set()

    def _append_id(vid_id: str) -> None:
        s = vid_id.strip()
        if s and s not in seen:
            seen.add(s)
            ids.append(s)

    # 1. Explicit /@<username>/video/<id> links in HTML
    escaped_user = re.escape(clean_user)
    if escaped_user:
        pattern = re.compile(
            rf"/@{escaped_user}/video/(\d+)", re.IGNORECASE
        )
        for match in pattern.finditer(html):
            _append_id(match.group(1))
            if len(ids) >= limit:
                return [_normalize_video_entry(v, clean_user) for v in ids[:limit]]

    # 2. __UNIVERSAL_DATA_FOR_REHYDRATION__ script JSON
    rehydration_match = re.search(
        r'<script[^>]*id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
        html,
        re.DOTALL | re.IGNORECASE,
    )
    if rehydration_match:
        raw_json = rehydration_match.group(1).strip()
        try:
            payload = json.loads(raw_json)
            for vid_id in _extract_ids_from_rehydration_json(payload, clean_user):
                _append_id(vid_id)
                if len(ids) >= limit:
                    break
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    return [_normalize_video_entry(v, clean_user) for v in ids[:limit]]


def fetch_via_ytdlp(
    username: str,
    limit: int = 5,
    sec_uid: str = "",
    cookiefile: str = "",
    proxy: str = "",
) -> list[dict[str, str]]:
    """Fetch top recent video entries from a public TikTok profile via yt-dlp."""
    clean_user = username.lstrip("@").strip()
    target_url = (
        f"tiktokuser:{sec_uid.strip()}"
        if sec_uid.strip()
        else f"https://www.tiktok.com/@{clean_user}"
    )
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlist_items": f"1-{limit}",
        "skip_download": True,
    }
    if proxy.strip():
        ydl_opts["proxy"] = proxy.strip()
    if cookiefile.strip():
        cookie_path = Path(cookiefile.strip())
        if not cookie_path.is_absolute():
            cookie_path = BASE_DIR / cookie_path
        if cookie_path.exists():
            ydl_opts["cookiefile"] = str(cookie_path)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target_url, download=False)

    entries = info.get("entries") or [] if isinstance(info, dict) else []
    videos: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        vid_id = str(entry.get("id") or "").strip()
        if not vid_id:
            continue
        vid_url = entry.get("webpage_url") or entry.get("url")
        if (
            not vid_url
            or not str(vid_url).startswith("http")
            or (sec_uid.strip() and f"@{sec_uid.strip()}" in str(vid_url))
        ):
            vid_url = f"https://www.tiktok.com/@{clean_user}/video/{vid_id}"
        videos.append({"id": vid_id, "url": str(vid_url)})
    return videos[:limit]


class FastPoller:
    """Fast TikTok profile poller using Edge CDP with yt-dlp fallback."""

    def __init__(
        self,
        cdp_url: str = DEFAULT_CDP_URL,
        poll_interval: float = 2.0,
        timeout_sec: float = 10.0,
        fallback_fetcher: Callable[..., list[dict[str, str]]] | None = None,
        use_proxy: bool = False,
        prefer_fallback: bool = False,
    ) -> None:
        self.cdp_url = cdp_url.rstrip("/")
        self.poll_interval = float(poll_interval)
        self.timeout_sec = float(timeout_sec)
        self.fallback_fetcher = fallback_fetcher or fetch_via_ytdlp
        self.use_proxy = bool(use_proxy)
        self.prefer_fallback = bool(prefer_fallback)
        self._cdp_blocked_until: float = 0.0
        self.last_source: str = "cdp"
        self.last_error: str | None = None

        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._page: Page | None = None
        self._pages: dict[str, Page] = {}

    def _reset_cdp_handles(self) -> None:
        """Clear cached CDP handles and safely disconnect Playwright client."""
        page = self._page
        pages = list(self._pages.values())
        browser = self._browser
        pw = self._pw
        self._page = None
        self._pages = {}
        self._browser = None
        self._pw = None

        seen_pages: set[int] = set()
        for pg in ([page] if page is not None else []) + pages:
            if pg is None or id(pg) in seen_pages:
                continue
            seen_pages.add(id(pg))
            try:
                if not pg.is_closed():
                    pg.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def close(self) -> None:
        """Safely close Playwright CDP connection without killing Edge."""
        self._reset_cdp_handles()

    def _ensure_poller_page(self, username: str = "") -> Page:
        """Connect over CDP if needed and return a dedicated reusable poller tab per username."""
        if self._browser is not None:
            try:
                if hasattr(self._browser, "is_connected") and not self._browser.is_connected():
                    self._reset_cdp_handles()
            except Exception:
                self._reset_cdp_handles()

        if self._browser is None:
            self._pw = sync_playwright().start()
            if os.name != "nt" and not is_cdp_available(self.cdp_url, timeout=0.5):
                launch_kwargs: dict[str, Any] = {
                    "headless": False,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if self.use_proxy:
                    proxy_cfg = _parse_playwright_proxy()
                    if proxy_cfg is not None:
                        launch_kwargs["proxy"] = proxy_cfg
                self._browser = self._pw.chromium.launch(**launch_kwargs)
                storage_state = _load_linux_storage_state()
                if storage_state is not None:
                    ctx = self._browser.new_context(storage_state=storage_state)
                else:
                    ctx = self._browser.new_context()
                _apply_stealth_context(ctx)
            else:
                self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)

        clean_user = username.lstrip("@").strip().lower()
        if clean_user and clean_user in self._pages:
            pg = self._pages[clean_user]
            try:
                if not pg.is_closed():
                    self._page = pg
                    return pg
            except Exception:
                pass
            self._pages.pop(clean_user, None)

        if not clean_user and self._page is not None:
            try:
                if not self._page.is_closed():
                    return self._page
            except Exception:
                pass
            self._page = None

        contexts: list[BrowserContext] = list(self._browser.contexts or [])
        context = contexts[0] if contexts else self._browser.new_context()
        used_ids = {id(p) for p in self._pages.values()}

        # Reuse existing TikTok profile tab matching clean_user if open
        for pg in list(context.pages or []):
            if id(pg) in used_ids:
                continue
            try:
                pg_url = str(getattr(pg, "url", "") or "")
                if (
                    not pg.is_closed()
                    and self._is_tiktok_origin(pg_url)
                    and "/video/" not in pg_url
                    and "/photo/" not in pg_url
                    and (not clean_user or f"/@{clean_user}" in pg_url.lower())
                ):
                    if clean_user:
                        self._pages[clean_user] = pg
                    self._page = pg
                    return pg
            except Exception:
                continue

        for pg in list(context.pages or []):
            if id(pg) in used_ids:
                continue
            try:
                if not pg.is_closed() and pg.url in ("about:blank", ""):
                    if clean_user:
                        self._pages[clean_user] = pg
                    self._page = pg
                    return pg
            except Exception:
                continue

        new_pg = context.new_page()
        if clean_user:
            self._pages[clean_user] = new_pg
        self._page = new_pg
        return new_pg

    @staticmethod
    def _is_tiktok_origin(url: str) -> bool:
        if not url:
            return False
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in ("http", "https") and (
            host == "tiktok.com" or host.endswith(".tiktok.com")
        )

    def _fetch_via_cdp(
        self, username: str, limit: int, sec_uid: str
    ) -> list[dict[str, str]]:
        clean_user = username.lstrip("@").strip()
        profile_url = f"https://www.tiktok.com/@{clean_user}"
        timeout_ms = max(1000, int(self.timeout_sec * 1000))
        page = self._ensure_poller_page(clean_user)
        _attach_poller_route_blocking(page)

        # 1. Navigate/refresh the profile page first and wait for post cards to render
        target_profile_prefix = f"/@{clean_user}".lower()
        current_url = str(getattr(page, "url", "") or "")
        if target_profile_prefix not in current_url.lower() or "/video/" in current_url.lower() or "/photo/" in current_url.lower():
            page.goto(profile_url, wait_until="domcontentloaded", timeout=timeout_ms)
        else:
            try:
                if hasattr(page, "reload"):
                    page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                else:
                    page.goto(profile_url, wait_until="domcontentloaded", timeout=timeout_ms)
            except Exception:
                pass

        if hasattr(page, "wait_for_selector"):
            try:
                page.wait_for_selector('[data-e2e="user-post-item"] a', timeout=4000)
            except Exception:
                pass

        # 2. Direct DOM anchor scan (retry once if the SPA re-navigates mid-evaluate)
        hrefs = None
        for _attempt in range(2):
            try:
                hrefs = page.evaluate(
                    """(user) => {
                        const anchors = Array.from(document.querySelectorAll('[data-e2e="user-post-item"] a, a[href*="/video/"], a[href*="/photo/"]'));
                        return anchors.map(a => a.getAttribute('href') || a.href || '');
                    }""",
                    clean_user,
                )
                break
            except Exception:
                hrefs = None
                if hasattr(page, "wait_for_load_state"):
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=3000)
                    except Exception:
                        pass

        if isinstance(hrefs, list):
            dom_videos: list[dict[str, str]] = []
            seen: set[str] = set()
            pat = re.compile(rf"/@{re.escape(clean_user)}/(?:video|photo)/(\d+)", re.IGNORECASE)
            for href in hrefs:
                m = pat.search(str(href or ""))
                if not m:
                    continue
                vid_id = m.group(1)
                if vid_id in seen:
                    continue
                seen.add(vid_id)
                dom_videos.append(_normalize_video_entry(vid_id, clean_user, str(href)))
                if len(dom_videos) >= limit:
                    break
            if dom_videos:
                return dom_videos

        # 3. Optional same-origin API fetch (non-fatal: may return empty without X-Bogus)
        if sec_uid.strip():
            api_path = (
                "/api/post/item_list/?"
                + urllib.parse.urlencode(
                    {
                        "aid": "1988",
                        "count": str(max(limit, 5)),
                        "secUid": sec_uid.strip(),
                        "cursor": "0",
                    }
                )
            )
            try:
                api_result = page.evaluate(
                    """async (apiPath) => {
                        try {
                            const resp = await fetch(apiPath, {
                                method: 'GET',
                                credentials: 'include'
                            });
                            if (!resp.ok) {
                                return { ok: false, status: resp.status, data: null };
                            }
                            const data = await resp.json();
                            return { ok: true, status: resp.status, data };
                        } catch (err) {
                            return { ok: false, status: 0, error: String(err), data: null };
                        }
                    }""",
                    api_path,
                )
            except Exception:
                api_result = None
            if isinstance(api_result, dict) and api_result.get("ok"):
                parsed = parse_profile_api_response(
                    api_result.get("data"), clean_user, limit=limit
                )
                if parsed:
                    return parsed

        # 4. Fallback to profile HTML / rehydration JSON extraction
        try:
            html = page.content()
        except Exception:
            html = ""
        videos = parse_profile_html(html, clean_user, limit=limit)
        if videos:
            return videos

        # 5. Если селектор постов пуст из-за экрана верификации или cookie-баннера,
        # фиксируем отдельную причину вместо молчаливого фоллбэка на yt-dlp.
        if self._is_profile_blocked_by_verification_or_cookie(page):
            self._cdp_blocked_until = time.monotonic() + 300.0
            self.last_error = (
                "CDP profile page blocked by verification screen or cookie banner; "
                "yt-dlp fallback may also be affected"
            )
            logger.warning(
                "FastPoller CDP profile @%s blocked by verification/cookie banner; "
                "falling back to yt-dlp.",
                username.lstrip("@"),
            )
        else:
            self.last_error = "CDP returned empty video list"
            logger.warning(
                "FastPoller CDP returned empty list for @%s; falling back to yt-dlp.",
                username.lstrip("@"),
            )

        return []

    @staticmethod
    def _is_profile_blocked_by_verification_or_cookie(page: Any) -> bool:
        """Return True if the TikTok profile page shows a verification screen or cookie banner
        that would hide the [data-e2e='user-post-item'] post cards."""
        verification_selectors = (
            "#captcha-verify-image",
            ".captcha_verify_container",
            ".secsdk-captcha-wrapper",
            ".secsdk-captcha-wrapper",
            "#secsdk-captcha-wrapper",
            '[id*="captcha"]',
            '[class*="captcha_verify"]',
            '[id*="verify-container"]',
            '[class*="verify-container"]',
            '[id*="cookie-consent"]',
            '[class*="cookie-consent"]',
            '[id*="cookie-banner"]',
            '[class*="cookie-banner"]',
        )
        for selector in verification_selectors:
            try:
                locator = page.locator(selector).first
                if locator.count() > 0 and locator.is_visible():
                    return True
            except Exception:
                continue
        return False

    def fetch_recent_videos(
        self,
        username: str,
        limit: int = 5,
        sec_uid: str = "",
        cookiefile: str = "",
        proxy: str = "",
    ) -> list[dict[str, str]]:
        """Fetch recent videos via CDP if available, transparently falling back to yt-dlp."""
        if self.prefer_fallback:
            self.last_source = "yt-dlp"
            self.last_error = "prefer_fallback enabled (skipping CDP)"
            return self.fallback_fetcher(
                username,
                limit=limit,
                sec_uid=sec_uid,
                cookiefile=cookiefile,
                proxy=proxy,
            )

        if time.monotonic() < self._cdp_blocked_until:
            self.last_source = "yt-dlp"
            self.last_error = "CDP temporarily bypassed after verification/cookie block"
            return self.fallback_fetcher(
                username,
                limit=limit,
                sec_uid=sec_uid,
                cookiefile=cookiefile,
                proxy=proxy,
            )

        if os.name != "nt" or is_cdp_available(self.cdp_url, timeout=min(1.5, self.timeout_sec)):
            try:
                videos = self._fetch_via_cdp(username, limit=limit, sec_uid=sec_uid)
                if videos:
                    self.last_source = "cdp"
                    self.last_error = None
                    return videos
                self.last_error = "CDP returned empty video list"
                logger.warning(
                    "FastPoller CDP returned empty list for @%s; falling back to yt-dlp.",
                    username.lstrip("@"),
                )
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning(
                    "FastPoller CDP fetch failed for @%s (%s); resetting handles and falling back to yt-dlp.",
                    username.lstrip("@"),
                    exc,
                )
                self._reset_cdp_handles()
        else:
            self.last_error = f"CDP unavailable at {self.cdp_url}"
            self._reset_cdp_handles()

        self.last_source = "yt-dlp"
        return self.fallback_fetcher(
            username,
            limit=limit,
            sec_uid=sec_uid,
            cookiefile=cookiefile,
            proxy=proxy,
        )
