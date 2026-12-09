"""Proxy pool manager, health checker, and local HTTP/CONNECT forwarder."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

logger = logging.getLogger("proxy_manager")

_ERROR_MARKERS = (
    "winerror 10065",
    "winerror 10054",
    "10065",
    "10054",
    "502 bad gateway",
    "502",
    "proxyerror",
    "transporterror",
    "timed out",
    "timeout",
    "connection refused",
    "connection reset",
    "connection aborted",
    "network is unreachable",
    "no route to host",
    "proxy",
)


def is_proxy_or_network_error(err: BaseException | str) -> bool:
    """Return True if an exception or message indicates a proxy/network failure."""
    if isinstance(err, (TimeoutError, ConnectionError, OSError, urllib.error.URLError)):
        return True
    reason = getattr(err, "reason", None)
    if isinstance(reason, BaseException) and isinstance(
        reason, (TimeoutError, ConnectionError, OSError)
    ):
        return True
    text = str(err).lower()
    return any(marker in text for marker in _ERROR_MARKERS)


def resolve_proxies(config: dict[str, Any]) -> list[str]:
    """Resolve deduplicated proxy URLs from proxies_list with fallback to legacy proxy."""
    seen: set[str] = set()
    result: list[str] = []

    raw_list = config.get("proxies_list")
    if isinstance(raw_list, (list, tuple)):
        for item in raw_list:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    result.append(cleaned)

    if result:
        return result

    legacy = config.get("proxy", "")
    if isinstance(legacy, str):
        cleaned_legacy = legacy.strip()
        if cleaned_legacy:
            return [cleaned_legacy]

    return []


def _parse_host_port(target: str, default_port: int = 443) -> tuple[str, int]:
    """Parse host:port (supporting IPv6 brackets) into (host, port)."""
    target = target.strip()
    if target.startswith("["):
        end_bracket = target.find("]")
        if end_bracket != -1:
            host = target[1:end_bracket]
            rest = target[end_bracket + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, default_port
    if ":" in target:
        host, port_str = target.rsplit(":", 1)
        if port_str.isdigit():
            return host, int(port_str)
    return target, default_port


def _parse_http_status(header_bytes: bytes) -> int | None:
    """Extract numeric HTTP status code from response header bytes."""
    first_line = header_bytes.split(b"\r\n", 1)[0]
    parts = first_line.split(b" ", 2)
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])
    return None


def _read_until_header_end(
    sock: socket.socket, max_bytes: int = 65536
) -> tuple[bytes, bytes] | None:
    """Read from socket until b'\\r\\n\\r\\n', returning (headers_without_sep, post_header_bytes)."""
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < max_bytes:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf += chunk
    idx = buf.find(b"\r\n\r\n")
    if idx == -1:
        return None
    return buf[:idx], buf[idx + 4 :]


def _pipe_one_direction(
    src: socket.socket,
    dst: socket.socket,
    remaining: list[int],
    lock: threading.Lock,
) -> None:
    """Relay bytes from src to dst with TCP half-close; close pair when both sides finish."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                break
            dst.sendall(data)
    except OSError:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    finally:
        with lock:
            remaining[0] -= 1
            should_close = remaining[0] <= 0
        if should_close:
            for s in (src, dst):
                try:
                    s.close()
                except OSError:
                    pass


def _start_bidirectional_pipe(sock_a: socket.socket, sock_b: socket.socket) -> None:
    """Start daemon threads piping sock_a <-> sock_b with half-close support."""
    sock_a.settimeout(None)
    sock_b.settimeout(None)
    remaining = [2]
    lock = threading.Lock()
    t1 = threading.Thread(
        target=_pipe_one_direction, args=(sock_a, sock_b, remaining, lock), daemon=True
    )
    t2 = threading.Thread(
        target=_pipe_one_direction, args=(sock_b, sock_a, remaining, lock), daemon=True
    )
    t1.start()
    t2.start()


def _send_bad_gateway(client: socket.socket) -> None:
    """Send 502 Bad Gateway response and close client socket."""
    try:
        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    except OSError:
        pass
    try:
        client.close()
    except OSError:
        pass


class ProxyManager:
    """Manage proxy pool health, automatic failover, direct fallback, and local forwarder."""

    def __init__(
        self,
        proxies: list[str] | None = None,
        *,
        local_host: str = "127.0.0.1",
        local_port: int = 18080,
        failure_threshold: int = 3,
        health_check_url: str = "https://www.tiktok.com/favicon.ico",
        health_timeout: float = 5.0,
    ) -> None:
        cleaned: list[str] = []
        seen: set[str] = set()
        for p in proxies or []:
            if isinstance(p, str):
                s = p.strip()
                if s and s not in seen:
                    seen.add(s)
                    cleaned.append(s)

        self.proxies: list[str] = cleaned
        self.local_host: str = local_host
        self.local_port: int = int(local_port)
        self.failure_threshold: int = max(1, int(failure_threshold))
        self.health_check_url: str = health_check_url
        self.health_timeout: float = float(health_timeout)

        self.active_index: int | None = 0 if self.proxies else None
        self.direct_mode: bool = len(self.proxies) == 0
        self.consecutive_failures: int = 0
        self._generation: int = 0

        self._lock = threading.RLock()
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    @classmethod
    def from_config(cls, config: dict[str, Any], **kwargs: Any) -> ProxyManager:
        """Create ProxyManager from config.json dictionary."""
        proxies = resolve_proxies(config)
        if "local_port" not in kwargs and config.get("proxy_forwarder_port") is not None:
            try:
                kwargs["local_port"] = int(config["proxy_forwarder_port"])
            except (TypeError, ValueError):
                pass
        return cls(proxies=proxies, **kwargs)

    def get_effective_upstream(self) -> str | None:
        """Return currently active upstream proxy URL, or None in direct mode."""
        with self._lock:
            if (
                self.direct_mode
                or self.active_index is None
                or not (0 <= self.active_index < len(self.proxies))
            ):
                return None
            return self.proxies[self.active_index]

    def get_local_proxy_url(self) -> str:
        """Return local HTTP proxy forwarder URL."""
        return f"http://{self.local_host}:{self.local_port}"

    def health_check(self, proxy_url: str) -> bool:
        """Check reachability to health_check_url through proxy_url."""
        proxy_clean = proxy_url.strip()
        if not proxy_clean:
            return False
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_clean, "https": proxy_clean})
        )
        req = urllib.request.Request(
            self.health_check_url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        try:
            with opener.open(req, timeout=self.health_timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                return 200 <= int(status) < 400
        except urllib.error.HTTPError as exc:
            logger.debug("Health check HTTP error for %s: %s", proxy_clean, exc.code)
            return False
        except (urllib.error.URLError, OSError, TimeoutError, Exception) as exc:
            logger.debug("Health check failed for %s: %s", proxy_clean, exc)
            return False

    def health_check_all(self) -> dict[str, bool]:
        """Run health_check across all configured proxies."""
        return {proxy: self.health_check(proxy) for proxy in self.proxies}

    def update_proxies(self, proxies: list[str]) -> None:
        """Thread-safely hot-reload proxy list and bump generation counter."""
        cleaned: list[str] = []
        seen: set[str] = set()
        for p in proxies or []:
            if isinstance(p, str):
                s = p.strip()
                if s and s not in seen:
                    seen.add(s)
                    cleaned.append(s)

        with self._lock:
            if cleaned == self.proxies:
                return
            current_active = self.get_effective_upstream()
            self.proxies = cleaned
            self._generation += 1
            if not cleaned:
                self.active_index = None
                self.direct_mode = True
                self.consecutive_failures = 0
                return
            if current_active is not None and current_active in cleaned:
                self.active_index = cleaned.index(current_active)
                self.direct_mode = False
            else:
                self.active_index = 0
                self.direct_mode = False
                self.consecutive_failures = 0

    def record_success(self) -> None:
        """Reset consecutive failure counter."""
        with self._lock:
            self.consecutive_failures = 0

    def record_failure(self, err: BaseException | str | None = None) -> str | None:
        """Record a failure and switch upstream (or fall back to direct) on threshold."""
        need_switch = False
        with self._lock:
            if not self.proxies or self.direct_mode:
                self.direct_mode = True
                self.active_index = None
                return None

            self.consecutive_failures += 1
            logger.warning(
                "Proxy failure %d/%d (active=%s): %s",
                self.consecutive_failures,
                self.failure_threshold,
                self.get_effective_upstream(),
                err or "unknown error",
            )
            if self.consecutive_failures >= self.failure_threshold:
                self.consecutive_failures = 0
                need_switch = True
            else:
                return self.get_effective_upstream()

        if need_switch:
            return self.switch_to_next_healthy()
        return self.get_effective_upstream()

    def switch_to_next_healthy(self) -> str | None:
        """Rotate to next healthy proxy in round-robin order without holding _lock during probes."""
        with self._lock:
            proxies_snapshot = list(self.proxies)
            n = len(proxies_snapshot)
            gen = self._generation
            if n == 0:
                self.active_index = None
                self.direct_mode = True
                self.consecutive_failures = 0
                self._generation += 1
                return None

            if self.active_index is None or not (0 <= self.active_index < n):
                candidate_indices = list(range(n))
            else:
                candidate_indices = [
                    (self.active_index + offset) % n for offset in range(1, n)
                ]
            candidates = [(idx, proxies_snapshot[idx]) for idx in candidate_indices]

        selected_idx: int | None = None
        selected_proxy: str | None = None
        for idx, candidate in candidates:
            if self.health_check(candidate):
                selected_idx = idx
                selected_proxy = candidate
                break

        with self._lock:
            if self._generation != gen:
                return self.get_effective_upstream()
            self._generation += 1
            self.consecutive_failures = 0
            if selected_proxy is not None and selected_idx is not None:
                self.active_index = selected_idx
                self.direct_mode = False
                logger.info(
                    "Switched active proxy to #%d (%s)", selected_idx, selected_proxy
                )
                return selected_proxy

            self.active_index = None
            self.direct_mode = True
            logger.warning(
                "All configured proxies failed; switching to direct fallback mode."
            )
            return None

    def start_forwarder(self) -> socket.socket:
        """Start local TCP proxy forwarder thread and return listening socket."""
        with self._lock:
            if self._server_sock is not None:
                return self._server_sock
            self._stop_event.clear()
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((self.local_host, self.local_port))
            server.listen(128)
            self.local_port = server.getsockname()[1]
            self._server_sock = server

        def _serve() -> None:
            while not self._stop_event.is_set():
                try:
                    client, _ = server.accept()
                except OSError:
                    break
                threading.Thread(
                    target=self._handle_client,
                    args=(client,),
                    daemon=True,
                ).start()

        self._accept_thread = threading.Thread(target=_serve, daemon=True)
        self._accept_thread.start()
        return server

    def stop_forwarder(self) -> None:
        """Stop local proxy forwarder and close listening socket."""
        with self._lock:
            self._stop_event.set()
            if self._server_sock is not None:
                try:
                    self._server_sock.close()
                except OSError:
                    pass
                self._server_sock = None

    def get_status(self) -> dict[str, Any]:
        """Return current forwarder and proxy pool status."""
        with self._lock:
            return {
                "local_port": self.local_port,
                "direct_mode": self.direct_mode,
                "active_proxy": self.get_effective_upstream(),
                "consecutive_failures": self.consecutive_failures,
                "forwarder_running": self._server_sock is not None,
            }

    def _handle_client(self, client: socket.socket) -> None:
        """Handle one incoming HTTP or CONNECT client connection."""
        try:
            client.settimeout(15.0)
            parsed_req = _read_until_header_end(client)
            if parsed_req is None:
                client.close()
                return
            header_bytes, rest = parsed_req
            lines = header_bytes.split(b"\r\n")
            if not lines or not lines[0].strip():
                client.close()
                return

            req_parts = lines[0].decode("latin-1").split(" ", 2)
            if len(req_parts) < 2:
                client.close()
                return
            method = req_parts[0].upper()
            target = req_parts[1]
            version = req_parts[2] if len(req_parts) > 2 else "HTTP/1.1"

            upstream_url = self.get_effective_upstream()
            if upstream_url is not None:
                self._forward_via_upstream(
                    client, method, lines, rest, upstream_url
                )
            else:
                self._forward_direct(
                    client, method, target, version, lines, rest
                )
        except OSError:
            try:
                client.close()
            except OSError:
                pass

    def _forward_via_upstream(
        self,
        client: socket.socket,
        method: str,
        lines: list[bytes],
        rest: bytes,
        upstream_url: str,
    ) -> None:
        """Forward CONNECT or HTTP request to authenticated upstream proxy."""
        parsed_up = urllib.parse.urlparse(upstream_url)
        up_host = parsed_up.hostname or ""
        up_port = parsed_up.port or 8000
        auth_header = ""
        if parsed_up.username is not None:
            creds = f"{parsed_up.username}:{parsed_up.password or ''}".encode("utf-8")
            auth_header = "Basic " + base64.b64encode(creds).decode("ascii")

        filtered_lines = [lines[0]]
        for line in lines[1:]:
            if not line.lower().startswith(b"proxy-authorization:"):
                filtered_lines.append(line)
        if auth_header:
            filtered_lines.append(f"Proxy-Authorization: {auth_header}".encode("ascii"))

        upstream_sock: socket.socket | None = None
        try:
            upstream_sock = socket.create_connection((up_host, up_port), timeout=15.0)
            upstream_sock.settimeout(15.0)

            if method == "CONNECT":
                upstream_sock.sendall(b"\r\n".join(filtered_lines) + b"\r\n\r\n")
                up_resp = _read_until_header_end(upstream_sock)
                if up_resp is None:
                    raise OSError("Upstream proxy closed connection during CONNECT")
                up_headers, up_post = up_resp
                status = _parse_http_status(up_headers)
                if status is None or status == 502 or not (200 <= status < 300):
                    self.record_failure(f"Upstream CONNECT returned HTTP {status}")
                    upstream_sock.close()
                    _send_bad_gateway(client)
                    return

                self.record_success()
                client.sendall(up_headers + b"\r\n\r\n" + up_post)
                if rest:
                    upstream_sock.sendall(rest)
                _start_bidirectional_pipe(client, upstream_sock)
                return

            # Plain HTTP request via upstream proxy
            upstream_sock.sendall(b"\r\n".join(filtered_lines) + b"\r\n\r\n" + rest)
            up_resp = _read_until_header_end(upstream_sock)
            if up_resp is None:
                raise OSError("Upstream proxy closed connection without HTTP response")
            up_headers, up_post = up_resp
            status = _parse_http_status(up_headers)
            if status == 502:
                self.record_failure("Upstream HTTP returned 502 Bad Gateway")
                upstream_sock.close()
                _send_bad_gateway(client)
                return

            self.record_success()
            client.sendall(up_headers + b"\r\n\r\n" + up_post)
            _start_bidirectional_pipe(client, upstream_sock)
        except OSError as exc:
            self.record_failure(exc)
            if upstream_sock is not None:
                try:
                    upstream_sock.close()
                except OSError:
                    pass
            _send_bad_gateway(client)

    def _forward_direct(
        self,
        client: socket.socket,
        method: str,
        target: str,
        version: str,
        lines: list[bytes],
        rest: bytes,
    ) -> None:
        """Handle CONNECT or plain HTTP directly without upstream proxy."""
        target_sock: socket.socket | None = None
        try:
            if method == "CONNECT":
                host, port = _parse_host_port(target, default_port=443)
                target_sock = socket.create_connection((host, port), timeout=15.0)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    target_sock.sendall(rest)
                _start_bidirectional_pipe(client, target_sock)
                return

            parsed = urllib.parse.urlsplit(target)
            if parsed.scheme and parsed.hostname:
                host = parsed.hostname
                port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
                rel_path = parsed.path or "/"
                if parsed.query:
                    rel_path = f"{rel_path}?{parsed.query}"
            else:
                host = ""
                port = 80
                rel_path = target or "/"
                for line in lines[1:]:
                    if line.lower().startswith(b"host:"):
                        host_val = line.split(b":", 1)[1].decode("latin-1").strip()
                        host, port = _parse_host_port(host_val, default_port=80)
                        break

            if not host:
                _send_bad_gateway(client)
                return

            rewritten = [f"{method} {rel_path} {version}".encode("latin-1")]
            has_host = False
            for line in lines[1:]:
                low = line.lower()
                if (
                    low.startswith(b"proxy-authorization:")
                    or low.startswith(b"proxy-connection:")
                    or low.startswith(b"connection:")
                ):
                    continue
                if low.startswith(b"host:"):
                    has_host = True
                rewritten.append(line)

            if not has_host:
                host_hdr = host if port in (80, 443) else f"{host}:{port}"
                rewritten.append(f"Host: {host_hdr}".encode("latin-1"))
            rewritten.append(b"Connection: close")

            target_sock = socket.create_connection((host, port), timeout=15.0)
            target_sock.sendall(b"\r\n".join(rewritten) + b"\r\n\r\n" + rest)
            _start_bidirectional_pipe(client, target_sock)
        except OSError:
            if target_sock is not None:
                try:
                    target_sock.close()
                except OSError:
                    pass
            _send_bad_gateway(client)


def _load_config_safe(config_path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TikTok Monitor Proxy Manager")
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run local proxy forwarder daemon on 127.0.0.1:18080",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check health of configured proxies and print JSON status",
    )
    args = parser.parse_args(argv)

    config = _load_config_safe()
    pm = ProxyManager.from_config(config)

    if args.check:
        health = pm.health_check_all()
        output = {"status": pm.get_status(), "health": health}
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.daemon:
        pm.start_forwarder()
        try:
            while True:
                time.sleep(60)
        except KeyboardInterrupt:
            pm.stop_forwarder()
        return 0

    print(json.dumps(pm.get_status(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
