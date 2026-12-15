#!/usr/bin/env python3
"""Контроль актуальности товаров сайта.

Проходит по всем товарам из front matter статей (content/*.md), запрашивает
карточки Яндекс Маркета, сохраняет снимок (data/snapshots/), формирует отчёт
(data/reports/) и, с флагом --apply, точечно обновляет front matter статей.

Подробности — в tools/README.md. Только стандартная библиотека + PyYAML.
"""
import argparse
import atexit
import gzip
import http.cookiejar
import html as htmllib
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONTENT = ROOT / "content"
DATA = ROOT / "data"
SNAP_DIR = DATA / "snapshots"
REPORT_DIR = DATA / "reports"
BACKUP_DIR = DATA / "backups"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Accept-Encoding": "gzip",
}
REGION = "Москва (по умолчанию)"
PAUSE = (10.0, 15.0)    # пауза между запросами к Маркету, секунды
TIMEOUT = 40
CAPTCHA_RETRIES = 3         # повторов при капче
CAPTCHA_PAUSE = (45.0, 75.0)
CAPTCHA_STOP = 3            # подряд капч (карточек) -> прервать всю проверку
RETRIES = 2              # повторов после первой неудачной попытки
PRICE_APPLY_THRESHOLD = 0.10
MIN_REVIEWS_FOR_RATING = 5  # как в build.py: при меньшем числе оценок рейтинг на сайте не выводится
RATING_LOW = 4.3
# Скачок цены относительно прошлого снимка (в долях): если новая цена отличается больше —
# не применяем автоматически, а выносим в «Требует решения». Ловит «последнюю штуку
# по двойной цене», цену чужого магазина после «Разобрали в магазине» и смену упаковки.
PRICE_JUMP_MAX = 0.40
RATING_DROP = 0.2

FRONT_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


# ---------------------------------------------------------------- сеть

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


# cookie-jar: как у обычного браузера — Маркет реже показывает капчу при повторных запросах
_cookies = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
_opener_follow = urllib.request.build_opener(_cookies)
_opener_nofollow = urllib.request.build_opener(_cookies, _NoRedirect)


class CaptchaError(Exception):
    pass
_last_request = [0.0]


def _polite_pause():
    """Выдерживает паузу 10–15 с между любыми двумя запросами к Маркету."""
    wait = _last_request[0] + random.uniform(*PAUSE) - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.time()


# ---- транспорт «api»: официальный API реферальной программы Маркета (без загрузки страниц, капчи нет)
API_URL = "https://api.content.market.yandex.ru/v3/affiliate/partner/link/info"
API_TOKEN_FILE = Path.home() / ".config" / "santehrazbor-tokens.env"
API_PAUSE = (12.0, 15.0)   # меньше ~5 с между запросами API отвечает 429 «limited»
API_TIMEOUT = 30
API_LIMIT_WAIT = (30.0, 60.0)  # ожидание после 429/403
API_LIMIT_RETRIES = 3
_api_last = [0.0]


def api_token():
    """Токен из переменной окружения или из файла KEY=VALUE. Значение нигде не выводим."""
    tok = os.environ.get("YANDEX_AFF_TOKEN", "").strip()
    if not tok and API_TOKEN_FILE.exists():
        for line in API_TOKEN_FILE.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() == "YANDEX_AFF_TOKEN":
                tok = v.strip().strip("\"'")
    if not tok:
        raise RuntimeError("нет YANDEX_AFF_TOKEN (ни в окружении, ни в файле токенов)")
    return tok


def api_link(a):
    """Ссылка для запроса: aff_url без query (?erid=...) — именно она стоит на сайте;
    ref_link_no_erid только если aff_url нет (старые ref-ссылки местами дают 404 «Partner link not found»)."""
    if a.get("aff_url"):
        return a["aff_url"].split("?", 1)[0]
    if a.get("ref_link_no_erid"):
        return a["ref_link_no_erid"]
    return None


def _api_pause():
    wait = _api_last[0] + random.uniform(*API_PAUSE) - time.time()
    if wait > 0:
        time.sleep(wait)
    _api_last[0] = time.time()


def _api_get(link, token):
    """Один запрос -> (http_status, dict|None). Токен в ошибки не попадает."""
    q = urllib.parse.urlencode({"url": link})
    req = urllib.request.Request(f"{API_URL}?{q}", headers={"Authorization": f"OAuth {token}",
                                                            "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            code, body = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        code, body = e.code, e.read()
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        data = None
    return code, data


def api_request(link, token):
    """С паузами и повторами при 429/403. -> (http_status, dict|None)."""
    for attempt in range(API_LIMIT_RETRIES + 1):
        _api_pause()
        code, data = _api_get(link, token)
        if code not in (429, 403) or attempt == API_LIMIT_RETRIES:
            return code, data
        time.sleep(random.uniform(*API_LIMIT_WAIT))
    return code, data


def _api_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def parse_api(code, data):
    """Ответ API -> (card dict, ref dict). rating/reviews/bought API не отдаёт (None = не проверялось)."""
    card = {"url": None, "http_status": code, "status": "error", "error": None, "title": None,
            "available": None, "price": None, "rating": None, "reviews": None, "bought": None,
            "source": "api", "api": True, "reward": None, "reward_fixed": None}
    if code == 200 and isinstance(data, dict) and data.get("status") == "OK":
        card["title"] = data.get("title")
        card["price"] = _api_int(data.get("price"))
        stock = _api_int(data.get("stockAmount"))
        card["available"] = None if stock is None else stock > 0
        card["reward"] = _api_int(data.get("promise"))
        card["reward_fixed"] = _api_int(data.get("fixedPromise"))
        card["osku"] = data.get("osku")
        card["status"] = "ok"
        if card["price"] is None and stock is None:
            # цена и остаток пусты: у товара нет предложений на Маркете (товар в наличии без награды
            # отдаёт цену и остаток, пустой только promise) -> считаем недоступным
            card["available"] = False
            card["no_offers"] = True
            card["error"] = "API: нет предложений (цена и остаток пусты)"
        return card, {"ok": True, "detail": f"API: ссылка рабочая, osku {data.get('osku')}"}
    if code == 200 or code in (400, 404):
        # API ответил, но ссылку не принял: считаем её битой
        msg = data.get("status") if isinstance(data, dict) else None
        card["error"] = f"API: HTTP {code}, status {msg}"
        return card, {"ok": False, "detail": f"API не принял ссылку: HTTP {code}, status {msg}"}
    card["error"] = f"API: HTTP {code}"
    return card, {"ok": None, "detail": f"ошибка проверки: API HTTP {code}"}


def check_api(a):
    """Одна карточка через API. -> (card, ref)."""
    link = api_link(a)
    if not link:
        card, _ = parse_api(0, None)
        card["error"] = "нет ссылки для API"
        return card, {"ok": None, "detail": "ссылка не задана"}
    try:
        code, data = api_request(link, api_token())
    except Exception as e:  # noqa: BLE001
        card, _ = parse_api(0, None)
        card["error"] = f"{type(e).__name__}"  # текст исключения не пишем: в нём может быть лишнее
        return card, {"ok": None, "detail": f"ошибка проверки: {type(e).__name__}"}
    card, ref = parse_api(code, data)
    card["url"] = a.get("url")
    ref["url"] = link
    return card, ref


# ---- транспорт «chrome»: страницы грузит настоящий Chrome на home-server (Маркет не даёт ему капчу)
VIA = ["socks"]  # "socks" | "chrome" | "api"
CHROME_DIR = ".local/share/market-check"  # относительно $HOME на home-server
HELPER_PY = "~/.venvs/shot/bin/python"
_helper = [None]   # Popen persistent-помощника
_chrome_started = [False]  # Chrome запустили мы, значит и закрывать нам


def _ssh(cmd, timeout=90):
    return subprocess.run(["ssh", "home-server", cmd], capture_output=True, text=True, timeout=timeout)


def chrome_start():
    """Запускает Chrome на home-server (если порт 9222 свободен) и копирует помощник."""
    busy = _ssh("curl -s -m 5 127.0.0.1:9222/json/version").stdout.strip()
    # [m] обязательна: иначе pgrep/pkill находит собственную ssh-команду
    ours = _ssh('pgrep -f "user-data-dir=.*[m]arket-check/profile" | wc -l').stdout.strip()
    if busy:
        if ours == "0":
            raise RuntimeError("порт 9222 на home-server занят Chrome с другим профилем; не трогаю")
    else:
        if ours != "0":
            raise RuntimeError("Chrome market-check запущен, но порт 9222 не отвечает")
        subprocess.run(
            ["ssh", "home-server", "DISPLAY=:0 setsid nohup google-chrome "
             "--user-data-dir=$HOME/" + CHROME_DIR + "/profile "
             "--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 "
             "--password-store=basic --use-mock-keychain --no-first-run --no-default-browser-check "
             "</dev/null >/dev/null 2>&1 &"], timeout=30)
        _chrome_started[0] = True
        for _ in range(20):
            time.sleep(2)
            if _ssh("curl -s -m 5 127.0.0.1:9222/json/version").stdout.strip():
                break
        else:
            raise RuntimeError("Chrome на home-server не ответил на порту 9222 за 40 с")
    here = Path(__file__).with_name("market_chrome_helper.py")
    subprocess.run(["scp", "-q", str(here), "home-server:" + CHROME_DIR + "/helper.py"],
                   check=True, timeout=60)


def chrome_stop():
    """Закрывает помощника и (только если запускали сами) Chrome."""
    h = _helper[0]
    _helper[0] = None
    if h is not None:
        try:
            h.stdin.close()
            h.wait(timeout=10)
        except Exception:  # noqa: BLE001
            h.kill()
    if _chrome_started[0]:
        _chrome_started[0] = False
        try:
            _ssh('pkill -f "user-data-dir=.*[m]arket-check/profile"', timeout=30)
        except Exception:  # noqa: BLE001
            pass


def _chrome_fetch(url):
    if _helper[0] is None:
        _helper[0] = subprocess.Popen(
            ["ssh", "home-server", HELPER_PY + " ~/" + CHROME_DIR + "/helper.py"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    h = _helper[0]
    h.stdin.write(json.dumps({"url": url}) + "\n")
    h.stdin.flush()
    line = h.stdout.readline()
    if not line:
        _helper[0] = None
        raise RuntimeError("помощник на home-server завершился без ответа")
    return json.loads(line)


def _http_get_chrome(url):
    r = _chrome_fetch(url)
    if r.get("captcha"):
        raise CaptchaError("Маркет показал капчу")
    if r.get("error"):
        raise RuntimeError(r["error"])
    return r["status"], r["final_url"], r["html"], None


def http_get(url, follow=True):
    """-> (status, final_url, text, location). Бросает исключение при сетевой ошибке."""
    _polite_pause()
    if VIA[0] == "chrome":
        return _http_get_chrome(url)
    req = urllib.request.Request(url, headers=HEADERS)
    opener = _opener_follow if follow else _opener_nofollow
    try:
        resp = opener.open(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        resp = e
    try:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        text = raw.decode("utf-8", errors="replace")
        status = getattr(resp, "status", None) or resp.code
        final = resp.geturl() if hasattr(resp, "geturl") else url
        if "showcaptcha" in final or 'class="CheckboxCaptcha' in text[:20000]:
            raise CaptchaError("Маркет показал капчу")
        return status, final, text, resp.headers.get("Location")
    finally:
        resp.close()


def with_retries(fn, *args, **kw):
    last = None
    captcha_left = CAPTCHA_RETRIES
    attempt = 0
    while True:
        try:
            return fn(*args, **kw)
        except CaptchaError as e:
            # капча — отдельный счётчик и длинная пауза, чтобы не злить Маркет
            last = e
            if captcha_left <= 0:
                raise
            captcha_left -= 1
            time.sleep(random.uniform(*CAPTCHA_PAUSE))
        except Exception as e:  # noqa: BLE001 — сетевые ошибки любого рода
            last = e
            if attempt >= RETRIES:
                raise
            attempt += 1
            time.sleep(random.uniform(*PAUSE))


# ---------------------------------------------------------------- разбор карточки

def card_id(url):
    m = re.search(r"/card/[^/?#]+/(\d+)", url or "")
    return m.group(1) if m else None


def _to_int(s):
    try:
        return int(re.sub(r"[^\d]", "", s))
    except ValueError:
        return None


def parse_bought(text):
    """«37 купили», «1,2 тыс. купили» -> int."""
    # только блок рейтинга ЭТОЙ карточки: «купили» у похожих товаров (сниппеты ниже)
    # в запасные варианты не берём, иначе подтянется чужое число
    m = re.search(r'data-auto="product-rating-description-item"[^>]*>.{0,500}?'
                  r'<span[^>]*>\s*([\d\s ,.]+?)\s*(тыс\.?)?\s*купил', text, re.S)
    if not m:
        return None
    num = m.group(1).replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        val = float(num)
    except ValueError:
        return None
    return int(round(val * (1000 if m.group(2) else 1)))


def parse_card(text, pid):
    """Извлекает данные именно этой карточки (productId/sku = pid).

    Опора: JSON-LD Product с "sku":"<pid>" (оффер, цена, наличие, aggregateRating),
    запасные варианты — data-auto блоки карточки. Что не найдено — None.
    """
    res = {"title": None, "available": None, "price": None, "rating": None,
           "reviews": None, "bought": None, "source": None,
           "main_sold_out": False, "other_offers_from": None, "multipack": None}
    # 1. JSON-LD Product с нужным sku. Весь фрагмент до следующего "review" —
    #    там offers и aggregateRating; ищем в окне после sku.
    for m in re.finditer(r'"sku":"%s"' % re.escape(pid), text):
        window = text[m.start(): m.start() + 4000]
        before = text[max(0, m.start() - 1500): m.start()]
        offer = re.search(r'"offers":\{[^{}]*\}', window)
        if not offer:
            continue
        off = offer.group(0)
        av = re.search(r'"availability":"([^"]+)"', off)
        pr = re.search(r'"price":"?([\d.]+)"?', off)
        res["source"] = "json-ld"
        if av:
            res["available"] = av.group(1).rsplit("/", 1)[-1] in ("InStock", "LimitedAvailability", "PreOrder")
        if pr:
            res["price"] = int(round(float(pr.group(1))))
        ag = re.search(r'"aggregateRating":\{[^{}]*\}', window)
        if ag:
            rv = re.search(r'"ratingValue":([\d.]+)', ag.group(0))
            rc = re.search(r'"ratingCount":(\d+)', ag.group(0))
            res["rating"] = float(rv.group(1)) if rv else None
            res["reviews"] = int(rc.group(1)) if rc else None
        nm = re.findall(r'"name":"((?:[^"\\]|\\.)*)"', before)
        if nm:
            try:
                res["title"] = json.loads('"%s"' % nm[-1])
            except ValueError:
                res["title"] = nm[-1]
        break
    # 2. запасные источники
    if res["title"] is None:
        m = re.search(r'<h1[^>]*>(.*?)</h1>', text, re.S)
        if m:
            res["title"] = htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() or None
    if res["rating"] is None:
        m = re.search(r'data-auto="ratingValue"[^>]*>\s*([\d.,]+)', text)
        if m:
            res["rating"] = float(m.group(1).replace(",", "."))
    if res["reviews"] is None:
        m = re.search(r'data-auto="ratingCount"[^>]*>\s*\((\d+)\)', text)
        if m:
            res["reviews"] = int(m.group(1))
    if res["price"] is None:
        m = re.search(r'data-auto="snippet-price-current"[^>]*>(.{0,400}?)₽', text, re.S)
        if m:
            digits = re.sub(r"<[^>]+>", "", m.group(1))
            res["price"] = _to_int(digits)
            if res["price"] is not None and res["source"] is None:
                res["source"] = "html"
    res["bought"] = parse_bought(text)
    # 2a. «Разобрали в магазине»: основной продавец распродал товар, а цена и оценки на
    #     странице — от других магазинов (часто мусорных). На реальных страницах JSON-LD
    #     нет совсем, надёжный признак — этот заголовок и блок «N предложений от X ₽».
    if "Разобрали в магазине" in text:
        res["main_sold_out"] = True
    m = re.search(r"предложени[а-я]*\s+от\s*(?:<[^>]+>)*\s*([\d\s  ]+)\s*(?:<[^>]+>)*\s*₽", text)
    if m:
        res["other_offers_from"] = _to_int(m.group(1))
    # 2b. «N шт в упаковке» в заголовке: цена за комплект, а не за одну штуку
    if res["title"]:
        m = re.search(r"(\d+)\s*шт\.?\s*в\s*упаковке", res["title"], re.I)
        if m and int(m.group(1)) >= 2:
            res["multipack"] = int(m.group(1))
    # 3. наличие: явные признаки «нет в продаже»
    if res["available"] is None:
        low = text.lower()
        if re.search(r"нет в продаже|нет в наличии|товар закончился|распродан", low):
            res["available"] = False
        elif 'data-auto="default-offer-buy-now-button"' in text or res["price"]:
            res["available"] = True
    elif res["available"] is True and res["price"] is None:
        res["available"] = None
    return res


def check_card(url):
    """Запрашивает карточку. -> dict с полями снимка + status."""
    pid = card_id(url)
    out = {"url": url, "http_status": None, "status": "error", "error": None,
           "title": None, "available": None, "price": None, "rating": None,
           "reviews": None, "bought": None, "source": None}
    try:
        status, final, text, _ = with_retries(http_get, url, True)
    except CaptchaError as e:
        out["status"] = "captcha"
        out["error"] = f"{e} (после {CAPTCHA_RETRIES} повторов с паузой)"
        return out
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    out["http_status"] = status
    if status == 404 or (card_id(final) != pid and "/card/" not in final) or \
            (card_id(final) is not None and card_id(final) != pid):
        out["status"] = "missing"
        out["error"] = f"карточка недоступна: HTTP {status}, итоговый URL {final[:120]}"
        return out
    if status != 200:
        out["error"] = f"HTTP {status}"
        return out
    out.update(parse_card(text, pid))
    out["status"] = "ok"
    if out["available"] is None and out["price"] is None and out["title"] is None:
        out["status"] = "parse_failed"
        out["error"] = "не удалось найти данные карточки в HTML"
    return out


def check_ref_link(link, expected_id):
    """Проверка партнёрской ссылки: редирект ведёт на карточку с тем же id.
    -> (ok: bool|None, detail)."""
    if not link:
        return None, "ссылка не задана"
    url = link
    if VIA[0] == "chrome":
        # браузер сам идёт по редиректам: целью считаем итоговый URL карточки
        try:
            _st, final, _t, _l = with_retries(http_get, url, True)
        except Exception as e:  # noqa: BLE001
            return None, f"ошибка проверки: {type(e).__name__}: {e}"
        if "/card/" in (final or ""):
            got = card_id(final)
            return got == expected_id, f"-> id {got}"
        return False, f"итоговый URL не карточка: {(final or '')[:100]}"
    try:
        for _ in range(5):
            status, _final, _t, loc = with_retries(http_get, url, False)
            if status in (301, 302, 303, 307, 308) and loc:
                url = urllib.request.urljoin(url, loc)
                if "/card/" in url:
                    got = card_id(url)
                    return got == expected_id, f"-> id {got}"
                continue
            return False, f"HTTP {status} без редиректа на карточку"
        return False, "слишком много редиректов"
    except Exception as e:  # noqa: BLE001
        return None, f"ошибка проверки: {type(e).__name__}: {e}"


# ---------------------------------------------------------------- статьи

def read_articles():
    """-> список {path, text, fm_span, meta} для статей с products."""
    arts = []
    for path in sorted(CONTENT.glob("*.md")) + sorted((CONTENT / "calc").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        m = FRONT_RE.match(text)
        if not m:
            continue
        meta = yaml.safe_load(m.group(1)) or {}
        if meta.get("products"):
            arts.append({"path": path, "text": text, "meta": meta})
    return arts


def fmt_rating(v):
    return f"{v:.1f}"


# ---------------------------------------------------------------- правка YAML

def edit_block(fm, label, changes):
    """Точечно правит значения в блоке товара `  label:` внутри front matter.

    changes: {ключ: значение | None}; None — удалить строку. Остальной текст
    не затрагивается. Возвращает новый fm.
    """
    lines = fm.split("\n")
    # границы секции products
    try:
        pstart = next(i for i, l in enumerate(lines) if re.match(r"^products:\s*$", l))
    except StopIteration:
        return fm
    start = None
    for i in range(pstart + 1, len(lines)):
        if re.match(r"^\S", lines[i]):
            break
        if re.match(r"^  %s:\s*$" % re.escape(label), lines[i]):
            start = i
            break
    if start is None:
        return fm
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^\S", lines[i]) or re.match(r"^  \S", lines[i]):
            end = i
            break
    for key, val in changes.items():
        idx = next((i for i in range(start + 1, end)
                    if re.match(r"^    %s:" % re.escape(key), lines[i])), None)
        if val is None:
            if idx is not None:
                del lines[idx]
                end -= 1
            continue
        new = f"    {key}: {val}"
        if idx is not None:
            lines[idx] = new
        else:
            # вставка: status — после name, остальные — после rating/price/последнего скалярного поля
            anchor = {"status": "name", "bought": "reviews", "reviews": "rating",
                      "rating": "price"}.get(key, "name")
            aidx = next((i for i in range(start + 1, end)
                         if re.match(r"^    %s:" % anchor, lines[i])), start)
            lines.insert(aidx + 1, new)
            end += 1
    return "\n".join(lines)


def set_updated(fm, today):
    if re.search(r"^updated:.*$", fm, re.M):
        return re.sub(r"^updated:.*$", f"updated: {today}", fm, count=1, flags=re.M)
    return re.sub(r"^(date:.*)$", r"\1\nupdated: " + today, fm, count=1, flags=re.M)


def set_prices_checked(fm, today):
    """Поле prices_checked (дата последней успешной сверки цен статьи); текст берёт из него {{prices_date}}."""
    if re.search(r"^prices_checked:.*$", fm, re.M):
        return re.sub(r"^prices_checked:.*$", f"prices_checked: {today}", fm, count=1, flags=re.M)
    for key in ("updated", "date"):
        if re.search(rf"^{key}:.*$", fm, re.M):
            return re.sub(rf"^({key}:.*)$", lambda m: m.group(1) + "\nprices_checked: " + today,
                          fm, count=1, flags=re.M)
    return fm + "\nprices_checked: " + today


def fully_checked(arts, entries):
    """Пути статей, у которых ВСЕ товары успешно загружены в этом прогоне (карточка status == ok).
    Частичный прогон (--only/--limit) или ошибка загрузки хотя бы одного товара — статья не попадает."""
    ok = {e["label"]: e["card"].get("status") == "ok" for e in entries}
    return {art["path"] for art in arts
            if all(ok.get(label) for label in art["meta"]["products"])}


def notable_changes(rows, aff):
    """Товары, у которых в этом прогоне заметно изменились цена (> PRICE_APPLY_THRESHOLD, т.е. 10 %),
    рейтинг (>= RATING_DROP) или число оценок (> 20 % и >= 5 шт).
    rows — как в main(): (статья, метка, данные в статье, карточка, пред. цена, auto, решения).
    -> [{label, name, what}] — по одному на метку."""
    by_label = {}
    for fname, label, fp, c, pp, auto, dec in rows:
        if c.get("status") != "ok" or c.get("available") is False:
            continue
        what = []
        old_p, new_p = fp.get("price"), c.get("price")
        if "price" in auto and old_p and new_p:
            what.append(f"цена {old_p} -> {new_p} ₽ ({(new_p - old_p) / old_p * 100:+.0f} %)")
        old_r, new_r = fp.get("rating"), c.get("rating")
        if old_r is not None and new_r is not None and abs(float(new_r) - float(old_r)) >= RATING_DROP - 1e-9:
            what.append(f"рейтинг {old_r} -> {fmt_rating(new_r)}")
        old_n, new_n = fp.get("reviews"), c.get("reviews")
        if isinstance(old_n, int) and isinstance(new_n, int) and abs(new_n - old_n) >= 5                 and abs(new_n - old_n) / max(old_n, 1) > 0.2:
            what.append(f"оценок {old_n} -> {new_n}")
        if what:
            by_label.setdefault(label, {"label": label, "name": fp.get("name") or label, "what": []})
            for w in what:
                if w not in by_label[label]["what"]:
                    by_label[label]["what"].append(w)
    return [{"label": v["label"], "name": v["name"], "what": "; ".join(v["what"])} for v in by_label.values()]


def reread_lines(rows, aff):
    """Раздел отчёта «Перечитать после изменения цен» (список строк markdown)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import check_text
    return check_text.reread_section(notable_changes(rows, aff))


# ---------------------------------------------------------------- основной процесс

def latest_previous_snapshot(today):
    files = sorted(p for p in SNAP_DIR.glob("*.json") if p.stem < today) if SNAP_DIR.exists() else []
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def decide(entry, fm_prod, prev, price_is_sum=False):
    """Формирует решения по товару: (auto, decide_, info, remove).
    auto — что обновить автоматически, decide_ — требует решения, info — справочные строки,
    remove — True, если товар недоступен сейчас и был недоступен в прошлом снимке (убрать из статей)."""
    auto, decide_, info, remove = {}, [], [], False
    r = entry["card"]
    label = entry["label"]
    fm_price = fm_prod.get("price")
    fm_rating = fm_prod.get("rating")
    unavailable_now = fm_prod.get("status") == "unavailable"

    if r["status"] == "missing":
        decide_.append(f"карточка пропала ({r['error']})")
    elif r["status"] != "ok":
        decide_.append(f"не удалось получить карточку: {r['error']}")
    else:
        if r["available"] is False:
            prev_card = ((prev or {}).get(label) or {}).get("card") or {}
            if prev_card.get("status") == "ok" and prev_card.get("available") is False:
                remove = True  # нет в продаже две проверки подряд
            else:
                decide_.append("нет в продаже")
            if not unavailable_now:
                auto["status"] = "unavailable"
        elif r["available"] is True:
            if unavailable_now:
                auto["status"] = None  # вернулся в продажу
        else:
            decide_.append("не удалось определить наличие")
        # основной продавец распродал / упаковка из нескольких штук: цена, рейтинг и
        # число оценок на странице недостоверны — ничего из этого не применяем
        suspicious = False
        if r["available"] is not False and r.get("main_sold_out"):
            suspicious = True
            # цену берём у других магазинов (other_offers_from, иначе цена на странице); рейтинг/оценки/купили не применяем
            sold_price = r.get("other_offers_from") or r.get("price")
            if r.get("multipack"):
                pass  # цена упаковки недостоверна — разбираем ниже как multipack
            elif sold_price:
                info.append(f"основной продавец распродал, цена взята у других магазинов: {sold_price} ₽")
                if fm_price and abs(sold_price - fm_price) / fm_price > PRICE_APPLY_THRESHOLD:
                    auto["price"] = sold_price
            else:
                decide_.append("основной продавец распродал («Разобрали в магазине»), цены у других магазинов нет"
                               f"; цена/рейтинг не применены (в статье {fm_price} ₽)")
        if r["available"] is not False and r.get("multipack"):
            suspicious = True
            decide_.append(f"карточка продаёт {r['multipack']} шт в упаковке"
                           f" (цена {r['price']} ₽); цена/рейтинг не применены")
        prev_price = (((prev or {}).get(label) or {}).get("card") or {}).get("price")
        if r["available"] is not False and not suspicious and r["price"] and prev_price                 and abs(r["price"] - prev_price) / prev_price > PRICE_JUMP_MAX:
            suspicious = True
            decide_.append(f"скачок {(r['price'] - prev_price) / prev_price * 100:+.0f} % "
                           f"({prev_price} -> {r['price']} ₽ к прошлому снимку) — проверить вручную")
        if r["available"] is not False and suspicious:
            pass
        elif r["available"] is not False:
            if r["price"] is None:
                decide_.append("не удалось извлечь цену")
            elif price_is_sum:
                # в affiliate.json "price_is_sum": true — цена в статье равна сумме нескольких карточек
                # сравниваем цену карточки с её же ценой в прошлом снимке, а не с суммой в статье
                if prev_price and abs(r["price"] - prev_price) / prev_price > PRICE_APPLY_THRESHOLD:
                    decide_.append(f"компонент комплекта изменился: {prev_price} -> {r['price']} ₽, "
                                   f"пересчитать сумму (в статье {fm_price})")
            elif fm_price and abs(r["price"] - fm_price) / fm_price > PRICE_APPLY_THRESHOLD:
                auto["price"] = r["price"]
            if r["rating"] is not None:
                if fm_rating is None or abs(r["rating"] - float(fm_rating)) > 1e-9:
                    auto["rating"] = fmt_rating(r["rating"])
                if r["reviews"] is not None and r["reviews"] != fm_prod.get("reviews"):
                    auto["reviews"] = r["reviews"]
            elif (r["status"] == "ok" and not r.get("api") and fm_rating is not None
                  and isinstance(fm_prod.get("reviews"), (int, float))
                  and fm_prod["reviews"] >= MIN_REVIEWS_FOR_RATING):
                # рейтинг в статье не удаляем; на карточке нет блока оценок — решает человек
                decide_.append(f"на Маркете нет оценок/не извлечён рейтинг (в статье {fm_rating})")
            if r["bought"] is not None and r["bought"] != fm_prod.get("bought"):
                auto["bought"] = r["bought"]
        # рейтинг
        if r["rating"] is not None:
            if r["rating"] < RATING_LOW:
                decide_.append(f"рейтинг {fmt_rating(r['rating'])} ниже {RATING_LOW}")
            for src, base in (("статье", fm_rating),
                              ("прошлом снимке", ((prev or {}).get(label) or {}).get("card", {}).get("rating"))):
                if base is not None and float(base) - r["rating"] >= RATING_DROP - 1e-9:
                    decide_.append(f"рейтинг упал с {fmt_rating(float(base))} до "
                                   f"{fmt_rating(r['rating'])} (по {src})")
                    break
    if entry["ref"]["ok"] is False:
        decide_.append(f"партнёрская ссылка ведёт не на ту карточку ({entry['ref']['detail']})")
    for k in ("aff", ):
        if entry.get(k) and entry[k]["ok"] is False:
            decide_.append(f"aff_url ведёт не на ту карточку ({entry[k]['detail']})")
    if entry["ref"]["ok"] is None and entry["ref"]["detail"] != "ссылка не задана":
        decide_.append(f"ссылку не удалось проверить ({entry['ref']['detail']})")
    return auto, decide_, info, remove


def apply_changes(arts, plan, today, checked=()):
    """plan: {путь_статьи: {label: changes}} -> правит файлы, делает бэкапы.
    checked — пути статей, полностью проверенных в этом прогоне: им ставится prices_checked = today
    (`updated` при этом меняется только если изменились сами данные товаров)."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    done = []
    for art in arts:
        ch = plan.get(art["path"])
        if not ch and art["path"] not in checked:
            continue
        text = art["text"]
        m = FRONT_RE.match(text)
        fm = m.group(1)
        new_fm = fm
        for label, changes in (ch or {}).items():
            new_fm = edit_block(new_fm, label, changes)
        if new_fm != fm:
            new_fm = set_updated(new_fm, today)
        if art["path"] in checked:
            new_fm = set_prices_checked(new_fm, today)
        if new_fm == fm:
            continue
        new_text = text[:m.start(1)] + new_fm + text[m.end(1):]
        shutil_backup = BACKUP_DIR / f"{art['path'].stem}.{stamp}.md"
        shutil_backup.write_text(text, encoding="utf-8", newline="")
        art["path"].write_text(new_text, encoding="utf-8", newline="")
        done.append(art["path"].name)
    return done


def run_checks(labels, aff, no_links):
    """Проверяет карточки по порядку. Возвращает (entries, прервано_капчей)."""
    entries = []
    captcha_run = 0  # капч подряд; любой другой результат сбрасывает
    for n, label in enumerate(labels, 1):
        a = aff.get(label)
        if not a:
            entries.append({"label": label, "card": {"status": "error", "error": "нет в affiliate.json"},
                            "ref": {"ok": None, "detail": "нет в affiliate.json"}})
            captcha_run = 0
            continue
        exp_id = card_id(a.get("url"))
        if VIA[0] == "api":
            card, ref = check_api(a)
            entries.append({"label": label, "card_id": exp_id, "card": card, "ref": ref, "aff": None})
            print(f"[{n}/{len(labels)}] {label}: {card['status']}, доступен={card.get('available')}, "
                  f"цена={card.get('price')}, награда={card.get('reward')}, ссылка={ref['ok']}", flush=True)
            continue
        card = check_card(a["url"])
        captcha_run = captcha_run + 1 if card.get("status") == "captcha" else 0
        ref = {"ok": None, "detail": "ссылка не задана"}
        affc = None
        if not no_links:
            ok, det = check_ref_link(a.get("ref_link_no_erid"), exp_id)
            ref = {"ok": ok, "detail": det, "url": a.get("ref_link_no_erid")}
            if a.get("aff_url"):
                ok2, det2 = check_ref_link(a["aff_url"], exp_id)
                affc = {"ok": ok2, "detail": det2}
        entries.append({"label": label, "card_id": exp_id, "card": card, "ref": ref, "aff": affc})
        print(f"[{n}/{len(labels)}] {label}: {card['status']}, "
              f"доступен={card.get('available')}, цена={card.get('price')}, "
              f"рейтинг={card.get('rating')}, оценок={card.get('reviews')}, "
              f"купили={card.get('bought')}, ссылка={ref['ok']}", flush=True)
        if captcha_run >= CAPTCHA_STOP:
            return entries, True
    return entries, False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="обновить front matter статей")
    ap.add_argument("--limit", type=int, help="проверить только первые N товаров")
    ap.add_argument("--only", action="append", help="только эта метка (можно несколько раз)")
    ap.add_argument("--dry-run", action="store_true",
                    help="ничего не писать (ни статьи, ни снимок, ни отчёт), только вывод в консоль")
    ap.add_argument("--via", choices=("socks", "chrome", "api"), default="socks",
                    help="транспорт: socks (urllib через туннель) chrome (Chrome на home-server) или api (API реферальной программы, без страниц)")
    ap.add_argument("--no-links", action="store_true", help="не проверять партнёрские ссылки")
    args = ap.parse_args()
    if args.dry_run and args.apply:
        ap.error("--dry-run несовместим с --apply")

    sys.stdout.reconfigure(encoding="utf-8")
    if args.via == "api":
        VIA[0] = "api"
    if args.via == "chrome":
        VIA[0] = "chrome"
        atexit.register(chrome_stop)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        chrome_start()
    today = date.today().isoformat()
    aff = json.loads((ROOT / "affiliate.json").read_text(encoding="utf-8"))
    arts = read_articles()

    # метка -> список (статья, данные товара)
    usage = {}
    for art in arts:
        for label, p in art["meta"]["products"].items():
            usage.setdefault(label, []).append((art, p))
    labels = list(usage)
    if args.only:
        only = {x.strip() for v in args.only for x in v.split(",") if x.strip()}
        labels = [l for l in labels if l in only]
    if args.limit:
        labels = labels[:args.limit]
    prev = latest_previous_snapshot(today)
    prev_items = (prev or {}).get("items", {})
    print(f"Товаров к проверке: {len(labels)}", flush=True)

    entries, aborted = run_checks(labels, aff, args.no_links)
    if aborted:
        print(f"STOP: капча {CAPTCHA_STOP} карточки подряд, проверка прервана", flush=True)
        return 4

    # --- решения
    plan = {}
    rows = []
    auto_lines, decide_lines = [], []
    remove_lines, info_lines = [], []
    for e in entries:
        label = e["label"]
        if label not in usage:
            continue
        for art, fm_prod in usage[label]:
            auto, dec, inf, rm = decide(e, fm_prod, prev_items, (aff.get(label) or {}).get("price_is_sum", False))
            e.setdefault("decisions", []).extend(dec)
            if rm:
                remove_lines.append(f"- `{label}` ({art['path'].name})")
            for d in inf:
                info_lines.append(f"- `{label}` ({art['path'].name}): {d}")
            if auto:
                plan.setdefault(art["path"], {})[label] = auto
            c = e["card"]
            pp = ((prev_items.get(label) or {}).get("card") or {}).get("price")
            rows.append((art["path"].name, label, fm_prod, c, pp, auto, dec))
            for k, v in auto.items():
                old = fm_prod.get(k)
                auto_lines.append(f"- `{label}` ({art['path'].name}): {k}: {old if old is not None else '—'} -> "
                                  f"{v if v is not None else 'снято'}")
            for d in dec:
                decide_lines.append(f"- `{label}` ({art['path'].name}): {d}")

    if args.dry_run:  # только консоль: ничего не пишем в content/, data/snapshots/, data/reports/
        print("\nДРАЙ-РАН. Было бы обновлено автоматически:")
        print("\n".join(auto_lines) or "  нет изменений")
        print("\nСправочно:")
        print("\n".join(info_lines) or "  нет")
        print("\nУбрать из статей (нет в продаже 2 проверки подряд):")
        print("\n".join(remove_lines) or "  нет")
        print("\nТребует решения:")
        print("\n".join(decide_lines) or "  ничего")
        print("\n" + "\n".join(reread_lines(rows, aff)))
        done_arts = sorted(p.name for p in fully_checked(arts, entries))
        print("prices_checked было бы записано: " + (", ".join(done_arts) or "нет"))
        return 0

    # --- снимок
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    snap = {"date": today, "time": datetime.now().isoformat(timespec="seconds"),
            "region": REGION, "applied": bool(args.apply),
            "items": {e["label"]: {k: v for k, v in e.items() if k != "label"} for e in entries}}
    snap_path = SNAP_DIR / f"{today}.json"
    if args.only or args.limit:  # частичный прогон — не затираем полный снимок
        if snap_path.exists():
            old = json.loads(snap_path.read_text(encoding="utf-8"))
            old["items"].update(snap["items"])
            old["time"] = snap["time"]
            snap = old
    snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")

    # --- применение
    applied = []
    checked = fully_checked(arts, entries)
    if args.apply:
        applied = apply_changes(arts, plan, today, checked)

    # --- отчёт
    def cell(v, suffix=""):
        return "—" if v is None else f"{v}{suffix}"

    md = [f"# Отчёт о проверке товаров — {today}", "",
          f"Регион: {REGION}. Время: {snap['time']}. Проверено товаров: {len(entries)}. "
          f"Режим: {'--apply (front matter обновлён)' if args.apply else 'только проверка (без --apply)'}.", "",
          "## Изменения по товарам", "",
          "| Статья | Метка | Цена в статье | Цена на Маркете | Прошлый снимок | Рейтинг: статья / Маркет | "
          "Оценок: статья / Маркет | Купили: статья / Маркет | Наличие | Ссылка |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    ref_by = {e["label"]: e["ref"] for e in entries}
    for fname, label, fp, c, pp, auto, dec in rows:
        av = {True: "в продаже", False: "нет в продаже", None: "?"}[c.get("available")]
        if c["status"] == "missing":
            av = "карточка пропала"
        elif c["status"] not in ("ok",):
            av = "ошибка"
        r = ref_by[label]
        rl = {True: "ок", False: "БИТАЯ", None: "—"}[r["ok"]]
        md.append(f"| {fname} | `{label}` | {cell(fp.get('price'), ' ₽')} | {cell(c.get('price'), ' ₽')} | "
                  f"{cell(pp, ' ₽')} | {cell(fp.get('rating'))} / {cell(c.get('rating'))} | "
                  f"{cell(fp.get('reviews'))} / {cell(c.get('reviews'))} | "
                  f"{cell(fp.get('bought'))} / {cell(c.get('bought'))} | {av} | {rl} |")
    md += ["", "## Обновлено автоматически" if args.apply else
           "## Было бы обновлено автоматически (при --apply)", ""]
    md += auto_lines or ["Нет изменений."]
    if args.apply:
        md += ["", "Изменены файлы: " + (", ".join(applied) if applied else "нет") +
               f". Бэкапы: `data/backups/`."]
    # --- награда 0: Маркет отдаёт referralReward только залогиненному, поэтому берём записанное в affiliate.json
    reward_lines = []
    for e in entries:
        label = e["label"]
        if label not in usage:
            continue
        arts_txt = ", ".join(a["path"].name for a, _ in usage[label])
        rkeys = sorted(k for k in (aff.get(label) or {}) if re.fullmatch(r"reward_rub_\d{4}_\d{2}_\d{2}", k))
        if e["card"].get("api"):
            # режим api: берём свежую награду из ответа API (affiliate.json не трогаем)
            rw = e["card"].get("reward")
            if rw is None:
                if e["card"]["status"] != "ok":
                    continue
                if e["card"].get("no_offers"):
                    line = f"- `{label}` ({arts_txt}): нет предложений (цена и остаток пусты)"
                else:
                    line = f"- `{label}` ({arts_txt}): API не вернул награду"
            elif rw == 0:
                line = f"- `{label}` ({arts_txt}): награда 0 по данным API на {today} — заменить модель на аналог с наградой"
            else:
                continue
        elif not rkeys:
            line = f"- `{label}` ({arts_txt}): награда не записана"
        elif aff[label][rkeys[-1]] == 0:
            d = rkeys[-1][len("reward_rub_"):].replace("_", "-")
            line = f"- `{label}` ({arts_txt}): награды нет с {d} — заменить модель на аналог с наградой"
        else:
            continue
        reward_lines.append(line)
        decide_lines.append(line)
    md += ["", "## Награда 0 (API в режиме --via api, иначе affiliate.json)", ""]
    md += reward_lines or ["Нет."]
    md += ["", "## Справочно", ""]
    md += info_lines or ["Нет."]
    md += ["", "## Убрать из статей (нет в продаже 2 проверки подряд)", ""]
    md += remove_lines or ["Нет."]
    md += ["", "## Требует решения", ""]
    md += decide_lines or ["Ничего."]
    md += [""]
    try:
        md += reread_lines(rows, aff)
    except Exception as e:  # noqa: BLE001
        md += ["## Перечитать после изменения цен", "", f"ошибка: {type(e).__name__}: {e}", ""]
    report_path = REPORT_DIR / (f"{today}-partial.md" if (args.only or args.limit) else f"{today}.md")
    report_path.write_text("\n".join(md) + "\n", encoding="utf-8")

    # дополнительные проверки (без сети, только отчёт); сбой в них не должен ломать основную проверку
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    for title, mod in (("текста", "check_text"), ("сайта", "check_site")):
        try:
            section, _n = __import__(mod).build_report()
        except Exception as e:  # noqa: BLE001
            section = f"## Проверка {title}\n\nошибка проверки {title}: {type(e).__name__}: {e}\n"
        with open(report_path, "a", encoding="utf-8") as fh:
            fh.write("\n" + section.rstrip("\n") + "\n")

    ok = sum(1 for e in entries if e["card"]["status"] == "ok")
    n_dec = sum(1 for e in entries if e.get("decisions"))
    n_upd = sum(len(v) for v in plan.values())
    print("\nСводка:")
    print(f"  проверено товаров: {len(entries)} (карточка получена: {ok}, ошибок/пропали: {len(entries) - ok})")
    print(f"  {'обновлено' if args.apply else 'к обновлению (без --apply не записано)'}: {n_upd} товаров")
    print(f"  требует решения: {n_dec} товаров")
    print(f"  снимок: {snap_path}")
    print(f"  отчёт:  {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
