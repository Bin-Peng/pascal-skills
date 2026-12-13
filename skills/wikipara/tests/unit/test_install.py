"""install 定稿（S6 判据 1/3/5/6；规格 §4.1/§4.2、技术方案 §9.3）。

留到 S7/S8 复验的一条：判据 3 里「同状态下 `upgrade --check` / `--repair` 均可运行」
依赖 upgrade 落库，本片只断言 plan/apply 的拦截面与 install 重装的放行面。
"""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import paths as paths_mod, skillpack

PACK = V.PACK


def install(w: Path, *extra: str) -> subprocess.CompletedProcess:
    return V.run([str(PACK / "scripts" / "maintenance.py"), "install", "--vault", str(w),
                  "--source", str(PACK), "--json", *extra])


def mode(p: Path) -> str:
    return oct(os.stat(p).st_mode & 0o777)[2:]


class ReadonlyBits(unittest.TestCase):
    """判据 1：锁副本 444、副本目录 555。"""

    def setUp(self):
        self.w = V.build(install=False)
        (self.w / "AGENTS.md").write_text("# AGENTS.md\n", encoding="utf-8")

    def tearDown(self):
        skillpack.chmod_writable(skillpack.runtime_copy(self.w))
        V.cleanup(self.w)

    def test_lock_file_444_and_dirs_555(self):
        r = install(self.w)
        self.assertEqual(r.returncode, 0, r.stderr)
        copy = skillpack.runtime_copy(self.w)
        self.assertTrue((copy / "skills-lock.json").is_file())
        self.assertEqual(mode(copy / "skills-lock.json"), "444")
        self.assertEqual(mode(copy), "555")
        self.assertEqual(mode(copy / "scripts"), "555")
        self.assertEqual(mode(copy / "scripts" / "maintenance.py"), "444")


class WriteBoundary(unittest.TestCase):
    def setUp(self):
        self.w = V.build(install=False)
        (self.w / "AGENTS.md").write_text("# AGENTS.md\n", encoding="utf-8")
        (self.w / "keep").mkdir()
        (self.w / "keep" / "note.md").write_text("keep me\n", encoding="utf-8")

    def tearDown(self):
        skillpack.chmod_writable(skillpack.runtime_copy(self.w))
        V.cleanup(self.w)

    def test_only_runtime_copy_written(self):
        before = {p.relative_to(self.w).as_posix() for p in self.w.rglob("*") if p.is_file()}
        r = install(self.w)
        self.assertEqual(r.returncode == 0, True, r.stderr)
        after = {p.relative_to(self.w).as_posix() for p in self.w.rglob("*") if p.is_file()}
        new = [p for p in after - before]
        self.assertTrue(all(p.startswith(".agents/skills/wikipara/") for p in new), new[:3])
        self.assertEqual((self.w / "keep" / "note.md").read_text(), "keep me\n")

    def test_no_evidence_root_records(self):
        """判据 6 前半：install 不写 ER，也不因给了 --evidence-root 而写。"""
        er = self.w.parent / "ER"
        er.mkdir(parents=True)
        r = install(self.w, "--evidence-root", str(er))
        self.assertEqual(r.returncode == 0, True, r.stderr)
        self.assertEqual(list(er.rglob("install-*.json")), [])
        self.assertEqual(sorted(p.name for p in er.rglob("*") if p.is_file()), [])

    def test_digest_matches_pack_tool(self):
        """判据 6 后半：install --json 的 pack_digest == pack_tool.py digest --dir <AUTH_PACK>。"""
        r = install(self.w)
        rep = json.loads(r.stdout)
        cli = V.run([str(PACK / "scripts" / "pack_tool.py"), "digest", "--dir", str(PACK)])
        authority = json.loads(cli.stdout)["digest"]
        self.assertEqual(rep["pack_digest"], authority)
        self.assertEqual(rep["readonly"], True)
        self.assertEqual(rep["vault_dirty"], True)
        self.assertEqual(len(rep["files_written"]),
                         len(skillpack.locked_file_set(PACK)) + 1)

    def test_source_required_to_be_self_consistent(self):
        """源包锁不一致 → 2（发布侧损坏不能拿来装库）。"""
        bad = self.w.parent / "badpack"
        import shutil
        shutil.copytree(PACK, bad, ignore=shutil.ignore_patterns("__pycache__"))
        try:
            (bad / "templates" / "index-titles.json").write_text('{"x": 1}\n', encoding="utf-8")
            r = V.run([str(PACK / "scripts" / "maintenance.py"), "install",
                       "--vault", str(self.w), "--source", str(bad), "--json"])
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("source_lock_mismatch", r.stderr)
            self.assertFalse(skillpack.runtime_copy(self.w).exists(),
                             "前置拒绝必须零写入")
        finally:
            skillpack.chmod_writable(bad)
            shutil.rmtree(bad, ignore_errors=True)


class WriteFailure(unittest.TestCase):
    """判据 5：写入失败注入（父目录 chmod 555）→ 1。"""

    def setUp(self):
        self.w = V.build(install=False)
        (self.w / "AGENTS.md").write_text("# AGENTS.md\n", encoding="utf-8")

    def tearDown(self):
        (self.w / ".agents" / "skills").chmod(0o755)
        (self.w / ".agents").chmod(0o755)
        skillpack.chmod_writable(skillpack.runtime_copy(self.w))
        V.cleanup(self.w)

    def test_parent_dir_readonly_is_one(self):
        (self.w / ".agents").mkdir(parents=True, exist_ok=True)
        (self.w / ".agents" / "skills").mkdir(exist_ok=True)
        (self.w / ".agents" / "skills").chmod(0o555)
        r = install(self.w)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("install_write_failed", r.stderr)
        self.assertFalse(skillpack.runtime_copy(self.w).exists(),
                         "失败后不得留下半成品副本")


class TamperInterception(unittest.TestCase):
    """判据 3（S6 可断言的部分）：篡改副本 → plan/apply 2 零写入；install 重装可放行。"""

    def setUp(self):
        self.w = V.build()
        self.copy = skillpack.runtime_copy(self.w)
        (self.w / "raw" / "notes" / "More.md").write_text("# more\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "page")

    def tearDown(self):
        skillpack.chmod_writable(self.copy)
        V.cleanup(self.w)

    def tamper(self):
        skillpack.chmod_writable(self.copy)
        victim = self.copy / "rules" / "index-rules.md"
        victim.write_text(victim.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
        return victim

    def test_plan_and_apply_refuse(self):
        self.tamper()
        before = V.digest_map(self.w)
        p = V.plan(self.w, "--json")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("lock_mismatch", p.stderr)
        a = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.w.parent / "ER")])
        self.assertEqual(a.returncode, 2, a.stderr)
        self.assertFalse((self.w.parent / "ER").exists(), "2 分支不得建 ER")
        self.assertEqual(V.digest_map(self.w), before, "拦截必须零写入")

    def test_reinstall_repairs_and_relocks(self):
        """同状态下 install 重装允许运行以完成修复（B-7）。"""
        victim = self.tamper()
        self.assertFalse(skillpack.verify_lock(self.copy, mode="runtime").ok)
        r = install(self.w)
        self.assertEqual(r.returncode == 0, True, r.stderr)
        self.assertNotIn("# tampered", victim.read_text(encoding="utf-8"))
        self.assertTrue(skillpack.verify_lock(self.copy, mode="runtime").ok)
        self.assertEqual(mode(self.copy), "555", "重装后必须重新置只读")
        p = V.plan(self.w, "--json")
        self.assertEqual(p.returncode == 0, True, p.stderr)


if __name__ == "__main__":
    unittest.main()
