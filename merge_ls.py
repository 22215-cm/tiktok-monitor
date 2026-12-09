import json
import subprocess

input("\n>>> СКОПИРУЙТЕ СТРОЧКУ copy(...) В КОНСОЛИ БРАУЗЕРА И НАЖМИТЕ ENTER ЗДЕСЬ <<<")

# Сохраняем буфер обмена напрямую в UTF-8 файл средствами PowerShell
subprocess.run(
    ["powershell", "-Command", "Get-Clipboard | Set-Content -Path ls_dump.json -Encoding UTF8"],
    check=True
)

with open("ls_dump.json", "r", encoding="utf-8-sig") as f:
    browser_data = json.load(f)

ua = browser_data["ua"]
ls_items = browser_data["ls"]

with open("tiktok_state.json", "r", encoding="utf-8") as f:
    state = json.load(f)

clean_cookies = []
seen = set()
for c in state.get("cookies", []):
    if c["name"] in ("delay_guest_mode_vid", "perf_feed_cache"):
        continue
    key = (c["name"], c["domain"])
    if key not in seen:
        clean_cookies.append(c)
        seen.add(key)

state["cookies"] = clean_cookies
state["origins"] = [
    {
        "origin": "https://www.tiktok.com",
        "localStorage": ls_items
    }
]

with open("tiktok_state.json", "w", encoding="utf-8") as f:
    json.dump(state, f, indent=2, ensure_ascii=False)

with open("browser_ua.txt", "w", encoding="utf-8") as f:
    f.write(ua)

print(f"УСПЕХ! Сохранено кук: {len(clean_cookies)} | Записей localStorage: {len(ls_items)}")
print(f"User-Agent: {ua}")
