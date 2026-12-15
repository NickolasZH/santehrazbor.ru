"""Тесты chrome-транспорта check_products (без сети). Запуск: python -m unittest / pytest."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_products as cp  # noqa: E402


class FakeIO:
    """Подменяет Popen-помощника: ловит запросы, отдаёт заготовленные ответы."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.stdin = self
        self.stdout = self

    def write(self, s):
        self.sent.append(json.loads(s))

    def flush(self):
        pass

    def readline(self):
        return json.dumps(self.replies.pop(0)) + "\n"


def reply(final, status=200, html="<html>", captcha=False, error=None):
    return {"status": status, "final_url": final, "html": html, "captcha": captcha, "error": error}


class ChromeTransport(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(cp, "VIA", ["chrome"]),
                  mock.patch.object(cp, "_polite_pause", lambda: None),
                  mock.patch.object(cp.time, "sleep", lambda *_: None)):
            p.start()
            self.addCleanup(p.stop)

    def install(self, replies):
        fake = FakeIO(replies)
        p = mock.patch.object(cp, "_helper", [fake])
        p.start()
        self.addCleanup(p.stop)
        return fake

    def test_http_get_dispatch(self):
        fake = self.install([reply("https://m/card/x/1", html="hi")])
        self.assertEqual(cp.http_get("https://m/card/x/1"), (200, "https://m/card/x/1", "hi", None))
        self.assertEqual(fake.sent, [{"url": "https://m/card/x/1"}])

    def test_captcha(self):
        self.install([reply("https://m/showcaptcha", captcha=True)])
        with self.assertRaises(cp.CaptchaError):
            cp.http_get("https://m/card/x/1")

    def test_error(self):
        self.install([reply(None, status=None, error="TimeoutError")])
        with self.assertRaises(RuntimeError):
            cp.http_get("https://m/card/x/1")

    def test_ref_link_ok_and_mismatch(self):
        self.install([reply("https://m/card/name/123?x=1")])
        self.assertEqual(cp.check_ref_link("https://ref", "123"), (True, "-> id 123"))
        self.install([reply("https://m/card/name/999")])
        self.assertIs(cp.check_ref_link("https://ref", "123")[0], False)

    def test_ref_link_not_card(self):
        self.install([reply("https://m/search")])
        ok, det = cp.check_ref_link("https://ref", "123")
        self.assertIs(ok, False)
        self.assertIn("не карточка", det)

    def test_ref_link_captcha_gives_none(self):
        self.install([reply("x", captcha=True)] * (cp.CAPTCHA_RETRIES + 1))
        self.assertIsNone(cp.check_ref_link("https://ref", "123")[0])


if __name__ == "__main__":
    unittest.main()
