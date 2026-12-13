"""lib/suspend.py 计次语义（S5 判据 4–5；规格 §8.4，技术方案 §11.1 suspend 组）。"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import clock, evidence, paths as paths_mod, pipeline, suspend
from lib.errors import Suspended

PACK = V.PACK


class _Ctx:
    def __init__(self, er, vid, head="h" * 40, run_id="20251213-100000-aa00", vault=None):
        self.er = Path(er)
        self.vid = vid
        self.head_before = head
        self.run_id = run_id
        self.started_at = clock.now_utc()
        self.vault = Path(vault) if vault else Path(er).parent
        self.record_paths: "list[str]" = []
        self.intent = None
        self.version_drift = False
        self.skill_version = "2.0.0"
        self.evidence_root_changed = False


class Streak(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-sus-"))
        self.er = self.tmp / "ER"
        self.vid = "c" * 12
        subprocess.run(["git", "init", "-q", str(self.er)], capture_output=True, check=True)
        (self.er / self.vid).mkdir(parents=True)
        subprocess.run(["git", "-C", str(self.er), "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(self.er), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "init"], capture_output=True, check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, rid, outcome, minutes_ago, status="finished", kind="apply", head=None):
        c = _Ctx(self.er, self.vid, head or ("a" * 40), rid)
        rec = evidence.new_record(c, kind, {"tools_pack": "/x"})
        if status == "finished":
            evidence.mark_finished(c, rec, outcome, 1 if outcome == "failed" else 0)
        p = evidence.write_record(c, rec)
        ts = clock.iso_utc(clock.now_utc() - timedelta(minutes=minutes_ago))
        rec["recorded_at"] = ts
        rec["started_at"] = ts
        evidence.jsonio.write_json(p, rec)
        return p

    def test_threshold_is_three(self):
        self.assertFalse(suspend.is_suspended(self.er, self.vid)[0])
        self.put("20251213-100000-aa00", "failed", 30)
        self.assertFalse(suspend.is_suspended(self.er, self.vid)[0])
        self.put("20251213-100100-aa01", "failed", 20)
        self.put("20251213-100200-aa02", "failed", 10)
        suspended, streak, _ = suspend.is_suspended(self.er, self.vid)
        self.assertTrue(suspended)
        self.assertEqual(streak, 3, "第 3 次失败后进入挂起（其后的运行才返 4）")

    def test_non_failed_breaks_streak(self):
        self.put("20251213-090000-bb00", "failed", 40)
        self.put("20251213-090100-bb01", "failed", 30)
        self.put("20251213-090200-bb02", "succeeded", 20)
        self.put("20251213-090300-bb03", "failed", 10)
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 1)

    def test_pending_approval_does_not_break_or_count(self):
        self.put("20251213-091000-pa00", "failed", 40)
        self.put("20251213-091100-pa01", "pending-approval-only", 30)
        self.put("20251213-091200-pa02", "failed", 20)
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 1)

    def test_upgrade_records_never_count(self):
        """判据 4：failed 的升级记录不计入挂起。"""
        for i in range(3):
            self.put(f"20251213-10030{i}-up0{i}", "failed", 40 - i * 10, kind="upgrade",
                     head="b" * 40)
        # 升级记录的真实文件名形态是 upgrade-<run_id>.json
        for p in sorted((self.er / self.vid).glob("*/*.json")):
            if not p.name.startswith("upgrade-"):
                p.rename(p.parent / f"upgrade-{p.name}")
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 0)
        self.assertFalse(suspend.is_suspended(self.er, self.vid)[0])

    def test_upgrade_impact_files_ignored(self):
        d = self.er / self.vid / ("d" * 40)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"upgrade-impact-{'e' * 64}.json").write_text('{"outcome": "failed"}',
                                                           encoding="utf-8")
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 0)

    def test_three_unfinished_do_not_suspend(self):
        """判据 5 / B6：三条 in_progress 记录不触发挂起，也不清零已有计数。"""
        self.put("20251213-100400-cr00", "failed", 30)
        self.put("20251213-100401-cr01", "failed", 20)
        for i in range(3):
            self.put(f"20251213-10050{i}-cr1{i}", None, 10 - i, status="in_progress")
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 2)
        self.assertFalse(suspend.is_suspended(self.er, self.vid)[0])

    def test_unparsable_timestamp_is_skipped(self):
        p = self.put("20251213-100600-ts00", "failed", 5)
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["recorded_at"] = "not-a-date"
        rec["started_at"] = "not-a-date"
        evidence.jsonio.write_json(p, rec)
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 0)


class GATEWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-sus2-"))
        self.er = self.tmp / "ER"
        self.vid = "f" * 12
        subprocess.run(["git", "init", "-q", str(self.er)], capture_output=True, check=True)
        subprocess.run(["git", "-C", str(self.er), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "init"], capture_output=True, check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_check_raises_suspended(self):
        for i in range(3):
            c = _Ctx(self.er, self.vid, run_id=f"20251213-11000{i}-gg0{i}")
            rec = evidence.new_record(c, "apply", {"tools_pack": "/x"})
            evidence.mark_finished(c, rec, "failed", 1)
            p = evidence.write_record(c, rec)
            ts = clock.iso_utc(clock.now_utc() - timedelta(minutes=30 - i))
            rec["recorded_at"] = ts
            evidence.jsonio.write_json(p, rec)

        ctx = _Ctx(self.er, self.vid)
        ctx.vault = self.tmp / "W"
        with self.assertRaises(Suspended) as cm:
            suspend.check(ctx)
        self.assertEqual(int(cm.exception.code), 4)

    def test_no_er_means_no_suspension_and_no_writes(self):
        missing = self.tmp / "nope"
        ctx = _Ctx(missing, self.vid)
        before = sorted(p.as_posix() for p in self.tmp.rglob("*"))
        suspend.check(ctx)                            # 不抛
        self.assertFalse(missing.exists(), "挂起判定绝不创建证据根")
        self.assertEqual(sorted(p.as_posix() for p in self.tmp.rglob("*")), before)


if __name__ == "__main__":
    unittest.main()
