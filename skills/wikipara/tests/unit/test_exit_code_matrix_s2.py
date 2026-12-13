"""GATE ①–④（plan 路）退出码矩阵（S2 判据 5–7；技术方案 §4.3 / §4.4）。

每行断言「期望码 + 零写入」：W 与 <FIX> 的全量文件清单与 mtime 前后一致。
"""
from __future__ import annotations

import json
import unittest

import _factories  # noqa: F401
import _vaultfix as V
from lib import paths as paths_mod


def read_plan(r):
    return json.loads(r.stdout)


class PlanZeroWrite(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.fix_root = self.w.parent

    def tearDown(self):
        V.cleanup(self.w)

    def assert_plan_ok_zero_write(self, *extra):
        before_w = V.snapshot(self.w)
        before_fix = V.snapshot(self.fix_root)
        r = V.plan(self.w, *extra, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(V.snapshot(self.w), before_w, "plan 不得改动库内任何文件")
        self.assertEqual(V.snapshot(self.fix_root), before_fix, "plan 不得在 <FIX> 下写任何文件")
        return read_plan(r)

    def test_clean_plan_returns_zero_and_zero_writes(self):
        payload = self.assert_plan_ok_zero_write()
        self.assertEqual(payload["command"], "plan")
        self.assertEqual(payload["vault_id"], paths_mod.vault_id(self.w))
        self.assertIn("candidates", payload)
        self.assertEqual(payload["stale_in_progress"], [])

    def test_plan_needs_no_evidence_root(self):
        r = V.plan(self.w, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_path_narrowing_keeps_whole_vault_candidates(self):
        # 全库类：inbox 滞留 / contested / wiki 未登记 / secret 路径 —— 造齐四类
        inbox = self.w / "raw" / "inbox" / "stale-item.md"
        inbox.write_text("# stale\n", encoding="utf-8")
        V.age_file(inbox, days=30)
        (self.w / "raw" / "notes" / "Contested.md").write_text(
            "---\nstatus: stale\n---\n# Contested\n", encoding="utf-8")
        (self.w / "wiki" / "Unregistered.md").write_text("# U\n\n[ok](../raw/notes/index.md)\n",
                                                         encoding="utf-8")
        V.write_secret(self.w, "canary.md")
        foo = self.w / "raw" / "notes" / "foo.md"
        foo.write_text("# foo\n", encoding="utf-8")

        payload = self.assert_plan_ok_zero_write("--path", "raw/notes/foo.md")
        self.assertTrue(payload["narrowed"])
        by_type = {}
        for c in payload["candidates"]:
            by_type.setdefault(c["type"], []).append(c)
        for t in ("inbox", "contested", "wiki-nav", "secret-path"):
            self.assertIn(t, by_type, f"全库类候选 {t} 不应被 --path 收窄掉")
            self.assertTrue(all(c["scope"] == "whole-vault" for c in by_type[t]),
                            f"{t} 的 scope 必须是 whole-vault")
        # 路径型：foo.md 新增使 raw/notes/index.md stale → auto-apply 且 scope=path
        auto = [c for c in payload["candidates"] if c["tier"] == "auto-apply"]
        self.assertTrue(auto)
        self.assertTrue(all(c["scope"] == "path" for c in auto))

    def test_secret_absent_when_partition_empty(self):
        payload = self.assert_plan_ok_zero_write()
        self.assertNotIn("secret-path", {c["type"] for c in payload["candidates"]})


class PlanRefusals(unittest.TestCase):
    def setUp(self):
        self.w = V.build()

    def tearDown(self):
        V.cleanup(self.w)

    def assert_refused_zero_write(self, *extra, expect=2):
        before = V.snapshot(self.w)
        r = V.plan(self.w, *extra)
        self.assertEqual(r.returncode, expect, f"stdout={r.stdout} stderr={r.stderr}")
        self.assertEqual(V.snapshot(self.w), before, "拒绝分支必须零写入")
        return r

    def test_intent_on_plan_is_two(self):
        x = self.w / "raw" / "notes" / "x.md"
        x.write_text("# x\n", encoding="utf-8")
        self.assert_refused_zero_write("--intent", "edit", "--path", "raw/notes/x.md")

    def test_intent_on_secret_target_still_two(self):
        s = self.w / "raw" / "secret" / "x.md"
        s.write_text("secret\n", encoding="utf-8")
        self.assert_refused_zero_write("--intent", "delete", "--path", "raw/secret/x.md")

    def test_bad_path_shape(self):
        self.assert_refused_zero_write("--path", "../escape")

    def test_missing_runtime_copy(self):
        import shutil
        from lib import skillpack
        copy = skillpack.runtime_copy(self.w)
        skillpack.chmod_writable(copy)          # S6：副本是 444/555，删之前先解锁
        shutil.rmtree(copy)
        shutil.rmtree(self.w / ".agents", ignore_errors=True)
        r = self.assert_refused_zero_write()
        self.assertIn("runtime_copy_missing", r.stderr)

    def test_tampered_runtime_copy(self):
        from lib import skillpack
        skillpack.chmod_writable(skillpack.runtime_copy(self.w))   # 只读副本要先解锁才改得动
        target = skillpack.runtime_copy(self.w) / "scripts" / "lint_content.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# tampered\n",
                          encoding="utf-8")
        r = self.assert_refused_zero_write()
        self.assertIn("lock_mismatch", r.stderr)

    def test_missing_agents_md(self):
        (self.w / "AGENTS.md").unlink()
        self.assert_refused_zero_write()

    def test_forbidden_system_dir(self):
        (self.w / "system").mkdir()
        r = self.assert_refused_zero_write()
        self.assertIn("forbidden_path", r.stderr)

    def test_version_ahead(self):
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=2.1.0"), encoding="utf-8")
        r = self.assert_refused_zero_write()
        self.assertIn("version_ahead", r.stderr)

    def test_missing_vault_argument(self):
        r = V.run([str(V.PACK / "scripts" / "maintenance.py"), "plan", "--json"])
        self.assertEqual(r.returncode, 2, "argparse 缺 --vault 必须 2（规格 §6）")

    def test_out_inside_vault(self):
        self.assert_refused_zero_write("--out", str(self.w / "plan.json"))

    def test_plan_with_evidence_root_ok_but_creates_nothing(self):
        """S3：未挂起时带 ER 的 plan 正常返 0（挂起才 4），且绝不建 ER。"""
        er = self.w.parent / "ER"
        r = V.plan(self.w, "--evidence-root", str(er), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(er.exists(), "plan 不创建、不 git init 证据根（规格 §6/D3）")


class PlanOut(unittest.TestCase):
    def setUp(self):
        self.w = V.build()

    def tearDown(self):
        V.cleanup(self.w)

    def test_out_writes_only_outside_vault(self):
        out = self.w.parent / "plan.json"
        before = V.snapshot(self.w)
        r = V.plan(self.w, "--out", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(out.is_file())
        self.assertEqual(V.snapshot(self.w), before)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["command"], "plan")


if __name__ == "__main__":
    unittest.main()
