"""Launch Edge via CDP through a local authenticated proxy forwarder for QR login."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
CDP_PROFILE = BASE_DIR / "cdp_profile"
EDGE_EXE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
LOGIN_URL = "https://www.tiktok.com/login/phone-or-email/email"
TEST_URL = "https://www.tiktok.com/@valiexxq/video/7714768046765722902"
LOCAL_PROXY_HOST = "127.0.0.1"
LOCAL_PROXY_PORT = 18080


def pipe_sockets(src: socket.socket, dst: socket.socket) -> None:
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


def handle_proxy_client(
    client: socket.socket,
    upstream_host: str,
    upstream_port: int,
    auth_header: str,
) -> None:
    """Forward a single HTTP or CONNECT request to the authenticated upstream proxy."""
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

        t1 = threading.Thread(target=pipe_sockets, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=pipe_sockets, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
    except OSError:
        for sock in (client, upstream):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def start_local_proxy_forwarder(upstream_url: str) -> socket.socket:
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
    server.bind((LOCAL_PROXY_HOST, LOCAL_PROXY_PORT))
    server.listen(128)

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                break
            threading.Thread(
                target=handle_proxy_client,
                args=(client, up_host, up_port, auth_header),
                daemon=True,
            ).start()

    threading.Thread(target=serve, daemon=True).start()
    return server


def main() -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    upstream_proxy = str(config.get("proxy", "")).strip()
    if not upstream_proxy:
        raise RuntimeError("Proxy is not configured in config.json")

    proxy_server = start_local_proxy_forwarder(upstream_proxy)
    CDP_PROFILE.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(
        [
            str(EDGE_EXE),
            "--remote-debugging-port=9222",
            f"--user-data-dir={CDP_PROFILE}",
            f"--proxy-server=http://{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}",
            "--no-first-run",
            "--no-default-browser-check",
            LOGIN_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(3)
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            print("Edge opened at login page. Waiting up to 120s for login...", flush=True)

            logged_in = False
            for sec in range(1, 121):
                page.wait_for_timeout(1000)
                cur_url = page.url
                if "/login" not in cur_url and "tiktok.com" in cur_url:
                    top_login = page.locator('[data-e2e="top-login-button"]').count()
                    if top_login == 0:
                        print(f"[{sec}s] Login detected! URL={cur_url}", flush=True)
                        logged_in = True
                        break

            if not logged_in:
                print(f"Login wait finished (120s). Current URL={page.url}", flush=True)

            page.goto(TEST_URL, wait_until="domcontentloaded", timeout=40000)
            for sec in range(1, 26):
                page.wait_for_timeout(1000)
                ci = page.locator('[data-e2e="comment-input"]').count()
                if ci > 0 and page.locator('[data-e2e="comment-input"]').first.is_visible():
                    print(f"[{sec}s] comment-input is visible!", flush=True)
                    break

            title = page.title()
            final_top = page.locator('[data-e2e="top-login-button"]').count()
            final_ci = page.locator('[data-e2e="comment-input"]').count()
            final_ci_vis = (
                page.locator('[data-e2e="comment-input"]').first.is_visible()
                if final_ci > 0
                else False
            )
            page.screenshot(path=str(BASE_DIR / "cdp_logged_in.png"))
            print(
                f"FINAL: title={title!r} top_login={final_top} "
                f"comment_input={final_ci} comment_input_visible={final_ci_vis}",
                flush=True,
            )
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        proxy_server.close()


if __name__ == "__main__":
    main()
