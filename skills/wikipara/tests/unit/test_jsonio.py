"""lib/jsonio.py（S0；§5.1 原子写 + §15.4 规范化序列化）。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401
from lib import jsonio


class AtomicWrite(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="wp-jsonio-"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_creates_and_replaces_same_path(self):
        p = self.d / "sub" / "r.json"
        jsonio.write_json(p, {"a": 1})
        jsonio.write_json(p, {"a": 2})
        self.assertEqual(jsonio.read_json(p), {"a": 2})
        # 「恰好一份记录」：同路径多次替换后目录里只有这一份文件，无 tmp 残留
        self.assertEqual([f.name for f in p.parent.iterdir()], ["r.json"])

    def test_create_exclusive(self):
        p = self.d / "x.json"
        self.assertTrue(jsonio.create_exclusive(p, "{}"))
        self.assertFalse(jsonio.create_exclusive(p, "{}"))
        self.assertEqual(p.read_text(), "{}")

    def test_append_once_block(self):
        p = self.d / "log.md"
        jsonio.append_once(p, "line1\nline2")
        jsonio.append_once(p, "line3")
        self.assertEqual(p.read_text(), "line1\nline2\nline3\n")


class CanonicalBytes(unittest.TestCase):
    def test_sorted_compact_no_trailing_newline(self):
        b1 = jsonio.dumps_canonical({"b": 1, "a": {"d": [1, {"z": 1, "y": 2}]}})
        b2 = jsonio.dumps_canonical({"a": {"d": [1, {"y": 2, "z": 1}]}, "b": 1})
        self.assertEqual(b1, b2)
        self.assertFalse(b1.endswith(b"\n"))
        self.assertNotIn(b", ", b1)


if __name__ == "__main__":
    unittest.main()
