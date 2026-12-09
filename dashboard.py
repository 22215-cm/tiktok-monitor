"""Lightweight local web dashboard (127.0.0.1:8765) for tiktok_monitor."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_CDP_PORT = 9222
DEFAULT_PROXY_PORT = 18080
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
    """Return True if host:port accepts TCP connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_MONITOR_PROBE_LOCK = threading.Lock()
_MONITOR_PROBE_CACHE: dict[str, tuple[float, bool]] = {}
_MONITOR_PROBE_TTL_SEC = 1.0


def clear_status_cache() -> None:
    """Clear cached monitor process probe results."""
    with _MONITOR_PROBE_LOCK:
        _MONITOR_PROBE_CACHE.clear()


def _probe_monitor_process(script_marker: str = "monitor.pyw") -> bool:
    if os.name != "nt":
        return False
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { ($_.Name -match '^python(w)?\\.exe$') -and "
        f"($_.CommandLine -like '*{script_marker}*') }} | "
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


def is_monitor_running(
    script_marker: str = "monitor.pyw", *, use_cache: bool = True
) -> bool:
    """Check whether monitor.pyw is running via exact marker with singleflight+TTL cache."""
    if os.name != "nt":
        return False
    if not use_cache:
        return _probe_monitor_process(script_marker)
    with _MONITOR_PROBE_LOCK:
        now = time.monotonic()
        cached = _MONITOR_PROBE_CACHE.get(script_marker)
        if cached is not None and (now - cached[0]) < _MONITOR_PROBE_TTL_SEC:
            return cached[1]
        result = _probe_monitor_process(script_marker)
        _MONITOR_PROBE_CACHE[script_marker] = (time.monotonic(), result)
        return result


def tail_lines(path: Path, max_lines: int = 20) -> list[str]:
    """Read up to the last max_lines lines of a text file safely."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if max_lines <= 0:
        return []
    return lines[-max_lines:]


def resolve_targets(config: dict[str, Any]) -> list[dict[str, str]]:
    """Resolve targets list with backward compatibility for legacy username/sec_uid."""
    raw_targets = config.get("targets")
    targets: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(raw_targets, list):
        for item in raw_targets:
            if not isinstance(item, dict):
                continue
            uname = normalize_username(str(item.get("username", "")))
            if not uname or uname == "TARGET_USERNAME_HERE" or uname in seen:
                continue
            seen.add(uname)
            targets.append(
                {"username": uname, "sec_uid": str(item.get("sec_uid", "")).strip()}
            )
    if not targets:
        uname = normalize_username(str(config.get("username", "")))
        if uname and uname != "TARGET_USERNAME_HERE":
            targets.append(
                {"username": uname, "sec_uid": str(config.get("sec_uid", "")).strip()}
            )
    return targets


def check_lightweight_session_status(base_dir: Path = BASE_DIR) -> dict[str, Any]:
    """Lightweight session check using tiktok_state.json, cookies.txt, or cdp_profile."""
    now = time.time()
    tiktok_state = base_dir / "tiktok_state.json"
    if tiktok_state.exists():
        data = _load_json_dict(tiktok_state)
        for cookie in data.get("cookies", []):
            if not isinstance(cookie, dict):
                continue
            if cookie.get("name") in ("sessionid", "sid_tt") and cookie.get("value"):
                exp = cookie.get("expires", -1)
                try:
                    if exp in (-1, None) or float(exp) > now:
                        return {
                            "authenticated": True,
                            "source": "tiktok_state.json",
                            "detail": "Активна (tiktok_state.json)",
                        }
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
                        return {
                            "authenticated": True,
                            "source": "cookies.txt",
                            "detail": "Активна (cookies.txt)",
                        }
        except OSError:
            pass

    for rel in (
        Path("cdp_profile") / "Default" / "Network" / "Cookies",
        Path("cdp_profile") / "Default" / "Cookies",
    ):
        db_path = base_dir / rel
        try:
            if db_path.is_file() and db_path.stat().st_size > 0:
                return {
                    "authenticated": True,
                    "source": "cdp_profile",
                    "detail": "Cookies найдены в cdp_profile",
                }
        except OSError:
            pass

    return {
        "authenticated": False,
        "source": "none",
        "detail": "Сессия не обнаружена",
    }


def collect_status(
    base_dir: Path = BASE_DIR, config_path: Path | None = None
) -> dict[str, Any]:
    """Collect lightweight status dictionary for dashboard HTML and /api/status."""
    cfg_path = config_path or (base_dir / "config.json")
    config = _load_json_dict(cfg_path)
    cdp_port = int(config.get("cdp_port", DEFAULT_CDP_PORT) or DEFAULT_CDP_PORT)
    proxy_port = int(config.get("proxy_forwarder_port", DEFAULT_PROXY_PORT) or DEFAULT_PROXY_PORT)
    targets = resolve_targets(config)
    primary_target = targets[0]["username"] if targets else ""

    return {
        "monitor_running": is_monitor_running("monitor.pyw"),
        "cdp_port": cdp_port,
        "cdp_port_open": is_port_open("127.0.0.1", cdp_port),
        "proxy_port": proxy_port,
        "proxy_port_open": is_port_open("127.0.0.1", proxy_port),
        "session": check_lightweight_session_status(base_dir),
        "targets": targets,
        "current_target": primary_target,
        "comment_text": str(config.get("comment_text", "")),
        "monitor_log_tail": tail_lines(base_dir / "monitor.log", 20),
        "hook_log_tail": tail_lines(base_dir / "hook.log", 20),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _resolve_python_exe(base_dir: Path) -> str:
    venv_py = base_dir / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _resolve_edge_exe() -> Path | None:
    for candidate in DEFAULT_EDGE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _pick_default_video_url(base_dir: Path, config: dict[str, Any]) -> str:
    for log_name in ("hook.log", "monitor.log"):
        lines = tail_lines(base_dir / log_name, 50)
        for line in reversed(lines):
            m = VIDEO_URL_RE.search(line)
            if m:
                return m.group(0)
    targets = resolve_targets(config)
    if targets:
        return f"https://www.tiktok.com/@{targets[0]['username']}"
    return "https://www.tiktok.com/"


def trigger_test_e2e(
    video_url: str = "",
    *,
    base_dir: Path = BASE_DIR,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Launch ui_autofill_test.py asynchronously and return launch info."""
    cfg_path = config_path or (base_dir / "config.json")
    config = _load_json_dict(cfg_path)
    script_path = base_dir / "ui_autofill_test.py"
    if not script_path.is_file():
        raise FileNotFoundError(f"Не найден скрипт {script_path}")

    target_url = video_url.strip() or _pick_default_video_url(base_dir, config)
    py_exe = _resolve_python_exe(base_dir)
    hook_log = base_dir / "hook.log"
    popen_kwargs: dict[str, Any] = {
        "cwd": str(base_dir),
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = CREATE_NO_WINDOW

    with hook_log.open("a", encoding="utf-8") as fh:
        popen_kwargs["stdout"] = fh
        proc = subprocess.Popen([py_exe, str(script_path), target_url], **popen_kwargs)

    return {"ok": True, "url": target_url, "pid": proc.pid}


ALLOWED_BATS = (
    "control.bat",
    "login_edge.bat",
    "start_hidden.bat",
    "start_watchdog.bat",
    "stop_monitor.bat",
)


def launch_bat_script(
    bat_name: str = "control.bat",
    *,
    base_dir: Path = BASE_DIR,
) -> dict[str, Any]:
    """Launch one of the whitelisted workspace .bat scripts in a new console window."""
    name = str(bat_name or "").strip() or "control.bat"
    if name not in ALLOWED_BATS:
        raise ValueError(f"Недопустимый батник: {name}")
    bat_path = base_dir / name
    if not bat_path.is_file():
        raise FileNotFoundError(f"Не найден файл {bat_path}")

    popen_kwargs: dict[str, Any] = {"cwd": str(base_dir)}
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 1
        popen_kwargs["startupinfo"] = si
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        cmd = ["cmd.exe", "/c", str(bat_path)]
    else:
        cmd = ["sh", str(bat_path)]

    proc = subprocess.Popen(cmd, **popen_kwargs)
    return {"ok": True, "bat": name, "pid": proc.pid}


def _kill_edge_cdp_processes(cdp_port: int) -> None:
    """Kill ONLY msedge.exe processes launched with --remote-debugging-port=<cdp_port>."""
    if os.name != "nt":
        return
    marker = f"--remote-debugging-port={cdp_port}"
    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=8,
        creationflags=CREATE_NO_WINDOW,
    )


def restart_edge_cdp(
    *,
    base_dir: Path = BASE_DIR,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Restart only the Edge CDP instance on port 9222, pausing briefly for lock release."""
    cfg_path = config_path or (base_dir / "config.json")
    config = _load_json_dict(cfg_path)
    cdp_port = int(config.get("cdp_port", DEFAULT_CDP_PORT) or DEFAULT_CDP_PORT)
    proxy_port = int(config.get("proxy_forwarder_port", DEFAULT_PROXY_PORT) or DEFAULT_PROXY_PORT)

    _kill_edge_cdp_processes(cdp_port)
    time.sleep(0.7)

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
    args.append("about:blank")

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(args, **popen_kwargs)
    return {"ok": True, "cdp_port": cdp_port, "pid": proc.pid}


def _resolve_sec_uid_best_effort(username: str, proxy: str = "") -> str:
    try:
        import tg_notifier

        return tg_notifier.resolve_sec_uid(username, proxy=proxy)
    except Exception:
        return ""


def set_target_username(
    raw_username: str,
    *,
    config_path: Path = CONFIG_PATH,
    sec_uid_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Normalize username, resolve sec_uid non-fatally, and atomically update config.json."""
    username = normalize_username(raw_username)
    if not username:
        raise ValueError("Имя пользователя (username) не может быть пустым")

    config = _load_json_dict(config_path)
    proxy = str(config.get("proxy", "")).strip()
    sec_uid = ""
    try:
        if sec_uid_resolver is not None:
            sec_uid = str(sec_uid_resolver(username) or "").strip()
        else:
            sec_uid = _resolve_sec_uid_best_effort(username, proxy=proxy)
    except Exception:
        sec_uid = ""

    config["username"] = username
    config["sec_uid"] = sec_uid
    existing_targets = config.get("targets")
    new_targets: list[dict[str, str]] = [{"username": username, "sec_uid": sec_uid}]
    if isinstance(existing_targets, list):
        for item in existing_targets[1:]:
            if not isinstance(item, dict):
                continue
            other = normalize_username(str(item.get("username", "")))
            if other and other != username:
                new_targets.append(
                    {"username": other, "sec_uid": str(item.get("sec_uid", "")).strip()}
                )
    config["targets"] = new_targets
    _atomic_write_json(config_path, config)
    return {"ok": True, "username": username, "sec_uid": sec_uid, "targets": new_targets}


def render_dashboard_html(status: dict[str, Any]) -> str:
    """Render single-page HTML dashboard with escaped initial status, logs, and controls."""
    monitor_ok = bool(status.get("monitor_running"))
    cdp_ok = bool(status.get("cdp_port_open"))
    proxy_ok = bool(status.get("proxy_port_open"))
    cdp_port = int(status.get("cdp_port", DEFAULT_CDP_PORT))
    proxy_port = int(status.get("proxy_port", DEFAULT_PROXY_PORT))
    session = status.get("session") or {}
    session_ok = bool(session.get("authenticated"))
    session_detail = html.escape(str(session.get("detail") or "Неизвестно"))

    targets = status.get("targets") or []
    if targets:
        targets_text = ", ".join(f"@{t['username']}" for t in targets if t.get("username"))
    else:
        targets_text = "не задана"

    mon_tail = "\n".join(status.get("monitor_log_tail") or [])
    hook_tail = "\n".join(status.get("hook_log_tail") or [])

    def _badge(ok: bool, yes: str = "Работает", no: str = "Остановлен") -> str:
        cls = "ok" if ok else "bad"
        return f'<span class="badge {cls}">{html.escape(yes if ok else no)}</span>'

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>TikTok Monitor — Панель управления</title>
  <style>
    :root {{
      --bg: #0f172a;
      --card: #1e293b;
      --border: #334155;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --ok: #16a34a;
      --bad: #dc2626;
      --accent: #3b82f6;
    }}
    body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 20px; }}
    .wrap {{ max-width: 1120px; margin: 0 auto; }}
    h1 {{ margin: 0 0 6px; font-size: 22px; }}
    .sub {{ color: var(--muted); font-size: 13px; margin-bottom: 18px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 16px; }}
    .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }}
    .label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; margin-bottom: 6px; }}
    .val {{ font-size: 16px; font-weight: 600; }}
    .badge {{ display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
    .badge.ok {{ background: rgba(22, 163, 74, .2); color: #4ade80; border: 1px solid rgba(74, 222, 128, .35); }}
    .badge.bad {{ background: rgba(220, 38, 38, .2); color: #f87171; border: 1px solid rgba(248, 113, 113, .35); }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 16px; }}
    button {{ background: var(--accent); color: #fff; border: 0; border-radius: 8px; padding: 9px 14px; font-size: 14px; font-weight: 600; cursor: pointer; }}
    button.warn {{ background: #d97706; }}
    button:hover {{ filter: brightness(1.1); }}
    input[type=text] {{ background: #0b1220; color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 14px; }}
    .logs {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
    @media (max-width: 820px) {{ .logs {{ grid-template-columns: 1fr; }} }}
    pre {{ background: #0b1220; border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-size: 12px; line-height: 1.45; max-height: 360px; overflow: auto; white-space: pre-wrap; word-break: break-word; margin: 0; }}
    #action-msg {{ margin-left: 8px; font-size: 13px; color: #93c5fd; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>TikTok Monitor — Локальный дашборд</h1>
    <div class="sub">Автообновление каждые 5 сек • Последнее обновление: <span id="ts">{html.escape(str(status.get("timestamp", "")))}</span></div>

    <div class="grid">
      <div class="card">
        <div class="label">Процесс monitor.pyw</div>
        <div class="val" id="st-monitor">{_badge(monitor_ok, "Запущен", "Остановлен")}</div>
      </div>
      <div class="card">
        <div class="label">Порт CDP {cdp_port}</div>
        <div class="val" id="st-cdp">{_badge(cdp_ok, "Открыт", "Закрыт")}</div>
      </div>
      <div class="card">
        <div class="label">Порт Прокси {proxy_port}</div>
        <div class="val" id="st-proxy">{_badge(proxy_ok, "Открыт", "Закрыт")}</div>
      </div>
      <div class="card">
        <div class="label">Сессия cdp_profile</div>
        <div class="val" id="st-session">{_badge(session_ok, "Активна", "Нет сессии")} <div style="font-size:12px;color:#94a3b8;margin-top:4px">{session_detail}</div></div>
      </div>
      <div class="card">
        <div class="label">Текущая цель</div>
        <div class="val" id="st-target">{html.escape(targets_text)}</div>
      </div>
    </div>

    <div class="card actions">
      <button type="button" onclick="runE2E()">Тестовый прогон E2E</button>
      <button type="button" class="warn" onclick="restartEdge()">Перезапустить Edge</button>
      <input type="text" id="target-input" placeholder="@username" value="{html.escape(str(status.get('current_target', '')))}">
      <button type="button" onclick="setTarget()">Сменить цель</button>
      <select id="bat-select" style="padding:8px 10px;border-radius:7px;border:1px solid var(--border);background:#0f172a;color:var(--text);">
        <option value="control.bat" selected>control.bat</option>
        <option value="login_edge.bat">login_edge.bat</option>
        <option value="start_hidden.bat">start_hidden.bat</option>
        <option value="start_watchdog.bat">start_watchdog.bat</option>
        <option value="stop_monitor.bat">stop_monitor.bat</option>
      </select>
      <button type="button" onclick="runBat()">Запустить батник</button>
      <span id="action-msg"></span>
    </div>

    <div class="logs">
      <div class="card">
        <div class="label">monitor.log (последние 20 строк)</div>
        <pre id="log-monitor">{html.escape(mon_tail) or "(пусто)"}</pre>
      </div>
      <div class="card">
        <div class="label">hook.log (последние 20 строк)</div>
        <pre id="log-hook">{html.escape(hook_tail) or "(пусто)"}</pre>
      </div>
    </div>
  </div>

  <script>
    function esc(s) {{
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }}
    function badge(ok, yesText, noText) {{
      return '<span class="badge ' + (ok ? 'ok' : 'bad') + '">' + (ok ? yesText : noText) + '</span>';
    }}
    async function refreshStatus() {{
      try {{
        const res = await fetch('/api/status');
        if (!res.ok) return;
        const d = await res.json();
        document.getElementById('ts').textContent = d.timestamp || '';
        document.getElementById('st-monitor').innerHTML = badge(d.monitor_running, 'Запущен', 'Остановлен');
        document.getElementById('st-cdp').innerHTML = badge(d.cdp_port_open, 'Открыт', 'Закрыт');
        document.getElementById('st-proxy').innerHTML = badge(d.proxy_port_open, 'Открыт', 'Закрыт');
        const sess = d.session || {{}};
        document.getElementById('st-session').innerHTML =
          badge(!!sess.authenticated, 'Активна', 'Нет сессии') +
          '<div style="font-size:12px;color:#94a3b8;margin-top:4px">' + esc(sess.detail || '') + '</div>';
        const targets = (d.targets || []).map(t => '@' + t.username).join(', ') || 'не задана';
        document.getElementById('st-target').textContent = targets;
        document.getElementById('log-monitor').textContent = (d.monitor_log_tail || []).join('\\n') || '(пусто)';
        document.getElementById('log-hook').textContent = (d.hook_log_tail || []).join('\\n') || '(пусто)';
      }} catch (e) {{}}
    }}
    async function postAction(url, body) {{
      const msg = document.getElementById('action-msg');
      msg.textContent = 'Выполняется...';
      try {{
        const res = await fetch(url, {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify(body || {{}})
        }});
        const data = await res.json();
        msg.textContent = data.ok ? ('Готово: ' + JSON.stringify(data)) : ('Ошибка: ' + (data.error || res.status));
        setTimeout(refreshStatus, 500);
      }} catch (e) {{
        msg.textContent = 'Ошибка запроса: ' + e;
      }}
    }}
    function runE2E() {{ postAction('/api/action/test-e2e', {{}}); }}
    function restartEdge() {{ postAction('/api/action/restart-edge', {{}}); }}
    function setTarget() {{
      const val = document.getElementById('target-input').value;
      postAction('/api/action/set-target', {{ username: val }});
    }}
    function runBat() {{
      const bat = document.getElementById('bat-select').value;
      postAction('/api/action/run-bat', {{ bat }});
    }}
    setInterval(refreshStatus, 5000);
  </script>
</body>
</html>
"""


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    base_dir: Path = BASE_DIR,
    config_path: Path | None = None,
    status_collector: Callable[[], dict[str, Any]] | None = None,
    e2e_runner: Callable[[str], dict[str, Any]] | None = None,
    edge_restarter: Callable[[], dict[str, Any]] | None = None,
    sec_uid_resolver: Callable[[str], str] | None = None,
    bat_runner: Callable[[str], dict[str, Any]] | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to (host, port) (supports port=0)."""
    cfg_path = config_path or (base_dir / "config.json")

    def _get_status() -> dict[str, Any]:
        if status_collector is not None:
            return status_collector()
        return collect_status(base_dir=base_dir, config_path=cfg_path)

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _read_body_params(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len.strip() == "":
                return {}
            try:
                length = int(raw_len.strip())
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > 10 * 1024 * 1024:
                raise ValueError("Invalid Content-Length")
            if length == 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/x-www-form-urlencoded" in ctype:
                parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
                return {k: v[0] if v else "" for k, v in parsed.items()}
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path == "/":
                status = _get_status()
                body = render_dashboard_html(status).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", body)
                return
            if path == "/api/status":
                self._send_json(HTTPStatus.OK, _get_status())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_body_params()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/action/test-e2e":
                try:
                    url = str(body.get("url") or "").strip()
                    result = (
                        e2e_runner(url)
                        if e2e_runner is not None
                        else trigger_test_e2e(url, base_dir=base_dir, config_path=cfg_path)
                    )
                    self._send_json(HTTPStatus.OK, result)
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)}
                    )
                return

            if path == "/api/action/restart-edge":
                try:
                    result = (
                        edge_restarter()
                        if edge_restarter is not None
                        else restart_edge_cdp(base_dir=base_dir, config_path=cfg_path)
                    )
                    self._send_json(HTTPStatus.OK, result)
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)}
                    )
                return

            if path == "/api/action/set-target":
                raw_user = str(body.get("username") or "").strip()
                try:
                    result = set_target_username(
                        raw_user,
                        config_path=cfg_path,
                        sec_uid_resolver=sec_uid_resolver,
                    )
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)}
                    )
                return

            if path == "/api/action/run-bat":
                raw_bat = str(body.get("bat") or "control.bat").strip()
                try:
                    result = (
                        bat_runner(raw_bat)
                        if bat_runner is not None
                        else launch_bat_script(raw_bat, base_dir=base_dir)
                    )
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)}
                    )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    return ThreadingHTTPServer((host, port), DashboardHandler)


def main(argv: list[str] | None = None) -> int:
    cfg = _load_json_dict(CONFIG_PATH)
    cfg_port = int(cfg.get("dashboard_port", DEFAULT_PORT) or DEFAULT_PORT)

    parser = argparse.ArgumentParser(description="TikTok Monitor Web Dashboard")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=cfg_port)
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)
    actual_host, actual_port = server.server_address[:2]
    print(f"Dashboard listening on http://{actual_host}:{actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
