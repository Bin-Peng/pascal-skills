"""lib/skillpack.py 的锁校验与只读位（S6 判据 1–2；技术方案 §9.2/§9.3）。"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import skillpack

PACK = V.PACK


class VerifyLockClean(unittest.TestCase):
    def test_auth_mode_passes_on_the_pack(self):
        res = skillpack.verify_lock(PACK, mode="auth")
        self.assertTrue(res.ok, res["problems"])
        self.assertEqual(res["mode"], "auth")
        self.assertEqual(res["lock_digest"], res["actual_digest"])
        self.assertEqual(res["version"], "2.0.0")


class VerifyLockFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-lock-"))
        self.pack = self.tmp / "pack"
        self.pack.mkdir()
        for rel in ("SKILL.md", "rules/a.md", "scripts/x.py", "schemas/s.json", "templates/t.md"):
            f = self.pack / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"content of {rel}\n", encoding="utf-8")
        # pack_tool lock 要读 skill_version，所以给一份最小合法 manifest
        (self.pack / "default-manifest.json").write_text(json.dumps({
            "schema_version": 1, "skill": "wikipara", "skill_version": "9.9.9",
            "manifest_version": 1, "knowledge_roots": ["raw/notes"], "directories": [],
            "required_files": ["AGENTS.md"], "optional_files": [], "auto_apply_exclude": [],
            "forbidden": [], "exempt": [], "declaration": {"file": "AGENTS.md", "pattern": "x"},
        }), encoding="utf-8")
        # 用发布工具生成锁，保证与算法同源
        import subprocess
        subprocess.run(["python3", str(PACK / "scripts" / "pack_tool.py"), "lock",
                        "--dir", str(self.pack)], capture_output=True, check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_clean(self):
        self.assertTrue(skillpack.verify_lock(self.pack).ok)

    def test_tampered_file_detected(self):
        (self.pack / "rules" / "a.md").write_text("# tampered\n", encoding="utf-8")
        res = skillpack.verify_lock(self.pack)
        self.assertFalse(res.ok)
        self.assertTrue(any(p.startswith("hash_mismatch: rules/a.md") for p in res["problems"]),
                        res["problems"])

    def test_extra_unlocked_file_detected(self):
        (self.pack / "scripts" / "smuggled.py").write_text("x\n", encoding="utf-8")
        res = skillpack.verify_lock(self.pack)
        self.assertFalse(res.ok)
        self.assertTrue(any(p.startswith("lock_set_mismatch") for p in res["problems"]))

    def test_deleted_locked_file_detected(self):
        (self.pack / "templates" / "t.md").unlink()
        res = skillpack.verify_lock(self.pack)
        self.assertFalse(res.ok)
        self.assertTrue(any("lock_not_on_disk=['templates/t.md']" in p for p in res["problems"]),
                        res["problems"])

    def test_missing_lock(self):
        (self.pack / "skills-lock.json").unlink()
        res = skillpack.verify_lock(self.pack)
        self.assertFalse(res.ok)
        self.assertTrue(res["problems"][0].startswith("lock_missing"))

    def test_unparsable_lock(self):
        (self.pack / "skills-lock.json").write_text("{nope", encoding="utf-8")
        res = skillpack.verify_lock(self.pack)
        self.assertFalse(res.ok)
        self.assertTrue(res["problems"][0].startswith("lock_unparsable"))

    def test_partial_forgery_still_caught_by_digest(self):
        """只改锁里那一条 hash（改了文件也补了 hash）仍要被 pack_digest 抓到——
        这就是「逐文件 hash + 整包 digest」两道都必须存在的原因。"""
        (self.pack / "rules" / "a.md").write_text("# smuggled\n", encoding="utf-8")
        lock_path = self.pack / "skills-lock.json"
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        lock["files"]["rules/a.md"] = skillpack.file_sha256(self.pack / "rules" / "a.md")
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        res = skillpack.verify_lock(self.pack)
        self.assertFalse(res.ok, "digest 必须兜住局部伪造")
        self.assertTrue(any(p.startswith("pack_digest_mismatch") for p in res["problems"]),
                        res["problems"])

    def test_forged_single_hash_detected_even_without_digest_check(self):
        (self.pack / "rules" / "a.md").write_text("# tampered\n", encoding="utf-8")
        res = skillpack.verify_lock(self.pack)
        self.assertTrue(any(p.startswith("hash_mismatch: rules/a.md") for p in res["problems"]))


class Exclusions(unittest.TestCase):
    def test_pycache_and_ds_store_and_tests_not_in_set(self):
        tmp = Path(tempfile.mkdtemp(prefix="wp-exc-"))
        try:
            (tmp / "scripts" / "__pycache__").mkdir(parents=True)
            (tmp / "scripts" / "__pycache__" / "x.pyc").write_text("bytecode", encoding="utf-8")
            (tmp / "scripts" / ".DS_Store").write_text("ds", encoding="utf-8")
            (tmp / "tests").mkdir()
            (tmp / "tests" / "test_x.py").write_text("x", encoding="utf-8")
            (tmp / "SKILL.md").write_text("# s\n", encoding="utf-8")
            files = skillpack.locked_file_set(tmp)
            self.assertEqual(files, ["SKILL.md"], files)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Modes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-mode-"))
        self.dest = self.tmp / "W" / ".agents" / "skills" / "wikipara"

    def tearDown(self):
        import stat
        skillpack.chmod_writable(self.dest)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_install_copy_sets_readonly_bits(self):
        copied = skillpack.install_copy(PACK, self.dest)
        lock_mode = stat_mode(self.dest / "skills-lock.json")
        self.assertEqual(lock_mode, "444", "锁副本必须只读 444")
        self.assertEqual(stat_mode(self.dest), "555", "副本目录必须 555")
        self.assertEqual(stat_mode(self.dest / "scripts" / "maintenance.py"), "444")
        self.assertIn("skills-lock.json", copied)
        self.assertIn("SKILL.md", copied)

    def test_chmod_writable_roundtrip(self):
        skillpack.install_copy(PACK, self.dest)
        skillpack.chmod_writable(self.dest)
        self.assertEqual(stat_mode(self.dest), "755")
        self.assertEqual(stat_mode(self.dest / "scripts" / "maintenance.py"), "644")
        # 解锁后确实可写
        (self.dest / "SKILL.md").write_text("# writable now\n", encoding="utf-8")
        skillpack.chmod_readonly(self.dest)
        self.assertEqual(stat_mode(self.dest), "555")

    def test_reinstall_over_readonly_copy_works(self):
        """判据 3 的一半：只读副本上 install 重装必须仍可运行。"""
        skillpack.install_copy(PACK, self.dest)
        (self.dest / "rules" / "index-rules.md").chmod(0o444)
        second = skillpack.install_copy(PACK, self.dest)          # 不得 EACCES
        self.assertEqual(second, sorted([*skillpack.locked_file_set(PACK), "skills-lock.json"]))
        self.assertTrue(skillpack.verify_lock(self.dest, mode="runtime").ok)

    def test_install_copy_does_not_touch_other_paths(self):
        wroot = self.tmp / "W"
        (wroot / "notes").mkdir(parents=True)
        (wroot / "notes" / "keep.md").write_text("keep\n", encoding="utf-8")
        before = sorted(p.relative_to(wroot).as_posix() for p in wroot.rglob("*"))
        skillpack.install_copy(PACK, self.dest)
        after = sorted(p.relative_to(wroot).as_posix() for p in wroot.rglob("*"))
        self.assertTrue(set(before) <= set(after))
        new = [p for p in after if p not in before]
        allowed = {".agents", ".agents/skills", ".agents/skills/wikipara"}
        self.assertTrue(all(p in allowed or p.startswith(".agents/skills/wikipara/") for p in new),
                        new[:5])
        self.assertTrue(any(p.startswith(".agents/skills/wikipara/") for p in new))


def stat_mode(p: Path) -> str:
    import os
    return oct(os.stat(p).st_mode & 0o777)[2:]


if __name__ == "__main__":
    unittest.main()
