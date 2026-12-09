"""Unit tests for monitor.pyw helper logic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest import mock

MONITOR_PATH = Path(__file__).resolve().parent / "monitor.pyw"
SPEC = importlib.util.spec_from_file_location("monitor", MONITOR_PATH)
assert SPEC and SPEC.loader
monitor = importlib.util.module_from_spec(SPEC)
sys.modules["monitor"] = monitor
SPEC.loader.exec_module(monitor)


def test_normalize_username() -> None:
    assert monitor.normalize_username("@friend_name") == "friend_name"
    assert monitor.normalize_username("friend_name") == "friend_name"
    assert (
        monitor.normalize_username("https://www.tiktok.com/@friend_name?lang=en")
        == "friend_name"
    )


def test_fetch_recent_videos_parses_entries() -> None:
    fake_info = {
        "entries": [
            {"id": "111", "webpage_url": "https://www.tiktok.com/@u/video/111"},
            {"id": "222"},
        ]
    }
    with mock.patch.object(monitor.yt_dlp, "YoutubeDL") as mock_ydl:
        instance = mock_ydl.return_value.__enter__.return_value
        instance.extract_info.return_value = fake_info
        result = monitor.fetch_recent_videos("u", limit=5)

    assert result == [
        {"id": "111", "url": "https://www.tiktok.com/@u/video/111"},
        {"id": "222", "url": "https://www.tiktok.com/@u/video/222"},
    ]


def test_fetch_recent_videos_uses_sec_uid() -> None:
    with mock.patch.object(monitor.yt_dlp, "YoutubeDL") as mock_ydl:
        instance = mock_ydl.return_value.__enter__.return_value
        instance.extract_info.return_value = {"entries": []}
        monitor.fetch_recent_videos("u", limit=3, sec_uid="MS4wLjABAAAA_test")

    instance.extract_info.assert_called_once_with(
        "tiktokuser:MS4wLjABAAAA_test", download=False
    )


def test_notify_new_video_calls_configured_channels() -> None:
    logger = mock.MagicMock()
    cfg = {
        "comment_text": "Первый!",
        "copy_to_clipboard": True,
        "open_in_browser": True,
        "windows_toast": True,
        "telegram_bot_token": "tok",
        "telegram_chat_id": "123",
    }
    with (
        mock.patch.object(monitor, "copy_text_to_clipboard") as m_clip,
        mock.patch.object(monitor, "open_url_in_edge") as m_web,
        mock.patch.object(monitor, "show_windows_toast") as m_toast,
        mock.patch.object(monitor, "send_telegram_message") as m_tg,
    ):
        monitor.notify_new_video("u", "https://www.tiktok.com/@u/video/999", cfg, logger)

    m_clip.assert_called_once_with("Первый!", logger)
    m_web.assert_called_once_with("https://www.tiktok.com/@u/video/999", logger)
    m_toast.assert_called_once()
    assert m_tg.call_args.args == (
        "tok",
        "123",
        "Новое видео у @u: https://www.tiktok.com/@u/video/999",
        logger,
    )
    assert m_tg.call_args.kwargs == {"proxy": ""}


def test_fetch_recent_videos_passes_proxy() -> None:
    with mock.patch.object(monitor.yt_dlp, "YoutubeDL") as mock_ydl:
        instance = mock_ydl.return_value.__enter__.return_value
        instance.extract_info.return_value = {"entries": []}
        monitor.fetch_recent_videos(
            "u", limit=5, sec_uid="MS4wLjABAAAA_test", proxy="http://user:pass@1.2.3.4:8000"
        )

    ydl_opts = mock_ydl.call_args.args[0]
    assert ydl_opts["proxy"] == "http://user:pass@1.2.3.4:8000"


def test_send_telegram_message_uses_proxy() -> None:
    logger = mock.MagicMock()
    mock_resp = mock.MagicMock()
    mock_resp.status = 200
    mock_opener = mock.MagicMock()
    mock_opener.open.return_value.__enter__.return_value = mock_resp

    with mock.patch.object(
        monitor.urllib.request, "build_opener", return_value=mock_opener
    ) as m_build:
        monitor.send_telegram_message(
            "tok", "123", "hi", logger, proxy="http://user:pass@1.2.3.4:8000"
        )

    m_build.assert_called_once()
    mock_opener.open.assert_called_once()


def test_notify_new_video_server_mode_and_hook() -> None:
    logger = mock.MagicMock()
    hook_file = Path(__file__).resolve().parent / "temp_hook_test.py"
    hook_file.write_text("print('hook')\n", encoding="utf-8")
    try:
        cfg = {
            "comment_text": "Первый!",
            "copy_to_clipboard": True,
            "open_in_browser": True,
            "windows_toast": True,
            "server_mode": True,
            "on_new_video_script": hook_file.name,
            "telegram_bot_token": "",
            "telegram_chat_id": "",
        }
        with (
            mock.patch.object(monitor, "copy_text_to_clipboard") as m_clip,
            mock.patch.object(monitor, "open_url_in_edge") as m_web,
            mock.patch.object(monitor, "show_windows_toast") as m_toast,
            mock.patch.object(monitor.subprocess, "Popen") as m_popen,
        ):
            monitor.notify_new_video(
                "u", "https://www.tiktok.com/@u/video/999", cfg, logger
            )

        m_clip.assert_not_called()
        m_web.assert_not_called()
        m_toast.assert_not_called()
        m_popen.assert_called_once()
        assert m_popen.call_args.args[0] == [
            monitor.resolve_hook_python(),
            str(hook_file),
            "https://www.tiktok.com/@u/video/999",
        ]
        assert m_popen.call_args.kwargs["cwd"] == str(monitor.BASE_DIR)
        assert m_popen.call_args.kwargs["stderr"] == monitor.subprocess.STDOUT
    finally:
        hook_file.unlink(missing_ok=True)


if __name__ == "__main__":
    test_normalize_username()
    test_fetch_recent_videos_parses_entries()
    test_fetch_recent_videos_uses_sec_uid()
    test_notify_new_video_calls_configured_channels()
    test_fetch_recent_videos_passes_proxy()
    test_send_telegram_message_uses_proxy()
    test_notify_new_video_server_mode_and_hook()
    print("All tests passed!")
