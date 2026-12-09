"""TikTok session verification, backup (tiktok_state.json + cookies.txt), and logout alerting."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_PATH = BASE_DIR / "tiktok_state.json"
DEFAULT_COOKIES_TXT_PATH = BASE_DIR / "cookies.txt"
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
PASSPORT_INFO_URL = "https://www.tiktok.com/passport/web/account/info/"
SESSION_COOKIE_NAMES = ("sessionid", "sessionid_ss", "sid_tt")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_default_logger = logging.getLogger("tiktok_monitor.session_guard")


def _atomic_replace_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        tmp_path.write_text(content, encoding="utf-8")
        last_err: OSError | None = None
        for attempt in range(6):
            try:
                os.replace(tmp_path, target_path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def is_logged_in_payload(payload: dict[str, Any] | None) -> bool:
    """Return True if TikTok /passport/web/account/info/ JSON represents an active login."""
    if not isinstance(payload, dict):
        return False
    data = payload.get("data")
    if not isinstance(data, dict):
        return False

    message_ok = payload.get("message") == "success"
    error_code_ok = payload.get("error_code") == 0
    if not (message_ok or error_code_ok):
        return False

    for key in ("user_id", "sec_uid", "uid"):
        val = data.get(key)
        if val is not None and str(val).strip() not in ("", "0", "None"):
            return True
    return False


def _extract_user_id(payload: dict[str, Any] | None) -> str:
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data")
    if not isinstance(data, dict):
        return ""
    for key in ("user_id", "uid", "sec_uid"):
        val = data.get(key)
        if val is not None and str(val).strip() not in ("", "0", "None"):
            return str(val).strip()
    return ""


def _format_netscape_expiration(raw_expires: Any) -> str:
    if raw_expires is None:
        return "0"
    try:
        exp_val = int(float(raw_expires))
    except (TypeError, ValueError, OverflowError):
        return "0"
    if exp_val <= 0:
        return "0"
    return str(exp_val)


def export_netscape_cookies(cookies: list[dict[str, Any]], output_path: Path) -> None:
    """Write cookies in Netscape HTTP Cookie File format atomically."""
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        if not domain or not name:
            continue
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if bool(c.get("secure", False)) else "FALSE"
        expiration = _format_netscape_expiration(c.get("expires"))
        lines.append(
            "\t".join([domain, include_subdomains, path, secure, expiration, name, value])
        )
    content = "\n".join(lines) + "\n"
    _atomic_replace_text(output_path, content)


def _get_context_cookies(context: BrowserContext) -> list[dict[str, Any]]:
    try:
        cookies = context.cookies("https://www.tiktok.com")
        if cookies:
            return list(cookies)
    except TypeError:
        pass
    except Exception:
        pass

    try:
        all_cookies = list(context.cookies() or [])
    except Exception:
        return []

    tiktok_cookies = [
        c
        for c in all_cookies
        if "tiktok.com" in str(c.get("domain") or "").lower()
    ]
    return tiktok_cookies if tiktok_cookies else all_cookies


def backup_session(
    context: BrowserContext,
    *,
    state_path: Path = DEFAULT_STATE_PATH,
    cookies_txt_path: Path = DEFAULT_COOKIES_TXT_PATH,
) -> None:
    """Atomically back up Playwright storage_state and Netscape cookies.txt."""
    cookies = _get_context_cookies(context)

    tmp_state = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    state_obj: dict[str, Any] | None = None
    try:
        storage_result = context.storage_state(path=str(tmp_state))
        if tmp_state.exists():
            raw = json.loads(tmp_state.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state_obj = raw
        elif isinstance(storage_result, dict):
            state_obj = dict(storage_result)
    except TypeError:
        try:
            storage_result = context.storage_state()
            if isinstance(storage_result, dict):
                state_obj = dict(storage_result)
        except Exception:
            state_obj = None
    finally:
        if tmp_state.exists():
            try:
                tmp_state.unlink()
            except OSError:
                pass

    if state_obj is None:
        state_obj = {"cookies": cookies, "origins": []}
    if "cookies" not in state_obj or not isinstance(state_obj["cookies"], list):
        state_obj["cookies"] = cookies
    if "origins" not in state_obj or not isinstance(state_obj["origins"], list):
        state_obj["origins"] = []

    _atomic_replace_text(
        state_path, json.dumps(state_obj, ensure_ascii=False, indent=2)
    )
    export_netscape_cookies(cookies, cookies_txt_path)


def _show_windows_toast(
    title: str, message: str, logger: logging.Logger
) -> None:
    if os.name != "nt":
        return
    safe_title = title.replace("'", "''")
    safe_msg = message.replace("'", "''")
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $template.GetElementsByTagName('text'); "
        f"$nodes.Item(0).AppendChild($template.CreateTextNode('{safe_title}')) > $null; "
        f"$nodes.Item(1).AppendChild($template.CreateTextNode('{safe_msg}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell'); "
        "$notifier.Show($toast)"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.warning("Failed to show Windows toast: %s", exc)


def notify_session_expired(
    logger: logging.Logger | None = None, *, windows_toast: bool = True
) -> None:
    """Log CRITICAL alert and display Windows toast when TikTok session is logged out."""
    log = logger or _default_logger
    log.critical("CRITICAL: Сессия TikTok разлогинена — Войдите в TikTok")
    if windows_toast:
        _show_windows_toast("TikTok Monitor", "Войдите в TikTok", log)


def _is_tiktok_page(page: Page | None) -> bool:
    if page is None:
        return False
    try:
        if page.is_closed():
            return False
        url = str(getattr(page, "url", "") or "")
    except Exception:
        return False
    if not url or url == "about:blank":
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and (
        host == "tiktok.com" or host.endswith(".tiktok.com")
    )


def _is_login_button_visible(page: Page | None) -> bool:
    if not _is_tiktok_page(page):
        return False
    assert page is not None
    try:
        loc = page.locator('[data-e2e="top-login-button"]').first
        return bool(loc.count() > 0 and loc.is_visible())
    except Exception:
        return False


def check_session_in_context(
    context: BrowserContext,
    page: Page | None = None,
    *,
    backup_on_valid: bool = True,
    state_path: Path = DEFAULT_STATE_PATH,
    cookies_txt_path: Path = DEFAULT_COOKIES_TXT_PATH,
    logger: logging.Logger | None = None,
    windows_toast: bool = True,
) -> dict[str, Any]:
    """Verify TikTok auth in a Playwright BrowserContext, backing up valid sessions or alerting on logout."""
    log = logger or _default_logger
    cookies = _get_context_cookies(context)
    has_session_cookie = any(
        c.get("name") in SESSION_COOKIE_NAMES and str(c.get("value") or "").strip()
        for c in cookies
    )

    active_page = page
    if active_page is None:
        try:
            pages = list(context.pages or [])
            for pg in pages:
                if _is_tiktok_page(pg):
                    active_page = pg
                    break
            if active_page is None and pages:
                active_page = pages[0]
        except Exception:
            active_page = None

    login_button_visible = _is_login_button_visible(active_page)

    # Attempt in-page passport API check only when on a live TikTok origin
    passport_payload: dict[str, Any] | None = None
    passport_conclusive = False
    if _is_tiktok_page(active_page):
        assert active_page is not None
        try:
            eval_res = active_page.evaluate(
                """async (url) => {
                    try {
                        const resp = await fetch(url, {
                            method: 'GET',
                            credentials: 'include'
                        });
                        const data = await resp.json();
                        return { ok: true, status: resp.status, data };
                    } catch (err) {
                        return { ok: false, error: String(err), data: null };
                    }
                }""",
                PASSPORT_INFO_URL,
            )
            if isinstance(eval_res, dict):
                # Support both wrapped {ok, data} and direct passport JSON payload mocks
                if "ok" in eval_res:
                    if eval_res.get("ok") and isinstance(eval_res.get("data"), dict):
                        passport_payload = eval_res["data"]
                        passport_conclusive = True
                elif "data" in eval_res or "message" in eval_res or "error_code" in eval_res:
                    passport_payload = eval_res
                    passport_conclusive = True
        except Exception:
            passport_conclusive = False

    if passport_conclusive and passport_payload is not None:
        if is_logged_in_payload(passport_payload):
            user_id = _extract_user_id(passport_payload)
            if backup_on_valid:
                backup_session(
                    context,
                    state_path=state_path,
                    cookies_txt_path=cookies_txt_path,
                )
            return {"authenticated": True, "user_id": user_id, "reason": "ok"}

        notify_session_expired(log, windows_toast=windows_toast)
        return {
            "authenticated": False,
            "user_id": "",
            "reason": "passport_unauthenticated",
        }

    # Fallback: passport fetch was inconclusive (exception, CORS, or about:blank)
    if login_button_visible:
        notify_session_expired(log, windows_toast=windows_toast)
        return {
            "authenticated": False,
            "user_id": "",
            "reason": "login_button_visible",
        }

    if has_session_cookie:
        if backup_on_valid:
            backup_session(
                context,
                state_path=state_path,
                cookies_txt_path=cookies_txt_path,
            )
        return {"authenticated": True, "user_id": "", "reason": "cookie_fallback"}

    notify_session_expired(log, windows_toast=windows_toast)
    return {
        "authenticated": False,
        "user_id": "",
        "reason": "missing_session_cookie",
    }


def _is_cdp_reachable(cdp_url: str, timeout: float = 1.5) -> bool:
    url = f"{cdp_url.rstrip('/')}/json/version"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict)
    except Exception:
        return False


def verify_cdp_session(
    cdp_url: str = DEFAULT_CDP_URL, **kwargs: Any
) -> dict[str, Any]:
    """Connect to running Edge CDP and check session status without alerting if CDP is down."""
    if not _is_cdp_reachable(cdp_url):
        return {"authenticated": False, "user_id": "", "reason": "cdp_unavailable"}

    browser: Browser | None = None
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.connect_over_cdp(cdp_url)
            except Exception:
                return {
                    "authenticated": False,
                    "user_id": "",
                    "reason": "cdp_unavailable",
                }
            contexts = list(browser.contexts or [])
            if not contexts:
                return {
                    "authenticated": False,
                    "user_id": "",
                    "reason": "cdp_unavailable",
                }
            context = contexts[0]
            return check_session_in_context(context, page=None, **kwargs)
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
