"""D-2 · 换证据根必须可见（测试报告 §5 D-2；审批记录第 30 条 / R7 已知限制）。

要求：把 `evidence_root` / `evidence_root_changed` 显式输出，并在「与历史记录不同」
或「本 ER 对该库全新（无从比较）」时给出 stderr 告警——限制可以存在，但不能静默。
"""
from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import paths as paths_mod, skillpack

PACK = V.PACK


class Visibility(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        (self.w / "raw" / "notes" / "V.md").write_text("# v\n", encoding="utf-8")
        self._commit("page")

    def tearDown(self):
        skillpack.rmtree_writable(self.w)

    def _commit(self, msg: str) -> None:
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)

    def _apply(self, er: Path):
        return V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                      "--evidence-root", str(er), "--json"])

    def test_fresh_er_is_announced(self):
        r = self._apply(self.er)
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(r.stdout)
        self.assertTrue(rec["evidence_root_fresh"], "首个 ER 必须标记为 fresh")
        self.assertFalse(rec["evidence_root_changed"])
        self.assertIn("evidence_root:", r.stderr)
        self.assertIn("evidence_root_changed: false", r.stderr)
        self.assertIn("evidence_root_fresh: true", r.stderr)
        self.assertIn("R7", r.stderr)
        self.assertIn("WARN", r.stderr)

    def test_json_stdout_stays_parseable(self):
        """状态行不能污染 --json 的 stdout（否则机器消费者解析失败）。"""
        r = self._apply(self.er)
        json.loads(r.stdout)                       # 不抛即通过
        self.assertIn("evidence_root", r.stderr)

    def test_changed_root_is_recorded_and_warned(self):
        first = self._apply(self.er)
        self.assertEqual(first.returncode, 0, first.stderr)
        # 模拟「历史记录来自另一个证据根」：整棵 ER 复制到新位置（含 git 与记录）
        er2 = self.w.parent / "ER-moved"
        skillpack.rmtree_writable(er2)
        shutil.copytree(self.er, er2)
        self._commit("owner commit")
        r = self._apply(er2)
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(r.stdout)
        self.assertTrue(rec["evidence_root_changed"],
                        f"记录里的 evidence_root 应指向旧路径：{rec['evidence_root']}")
        self.assertIn("evidence_root_changed: true", r.stderr)
        self.assertIn("本次证据根与历史记录不同", r.stderr)
        saved = json.loads(Path(rec["evidence_surface"]["record_path"]).read_text(encoding="utf-8"))
        self.assertTrue(saved["evidence_root_changed"])
        self.assertEqual(saved["evidence_root"], str(er2.resolve()))

    def test_non_json_mode_prints_fields_on_stdout(self):
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.er)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("evidence_root_changed:", r.stdout)
        self.assertIn("evidence_root_fresh:", r.stdout)


if __name__ == "__main__":
    unittest.main()
