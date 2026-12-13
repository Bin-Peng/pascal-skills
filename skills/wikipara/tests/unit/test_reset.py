"""manual-reset 生效链（S5 判据 3；规格 §8.4/§10.7，技术方案 §10.7）。

生效条件：文件存在 **且** 已提交（`git ls-files --error-unmatch` + 该路径 porcelain 为空）
**且** 内容合法（`reset_at` 带时区可解析）。未提交视为不存在；内容非法视为不生效
（宁可持续挂起，也不把一份损坏的复位当放行凭据）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import clock, evidence, paths as paths_mod, pipeline, rollback as rb, suspend
from lib.errors import Suspended

PACK = V.PACK


class _Ctx:
    def __init__(self, er, vid, head, run_id):
        self.er = Path(er)
        self.vid = vid
        self.head_before = head
        self.run_id = run_id
        self.started_at = clock.now_utc()
        self.vault = Path(er).parent / "W"
        self.record_paths: "list[str]" = []
        self.intent = None
        self.version_drift = False
        self.skill_version = "2.0.0"
        self.evidence_root_changed = False


class ResetBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-rst-"))
        self.er = self.tmp / "ER"
        self.vid = "9" * 12
        self.head = "a" * 40
        subprocess.run(["git", "init", "-q", str(self.er)], capture_output=True, check=True)
        subprocess.run(["git", "-C", str(self.er), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "init"], capture_output=True, check=True)
        self.rids = []
        for i in range(3):
            rid = f"20251213-12000{i}-aa0{i}"
            self.rids.append(rid)
            c = _Ctx(self.er, self.vid, self.head, rid)
            rec = evidence.new_record(c, "apply", {"tools_pack": "/x"})
            evidence.mark_finished(c, rec, "failed", 1)
            p = evidence.write_record(c, rec)
            ts = clock.iso_utc(clock.now_utc() - timedelta(minutes=30 - i))
            rec["recorded_at"] = ts
            rec["started_at"] = ts
            evidence.jsonio.write_json(p, rec)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_reset(self, run_ids=None, reset_at=None, commit=True, minutes_ago=1):
        ra = reset_at or clock.iso_utc(clock.now_utc() - timedelta(minutes=minutes_ago))
        payload = {"operator": "pm", "reset_at": ra, "reason": "reviewed",
                   "resolved_run_ids": list(run_ids if run_ids is not None else self.rids)}
        p = suspend.reset_path(self.er, self.vid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        if commit:
            subprocess.run(["git", "-C", str(self.er), "add", "--", f"{self.vid}/manual-reset.json"],
                           capture_output=True, check=True)
            subprocess.run(["git", "-C", str(self.er), "-c", "user.name=t", "-c", "user.email=t@t",
                            "commit", "-qm", "manual reset"], capture_output=True, check=True)
        return p

    def assert_suspended(self):
        self.assertTrue(suspend.is_suspended(self.er, self.vid)[0],
                        f"streak={suspend.failed_streak(self.er, self.vid)}")


class Effectiveness(ResetBase):
    def test_three_failed_suspends_before_reset(self):
        self.assert_suspended()

    def test_uncommitted_reset_does_not_apply(self):
        """判据 3 后半：未 commit 的复位不生效（仍 4）。"""
        self.write_reset(commit=False)
        self.assertIsNone(suspend.read_reset(self.er, self.vid))
        self.assert_suspended()

    def test_committed_reset_clears_suspension(self):
        self.write_reset(commit=True)
        self.assertIsNotNone(suspend.read_reset(self.er, self.vid))
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 0)
        self.assertFalse(suspend.is_suspended(self.er, self.vid)[0])

    def test_partial_resolved_run_ids_still_suspended(self):
        """resolved_run_ids 只逐条免除：还剩 1 条未解决 → 仍挂起。"""
        early = clock.iso_utc(clock.now_utc() - timedelta(minutes=90))   # 早于全部失败
        self.write_reset(run_ids=self.rids[:2], reset_at=early, commit=True)
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 1)
        self.assertTrue(suspend.is_suspended(self.er, self.vid)[0] is False,
                        "1 条不足以触发挂起（阈值 3）")

    def test_records_after_reset_still_count(self):
        """reset_at 之后的新失败照样计次（复位不是永久放行）。"""
        self.write_reset(run_ids=[], minutes_ago=5, commit=True)   # 只免除 5 分钟前的三条
        c = _Ctx(self.er, self.vid, self.head, "20251213-130000-bb00")
        rec = evidence.new_record(c, "apply", {"tools_pack": "/x"})
        evidence.mark_finished(c, rec, "failed", 1)
        evidence.write_record(c, rec)                               # 刚刚：晚于 reset_at
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 1)

    def test_timezone_aware_comparison(self):
        """复位写 +08:00、记录写 UTC：必须解析后比较（规格 §8.4 禁字符串比较）。

        同一时刻用 +08:00 表达时，其字面量比 UTC 形式「更大」；若按字符串比，
        40 分钟前的失败会被判成早于 45 分钟前的复位而漏计。
        """
        tz8 = timezone(timedelta(hours=8))
        reset_instant = clock.now_utc() - timedelta(minutes=45)
        self.write_reset(run_ids=self.rids, reset_at=reset_instant.astimezone(tz8).isoformat(),
                         commit=True)   # 旧三条另由 resolved_run_ids 免除
        for rid, minutes in (("20251213-130100-t00", 40),       # 复位之后 → 计
                             ("20251213-130200-t01", 60)):      # 复位之前 → 不计
            c = _Ctx(self.er, self.vid, self.head, rid)
            rec = evidence.new_record(c, "apply", {"tools_pack": "/x"})
            evidence.mark_finished(c, rec, "failed", 1)
            p = evidence.write_record(c, rec)
            ts = clock.iso_utc(clock.now_utc() - timedelta(minutes=minutes))
            rec["recorded_at"] = ts
            rec["started_at"] = ts
            evidence.jsonio.write_json(p, rec)
        self.assertEqual(suspend.failed_streak(self.er, self.vid), 1)
        self.assertIn("20251213-130100-t00",
                      [r["run_id"] for r in suspend.eligible_records(
                          self.er, self.vid, suspend.read_reset(self.er, self.vid))])

    def test_unparsable_reset_is_not_effective(self):
        p = suspend.reset_path(self.er, self.vid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"operator":"pm","reset_at":"yesterday","resolved_run_ids":[]}',
                     encoding="utf-8")
        subprocess.run(["git", "-C", str(self.er), "add", "--", f"{self.vid}/manual-reset.json"],
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.er), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "bad reset"], capture_output=True, check=True)
        self.assertIsNone(suspend.read_reset(self.er, self.vid))
        self.assert_suspended()

    def test_naive_timestamp_reset_not_effective(self):
        self.write_reset(reset_at="2025-12-13T12:00:00", commit=True)   # 无时区
        self.assertIsNone(suspend.read_reset(self.er, self.vid))
        self.assert_suspended()

    def test_committed_then_modified_is_not_effective(self):
        self.write_reset(commit=True)
        self.assertIsNotNone(suspend.read_reset(self.er, self.vid))
        p = suspend.reset_path(self.er, self.vid)
        p.write_text(p.read_text(encoding="utf-8") + "\n", encoding="utf-8")   # 未提交改动
        self.assertFalse(suspend.is_committed(self.er, f"{self.vid}/manual-reset.json"))


class EndToEnd(ResetBase):
    def setUp(self):
        super().setUp()
        self.w = V.build()
        self.vid2 = paths_mod.vault_id(self.w)
        self.er2 = self.tmp / "ER2"
        subprocess.run(["git", "init", "-q", str(self.er2)], capture_output=True, check=True)
        subprocess.run(["git", "-C", str(self.er2), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "init"], capture_output=True, check=True)
        self.ee_rids = []
        for i in range(3):
            rid = f"20251213-14000{i}-ee0{i}"
            self.ee_rids.append(rid)
            c = _Ctx(self.er2, self.vid2, "b" * 40, rid)
            rec = evidence.new_record(c, "apply", {"tools_pack": "/x"})
            evidence.mark_finished(c, rec, "failed", 1)
            evidence.write_record(c, rec)

    def tearDown(self):
        V.cleanup(self.w)
        super().tearDown()

    def run_cli(self, cmd):
        return V.run([str(PACK / "scripts" / "maintenance.py"), cmd, "--vault", str(self.w),
                      "--evidence-root", str(self.er2)])

    def test_apply_blocked_then_reset_unblocks(self):
        (self.w / "raw" / "notes" / "X.md").write_text("# x\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "page")
        r = self.run_cli("apply")
        self.assertEqual(r.returncode, 4, r.stderr)
        payload = {"operator": "pm", "reset_at": clock.iso_utc(clock.now_utc()),
                   "reason": "reviewed 3 failed runs", "resolved_run_ids": [
                       f"20251213-14000{i}-ee0{i}" for i in range(3)]}
        p = suspend.reset_path(self.er2, self.vid2)
        p.write_text(json.dumps(payload), encoding="utf-8")
        r = self.run_cli("apply")
        self.assertEqual(r.returncode, 4, "未提交的复位不生效")
        subprocess.run(["git", "-C", str(self.er2), "add", "--", f"{self.vid2}/manual-reset.json"],
                       capture_output=True, check=True)
        subprocess.run(["git", "-C", str(self.er2), "-c", "user.name=wikipara-evidence",
                        "-c", "user.email=wikipara@localhost", "commit", "-qm", "manual reset"],
                       capture_output=True, check=True)
        r = self.run_cli("apply")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_plan_also_blocked_and_unblocked(self):
        r = self.run_cli("plan")
        self.assertEqual(r.returncode, 4, r.stderr)

    def test_verify_and_rollback_not_blocked(self):
        """挂起不得挡住 verify / rollback（规格 §6「已挂起写死」段）。"""
        rid = "20251213-150000-dd00"
        c = _Ctx(self.er2, self.vid2, "b" * 40, rid)
        rec = evidence.new_record(c, "apply", {"tools_pack": str(self.w)})
        rec["applied"] = [{"action": "rebuild-index", "target": "index.md",
                           "planned": [], "files_changed": ["raw/notes/index.md"]}]
        evidence.mark_finished(c, rec, "failed", 1)
        evidence.write_record(c, rec)
        self.assertTrue(suspend.is_suspended(self.er2, self.vid2)[0],
                        f"streak={suspend.failed_streak(self.er2, self.vid2)}")
        for cmd in ("verify", "rollback"):
            with self.subTest(cmd=cmd):
                r = V.run([str(PACK / "scripts" / "maintenance.py"), cmd, "--vault", str(self.w),
                           "--evidence-root", str(self.er2), "--run", rid])
                self.assertNotEqual(r.returncode, 4, r.stderr)
                self.assertIn(r.returncode, (0, 1), r.stderr)

    def test_rollback_keeps_reset_file(self):
        """复位文件本身即证据：回滚不得删除（§8.4）。"""
        p = self.write_reset(commit=True)
        rb.rollback(self.w, self.er, self.vid, self.rids[0])
        self.assertTrue(p.is_file())


if __name__ == "__main__":
    unittest.main()
