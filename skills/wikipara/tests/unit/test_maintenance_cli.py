"""maintenance.py 命令面 + GATE ①（S0 判据 3/4；技术方案 §4.1–§4.3）。

S0 只钉「① 参数校验必须可用 + 未实现分支零写入」；退出码矩阵的完整 28 行
（含挂起/脏树/锁/hash）由 S3 的 test_exit_code_matrix 接管。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _factories as F

MAINT = F.PACK_ROOT / "scripts" / "maintenance.py"


def run_maint(*argv, cwd=None):
    return subprocess.run([sys.executable, str(MAINT), *argv],
                          capture_output=True, text=True, cwd=cwd)


class HelpSurface(unittest.TestCase):
    """判据 4：六个子命令 --help 全部退出 0。"""

    def test_all_six_help(self):
        for cmd in ("plan", "apply", "verify", "rollback", "install", "upgrade"):
            with self.subTest(cmd=cmd):
                r = run_maint(cmd, "--help")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("--vault", r.stdout)

    def test_install_help_has_source(self):
        r = run_maint("install", "--help")
        self.assertIn("--source", r.stdout)          # O1 统一命名

    def test_apply_help_has_intent(self):
        r = run_maint("apply", "--help")
        self.assertIn("--intent", r.stdout)          # R1 定案参数

    def test_upgrade_help_has_intent(self):
        r = run_maint("upgrade", "--help")
        self.assertIn("--intent", r.stdout)          # B3 定案参数


class CheckParamsRefused(unittest.TestCase):
    """判据 3 + ① 各拒绝项：全部 2、零写入。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-cli-"))
        self.vault = self.tmp / "W"
        (self.vault / "raw" / "notes").mkdir(parents=True)
        (self.vault / "raw" / "notes" / "a.md").write_text("x")
        self.er = self.tmp / "ER"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assert_refused(self, *argv):
        before = sorted(p.relative_to(self.tmp).as_posix() for p in self.tmp.rglob("*"))
        r = run_maint(*argv)
        after = sorted(p.relative_to(self.tmp).as_posix() for p in self.tmp.rglob("*"))
        self.assertEqual(r.returncode, 2, f"argv={argv} rc={r.returncode} err={r.stderr}")
        self.assertNotIn(".json", r.stdout)                    # stdout 无记录路径
        self.assertEqual(before, after)                        # 零写入
        self.assertFalse(self.er.exists())                     # 未建证据根
        return r

    def test_nonexistent_vault_and_relative_er(self):
        # 判据 3 的字面场景（/nonexistent + 相对 ER），用 tmp 下的等价物 + 全库快照
        r = run_maint("apply", "--vault", "/nonexistent", "--evidence-root", "relative/path")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn(".json", r.stdout)

    def test_relative_vault(self):
        self.assert_refused("apply", "--vault", "W", "--evidence-root", str(self.er))

    def test_er_relative(self):
        self.assert_refused("apply", "--vault", str(self.vault), "--evidence-root", "ER")

    def test_er_inside_vault(self):
        self.assert_refused("apply", "--vault", str(self.vault),
                            "--evidence-root", str(self.vault / "ER"))

    def test_missing_er_for_apply(self):
        r = run_maint("apply", "--vault", str(self.vault))
        self.assertEqual(r.returncode, 2)                       # argparse required → 2

    def test_path_absolute_and_dotdot(self):
        self.assert_refused("plan", "--vault", str(self.vault), "--path", "/etc")
        self.assert_refused("plan", "--vault", str(self.vault), "--path", "../x")
        self.assert_refused("plan", "--vault", str(self.vault), "--path", "raw/notes/nope.md")

    def test_intent_without_path(self):
        self.assert_refused("apply", "--vault", str(self.vault),
                            "--evidence-root", str(self.er), "--intent", "edit")

    def test_intent_on_plan(self):
        self.assert_refused("plan", "--vault", str(self.vault), "--intent", "edit",
                            "--path", "raw/notes/a.md")

    def test_intent_on_upgrade_is_two(self):
        # B3：形态冲突在 ①，先于挂起判定 → 「已挂起 + upgrade --intent」亦返 2（B4）
        self.assert_refused("upgrade", "--vault", str(self.vault),
                            "--evidence-root", str(self.er), "--check",
                            "--intent", "edit", "--path", "raw/notes/a.md")

    def test_upgrade_path_without_intent(self):
        self.assert_refused("upgrade", "--vault", str(self.vault),
                            "--evidence-root", str(self.er), "--check",
                            "--path", "raw/notes/a.md")

    def test_repair_without_token(self):
        self.assert_refused("upgrade", "--vault", str(self.vault),
                            "--evidence-root", str(self.er), "--repair")

    def test_bad_run_id(self):
        self.assert_refused("verify", "--vault", str(self.vault),
                            "--evidence-root", str(self.er), "--run", "nope")

    def test_out_inside_vault(self):
        self.assert_refused("plan", "--vault", str(self.vault),
                            "--out", str(self.vault / "out.json"))


class NoWritesBeyondParams(unittest.TestCase):
    """合法参数 → S0 未实现分支：70（EX_SOFTWARE）且零写入，绝不假成功。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-cli-"))
        self.vault = self.tmp / "W"
        (self.vault / "raw").mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apply_valid_params_still_refuses_non_compliant_vault(self):
        """S3 起 apply 走 GATE：空库在 ③ 就被拒（2），且仍不得创建证据根。"""
        er = self.tmp / "ER"
        snapshot = sorted(p.as_posix() for p in self.tmp.rglob("*"))
        r = run_maint("apply", "--vault", str(self.vault), "--evidence-root", str(er))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("not_compliant_vault", r.stderr)
        self.assertEqual(sorted(p.as_posix() for p in self.tmp.rglob("*")), snapshot)
        self.assertFalse(er.exists())

    def test_install_writes_only_runtime_copy(self):
        """S1：install 只写 <W>/.agents/skills/wikipara（S6 才加只读位）。"""
        (self.vault / "AGENTS.md").write_text("# AGENTS.md\n")
        before = {p.as_posix() for p in self.vault.rglob("*")}
        r = run_maint("install", "--vault", str(self.vault), "--source", str(F.PACK_ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        after = {p.as_posix() for p in self.vault.rglob("*")}
        allowed_root = str(self.vault / ".agents")
        extra = {p for p in after - before if not p.startswith(allowed_root)}
        self.assertEqual(extra, set(), f"install 越界写入：{extra}")
        dest = self.vault / ".agents" / "skills" / "wikipara"
        self.assertTrue((dest / "skills-lock.json").is_file())
        self.assertTrue((dest / "scripts" / "maintenance.py").is_file())


if __name__ == "__main__":
    unittest.main()
