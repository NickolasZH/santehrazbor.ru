"""Тест ранней остановки при капче подряд (без сети)."""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_products as cp  # noqa: E402

class _Out(io.StringIO):
    def reconfigure(self, **kw):
        pass


AFF = {f"p{i}": {"url": f"https://market.yandex.ru/product--x/{i}"} for i in range(1, 8)}


def run(statuses, labels=None):
    calls = []
    it = iter(statuses)

    def fake(url):
        calls.append(url)
        return {"status": next(it)}

    with mock.patch.object(cp, "check_card", fake), redirect_stdout(io.StringIO()):
        res = cp.run_checks(labels or list(AFF), AFF, True)
    return res, calls


class CaptchaStopTest(unittest.TestCase):
    def test_three_in_a_row_stops(self):
        (entries, aborted), calls = run(["captcha"] * 3 + ["ok"] * 4)
        self.assertTrue(aborted)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(entries), 3)

    def test_non_captcha_resets(self):
        (entries, aborted), calls = run(["captcha", "captcha", "ok", "captcha", "captcha", "ok", "ok"])
        self.assertFalse(aborted)
        self.assertEqual(len(calls), 7)

    def test_main_returns_4_and_applies_nothing(self):
        with mock.patch.object(cp, "run_checks", return_value=([], True)), \
                mock.patch.object(cp, "apply_changes", create=True) as ap, \
                mock.patch.object(sys, "argv", ["check_products.py", "--apply", "--no-links"]), \
                mock.patch.object(cp, "chrome_start"), \
                redirect_stdout(_Out()) as out:
            rc = cp.main()
        self.assertEqual(rc, 4)
        self.assertIn("STOP: капча 3 карточки подряд", out.getvalue())
        ap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
