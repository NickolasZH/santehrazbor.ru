"""Отправка изменённых URL в IndexNow (Яндекс, Bing и др.).

Запуск из site/: .venv/bin/python tools/indexnow.py [--all] [--dry-run]
Берёт URL и lastmod из docs/sitemap.xml, ключ — из config.json (indexnow_key).
Состояние (что уже отправлено) — data/indexnow_last.json:
{url: {"lastmod": "YYYY-MM-DD", "sha256": "<хеш docs/.../index.html>"}}.
Старый формат {url: "YYYY-MM-DD"} читается. URL уходит, если изменился lastmod
или хеш файла страницы (или URL новый).
"""
import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITEMAP = ROOT / "docs" / "sitemap.xml"
CONFIG = ROOT / "config.json"
STATE = ROOT / "data" / "indexnow_last.json"
ENDPOINTS = ["https://yandex.com/indexnow", "https://api.indexnow.org/indexnow"]
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def read_sitemap():
    tree = ET.parse(SITEMAP)
    result = {}
    for u in tree.getroot().findall("s:url", NS):
        loc = u.findtext("s:loc", default="", namespaces=NS).strip()
        lastmod = u.findtext("s:lastmod", default="", namespaces=NS).strip()
        if loc:
            result[loc] = lastmod
    return result


def page_hash(url, docs=None):
    """sha256 файла страницы в docs/ или None, если файла нет."""
    docs = docs or SITEMAP.parent
    path = urllib.parse.urlparse(url).path.lstrip("/")
    if not path or path.endswith("/"):
        path += "index.html"
    f = docs / path
    try:
        return hashlib.sha256(f.read_bytes()).hexdigest()
    except OSError:
        return None


def normalize_state(raw):
    """Приводит старый формат {url: lastmod} к {url: {"lastmod", "sha256"}}."""
    result = {}
    for u, v in raw.items():
        if isinstance(v, dict):
            result[u] = {"lastmod": v.get("lastmod", ""), "sha256": v.get("sha256")}
        else:
            result[u] = {"lastmod": v, "sha256": None}
    return result


def select_urls(sitemap, hashes, state, send_all=False):
    """Возвращает (список [(url, причина)], обновлённое состояние для записи хешей без отправки)."""
    to_send = []
    silent = {}
    for u, d in sitemap.items():
        old = state.get(u)
        h = hashes.get(u)
        if send_all:
            reason = "all"
        elif old is None:
            reason = "new"
        elif old["lastmod"] != d:
            reason = "lastmod"
        elif h is not None and old["sha256"] is None:
            # старая запись без хеша, lastmod тот же: только запоминаем хеш
            silent[u] = {"lastmod": d, "sha256": h}
            continue
        elif h is not None and old["sha256"] != h:
            reason = "content"
        else:
            continue
        to_send.append((u, reason))
    return to_send, silent


def post(endpoint, payload):
    req = urllib.request.Request(
        endpoint, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--all", action="store_true", help="отправить все URL, не только изменённые")
    ap.add_argument("--dry-run", action="store_true", help="только показать список, без сети и записи состояния")
    args = ap.parse_args()

    key = json.loads(CONFIG.read_text(encoding="utf-8")).get("indexnow_key")
    if not key:
        print("В config.json нет indexnow_key")
        return 1
    sitemap = read_sitemap()
    state = normalize_state(json.loads(STATE.read_text(encoding="utf-8"))) if STATE.exists() else {}
    hashes = {u: page_hash(u) for u in sitemap}
    selected, silent = select_urls(sitemap, hashes, state, args.all)
    urls = [u for u, _ in selected]

    if silent and not args.dry_run:
        # запись хешей без отправки (миграция старого состояния)
        state.update(silent)
        save_state(state)
    if not urls:
        print("нечего отправлять")
        return 0
    print(f"URL к отправке: {len(urls)}")
    for u, reason in selected:
        print(f"  {u}  [{reason}]")
    if args.dry_run:
        return 0

    payload = {"host": "santehrazbor.ru", "key": key,
               "keyLocation": f"https://santehrazbor.ru/{key}.txt", "urlList": urls}
    ok = False
    failed = False
    for ep in ENDPOINTS:
        try:
            code = post(ep, payload)
        except (urllib.error.URLError, OSError) as e:
            print(f"{ep}: ошибка сети: {e}")
            failed = True
            continue
        print(f"{ep}: {code}")
        if code in (200, 202):
            ok = True
    if ok:
        state.update({u: {"lastmod": sitemap[u], "sha256": hashes[u]} for u in urls})
        save_state(state)
    if failed and ok:
        print("Предупреждение: часть endpoint'ов недоступна, но хотя бы один принял список")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
