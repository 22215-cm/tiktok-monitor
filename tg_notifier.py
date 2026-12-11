"""Telegram notifications and interactive bot command handler for tiktok_monitor."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
HOOK_LOG_PATH = BASE_DIR / "hook.log"
MONITOR_LOG_PATH = BASE_DIR / "monitor.log"
STATE_PATH = BASE_DIR / "state.json"
TIKTOK_STATE_PATH = BASE_DIR / "tiktok_state.json"
COOKIES_TXT_PATH = BASE_DIR / "cookies.txt"
DEFAULT_CDP_URL = "http://127.0.0.1:9222"


def normalize_username(raw: str) -> str:
    """Extract clean TikTok username from handle or profile URL."""
    value = str(raw or "").strip()
    if "tiktok.com/" in value:
        parsed = urllib.parse.urlparse(value)
        for part in parsed.path.split("/"):
            if part.startswith("@"):
                value = part
                break
    return value.lstrip("@").split("?")[0].strip()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON via a unique temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path.write_text(payload, encoding="utf-8")
    last_err: OSError | None = None
    for _ in range(5):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.05)
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    if last_err is not None:
        raise last_err


def _load_json_dict(path: Path) -> dict[str, Any]:
    """Load a JSON object from path, returning {} if missing or invalid."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def is_configured(config: dict[str, Any]) -> bool:
    """Return True iff both telegram_bot_token and telegram_chat_id are non-empty."""
    token = str(config.get("telegram_bot_token", "")).strip()
    chat_id = str(config.get("telegram_chat_id", "")).strip()
    return bool(token and chat_id)


def _has_bot_token(config: dict[str, Any]) -> bool:
    """Return True iff telegram_bot_token is non-empty."""
    return bool(str(config.get("telegram_bot_token", "")).strip())


def _open_url(req: urllib.request.Request, *, proxy: str = "", timeout: float = 10.0):
    """Open URL with optional HTTP/HTTPS proxy."""
    proxy_clean = str(proxy or "").strip()
    if proxy_clean:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_clean, "https": proxy_clean})
        )
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def read_latest_hook_result(
    hook_log_path: Path = HOOK_LOG_PATH, video_url: str = ""
) -> str:
    """Extract the most recent relevant SUCCESS/ERROR status line from hook.log."""
    if not hook_log_path.exists():
        return ""
    try:
        lines = hook_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""

    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if not non_empty:
        return ""

    search_slice = non_empty
    target = video_url.strip()
    if target:
        last_idx = -1
        for idx, line in enumerate(non_empty):
            if target in line:
                last_idx = idx
        if last_idx != -1:
            search_slice = non_empty[last_idx:]

    for line in reversed(search_slice):
        if "SUCCESS:" in line or "SHADOW_FILTERED:" in line or "ERROR:" in line or "CRITICAL:" in line:
            return line
    for line in reversed(non_empty):
        if "SUCCESS:" in line or "SHADOW_FILTERED:" in line or "ERROR:" in line or "CRITICAL:" in line:
            return line
    return non_empty[-1]


def format_video_notification(
    username: str,
    video_url: str,
    reaction_time_sec: float | None = None,
    hook_result: str = "",
) -> str:
    """Format Telegram notification for a newly detected TikTok video."""
    clean_user = normalize_username(username) or username.strip()
    lines = [
        f"Новое видео у @{clean_user}",
        f"Ссылка: {video_url}",
    ]
    if reaction_time_sec is not None:
        lines.append(f"Время реакции: {reaction_time_sec:.2f} сек")
    if hook_result.strip():
        lines.append(f"Автозаполнение: {hook_result.strip()}")
    return "\n".join(lines)


def send_message(
    token: str,
    chat_id: str,
    text: str,
    *,
    proxy: str = "",
    timeout: float = 10.0,
) -> bool:
    """Send a Telegram text message. Safe no-op returning False when unconfigured."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid:
        return False

    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": cid, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with _open_url(req, proxy=proxy, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read()
            if status != 200:
                return False
            if body:
                try:
                    parsed = json.loads(body.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        return False
                except json.JSONDecodeError:
                    pass
            return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def send_photo(
    token: str,
    chat_id: str,
    image_bytes: bytes,
    *,
    caption: str = "",
    proxy: str = "",
    timeout: float = 15.0,
) -> bool:
    """Send a PNG photo via Telegram sendPhoto multipart/form-data. Safe no-op when unconfigured."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid or not image_bytes:
        return False

    boundary = f"----TikTokMonitorBoundary{os.getpid()}{int(time.time() * 1000)}"
    parts: list[bytes] = []

    def _add_field(name: str, value: str) -> None:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    _add_field("chat_id", cid)
    if caption.strip():
        _add_field("caption", caption.strip())

    parts.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="photo"; filename="screenshot.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode("utf-8")
        + image_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"https://api.telegram.org/bot{tok}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with _open_url(req, proxy=proxy, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            resp_body = resp.read()
            if status != 200:
                return False
            if resp_body:
                try:
                    parsed = json.loads(resp_body.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        return False
                except json.JSONDecodeError:
                    pass
            return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def send_document(
    token: str,
    chat_id: str,
    file_bytes: bytes,
    *,
    filename: str = "document.txt",
    caption: str = "",
    content_type: str = "application/octet-stream",
    proxy: str = "",
    timeout: float = 20.0,
) -> bool:
    """Send a file via Telegram sendDocument multipart/form-data. Safe no-op when unconfigured."""
    tok = str(token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid or not file_bytes:
        return False

    safe_name = os.path.basename(str(filename or "document.txt").strip()) or "document.txt"
    boundary = f"----TikTokMonitorDocBoundary{os.getpid()}{int(time.time() * 1000)}"
    parts: list[bytes] = []

    def _add_field(name: str, value: str) -> None:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    _add_field("chat_id", cid)
    if caption.strip():
        _add_field("caption", caption.strip()[:1024])

    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"https://api.telegram.org/bot{tok}/sendDocument"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with _open_url(req, proxy=proxy, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            resp_body = resp.read()
            if status != 200:
                return False
            if resp_body:
                try:
                    parsed = json.loads(resp_body.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        return False
                except json.JSONDecodeError:
                    pass
            return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def send_test_latest_report(
    config: dict[str, Any],
    *,
    summary: str,
    log_paths: list[Path] | None = None,
    screenshot_paths: list[Path] | None = None,
    proxy: str = "",
) -> dict[str, Any]:
    """Send test-latest summary, log files, and fresh error screenshots directly to Telegram."""
    result: dict[str, Any] = {
        "message_sent": False,
        "documents_sent": [],
        "photos_sent": [],
    }
    if not is_configured(config):
        return result

    token = str(config.get("telegram_bot_token", "")).strip()
    chat_id = str(config.get("telegram_chat_id", "")).strip()
    effective_proxy = str(proxy or "").strip()

    result["message_sent"] = send_message(
        token,
        chat_id,
        str(summary or "").strip()[:4000] or "TEST_LATEST_ONCE completed.",
        proxy=effective_proxy,
        timeout=15.0,
    )

    max_doc_bytes = 49 * 1024 * 1024
    for path in log_paths or []:
        try:
            p = Path(path)
            if not p.is_file():
                continue
            data = p.read_bytes()
            if not data:
                continue
            if len(data) > max_doc_bytes:
                data = data[-max_doc_bytes:]
            if send_document(
                token,
                chat_id,
                data,
                filename=p.name,
                caption=p.name,
                content_type="text/plain; charset=utf-8",
                proxy=effective_proxy,
            ):
                result["documents_sent"].append(p.name)
        except OSError:
            continue

    for path in screenshot_paths or []:
        try:
            p = Path(path)
            if not p.is_file():
                continue
            data = p.read_bytes()
            if not data:
                continue
            if send_photo(
                token,
                chat_id,
                data,
                caption=p.name,
                proxy=effective_proxy,
            ):
                result["photos_sent"].append(p.name)
        except OSError:
            continue

    return result


def _resolve_effective_proxy(config: dict[str, Any]) -> str:
    """Resolve effective proxy: prefer active local forwarder, then proxies_list/proxy."""
    candidates: list[str] = []
    plist = config.get("proxies_list")
    if isinstance(plist, list):
        for item in plist:
            val = str(item or "").strip()
            if val and val not in candidates:
                candidates.append(val)
    legacy_proxy = str(config.get("proxy", "")).strip()
    if legacy_proxy and legacy_proxy not in candidates:
        candidates.append(legacy_proxy)

    if not candidates:
        return ""

    try:
        proxy_port = int(config.get("proxy_forwarder_port", 18080) or 18080)
    except (TypeError, ValueError):
        proxy_port = 18080
    if _is_port_open("127.0.0.1", proxy_port):
        return f"http://127.0.0.1:{proxy_port}"
    return candidates[0]


def notify_new_video_result(
    config: dict[str, Any],
    username: str,
    video_url: str,
    *,
    reaction_time_sec: float | None = None,
    hook_log_path: Path = HOOK_LOG_PATH,
    proxy: str | None = None,
) -> bool:
    """Send rich Telegram notification including link, reaction time, and hook.log outcome."""
    if not is_configured(config):
        return False
    token = str(config.get("telegram_bot_token", "")).strip()
    chat_id = str(config.get("telegram_chat_id", "")).strip()
    hook_result = read_latest_hook_result(hook_log_path, video_url=video_url)
    message = format_video_notification(
        username=username,
        video_url=video_url,
        reaction_time_sec=reaction_time_sec,
        hook_result=hook_result,
    )
    if proxy is None:
        effective_proxy = _resolve_effective_proxy(config)
    else:
        effective_proxy = str(proxy).strip()
    return send_message(token, chat_id, message, proxy=effective_proxy)


def capture_edge_screenshot(cdp_url: str = DEFAULT_CDP_URL) -> bytes:
    """Connect to running Edge via CDP and capture PNG screenshot bytes of active page."""
    from playwright.sync_api import sync_playwright

    browser = None
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        try:
            pages = [pg for ctx in browser.contexts for pg in ctx.pages]
            if not pages:
                raise RuntimeError("Нет открытых вкладок в Edge CDP")
            target_page = next(
                (pg for pg in pages if getattr(pg, "url", "") not in ("", "about:blank")),
                pages[0],
            )
            return target_page.screenshot(type="png")
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass


def resolve_sec_uid(username: str, proxy: str = "") -> str:
    """Resolve TikTok sec_uid via yt-dlp non-fatally (returns '' on failure)."""
    clean_user = normalize_username(username)
    if not clean_user:
        return ""
    try:
        import yt_dlp

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "playlist_items": "1-1",
            "skip_download": True,
        }
        if proxy.strip():
            ydl_opts["proxy"] = proxy.strip()

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(
                f"https://www.tiktok.com/@{clean_user}", download=False
            )
        if not isinstance(info, dict):
            return ""
        for key in ("sec_uid", "channel_id", "uploader_id"):
            val = str(info.get(key) or "").strip()
            if val.startswith("MS4w"):
                return val
        entries = info.get("entries") or []
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                for key in ("sec_uid", "channel_id", "uploader_id"):
                    val = str(entry.get(key) or "").strip()
                    if val.startswith("MS4w"):
                        return val
    except Exception:
        return ""
    return ""


def _is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _default_status(config: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    cdp_port = int(config.get("cdp_port", 9222) or 9222)
    proxy_port = int(config.get("proxy_forwarder_port", 18080) or 18080)
    targets_raw = config.get("targets")
    targets: list[str] = []
    if isinstance(targets_raw, list):
        for item in targets_raw:
            if isinstance(item, dict):
                u = normalize_username(str(item.get("username", "")))
                if u:
                    targets.append(f"@{u}")
    if not targets:
        u = normalize_username(str(config.get("username", "")))
        if u:
            targets.append(f"@{u}")

    session_ok = False
    state_file = base_dir / "tiktok_state.json"
    if state_file.exists():
        state_data = _load_json_dict(state_file)
        now = time.time()
        for cookie in state_data.get("cookies", []):
            if not isinstance(cookie, dict):
                continue
            if cookie.get("name") in ("sessionid", "sid_tt") and cookie.get("value"):
                exp = cookie.get("expires", -1)
                if exp in (-1, None) or float(exp) > now:
                    session_ok = True
                    break

    return {
        "cdp_port": cdp_port,
        "cdp_port_open": _is_port_open("127.0.0.1", cdp_port),
        "proxy_port": proxy_port,
        "proxy_port_open": _is_port_open("127.0.0.1", proxy_port),
        "session_ok": session_ok,
        "targets": targets,
        "comment_text": str(config.get("comment_text", "")),
    }


def _update_targets_list(
    config: dict[str, Any], username: str, sec_uid: str
) -> list[dict[str, str]]:
    existing = config.get("targets")
    if isinstance(existing, list) and existing:
        updated: list[dict[str, str]] = []
        replaced_primary = False
        for item in existing:
            if not isinstance(item, dict):
                continue
            if not replaced_primary:
                updated.append({"username": username, "sec_uid": sec_uid})
                replaced_primary = True
            else:
                u = normalize_username(str(item.get("username", "")))
                if u and u != username:
                    updated.append(
                        {"username": u, "sec_uid": str(item.get("sec_uid", "")).strip()}
                    )
        if updated:
            return updated
    return [{"username": username, "sec_uid": sec_uid}]


class TelegramBotHandler:
    """Interactive Telegram bot command handler and background poller."""

    def __init__(
        self,
        config_path: Path = CONFIG_PATH,
        *,
        cdp_url: str = DEFAULT_CDP_URL,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        screenshot_provider: Callable[[], bytes] | None = None,
        sec_uid_resolver: Callable[[str], str] | None = None,
        proxy_provider: Callable[[dict[str, Any]], str] | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.cdp_url = cdp_url
        self.status_provider = status_provider
        self.screenshot_provider = screenshot_provider
        self.sec_uid_resolver = sec_uid_resolver
        self.proxy_provider = proxy_provider
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _get_effective_proxy(self, config: dict[str, Any]) -> str:
        if self.proxy_provider is not None:
            return str(self.proxy_provider(config) or "").strip()
        return _resolve_effective_proxy(config)

    def _load_config(self) -> dict[str, Any]:
        return _load_json_dict(self.config_path)

    def _format_status(self, config: dict[str, Any]) -> str:
        if self.status_provider is not None:
            info = self.status_provider()
        else:
            info = _default_status(config, self.config_path.parent)

        targets = info.get("targets") or []
        if isinstance(targets, list):
            targets_str = ", ".join(
                str(t.get("username") if isinstance(t, dict) else t) for t in targets
            ) or "не заданы"
        else:
            targets_str = str(targets)

        monitor_state = (
            "работает"
            if info.get("monitor_running")
            else ("неизвестно" if "monitor_running" not in info else "остановлен")
        )
        cdp_port = info.get("cdp_port", 9222)
        proxy_port = info.get("proxy_port", 18080)
        cdp_state = "открыт" if info.get("cdp_port_open") else "закрыт"
        proxy_state = "открыт" if info.get("proxy_port_open") else "закрыт"
        sess_raw = info.get("session")
        if isinstance(sess_raw, dict):
            sess_ok = bool(sess_raw.get("authenticated"))
        else:
            sess_ok = bool(info.get("session_ok"))
        sess_state = "активна" if sess_ok else "не подтверждена"

        lines = [
            "Статус tiktok_monitor:",
            f"- Монитор: {monitor_state}",
            f"- Edge CDP ({cdp_port}): {cdp_state}",
            f"- Прокси ({proxy_port}): {proxy_state}",
            f"- Сессия TikTok: {sess_state}",
            f"- Цели: {targets_str}",
        ]
        if info.get("comment_text"):
            lines.append(f"- Текст: {info['comment_text']}")
        return "\n".join(lines)

    def handle_command(self, text: str, chat_id: str) -> tuple[str, bytes | None]:
        """Handle an incoming Telegram bot command and return (reply_text, optional_png_bytes)."""
        config = self._load_config()
        allowed_chat_id = str(config.get("telegram_chat_id", "")).strip()
        if allowed_chat_id and str(chat_id).strip() != allowed_chat_id:
            return ("Доступ запрещён для этого chat_id.", None)

        raw = str(text or "").strip()
        if not raw:
            return ("Пустая команда. Доступно: /status, /target @username, /text <текст>, /screenshot", None)

        parts = raw.split(None, 1)
        cmd_raw = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""
        cmd = cmd_raw.split("@", 1)[0].lower()

        if cmd == "/status":
            return (self._format_status(config), None)

        if cmd == "/target":
            username = normalize_username(arg)
            if not username:
                return ("Использование: /target @username", None)

            proxy = self._get_effective_proxy(config)
            sec_uid = ""
            try:
                if self.sec_uid_resolver is not None:
                    sec_uid = str(self.sec_uid_resolver(username) or "").strip()
                else:
                    sec_uid = resolve_sec_uid(username, proxy=proxy)
            except Exception:
                sec_uid = ""

            config["username"] = username
            config["sec_uid"] = sec_uid
            config["targets"] = _update_targets_list(config, username, sec_uid)
            _atomic_write_json(self.config_path, config)
            suffix = f" (sec_uid: {sec_uid[:16]}...)" if sec_uid else " (sec_uid не получен)"
            return (f"Цель обновлена: @{username}{suffix}", None)

        if cmd == "/text":
            new_text = arg.strip()
            if not new_text:
                return ("Использование: /text <новый текст>", None)
            config["comment_text"] = new_text
            if "comment_variants" in config:
                config["comment_variants"] = [new_text]
            _atomic_write_json(self.config_path, config)
            return (f"Текст комментария обновлён: {new_text}", None)

        if cmd == "/screenshot":
            try:
                if self.screenshot_provider is not None:
                    png_bytes = self.screenshot_provider()
                else:
                    png_bytes = capture_edge_screenshot(self.cdp_url)
                if not png_bytes:
                    return ("Не удалось получить скриншот Edge (пустой результат).", None)
                return ("Скриншот активного окна Edge CDP", png_bytes)
            except Exception as exc:
                return (f"Ошибка снятия скриншота Edge: {exc}", None)

        return (
            "Доступные команды:\n"
            "/status — статус служб\n"
            "/target @username — сменить цель\n"
            "/text <текст> — сменить текст комментария\n"
            "/screenshot — скриншот окна Edge",
            None,
        )

    def poll_once(self, offset: int | None = None, *, timeout: float = 15.0) -> int | None:
        """Fetch updates once from Telegram getUpdates. No-op when bot token is empty."""
        config = self._load_config()
        token = str(config.get("telegram_bot_token", "")).strip()
        if not token:
            return offset

        params: dict[str, Any] = {"timeout": 1}
        if offset is not None:
            params["offset"] = offset
        query = urllib.parse.urlencode(params)
        url = f"https://api.telegram.org/bot{token}/getUpdates?{query}"
        req = urllib.request.Request(url, method="GET")
        proxy = self._get_effective_proxy(config)

        try:
            with _open_url(req, proxy=proxy, timeout=timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    return offset
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError):
            return offset

        if not isinstance(payload, dict) or not payload.get("ok"):
            return offset

        next_offset = offset
        for update in payload.get("result") or []:
            if not isinstance(update, dict):
                continue
            upd_id = update.get("update_id")
            if isinstance(upd_id, int):
                next_offset = upd_id + 1
            msg = update.get("message") or update.get("edited_message")
            if not isinstance(msg, dict):
                continue
            text = str(msg.get("text") or "").strip()
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id") if isinstance(chat, dict) else "").strip()
            if not text or not chat_id:
                continue

            reply_text, photo_bytes = self.handle_command(text, chat_id)
            fresh_cfg = self._load_config()
            fresh_token = str(fresh_cfg.get("telegram_bot_token", "")).strip() or token
            fresh_proxy = self._get_effective_proxy(fresh_cfg)
            if photo_bytes:
                send_photo(
                    fresh_token,
                    chat_id,
                    photo_bytes,
                    caption=reply_text,
                    proxy=fresh_proxy,
                )
            elif reply_text:
                send_message(fresh_token, chat_id, reply_text, proxy=fresh_proxy)

        return next_offset

    def start_background(self, poll_interval: float = 2.0) -> threading.Thread | None:
        """Start daemon polling thread iff telegram_bot_token is non-empty."""
        if not _has_bot_token(self._load_config()):
            return None
        if self._thread is not None and self._thread.is_alive():
            return self._thread

        self._stop_event.clear()

        def _loop() -> None:
            offset: int | None = None
            while not self._stop_event.is_set():
                offset = self.poll_once(offset=offset)
                self._stop_event.wait(poll_interval)

        self._thread = threading.Thread(target=_loop, daemon=True, name="tg_bot_poller")
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        """Signal background polling thread to stop."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
