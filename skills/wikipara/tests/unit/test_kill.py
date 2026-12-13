"""lib/kill.py + O4 未知类别兜底（S5 判据 1、6；技术方案 §8.1）。

两类判定都必须只看注册表：`kill_condition` 决定是否关停；注册表外类别不静默放过。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import apply, baseline as baseline_mod, kill, paths as paths_mod, pipeline
from lib.errors import Aborted

PACK = V.PACK


class RegistryDecisions(unittest.TestCase):
    REG = {"hash": {"default_sev": "ERROR", "kill_condition": True},
           "links": {"default_sev": "WARN"}}

    def test_kill_comes_from_flag_not_from_name(self):
        reg = {"brand-new": {"kill_condition": True}, "hash": {"kill_condition": False}}
        self.assertEqual(kill.kill_categories(reg), {"brand-new"})

    def test_hash_is_kill_by_default_when_registry_unreadable(self):
        self.assertEqual(kill.kill_categories({}), set(kill.DEFAULT_KILL))
        self.assertIn("hash", kill.load_registry(PACK))
        self.assertTrue(kill.load_registry(PACK)["hash"].get("kill_condition"))

    def test_only_error_severity_kills(self):
        lint = {"findings": [{"severity": "WARN", "category": "hash", "path": "a"}]}
        self.assertEqual(kill.kill_findings(lint, {"hash"}), [])

    def test_check_raises_aborted_on_kill(self):
        lint = {"findings": [{"severity": "ERROR", "category": "hash", "path": "raw/x.md"}]}
        with self.assertRaises(Aborted) as cm:
            kill.check(lint, PACK)
        self.assertEqual(int(cm.exception.code), 3)

    def test_check_passes_when_clean(self):
        hits, unknown = kill.check({"findings": []}, PACK)
        self.assertEqual((hits, unknown), ([], []))


class UnknownCategories(unittest.TestCase):
    def test_unit_unknown_error_category_not_killed_but_listed(self):
        lint = {"findings": [{"severity": "ERROR", "category": "made-up", "path": "raw/a.md"}]}
        hits, unknown = kill.check(lint, PACK)
        self.assertEqual(hits, [], "注册表外类别不得触发关停")
        self.assertEqual(unknown, ["made-up"])

    def test_unknown_warn_ignored(self):
        lint = {"findings": [{"severity": "WARN", "category": "made-up", "path": "raw/a.md"}]}
        self.assertEqual(kill.unknown_error_categories(lint, kill.load_registry(PACK)), [])

    def test_unreadable_registry_does_not_report_everything_unknown(self):
        lint = {"findings": [{"severity": "ERROR", "category": "whatever", "path": "x"}]}
        self.assertEqual(kill.unknown_error_categories(lint, {}), [])


class UnknownCategoryIsFailed(unittest.TestCase):
    """判据 6：注入注册表外 ERROR 类别 → 不 kill，但记录 unknown_categories 且 m-verify 判 1。"""

    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        (self.w / "raw" / "notes" / "P.md").write_text("# p\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "page")

    def tearDown(self):
        V.cleanup(self.w)

    def test_injected_unknown_category(self):
        real_capture = baseline_mod.capture

        def fake_capture(vault, tools_pack, git=None):
            base = real_capture(vault, tools_pack, git=git)
            base.lint["findings"].append({"severity": "ERROR", "category": "made-up-cat",
                                          "path": "raw/notes/P.md", "message": "injected"})
            base.lint["errors"] += 1
            base.lint["findings_count"] += 1
            base.lint["categories"]["made-up-cat"] = 1
            return base

        baseline_mod.capture = fake_capture
        apply.baseline_mod.capture = fake_capture
        try:
            ctx = pipeline.Ctx(vault=self.w, vid=paths_mod.vault_id(self.w),
                               pack=PACK, tools_pack=self.w / pipeline.RUNTIME_COPY,
                               er=self.er)
            rc = pipeline.run(pipeline.ApplyOperation(), ctx)
        finally:
            baseline_mod.capture = real_capture
            apply.baseline_mod.capture = real_capture

        self.assertEqual(rc, 1, "未知 ERROR 类别必须让 m-verify 判 Failed(1)（O4）")
        hits = sorted(p for p in self.er.rglob(f"*.json"))
        self.assertEqual(len(hits), 1)
        rec = json.loads(hits[0].read_text(encoding="utf-8"))
        self.assertEqual(rec["outcome"], "failed")
        self.assertIn("made-up-cat", rec["unknown_categories"])
        self.assertNotEqual(rec["outcome"], "aborted-kill-condition", "未知类别不得触发关停")


if __name__ == "__main__":
    unittest.main()
