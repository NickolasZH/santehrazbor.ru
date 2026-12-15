"""Помощник: работает НА home-server. Подключается к уже запущенному Chrome (CDP, 127.0.0.1:9222),
читает со stdin JSON-строки {"url": ...}, на каждую пишет в stdout одну JSON-строку:
{"status", "final_url", "html", "captcha", "error"}."""
import json
import sys

from playwright.sync_api import sync_playwright


def is_captcha(url, html):
    low = html.lower()
    return ("showcaptcha" in url or "captcha" in url or 'class="CheckboxCaptcha' in html[:20000]
            or "checkboxcaptcha" in low[:20000] or "вы не робот" in low[:20000]
            or "подтвердите, что запросы" in low[:20000])


def main():
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        page = browser.contexts[0].pages[0]
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            res = {"status": None, "final_url": None, "html": "", "captcha": False, "error": None}
            try:
                url = json.loads(line)["url"]
                resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                res["status"] = resp.status if resp else None
                page.wait_for_timeout(5000)  # дать странице дорисоваться
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(1000)
                res["final_url"] = page.url
                res["html"] = page.content()
                res["captcha"] = is_captcha(page.url, res["html"])
            except Exception as e:  # noqa: BLE001
                res["error"] = f"{type(e).__name__}: {str(e)[:200]}"
                try:
                    res["final_url"] = page.url
                except Exception:  # noqa: BLE001
                    pass
            sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
