"""Unit and acceptance tests for fast_poller.py."""

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest import mock

import fast_poller


def _make_urlopen_response(body: str, status: int = 200) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.status = status
    resp.read.return_value = body.encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TestIsCdpAvailable(unittest.TestCase):
    def test_healthy_json_with_browser_or_ws_url(self) -> None:
        for payload in (
            {"Browser": "Edg/131.0.0.0"},
            {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"},
        ):
            resp = _make_urlopen_response(json.dumps(payload), status=200)
            with mock.patch.object(
                fast_poller.urllib.request, "urlopen", return_value=resp
            ) as m_open:
                self.assertTrue(
                    fast_poller.is_cdp_available("http://127.0.0.1:9222/", timeout=1.0)
                )
            req = m_open.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:9222/json/version")

    def test_non_200_returns_false(self) -> None:
        resp = _make_urlopen_response('{"Browser": "Edg"}', status=503)
        with mock.patch.object(fast_poller.urllib.request, "urlopen", return_value=resp):
            self.assertFalse(fast_poller.is_cdp_available())

    def test_missing_expected_keys_returns_false(self) -> None:
        resp = _make_urlopen_response('{"Protocol-Version": "1.3"}', status=200)
        with mock.patch.object(fast_poller.urllib.request, "urlopen", return_value=resp):
            self.assertFalse(fast_poller.is_cdp_available())

    def test_invalid_json_and_connection_error_return_false(self) -> None:
        bad_json = _make_urlopen_response("{not-json", status=200)
        with mock.patch.object(
            fast_poller.urllib.request, "urlopen", return_value=bad_json
        ):
            self.assertFalse(fast_poller.is_cdp_available())

        with mock.patch.object(
            fast_poller.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            self.assertFalse(fast_poller.is_cdp_available())


class TestParseProfileApiResponse(unittest.TestCase):
    def test_parses_item_list_items_and_aweme_list(self) -> None:
        payload_item_list = {
            "itemList": [
                {"id": "101", "author": {"uniqueId": "alice"}},
                {"id": "102"},
            ]
        }
        self.assertEqual(
            fast_poller.parse_profile_api_response(payload_item_list, "@alice"),
            [
                {"id": "101", "url": "https://www.tiktok.com/@alice/video/101"},
                {"id": "102", "url": "https://www.tiktok.com/@alice/video/102"},
            ],
        )

        payload_items = {
            "items": [
                {"video": {"id": "201"}},
                {"id": "202", "webpage_url": "https://www.tiktok.com/@bob/video/202"},
            ]
        }
        self.assertEqual(
            fast_poller.parse_profile_api_response(payload_items, "bob"),
            [
                {"id": "201", "url": "https://www.tiktok.com/@bob/video/201"},
                {"id": "202", "url": "https://www.tiktok.com/@bob/video/202"},
            ],
        )

        payload_aweme = {
            "data": {
                "aweme_list": [
                    {"aweme_id": "301", "author": {"unique_id": "carol"}},
                ]
            }
        }
        self.assertEqual(
            fast_poller.parse_profile_api_response(payload_aweme, "carol"),
            [{"id": "301", "url": "https://www.tiktok.com/@carol/video/301"}],
        )

    def test_deduplicates_and_enforces_limit(self) -> None:
        payload = {
            "itemList": [
                {"id": "111"},
                {"id": "111"},
                {"aweme_id": "222"},
                {"id": "333"},
                {"id": "444"},
            ]
        }
        res = fast_poller.parse_profile_api_response(payload, "tester", limit=2)
        self.assertEqual(
            res,
            [
                {"id": "111", "url": "https://www.tiktok.com/@tester/video/111"},
                {"id": "222", "url": "https://www.tiktok.com/@tester/video/222"},
            ],
        )
        self.assertEqual(fast_poller.parse_profile_api_response(payload, "tester", limit=0), [])
        self.assertEqual(fast_poller.parse_profile_api_response(None, "tester"), [])


class TestParseProfileHtml(unittest.TestCase):
    def test_extracts_from_universal_rehydration_json_and_limits(self) -> None:
        rehydration_list = {
            "__DEFAULT_SCOPE__": {
                "webapp.user-detail": {
                    "itemList": [{"id": "7001"}, {"id": "7002"}, {"id": "7001"}, {"id": "7003"}],
                }
            }
        }
        html_list = (
            "<html><head>"
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            f"{json.dumps(rehydration_list)}"
            "</script></head><body></body></html>"
        )
        self.assertEqual(
            fast_poller.parse_profile_html(html_list, "@target_user", limit=2),
            [
                {"id": "7001", "url": "https://www.tiktok.com/@target_user/video/7001"},
                {"id": "7002", "url": "https://www.tiktok.com/@target_user/video/7002"},
            ],
        )

        rehydration_module = {
            "ItemModule": {
                "7003": {"id": "7003", "author": {"uniqueId": "target_user"}},
                "7004": {"id": "7004", "author": {"uniqueId": "other_user"}},
                "7005": {"id": "7005", "author": {"uniqueId": "target_user"}},
                "7006": {"id": "7006", "author": {"uniqueId": "target_user"}},
            }
        }
        html_module = (
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            f"{json.dumps(rehydration_module)}"
            "</script>"
        )
        self.assertEqual(
            fast_poller.parse_profile_html(html_module, "target_user", limit=2),
            [
                {"id": "7003", "url": "https://www.tiktok.com/@target_user/video/7003"},
                {"id": "7005", "url": "https://www.tiktok.com/@target_user/video/7005"},
            ],
        )

    def test_regex_url_fallback_and_dedup_and_limit(self) -> None:
        html = """
        <div>
          <a href="https://www.tiktok.com/@myuser/video/9001">v1</a>
          <a href="/@MYUSER/video/9001">v1-dup</a>
          <a href="/@myuser/video/9002">v2</a>
          <a href="/@someoneelse/video/9999">other</a>
          <a href="/@myuser/video/9003">v3</a>
        </div>
        """
        res = fast_poller.parse_profile_html(html, "myuser", limit=2)
        self.assertEqual(
            res,
            [
                {"id": "9001", "url": "https://www.tiktok.com/@myuser/video/9001"},
                {"id": "9002", "url": "https://www.tiktok.com/@myuser/video/9002"},
            ],
        )

    def test_handles_empty_or_corrupt_rehydration_json(self) -> None:
        html = '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{broken</script>'
        self.assertEqual(fast_poller.parse_profile_html(html, "u"), [])
        self.assertEqual(fast_poller.parse_profile_html("", "u"), [])
        self.assertEqual(
            fast_poller.parse_profile_html('<a href="/@u/video/1">1</a>', "u", limit=0),
            [],
        )


class TestFetchViaYtdlp(unittest.TestCase):
    def test_uses_sec_uid_and_normalizes_urls(self) -> None:
        fake_info = {
            "entries": [
                {"id": "11", "webpage_url": "https://www.tiktok.com/@MS4wLjAB_sec/video/11"},
                {"id": "22", "url": "https://www.tiktok.com/@u/video/22"},
                {"id": "33"},
            ]
        }
        with mock.patch.object(fast_poller.yt_dlp, "YoutubeDL") as m_ydl:
            inst = m_ydl.return_value.__enter__.return_value
            inst.extract_info.return_value = fake_info
            res = fast_poller.fetch_via_ytdlp(
                "u",
                limit=2,
                sec_uid="MS4wLjAB_sec",
                proxy="http://127.0.0.1:18080",
            )

        ydl_opts = m_ydl.call_args.args[0]
        self.assertEqual(ydl_opts["proxy"], "http://127.0.0.1:18080")
        inst.extract_info.assert_called_once_with("tiktokuser:MS4wLjAB_sec", download=False)
        self.assertEqual(
            res,
            [
                {"id": "11", "url": "https://www.tiktok.com/@u/video/11"},
                {"id": "22", "url": "https://www.tiktok.com/@u/video/22"},
            ],
        )


class TestFastPoller(unittest.TestCase):
    def _build_mock_playwright(
        self,
        *,
        initial_url: str = "about:blank",
        existing_pages: list[mock.MagicMock] | None = None,
    ) -> tuple[mock.MagicMock, mock.MagicMock, mock.MagicMock, mock.MagicMock]:
        page = mock.MagicMock()
        page.url = initial_url
        page.is_closed.return_value = False

        def goto_side_effect(url: str, **kwargs: object) -> None:
            page.url = url

        page.goto.side_effect = goto_side_effect
        page.content.return_value = "<html></html>"

        context = mock.MagicMock()
        context.pages = existing_pages if existing_pages is not None else []
        context.new_page.return_value = page

        browser = mock.MagicMock()
        browser.is_connected.return_value = True
        browser.contexts = [context]

        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser

        pw_cm = mock.MagicMock()
        pw_cm.start.return_value = pw
        return pw_cm, pw, browser, page

    def test_uses_cdp_navigates_from_about_blank_and_reuses_single_tab(self) -> None:
        pw_cm, pw, browser, page = self._build_mock_playwright(initial_url="about:blank")
        page.evaluate.side_effect = [
            ["/@alice/video/5551"],
            ["/@alice/video/5552", "/@alice/video/5551"],
        ]
        fallback = mock.MagicMock(return_value=[])
        poller = fast_poller.FastPoller(
            cdp_url="http://127.0.0.1:9222",
            fallback_fetcher=fallback,
        )

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            first = poller.fetch_recent_videos("alice", limit=5, sec_uid="SEC123")
            second = poller.fetch_recent_videos("alice", limit=5, sec_uid="SEC123")

        self.assertEqual(poller.last_source, "cdp")
        self.assertIsNone(poller.last_error)
        self.assertEqual(first, [{"id": "5551", "url": "https://www.tiktok.com/@alice/video/5551"}])
        self.assertEqual(
            second,
            [
                {"id": "5552", "url": "https://www.tiktok.com/@alice/video/5552"},
                {"id": "5551", "url": "https://www.tiktok.com/@alice/video/5551"},
            ],
        )
        # Connected once and created only one poller tab across two polls
        pw.chromium.connect_over_cdp.assert_called_once_with("http://127.0.0.1:9222")
        browser.contexts[0].new_page.assert_called_once()
        # Navigated once from about:blank to TikTok origin before same-origin fetch
        page.goto.assert_called_once()
        self.assertEqual(page.goto.call_args.args[0], "https://www.tiktok.com/@alice")
        self.assertEqual(page.evaluate.call_count, 2)
        self.assertIn("user-post-item", page.evaluate.call_args.args[0])
        fallback.assert_not_called()

    def test_reuses_existing_about_blank_tab_instead_of_opening_new_tab(self) -> None:
        blank_tab = mock.MagicMock()
        blank_tab.url = "about:blank"
        blank_tab.is_closed.return_value = False
        blank_tab.goto.side_effect = lambda url, **kwargs: setattr(blank_tab, "url", url)
        blank_tab.evaluate.return_value = {
            "ok": True,
            "status": 200,
            "data": {"itemList": [{"id": "888"}]},
        }
        pw_cm, _pw, browser, _ = self._build_mock_playwright(existing_pages=[blank_tab])

        poller = fast_poller.FastPoller(fallback_fetcher=mock.MagicMock())
        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("bob", limit=3, sec_uid="SEC_BOB")

        browser.contexts[0].new_page.assert_not_called()
        blank_tab.goto.assert_called_once()
        self.assertEqual(res, [{"id": "888", "url": "https://www.tiktok.com/@bob/video/888"}])
        self.assertEqual(poller.last_source, "cdp")

    def test_falls_back_to_profile_html_when_api_returns_403_or_empty(self) -> None:
        pw_cm, _pw, _browser, page = self._build_mock_playwright(
            initial_url="https://www.tiktok.com/@alice"
        )
        # API returns 403 -> falls back to page.content() HTML extraction
        page.evaluate.return_value = {"ok": False, "status": 403, "data": None}
        page.content.return_value = (
            '<html><body><a href="https://www.tiktok.com/@alice/video/7771">v</a>'
            '<a href="/@alice/video/7772">v2</a></body></html>'
        )
        fallback = mock.MagicMock(return_value=[])
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("alice", limit=5, sec_uid="SEC1")

        self.assertEqual(poller.last_source, "cdp")
        self.assertEqual(
            res,
            [
                {"id": "7771", "url": "https://www.tiktok.com/@alice/video/7771"},
                {"id": "7772", "url": "https://www.tiktok.com/@alice/video/7772"},
            ],
        )
        fallback.assert_not_called()

    def test_reads_dom_anchors_first_without_api_or_html(self) -> None:
        pw_cm, _pw, _browser, page = self._build_mock_playwright(
            initial_url="https://www.tiktok.com/@alice"
        )
        page.evaluate.side_effect = [
            ["https://www.tiktok.com/@alice/video/6001", "/@alice/video/6002"],
        ]
        page.content.return_value = "<html><body>empty shell</body></html>"
        fallback = mock.MagicMock()
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("alice", limit=5, sec_uid="SEC1")

        self.assertEqual(poller.last_source, "cdp")
        self.assertEqual(
            res,
            [
                {"id": "6001", "url": "https://www.tiktok.com/@alice/video/6001"},
                {"id": "6002", "url": "https://www.tiktok.com/@alice/video/6002"},
            ],
        )
        fallback.assert_not_called()

    def test_navigation_race_in_evaluate_retries_and_does_not_fall_back_to_ytdlp(self) -> None:
        pw_cm, _pw, browser, page = self._build_mock_playwright(
            initial_url="https://www.tiktok.com/@alice"
        )
        page.evaluate.side_effect = [
            Exception("Page.evaluate: Execution context was destroyed, most likely because of a navigation"),
            ["/@alice/video/7001"],
        ]
        fallback = mock.MagicMock()
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("alice", limit=5, sec_uid="SEC1")

        self.assertEqual(poller.last_source, "cdp")
        self.assertEqual(res, [{"id": "7001", "url": "https://www.tiktok.com/@alice/video/7001"}])
        fallback.assert_not_called()
        page.close.assert_not_called()

    def test_api_evaluate_failure_is_not_fatal(self) -> None:
        pw_cm, _pw, _browser, page = self._build_mock_playwright(
            initial_url="https://www.tiktok.com/@alice"
        )
        page.evaluate.side_effect = [
            [],
            Exception("Page.evaluate: Execution context was destroyed"),
        ]
        page.content.return_value = '<a href="/@alice/video/8001">x</a>'
        fallback = mock.MagicMock()
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("alice", limit=5, sec_uid="SEC1")

        self.assertEqual(poller.last_source, "cdp")
        self.assertEqual([v["id"] for v in res], ["8001"])
        fallback.assert_not_called()

    def test_residential_proxy_and_route_blocking_helpers(self) -> None:
        self.assertIsNone(fast_poller._parse_playwright_proxy(""))
        self.assertEqual(
            fast_poller._parse_playwright_proxy("socks5://127.0.0.1:40000"),
            {"server": "socks5://127.0.0.1:40000"},
        )
        self.assertEqual(
            fast_poller._parse_playwright_proxy("http://127.0.0.1:40000"),
            {"server": "http://127.0.0.1:40000"},
        )
        self.assertEqual(
            fast_poller._parse_playwright_proxy("http://user:pass@5.6.7.8:9000"),
            {"server": "http://5.6.7.8:9000", "username": "user", "password": "pass"},
        )
        self.assertEqual(
            fast_poller._parse_playwright_proxy("socks5://user:pass@5.6.7.8:9000"),
            {"server": "http://5.6.7.8:9000", "username": "user", "password": "pass"},
        )
        self.assertEqual(
            fast_poller._parse_playwright_proxy("socks5h://user:pass@5.6.7.8:9000"),
            {"server": "http://5.6.7.8:9000", "username": "user", "password": "pass"},
        )
        pg = mock.MagicMock()
        handlers: list = []
        pg.route.side_effect = lambda pattern, fn: handlers.append(fn)
        fast_poller._attach_poller_route_blocking(pg)
        fast_poller._attach_poller_route_blocking(pg)
        pg.route.assert_called_once()
        handler = handlers[0]
        for rtype, should_abort in (("media", True), ("image", True), ("font", True), ("document", False), ("xhr", False), ("script", False)):
            r = mock.MagicMock()
            req = mock.MagicMock()
            req.resource_type = rtype
            handler(r, req)
            if should_abort:
                r.abort.assert_called_once()
            else:
                r.continue_.assert_called_once()

    def test_falls_back_to_ytdlp_when_cdp_unreachable(self) -> None:
        expected = [{"id": "999", "url": "https://www.tiktok.com/@u/video/999"}]
        fallback = mock.MagicMock(return_value=expected)
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)
        # Seed handles to confirm unavailability resets cached handles
        old_page = mock.MagicMock()
        old_page.is_closed.return_value = False
        old_browser = mock.MagicMock()
        old_pw = mock.MagicMock()
        poller._page = old_page
        poller._browser = old_browser
        poller._pw = old_pw

        with mock.patch.object(fast_poller, "is_cdp_available", return_value=False):
            res = poller.fetch_recent_videos(
                "u", limit=4, sec_uid="S1", cookiefile="c.txt", proxy="http://p:1"
            )

        self.assertEqual(res, expected)
        self.assertEqual(poller.last_source, "yt-dlp")
        self.assertIn("CDP unavailable", poller.last_error or "")
        self.assertIsNone(poller._page)
        self.assertIsNone(poller._browser)
        self.assertIsNone(poller._pw)
        old_page.close.assert_called_once()
        old_browser.close.assert_called_once()
        old_pw.stop.assert_called_once()
        fallback.assert_called_once_with(
            "u", limit=4, sec_uid="S1", cookiefile="c.txt", proxy="http://p:1"
        )

    def test_falls_back_to_ytdlp_and_resets_handles_on_target_closed_error(self) -> None:
        class TargetClosedError(Exception):
            pass

        pw_cm, pw, browser, page = self._build_mock_playwright(initial_url="about:blank")
        page.goto.side_effect = TargetClosedError("Target page, context or browser has been closed")

        expected = [{"id": "444", "url": "https://www.tiktok.com/@u/video/444"}]
        fallback = mock.MagicMock(return_value=expected)
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("u", limit=5, sec_uid="S2")

        self.assertEqual(res, expected)
        self.assertEqual(poller.last_source, "yt-dlp")
        self.assertIn("closed", (poller.last_error or "").lower())
        self.assertIsNone(poller._page)
        self.assertIsNone(poller._browser)
        self.assertIsNone(poller._pw)
        page.close.assert_called_once()
        browser.close.assert_called_once()
        pw.stop.assert_called_once()
        fallback.assert_called_once()

    def test_falls_back_to_ytdlp_when_cdp_returns_empty(self) -> None:
        pw_cm, _pw, _browser, page = self._build_mock_playwright(
            initial_url="https://www.tiktok.com/@u"
        )
        page.evaluate.side_effect = [
            {"ok": False, "status": 403, "data": None},
            [],
        ]
        page.content.return_value = "<html><body>no videos</body></html>"

        expected = [{"id": "321", "url": "https://www.tiktok.com/@u/video/321"}]
        fallback = mock.MagicMock(return_value=expected)
        poller = fast_poller.FastPoller(fallback_fetcher=fallback)

        with (
            mock.patch.object(fast_poller, "is_cdp_available", return_value=True),
            mock.patch.object(fast_poller, "sync_playwright", return_value=pw_cm),
        ):
            res = poller.fetch_recent_videos("u", limit=5, sec_uid="S3")

        self.assertEqual(res, expected)
        self.assertEqual(poller.last_source, "yt-dlp")
        self.assertEqual(poller.last_error, "CDP returned empty video list")
        fallback.assert_called_once()

    def test_close_cleans_up_without_error_even_if_handles_raise(self) -> None:
        poller = fast_poller.FastPoller()
        poller.close()  # no-op when uninitialized

        page = mock.MagicMock()
        page.is_closed.return_value = False
        page.close.side_effect = RuntimeError("page already closed")
        browser = mock.MagicMock()
        browser.close.side_effect = RuntimeError("browser disconnected")
        pw = mock.MagicMock()
        pw.stop.side_effect = RuntimeError("pw stop error")

        poller._page = page
        poller._browser = browser
        poller._pw = pw

        poller.close()
        self.assertIsNone(poller._page)
        self.assertIsNone(poller._browser)
        self.assertIsNone(poller._pw)
        page.close.assert_called_once()
        browser.close.assert_called_once()
        pw.stop.assert_called_once()

    def test_prefer_fallback_and_verification_cooldown_skip_cdp(self) -> None:
        expected = [{"id": "555", "url": "https://www.tiktok.com/@u/video/555"}]
        fallback = mock.MagicMock(return_value=expected)

        # 1. prefer_fallback=True skips CDP completely without checking is_cdp_available
        poller = fast_poller.FastPoller(fallback_fetcher=fallback, prefer_fallback=True)
        with mock.patch.object(fast_poller, "is_cdp_available") as m_cdp:
            res = poller.fetch_recent_videos("u", limit=5)
        self.assertEqual(res, expected)
        self.assertEqual(poller.last_source, "yt-dlp")
        m_cdp.assert_not_called()
        fallback.assert_called_once()

        # 2. _cdp_blocked_until in the future also skips CDP
        fallback.reset_mock()
        poller2 = fast_poller.FastPoller(fallback_fetcher=fallback, prefer_fallback=False)
        poller2._cdp_blocked_until = fast_poller.time.monotonic() + 60.0
        with mock.patch.object(fast_poller, "is_cdp_available") as m_cdp2:
            res2 = poller2.fetch_recent_videos("u", limit=5)
        self.assertEqual(res2, expected)
        self.assertEqual(poller2.last_source, "yt-dlp")
        m_cdp2.assert_not_called()
        fallback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
