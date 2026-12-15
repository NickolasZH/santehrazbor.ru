"""Тесты режима --via api check_products (без сети)."""
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_products as cp  # noqa: E402

SECRET = "SECRET-TOKEN-VALUE-123"
OK = {"status": "OK", "title": "Смеситель", "osku": 451, "fixedPromise": "1624",
      "promise": "1457", "price": 9675, "stockAmount": 1}


class ParseApi(unittest.TestCase):
    def test_ok(self):
        card, ref = cp.parse_api(200, dict(OK))
        self.assertEqual((card["status"], card["price"], card["available"]), ("ok", 9675, True))
        self.assertEqual((card["reward"], card["reward_fixed"], card["title"]), (1457, 1624, "Смеситель"))
        self.assertEqual((card["rating"], card["reviews"], card["bought"]), (None, None, None))
        self.assertTrue(ref["ok"])
        self.assertIn("osku 451", ref["detail"])

    def test_price_string_and_no_stock(self):
        card, _ = cp.parse_api(200, dict(OK, price="9675", stockAmount=0))
        self.assertEqual(card["price"], 9675)
        self.assertIs(card["available"], False)

    def test_error_status_marks_link_broken(self):
        card, ref = cp.parse_api(200, {"status": "ERROR"})
        self.assertEqual(card["status"], "error")
        self.assertIs(ref["ok"], False)

    def test_transport_error_neutral(self):
        card, ref = cp.parse_api(500, None)
        self.assertEqual(card["status"], "error")
        self.assertIsNone(ref["ok"])

    def test_api_link(self):
        self.assertEqual(cp.api_link({"aff_url": "https://market.yandex.ru/cc/X?erid=1"}),
                         "https://market.yandex.ru/cc/X")
        self.assertEqual(cp.api_link({"ref_link_no_erid": "R", "aff_url": "A?e=1"}), "A")
        self.assertEqual(cp.api_link({"ref_link_no_erid": "R"}), "R")
        self.assertIsNone(cp.api_link({}))

    def test_no_offers(self):
        card, ref = cp.parse_api(200, dict(OK, price=None, stockAmount=None, promise=None))
        self.assertEqual(card["status"], "ok")
        self.assertIs(card["available"], False)
        self.assertIsNone(card["price"])
        self.assertIn("нет предложений", card["error"])
        self.assertTrue(ref["ok"])

    def test_no_reward_with_offers_is_not_no_offers(self):
        card, _ = cp.parse_api(200, dict(OK, promise=None))
        self.assertIs(card["available"], True)
        self.assertFalse(card.get("no_offers"))


class Retry(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(cp, "_api_pause", lambda: None),
                  mock.patch.object(cp.time, "sleep", lambda *_: None)):
            p.start()
            self.addCleanup(p.stop)

    def test_429_then_200(self):
        with mock.patch.object(cp, "_api_get", side_effect=[(429, None), (200, dict(OK))]) as g:
            code, data = cp.api_request("L", "t")
        self.assertEqual((code, data["price"], g.call_count), (200, 9675, 2))

    def test_gives_up_after_retries(self):
        with mock.patch.object(cp, "_api_get", return_value=(429, None)) as g:
            code, _ = cp.api_request("L", "t")
        self.assertEqual((code, g.call_count), (429, cp.API_LIMIT_RETRIES + 1))

    def test_token_not_in_error(self):
        a = {"ref_link_no_erid": "https://market.yandex.ru/cc/X"}
        with mock.patch.object(cp, "api_token", return_value=SECRET), \
                mock.patch.object(cp, "_api_get", side_effect=RuntimeError(f"boom {SECRET}")):
            card, ref = cp.check_api(a)
        self.assertNotIn(SECRET, json.dumps([card, ref], ensure_ascii=False))
        self.assertEqual(card["status"], "error")
        with mock.patch.object(cp, "api_token", return_value=SECRET), \
                mock.patch.object(cp, "_api_get", return_value=(429, None)):
            card, ref = cp.check_api(a)
        self.assertNotIn(SECRET, json.dumps([card, ref], ensure_ascii=False))


class DecideNoneFields(unittest.TestCase):
    def test_none_rating_keeps_front_matter(self):
        card, ref = cp.parse_api(200, dict(OK))
        entry = {"label": "x", "card": card, "ref": ref, "aff": None}
        fm = {"price": 9700, "rating": 4.8, "reviews": 120, "bought": 50}
        auto, dec, _inf, rm = cp.decide(entry, fm, {})
        self.assertEqual(auto, {})
        self.assertEqual(dec, [])
        self.assertFalse(rm)

    def test_no_offers_unavailable_then_remove(self):
        card, ref = cp.parse_api(200, dict(OK, price=None, stockAmount=None, promise=None))
        entry = {"label": "x", "card": card, "ref": ref, "aff": None}
        fm = {"price": 9700, "rating": 4.8, "reviews": 120}
        auto, dec, _i, rm = cp.decide(entry, fm, {})
        self.assertEqual(auto, {"status": "unavailable"})
        self.assertEqual(dec, ["нет в продаже"])
        self.assertFalse(rm)
        auto, dec, _i, rm = cp.decide(entry, dict(fm, status="unavailable"), {"x": {"card": card}})
        self.assertTrue(rm)
        self.assertFalse(any("цену" in d for d in dec))

    def test_price_change_only_price(self):
        card, ref = cp.parse_api(200, dict(OK, price=12000))
        entry = {"label": "x", "card": card, "ref": ref, "aff": None}
        auto, dec, _i, _r = cp.decide(entry, {"price": 9700, "rating": 4.8, "reviews": 120}, {})
        self.assertEqual(list(auto), ["price"])

    def test_other_modes_still_note_missing_rating(self):
        card, ref = cp.parse_api(200, dict(OK))
        card.pop("api")
        entry = {"label": "x", "card": card, "ref": ref, "aff": None}
        _a, dec, _i, _r = cp.decide(entry, {"price": 9700, "rating": 4.8, "reviews": 120}, {})
        self.assertTrue(any("нет оценок" in d for d in dec))


if __name__ == "__main__":
    unittest.main()
