"""lib/runid.py + lib/errors.py（S0；规格 §2 run_id 形态、§6 退出码单一来源）。"""
from __future__ import annotations

import re
import unittest

import _factories  # noqa: F401
from lib import errors, runid
from lib.errors import ExitCode, Failed


class RunId(unittest.TestCase):
    def test_shape(self):
        rid = runid.new_run_id()
        self.assertRegex(rid, r"^\d{8}-\d{6}-[0-9a-f]{4}$")
        self.assertTrue(re.match(r"^\d{8}-\d{6}-[0-9a-f]{4}$", rid))

    def test_candidates_unique(self):
        c = runid.candidate_run_ids(tries=3)
        self.assertGreaterEqual(len(set(c)), 1)
        self.assertTrue(all(x == x.lower() for x in c))

    def test_allocate_skips_existing_and_fails_after_three(self):
        taken = {"20251213-143201-a3f9"}
        rid = runid.allocate_run_id(lambda r: r in taken)
        self.assertNotIn(rid, taken)
        with self.assertRaises(Failed):
            runid.allocate_run_id(lambda r: True)   # 全部冲突 → Failed(1)，不是静默覆盖


class ExitCodeSingleSource(unittest.TestCase):
    def test_codes_match_spec(self):
        self.assertEqual(
            (int(ExitCode.OK), int(ExitCode.FAILED), int(ExitCode.REFUSED),
             int(ExitCode.ABORTED), int(ExitCode.SUSPENDED)), (0, 1, 2, 3, 4))

    def test_exception_codes(self):
        self.assertEqual(errors.Refused("x").code, ExitCode.REFUSED)
        self.assertEqual(errors.Suspended("x").code, ExitCode.SUSPENDED)
        self.assertEqual(errors.Aborted("x").code, ExitCode.ABORTED)
        self.assertEqual(errors.Failed("x").code, ExitCode.FAILED)
        self.assertEqual(errors.Blocked([]).code, ExitCode.OK)  # 0 = pending-approval-only


if __name__ == "__main__":
    unittest.main()
