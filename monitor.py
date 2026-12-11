"""Silent background TikTok profile monitor for new video notifications."""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Iterator

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

import yt_dlp

import fast_poller
import maintenance
import proxy_manager
import session_guard
import tg_notifier

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "monitor.log"
MUTEX_NAME = "Global\\TikTokMonitorSilentMutex_b7511b99"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

MAINTENANCE_INTERVAL_SEC = 3600.0
SESSION_CHECK_INTERVAL_SEC = 60.0


def setup_logging() -> logging.Logger:
    """Configure rotating file logger (5 MB rotation via maintenance)."""
    logger = logging.getLogger("tiktok_monitor")
    logger.setLevel(logging.INFO)
    handler = maintenance.configure_rotating_handler(
        LOG_PATH, max_bytes=maintenance.MAX_LOG_BYTES, backup_count=3
    )
    logger.addHandler(handler)
    return logger


def acquire_single_instance_mutex() -> Any:
    """Prevent multiple background instances from running at the same time."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Return True if TCP host:port accepts connections."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def normalize_username(raw: str) -> str:
    """Extract clean TikTok username from handle or profile URL."""
    value = raw.strip()
    if "tiktok.com/" in value:
        parsed = urllib.parse.urlparse(value)
        for part in parsed.path.split("/"):
            if part.startswith("@"):
                value = part
                break
    return value.lstrip("@").split("?")[0].strip()


def resolve_targets(config: dict[str, Any]) -> list[dict[str, str]]:
    """Resolve target accounts from config['targets'] with fallback to legacy username/sec_uid."""
    resolved: list[dict[str, str]] = []
    seen_users: set[str] = set()

    raw_targets = config.get("targets")
    if isinstance(raw_targets, list):
        for item in raw_targets:
            if isinstance(item, dict):
                uname = normalize_username(str(item.get("username", "")))
                sec_uid = str(item.get("sec_uid", "")).strip()
            elif isinstance(item, str):
                uname = normalize_username(item)
                sec_uid = ""
            else:
                continue

            if not uname or uname == "TARGET_USERNAME_HERE":
                continue
            key = uname.lower()
            if key in seen_users:
                continue
            seen_users.add(key)
            resolved.append({"username": uname, "sec_uid": sec_uid})

    if resolved:
        return resolved

    legacy_user = normalize_username(str(config.get("username", "")))
    if legacy_user and legacy_user != "TARGET_USERNAME_HERE":
        return [
            {
                "username": legacy_user,
                "sec_uid": str(config.get("sec_uid", "")).strip(),
            }
        ]
    return []


def apply_env_overrides(config: dict[str, Any]) -> dict[str, Any]:
    """Apply optional GitHub Actions Variables overrides without touching Telegram secrets."""
    raw_target = os.environ.get("BOT_TARGET_USERNAME", "").strip()
    if raw_target:
        clean_target = normalize_username(raw_target)
        if clean_target and clean_target != "TARGET_USERNAME_HERE":
            config["username"] = clean_target
            config["sec_uid"] = ""
            config["targets"] = [{"username": clean_target, "sec_uid": ""}]

    raw_variants = os.environ.get("BOT_COMMENT_VARIANTS", "").strip()
    if raw_variants:
        variants: list[str] = []
        if raw_variants.startswith("["):
            try:
                parsed = json.loads(raw_variants)
                if isinstance(parsed, list):
                    variants = [str(item).strip() for item in parsed if str(item).strip()]
            except json.JSONDecodeError:
                variants = []
        if not variants:
            variants = [part.strip() for part in raw_variants.split("||") if part.strip()]
        if variants:
            config["comment_variants"] = variants
            config["comment_text"] = variants[0]

    return config


def load_config() -> dict[str, Any]:
    """Load configuration from config.json and apply optional environment overrides."""
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        return apply_env_overrides(data)
    return data


@contextlib.contextmanager
def _state_lock() -> Iterator[None]:
    """Acquire an inter-process lockfile around state.json reads and writes."""
    lock_path = STATE_PATH.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" or msvcrt is None:
        yield
        return

    fh = lock_path.open("a+b")
    locked = False
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        for attempt in range(50):
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                time.sleep(0.02)
        if not locked:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        yield
    finally:
        if locked:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def _load_state_unlocked() -> dict[str, Any]:
    """Load persisted state from state.json with retries on transient Windows file locks."""
    if not STATE_PATH.exists():
        return {}
    last_err: OSError | None = None
    for attempt in range(10):
        try:
            with STATE_PATH.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
        except (PermissionError, OSError) as exc:
            last_err = exc
            if not STATE_PATH.exists():
                return {}
            time.sleep(0.03 * (attempt + 1))
    if last_err is not None:
        raise last_err
    return {}


def _save_state_unlocked(state: dict[str, Any]) -> None:
    """Persist state to state.json atomically via unique temp file + os.replace."""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_PATH.with_name(
        f".{STATE_PATH.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        last_err: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp_path, STATE_PATH)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.03 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_state() -> dict[str, Any]:
    """Load persisted state from state.json safely under lock."""
    with _state_lock():
        return _load_state_unlocked()


def save_state(state: dict[str, Any]) -> None:
    """Persist state to state.json atomically under lock."""
    with _state_lock():
        _save_state_unlocked(state)


def migrate_state(state: dict[str, Any], primary_username: str) -> dict[str, Any]:
    """Migrate legacy username/seen_ids into seen_ids_by_target while preserving sibling keys."""
    migrated = dict(state) if isinstance(state, dict) else {}
    raw_by_target = migrated.get("seen_ids_by_target")
    by_target: dict[str, list[str]] = {}
    if isinstance(raw_by_target, dict):
        for k, v in raw_by_target.items():
            norm_k = normalize_username(str(k))
            if norm_k and isinstance(v, list):
                by_target[norm_k] = [str(item) for item in v if str(item).strip()]

    legacy_user = normalize_username(str(migrated.get("username", "")))
    legacy_seen = migrated.get("seen_ids")
    if (
        legacy_user
        and isinstance(legacy_seen, list)
        and legacy_seen
        and legacy_user not in by_target
    ):
        by_target[legacy_user] = [str(item) for item in legacy_seen if str(item).strip()]

    clean_primary = normalize_username(primary_username)
    migrated["seen_ids_by_target"] = by_target
    migrated["username"] = clean_primary
    migrated["seen_ids"] = list(by_target.get(clean_primary, []))
    return migrated


def copy_text_to_clipboard(text: str, logger: logging.Logger) -> None:
    """Copy Unicode text to Windows clipboard without spawning a window."""
    if not text or os.name != "nt":
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL

        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalFree.restype = wintypes.HGLOBAL

        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002

        encoded = text.encode("utf-16-le") + b"\x00\x00"
        if not user32.OpenClipboard(None):
            raise OSError("OpenClipboard failed")
        try:
            user32.EmptyClipboard()
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if not h_mem:
                raise MemoryError("GlobalAlloc failed")
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                kernel32.GlobalFree(h_mem)
                raise MemoryError("GlobalLock failed")
            ctypes.memmove(ptr, encoded, len(encoded))
            kernel32.GlobalUnlock(h_mem)
            user32.SetClipboardData(CF_UNICODETEXT, h_mem)
        finally:
            user32.CloseClipboard()
        logger.info("Copied preset comment to clipboard.")
    except Exception as exc:
        logger.warning("Failed to copy to clipboard: %s", exc)


def show_windows_toast(title: str, message: str, logger: logging.Logger) -> None:
    """Show a native Windows toast notification without a console window."""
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


def send_telegram_message(
    token: str, chat_id: str, text: str, logger: logging.Logger, proxy: str = ""
) -> None:
    """Send notification message via Telegram Bot API."""
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        proxy_clean = proxy.strip()
        if proxy_clean:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_clean, "https": proxy_clean})
            )
            resp_ctx = opener.open(req, timeout=10)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=10)
        with resp_ctx as resp:
            if resp.status != 200:
                logger.warning("Telegram API returned status %s", resp.status)
    except Exception as exc:
        logger.warning("Failed to send Telegram notification: %s", exc)


def fetch_recent_videos(
    username: str,
    limit: int = 5,
    sec_uid: str = "",
    cookiefile: str = "",
    proxy: str = "",
) -> list[dict[str, str]]:
    """Fetch top recent video entries from a public TikTok profile."""
    target_url = (
        f"tiktokuser:{sec_uid.strip()}"
        if sec_uid.strip()
        else f"https://www.tiktok.com/@{username}"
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
            vid_url = f"https://www.tiktok.com/@{username}/video/{vid_id}"
        videos.append({"id": vid_id, "url": str(vid_url)})
    return videos


def resolve_hook_python() -> str:
    """Use python.exe from the same environment when running under pythonw.exe."""
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        console_exe = exe.with_name("python.exe")
        if console_exe.is_file():
            return str(console_exe)
    return sys.executable


def run_on_new_video_script(
    script_setting: str, video_url: str, logger: logging.Logger
) -> subprocess.Popen[Any] | None:
    """Launch an external Python hook script when a new video is detected."""
    raw = script_setting.strip()
    if not raw:
        return None
    script_path = Path(raw)
    if not script_path.is_absolute():
        script_path = BASE_DIR / script_path
    if not script_path.is_file():
        logger.debug("Hook script not found, skipping: %s", script_path)
        return None
    python_exe = resolve_hook_python()
    hook_log_path = BASE_DIR / "hook.log"
    try:
        maintenance.rotate_log_file(hook_log_path)
    except Exception as exc:
        logger.debug("hook.log rotation skipped: %s", exc)

    popen_kwargs: dict[str, Any] = {
        "cwd": str(BASE_DIR),
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        with hook_log_path.open("a", encoding="utf-8") as hook_log_fh:
            popen_kwargs["stdout"] = hook_log_fh
            proc = subprocess.Popen(
                [python_exe, str(script_path), video_url], **popen_kwargs
            )
        logger.info("Launched hook script %s for %s", script_path, video_url)
        return proc
    except Exception as exc:
        logger.warning("Failed to launch hook script %s: %s", script_path, exc)
        return None


def open_url_in_edge(url: str, logger: logging.Logger) -> None:
    """Open URL specifically in Microsoft Edge on Windows, with webbrowser fallback."""
    if os.name == "nt":
        edge_candidates = (
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        )
        for edge_exe in edge_candidates:
            if edge_exe.is_file():
                try:
                    subprocess.Popen(
                        [str(edge_exe), url],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return
                except Exception as exc:
                    logger.warning("Failed to launch Edge: %s", exc)
    try:
        webbrowser.open(url, new=2)
    except Exception as exc:
        logger.warning("Failed to open browser: %s", exc)


def _dispatch_tg_followup(
    config: dict[str, Any],
    username: str,
    video_url: str,
    proc: subprocess.Popen[Any] | None,
    detected_at: float,
    proxy: str,
    logger: logging.Logger,
) -> None:
    """Wait asynchronously for hook completion and send rich Telegram result."""

    def _worker() -> None:
        try:
            if proc is not None and hasattr(proc, "wait"):
                try:
                    proc.wait(timeout=120)
                except Exception:
                    pass
            reaction_time_sec = max(0.0, time.monotonic() - detected_at)
            logger.info(
                "Reaction time for @%s (%s): %.2fs",
                username,
                video_url,
                reaction_time_sec,
            )
            tg_notifier.notify_new_video_result(
                config,
                username,
                video_url,
                reaction_time_sec=reaction_time_sec,
                hook_log_path=BASE_DIR / "hook.log",
                proxy=proxy,
            )
        except Exception as exc:
            logger.warning("Failed Telegram follow-up notification: %s", exc)

    threading.Thread(target=_worker, daemon=True, name="tg_followup").start()


def notify_new_video(
    username: str,
    video_url: str,
    config: dict[str, Any],
    logger: logging.Logger,
    *,
    proxy_override: str | None = None,
    detected_at: float | None = None,
    follow_up_tg: bool = False,
) -> None:
    """Trigger configured notifications when a new video is detected."""
    start_ts = detected_at if detected_at is not None else time.monotonic()
    logger.info("New video detected for @%s: %s", username, video_url)

    server_mode = bool(config.get("server_mode", False))
    if not server_mode:
        if config.get("copy_to_clipboard", True):
            copy_text_to_clipboard(str(config.get("comment_text", "")), logger)

        hook_script = str(config.get("on_new_video_script", "")).strip()
        if config.get("open_in_browser", True) and not hook_script:
            open_url_in_edge(video_url, logger)

        if config.get("windows_toast", True):
            show_windows_toast(
                f"Новое видео @{username}!",
                "Ссылка открыта, комментарий скопирован в буфер.",
                logger,
            )

    effective_proxy = (
        proxy_override.strip()
        if proxy_override is not None
        else str(config.get("proxy", "")).strip()
    )

    send_telegram_message(
        str(config.get("telegram_bot_token", "")).strip(),
        str(config.get("telegram_chat_id", "")).strip(),
        f"Новое видео у @{username}: {video_url}",
        logger,
        proxy=effective_proxy,
    )

    hook_proc = run_on_new_video_script(
        str(config.get("on_new_video_script", "")), video_url, logger
    )

    if follow_up_tg and tg_notifier.is_configured(config):
        _dispatch_tg_followup(
            config,
            username,
            video_url,
            hook_proc,
            start_ts,
            effective_proxy,
            logger,
        )


def _get_effective_proxy(pm: proxy_manager.ProxyManager) -> str:
    """Return local forwarder URL only when proxies are configured and not in direct mode."""
    if pm.proxies and not pm.direct_mode:
        return pm.get_local_proxy_url()
    return ""


def _update_pm_proxies(
    pm: proxy_manager.ProxyManager, configured_proxies: list[str]
) -> None:
    """Thread-safely update ProxyManager proxy list."""
    if hasattr(pm, "update_proxies"):
        pm.update_proxies(configured_proxies)  # type: ignore[attr-defined]
        return
    lock = getattr(pm, "_lock", None)
    if lock is not None:
        with lock:
            pm.proxies = list(configured_proxies)
            pm.active_index = 0 if pm.proxies else None
            pm.direct_mode = len(pm.proxies) == 0
            pm.consecutive_failures = 0
    else:
        pm.proxies = list(configured_proxies)
        pm.active_index = 0 if pm.proxies else None
        pm.direct_mode = len(pm.proxies) == 0
        pm.consecutive_failures = 0


def _ensure_forwarder_running(
    pm: proxy_manager.ProxyManager,
    proxy_port: int,
    owns_forwarder: bool,
    logger: logging.Logger,
) -> bool:
    """Start local proxy forwarder if proxies are configured and port is not yet bound."""
    if not pm.proxies or pm.direct_mode:
        return owns_forwarder
    if not is_port_open(pm.local_host, proxy_port):
        try:
            pm.start_forwarder()
            logger.info(
                "Started local proxy forwarder on %s:%d",
                pm.local_host,
                pm.local_port,
            )
            return True
        except OSError as exc:
            logger.warning(
                "Could not bind proxy forwarder on %s:%d: %s",
                pm.local_host,
                proxy_port,
                exc,
            )
    else:
        logger.info(
            "Proxy forwarder already listening on %s:%d",
            pm.local_host,
            proxy_port,
        )
    return owns_forwarder


def _record_polled_videos(
    target_user: str,
    primary_username: str,
    videos: list[dict[str, str]],
) -> tuple[list[dict[str, str]], bool]:
    """Atomically check & persist baseline or new videos for target_user, preserving sibling keys."""
    with _state_lock():
        state = migrate_state(_load_state_unlocked(), primary_username)
        seen_by_target = state["seen_ids_by_target"]
        seen_ids: list[str] = list(seen_by_target.get(target_user, []))
        if not seen_ids:
            seen_by_target[target_user] = [v["id"] for v in videos][:50]
            state["username"] = primary_username
            state["seen_ids"] = list(seen_by_target.get(primary_username, []))
            _save_state_unlocked(state)
            return [], True

        seen_set = set(seen_ids)
        new_videos = [v for v in videos if v["id"] not in seen_set]
        if new_videos:
            updated = [v["id"] for v in new_videos] + seen_ids
            seen_by_target[target_user] = updated[:50]
            state["username"] = primary_username
            state["seen_ids"] = list(seen_by_target.get(primary_username, []))
            _save_state_unlocked(state)
        return new_videos, False


def _get_poller_cdp_context(poller: fast_poller.FastPoller) -> Any:
    """Return active Playwright BrowserContext from FastPoller if connected, else None."""
    ctx = getattr(poller, "_context", None)
    if ctx is not None:
        return ctx
    page = getattr(poller, "_page", None)
    if page is not None:
        try:
            if not page.is_closed():
                page_ctx = getattr(page, "context", None)
                if page_ctx is not None:
                    return page_ctx
        except Exception:
            pass
    browser = getattr(poller, "_browser", None)
    if browser is not None:
        try:
            ctxs = list(getattr(browser, "contexts", None) or [])
            if ctxs:
                return ctxs[0]
        except Exception:
            pass
    return None


def _run_periodic_session_check(
    poller: fast_poller.FastPoller,
    cdp_url: str,
    config: dict[str, Any],
    logger: logging.Logger,
) -> None:
    """Verify CDP TikTok session without triggering nested sync_playwright() loops."""
    toast_enabled = bool(config.get("windows_toast", True)) and not bool(
        config.get("server_mode", False)
    )
    active_ctx = _get_poller_cdp_context(poller)
    if active_ctx is not None:
        session_guard.check_session_in_context(
            active_ctx,
            getattr(poller, "_page", None),
            logger=logger,
            windows_toast=toast_enabled,
        )
        return
    if getattr(poller, "_pw", None) is None:
        session_guard.verify_cdp_session(
            cdp_url,
            logger=logger,
            windows_toast=toast_enabled,
        )


def run_test_latest(logger: logging.Logger) -> int:
    """Single-shot test mode: publish a comment on the latest existing video and exit.

    Always tests the latest video even if its ID is already in state.json, and
    always sends a Telegram summary + monitor.log/hook.log + fresh error PNGs
    directly (without proxy) in the finally block.
    """
    run_started_wall = time.time()
    start_ts = time.monotonic()
    config: dict[str, Any] = {}
    pm: proxy_manager.ProxyManager | None = None
    owns_forwarder = False
    poller: fast_poller.FastPoller | None = None

    target_user = ""
    latest_url = ""
    poller_source = ""
    poller_error = ""
    status_note = ""
    hook_exit_code: int | None = None
    exit_code = 1

    try:
        if not CONFIG_PATH.exists():
            status_note = f"Missing config.json at {CONFIG_PATH}"
            logger.error(status_note)
            return 1

        try:
            maintenance.run_maintenance(BASE_DIR)
        except Exception as exc:
            logger.warning("Initial maintenance failed: %s", exc)

        config = load_config()
        targets = resolve_targets(config)
        if not targets:
            status_note = "No targets or username configured in config.json."
            logger.error(status_note)
            return 1

        if os.name != "nt":
            pm = proxy_manager.ProxyManager([])
            owns_forwarder = False
        else:
            pm = proxy_manager.ProxyManager.from_config(config)
            owns_forwarder = False
            proxy_port = int(config.get("proxy_forwarder_port", pm.local_port) or 18080)
            owns_forwarder = _ensure_forwarder_running(pm, proxy_port, owns_forwarder, logger)

        cdp_port = int(config.get("cdp_port", 9222) or 9222)
        cdp_url = f"http://127.0.0.1:{cdp_port}"
        in_gha = os.environ.get("GITHUB_ACTIONS", "").strip().lower() in ("1", "true", "yes")
        poller = fast_poller.FastPoller(
            cdp_url=cdp_url,
            poll_interval=2.0,
            fallback_fetcher=fetch_recent_videos,
            prefer_fallback=in_gha,
        )

        target_user = targets[0]["username"]
        t_sec_uid = targets[0].get("sec_uid", "")
        cookiefile = str(config.get("cookiefile", "")).strip()

        videos = poller.fetch_recent_videos(
            target_user,
            limit=5,
            sec_uid=t_sec_uid,
            cookiefile=cookiefile,
            proxy="",
        )
        poller_source = str(getattr(poller, "last_source", "") or "")
        poller_error = str(getattr(poller, "last_error", "") or "")
        if not videos:
            status_note = f"Видео не найдены для @{target_user} (source={poller_source}, error={poller_error})"
            logger.error("No videos found for @%s; nothing to test. (%s)", target_user, poller_error)
            return 1

        latest_video = videos[0]
        latest_url = latest_video["url"]
        logger.info(
            "Test-latest: latest video for @%s: %s (forced, ignoring state.json seen_ids)",
            target_user,
            latest_url,
        )

        hook_script = str(config.get("on_new_video_script", "ui_autofill_test.py")).strip()
        proc = run_on_new_video_script(hook_script, latest_url, logger)
        if proc is not None:
            try:
                hook_exit_code = proc.wait(timeout=120)
                logger.info(
                    "Test-latest: hook script finished for %s (rc=%s)",
                    latest_url,
                    hook_exit_code,
                )
            except Exception as exc:
                status_note = f"Hook script timeout/error after 120s: {exc}"
                logger.warning("Hook script did not finish within 120s: %s", exc)
        else:
            status_note = f"Hook script was not launched ({hook_script})"
            logger.warning("Test-latest: hook script was not launched for %s", latest_url)

        exit_code = 0
        return 0
    except Exception as exc:
        status_note = f"Необработанное исключение: {exc}"
        logger.exception("Test-latest failed with unhandled exception: %s", exc)
        exit_code = 1
        return 1
    finally:
        if poller is not None:
            try:
                poller.close()
            except Exception:
                pass
        if owns_forwarder and pm is not None:
            try:
                pm.stop_forwarder()
            except Exception:
                pass

        for handler in list(logger.handlers):
            try:
                handler.flush()
            except Exception:
                pass

        if not config and CONFIG_PATH.exists():
            try:
                config = load_config()
            except Exception:
                config = {}

        if tg_notifier.is_configured(config):
            elapsed_sec = max(0.0, time.monotonic() - start_ts)
            hook_log_path = BASE_DIR / "hook.log"
            hook_line = tg_notifier.read_latest_hook_result(
                hook_log_path, video_url=latest_url
            )
            lines = [
                f"🧪 Тестовый прогон (TEST_LATEST_ONCE) завершён (rc={exit_code})",
                f"Цель: @{target_user or 'не определена'}",
            ]
            if latest_url:
                lines.append(f"Видео: {latest_url}")
            if poller_source:
                lines.append(f"Поллер: {poller_source}")
            if poller_error:
                lines.append(f"Ошибка поллера: {poller_error}")
            lines.append(f"Время: {elapsed_sec:.2f} сек")
            if hook_exit_code is not None:
                lines.append(f"Код хука: {hook_exit_code}")
            if status_note:
                lines.append(f"Детали: {status_note}")
            if hook_line and (latest_url or hook_exit_code is not None):
                lines.append(f"Итог хука: {hook_line}")

            fresh_pngs: list[Path] = []
            try:
                candidates = [
                    p
                    for p in BASE_DIR.glob("*.png")
                    if p.is_file() and p.stat().st_mtime >= run_started_wall - 2.0
                ]
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                fresh_pngs = candidates[:5]
            except OSError:
                fresh_pngs = []

            try:
                tg_res = tg_notifier.send_test_latest_report(
                    config,
                    summary="\n".join(lines),
                    log_paths=[LOG_PATH, hook_log_path],
                    screenshot_paths=fresh_pngs,
                    proxy="",
                )
                logger.info("Test-latest Telegram report sent: %s", tg_res)
            except Exception as exc:
                logger.warning("Failed to send test-latest Telegram report: %s", exc)


def run_monitor() -> int:
    """Main polling loop."""
    logger = setup_logging()

    # Single-shot test mode: publish comment on latest existing video and exit.
    test_latest = (
        "--test-latest" in sys.argv
        or os.environ.get("TEST_LATEST_ONCE", "").strip().lower() in ("1", "true", "yes", "on")
    )
    if test_latest:
        return run_test_latest(logger)

    mutex = acquire_single_instance_mutex()
    if os.name == "nt" and mutex is None:
        logger.info("Another monitor instance is already running. Exiting.")
        return 0

    if not CONFIG_PATH.exists():
        logger.error("Missing config.json at %s", CONFIG_PATH)
        return 1

    try:
        maintenance.run_maintenance(BASE_DIR)
    except Exception as exc:
        logger.warning("Initial maintenance failed: %s", exc)
    last_maintenance_ts = time.monotonic()

    config = load_config()
    targets = resolve_targets(config)
    if not targets:
        logger.error("No targets or username configured in config.json.")
        if not config.get("server_mode", False):
            show_windows_toast(
                "TikTok Monitor не настроен",
                "Укажите username или targets в config.json",
                logger,
            )
        return 1

    if os.name != "nt":
        pm = proxy_manager.ProxyManager([])
        owns_forwarder = False
    else:
        pm = proxy_manager.ProxyManager.from_config(config)
        owns_forwarder = False
        proxy_port = int(config.get("proxy_forwarder_port", pm.local_port) or 18080)
        owns_forwarder = _ensure_forwarder_running(pm, proxy_port, owns_forwarder, logger)

    cdp_port = int(config.get("cdp_port", 9222) or 9222)
    cdp_url = f"http://127.0.0.1:{cdp_port}"
    fast_interval = max(
        1.0,
        float(
            config.get("poll_interval_seconds")
            or config.get("fast_poll_interval_seconds", 2.0)
            or 2.0
        ),
    )
    in_gha = os.environ.get("GITHUB_ACTIONS", "").strip().lower() in ("1", "true", "yes")
    poller = fast_poller.FastPoller(
        cdp_url=cdp_url,
        poll_interval=fast_interval,
        fallback_fetcher=fetch_recent_videos,
        prefer_fallback=in_gha,
    )

    tg_bot = tg_notifier.TelegramBotHandler(CONFIG_PATH, cdp_url=cdp_url)
    tg_bot.start_background()

    primary_username = targets[0]["username"]
    with _state_lock():
        initial_state = migrate_state(_load_state_unlocked(), primary_username)
        _save_state_unlocked(initial_state)

    target_summary = ", ".join(f"@{t['username']}" for t in targets)
    logger.info(
        "Started silent monitor for %s (cdp=%s, fast_interval=%ss)",
        target_summary,
        cdp_url,
        fast_interval,
    )

    last_session_check_ts = 0.0
    loop_start_ts = time.monotonic()
    try:
        max_runtime_sec = float(os.environ.get("MONITOR_MAX_RUNTIME_SECONDS", "0") or 0)
    except ValueError:
        max_runtime_sec = 0.0

    try:
        while True:
            if max_runtime_sec > 0 and (time.monotonic() - loop_start_ts) >= max_runtime_sec:
                logger.info("Reached MONITOR_MAX_RUNTIME_SECONDS=%.0fs; exiting cleanly.", max_runtime_sec)
                break
            # Hot-reload config.json so /target, /text, and dashboard changes apply live.
            try:
                fresh_config = load_config()
                if isinstance(fresh_config, dict):
                    config = fresh_config
            except Exception as exc:
                logger.warning("Failed to reload config.json: %s", exc)

            new_targets = resolve_targets(config)
            if new_targets:
                targets = new_targets
                primary_username = targets[0]["username"]

            configured_proxies = [] if os.name != "nt" else proxy_manager.resolve_proxies(config)
            if configured_proxies != pm.proxies:
                _update_pm_proxies(pm, configured_proxies)
                if os.name == "nt":
                    proxy_port = int(
                        config.get("proxy_forwarder_port", pm.local_port) or 18080
                    )
                    owns_forwarder = _ensure_forwarder_running(
                        pm, proxy_port, owns_forwarder, logger
                    )

            interval = max(3, int(config.get("check_interval_seconds", 8)))
            jitter = max(0, int(config.get("jitter_seconds", 2)))
            fast_interval = max(
                1.0,
                float(
                    config.get("poll_interval_seconds")
                    or config.get("fast_poll_interval_seconds", 2.0)
                    or 2.0
                ),
            )
            cookiefile = str(config.get("cookiefile", "")).strip()
            effective_proxy = _get_effective_proxy(pm)

            for idx, target in enumerate(targets):
                t_user = target["username"]
                t_sec_uid = target.get("sec_uid", "")
                if idx > 0:
                    max_target_jitter = min(1.5, max(0.3, float(jitter)))
                    time.sleep(random.uniform(0.3, max_target_jitter))

                try:
                    videos = poller.fetch_recent_videos(
                        t_user,
                        limit=5,
                        sec_uid=t_sec_uid,
                        cookiefile=cookiefile,
                        proxy="",
                    )
                    pm.record_success()
                    if videos:
                        new_videos, initialized = _record_polled_videos(
                            t_user, primary_username, videos
                        )
                        if initialized:
                            logger.info(
                                "Initialized baseline with %d existing videos for @%s.",
                                len(videos),
                                t_user,
                            )
                        elif new_videos:
                            detect_ts = time.monotonic()
                            for vid in new_videos:
                                notify_new_video(
                                    t_user,
                                    vid["url"],
                                    config,
                                    logger,
                                    proxy_override=effective_proxy,
                                    detected_at=detect_ts,
                                    follow_up_tg=True,
                                )
                except Exception as exc:
                    logger.warning("Check failed for @%s: %s", t_user, exc)
                    if proxy_manager.is_proxy_or_network_error(exc):
                        pm.record_failure(exc)
                        effective_proxy = _get_effective_proxy(pm)

            now_ts = time.monotonic()
            if now_ts - last_session_check_ts >= SESSION_CHECK_INTERVAL_SEC:
                last_session_check_ts = now_ts
                try:
                    _run_periodic_session_check(poller, cdp_url, config, logger)
                except Exception as exc:
                    logger.warning("Periodic session check failed: %s", exc)

            if now_ts - last_maintenance_ts >= MAINTENANCE_INTERVAL_SEC:
                last_maintenance_ts = now_ts
                try:
                    maintenance.run_maintenance(BASE_DIR)
                except Exception as exc:
                    logger.warning("Periodic maintenance failed: %s", exc)

            if poller.last_source == "cdp":
                sleep_time = fast_interval + random.uniform(
                    0, min(1.0, float(jitter))
                )
            else:
                sleep_time = interval + random.uniform(0, min(2.0, float(jitter)))
            time.sleep(sleep_time)
    except KeyboardInterrupt:
        logger.info("Monitor stopped by KeyboardInterrupt.")
        return 0
    finally:
        tg_bot.stop()
        poller.close()
        if owns_forwarder:
            pm.stop_forwarder()


if __name__ == "__main__":
    sys.exit(run_monitor())
