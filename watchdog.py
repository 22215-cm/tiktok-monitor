"""10-second health supervisor for monitor.pyw, proxy_manager.py, and Edge CDP."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import maintenance
import proxy_manager

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
WATCHDOG_LOG_PATH = BASE_DIR / "watchdog.log"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)


def is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Return True if TCP port accepts connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_cdp_healthy(cdp_url: str = "http://127.0.0.1:9222", timeout: float = 3.0) -> bool:
    """Verify Edge CDP /json/version responds HTTP 200 with valid CDP metadata."""
    url = f"{cdp_url.rstrip('/')}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if getattr(resp, "status", resp.getcode()) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and (
                "Browser" in data or "webSocketDebuggerUrl" in data
            )
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, Exception):
        return False


def is_monitor_running() -> bool:
    """Return True if a Python process executing monitor.pyw is currently running."""
    if os.name == "nt":
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { ($_.Name -match '^python(w)?\\.exe$') -and ($_.CommandLine -like '*monitor.pyw*') } | "
            "Select-Object -ExpandProperty ProcessId"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            return bool(proc.stdout.strip())
        except Exception:
            return False

    try:
        proc = subprocess.run(
            ["pgrep", "-f", "monitor.pyw"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except Exception:
        return False


def _resolve_python_exe(base_dir: Path, *, windowless: bool = False) -> str:
    """Resolve .venv pythonw.exe / python.exe with sys.executable fallback."""
    if windowless:
        venv_pythonw = base_dir / ".venv" / "Scripts" / "pythonw.exe"
        if venv_pythonw.is_file():
            return str(venv_pythonw)
    venv_python = base_dir / ".venv" / "Scripts" / "python.exe"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable


def restart_monitor(base_dir: Path = BASE_DIR) -> bool:
    """Start monitor.pyw detached in the background."""
    script_path = base_dir / "monitor.pyw"
    if not script_path.is_file():
        return False
    python_exe = _resolve_python_exe(base_dir, windowless=True)
    kwargs: dict[str, Any] = {
        "cwd": str(base_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen([python_exe, str(script_path)], **kwargs)
        return True
    except Exception:
        return False


def restart_proxy_forwarder(base_dir: Path = BASE_DIR) -> bool:
    """Start proxy_manager.py --daemon detached in the background."""
    script_path = base_dir / "proxy_manager.py"
    if not script_path.is_file():
        return False
    python_exe = _resolve_python_exe(base_dir, windowless=True)
    kwargs: dict[str, Any] = {
        "cwd": str(base_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen([python_exe, str(script_path), "--daemon"], **kwargs)
        return True
    except Exception:
        return False


def _find_edge_exe() -> Path | None:
    for candidate in EDGE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def restart_edge_cdp(config: dict[str, Any], base_dir: Path = BASE_DIR) -> bool:
    """Kill only Edge CDP instance on cdp_port, pause for lockfile release, and relaunch."""
    cdp_port = int(config.get("cdp_port", 9222))
    proxy_port = int(config.get("proxy_forwarder_port", 18080))
    profile_dir = base_dir / "cdp_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        ps_kill = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*--remote-debugging-port={cdp_port}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_kill],
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
        time.sleep(0.7)

    edge_exe = _find_edge_exe()
    if edge_exe is None:
        return False

    args = [
        str(edge_exe),
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if proxy_manager.resolve_proxies(config) or is_port_open("127.0.0.1", proxy_port):
        args.append(f"--proxy-server=http://127.0.0.1:{proxy_port}")
    args.append("about:blank")

    kwargs: dict[str, Any] = {
        "cwd": str(base_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    try:
        subprocess.Popen(args, **kwargs)
        return True
    except Exception:
        return False


def _load_config_safe(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


class Watchdog:
    """Supervises monitor.pyw, local proxy forwarder 18080, and Edge CDP 9222."""

    def __init__(
        self,
        base_dir: Path = BASE_DIR,
        config_path: Path | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.config_path = (
            Path(config_path)
            if config_path is not None
            else (self.base_dir / "config.json")
        )
        self.log_path = (
            Path(log_path) if log_path is not None else (self.base_dir / "watchdog.log")
        )
        self.logger = self._build_logger()

    def _build_logger(self) -> logging.Logger:
        logger_name = f"watchdog.{id(self)}"
        wd_logger = logging.getLogger(logger_name)
        wd_logger.setLevel(logging.INFO)
        wd_logger.propagate = False
        wd_logger.handlers.clear()
        handler = maintenance.configure_rotating_handler(
            self.log_path, max_bytes=maintenance.MAX_LOG_BYTES, backup_count=3
        )
        wd_logger.addHandler(handler)
        return wd_logger

    def check_once(self) -> dict[str, Any]:
        """Inspect all 3 services and restart any missing/unhealthy component."""
        maintenance.rotate_log_file(self.log_path)
        config = _load_config_safe(self.config_path)
        cdp_port = int(config.get("cdp_port", 9222))
        proxy_port = int(config.get("proxy_forwarder_port", 18080))

        restarted: list[str] = []

        monitor_ok = is_monitor_running()
        if not monitor_ok:
            self.logger.warning("monitor.pyw is not running; attempting restart.")
            if restart_monitor(self.base_dir):
                restarted.append("monitor")
                self.logger.info("Restarted monitor.pyw.")
            else:
                self.logger.error("Failed to restart monitor.pyw.")

        proxy_ok = is_port_open("127.0.0.1", proxy_port)
        if not proxy_ok:
            self.logger.warning(
                "Proxy forwarder port %d is closed; attempting restart.", proxy_port
            )
            if restart_proxy_forwarder(self.base_dir):
                restarted.append("proxy_18080")
                self.logger.info("Restarted proxy_manager.py --daemon.")
            else:
                self.logger.error("Failed to restart proxy_manager.py --daemon.")

        cdp_ok = is_cdp_healthy(f"http://127.0.0.1:{cdp_port}")
        if not cdp_ok:
            self.logger.warning(
                "Edge CDP on port %d is unhealthy; attempting restart.", cdp_port
            )
            if restart_edge_cdp(config, self.base_dir):
                restarted.append("edge_cdp_9222")
                self.logger.info("Restarted Edge CDP on port %d.", cdp_port)
            else:
                self.logger.error("Failed to restart Edge CDP on port %d.", cdp_port)

        return {
            "monitor": monitor_ok,
            "proxy_18080": proxy_ok,
            "edge_cdp_9222": cdp_ok,
            "restarted": restarted,
        }

    def run_forever(
        self,
        interval_sec: float = 10.0,
        max_iterations: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Run periodic health checks every interval_sec until stopped."""
        iteration = 0
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            self.check_once()
            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            if stop_event is not None:
                if stop_event.wait(interval_sec):
                    break
            else:
                time.sleep(interval_sec)


def main() -> int:
    wd = Watchdog()
    wd.logger.info("Watchdog started (interval=10s).")
    try:
        wd.run_forever(interval_sec=10.0)
    except KeyboardInterrupt:
        wd.logger.info("Watchdog stopped by KeyboardInterrupt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
