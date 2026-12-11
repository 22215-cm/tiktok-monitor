import os
import sys
import json
import time
import random
from cdp_helper import open_edge_cdp

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def log_msg(msg: str):
    log_path = os.path.join(BASE_DIR, "monitor.log")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] [COMMENT_WORKER] {msg}\n")
    try:
        print(f"[{ts}] {msg}", flush=True)
    except Exception:
        pass

def post_comment(video_url: str) -> bool:
    config_path = os.path.join(BASE_DIR, "config.json")
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    comments_list = config.get("comments_list") or [
        config.get("comment_text", "красотка ❤️"),
        "Легенда!",
        "Ура, новое видео!",
        "Топ как всегда!"
    ]
    comment_text = random.choice(comments_list)

    log_msg(f"Запуск Edge CDP для видео: {video_url}")
    try:
        with open_edge_cdp(video_url, use_config_proxy=True) as (browser, context, page):
            input_found = False

            # В цикле до 45 секунд каждую секунду проверяем:
            # 1) Видно ли уже поле ввода [data-e2e="comment-input"]
            # 2) Если еще не видно, но есть вкладка "Комментарии" — кликаем по ней сразу без паузы!
            for i in range(45):
                time.sleep(1.0)

                if page.locator('[data-e2e="comment-input"], div.public-DraftEditor-content[contenteditable="true"]').first.is_visible():
                    log_msg(f"Поле ввода комментария активно на {i+1}-й сек!")
                    input_found = True
                    break

                # Пробуем кликнуть по вкладке "Комментарии" (с коротким таймаутом 1.5 сек, чтобы никогда не зависать на 30 сек!)
                for tab_loc in [
                    page.locator('[class*="RightPanelHeader"]').get_by_text("Комментарии").first,
                    page.get_by_text("Комментарии", exact=False).first,
                    page.locator('[data-e2e="comment-icon"], [data-e2e="browse-comment-icon"]').first,
                ]:
                    try:
                        if tab_loc.count() > 0 and tab_loc.is_visible():
                            tab_loc.click(timeout=1500)
                            log_msg(f"Нажал открытие комментариев на {i+1}-й сек, ждём поле ввода...")
                            time.sleep(2.0)
                            break
                    except Exception:
                        pass

                # Также пробуем проскроллить вниз, если вёрстка вертикальная
                if i in (15, 25, 35):
                    try:
                        page.mouse.wheel(0, 400)
                    except Exception:
                        pass

            if not input_found:
                shot_err = os.path.join(BASE_DIR, "comment_error.png")
                page.screenshot(path=shot_err)
                log_msg(f"ERROR: За 45 сек поле ввода так и не появилось. Скриншот: comment_error.png")
                return False

            # Имитируем небольшую паузу перед набором текста (1.5 - 2.5 сек)
            time.sleep(random.uniform(1.5, 2.5))

            input_box = page.locator('[data-e2e="comment-input"]').first
            try:
                if input_box.count() > 0:
                    input_box.click(timeout=3000)
                    time.sleep(0.4)
            except Exception:
                pass

            editor = page.locator('div.public-DraftEditor-content[contenteditable="true"], div[contenteditable="true"]').first
            if editor.count() > 0:
                editor.click(timeout=3000)
                time.sleep(0.3)

            log_msg(f"Печатаю комментарий: '{comment_text}'")
            page.keyboard.type(comment_text, delay=random.randint(45, 95))
            time.sleep(random.uniform(0.6, 1.2))

            post_btn = page.locator('button[data-e2e="comment-post"], [data-e2e="comment-post"]').first
            if post_btn.count() > 0 and post_btn.is_visible():
                post_btn.click(timeout=3000)
            else:
                page.keyboard.press("Enter")

            time.sleep(4.0)
            shot_ok = os.path.join(BASE_DIR, "comment_posted.png")
            page.screenshot(path=shot_ok)
            log_msg(f"SUCCESS: Комментарий '{comment_text}' успешно опубликован под {video_url}! (Скриншот: comment_posted.png)")
            return True

    except Exception as e:
        log_msg(f"ERROR: Ошибка в comment_worker: {e}")
        return False

if __name__ == "__main__":
    if len(sys.argv) > 1:
        post_comment(sys.argv[1])
    else:
        print("Использование: python comment_worker.py <URL_ВИДЕО>")
