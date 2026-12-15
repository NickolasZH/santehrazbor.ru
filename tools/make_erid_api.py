#!/usr/bin/env python3
"""Маркировка рекламы для товара Яндекс Маркета через официальный API реферальной программы.

Заменяет браузерный ~/market-rewards/make_erid.py (сломан с 15.12.2026: в Дистрибуции убрали форму ссылок).

Шаги:
  1. POST https://api.content.market.yandex.ru/v3/affiliate/marking/ — регистрирует креатив в ОРД Яндекса,
     erid лежит в ответе в data.token. КАЖДЫЙ реальный вызов создаёт НОВЫЙ креатив в госреестре рекламы.
  2. GET .../partner/link/create (url, clid, vid, erid) — короткая ссылка с erid: link.shortUrl.
  3. GET .../partner/link/info по короткой ссылке без erid — награда (promise), через check_products.api_request.

По умолчанию режим сухого прогона: печатает запросы (токен замаскирован), сеть не трогает.
Реальные вызовы — только с --register или --erid. --erid ERID пропускает POST /marking (креатив
не создаётся) и берёт готовый erid для link/create, награды и --write; нужен, если креатив уже
зарегистрирован (erid смотреть в GET /marking?clid=...). Если в ответе POST erid не нашёлся, он ищется
в GET /marking по точному description (самый новый неархивный). --write обновляет affiliate.json[label].

Запуск из site/:
  .venv/bin/python tools/make_erid_api.py <label> <url карточки> "<модель>" [--vid V] [--register | --erid ERID] [--write]
"""
import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_products as cp  # noqa: E402  токен и запросы к link/info — оттуда, не дублируем

BASE = "https://api.content.market.yandex.ru/v3/affiliate"
MARKING_URL = f"{BASE}/marking/"
LINK_CREATE_URL = f"{BASE}/partner/link/create"
CLID = 15457815  # CLID «Партнерские ссылки», см. notes/market-and-distribution.md
OKVED = "62.01"
TIMEOUT = 30
AFFILIATE_JSON = Path(__file__).resolve().parent.parent / "affiliate.json"
AD_LABEL = "Реклама. ООО «Яндекс Маркет», ИНН 9704254424, erid: {erid}"
MASK = "***ТОКЕН***"


def marking_body(card_url, model, clid=CLID):
    """Тело POST /marking. is_social и is_native НЕ передаём (требование Яндекса)."""
    return {
        "clid": clid,
        "service": "market",
        "type": "cpa",
        "form": "text-block",
        "text_data": [f"{model} — Смотреть цену на Маркете →"],
        "media_data": [],
        "description": (f"{model} на Яндекс Маркете. Ссылка-кнопка в обзорных статьях "
                        "о выборе сантехники на сайте santehrazbor.ru."),
        "urls": [card_url],
        "okveds": [OKVED],
    }


def link_params(card_url, vid, erid, clid=CLID):
    return {"url": card_url, "clid": clid, "vid": vid, "erid": erid, "format": "json"}


def _headers(token, json_body=False):
    h = {"Authorization": f"OAuth {token}", "Accept": "application/json"}
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _call(req):
    """-> (http_status, dict|None). Тексты ошибок с токеном не выводим."""
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            code, body = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        code, body = e.code, e.read()
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        data = None
    return code, data


def _extract_erid(data):
    """erid из разных возможных форм ответа POST /marking; None, если не нашли."""
    if not isinstance(data, dict):
        return None
    d = data.get("data")
    cands = []
    if isinstance(d, dict):
        cands += [d.get("token"), d.get("erid")]
    elif isinstance(d, list) and d and isinstance(d[0], dict):
        cands += [d[0].get("token"), d[0].get("erid")]
    cands += [data.get("token"), data.get("erid")]
    for c in cands:
        if isinstance(c, str) and c:
            return c
    return None


def find_creative_by_description(description, token, clid=CLID, max_pages=10):
    """GET /marking (страницы по 100, по next, не больше max_pages) -> erid самого нового
    неархивного креатива с description, равным отправленному. RuntimeError, если не нашли."""
    url = f"{MARKING_URL}?{urllib.parse.urlencode({'clid': clid, 'page': 1, 'page_size': 100})}"
    found = []
    for _ in range(max_pages):
        code, data = _call(urllib.request.Request(url, headers=_headers(token)))
        d = data.get("data") if isinstance(data, dict) else None
        if code != 200 or not isinstance(d, dict):
            raise RuntimeError(f"GET /marking: HTTP {code}; креатив мог быть создан, "
                               "повторно вслепую НЕ регистрировать")
        for it in d.get("results") or []:
            if (isinstance(it, dict) and not it.get("is_archived") and it.get("description") == description
                    and it.get("token")):
                found.append(it)
        url = d.get("next")
        if not url:
            break
    if not found:
        raise RuntimeError("erid не найден ни в ответе POST, ни в списке GET /marking: креатив мог быть "
                           "создан, повторно вслепую НЕ регистрировать (проверьте список вручную, затем --erid)")
    return max(found, key=lambda it: it.get("dt_created") or "")["token"]


def register_creative(body, token):
    """POST /marking -> erid. Если в ответе его нет (форма не подтверждена), берём из GET /marking
    по точному description. RuntimeError, если ответ не ок."""
    req = urllib.request.Request(MARKING_URL, data=json.dumps(body).encode("utf-8"),
                                 headers=_headers(token, True), method="POST")
    code, data = _call(req)
    result = data.get("result") if isinstance(data, dict) else None
    if not 200 <= code < 300:
        raise RuntimeError(f"POST /marking: HTTP {code}, result={result}")
    erid = _extract_erid(data)
    if erid:
        return erid
    if result != "ok":
        raise RuntimeError(f"POST /marking: HTTP {code}, result={result}")
    # ответ без erid: печатаем сырой JSON (токена в нём нет), чтобы узнать форму
    print("POST /marking: erid не найден в ответе, сырой ответ: "
          + json.dumps(data, ensure_ascii=False), file=sys.stderr)
    return find_creative_by_description(body.get("description"), token, body.get("clid", CLID))


def create_link(params, token):
    """GET partner/link/create -> shortUrl (уже с ?erid=...)."""
    req = urllib.request.Request(f"{LINK_CREATE_URL}?{urllib.parse.urlencode(params)}",
                                 headers=_headers(token))
    code, data = _call(req)
    short = None
    if isinstance(data, dict) and isinstance(data.get("link"), dict):
        short = data["link"].get("shortUrl")
    if code != 200 or not short:
        raise RuntimeError(f"link/create: HTTP {code}, status={data.get('status') if isinstance(data, dict) else None}")
    return short


def fetch_reward(ref_link, token):
    """Награда в рублях из partner/link/info (promise); None, если не удалось."""
    try:
        code, data = cp.api_request(ref_link, token)
    except Exception:  # noqa: BLE001
        return None
    if code == 200 and isinstance(data, dict) and data.get("status") == "OK":
        return cp._api_int(data.get("promise"))
    return None


def build_result(label, short_url, erid, reward):
    base, _, query = short_url.partition("?")
    aff_url = short_url if "erid=" in query else f"{base}?erid={erid}"
    return {
        "label": label,
        "aff_url": aff_url,
        "erid": erid,
        "ad_label": AD_LABEL.format(erid=erid),
        "ref_link_no_erid": base,
        "short_url": short_url,
        "reward_rub": reward,
    }


def write_affiliate(result, path=AFFILIATE_JSON, today=None):
    """Обновляет affiliate.json[label]: существующие ключи (url и др.) сохраняются.
    Формат файла: indent=2, ensure_ascii=False, перевод строки в конце."""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    label = result["label"]
    if label not in data:
        raise KeyError(f"в {path.name} нет ключа {label}")
    entry = data[label]
    for k in ("aff_url", "erid", "ad_label", "ref_link_no_erid"):
        entry[k] = result[k]
    if result.get("reward_rub") is not None:
        entry["reward_rub_" + (today or date.today()).strftime("%Y_%m_%d")] = result["reward_rub"]
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def dry_run(args):
    body = marking_body(args.card_url, args.model, args.clid)
    print("СУХОЙ ПРОГОН: сеть не используется, креатив не регистрируется. Для реального вызова — --register.")
    print(f"1) POST {MARKING_URL}")
    print(f"   headers: Authorization: OAuth {MASK}, Content-Type: application/json")
    print("   json: " + json.dumps(body, ensure_ascii=False, indent=2).replace("\n", "\n   "))
    params = link_params(args.card_url, args.vid, "<erid из шага 1>", args.clid)
    print(f"2) GET {LINK_CREATE_URL}")
    print(f"   headers: Authorization: OAuth {MASK}")
    print("   params: " + json.dumps(params, ensure_ascii=False))
    print(f"3) GET {cp.API_URL} (url=<короткая ссылка без erid>) — награда (promise)")
    if args.write:
        print(f"--write: после реального запуска будет обновлён {AFFILIATE_JSON.name}[{args.label}]")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("label", help="ключ в affiliate.json")
    ap.add_argument("card_url", help="URL карточки Маркета")
    ap.add_argument("model", help="название модели для текста креатива")
    ap.add_argument("--vid", help="VID ссылки (по умолчанию = label)")
    ap.add_argument("--clid", type=int, default=CLID)
    ap.add_argument("--register", action="store_true", help="РЕАЛЬНО зарегистрировать креатив в ОРД (новый на каждый запуск)")
    ap.add_argument("--erid", help="готовый erid: НЕ вызывать POST /marking, сразу link/create + награда (реальные вызовы)")
    ap.add_argument("--write", action="store_true", help="записать результат в affiliate.json")
    args = ap.parse_args(argv)
    args.vid = args.vid or args.label

    if not args.register and not args.erid:
        dry_run(args)
        return 0
    if args.write:
        # до любых сетевых вызовов: иначе креатив зарегистрируется, а запись упадёт
        try:
            known = json.loads(AFFILIATE_JSON.read_text(encoding="utf-8"))
            if args.label not in known:
                raise KeyError(f"в {AFFILIATE_JSON.name} нет ключа {args.label}")
        except Exception as e:  # noqa: BLE001
            print(f"ОШИБКА: --write невозможен, сетевые вызовы не выполнялись: {e}", file=sys.stderr)
            return 1
    try:
        token = cp.api_token()
        if args.erid:
            erid = args.erid
        else:
            erid = register_creative(marking_body(args.card_url, args.model, args.clid), token)
            # erid уже получен: если дальше сбой, не теряем его
            print(f"erid получен: {erid}", file=sys.stderr)
        short = create_link(link_params(args.card_url, args.vid, erid, args.clid), token)
        reward = fetch_reward(short.split("?", 1)[0], token)
    except Exception as e:  # noqa: BLE001
        print(f"ОШИБКА: {e}", file=sys.stderr)
        return 1
    result = build_result(args.label, short, erid, reward)
    # результат печатаем до записи: короткая ссылка и erid не должны теряться
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    if args.write:
        try:
            write_affiliate(result)
        except Exception as e:  # noqa: BLE001
            print(f"ОШИБКА записи в {AFFILIATE_JSON.name}: {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
