"""TikTok captcha detector with Edge foregrounding, alert beep, and solve-wait pause."""

from __future__ import annotations

import ctypes
import os
import time
from typing import Callable

from playwright.sync_api import Page

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

CAPTCHA_SELECTORS: tuple[str, ...] = (
    "#captcha-verify-image",
    ".captcha_verify_container",
    "secsdk-captcha-wrapper",
    ".secsdk-captcha-wrapper",
    "#secsdk-captcha-wrapper",
)


def has_captcha(page: Page) -> bool:
    """Return True if any known TikTok captcha container is present and visible."""
    for selector in CAPTCHA_SELECTORS:
        try:
            locator = page.locator(selector).first
            if locator.count() > 0 and locator.is_visible():
                return True
        except Exception:
            continue
    return False


def _bring_windows_edge_to_front() -> None:
    """Best-effort Win32 SetForegroundWindow for an open Edge window."""
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        target_hwnds: list[int] = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if "Edge" in title or "TikTok" in title:
                cls_buf = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls_buf, 256)
                if cls_buf.value == "Chrome_WidgetWin_1":
                    target_hwnds.append(hwnd)
                    return False
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        if target_hwnds:
            hwnd = target_hwnds[0]
            SW_RESTORE = 9
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def bring_edge_to_front(page: Page | None = None) -> None:
    """Bring the Playwright page and Edge window to the foreground."""
    if page is not None:
        try:
            page.bring_to_front()
        except Exception:
            pass
    _bring_windows_edge_to_front()


def play_alert_beep() -> None:
    """Play an audible system alert beep on Windows with safe fallback."""
    if winsound is None:
        return
    try:
        winsound.MessageBeep(getattr(winsound, "MB_ICONEXCLAMATION", 0x30))
    except Exception:
        pass
    try:
        winsound.Beep(1000, 350)
    except Exception:
        pass


def wait_until_captcha_solved(
    page: Page,
    *,
    poll_interval: float = 1.0,
    timeout_sec: float = 300.0,
    on_detected: Callable[[], None] | None = None,
) -> bool:
    """Pause automation when captcha appears until solved or timeout expires."""
    if not has_captcha(page):
        return True

    bring_edge_to_front(page)
    play_alert_beep()
    if on_detected is not None:
        try:
            on_detected()
        except Exception:
            pass

    interval = max(0.05, float(poll_interval))
    deadline = time.monotonic() + max(0.0, float(timeout_sec))

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        time.sleep(min(interval, max(0.0, remaining)))
        if not has_captcha(page):
            return True

    return not has_captcha(page)
