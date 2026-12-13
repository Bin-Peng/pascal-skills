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
        busy = [e for rc, _, e in results if rc == 2 and "vault_busy" in e]
        self.assertTrue(all(rc in (0, 2) for rc in codes), codes)
        self.assertTrue(any(rc == 0 for rc in codes) or busy, codes)
        for rc, out, err in results:
            if rc == 2:
                self.assertIn("vault_busy", err, err[:200])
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


if __name__ == "__main__":
    unittest.main()
