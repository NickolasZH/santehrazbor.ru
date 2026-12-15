"""Тесты make_erid_api (без сети: HTTP подменён)."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_erid_api as m  # noqa: E402

SECRET = "SECRET-TOKEN-123"
CARD = "https://market.yandex.ru/card/x/103198214868"


class FakeResp:
    def __init__(self, obj, status=200):
        self.status = status
        self._b = json.dumps(obj).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class T(unittest.TestCase):
    def test_marking_body(self):
        b = m.marking_body(CARD, "Model X")
        self.assertNotIn("is_social", b)
        self.assertNotIn("is_native", b)
        self.assertEqual((b["service"], b["type"], b["okveds"], b["urls"]), ("market", "cpa", ["62.01"], [CARD]))
        self.assertEqual(b["text_data"], ["Model X — Смотреть цену на Маркете →"])

    def test_register_creative(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResp({"data": {"token": "ERID1"}, "result": "ok"})) as u:
            self.assertEqual(m.register_creative(m.marking_body(CARD, "M"), SECRET), "ERID1")
        req = u.call_args[0][0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, m.MARKING_URL)

    def test_register_error(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResp({"result": "error"}, 200)):
            with self.assertRaises(RuntimeError) as c:
                m.register_creative({}, SECRET)
        self.assertNotIn(SECRET, str(c.exception))

    def test_create_link(self):
        resp = {"status": "OK", "link": {"shortUrl": "https://market.yandex.ru/cc/AbC?erid=E1"}}
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(resp)) as u:
            self.assertEqual(m.create_link(m.link_params(CARD, "v", "E1"), SECRET), "https://market.yandex.ru/cc/AbC?erid=E1")
        url = u.call_args[0][0].full_url
        self.assertIn("erid=E1", url)
        self.assertIn("clid=15457815", url)

    def test_build_result(self):
        r = m.build_result("l", "https://market.yandex.ru/cc/AbC?erid=E1", "E1", 100)
        self.assertEqual(r["aff_url"], "https://market.yandex.ru/cc/AbC?erid=E1")
        self.assertEqual(r["ref_link_no_erid"], "https://market.yandex.ru/cc/AbC")
        self.assertEqual(r["ad_label"], "Реклама. ООО «Яндекс Маркет», ИНН 9704254424, erid: E1")
        r2 = m.build_result("l", "https://market.yandex.ru/cc/AbC", "E1", None)
        self.assertEqual(r2["aff_url"], "https://market.yandex.ru/cc/AbC?erid=E1")

    def test_write_temp(self):
        orig = {"a": {"url": "https://u", "erid": "old"}, "b": {"url": "https://b"}}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "affiliate.json"
            p.write_text(json.dumps(orig, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            r = m.build_result("a", "https://market.yandex.ru/cc/AbC?erid=E1", "E1", 2029)
            m.write_affiliate(r, p, today=date(2026, 12, 15))
            txt = p.read_text(encoding="utf-8")
            data = json.loads(txt)
            self.assertEqual(data["a"]["url"], "https://u")
            self.assertEqual(data["a"]["erid"], "E1")
            self.assertEqual(data["a"]["reward_rub_2026_12_15"], 2029)
            self.assertEqual(data["b"], orig["b"])
            self.assertIn("«Яндекс Маркет»", txt)
            self.assertTrue(txt.endswith("}\n"))
            with self.assertRaises(KeyError):
                m.write_affiliate(dict(r, label="zzz"), p)

    def test_dry_run_no_network_no_token(self):
        buf = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("сеть")), \
                mock.patch.object(m.cp, "api_token", side_effect=AssertionError("токен")), redirect_stdout(buf):
            self.assertEqual(m.main(["lbl", CARD, "Model X"]), 0)
        out = buf.getvalue()
        self.assertIn("POST", out)
        self.assertIn(m.MASK, out)
        self.assertNotIn("is_social", out)

    def test_main_register_flow(self):
        calls = [FakeResp({"data": {"token": "E9"}}),
                 FakeResp({"status": "OK", "link": {"shortUrl": "https://market.yandex.ru/cc/Zz?erid=E9"}})]
        buf = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=calls), \
                mock.patch.object(m.cp, "api_token", return_value=SECRET), \
                mock.patch.object(m.cp, "api_request", return_value=(200, {"status": "OK", "promise": "1500"})), \
                redirect_stdout(buf):
            self.assertEqual(m.main(["lbl", CARD, "M", "--register"]), 0)
        res = json.loads(buf.getvalue())
        self.assertEqual((res["erid"], res["reward_rub"], res["ref_link_no_erid"]),
                         ("E9", 1500, "https://market.yandex.ru/cc/Zz"))
        self.assertNotIn(SECRET, buf.getvalue())

    def test_register_fallback_get_marking(self):
        body = m.marking_body(CARD, "M")
        d = body["description"]
        page1 = {"data": {"next": "https://api.content.market.yandex.ru/v3/affiliate/marking/?page=2", "results": [
            {"token": "OLD", "description": "other", "dt_created": "2026-12-01", "is_archived": False}]}, "result": "ok"}
        page2 = {"data": {"next": None, "results": [
            {"token": "ARCH", "description": d, "dt_created": "2026-12-16", "is_archived": True},
            {"token": "A", "description": d, "dt_created": "2026-12-10", "is_archived": False},
            {"token": "NEW", "description": d, "dt_created": "2026-12-15", "is_archived": False}]}, "result": "ok"}
        calls = [FakeResp({"data": {"x": 1}, "result": "ok"}, 201), FakeResp(page1), FakeResp(page2)]
        err = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=calls) as u, mock.patch("sys.stderr", err):
            self.assertEqual(m.register_creative(body, SECRET), "NEW")
        self.assertEqual([c[0][0].get_method() for c in u.call_args_list], ["POST", "GET", "GET"])
        self.assertIn('"x": 1', err.getvalue())
        self.assertNotIn(SECRET, err.getvalue())

    def test_register_fallback_not_found(self):
        calls = [FakeResp({"data": {}, "result": "ok"}, 201),
                 FakeResp({"data": {"next": None, "results": []}, "result": "ok"})]
        with mock.patch("urllib.request.urlopen", side_effect=calls), mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(RuntimeError) as c:
                m.register_creative(m.marking_body(CARD, "M"), SECRET)
        self.assertIn("НЕ регистрировать", str(c.exception))

    def test_extract_erid_shapes(self):
        for data in ({"data": {"erid": "E"}}, {"token": "E"}, {"erid": "E"}, {"data": [{"token": "E"}]}):
            self.assertEqual(m._extract_erid(data), "E")

    def test_main_erid_no_post(self):
        calls = [FakeResp({"status": "OK", "link": {"shortUrl": "https://market.yandex.ru/cc/Zz?erid=EX"}})]
        buf = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=calls) as u, \
                mock.patch.object(m.cp, "api_token", return_value=SECRET), \
                mock.patch.object(m.cp, "api_request", return_value=(200, {"status": "OK", "promise": "1500"})), \
                redirect_stdout(buf):
            self.assertEqual(m.main(["lbl", CARD, "M", "--erid", "EX"]), 0)
        self.assertEqual(u.call_count, 1)
        self.assertEqual(u.call_args[0][0].get_method(), "GET")
        self.assertEqual(json.loads(buf.getvalue())["erid"], "EX")

    def _aff(self, data):
        d = tempfile.mkdtemp()
        p = Path(d) / "affiliate.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def test_write_missing_label_no_network(self):
        p = self._aff({"other": {}})
        with mock.patch.object(m, "AFFILIATE_JSON", p), \
                mock.patch("urllib.request.urlopen") as u, \
                mock.patch.object(m.cp, "api_token", return_value=SECRET), \
                redirect_stdout(io.StringIO()):
            rc = m.main(["lbl", CARD, "M", "--register", "--write"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(u.call_count, 0)

    def test_write_failure_still_prints_result(self):
        p = self._aff({"lbl": {}})
        calls = [FakeResp({"status": "OK", "link": {"shortUrl": "https://market.yandex.ru/cc/Zz?erid=EX"}})]
        buf = io.StringIO()
        with mock.patch.object(m, "AFFILIATE_JSON", p), \
                mock.patch("urllib.request.urlopen", side_effect=calls), \
                mock.patch.object(m, "write_affiliate", side_effect=OSError("disk")), \
                mock.patch.object(m.cp, "api_token", return_value=SECRET), \
                mock.patch.object(m.cp, "api_request", return_value=(200, {"status": "OK", "promise": "1500"})), \
                redirect_stdout(buf):
            rc = m.main(["lbl", CARD, "M", "--erid", "EX", "--write"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["erid"], "EX")


if __name__ == "__main__":
    unittest.main()
