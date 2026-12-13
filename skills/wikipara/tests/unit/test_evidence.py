"""lib/evidence.py（S3；技术方案 §5.1–§5.3 / 规格 §7）。

钉住：B2（ER 已存在非 git → 2、绝不 init）、恰好一份记录（同路径原子替换）、
恰好一条日志（块内 `- Evidence:` 恰 1 条）、O7/R15（只 add 本次写过的路径，
绝不 `git add -A`）、固定提交身份不依赖全局 git config、O2 守卫、B6 未终结判定。
"""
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
from lib import clock, evidence, jsonio, paths as paths_mod
from lib.errors import Failed, Refused


class _Ctx:
    """最小 ctx（evidence 只读这些字段）。"""

    def __init__(self, er: Path, vid: str, head: str = "abc123", run_id: str = None):
        self.er = er
        self.vid = vid
        self.head_before = head
        self.run_id = run_id or "20251213-143201-a3f9"
        self.vault = Path("/tmp/whatever")
        self.started_at = clock.now_utc()
        self.record_paths: "list[str]" = []
        self.intent = None
        self.version_drift = False
        self.skill_version = "2.0.0"
        self.evidence_root_changed = False


class EvidenceRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-ev-"))
        self.er = self.tmp / "ER"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ensure_root_creates_and_commits(self):
        ctx = _Ctx(self.er, "vid1")
        evidence.ensure_root(ctx)
        self.assertTrue((self.er / ".git").is_dir())
        log = subprocess.run(["git", "-C", str(self.er), "log", "--oneline"],
                             capture_output=True, text=True).stdout.strip().splitlines()
        self.assertEqual(len(log), 1, "初始空提交恰好一条")

    def test_existing_non_git_is_refused_and_never_inited(self):
        """B2：已存在但不是 git 仓库 → Refused(2)，绝不 git init。"""
        self.er.mkdir()
        with self.assertRaises(Refused):
            evidence.check_existing_root(self.er)
        self.assertFalse((self.er / ".git").exists())

    def test_existing_file_path_is_refused(self):
        self.er.write_text("not a dir")
        with self.assertRaises(Refused):
            evidence.check_existing_root(self.er)

    def test_ensure_root_defensive_on_existing_non_git(self):
        self.er.mkdir()
        with self.assertRaises(Refused):
            evidence.ensure_root(_Ctx(self.er, "vid1"))
        self.assertFalse((self.er / ".git").exists())

    def test_untouched_when_refused(self):
        other = self.tmp / "ER2"
        other.mkdir()
        before = sorted(p.as_posix() for p in other.rglob("*"))
        with self.assertRaises(Refused):
            evidence.check_existing_root(other)
        self.assertEqual(sorted(p.as_posix() for p in other.rglob("*")), before)


class Records(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-ev-"))
        self.er = self.tmp / "ER"
        self.vid = paths_mod.vault_id(self.tmp / "W")
        self.ctx = _Ctx(self.er, self.vid)
        evidence.ensure_root(self.ctx)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exactly_one_record_file_after_rewrites(self):
        rec = evidence.new_record(self.ctx, "apply", {"tools_pack": "/x"})
        p1 = evidence.write_record(self.ctx, rec)
        evidence.write_record(self.ctx, rec)
        evidence.mark_finished(self.ctx, rec, "succeeded", 0)
        p2 = evidence.write_record(self.ctx, rec)
        self.assertEqual(p1, p2)
        siblings = list(p1.parent.iterdir())
        self.assertEqual([s.name for s in siblings], [f"{self.ctx.run_id}.json"],
                         "同一路径多次原子替换 = 恰好一份记录")
        self.assertEqual(json.loads(p2.read_text(encoding="utf-8"))["status"], "finished")

    def test_record_path_layout_and_absolute(self):
        rec = evidence.new_record(self.ctx, "apply", {})
        p = evidence.write_record(self.ctx, rec)
        self.assertEqual(p, self.er / self.vid / "abc123" / f"{self.ctx.run_id}.json")
        self.assertTrue(rec["evidence_surface"]["record_path"].startswith("/")
                        or rec["evidence_surface"]["record_path"].startswith("/private"))

    def test_mark_finished_rejects_unknown_outcome(self):
        rec = evidence.new_record(self.ctx, "apply", {})
        with self.assertRaises(Failed):
            evidence.mark_finished(self.ctx, rec, "mostly-fine", 0)

    def test_log_single_block_one_evidence_line(self):
        rec = evidence.new_record(self.ctx, "apply", {})
        rp = evidence.write_record(self.ctx, rec)
        ok = evidence.append_log(self.ctx, f"## run\n- Evidence: {rp}\n- Exit: 0\n")
        self.assertTrue(ok)
        text = evidence.log_path(self.er, self.vid).read_text(encoding="utf-8")
        self.assertEqual(len([l for l in text.splitlines() if l.startswith("- Evidence:")]), 1)

    def test_commit_root_only_adds_given_paths(self):
        """O7/R15：预置未跟踪 scratch.txt，断言它未被提交。"""
        rec = evidence.new_record(self.ctx, "apply", {})
        rp = evidence.write_record(self.ctx, rec)
        scratch = self.er / "scratch.txt"
        scratch.write_text("operator half-work\n", encoding="utf-8")
        evidence.append_log(self.ctx, f"## r\n- Evidence: {rp}\n")
        evidence.commit_root(self.ctx, "run: x succeeded",
                             [str(rp), str(evidence.log_path(self.er, self.vid))])
        files = subprocess.run(["git", "-C", str(self.er), "ls-files"],
                               capture_output=True, text=True).stdout.split()
        self.assertNotIn("scratch.txt", files)
        still = subprocess.run(["git", "-C", str(self.er), "status", "--porcelain"],
                               capture_output=True, text=True).stdout
        self.assertIn("scratch.txt", still, "未跟踪文件必须留在工作树里")

    def test_commit_identity_independent_of_global_config(self):
        rec = evidence.new_record(self.ctx, "apply", {})
        rp = evidence.write_record(self.ctx, rec)
        env = {"HOME": str(self.tmp / "no-home"), "PATH": __import__("os").environ["PATH"],
              "GIT_CONFIG_GLOBAL": str(self.tmp / "missing-gitconfig"),
              "GIT_CONFIG_SYSTEM": str(self.tmp / "missing-gitconfig")}
        subprocess.run(["git", "-C", str(self.er), "add", "--", str(rp)], env=env,
                       capture_output=True, check=True)
        evidence.commit_root(self.ctx, "run: x succeeded", [str(rp)])
        author = subprocess.run(["git", "-C", str(self.er), "log", "-1", "--format=%an <%ae>"],
                                capture_output=True, text=True).stdout.strip()
        self.assertEqual(author, "wikipara-evidence <wikipara@localhost>")


class Streak(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-st-"))
        self.er = self.tmp / "ER"
        self.vid = "a" * 12
        self.ctx = _Ctx(self.er, self.vid)
        evidence.ensure_root(self.ctx)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, run_id: str, outcome: str, minutes_ago: int, kind: str = "apply",
               status: str = "finished") -> Path:
        ctx = _Ctx(self.er, self.vid, run_id=run_id)
        rec = evidence.new_record(ctx, kind, {})
        rec["status"] = status
        rec["outcome"] = outcome if status == "finished" else None
        ts = clock.iso_utc(clock.now_utc() - timedelta(minutes=minutes_ago))
        rec["started_at"] = ts
        p = evidence.write_record(ctx, rec)
        rec["recorded_at"] = ts                     # write_record 会刷成 now，这里回拨
        jsonio.write_json(p, rec)
        if kind == "upgrade":                       # 规格 §15.6 的寻址形态
            up = p.parent / f"upgrade-{p.name}"
            p.rename(up)
            return up
        return p

    def test_three_failed_then_suspend_threshold(self):
        self._write("20251213-100000-aa01", "failed", 30)
        self.assertEqual(evidence.failed_streak(self.er, self.vid), 1)
        self._write("20251213-100100-aa02", "failed", 20)
        self._write("20251213-100200-aa03", "failed", 10)
        self.assertEqual(evidence.failed_streak(self.er, self.vid), 3)

    def test_non_failed_breaks_streak(self):
        self._write("20251213-100000-bb01", "failed", 30)
        self._write("20251213-100100-bb02", "succeeded", 20)
        self._write("20251213-100200-bb03", "failed", 10)
        self.assertEqual(evidence.failed_streak(self.er, self.vid), 1)

    def test_upgrade_records_excluded(self):
        self._write("20251213-100000-cc01", "failed", 40)
        self._write("20251213-100100-cc02", "failed", 30, kind="upgrade")
        self._write("20251213-100200-cc03", "failed", 20, kind="upgrade")
        names = sorted(x.name for x in (self.er / self.vid).glob("*/*.json"))
        self.assertTrue(all(n.startswith("upgrade-") for n in names if "cc0" in n and n != "20251213-100000-cc01.json"), names)
        self.assertEqual(evidence.failed_streak(self.er, self.vid), 1,
                         "upgrade-* 不计入连续失败（规格 §8.4）")

    def test_unfinished_neither_counts_nor_resets(self):
        self._write("20251213-090000-dd01", "failed", 60)
        self._write("20251213-090100-dd02", "failed", 50)
        self._write("20251213-090200-dd03", None, 5, status="in_progress")
        self.assertEqual(evidence.failed_streak(self.er, self.vid), 2,
                         "B6：未终结记录跳过不计、也不清零")

    def test_stale_unfinished_and_rolled_back_settles(self):
        p = self._write("20251213-080000-ee01", None, 120, status="in_progress")
        self.assertEqual(evidence.stale_unfinished(self.er, self.vid), ["20251213-080000-ee01"])
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["rolled_back"] = True
        jsonio.write_json(p, rec)
        self.assertEqual(evidence.stale_unfinished(self.er, self.vid), [],
                         "rolled_back=true 即已终结（§5.4）")

    def test_manual_reset_not_matched_by_record_glob(self):
        (self.er / self.vid).mkdir(parents=True, exist_ok=True)
        (self.er / self.vid / "manual-reset.json").write_text(
            '{"operator":"pm","reset_at":"2025-12-13T10:00:00+08:00","reason":"x",'
            '"resolved_run_ids":[]}', encoding="utf-8")
        paths = [p.name for p in evidence.iter_records(self.er, self.vid)]
        self.assertNotIn("manual-reset.json", paths)

    def test_evidence_root_changed_flag(self):
        self._write("20251213-100000-ff01", "succeeded", 10)
        ctx = _Ctx(self.er, self.vid)
        self.assertFalse(evidence.evidence_root_changed(ctx, self.er, self.vid))


class SecretGuard(unittest.TestCase):
    def test_guard_rejects_secret_index(self):
        with self.assertRaises(Failed):
            evidence.assert_no_secret_index(["raw/notes/index.md", "raw/secret/index.md"])

    def test_guard_allows_normal(self):
        evidence.assert_no_secret_index(["raw/notes/index.md", "index.md"])


if __name__ == "__main__":
    unittest.main()
