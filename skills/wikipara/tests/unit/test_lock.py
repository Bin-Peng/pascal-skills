"""三集合同源（S6 判据 2/4；技术方案 §9.2 的 B1 回归面）。

`skills-lock.json` 的 files 键集 == `locked_file_set()` == install 实际复制集，
并且这条断言必须在**已安装的运行时副本**上成立（S0 只能做目录枚举等价）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

import _factories as F
import _vaultfix as V
from lib import schema, skillpack

PACK = V.PACK


def install_into(w: Path) -> subprocess.CompletedProcess:
    return V.run([str(PACK / "scripts" / "maintenance.py"), "install",
                  "--vault", str(w), "--source", str(PACK), "--json"])


class ThreeSetsSameSource(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = V.build(install=False)
        r = install_into(cls.w)
        assert r.returncode == 0, r.stderr
        cls.copy = skillpack.runtime_copy(cls.w)
        cls.lock = json.loads((cls.copy / "skills-lock.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        skillpack.chmod_writable(cls.copy)
        V.cleanup(cls.w)

    def test_locked_set_matches_install_set(self):
        """B1 的正题：副本文件集（除锁自身）== 锁 files 键集 == locked_file_set(权威源)。
        多一个（误复制 tests/）或少一个都判失败。"""
        on_disk = [p for p in skillpack.copy_file_set(self.copy) if p != "skills-lock.json"]
        self.assertEqual(sorted(on_disk), sorted(self.lock["files"]),
                         "运行时副本与锁的文件集漂移")
        self.assertEqual(sorted(self.lock["files"]), sorted(skillpack.locked_file_set(PACK)),
                         "锁与唯一集合源漂移")
        self.assertEqual(skillpack.copy_file_set(self.copy),
                         sorted([*skillpack.locked_file_set(PACK), "skills-lock.json"]))

    def test_tests_dir_never_ships(self):
        self.assertFalse([p for p in skillpack.copy_file_set(self.copy) if p.startswith("tests/")])
        self.assertFalse((self.copy / "tests").exists())
        self.assertFalse([k for k in self.lock["files"] if k.startswith("tests/")])

    def test_lock_itself_not_in_digest_input(self):
        self.assertNotIn("skills-lock.json", self.lock["files"])

    def test_copy_lock_passes_lock_schema(self):
        s = schema.load_schema(F.SCHEMA_DIR / "lock.schema.json")
        self.assertEqual(schema.validate(s, self.lock), [])

    def test_copy_digest_equals_authority(self):
        self.assertEqual(skillpack.pack_digest(self.copy), self.lock["pack_digest"])
        cli = V.run([str(PACK / "scripts" / "pack_tool.py"), "digest", "--dir", str(PACK)])
        self.assertEqual(json.loads(cli.stdout)["digest"], self.lock["pack_digest"])

    def test_readonly_copy_blocks_writes(self):
        """S6 判据 1 的行为面：只读副本改不动（文件 444 / 目录 555）。"""
        with self.assertRaises(PermissionError):
            (self.copy / "rules" / "index-rules.md").write_text("# hacked\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            (self.copy / "scripts" / "__pycache__").mkdir(exist_ok=True)

    def test_pycache_in_copy_does_not_break_equality(self):
        """先解锁再塞 __pycache__/.DS_Store：三集合仍同源（排除项不入锁、不入 digest）。"""
        skillpack.chmod_writable(self.copy)
        junk = self.copy / "scripts" / "__pycache__"
        junk.mkdir(parents=True, exist_ok=True)
        try:
            (junk / "x.pyc").write_bytes(b"\x00")
            self.assertEqual([p for p in skillpack.copy_file_set(self.copy)
                              if p != "skills-lock.json"], sorted(self.lock["files"]))
            self.assertTrue(skillpack.verify_lock(self.copy, mode="runtime").ok,
                            "排除项既不入锁也不参与 digest")
        finally:
            skillpack.chmod_writable(junk)
            shutil.rmtree(junk)
            skillpack.chmod_readonly(self.copy)


class CommunitySkillExempt(unittest.TestCase):
    """判据 4：社区 skill 放进 `.agents/skills/<name>/` 不参与锁定与合规。"""

    def setUp(self):
        self.w = V.build()
        self.digest_before = skillpack.pack_digest(skillpack.runtime_copy(self.w))

    def tearDown(self):
        skillpack.chmod_writable(skillpack.runtime_copy(self.w))
        V.cleanup(self.w)

    def _plant(self):
        c = self.w / ".agents" / "skills" / "some-community-skill"
        (c / "references").mkdir(parents=True)
        (c / "scripts").mkdir(parents=True)
        (c / "SKILL.md").write_text("# community\n", encoding="utf-8")
        (c / "references" / "guide.md").write_text("# guide\n", encoding="utf-8")
        (c / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
        return c

    def test_digest_and_lock_unaffected(self):
        self._plant()
        copy = skillpack.runtime_copy(self.w)
        self.assertEqual(skillpack.pack_digest(copy), self.digest_before,
                         "社区 skill 不得进 digest")
        self.assertTrue(skillpack.verify_lock(copy, mode="runtime").ok)
        self.assertNotIn(".agents", skillpack.locked_file_set(PACK))

    def test_plan_and_apply_still_pass(self):
        self._plant()
        (self.w / "raw" / "notes" / "New.md").write_text("# new\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "new page")
        p = V.plan(self.w, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.w.parent / "ER"), "--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("raw/notes/index.md",
                      json.loads(r.stdout)["evidence_surface"]["indexes_rebuilt"])
        # 社区 skill 的文件没被当成库内规则副本，也没被改动
        self.assertEqual((self.w / ".agents" / "skills" / "some-community-skill" /
                          "scripts" / "run.py").read_text(), "print(1)\n")


if __name__ == "__main__":
    unittest.main()
