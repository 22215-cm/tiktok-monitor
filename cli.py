"""Interactive CLI control center (Menu 1-8) for tiktok_monitor."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_CDP_PORT = 9222
DEFAULT_PROXY_PORT = 18080
DEFAULT_DASHBOARD_PORT = 8765
DEFAULT_EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
VIDEO_URL_RE = re.compile(r"https?://(?:www\.)?tiktok\.com/@[^/\s]+/video/\d+")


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


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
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


def is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    """Return True if TCP port is accepting connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_script_running(marker: str) -> bool:
    """Check if a Python script matching exact command-line marker is running."""
    if os.name != "nt":
        return False
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { ($_.Name -match '^python(w)?\\.exe$') -and "
        f"($_.CommandLine -like '*{marker}*') }} | "
        "Select-Object -First 1 -ExpandProperty ProcessId"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        return bool(proc.stdout.strip())
    except Exception:
        return False


def stop_processes_by_marker(process_type: str, marker: str) -> int:
    """Stop Windows processes matching exact marker ('python' or 'msedge')."""
    if os.name != "nt":
        return 0
    if process_type == "msedge":
        name_filter = "$_.Name -eq 'msedge.exe'"
    else:
        name_filter = "$_.Name -match '^python(w)?\\.exe$'"
    ps_cmd = (
        "$pids = Get-CimInstance Win32_Process | "
        f"Where-Object {{ ({name_filter}) -and ($_.CommandLine -like '*{marker}*') }} | "
        "Select-Object -ExpandProperty ProcessId; "
        "foreach ($p in $pids) { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue; Write-Output $p }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        stopped = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        return len(stopped)
    except Exception:
        return 0


def check_session_status(base_dir: Path = BASE_DIR) -> dict[str, Any]:
    """Lightweight check of TikTok session via tiktok_state.json, cookies.txt, or cdp_profile."""
    now = time.time()
    tiktok_state = base_dir / "tiktok_state.json"
    if tiktok_state.exists():
        data = _load_json_dict(tiktok_state)
        for c in data.get("cookies", []):
            if not isinstance(c, dict):
                continue
            if c.get("name") in ("sessionid", "sid_tt") and c.get("value"):
                exp = c.get("expires", -1)
                try:
                    if exp in (-1, None) or float(exp) > now:
                        return {"authenticated": True, "detail": "Активна (tiktok_state.json)"}
                except (TypeError, ValueError):
                    pass

    cookies_txt = base_dir / "cookies.txt"
    if cookies_txt.exists():
        try:
            for line in cookies_txt.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7 and parts[5] in ("sessionid", "sid_tt") and parts[6].strip():
                    try:
                        exp_val = int(float(parts[4]))
                    except ValueError:
                        exp_val = 0
                    if exp_val == 0 or exp_val > now:
                        return {"authenticated": True, "detail": "Активна (cookies.txt)"}
        except OSError:
            pass

    for rel in (
        Path("cdp_profile") / "Default" / "Network" / "Cookies",
        Path("cdp_profile") / "Default" / "Cookies",
    ):
        db = base_dir / rel
        try:
            if db.is_file() and db.stat().st_size > 0:
                return {"authenticated": True, "detail": "Cookies найдены в cdp_profile"}
        except OSError:
            pass

    return {"authenticated": False, "detail": "Сессия не найдена"}


def _resolve_python(base_dir: Path, *, windowless: bool = False) -> str:
    name = "pythonw.exe" if (windowless and os.name == "nt") else "python.exe"
    candidate = base_dir / ".venv" / "Scripts" / name
    if candidate.is_file():
        return str(candidate)
    if windowless and os.name == "nt":
        fallback = base_dir / ".venv" / "Scripts" / "python.exe"
        if fallback.is_file():
            return str(fallback)
    return sys.executable


def _resolve_edge_exe() -> Path | None:
    for candidate in DEFAULT_EDGE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _has_configured_proxies(config: dict[str, Any]) -> bool:
    plist = config.get("proxies_list")
    if isinstance(plist, list) and any(str(p).strip() for p in plist):
        return True
    return bool(str(config.get("proxy", "")).strip())


def _spawn_detached(cmd: list[str], cwd: Path, *, no_window: bool = True) -> subprocess.Popen:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        if no_window:
            flags |= CREATE_NO_WINDOW
        kwargs["creationflags"] = flags
    return subprocess.Popen(cmd, **kwargs)


def _ensure_proxy_daemon(config: dict[str, Any], base_dir: Path, *, force: bool = False) -> bool:
    proxy_port = int(config.get("proxy_forwarder_port", DEFAULT_PROXY_PORT) or DEFAULT_PROXY_PORT)
    if is_port_open("127.0.0.1", proxy_port):
        return True
    if not force and not _has_configured_proxies(config):
        return False

    py_exe = _resolve_python(base_dir, windowless=False)
    proxy_mgr = base_dir / "proxy_manager.py"
    if proxy_mgr.is_file():
        _spawn_detached([py_exe, str(proxy_mgr), "--daemon"], base_dir, no_window=True)
    else:
        ui_test = base_dir / "ui_autofill_test.py"
        if not ui_test.is_file() or not _has_configured_proxies(config):
            return False
        _spawn_detached([py_exe, str(ui_test), "--proxy-daemon"], base_dir, no_window=True)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if is_port_open("127.0.0.1", proxy_port):
            return True
        time.sleep(0.2)
    return is_port_open("127.0.0.1", proxy_port)


def _launch_edge_detached(
    config: dict[str, Any],
    base_dir: Path,
    *,
    initial_url: str = "https://www.tiktok.com/login",
) -> bool:
    cdp_port = int(config.get("cdp_port", DEFAULT_CDP_PORT) or DEFAULT_CDP_PORT)
    proxy_port = int(config.get("proxy_forwarder_port", DEFAULT_PROXY_PORT) or DEFAULT_PROXY_PORT)
    if is_port_open("127.0.0.1", cdp_port):
        return True

    edge_exe = _resolve_edge_exe()
    if edge_exe is None:
        raise FileNotFoundError("Microsoft Edge (msedge.exe) не найден")

    profile_dir = base_dir / "cdp_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    args = [
        str(edge_exe),
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if is_port_open("127.0.0.1", proxy_port):
        args.append(f"--proxy-server=http://127.0.0.1:{proxy_port}")
    args.append(initial_url)

    _spawn_detached(args, base_dir, no_window=False)
    return True


def resolve_sec_uid(username: str, proxy: str = "") -> str:
    """Resolve sec_uid via yt-dlp non-fatally (returns '' on error)."""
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


def _tail_lines(path: Path, n: int = 20) -> list[str]:
    if not path.exists():
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


def _default_test_url(base_dir: Path, config: dict[str, Any]) -> str:
    for log_name in ("hook.log", "monitor.log"):
        for line in reversed(_tail_lines(base_dir / log_name, 50)):
            m = VIDEO_URL_RE.search(line)
            if m:
                return m.group(0)
    targets = config.get("targets")
    if isinstance(targets, list):
        for item in targets:
            if isinstance(item, dict):
                u = normalize_username(str(item.get("username", "")))
                if u:
                    return f"https://www.tiktok.com/@{u}"
    u = normalize_username(str(config.get("username", "")))
    if u:
        return f"https://www.tiktok.com/@{u}"
    return "https://www.tiktok.com/"


def run_menu_action(
    choice: str,
    *,
    base_dir: Path = BASE_DIR,
    config_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    username: str | None = None,
    text: str | None = None,
    url: str | None = None,
    sec_uid_resolver: Callable[[str], str] | None = None,
) -> int:
    """Execute a single CLI menu option (1-8, 0 exit) and return exit code."""
    cfg_path = config_path or (base_dir / "config.json")
    config = _load_json_dict(cfg_path)
    cdp_port = int(config.get("cdp_port", DEFAULT_CDP_PORT) or DEFAULT_CDP_PORT)
    proxy_port = int(config.get("proxy_forwarder_port", DEFAULT_PROXY_PORT) or DEFAULT_PROXY_PORT)
    dash_port = int(config.get("dashboard_port", DEFAULT_DASHBOARD_PORT) or DEFAULT_DASHBOARD_PORT)
    sel = str(choice or "").strip()

    if sel == "0":
        output_fn("Выход.")
        return 0

    if sel == "1":
        mon_ok = is_script_running("monitor.pyw")
        wd_ok = is_script_running("watchdog.py")
        proxy_ok = is_port_open("127.0.0.1", proxy_port)
        cdp_ok = is_port_open("127.0.0.1", cdp_port)
        dash_ok = is_port_open("127.0.0.1", dash_port)
        sess = check_session_status(base_dir)
        output_fn("=== Статус служб tiktok_monitor ===")
        output_fn(f"1. Монитор (monitor.pyw): {'РАБОТАЕТ' if mon_ok else 'ОСТАНОВЛЕН'}")
        output_fn(f"2. Прокси ({proxy_port}):      {'ОТКРЫТ' if proxy_ok else 'ЗАКРЫТ'}")
        output_fn(f"3. Edge CDP ({cdp_port}):    {'ОТКРЫТ' if cdp_ok else 'ЗАКРЫТ'}")
        output_fn(f"4. Сессия TikTok:         {'АКТИВНА' if sess['authenticated'] else 'НЕТ СЕССИИ'} ({sess['detail']})")
        output_fn(f"5. Watchdog:              {'РАБОТАЕТ' if wd_ok else 'ОСТАНОВЛЕН'}")
        output_fn(f"6. Дашборд ({dash_port}):    {'ОТКРЫТ' if dash_ok else 'ЗАКРЫТ'}")
        return 0

    if sel == "2":
        if _has_configured_proxies(config):
            _ensure_proxy_daemon(config, base_dir)
        _launch_edge_detached(config, base_dir, initial_url="https://www.tiktok.com/login")
        output_fn(
            f"Edge CDP запущен в отдельном процессе (порт {cdp_port}, профиль cdp_profile) на странице входа TikTok."
        )
        return 0

    if sel == "3":
        raw_user = username if username is not None else input_fn("Введите @username цели: ")
        clean_user = normalize_username(raw_user)
        if not clean_user:
            output_fn("Ошибка: имя пользователя не может быть пустым.")
            return 1
        proxy = str(config.get("proxy", "")).strip()
        sec_uid = ""
        try:
            if sec_uid_resolver is not None:
                sec_uid = str(sec_uid_resolver(clean_user) or "").strip()
            else:
                sec_uid = resolve_sec_uid(clean_user, proxy=proxy)
        except Exception:
            sec_uid = ""

        config["username"] = clean_user
        config["sec_uid"] = sec_uid
        existing_targets = config.get("targets")
        new_targets = [{"username": clean_user, "sec_uid": sec_uid}]
        if isinstance(existing_targets, list):
            for item in existing_targets[1:]:
                if isinstance(item, dict):
                    other = normalize_username(str(item.get("username", "")))
                    if other and other != clean_user:
                        new_targets.append(
                            {"username": other, "sec_uid": str(item.get("sec_uid", "")).strip()}
                        )
        config["targets"] = new_targets
        _atomic_write_json(cfg_path, config)
        output_fn(
            f"Цель обновлена: @{clean_user}"
            + (f" (sec_uid: {sec_uid})" if sec_uid else " (sec_uid не определён)")
        )
        return 0

    if sel == "4":
        raw_text = text if text is not None else input_fn("Введите новый текст комментария (или spintax): ")
        new_text = str(raw_text or "").strip()
        if not new_text:
            output_fn("Ошибка: текст комментария не может быть пустым.")
            return 1
        config["comment_text"] = new_text
        if "comment_variants" in config:
            config["comment_variants"] = [new_text]
        _atomic_write_json(cfg_path, config)
        output_fn(f"Текст комментария обновлён: {new_text}")
        return 0

    if sel == "5":
        script_path = base_dir / "ui_autofill_test.py"
        if not script_path.is_file():
            output_fn(f"Ошибка: не найден {script_path}")
            return 1
        default_url = _default_test_url(base_dir, config)
        if url is not None:
            target_url = url.strip() or default_url
        else:
            entered = input_fn(f"URL видео [{default_url}]: ").strip()
            target_url = entered or default_url
        py_exe = _resolve_python(base_dir, windowless=False)
        output_fn(f"Запуск тестового прогона: {target_url}")
        proc = subprocess.run([py_exe, str(script_path), target_url], cwd=str(base_dir))
        output_fn(f"Тестовый прогон завершён с кодом: {proc.returncode}")
        return int(proc.returncode)

    if sel == "6":
        if (base_dir / "proxy_manager.py").is_file() or _has_configured_proxies(config):
            _ensure_proxy_daemon(config, base_dir, force=(base_dir / "proxy_manager.py").is_file())
        if not is_port_open("127.0.0.1", cdp_port):
            _launch_edge_detached(config, base_dir, initial_url="about:blank")

        py_win = _resolve_python(base_dir, windowless=True)
        py_con = _resolve_python(base_dir, windowless=False)

        if (base_dir / "monitor.pyw").is_file() and not is_script_running("monitor.pyw"):
            _spawn_detached([py_win, str(base_dir / "monitor.pyw")], base_dir, no_window=True)
        if (base_dir / "watchdog.py").is_file() and not is_script_running("watchdog.py"):
            _spawn_detached([py_win, str(base_dir / "watchdog.py")], base_dir, no_window=True)
        if (base_dir / "dashboard.py").is_file() and not is_port_open("127.0.0.1", dash_port):
            _spawn_detached([py_con, str(base_dir / "dashboard.py")], base_dir, no_window=True)

        output_fn(
            f"Фоновые службы запущены (прокси {proxy_port}, Edge CDP {cdp_port}, monitor.pyw, watchdog.py, дашборд http://127.0.0.1:{dash_port})."
        )
        return 0

    if sel == "7":
        # Stop watchdog FIRST so it cannot respawn stopped services.
        wd_cnt = stop_processes_by_marker("python", "watchdog.py")
        mon_cnt = stop_processes_by_marker("python", "monitor.pyw")
        px_cnt = stop_processes_by_marker("python", "proxy_manager.py")
        px_legacy_cnt = stop_processes_by_marker("python", "--proxy-daemon")
        dash_cnt = stop_processes_by_marker("python", "dashboard.py")
        edge_cnt = stop_processes_by_marker("msedge", f"--remote-debugging-port={cdp_port}")
        output_fn(
            "Остановлены процессы: "
            f"watchdog={wd_cnt}, monitor={mon_cnt}, proxy={px_cnt + px_legacy_cnt}, "
            f"dashboard={dash_cnt}, edge_cdp={edge_cnt}."
        )
        return 0

    if sel == "8":
        for log_name in ("monitor.log", "hook.log", "watchdog.log"):
            output_fn(f"=== {log_name} (последние 20 строк) ===")
            lines = _tail_lines(base_dir / log_name, 20)
            if not lines:
                output_fn("(файл отсутствует или пуст)")
            else:
                for ln in lines:
                    output_fn(ln)
        return 0

    output_fn(f"Неизвестный пункт меню: {sel}")
    return 1


def print_menu(output_fn: Callable[[str], None] = print) -> None:
    output_fn("\n=== TikTok Monitor — Центр управления ===")
    output_fn("1) Статус всех служб (Монитор, Прокси 18080, Edge CDP 9222, Сессия)")
    output_fn("2) Открыть Edge для ручного логина")
    output_fn("3) Сменить целевой @username (с авто-получением sec_uid)")
    output_fn("4) Сменить текст комментария в config.json")
    output_fn("5) Запустить тестовый прогон ui_autofill_test.py")
    output_fn("6) Запустить всё в фоне")
    output_fn("7) Остановить все процессы")
    output_fn("8) Показать последние логи (monitor.log, hook.log, watchdog.log)")
    output_fn("0) Выход")


def clear_screen() -> None:
    """Clear the terminal screen."""
    os.system("cls" if os.name == "nt" else "clear")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TikTok Monitor CLI Control Center")
    parser.add_argument("--choice", help="Execute menu option 0-8 non-interactively")
    parser.add_argument("--username", help="Username for choice 3")
    parser.add_argument("--text", help="Comment text for choice 4")
    parser.add_argument("--url", help="Video URL for choice 5")
    args = parser.parse_args(argv)

    if args.choice is not None:
        return run_menu_action(
            args.choice,
            username=args.username,
            text=args.text,
            url=args.url,
        )

    while True:
        clear_screen()
        print_menu()
        try:
            sel = input("Выберите пункт (0-8): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nВыход.")
            return 0
        clear_screen()
        rc = run_menu_action(sel)
        if sel == "0":
            return rc
        try:
            input("\nНажмите Enter, чтобы вернуться в меню...")
        except (EOFError, KeyboardInterrupt):
            print("\nВыход.")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
