"""D-9 · 断链符号链接不得让库无法维护（测试报告 §5 D-9）。

三种断链（指向不存在文件、指向不存在目录、循环链接）都必须在遍历/读取层降级为
report-only finding，lint 不抛异常，plan/apply 正常工作。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import baseline as baseline_mod, skillpack

PACK = V.PACK


class BrokenSymlinks(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-broken-"))
        self.w = V.build()
        self.er = self.tmp / "ER"
        notes = self.w / "raw" / "notes"
        (notes / "to-missing-file.md").symlink_to(notes / "does-not-exist.md")
        (notes / "to-missing-dir.md").symlink_to(notes / "no-such-dir")
        (notes / "cycle-a.md").symlink_to("cycle-b.md")
        (notes / "cycle-b.md").symlink_to("cycle-a.md")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "broken links")

    def tearDown(self):
        skillpack.rmtree_writable(self.tmp)
        skillpack.rmtree_writable(self.w)

    def broken_paths(self, findings) -> "set[str]":
        return {f["path"] for f in findings if f["category"] == "broken-link"}

    def test_lint_does_not_raise_and_reports_them(self):
        r = V.lint(self.w, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        paths = self.broken_paths(payload["findings"])
        self.assertIn("raw/notes/to-missing-file.md", paths)
        self.assertIn("raw/notes/to-missing-dir.md", paths)
        self.assertIn("raw/notes/cycle-a.md", paths)
        self.assertIn("raw/notes/cycle-b.md", paths)
        for f in payload["findings"]:
            if f["category"] == "broken-link":
                self.assertEqual(f["severity"], "WARN", "断链是 report-only，不能是 ERROR")
        self.assertEqual(payload["errors"], 0, "断链不得升级为 ERROR（否则整库被拦）")

    def test_baseline_capture_succeeds(self):
        base = baseline_mod.capture(self.w, self.w / ".agents" / "skills" / "wikipara")
        self.assertIn("broken-link", {f["category"] for f in base.lint["findings"]})
        self.assertEqual(base.lint["errors"], 0)

    def test_plan_and_apply_work(self):
        self.assertEqual(V.plan(self.w, "--json").returncode, 0)
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty",
            "-qm", "ready")
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.er), "--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(r.stdout)
        self.assertEqual(rec["outcome"], "succeeded")
        self.assertIn("broken-link", {c["type"] for c in rec["candidates"]})
        # 断链不会被写进索引（不是可链接的页）
        index = (self.w / "raw" / "notes" / "index.md").read_text(encoding="utf-8")
        self.assertNotIn("cycle-a", index)

    def test_verify_after_apply_is_not_broken_by_links(self):
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty",
            "-qm", "ready")
        a = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.er), "--json"])
        self.assertEqual(a.returncode, 0, a.stderr)
        rid = json.loads(a.stdout)["run_id"]
        v = V.run([str(PACK / "scripts" / "maintenance.py"), "verify", "--vault", str(self.w),
                   "--evidence-root", str(self.er), "--run", rid, "--json"])
        self.assertIn(v.returncode, (0, 1), v.stderr)
        self.assertNotEqual(v.returncode, 2, "verify 不得因断链退化成 2")


if __name__ == "__main__":
    unittest.main()
