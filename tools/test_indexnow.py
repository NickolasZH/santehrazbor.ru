import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import indexnow

U1 = "https://santehrazbor.ru/a/"
U0 = "https://santehrazbor.ru/"


class IndexNowTest(unittest.TestCase):
    def test_old_format_read(self):
        st = indexnow.normalize_state({U1: "2026-11-30"})
        self.assertEqual(st[U1], {"lastmod": "2026-11-30", "sha256": None})

    def test_content_change(self):
        st = {U1: {"lastmod": "d", "sha256": "old"}}
        sel, silent = indexnow.select_urls({U1: "d"}, {U1: "new"}, st)
        self.assertEqual(sel, [(U1, "content")])

    def test_same(self):
        st = {U1: {"lastmod": "d", "sha256": "h"}}
        self.assertEqual(indexnow.select_urls({U1: "d"}, {U1: "h"}, st), ([], {}))

    def test_lastmod_and_new(self):
        st = {U1: {"lastmod": "d1", "sha256": "h"}}
        sel, _ = indexnow.select_urls({U1: "d2", U0: "d"}, {U1: "h", U0: "x"}, st)
        self.assertEqual(sel, [(U1, "lastmod"), (U0, "new")])

    def test_no_file_only_lastmod(self):
        st = {U1: {"lastmod": "d", "sha256": "h"}}
        self.assertEqual(indexnow.select_urls({U1: "d"}, {U1: None}, st), ([], {}))

    def test_old_record_no_hash(self):
        st = indexnow.normalize_state({U1: "d"})
        sel, silent = indexnow.select_urls({U1: "d"}, {U1: "h"}, st)
        self.assertEqual(sel, [])
        self.assertEqual(silent, {U1: {"lastmod": "d", "sha256": "h"}})

    def test_page_hash_paths(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "a").mkdir()
            (d / "a" / "index.html").write_bytes(b"x")
            (d / "index.html").write_bytes(b"y")
            self.assertEqual(indexnow.page_hash(U1, d), hashlib.sha256(b"x").hexdigest())
            self.assertEqual(indexnow.page_hash(U0, d), hashlib.sha256(b"y").hexdigest())
            self.assertIsNone(indexnow.page_hash("https://santehrazbor.ru/zz/", d))

    def test_main_migrates_and_sends_changed(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "docs" / "a").mkdir(parents=True)
            (d / "docs" / "a" / "index.html").write_bytes(b"x")
            (d / "docs" / "sitemap.xml").write_text(
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>%s</loc>'
                '<lastmod>d</lastmod></url></urlset>' % U1, encoding="utf-8")
            (d / "config.json").write_text('{"indexnow_key": "k"}', encoding="utf-8")
            (d / "data").mkdir()
            state = d / "data" / "indexnow_last.json"
            state.write_text(json.dumps({U1: "d"}), encoding="utf-8")
            with mock.patch.object(indexnow, "SITEMAP", d / "docs" / "sitemap.xml"), \
                    mock.patch.object(indexnow, "CONFIG", d / "config.json"), \
                    mock.patch.object(indexnow, "STATE", state), \
                    mock.patch.object(indexnow, "post", return_value=200) as p, \
                    mock.patch("sys.argv", ["indexnow"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(indexnow.main(), 0)
                p.assert_not_called()
                saved = json.loads(state.read_text(encoding="utf-8"))
                self.assertEqual(saved[U1]["sha256"], hashlib.sha256(b"x").hexdigest())
                (d / "docs" / "a" / "index.html").write_bytes(b"changed")
                self.assertEqual(indexnow.main(), 0)
                self.assertEqual(p.call_count, 2)
                saved = json.loads(state.read_text(encoding="utf-8"))
                self.assertEqual(saved[U1]["sha256"], hashlib.sha256(b"changed").hexdigest())


if __name__ == "__main__":
    unittest.main()
