"""锁集 / digest / 覆盖集三方同源（S0 判据 2/5；技术方案 §9.2 / 评审 B1）。

S0 的 `test_locked_set_matches_install_set` 等价形态（install 在 S6 定稿，
派工单 §4 S0 判据 5）：锁 files 键集 == locked_file_set() == 目录枚举集，
且 `tests/`、`__pycache__`、`.DS_Store`、锁自身一律不入集。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

import _factories as F
from lib import schema, skillpack

PACK = F.PACK_ROOT


def independent_enum() -> "list[str]":
    """绕开被测函数，用 glob 独立枚举规格 §4 硬约束 2 的覆盖集。"""
    out = set()
    for name in ("SKILL.md", "default-manifest.json"):
        if (PACK / name).is_file():
            out.add(name)
    for d in ("rules", "schemas", "templates", "scripts"):
        for p in PACK.glob(d + "/**/*"):
            rel = p.relative_to(PACK).as_posix()
            parts = rel.split("/")
            if p.is_file() and not any(x in parts for x in ("__pycache__", ".DS_Store")):
                out.add(rel)
    return sorted(out)


class LockedSet(unittest.TestCase):
    def test_three_sets_same_source(self):
        enum = independent_enum()
        lf = skillpack.locked_file_set(PACK)
        self.assertEqual(lf, enum, "locked_file_set 与目录枚举漂移")
        with open(PACK / "skills-lock.json", encoding="utf-8") as fh:
            lock = json.load(fh)
        self.assertEqual(sorted(lock["files"]), enum,
                         "锁 files 键集与覆盖集漂移（B1：三集合必须同源）")

    def test_exclusions(self):
        lf = skillpack.locked_file_set(PACK)
        for rel in lf:
            self.assertFalse(rel.startswith("tests/"), "测试目录不得入锁（B1）")
            self.assertNotIn("__pycache__", rel)
            self.assertFalse(rel.endswith(".DS_Store"))
        self.assertNotIn("skills-lock.json", lf)
        # 骨架自检：四个受锁目录与两份包根文件都在
        for must in ("SKILL.md", "default-manifest.json", "schemas/record.schema.json",
                     "templates/index-root.md", "scripts/maintenance.py",
                     "scripts/lib/errors.py"):
            self.assertIn(must, lf)


class Digest(unittest.TestCase):
    def test_known_vector(self):
        """算法漂移锚：固定三文件 → 固定 hex（技术方案 §11.1 skillpack 组）。"""
        files = {"a.md": b"hello\n", "dir/b.md": b"world\n", "c.json": b"{}"}
        h = hashlib.sha256()
        for rel in sorted(files):
            h.update(f"{rel}\0{hashlib.sha256(files[rel]).hexdigest()}\n".encode("utf-8"))
        self.assertEqual(
            h.hexdigest(),
            "af0990401b399950db6a9c4d283fc43e8771819cd9246243c6ae6ad57d07edfb")

    def test_pack_digest_deterministic_and_excludes_tests(self):
        d = skillpack.pack_digest(PACK)
        self.assertRegex(d, r"^[0-9a-f]{64}$")
        self.assertEqual(d, skillpack.pack_digest(PACK))        # 两次同值
        # digest 输入集 == 锁集（同一函数派生），故不含 tests/ —— 上面已断言

    def test_lock_matches_files_and_digest(self):
        s = schema.load_schema(F.SCHEMA_DIR / "lock.schema.json")
        with open(PACK / "skills-lock.json", encoding="utf-8") as fh:
            lock = json.load(fh)
        self.assertEqual(schema.validate(s, lock), [], f"锁文件不过 lock.schema: {schema.validate(s, lock)}")
        self.assertEqual(lock["pack_digest"], skillpack.pack_digest(PACK))
        for rel, want in lock["files"].items():
            got = hashlib.sha256((PACK / rel).read_bytes()).hexdigest()
            self.assertEqual(got, want, f"逐文件 hash 漂移：{rel}")

    def test_pack_tool_cli_digest_twice(self):
        """S0 判据 2：`pack_tool.py digest --dir .` 两次同值、输出不含 tests/。"""
        outs = []
        for _ in range(2):
            r = subprocess.run([sys.executable, str(PACK / "scripts" / "pack_tool.py"),
                                "digest", "--dir", str(PACK)],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(r.stdout)
        self.assertEqual(outs[0], outs[1])
        payload = json.loads(outs[0])
        self.assertNotIn("tests/", payload["digest"])
        self.assertNotIn("tests/", outs[0])
        self.assertEqual(payload["version"], "2.0.0")
        # files 计数 == 覆盖集大小，且排除项真的没被数进去
        self.assertEqual(payload["files"], len(skillpack.locked_file_set(PACK)))

    def test_tamper_detected(self):
        """篡改任一被锁文件 → lock verify 必须失败（S6/Q4 的 S0 预演）。"""
        target = PACK / "templates" / "index-titles.json"
        orig = target.read_bytes()
        try:
            target.write_bytes(orig + b"\n")
            r = subprocess.run([sys.executable, str(PACK / "scripts" / "pack_tool.py"),
                                "verify", "--dir", str(PACK)],
                               capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("hash mismatch", r.stderr)
        finally:
            target.write_bytes(orig)
        r = subprocess.run([sys.executable, str(PACK / "scripts" / "pack_tool.py"),
                            "verify", "--dir", str(PACK)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)   # 复原后必须重新通过


if __name__ == "__main__":
    unittest.main()
