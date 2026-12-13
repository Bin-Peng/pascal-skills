"""lib/clock.py（S0；§10.3 时区红线：禁字符串比较、无时区即拒）。"""
from __future__ import annotations

import unittest
from datetime import timezone

import _factories  # noqa: F401
from lib import clock
from lib.errors import Refused


class ParseIso(unittest.TestCase):
    def test_offset_and_z_and_equality(self):
        a = clock.parse_iso("2025-12-13T10:00:00+08:00")
        b = clock.parse_iso("2025-12-13T02:00:00Z")
        self.assertEqual(a, b)                       # 同一时刻：解析后比较，不受字面差影响
        self.assertEqual(a.astimezone(timezone.utc).hour, 2)

    def test_naive_rejected(self):
        with self.assertRaises(Refused):
            clock.parse_iso("2025-12-13T10:00:00")

    def test_garbage_rejected(self):
        for raw in ["", None, "yesterday", "2025-13-45T99:99:99+08:00"]:
            with self.subTest(raw=raw):
                with self.assertRaises(Refused):
                    clock.parse_iso(raw)

    def test_is_iso_predicate(self):
        self.assertTrue(clock.is_iso_datetime("2025-12-13T02:00:00+00:00"))
        self.assertFalse(clock.is_iso_datetime("2025-12-13T02:00:00"))
        self.assertFalse(clock.is_iso_datetime(12345))


if __name__ == "__main__":
    unittest.main()
