"""Initialize a persistent Edge browser profile with existing TikTok cookies."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "tiktok_state.json"
PROFILE_DIR = BASE_DIR / "browser_profile"
TEST_URL = "https://www.tiktok.com/@valiexxq/video/7714768046765722902"


def parse_proxy(proxy_url: str) -> dict[str, str] | None:
    """Convert proxy URL string into Playwright proxy dictionary."""
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    proxy_dict: dict[str, str] = {
        "server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    }
    if parsed.username:
        proxy_dict["username"] = parsed.username
    if parsed.password:
        proxy_dict["password"] = parsed.password
    return proxy_dict


def main() -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    cookies = state.get("cookies", [])
    proxy_cfg = parse_proxy(str(config.get("proxy", "")).strip())

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        launch_kwargs: dict[str, object] = {
            "user_data_dir": str(PROFILE_DIR),
            "channel": "msedge",
            "headless": False,
            "locale": "ru-RU",
        }
        if proxy_cfg:
            launch_kwargs["proxy"] = proxy_cfg

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        try:
            if cookies:
                context.add_cookies(cookies)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(TEST_URL, wait_until="domcontentloaded", timeout=30000)

            clicked_comment_icon = False
            for sec in range(1, 61):
                page.wait_for_timeout(1000)
                top_login = page.locator('[data-e2e="top-login-button"]').count()
                comment_input = page.locator('[data-e2e="comment-input"]').count()
                comment_icon = page.locator('[data-e2e="comment-icon"]').count()

                if comment_input > 0:
                    visible = page.locator('[data-e2e="comment-input"]').first.is_visible()
                    print(
                        f"[{sec}s] Found comment-input (visible={visible}), "
                        f"top_login={top_login}, comment_icon={comment_icon}"
                    )
                    if visible:
                        break

                if comment_icon > 0 and not clicked_comment_icon:
                    print(
                        f"[{sec}s] Found comment-icon (top_login={top_login}), "
                        "clicking parent button..."
                    )
                    btn = page.locator(
                        '[data-e2e="comment-icon"]'
                    ).locator("xpath=ancestor::button[1]").first
                    if btn.count() > 0:
                        btn.click()
                        clicked_comment_icon = True
                        page.wait_for_timeout(2000)
                        ci_after = page.locator('[data-e2e="comment-input"]').count()
                        ci_vis = (
                            page.locator('[data-e2e="comment-input"]').first.is_visible()
                            if ci_after > 0
                            else False
                        )
                        print(
                            f"[{sec}s] After click: comment_input={ci_after} (visible={ci_vis})"
                        )
                        if ci_vis:
                            break
                elif top_login > 0 and sec in (5, 10, 20, 30, 45, 60):
                    print(
                        f"[{sec}s] top_login={top_login}, comment_icon={comment_icon}, "
                        f"comment_input={comment_input}"
                    )

            title = page.title()
            final_top_login = page.locator('[data-e2e="top-login-button"]').count()
            final_comment_input = page.locator('[data-e2e="comment-input"]').count()
            final_comment_vis = (
                page.locator('[data-e2e="comment-input"]').first.is_visible()
                if final_comment_input > 0
                else False
            )
            page.screenshot(path=str(BASE_DIR / "edge_result.png"))
            print(
                f"FINAL: title={title!r} top_login={final_top_login} "
                f"comment_input={final_comment_input} comment_input_visible={final_comment_vis}"
            )
        finally:
            context.close()


if __name__ == "__main__":
    main()
