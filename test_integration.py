"""Comprehensive offline integration and acceptance tests for tiktok_monitor."""

from __future__ import annotations

import http.server
import importlib.util
import json
import logging
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import captcha_detector
import cli
import dashboard
import maintenance
import proxy_manager
import session_guard
import text_provider
import tg_notifier
import ui_autofill_test
import watchdog

BASE_DIR = Path(__file__).resolve().parent


import monitor


class TestConfigAndStateCompatibility(unittest.TestCase):
    def test_legacy_and_extended_config_resolution(self) -> None:
        legacy_cfg = {
            "username": "@legacy_user",
            "sec_uid": "MS4w_legacy",
            "proxy": "http://u:p@1.2.3.4:8000",
            "comment_text": "Первый! 🔥",
        }
        self.assertEqual(
            monitor.resolve_targets(legacy_cfg),
            [{"username": "legacy_user", "sec_uid": "MS4w_legacy"}],
        )
        self.assertEqual(
            proxy_manager.resolve_proxies(legacy_cfg),
            ["http://u:p@1.2.3.4:8000"],
        )
        self.assertEqual(text_provider.get_templates(legacy_cfg), ["Первый! 🔥"])

        extended_cfg = {
            "username": "ignored_when_targets_present",
            "sec_uid": "SEC_IGNORED",
            "targets": [
                {"username": "@alice", "sec_uid": "SEC_A"},
                {"username": "https://www.tiktok.com/@bob?lang=en", "sec_uid": "SEC_B"},
                {"username": "ALICE", "sec_uid": "DUP"},
                {"username": "TARGET_USERNAME_HERE", "sec_uid": ""},
            ],
            "proxy": "http://fallback:8000",
            "proxies_list": [
                "http://p1:8000",
                "http://p2:8000",
                "http://p1:8000",
                "   ",
            ],
            "comment_text": "Legacy",
            "comment_variants": ["{Топ|Круто}!", "Вау 🚀"],
        }
        self.assertEqual(
            monitor.resolve_targets(extended_cfg),
            [
                {"username": "alice", "sec_uid": "SEC_A"},
                {"username": "bob", "sec_uid": "SEC_B"},
            ],
        )
        self.assertEqual(
            proxy_manager.resolve_proxies(extended_cfg),
            ["http://p1:8000", "http://p2:8000"],
        )
        self.assertEqual(
            text_provider.get_templates(extended_cfg),
            ["{Топ|Круто}!", "Вау 🚀"],
        )

    def test_state_migration_per_target_isolation_and_atomic_save(self) -> None:
        legacy_state = {
            "username": "@alice",
            "seen_ids": ["100", "101"],
            "comment_history": ["Первый! 🔥"],
        }
        migrated = monitor.migrate_state(legacy_state, "alice")
        self.assertEqual(migrated["seen_ids_by_target"]["alice"], ["100", "101"])
        self.assertEqual(migrated["seen_ids"], ["100", "101"])
        self.assertEqual(migrated["comment_history"], ["Первый! 🔥"])

        # Per-target isolation
        migrated["seen_ids_by_target"]["bob"] = ["200"]
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with mock.patch.object(monitor, "STATE_PATH", state_path):
                monitor.save_state(migrated)
                loaded = monitor.load_state()
            self.assertEqual(loaded["seen_ids_by_target"]["alice"], ["100", "101"])
            self.assertEqual(loaded["seen_ids_by_target"]["bob"], ["200"])
            self.assertEqual(loaded["comment_history"], ["Первый! 🔥"])


class TestProxyManager(unittest.TestCase):
    def test_error_detection_and_failover_then_direct_fallback(self) -> None:
        self.assertTrue(
            proxy_manager.is_proxy_or_network_error(
                OSError("[WinError 10065] A socket operation was attempted to an unreachable host")
            )
        )
        self.assertTrue(
            proxy_manager.is_proxy_or_network_error("HTTP Error 502: Bad Gateway")
        )
        self.assertFalse(proxy_manager.is_proxy_or_network_error("ValueError: bad json"))

        pm = proxy_manager.ProxyManager.from_config(
            {
                "proxies_list": [
                    "http://u:p@10.0.0.1:8000",
                    "http://u:p@10.0.0.2:8000",
                ]
            },
            failure_threshold=3,
        )
        self.assertEqual(pm.get_effective_upstream(), "http://u:p@10.0.0.1:8000")
        self.assertFalse(pm.direct_mode)

        # 2 failures + success resets counter
        pm.record_failure("WinError 10065")
        pm.record_failure("502 Bad Gateway")
        self.assertEqual(pm.consecutive_failures, 2)
        pm.record_success()
        self.assertEqual(pm.consecutive_failures, 0)

        # 3 consecutive failures switch to healthy proxy #2
        with mock.patch.object(
            pm, "health_check", side_effect=lambda url: url.endswith(":8000") and "10.0.0.2" in url
        ):
            self.assertEqual(pm.record_failure("WinError 10065"), "http://u:p@10.0.0.1:8000")
            self.assertEqual(pm.record_failure("502 Bad Gateway"), "http://u:p@10.0.0.1:8000")
            switched = pm.record_failure("WinError 10065")

        self.assertEqual(switched, "http://u:p@10.0.0.2:8000")
        self.assertEqual(pm.get_effective_upstream(), "http://u:p@10.0.0.2:8000")
        self.assertFalse(pm.direct_mode)
        self.assertEqual(pm.consecutive_failures, 0)

        # 3 more failures when all proxies are dead -> direct fallback
        with mock.patch.object(pm, "health_check", return_value=False):
            pm.record_failure("502")
            pm.record_failure("502")
            res = pm.record_failure("502")

        self.assertIsNone(res)
        self.assertTrue(pm.direct_mode)
        self.assertIsNone(pm.get_effective_upstream())

    def test_local_forwarder_direct_http_and_connect_and_upstream_connect(self) -> None:
        # 1. Start local stub HTTP/1.1 target server + HTTP/1.0 close-delimited server
        class _TargetHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):  # noqa: N802
                body = b'{"hello":"world"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
        t_port = target_srv.server_address[1]
        threading.Thread(target=target_srv.serve_forever, daemon=True).start()

        http10_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        http10_srv.bind(("127.0.0.1", 0))
        http10_srv.listen(2)
        h10_port = http10_srv.getsockname()[1]

        def _serve_http10():
            conn, _ = http10_srv.accept()
            conn.recv(4096)
            conn.sendall(
                b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\nCLOSE_DELIM_OK"
            )
            conn.close()

        threading.Thread(target=_serve_http10, daemon=True).start()

        # 2. Direct-mode forwarder on ephemeral port
        pm_direct = proxy_manager.ProxyManager([], local_port=0)
        pm_direct.start_forwarder()
        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(
                    {
                        "http": pm_direct.get_local_proxy_url(),
                        "https": pm_direct.get_local_proxy_url(),
                    }
                )
            )
            with opener.open(f"http://127.0.0.1:{t_port}/test", timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b'{"hello":"world"}')

            # Close-delimited HTTP/1.0 response (no Content-Length) must succeed cleanly
            with opener.open(f"http://127.0.0.1:{h10_port}/old", timeout=5.0) as resp10:
                self.assertEqual(resp10.status, 200)
                self.assertEqual(resp10.read(), b"CLOSE_DELIM_OK")

            # Direct CONNECT tunnel to a local echo TCP server
            echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            echo_srv.bind(("127.0.0.1", 0))
            echo_srv.listen(2)
            e_port = echo_srv.getsockname()[1]

            def _echo_once():
                conn, _ = echo_srv.accept()
                data = conn.recv(1024)
                conn.sendall(b"ECHO:" + data)
                conn.close()

            threading.Thread(target=_echo_once, daemon=True).start()
            with socket.create_connection(("127.0.0.1", pm_direct.local_port), timeout=5.0) as cli_sock:
                cli_sock.sendall(
                    f"CONNECT 127.0.0.1:{e_port} HTTP/1.1\r\nHost: 127.0.0.1:{e_port}\r\n\r\n".encode()
                )
                hdr, rest = proxy_manager._read_until_header_end(cli_sock)  # type: ignore[misc]
                self.assertIn(b"200 Connection Established", hdr)
                cli_sock.sendall(b"PING")
                received = rest + cli_sock.recv(1024)
                self.assertEqual(received, b"ECHO:PING")
            echo_srv.close()
        finally:
            pm_direct.stop_forwarder()
            http10_srv.close()
            target_srv.shutdown()
            target_srv.server_close()

        # 3. Upstream CONNECT mode preserves headers + injects Proxy-Authorization + handles 502
        upstream_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        upstream_srv.bind(("127.0.0.1", 0))
        upstream_srv.listen(4)
        up_port = upstream_srv.getsockname()[1]
        captured_requests: list[bytes] = []

        def _upstream_worker():
            # Connection 1: 200 with headers, then bidirectional echo before closing
            c1, _ = upstream_srv.accept()
            captured_requests.append(c1.recv(4096))
            c1.sendall(b"HTTP/1.1 200 Connection Established\r\nX-Proxy: ok\r\n\r\n")
            payload = c1.recv(1024)
            c1.sendall(b"HELLO:" + payload)
            c1.close()
            # Connection 2: 502 Bad Gateway
            c2, _ = upstream_srv.accept()
            captured_requests.append(c2.recv(4096))
            c2.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            c2.close()

        t_up = threading.Thread(target=_upstream_worker, daemon=True)
        t_up.start()
        pm_up = proxy_manager.ProxyManager(
            [f"http://myuser:mypass@127.0.0.1:{up_port}"],
            local_port=0,
            failure_threshold=3,
        )
        pm_up.start_forwarder()
        try:
            with socket.create_connection(("127.0.0.1", pm_up.local_port), timeout=5.0) as s1:
                s1.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                hdr1, post1 = proxy_manager._read_until_header_end(s1)  # type: ignore[misc]
                self.assertIn(b"200 Connection Established", hdr1)
                self.assertIn(b"X-Proxy: ok", hdr1)
                s1.sendall(b"PING")
                extra = post1
                while len(extra) < len(b"HELLO:PING"):
                    chunk = s1.recv(1024)
                    if not chunk:
                        break
                    extra += chunk
                self.assertEqual(extra, b"HELLO:PING")

            with socket.create_connection(("127.0.0.1", pm_up.local_port), timeout=5.0) as s2:
                s2.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                hdr2, _ = proxy_manager._read_until_header_end(s2)  # type: ignore[misc]
                self.assertIn(b"502 Bad Gateway", hdr2)

            t_up.join(timeout=2.0)
            self.assertEqual(len(captured_requests), 2)
            self.assertIn(b"Proxy-Authorization: Basic bXl1c2VyOm15cGFzcw==", captured_requests[0])
            self.assertEqual(pm_up.consecutive_failures, 1)
        finally:
            pm_up.stop_forwarder()
            upstream_srv.close()

    def test_switch_to_next_healthy_releases_lock_and_update_proxies_is_thread_safe(self) -> None:
        pm = proxy_manager.ProxyManager(
            ["http://p1:8000", "http://p2:8000"], local_port=0
        )
        status_results: list[dict] = []

        def _nonblocking_probe(_candidate: str) -> bool:
            # Must not deadlock when another thread calls get_status() during health_check()
            t = threading.Thread(
                target=lambda: status_results.append(pm.get_status()),
                daemon=True,
            )
            t.start()
            t.join(timeout=1.0)
            return True

        with mock.patch.object(pm, "health_check", side_effect=_nonblocking_probe):
            chosen = pm.switch_to_next_healthy()

        self.assertEqual(chosen, "http://p2:8000")
        self.assertEqual(len(status_results), 1)

        # update_proxies preserves active proxy if still present, resets on replacement, and enters direct mode on []
        pm.update_proxies(["http://p0:8000", "http://p2:8000"])
        self.assertEqual(pm.get_effective_upstream(), "http://p2:8000")
        self.assertFalse(pm.direct_mode)

        pm.update_proxies(["http://p3:8000"])
        self.assertEqual(pm.get_effective_upstream(), "http://p3:8000")
        self.assertFalse(pm.direct_mode)

        pm.update_proxies([])
        self.assertIsNone(pm.get_effective_upstream())
        self.assertTrue(pm.direct_mode)


class TestWatchdog(unittest.TestCase):
    def test_start_watchdog_bat_and_check_once_restarts(self) -> None:
        bat = (BASE_DIR / "start_watchdog.bat").read_text(encoding="utf-8")
        self.assertIn("pythonw.exe", bat)
        self.assertIn("watchdog.py", bat)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps({"cdp_port": 9222, "proxy_forwarder_port": 18080}),
                encoding="utf-8",
            )
            log_path = tmp_dir / "watchdog.log"
            wd = watchdog.Watchdog(base_dir=tmp_dir, config_path=cfg_path, log_path=log_path)
            try:
                with (
                    mock.patch.object(watchdog, "is_monitor_running", return_value=False),
                    mock.patch.object(watchdog, "is_port_open", return_value=False),
                    mock.patch.object(watchdog, "is_cdp_healthy", return_value=False),
                    mock.patch.object(watchdog, "restart_monitor", return_value=True) as m_mon,
                    mock.patch.object(
                        watchdog, "restart_proxy_forwarder", return_value=True
                    ) as m_px,
                    mock.patch.object(watchdog, "restart_edge_cdp", return_value=True) as m_edge,
                ):
                    result = wd.check_once()

                self.assertEqual(
                    result,
                    {
                        "monitor": False,
                        "proxy_18080": False,
                        "edge_cdp_9222": False,
                        "restarted": ["monitor", "proxy_18080", "edge_cdp_9222"],
                    },
                )
                m_mon.assert_called_once_with(tmp_dir)
                m_px.assert_called_once_with(tmp_dir)
                m_edge.assert_called_once()
                for h in wd.logger.handlers:
                    h.flush()
                log_text = log_path.read_text(encoding="utf-8")
                self.assertIn("monitor.py is not running", log_text)
                self.assertIn("Proxy forwarder port 18080 is closed", log_text)
                self.assertIn("Edge CDP on port 9222 is unhealthy", log_text)

                # Healthy run triggers nothing
                with (
                    mock.patch.object(watchdog, "is_monitor_running", return_value=True),
                    mock.patch.object(watchdog, "is_port_open", return_value=True),
                    mock.patch.object(watchdog, "is_cdp_healthy", return_value=True),
                    mock.patch.object(watchdog, "restart_monitor") as m_mon2,
                ):
                    ok_res = wd.check_once()
                self.assertEqual(ok_res["restarted"], [])
                m_mon2.assert_not_called()

                # run_forever terminates cleanly on max_iterations
                stop_ev = threading.Event()
                with mock.patch.object(wd, "check_once") as m_check:
                    wd.run_forever(interval_sec=0.01, max_iterations=2, stop_event=stop_ev)
                self.assertEqual(m_check.call_count, 2)
            finally:
                for h in list(wd.logger.handlers):
                    h.close()
                    wd.logger.removeHandler(h)

    def test_is_cdp_healthy_checks_json_version(self) -> None:
        resp = mock.MagicMock()
        resp.status = 200
        resp.read.return_value = b'{"Browser": "Edg/131"}'
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        with mock.patch.object(watchdog.urllib.request, "urlopen", return_value=resp):
            self.assertTrue(watchdog.is_cdp_healthy("http://127.0.0.1:9222"))

        with mock.patch.object(
            watchdog.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("refused"),
        ):
            self.assertFalse(watchdog.is_cdp_healthy("http://127.0.0.1:9222"))

    def test_is_monitor_running_filters_python_process_name(self) -> None:
        fake_proc = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(watchdog.subprocess, "run", return_value=fake_proc) as m_run:
            self.assertFalse(watchdog.is_monitor_running())

        if os.name == "nt":
            cmd_arg = m_run.call_args.args[0][-1]
            self.assertIn("$_.Name -match '^python(w)?\\.exe$'", cmd_arg)
            self.assertIn("$_.CommandLine -like '*monitor.py*'", cmd_arg)
            # Verify against PowerShell directly that a powershell.exe command mentioning monitor.py does not match
            ps_verify = (
                "$items = @("
                "  [pscustomobject]@{Name='powershell.exe'; CommandLine='powershell.exe -Command \"# monitor.py\"'; ProcessId=101},"
                "  [pscustomobject]@{Name='pwsh.exe'; CommandLine='pwsh.exe monitor.py'; ProcessId=102}"
                ");"
                "$matched = $items | Where-Object { ($_.Name -match '^python(w)?\\.exe$') -and ($_.CommandLine -like '*monitor.py*') };"
                "Write-Output ($matched | Measure-Object).Count"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_verify],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=watchdog.CREATE_NO_WINDOW,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "0")


class TestMaintenance(unittest.TestCase):
    def test_log_rotation_archiving_and_cache_cleaning_preserves_cookies(self) -> None:
        self.assertEqual(maintenance.MAX_LOG_BYTES, 5 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            profile = base / "cdp_profile"
            cache_dir = profile / "Default" / "Cache" / "sub"
            code_cache = profile / "Default" / "Code Cache"
            network_dir = profile / "Default" / "Network"
            cache_dir.mkdir(parents=True)
            code_cache.mkdir(parents=True)
            network_dir.mkdir(parents=True)

            # Logs (> 5 MB test via large monitor.log, and small hook.log)
            mon_log = base / "monitor.log"
            mon_log.write_bytes(b"x" * (maintenance.MAX_LOG_BYTES + 128))
            hook_log = base / "hook.log"
            hook_log.write_text("small log\n", encoding="utf-8")

            # Protected files
            for fname in (
                "cookies.txt",
                "import json.txt",
                "browser_ua.txt",
                "requirements.txt",
                "config.json",
                "state.json",
                "tiktok_state.json",
            ):
                (base / fname).write_text(f"keep:{fname}", encoding="utf-8")

            # Stale dumps & 7 screenshots with deterministic mtimes
            (base / "ls_dump.json").write_text("{}", encoding="utf-8")
            (base / "debug_page.html").write_text("<html/>", encoding="utf-8")
            base_mtime = time.time() - 1000
            for idx in range(7):
                shot = base / f"err_{idx}.png"
                shot.write_bytes(b"PNGDATA")
                os.utime(shot, (base_mtime + idx * 10, base_mtime + idx * 10))

            # Cache files + protected browser cookie/session files
            (cache_dir / "f_001").write_bytes(b"cache1")
            (code_cache / "js.bin").write_bytes(b"cache2")
            cookies_db = network_dir / "Cookies"
            cookies_db.write_bytes(b"SQLITE_COOKIES")
            legacy_cookies = profile / "Default" / "Cookies"
            legacy_cookies.write_bytes(b"SQLITE_LEGACY")

            summary = maintenance.run_maintenance(
                base_dir=base,
                profile_dir=profile,
                keep_screenshots=5,
            )

            # Log rotation check
            self.assertIn("monitor.log", summary["rotated_logs"])
            self.assertNotIn("hook.log", summary["rotated_logs"])
            self.assertTrue((base / "monitor.log.1").exists())
            self.assertEqual(mon_log.stat().st_size, 0)

            # Archiving & 5 newest PNG retention
            archive_dir = base / "archive"
            self.assertTrue((archive_dir / "ls_dump.json").exists())
            self.assertTrue((archive_dir / "debug_page.html").exists())
            remaining_pngs = sorted(p.name for p in archive_dir.glob("*.png"))
            self.assertEqual(
                remaining_pngs,
                ["err_2.png", "err_3.png", "err_4.png", "err_5.png", "err_6.png"],
            )
            self.assertEqual(sorted(summary["archive"]["pruned"]), ["err_0.png", "err_1.png"])

            # Protected workspace files untouched
            for fname in (
                "cookies.txt",
                "import json.txt",
                "browser_ua.txt",
                "requirements.txt",
                "config.json",
                "state.json",
                "tiktok_state.json",
            ):
                self.assertTrue((base / fname).exists(), f"{fname} must not be moved")

            # Cache cleaned, Cookies preserved
            self.assertEqual(summary["cache"]["removed_files"], 2)
            self.assertFalse((cache_dir / "f_001").exists())
            self.assertFalse((code_cache / "js.bin").exists())
            self.assertEqual(cookies_db.read_bytes(), b"SQLITE_COOKIES")
            self.assertEqual(legacy_cookies.read_bytes(), b"SQLITE_LEGACY")


class TestTextProvider(unittest.TestCase):
    def test_nested_spintax_and_anti_repeat_preserving_state_keys(self) -> None:
        rng = random.Random(42)
        for _ in range(10):
            expanded = text_provider.expand_spintax(
                "{Привет|Топ {выпуск|ролик}} {🔥|🚀} {literal}", rng=rng
            )
            self.assertRegex(
                expanded,
                r"^(Привет|Топ выпуск|Топ ролик) (🔥|🚀) \{literal\}$",
            )

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "username": "alice",
                        "seen_ids": ["111"],
                        "seen_ids_by_target": {"alice": ["111"], "bob": ["222"]},
                        "comment_history": ["Вариант А"],
                    }
                ),
                encoding="utf-8",
            )
            cfg = {"comment_variants": ["Вариант А", "Вариант Б"]}
            chosen = text_provider.choose_comment(cfg, state_path=state_path, rng=random.Random(1))
            self.assertEqual(chosen, "Вариант Б")

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["seen_ids_by_target"], {"alice": ["111"], "bob": ["222"]})
            self.assertEqual(persisted["comment_history"], ["Вариант А", "Вариант Б"])

            # Single static string fallback does not infinite loop
            static_cfg = {"comment_text": "Только один"}
            first = text_provider.choose_comment(static_cfg, state_path=state_path)
            second = text_provider.choose_comment(static_cfg, state_path=state_path)
            self.assertEqual(first, "Только один")
            self.assertEqual(second, "Только один")

    def test_concurrent_state_updates_and_patched_state_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "username": "alice",
                        "seen_ids": ["1"],
                        "seen_ids_by_target": {"alice": ["1"]},
                        "comment_history": ["Init"],
                    }
                ),
                encoding="utf-8",
            )
            cfg = {"comment_variants": ["A", "B", "C"]}

            with (
                mock.patch.object(text_provider, "STATE_PATH", state_path),
                mock.patch.object(monitor, "STATE_PATH", state_path),
            ):
                # choose_comment(cfg) with state_path=None honors patched text_provider.STATE_PATH
                first_pick = text_provider.choose_comment(cfg, rng=random.Random(7))
                self.assertIn(first_pick, ("A", "B", "C"))

                errors: list[BaseException] = []

                def _monitor_writer() -> None:
                    try:
                        for i in range(2, 14):
                            monitor._record_polled_videos(
                                "alice",
                                "alice",
                                [{"id": str(i), "url": f"https://www.tiktok.com/@alice/video/{i}"}],
                            )
                    except BaseException as exc:
                        errors.append(exc)

                def _text_writer() -> None:
                    try:
                        local_rng = random.Random(99)
                        for _ in range(12):
                            text_provider.choose_comment(cfg, rng=local_rng)
                    except BaseException as exc:
                        errors.append(exc)

                t1 = threading.Thread(target=_monitor_writer)
                t2 = threading.Thread(target=_text_writer)
                t1.start()
                t2.start()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)

            self.assertEqual(errors, [])
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            for vid_num in range(1, 14):
                self.assertIn(str(vid_num), final_state["seen_ids_by_target"]["alice"])
            self.assertGreaterEqual(len(final_state["comment_history"]), 13)


class TestSessionGuard(unittest.TestCase):
    def test_valid_session_backs_up_state_and_netscape_cookies(self) -> None:
        self.assertTrue(
            session_guard.is_logged_in_payload(
                {"message": "success", "error_code": 0, "data": {"user_id": "12345"}}
            )
        )
        self.assertFalse(
            session_guard.is_logged_in_payload(
                {"message": "error", "error_code": 7, "data": {}}
            )
        )

        cookies = [
            {
                "name": "sessionid",
                "value": "sess_abc",
                "domain": ".tiktok.com",
                "path": "/",
                "secure": True,
                "expires": 1999999999.75,
            },
            {
                "name": "sid_tt",
                "value": "sid_xyz",
                "domain": ".tiktok.com",
                "path": "/",
                "secure": False,
                "expires": -1,
            },
        ]
        context = mock.MagicMock()
        context.cookies.return_value = cookies

        def _fake_storage_state(path: str | None = None):
            data = {"cookies": cookies, "origins": []}
            if path:
                Path(path).write_text(json.dumps(data), encoding="utf-8")
            return data

        context.storage_state.side_effect = _fake_storage_state

        page = mock.MagicMock()
        page.is_closed.return_value = False
        page.url = "https://www.tiktok.com/@alice"
        login_loc = mock.MagicMock()
        login_loc.count.return_value = 0
        page.locator.return_value.first = login_loc
        page.evaluate.return_value = {
            "ok": True,
            "status": 200,
            "data": {"message": "success", "error_code": 0, "data": {"user_id": "998877"}},
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tstate = tmp_dir / "tiktok_state.json"
            ctxt = tmp_dir / "cookies.txt"

            res = session_guard.check_session_in_context(
                context,
                page,
                backup_on_valid=True,
                state_path=tstate,
                cookies_txt_path=ctxt,
                windows_toast=False,
            )

            self.assertEqual(res, {"authenticated": True, "user_id": "998877", "reason": "ok"})
            self.assertTrue(tstate.exists())
            self.assertTrue(ctxt.exists())
            netscape = ctxt.read_text(encoding="utf-8").splitlines()
            self.assertEqual(netscape[0], "# Netscape HTTP Cookie File")
            # Integer epoch expiration (no floats, -1 converted to 0)
            self.assertEqual(netscape[1].split("\t")[4], "1999999999")
            self.assertEqual(netscape[2].split("\t")[4], "0")

    def test_logged_out_session_alerts_critical_and_preserves_existing_backups(self) -> None:
        context = mock.MagicMock()
        context.cookies.return_value = []
        page = mock.MagicMock()
        page.is_closed.return_value = False
        page.url = "https://www.tiktok.com/"
        login_loc = mock.MagicMock()
        login_loc.count.return_value = 1
        login_loc.is_visible.return_value = True
        page.locator.return_value.first = login_loc
        page.evaluate.return_value = {
            "ok": True,
            "status": 200,
            "data": {"message": "error", "error_code": 1000, "data": {}},
        }

        logger = mock.MagicMock(spec=logging.Logger)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tstate = tmp_dir / "tiktok_state.json"
            ctxt = tmp_dir / "cookies.txt"
            tstate.write_text('{"preserved": true}', encoding="utf-8")
            ctxt.write_text("# preserved\n", encoding="utf-8")

            with mock.patch.object(session_guard, "_show_windows_toast") as m_toast:
                res = session_guard.check_session_in_context(
                    context,
                    page,
                    backup_on_valid=True,
                    state_path=tstate,
                    cookies_txt_path=ctxt,
                    logger=logger,
                    windows_toast=True,
                )

            self.assertFalse(res["authenticated"])
            logger.critical.assert_called_once()
            self.assertIn("Войдите в TikTok", logger.critical.call_args.args[0])
            m_toast.assert_called_once()
            self.assertEqual(tstate.read_text(encoding="utf-8"), '{"preserved": true}')
            self.assertEqual(ctxt.read_text(encoding="utf-8"), "# preserved\n")

    def test_unreachable_cdp_returns_cdp_unavailable_without_logout_alert(self) -> None:
        with (
            mock.patch.object(session_guard, "_is_cdp_reachable", return_value=False),
            mock.patch.object(session_guard, "notify_session_expired") as m_notify,
        ):
            res = session_guard.verify_cdp_session("http://127.0.0.1:9222")
        self.assertEqual(
            res, {"authenticated": False, "user_id": "", "reason": "cdp_unavailable"}
        )
        m_notify.assert_not_called()

    def test_verify_cdp_session_discovers_tiktok_tab_and_monitor_reuses_context(self) -> None:
        blank_page = mock.MagicMock()
        blank_page.is_closed.return_value = False
        blank_page.url = "about:blank"

        tiktok_page = mock.MagicMock()
        tiktok_page.is_closed.return_value = False
        tiktok_page.url = "https://www.tiktok.com/@alice"
        login_loc = mock.MagicMock()
        login_loc.count.return_value = 0
        tiktok_page.locator.return_value.first = login_loc
        tiktok_page.evaluate.return_value = {
            "ok": True,
            "status": 200,
            "data": {"message": "success", "error_code": 0, "data": {"user_id": "42"}},
        }

        context = mock.MagicMock()
        context.pages = [blank_page, tiktok_page]
        context.cookies.return_value = [{"name": "sessionid", "value": "valid"}]

        browser = mock.MagicMock()
        browser.contexts = [context]
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser
        pw_cm = mock.MagicMock()
        pw_cm.__enter__.return_value = pw
        pw_cm.__exit__.return_value = False

        with (
            mock.patch.object(session_guard, "_is_cdp_reachable", return_value=True),
            mock.patch.object(session_guard, "sync_playwright", return_value=pw_cm),
        ):
            res = session_guard.verify_cdp_session(
                "http://127.0.0.1:9222", backup_on_valid=False, windows_toast=False
            )

        self.assertEqual(res, {"authenticated": True, "user_id": "42", "reason": "ok"})
        tiktok_page.evaluate.assert_called_once()
        blank_page.evaluate.assert_not_called()

        # monitor._run_periodic_session_check reuses active poller context without verify_cdp_session
        fake_poller = mock.MagicMock()
        fake_poller._context = None
        fake_poller._page = tiktok_page
        tiktok_page.context = context
        logger = mock.MagicMock(spec=logging.Logger)
        with (
            mock.patch.object(monitor.session_guard, "check_session_in_context") as m_ctx_check,
            mock.patch.object(monitor.session_guard, "verify_cdp_session") as m_verify,
        ):
            monitor._run_periodic_session_check(
                fake_poller,
                "http://127.0.0.1:9222",
                {"windows_toast": False, "server_mode": True},
                logger,
            )
        m_ctx_check.assert_called_once()
        self.assertIs(m_ctx_check.call_args.args[0], context)
        m_verify.assert_not_called()


class TestCaptchaDetector(unittest.TestCase):
    def test_detects_captcha_foregrounds_beeps_and_resumes_when_solved(self) -> None:
        page = mock.MagicMock()

        # Visible only on .captcha_verify_container for first 2 checks, then solved
        checks = {"n": 0}

        def _locator_side_effect(selector: str):
            loc_wrap = mock.MagicMock()
            first = mock.MagicMock()
            if selector == ".captcha_verify_container":
                def _count():
                    return 1 if checks["n"] < 2 else 0

                def _visible():
                    return checks["n"] < 2

                first.count.side_effect = _count
                first.is_visible.side_effect = _visible
            else:
                first.count.return_value = 0
                first.is_visible.return_value = False
            loc_wrap.first = first
            return loc_wrap

        page.locator.side_effect = _locator_side_effect
        self.assertTrue(captcha_detector.has_captcha(page))

        on_detected = mock.MagicMock()

        def _sleep_side_effect(_sec: float) -> None:
            checks["n"] += 1

        with (
            mock.patch.object(captcha_detector, "bring_edge_to_front") as m_front,
            mock.patch.object(captcha_detector, "play_alert_beep") as m_beep,
            mock.patch.object(captcha_detector.time, "sleep", side_effect=_sleep_side_effect),
        ):
            solved = captcha_detector.wait_until_captcha_solved(
                page, poll_interval=0.1, timeout_sec=5.0, on_detected=on_detected
            )

        self.assertTrue(solved)
        m_front.assert_called_once_with(page)
        m_beep.assert_called_once()
        on_detected.assert_called_once()


class TestUiAutofill(unittest.TestCase):
    def test_route_blocking_tab_limit_and_fallback_selectors(self) -> None:
        # 1. Verify route blocking installed BEFORE goto inside open_or_get_page
        events: list[str] = []
        route_handlers: list = []

        new_page = mock.MagicMock()
        new_page.url = "about:blank"

        def _register_route(pattern: str, handler):
            events.append(f"route:{pattern}")
            route_handlers.append(handler)

        def _goto(url: str, **_kwargs):
            events.append(f"goto:{url}")
            new_page.url = url

        new_page.route.side_effect = _register_route
        new_page.goto.side_effect = _goto

        old_page_1 = mock.MagicMock()
        old_page_1.url = "https://www.tiktok.com/@old1"
        old_page_2 = mock.MagicMock()
        old_page_2.url = "https://www.tiktok.com/@old2"

        ctx = mock.MagicMock()
        ctx.pages = [old_page_1, old_page_2]
        ctx.new_page.return_value = new_page

        def _append_new_page():
            ctx.pages.append(new_page)
            return new_page

        ctx.new_page.side_effect = _append_new_page

        browser = mock.MagicMock()
        browser.contexts = [ctx]

        with mock.patch.object(ui_autofill_test, "log_msg"):
            page = ui_autofill_test.open_or_get_page(
                browser, "https://www.tiktok.com/@u/video/123"
            )

        self.assertIs(page, new_page)
        # 1. Verify open_or_get_page does NOT attach global page.route("**/*") and enforces max_tabs=2
        self.assertEqual(
            events,
            ["goto:https://www.tiktok.com/@u/video/123"],
        )
        new_page.route.assert_not_called()
        # Tab limit enforced (3 pages -> 1 old page closed)
        old_page_1.close.assert_called_once()
        new_page.close.assert_not_called()
        # Verify STEALTH_INIT_SCRIPT does not override navigator.webdriver
        self.assertNotIn("webdriver", ui_autofill_test.STEALTH_INIT_SCRIPT)

        # 2. Verify all 3 fallback selectors work
        for active_sel in ui_autofill_test.COMMENT_INPUT_SELECTORS:
            pg = mock.MagicMock()

            def _make_loc(sel: str, target_sel: str = active_sel):
                wrap = mock.MagicMock()
                first = mock.MagicMock()
                first.count.return_value = 1 if sel == target_sel else 0
                first.is_visible.return_value = sel == target_sel
                wrap.first = first
                return wrap

            pg.locator.side_effect = _make_loc
            found = ui_autofill_test.find_visible_comment_input(pg)
            self.assertIsNotNone(found)

    def test_should_block_request_allows_dot_mp4_in_username_and_blocks_assets(self) -> None:
        cases = [
            ("document", "https://www.tiktok.com/@dj.mp4/video/123", False),
            ("document", "https://www.tiktok.com/@user.woff2/video/123?ref=.mp4", False),
            ("xhr", "https://www.tiktok.com/api/comment/publish/?file=.mp4", False),
            ("other", "https://v16.tiktokcdn.com/video/clip.mp4?expire=1", True),
            ("other", "https://sf16.tiktokcdn.com/font/Roboto.woff2", True),
            ("media", "https://v16.tiktokcdn.com/stream", True),
            ("font", "https://sf16.tiktokcdn.com/font", True),
        ]
        for rtype, url, expected_blocked in cases:
            req = mock.MagicMock()
            req.resource_type = rtype
            req.url = url
            self.assertEqual(
                ui_autofill_test._should_block_request(req),
                expected_blocked,
                f"Unexpected block result for {rtype} {url}",
            )

    def test_run_autofill_test_publish_verification_and_cdp_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hook_log = tmp_dir / "hook.log"
            state_path = tmp_dir / "tiktok_state.json"

            page = mock.MagicMock()
            page.url = "https://www.tiktok.com/@u/video/999"
            comment_loc = mock.MagicMock()
            comment_loc.count.return_value = 1
            comment_loc.is_visible.return_value = True
            comment_loc.text_content.return_value = "Первый! 🔥"
            post_btn = mock.MagicMock()
            post_btn.get_attribute.return_value = None

            def _page_locator(sel: str):
                wrap = mock.MagicMock()
                if sel == '[data-e2e="comment-post"]':
                    wrap.first = post_btn
                elif sel == '[data-e2e="comment-input"]':
                    wrap.first = comment_loc
                else:
                    empty = mock.MagicMock()
                    empty.count.return_value = 0
                    empty.is_visible.return_value = False
                    wrap.first = empty
                return wrap

            page.locator.side_effect = _page_locator

            # Valid 200 response with status_code=0 and comment.cid -> SUCCESS
            resp_obj = mock.MagicMock()
            resp_obj.status = 200
            resp_obj.json.return_value = {"status_code": 0, "comment": {"cid": "77123456789"}}
            expect_cm = mock.MagicMock()
            expect_cm.__enter__.return_value = mock.MagicMock(value=resp_obj)
            expect_cm.__exit__.return_value = False
            page.expect_response.return_value = expect_cm

            context = mock.MagicMock()
            context.cookies.return_value = [{"name": "sessionid", "value": "ok"}]
            context.pages = [page]
            browser = mock.MagicMock()
            browser.contexts = [context]

            pw = mock.MagicMock()
            pw.chromium.connect_over_cdp.return_value = browser
            pw_cm = mock.MagicMock()
            pw_cm.__enter__.return_value = pw
            pw_cm.__exit__.return_value = False

            cfg = {"comment_text": "Первый! 🔥", "windows_toast": False}

            with (
                mock.patch.object(ui_autofill_test, "BASE_DIR", tmp_dir),
                mock.patch.object(ui_autofill_test, "LOG_PATH", hook_log),
                mock.patch.object(ui_autofill_test, "STATE_PATH", state_path),
                mock.patch.object(ui_autofill_test, "load_config", return_value=cfg),
                mock.patch.object(
                    ui_autofill_test.text_provider, "choose_comment", return_value="Первый! 🔥"
                ),
                mock.patch.object(ui_autofill_test, "launch_edge_if_needed"),
                mock.patch.object(ui_autofill_test, "sync_playwright", return_value=pw_cm),
                mock.patch.object(
                    ui_autofill_test.session_guard,
                    "check_session_in_context",
                    return_value={"authenticated": True, "user_id": "1", "reason": "ok"},
                ),
                mock.patch.object(
                    ui_autofill_test.captcha_detector,
                    "wait_until_captcha_solved",
                    return_value=True,
                ),
                mock.patch.object(ui_autofill_test.time, "sleep"),
            ):
                ok = ui_autofill_test.run_autofill_test("https://www.tiktok.com/@u/video/999")
                self.assertTrue(ok)
                self.assertIn("SUCCESS: Autofill test completed", hook_log.read_text(encoding="utf-8"))

                # HTTP 200 without comment.cid -> SHADOW_FILTERED (returns False)
                resp_obj.json.return_value = {"status_code": 0, "comment": {}}
                self.assertFalse(
                    ui_autofill_test.run_autofill_test("https://www.tiktok.com/@u/video/999")
                )
                self.assertIn("SHADOW_FILTERED:", hook_log.read_text(encoding="utf-8"))

                # HTTP 500 publish failure -> returns False and logs ERROR
                resp_obj.status = 500
                self.assertFalse(
                    ui_autofill_test.run_autofill_test("https://www.tiktok.com/@u/video/999")
                )
                self.assertIn("HTTP status 500", hook_log.read_text(encoding="utf-8"))

                # CDP error -> logs ERROR and returns False
                pw.chromium.connect_over_cdp.side_effect = RuntimeError("CDP down")
                self.assertFalse(
                    ui_autofill_test.run_autofill_test("https://www.tiktok.com/@u/video/999")
                )
                self.assertIn("ERROR: CDP down", hook_log.read_text(encoding="utf-8"))

    def test_residential_proxy_parsing_and_tg_shadow_filtered_status(self) -> None:
        self.assertIsNone(ui_autofill_test._parse_playwright_proxy(""))
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("socks5://127.0.0.1:40000"),
            {"server": "socks5://127.0.0.1:40000"},
        )
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("socks5h://127.0.0.1:40000"),
            {"server": "socks5://127.0.0.1:40000"},
        )
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("http://127.0.0.1:40000"),
            {"server": "http://127.0.0.1:40000"},
        )
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("http://u1:p1@1.2.3.4:8080"),
            {"server": "http://1.2.3.4:8080", "username": "u1", "password": "p1"},
        )
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("socks5://u1:p1@1.2.3.4:8080"),
            {"server": "http://1.2.3.4:8080", "username": "u1", "password": "p1"},
        )
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("socks5h://u1:p1@1.2.3.4:8080"),
            {"server": "http://1.2.3.4:8080", "username": "u1", "password": "p1"},
        )
        self.assertEqual(
            ui_autofill_test._parse_playwright_proxy("1.2.3.4:3128"),
            {"server": "http://1.2.3.4:3128"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            hlog = Path(tmp) / "hook.log"
            hlog.write_text(
                "[2026-12-09 22:00:00] [UI_AUTOFILL_TEST] SHADOW_FILTERED: no cid\n",
                encoding="utf-8",
            )
            self.assertIn("SHADOW_FILTERED:", tg_notifier.read_latest_hook_result(hlog))


class TestMonitorIntegration(unittest.TestCase):
    def test_monitor_py_exists(self) -> None:
        self.assertTrue((BASE_DIR / "monitor.py").is_file())
        self.assertFalse((BASE_DIR / "monitor.pyw").exists())

    def test_multi_target_polling_seen_ids_hook_argv_and_cdp_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            state_path = tmp_dir / "state.json"
            log_path = tmp_dir / "monitor.log"
            hook_script = tmp_dir / "fake_hook.py"
            hook_marker = tmp_dir / "hook_argv.txt"
            hook_script.write_text(
                "import sys\n"
                "from pathlib import Path\n"
                f"Path({str(hook_marker)!r}).write_text(sys.argv[1], encoding='utf-8')\n"
                "print('SUCCESS: fake hook ok')\n",
                encoding="utf-8",
            )

            cfg_data = {
                "targets": [
                    {"username": "alice", "sec_uid": "SEC_A"},
                    {"username": "bob", "sec_uid": "SEC_B"},
                ],
                "fast_poll_interval_seconds": 4.0,
                "check_interval_seconds": 25,
                "jitter_seconds": 1,
                "server_mode": True,
                "on_new_video_script": hook_script.name,
                "telegram_bot_token": "",
                "telegram_chat_id": "",
            }
            cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
            state_path.write_text(
                json.dumps(
                    {
                        "username": "alice",
                        "seen_ids": ["100"],
                        "comment_history": ["Первый!"],
                    }
                ),
                encoding="utf-8",
            )

            # Cycle 1 (CDP): alice gets new video 101; bob gets baseline 200
            # Cycle 2 (yt-dlp fallback): no new videos, verify >=10s sleep then KeyboardInterrupt
            sleep_calls: list[float] = []

            class _FakePoller:
                def __init__(self, **_kwargs):
                    self.last_source = "cdp"
                    self.calls = 0

                def fetch_recent_videos(self, username: str, **_kwargs):
                    self.calls += 1
                    if self.calls <= 2:
                        self.last_source = "cdp"
                        if username == "alice":
                            return [
                                {"id": "101", "url": "https://www.tiktok.com/@alice/video/101"},
                                {"id": "100", "url": "https://www.tiktok.com/@alice/video/100"},
                            ]
                        return [{"id": "200", "url": "https://www.tiktok.com/@bob/video/200"}]
                    self.last_source = "yt-dlp"
                    if username == "alice":
                        return [{"id": "101", "url": "https://www.tiktok.com/@alice/video/101"}]
                    return [{"id": "200", "url": "https://www.tiktok.com/@bob/video/200"}]

                def close(self):
                    return None

            def _fake_sleep(secs: float) -> None:
                sleep_calls.append(secs)
                # Stop at the end of cycle 2 (main loop sleep after yt-dlp poll)
                if len(sleep_calls) >= 4:
                    raise KeyboardInterrupt()

            mon_logger = logging.getLogger("test_monitor_integration")
            mon_logger.handlers.clear()
            mon_logger.addHandler(logging.NullHandler())

            with (
                mock.patch.object(monitor, "BASE_DIR", tmp_dir),
                mock.patch.object(monitor, "CONFIG_PATH", cfg_path),
                mock.patch.object(monitor, "STATE_PATH", state_path),
                mock.patch.object(monitor, "LOG_PATH", log_path),
                mock.patch.object(monitor, "setup_logging", return_value=mon_logger),
                mock.patch.object(monitor, "acquire_single_instance_mutex", return_value=1),
                mock.patch.object(monitor.maintenance, "run_maintenance"),
                mock.patch.object(monitor.fast_poller, "FastPoller", _FakePoller),
                mock.patch.object(
                    monitor.session_guard,
                    "verify_cdp_session",
                    return_value={"authenticated": False, "user_id": "", "reason": "cdp_unavailable"},
                ),
                mock.patch.object(monitor.time, "sleep", side_effect=_fake_sleep),
            ):
                rc = monitor.run_monitor()

            self.assertEqual(rc, 0)
            # Wait briefly for spawned fake_hook.py subprocess to write hook_marker & exit
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (
                not hook_marker.exists() or not (tmp_dir / "hook.log").exists()
            ):
                time.sleep(0.05)
            time.sleep(0.15)

            self.assertEqual(
                hook_marker.read_text(encoding="utf-8"),
                "https://www.tiktok.com/@alice/video/101",
            )
            hook_log_text = (tmp_dir / "hook.log").read_text(encoding="utf-8")
            self.assertIn("SUCCESS: fake hook ok", hook_log_text)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["seen_ids_by_target"]["alice"], ["101", "100"])
            self.assertEqual(saved["seen_ids_by_target"]["bob"], ["200"])
            self.assertEqual(saved["comment_history"], ["Первый!"])

            # Sleep calls: [target_jitter_1 (~0.3-1.0), cdp_interval (~4.0-5.0), target_jitter_2, ytdlp_interval (>=25)]
            self.assertEqual(len(sleep_calls), 4)
            self.assertGreaterEqual(sleep_calls[1], 4.0)
            self.assertLessEqual(sleep_calls[1], 5.1)
            self.assertGreaterEqual(sleep_calls[3], 25.0)


class TestDashboard(unittest.TestCase):
    def test_dashboard_http_endpoints_and_set_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps({"username": "old_user", "cdp_port": 9222, "proxy_forwarder_port": 18080}),
                encoding="utf-8",
            )
            (tmp_dir / "monitor.log").write_text("line1 <script>alert(1)</script>\nline2\n", encoding="utf-8")
            (tmp_dir / "hook.log").write_text("[UI] SUCCESS: ok\n", encoding="utf-8")

            srv = dashboard.create_server(
                "127.0.0.1",
                0,
                base_dir=tmp_dir,
                config_path=cfg_path,
                e2e_runner=lambda u: {"ok": True, "url": u or "default"},
                edge_restarter=lambda: {"ok": True, "cdp_port": 9222},
                sec_uid_resolver=lambda u: f"MS4w_{u}",
            )
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with mock.patch.object(dashboard, "is_monitor_running", return_value=True):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5.0) as r:
                        self.assertEqual(r.status, 200)
                        html_body = r.read().decode("utf-8")
                    self.assertIn("Тестовый прогон E2E", html_body)
                    self.assertIn("Перезапустить Edge", html_body)
                    self.assertIn("Сменить цель", html_body)
                    self.assertIn("@old_user", html_body)
                    self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_body)

                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5.0) as r:
                        self.assertEqual(r.status, 200)
                        st = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(st["monitor_running"])
                    self.assertEqual(st["current_target"], "old_user")
                    self.assertEqual(st["hook_log_tail"], ["[UI] SUCCESS: ok"])

                # Valid POST /api/action/set-target
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/action/set-target",
                    data=json.dumps({"username": "@new_target"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5.0) as r:
                    self.assertEqual(r.status, 200)
                    res_data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(res_data["ok"])
                self.assertEqual(res_data["username"], "new_target")

                updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(updated_cfg["username"], "new_target")
                self.assertEqual(updated_cfg["sec_uid"], "MS4w_new_target")
                self.assertEqual(
                    updated_cfg["targets"],
                    [{"username": "new_target", "sec_uid": "MS4w_new_target"}],
                )

                # Empty username -> 400
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/action/set-target",
                    data=json.dumps({"username": "   "}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                    urllib.request.urlopen(bad_req, timeout=5.0)
                self.assertEqual(ctx_err.exception.code, 400)
                ctx_err.exception.close()

                # Invalid Content-Length: abc -> HTTP 400 JSON (does not drop socket)
                with socket.create_connection(("127.0.0.1", port), timeout=5.0) as raw_sock:
                    raw_sock.sendall(
                        b"POST /api/action/set-target HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: abc\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    raw_resp = b""
                    while True:
                        chunk = raw_sock.recv(4096)
                        if not chunk:
                            break
                        raw_resp += chunk
                self.assertIn(b"400", raw_resp.split(b"\r\n", 1)[0])
                self.assertIn(b"Invalid Content-Length", raw_resp)

                # Concurrent GET / and GET /api/status burst
                burst_errors: list[BaseException] = []
                burst_statuses: list[int] = []
                burst_lock = threading.Lock()

                def _burst_worker(idx: int) -> None:
                    try:
                        ep = "/" if idx % 2 == 0 else "/api/status"
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=5.0) as br:
                            br.read()
                            with burst_lock:
                                burst_statuses.append(br.status)
                    except BaseException as exc:
                        with burst_lock:
                            burst_errors.append(exc)

                with mock.patch.object(dashboard, "is_monitor_running", return_value=True):
                    threads = [threading.Thread(target=_burst_worker, args=(i,)) for i in range(12)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=10.0)
                self.assertEqual(burst_errors, [])
                self.assertEqual(burst_statuses, [200] * 12)
            finally:
                srv.shutdown()
                srv.server_close()


class TestTgNotifier(unittest.TestCase):
    def test_noop_when_token_empty_and_formatting_and_commands(self) -> None:
        empty_cfg = {"telegram_bot_token": "", "telegram_chat_id": ""}
        self.assertFalse(tg_notifier.is_configured(empty_cfg))
        with mock.patch.object(tg_notifier.urllib.request, "urlopen") as m_open:
            self.assertFalse(tg_notifier.send_message("", "123", "hi"))
            self.assertFalse(tg_notifier.notify_new_video_result(empty_cfg, "u", "https://tiktok.com/@u/video/1"))
        m_open.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            hook_log = tmp_dir / "hook.log"
            hook_log.write_text(
                "[1] [UI_AUTOFILL_TEST] Starting E2E autofill test for URL: https://www.tiktok.com/@u/video/55\n"
                "[2] [UI_AUTOFILL_TEST] SUCCESS: Autofill test completed for https://www.tiktok.com/@u/video/55\n",
                encoding="utf-8",
            )
            cfg = {
                "username": "u",
                "sec_uid": "",
                "comment_text": "Старый",
                "comment_variants": ["Старый"],
                "telegram_bot_token": "tok123",
                "telegram_chat_id": "777",
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            # No-op poll_once when token empty
            cfg_empty_path = tmp_dir / "empty_cfg.json"
            cfg_empty_path.write_text(json.dumps(empty_cfg), encoding="utf-8")
            bot_noop = tg_notifier.TelegramBotHandler(cfg_empty_path)
            self.assertEqual(bot_noop.poll_once(offset=10), 10)
            self.assertIsNone(bot_noop.start_background())

            # Rich notification formatting
            resp_ok = mock.MagicMock()
            resp_ok.status = 200
            resp_ok.read.return_value = b'{"ok": true}'
            resp_ok.__enter__.return_value = resp_ok
            resp_ok.__exit__.return_value = False
            with mock.patch.object(
                tg_notifier.urllib.request, "urlopen", return_value=resp_ok
            ) as m_open:
                sent = tg_notifier.notify_new_video_result(
                    cfg,
                    "u",
                    "https://www.tiktok.com/@u/video/55",
                    reaction_time_sec=1.25,
                    hook_log_path=hook_log,
                )
            self.assertTrue(sent)
            req = m_open.call_args.args[0]
            body = req.data.decode("utf-8")
            self.assertIn("video%2F55", body)
            self.assertIn("1.25", body)
            self.assertIn("SUCCESS", body)

            # Bot commands
            bot = tg_notifier.TelegramBotHandler(
                cfg_path,
                status_provider=lambda: {
                    "monitor_running": True,
                    "cdp_port": 9222,
                    "cdp_port_open": True,
                    "proxy_port": 18080,
                    "proxy_port_open": True,
                    "session_ok": True,
                    "targets": ["@u"],
                },
                screenshot_provider=lambda: b"\x89PNG\r\n\x1a\nFAKEPNG",
                sec_uid_resolver=lambda u: f"MS4w_{u}",
            )

            # Unauthorized chat_id rejected
            unauth, _ = bot.handle_command("/status", "999")
            self.assertIn("запрещ", unauth.lower())

            st_reply, st_photo = bot.handle_command("/status@mybot", "777")
            self.assertIsNone(st_photo)
            self.assertIn("работает", st_reply)

            t_reply, _ = bot.handle_command("/target @friend", "777")
            self.assertIn("@friend", t_reply)
            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["username"], "friend")
            self.assertEqual(updated["sec_uid"], "MS4w_friend")

            txt_reply, _ = bot.handle_command("/text Новый коммент!", "777")
            self.assertIn("Новый коммент!", txt_reply)
            updated2 = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated2["comment_text"], "Новый коммент!")
            self.assertEqual(updated2["comment_variants"], ["Новый коммент!"])

            sc_reply, sc_bytes = bot.handle_command("/screenshot", "777")
            self.assertIn("Скриншот", sc_reply)
            self.assertEqual(sc_bytes, b"\x89PNG\r\n\x1a\nFAKEPNG")

    def test_notify_new_video_result_proxy_empty_vs_none(self) -> None:
        cfg = {
            "telegram_bot_token": "tok123",
            "telegram_chat_id": "777",
            "proxy": "http://legacy:8000",
            "proxies_list": ["http://pool1:8000"],
            "proxy_forwarder_port": 18080,
        }
        with tempfile.TemporaryDirectory() as tmp:
            hook_log = Path(tmp) / "hook.log"
            hook_log.write_text("SUCCESS: ok\n", encoding="utf-8")

            # Explicit proxy="" must force direct mode (proxy="") rather than falling back to config["proxy"]
            with mock.patch.object(tg_notifier, "send_message", return_value=True) as m_send:
                tg_notifier.notify_new_video_result(
                    cfg, "u", "https://www.tiktok.com/@u/video/1", hook_log_path=hook_log, proxy=""
                )
            self.assertEqual(m_send.call_args.kwargs["proxy"], "")

            # proxy=None resolves local forwarder 18080 when open, else proxies_list[0]/proxy
            with (
                mock.patch.object(tg_notifier, "_is_port_open", return_value=True),
                mock.patch.object(tg_notifier, "send_message", return_value=True) as m_send,
            ):
                tg_notifier.notify_new_video_result(
                    cfg, "u", "https://www.tiktok.com/@u/video/1", hook_log_path=hook_log, proxy=None
                )
            self.assertEqual(m_send.call_args.kwargs["proxy"], "http://127.0.0.1:18080")

            with (
                mock.patch.object(tg_notifier, "_is_port_open", return_value=False),
                mock.patch.object(tg_notifier, "send_message", return_value=True) as m_send,
            ):
                tg_notifier.notify_new_video_result(
                    cfg, "u", "https://www.tiktok.com/@u/video/1", hook_log_path=hook_log, proxy=None
                )
            self.assertEqual(m_send.call_args.kwargs["proxy"], "http://pool1:8000")


class TestCli(unittest.TestCase):
    def test_control_bat_and_menu_actions_1_to_8(self) -> None:
        bat = (BASE_DIR / "control.bat").read_text(encoding="utf-8")
        self.assertIn("cli.py", bat)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "username": "initial_user",
                        "sec_uid": "",
                        "comment_text": "Old",
                        "comment_variants": ["Old"],
                        "proxy": "http://u:p@1.2.3.4:8000",
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / "ui_autofill_test.py").write_text("pass\n", encoding="utf-8")
            (tmp_dir / "monitor.py").write_text("pass\n", encoding="utf-8")
            (tmp_dir / "watchdog.py").write_text("pass\n", encoding="utf-8")
            (tmp_dir / "dashboard.py").write_text("pass\n", encoding="utf-8")
            (tmp_dir / "proxy_manager.py").write_text("pass\n", encoding="utf-8")
            (tmp_dir / "monitor.log").write_text("mon line\n", encoding="utf-8")
            (tmp_dir / "hook.log").write_text("hook line\n", encoding="utf-8")
            (tmp_dir / "watchdog.log").write_text("wd line\n", encoding="utf-8")

            # Choice 1: Status
            out1: list[str] = []
            with (
                mock.patch.object(cli, "is_script_running", return_value=True),
                mock.patch.object(cli, "is_port_open", return_value=True),
            ):
                rc1 = cli.run_menu_action("1", base_dir=tmp_dir, config_path=cfg_path, output_fn=out1.append)
            self.assertEqual(rc1, 0)
            self.assertIn("Монитор", "\n".join(out1))

            # Choice 2: Open Edge for manual login
            with (
                mock.patch.object(cli, "_ensure_proxy_daemon") as m_ep,
                mock.patch.object(cli, "_launch_edge_detached") as m_edge,
            ):
                rc2 = cli.run_menu_action("2", base_dir=tmp_dir, config_path=cfg_path, output_fn=lambda _: None)
            self.assertEqual(rc2, 0)
            m_ep.assert_called_once()
            m_edge.assert_called_once()

            # Choice 3: Change @username with sec_uid resolver
            rc3 = cli.run_menu_action(
                "3",
                base_dir=tmp_dir,
                config_path=cfg_path,
                username="@changed_user",
                sec_uid_resolver=lambda u: f"MS4w_{u}",
                output_fn=lambda _: None,
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(
                json.loads(cfg_path.read_text(encoding="utf-8"))["username"],
                "changed_user",
            )

            # Choice 4: Change text
            rc4 = cli.run_menu_action(
                "4",
                base_dir=tmp_dir,
                config_path=cfg_path,
                text="{Новый|Топ} текст",
                output_fn=lambda _: None,
            )
            self.assertEqual(rc4, 0)
            cfg_after_4 = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after_4["comment_text"], "{Новый|Топ} текст")
            self.assertEqual(cfg_after_4["comment_variants"], ["{Новый|Топ} текст"])

            # Choice 5: Run E2E autofill test
            with mock.patch.object(
                cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
            ) as m_run:
                rc5 = cli.run_menu_action(
                    "5",
                    base_dir=tmp_dir,
                    config_path=cfg_path,
                    url="https://www.tiktok.com/@u/video/12345",
                    output_fn=lambda _: None,
                )
            self.assertEqual(rc5, 0)
            self.assertIn("https://www.tiktok.com/@u/video/12345", m_run.call_args.args[0])

            # Choice 6: Launch all in background
            with (
                mock.patch.object(cli, "_ensure_proxy_daemon"),
                mock.patch.object(cli, "is_port_open", return_value=False),
                mock.patch.object(cli, "is_script_running", return_value=False),
                mock.patch.object(cli, "_launch_edge_detached") as m_edge6,
                mock.patch.object(cli, "_spawn_detached") as m_spawn,
            ):
                rc6 = cli.run_menu_action("6", base_dir=tmp_dir, config_path=cfg_path, output_fn=lambda _: None)
            self.assertEqual(rc6, 0)
            m_edge6.assert_called_once()
            self.assertEqual(m_spawn.call_count, 3)

            # Choice 7: Stop all (MUST stop watchdog.py FIRST!)
            stop_order: list[str] = []

            def _fake_stop(ptype: str, marker: str) -> int:
                stop_order.append(f"{ptype}:{marker}")
                return 1

            with mock.patch.object(cli, "stop_processes_by_marker", side_effect=_fake_stop):
                rc7 = cli.run_menu_action("7", base_dir=tmp_dir, config_path=cfg_path, output_fn=lambda _: None)
            self.assertEqual(rc7, 0)
            self.assertEqual(stop_order[0], "python:watchdog.py")
            self.assertIn("python:monitor.py", stop_order)
            self.assertIn("python:proxy_manager.py", stop_order)
            self.assertIn("python:dashboard.py", stop_order)
            self.assertIn("msedge:--remote-debugging-port=9222", stop_order)

            # Choice 8: Show recent logs
            out8: list[str] = []
            rc8 = cli.run_menu_action("8", base_dir=tmp_dir, config_path=cfg_path, output_fn=out8.append)
            self.assertEqual(rc8, 0)
            joined8 = "\n".join(out8)
            self.assertIn("mon line", joined8)
            self.assertIn("hook line", joined8)
            self.assertIn("wd line", joined8)


class TestTestLatestTelegramReporting(unittest.TestCase):
    def test_send_document_and_report_direct_without_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            mon_log = tmp_dir / "monitor.log"
            hook_log = tmp_dir / "hook.log"
            err_png = tmp_dir / "ui_autofill_error.png"
            mon_log.write_text("monitor log line\n", encoding="utf-8")
            hook_log.write_text("[UI_AUTOFILL_TEST] SHADOW_FILTERED: cid missing\n", encoding="utf-8")
            err_png.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")

            cfg = {
                "telegram_bot_token": "123456:ABC",
                "telegram_chat_id": "999999",
                "proxy": "socks5://127.0.0.1:40000",
            }
            calls: list[tuple[str, str]] = []

            class _FakeResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return b'{"ok": true}'

            def _fake_open(req, *, proxy="", timeout=10.0):
                calls.append((req.full_url, proxy))
                return _FakeResp()

            with mock.patch.object(tg_notifier, "_open_url", side_effect=_fake_open):
                res = tg_notifier.send_test_latest_report(
                    cfg,
                    summary="test summary",
                    log_paths=[mon_log, hook_log],
                    screenshot_paths=[err_png],
                    proxy="",
                )

            self.assertTrue(res["message_sent"])
            self.assertEqual(res["documents_sent"], ["monitor.log", "hook.log"])
            self.assertEqual(res["photos_sent"], ["ui_autofill_error.png"])
            self.assertEqual(len(calls), 4)
            for url, used_proxy in calls:
                self.assertEqual(used_proxy, "")
            self.assertTrue(calls[0][0].endswith("/sendMessage"))
            self.assertTrue(calls[1][0].endswith("/sendDocument"))
            self.assertTrue(calls[2][0].endswith("/sendDocument"))
            self.assertTrue(calls[3][0].endswith("/sendPhoto"))

    def test_run_test_latest_forces_seen_video_and_sends_tg_report_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            state_path = tmp_dir / "state.json"
            log_path = tmp_dir / "monitor.log"
            hook_log = tmp_dir / "hook.log"
            cfg_path.write_text(
                json.dumps(
                    {
                        "username": "target_user",
                        "telegram_bot_token": "123:XYZ",
                        "telegram_chat_id": "777",
                        "on_new_video_script": "ui_autofill_test.py",
                    }
                ),
                encoding="utf-8",
            )
            # Video 111 is already in seen_ids; TEST_LATEST_ONCE must still run on it.
            state_path.write_text(
                json.dumps({"username": "target_user", "seen_ids": ["111"]}),
                encoding="utf-8",
            )
            log_path.write_text("init\n", encoding="utf-8")
            hook_log.write_text(
                "[UI_AUTOFILL_TEST] SHADOW_FILTERED: https://www.tiktok.com/@target_user/video/111\n",
                encoding="utf-8",
            )

            logger = logging.getLogger("test_run_test_latest")
            logger.handlers.clear()

            fake_proc = mock.MagicMock()
            fake_proc.wait.return_value = 0

            with (
                mock.patch.object(monitor, "BASE_DIR", tmp_dir),
                mock.patch.object(monitor, "CONFIG_PATH", cfg_path),
                mock.patch.object(monitor, "STATE_PATH", state_path),
                mock.patch.object(monitor, "LOG_PATH", log_path),
                mock.patch.object(monitor.maintenance, "run_maintenance"),
                mock.patch.object(
                    monitor.fast_poller.FastPoller,
                    "fetch_recent_videos",
                    return_value=[{"id": "111", "url": "https://www.tiktok.com/@target_user/video/111"}],
                ),
                mock.patch.object(
                    monitor, "run_on_new_video_script", return_value=fake_proc
                ) as m_hook,
                mock.patch.object(
                    monitor.tg_notifier,
                    "send_test_latest_report",
                    return_value={"message_sent": True, "documents_sent": ["monitor.log", "hook.log"], "photos_sent": []},
                ) as m_report,
            ):
                rc = monitor.run_test_latest(logger)

            self.assertEqual(rc, 0)
            m_hook.assert_called_once_with(
                "ui_autofill_test.py",
                "https://www.tiktok.com/@target_user/video/111",
                logger,
            )
            m_report.assert_called_once()
            self.assertEqual(m_report.call_args.kwargs["proxy"], "")
            self.assertIn("SHADOW_FILTERED", m_report.call_args.kwargs["summary"])

            # Also verify report is sent when poller returns empty list
            with (
                mock.patch.object(monitor, "BASE_DIR", tmp_dir),
                mock.patch.object(monitor, "CONFIG_PATH", cfg_path),
                mock.patch.object(monitor, "STATE_PATH", state_path),
                mock.patch.object(monitor, "LOG_PATH", log_path),
                mock.patch.object(monitor.maintenance, "run_maintenance"),
                mock.patch.object(
                    monitor.fast_poller.FastPoller,
                    "fetch_recent_videos",
                    return_value=[],
                ),
                mock.patch.object(
                    monitor.tg_notifier,
                    "send_test_latest_report",
                    return_value={"message_sent": True, "documents_sent": ["monitor.log"], "photos_sent": []},
                ) as m_report_empty,
            ):
                rc_empty = monitor.run_test_latest(logger)

            self.assertEqual(rc_empty, 1)
            m_report_empty.assert_called_once()
            self.assertIn("Видео не найдены", m_report_empty.call_args.kwargs["summary"])

    def test_sanitize_storage_state_and_no_stealth_init_script(self) -> None:
        raw_state = {
            "cookies": [
                {"name": "sessionid", "value": "auth1", "domain": ".tiktok.com"},
                {"name": "sid_tt", "value": "auth2", "domain": ".tiktok.com"},
                {"name": "uid_tt", "value": "auth3", "domain": ".tiktok.com"},
                {"name": "odin_tt", "value": "auth4", "domain": ".tiktok.com"},
                {"name": "msToken", "value": "stale1", "domain": ".tiktok.com"},
                {"name": "s_v_web_id", "value": "stale2", "domain": ".tiktok.com"},
                {"name": "verifyFp", "value": "stale3", "domain": ".tiktok.com"},
                {"name": "ak_bmsc", "value": "stale4", "domain": ".tiktok.com"},
                {"name": "bm_sv", "value": "stale5", "domain": ".tiktok.com"},
                {"name": "bm_sz", "value": "stale6", "domain": ".tiktok.com"},
                {"name": "_abck", "value": "stale7", "domain": ".tiktok.com"},
                {"name": "tt_csrf_token", "value": "stale8", "domain": ".tiktok.com"},
            ],
            "origins": [
                {
                    "origin": "https://www.tiktok.com",
                    "localStorage": [
                        {"name": "xmst", "value": "old_xmst"},
                        {"name": "__tea_cache_tokens_123", "value": "old_tea"},
                    ],
                }
            ],
        }
        with mock.patch.object(ui_autofill_test, "log_msg"):
            cleaned = ui_autofill_test.sanitize_storage_state(raw_state)

        kept_names = [c["name"] for c in cleaned["cookies"]]
        self.assertEqual(kept_names, ["sessionid", "sid_tt", "uid_tt", "odin_tt"])
        self.assertEqual(cleaned["origins"], [{"origin": "https://www.tiktok.com", "localStorage": []}])

        ctx = mock.MagicMock()
        ui_autofill_test._apply_stealth_context(ctx)
        ctx.add_init_script.assert_not_called()

    def test_load_config_env_overrides_target_and_variants_preserving_tg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "username": "old_user",
                        "sec_uid": "OLD_SEC",
                        "targets": [{"username": "old_user", "sec_uid": "OLD_SEC"}],
                        "comment_text": "old text",
                        "comment_variants": ["old text"],
                        "telegram_bot_token": "tg_secret_tok",
                        "telegram_chat_id": "123456",
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(monitor, "CONFIG_PATH", cfg_path),
                mock.patch.dict(
                    os.environ,
                    {
                        "BOT_TARGET_USERNAME": "@new_target_user",
                        "BOT_COMMENT_VARIANTS": '["красотка ❤️", "вау ✨"]',
                    },
                    clear=False,
                ),
            ):
                loaded = monitor.load_config()

            self.assertEqual(loaded["username"], "new_target_user")
            self.assertEqual(loaded["targets"], [{"username": "new_target_user", "sec_uid": ""}])
            self.assertEqual(loaded["comment_variants"], ["красотка ❤️", "вау ✨"])
            self.assertEqual(loaded["comment_text"], "красотка ❤️")
            self.assertEqual(loaded["telegram_bot_token"], "tg_secret_tok")
            self.assertEqual(loaded["telegram_chat_id"], "123456")

            # Also test ||-separated format
            with (
                mock.patch.object(monitor, "CONFIG_PATH", cfg_path),
                mock.patch.dict(
                    os.environ,
                    {
                        "BOT_TARGET_USERNAME": "another_user",
                        "BOT_COMMENT_VARIANTS": "фраза 1 || фраза 2",
                    },
                    clear=False,
                ),
            ):
                loaded_pipe = monitor.load_config()

            self.assertEqual(loaded_pipe["username"], "another_user")
            self.assertEqual(loaded_pipe["comment_variants"], ["фраза 1", "фраза 2"])
            self.assertEqual(loaded_pipe["comment_text"], "фраза 1")


if __name__ == "__main__":
    unittest.main()
