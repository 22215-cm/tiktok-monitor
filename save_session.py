import json
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

def parse_proxy(proxy_url: str):
    if not proxy_url:
        return None
    p = urlparse(proxy_url)
    proxy_dict = {"server": f"{p.scheme}://{p.hostname}:{p.port}"}
    if p.username:
        proxy_dict["username"] = p.username
    if p.password:
        proxy_dict["password"] = p.password
    return proxy_dict

def main():
    with open("config.json", "r", encoding="utf-8") as f:
        config = json.load(f)

    proxy = parse_proxy(config.get("proxy", ""))

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            proxy=proxy,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1366, "height": 768},
            locale="ru-RU"
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()
        page.goto("https://www.tiktok.com/login")

        print("\n=== ВОЙДИТЕ В СВОЙ АККАУНТ TIKTOK В ОТКРЫВШЕМСЯ ОКНЕ ===")
        input("После того как войдёте и увидите свою ленту, нажмите Enter здесь в консоли...")

        context.storage_state(path="tiktok_state.json")
        print("Сессия успешно сохранена в tiktok_state.json!")
        browser.close()

if __name__ == "__main__":
    main()
