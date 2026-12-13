"""D-3 · 并发调用互斥：不得伪造 failed、不得挂起健康库（测试报告 §5 D-3）。

锁在**证据根侧** `<ER>/<vid>/.run.lock`（库内零过程产物）。并发时后来者必须
`Refused(vault_busy)` → 退出码 2、零写入、不写 failed 记录、不进连续失败计次。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import evidence, paths as paths_mod, skillpack

PACK = V.PACK


class Concurrency(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        (self.w / "raw" / "notes" / "C.md").write_text("# c\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "page")

    def tearDown(self):
        skillpack.rmtree_writable(self.w)

    def _argv(self):
        """V.run() 会自己前置解释器路径，这里只给脚本与参数。"""
        return [str(PACK / "scripts" / "maintenance.py"), "apply",
                "--vault", str(self.w), "--evidence-root", str(self.er), "--json"]

    def test_four_parallel_runs_never_fabricate_failed(self):
        procs = [subprocess.Popen([sys.executable, *self._argv()], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(4)]
        results = []
        for p in procs:
            out, err = p.communicate(timeout=120)
            results.append((p.returncode, out, err))
        codes = [rc for rc, _, _ in results]
        clean_reasons = ("vault_busy", "evidence_root_init_busy")
        busy = [e for rc, _, e in results if rc == 2 and any(k in e for k in clean_reasons)]
        self.assertTrue(all(rc in (0, 2) for rc in codes), codes)
        self.assertTrue(any(rc == 0 for rc in codes) or busy, codes)
        for rc, out, err in results:
            if rc == 2:
                self.assertTrue(any(k in err for k in clean_reasons), err[:200])
                self.assertEqual(out.strip(), "", "拒绝分支不得输出记录/JSON")

        vid = paths_mod.vault_id(self.w)
        recs = []
        for p in (self.er / vid).glob("*/*.json"):
            recs.append(json.loads(p.read_text(encoding="utf-8")))
        failed = [r for r in recs if r.get("outcome") == "failed"]
        self.assertEqual(failed, [], f"并发不得产生 failed 记录：{failed}")
        streak = evidence.failed_streak(self.er, vid)
        self.assertEqual(streak, 0, f"连续失败计次必须为 0，实得 {streak}")
        # 健康库不得被挂起（成功那轮会改写索引 → 由库所有者提交后才算干净树）
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "owner commit")
        after = V.run(self._argv())
        self.assertEqual(after.returncode, 0, after.stderr)
        # 锁已释放
        self.assertFalse(evidence.run_lock_path(self.er, vid).exists(), "运行锁必须释放")

    def test_stale_lock_from_dead_process_is_reclaimed(self):
        vid = paths_mod.vault_id(self.w)
        V.init_er(self.er)                       # D-10：ER 必须是 git 仓
        lock = evidence.run_lock_path(self.er, vid)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"pid": 999999, "run_id": "x",
                                    "started_at": "2025-01-01T00:00:00+00:00"}),
                        encoding="utf-8")
        r = V.run(self._argv())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(lock.exists())

    def test_live_lock_refuses_cleanly(self):
        vid = paths_mod.vault_id(self.w)
        V.init_er(self.er)                       # D-10：ER 必须是 git 仓
        lock = evidence.run_lock_path(self.er, vid)
        lock.parent.mkdir(parents=True, exist_ok=True)
        from lib import clock
        lock.write_text(json.dumps({"pid": __import__("os").getpid(), "run_id": "held",
                                    "started_at": clock.iso_utc(clock.now_utc())}),
                        encoding="utf-8")
        try:
            before = V.digest_map(self.w)
            r = V.run(self._argv())
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("vault_busy", r.stderr)
            self.assertEqual(V.digest_map(self.w), before, "拒绝分支零写入")
            self.assertEqual(list((self.er / vid).glob("*/*.json")), [], "不得写记录")
        finally:
            lock.unlink(missing_ok=True)

    def test_lock_is_evidence_side_not_in_vault(self):
        r = V.run(self._argv())
        self.assertEqual(r.returncode, 0, r.stderr)
        in_vault = [p for p in self.w.rglob(".run.lock")]
        self.assertEqual(in_vault, [], "锁不得放进被维护库（库内零过程产物）")
        self.assertIn(".run.lock", str(evidence.run_lock_path(self.er, "x")))


class ExistingNonGitRootIsRefused(unittest.TestCase):
    """D-10（B2 回归）：ER 已存在且不是 git 仓库 → 4 个命令均 2、绝不 init。

    覆盖「顶层只有 <vid>/」这一最容易放水的形态。
    """

    def setUp(self):
        self.w = V.build()
        (self.w / "raw" / "notes" / "X.md").write_text("# x\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "page")
        self.er = self.w.parent / "ER"
        self.vid = paths_mod.vault_id(self.w)
        (self.er / self.vid).mkdir(parents=True)          # 只有 <vid>/，没有 .git

    def tearDown(self):
        skillpack.rmtree_writable(self.w)

    def _run(self, cmd, *extra):
        return V.run([str(PACK / "scripts" / "maintenance.py"), cmd, "--vault", str(self.w),
                      "--evidence-root", str(self.er), *extra])

    def test_all_commands_refuse_and_never_init(self):
        rid = "20251213-120000-aa00"
        cases = [
            ("plan", ("--json",)),
            ("apply", ()),
            ("verify", ("--run", rid)),
            ("rollback", ("--run", rid)),
        ]
        for cmd, extra in cases:
            with self.subTest(cmd=cmd):
                r = self._run(cmd, *extra)
                self.assertEqual(r.returncode, 2, f"{cmd}: {r.stderr}")
                self.assertIn("evidence_root_not_git", r.stderr)
                self.assertFalse((self.er / ".git").exists(), "B2：绝不 git init")
        self.assertFalse([p for p in self.er.rglob("*") if p.name == ".run.lock"])

    def test_empty_root_also_refused(self):
        empty = self.w.parent / "ER-empty"
        empty.mkdir()
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(empty)])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((empty / ".git").exists())

    def test_root_with_other_files_refused(self):
        other = self.w.parent / "ER-other"
        other.mkdir()
        (other / "scratch.txt").write_text("x\n", encoding="utf-8")
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(other)])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((other / ".git").exists())


if __name__ == "__main__":
    unittest.main()
