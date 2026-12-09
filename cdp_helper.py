"""Reusable Edge CDP launcher with local authenticated proxy forwarder."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_PROFILE_DIR = BASE_DIR / "cdp_profile"
DEFAULT_EDGE_EXE = Path(
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
)
LOCAL_PROXY_HOST = "127.0.0.1"


def _pipe_sockets(src: socket.socket, dst: socket.socket) -> None:
    """Relay bytes between two sockets until EOF or error."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.close()
            except OSError:
                pass


def _handle_proxy_client(
    client: socket.socket,
    upstream_host: str,
    upstream_port: int,
    auth_header: str,
) -> None:
    """Forward an HTTP or CONNECT request to the authenticated upstream proxy."""
    upstream: socket.socket | None = None
    try:
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            chunk = client.recv(4096)
            if not chunk:
                client.close()
                return
            buf += chunk

        header_end = buf.find(b"\r\n\r\n")
        if header_end == -1:
            client.close()
            return

        header_bytes = buf[:header_end]
        rest = buf[header_end + 4 :]
        lines = header_bytes.split(b"\r\n")
        if not lines:
            client.close()
            return

        filtered_lines = [lines[0]]
        for line in lines[1:]:
            if not line.lower().startswith(b"proxy-authorization:"):
                filtered_lines.append(line)
        if auth_header:
            filtered_lines.append(f"Proxy-Authorization: {auth_header}".encode("ascii"))

        out_buf = b"\r\n".join(filtered_lines) + b"\r\n\r\n" + rest
        upstream = socket.create_connection((upstream_host, upstream_port), timeout=20)
        upstream.settimeout(None)
        client.settimeout(None)
        upstream.sendall(out_buf)

        t1 = threading.Thread(target=_pipe_sockets, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=_pipe_sockets, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
    except OSError:
        for sock in (client, upstream):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def start_local_proxy_forwarder(
    upstream_url: str, local_port: int = 18080
) -> socket.socket:
    """Start local unauthenticated HTTP/CONNECT proxy forwarding to upstream."""
    parsed = urlparse(upstream_url)
    up_host = parsed.hostname or ""
    up_port = parsed.port or 8000
    auth_header = ""
    if parsed.username is not None:
        creds = f"{parsed.username}:{parsed.password or ''}".encode("utf-8")
        auth_header = "Basic " + base64.b64encode(creds).decode("ascii")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((LOCAL_PROXY_HOST, local_port))
    server.listen(128)

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                break
            threading.Thread(
                target=_handle_proxy_client,
                args=(client, up_host, up_port, auth_header),
                daemon=True,
            ).start()

    threading.Thread(target=serve, daemon=True).start()
    return server


@contextmanager
def open_edge_cdp(
    initial_url: str = "about:blank",
    *,
    cdp_port: int = 9222,
    proxy_port: int = 18080,
    profile_dir: Path = DEFAULT_PROFILE_DIR,
    edge_exe: Path = DEFAULT_EDGE_EXE,
    use_config_proxy: bool = True,
) -> Iterator[tuple[Browser, BrowserContext, Page]]:
    """Launch Edge with persistent cdp_profile and yield (browser, context, page)."""
    proxy_server: socket.socket | None = None
    profile_dir.mkdir(parents=True, exist_ok=True)

    args = [
        str(edge_exe),
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ]

    if use_config_proxy and CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        upstream_proxy = str(cfg.get("proxy", "")).strip()
        if upstream_proxy:
            proxy_server = start_local_proxy_forwarder(
                upstream_proxy, local_port=proxy_port
            )
            args.append(f"--proxy-server=http://{LOCAL_PROXY_HOST}:{proxy_port}")

    args.append(initial_url)
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    browser: Browser | None = None
    try:
        time.sleep(3)
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            yield browser, context, page
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        if proxy_server is not None:
            try:
                proxy_server.close()
            except OSError:
                pass
