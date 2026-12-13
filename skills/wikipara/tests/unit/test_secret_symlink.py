"""D-1 · 符号链接不得成为读 `raw/secret` 的后门（安全不变式，测试报告 §5 D-1）。

三种形态都必须**不读、不产出含内容的 finding**：
  ① 文件级：`raw/notes/leak.md` → `raw/secret/canary.md`
  ② 库根级：`<W>/leak.md` → `raw/secret/canary.md`
  ③ 目录级：`raw/notes/dirlink` → `raw/secret`（目录符号链接）
另外断言：apply 跑完后 `<ER>` 里的记录与日志都不含 secret 正文片段。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import indexing, paths as paths_mod, skillpack

PACK = V.PACK
MARK = "SECRET-LEAK-MARK-9f3a"
LINKTARGET = "秘密页-LEAK-TARGET"


def plant_secret(w: Path) -> Path:
    secret = w / "raw" / "secret" / "canary.md"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text(
        f"---\ntitle: canary\n---\n{MARK}\n\n见 [[{LINKTARGET}]]\n", encoding="utf-8")
    return secret


class ThreeShapes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-link-"))
        self.w = V.build()
        self.secret = plant_secret(self.w)
        self.er = self.tmp / "ER"

    def tearDown(self):
        skillpack.rmtree_writable(self.tmp)
        skillpack.rmtree_writable(self.w)

    def _links(self) -> None:
        (self.w / "raw" / "notes" / "leak.md").symlink_to("../secret/canary.md")
        (self.w / "leak-root.md").symlink_to("raw/secret/canary.md")
        (self.w / "raw" / "notes" / "dirlink").symlink_to("../secret")

    def test_walk_never_reaches_secret_through_links(self):
        self._links()
        for probe in ("raw/notes/leak.md", "leak-root.md", "raw/notes/dirlink"):
            self.assertTrue(paths_mod.resolves_into_secret(self.w, self.w / probe), probe)

    def test_lint_reads_nothing_from_secret(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "lc_under_test", PACK / "scripts" / "lint_content.py")
        lc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lc)
        self._links()
        files = [p.relative_to(self.w).as_posix() for p in lc.walk_md(self.w)]
        for bad in ("raw/notes/leak.md", "leak-root.md", "raw/secret/canary.md"):
            self.assertNotIn(bad, files)
        findings = lc.lint(self.w, roots=("raw/notes", "raw/projects"))
        blob = json.dumps(findings, ensure_ascii=False)
        self.assertNotIn(MARK, blob)
        self.assertNotIn(LINKTARGET, blob)
        for f in findings:
            self.assertNotIn("leak", f["path"], f)

    def test_read_text_guard_refuses_direct_read(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "lc_guard", PACK / "scripts" / "lint_content.py")
        lc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lc)
        with self.assertRaises(RuntimeError):
            lc.read_text(self.secret)
        with self.assertRaises(RuntimeError):
            lc.read_text(self.w / "raw" / "secret" / "canary.md")

    def test_indexing_does_not_index_links_into_secret(self):
        self._links()
        dirs = [p.relative_to(self.w).as_posix() for p in indexing.scan(self.w)]
        self.assertNotIn("raw/secret", dirs)
        self.assertFalse([d for d in dirs if "dirlink" in d], dirs)
        changed = indexing.rebuild(self.w)
        index_text = (self.w / "raw" / "notes" / "index.md").read_text(encoding="utf-8")
        self.assertNotIn("leak.md", index_text, "指向 secret 的链接不该被写进索引")
        self.assertFalse([c for c in changed if "leak" in c], changed)

    def test_apply_records_contain_no_secret_fragment(self):
        self._links()
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "links")
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.er), "--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(MARK, r.stdout)
        self.assertNotIn(LINKTARGET, r.stdout)
        for f in self.er.rglob("*"):
            if f.is_file() and ".git" not in f.parts:
                text = f.read_text(encoding="utf-8", errors="ignore")
                self.assertNotIn(MARK, text, f"{f} 泄漏了 secret 正文")
                self.assertNotIn(LINKTARGET, text, f"{f} 泄漏了 secret 正文片段")
        rec = json.loads(r.stdout)
        blob = json.dumps(rec, ensure_ascii=False)
        self.assertNotIn(MARK, blob)
        self.assertNotIn(LINKTARGET, blob)
        # 路径级候选是规格 §5 要求的（只登记路径、不读内容）；断言它们只带路径与固定说明
        for c in rec["candidates"]:
            if c["target"].startswith("raw/secret/"):
                self.assertEqual(c["tier"], "pending-approval/advisory")
                self.assertNotIn(MARK, c["detail"])
                self.assertNotIn(LINKTARGET, c["detail"])

    def test_plan_and_lint_cli_leak_nothing(self):
        self._links()
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "links")
        r = V.lint(self.w, "--json")
        self.assertNotIn(MARK, r.stdout)
        self.assertNotIn(LINKTARGET, r.stdout)
        p = V.plan(self.w, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(MARK, p.stdout)
        self.assertNotIn(LINKTARGET, p.stdout)


class SecretAreaLstatOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-link2-"))
        self.w = V.build()
        self.secret = plant_secret(self.w)
        self.er = self.tmp / "ER"

    def tearDown(self):
        skillpack.rmtree_writable(self.tmp)
        skillpack.rmtree_writable(self.w)

    def test_symlink_inside_secret_is_lstat_only(self):
        """secret 区内的 symlink（指向区外）也只登记路径，不解析目标、不读目标内容。"""
        outside = self.tmp / "outside.md"
        outside.write_text(f"{MARK}\n", encoding="utf-8")
        (self.w / "raw" / "secret" / "inside-link.md").symlink_to(outside)
        from lib import candidates
        cands = candidates.secret_candidates(self.w)
        targets = {c.target for c in cands}
        self.assertIn("raw/secret/inside-link.md", targets)
        blob = json.dumps([c.as_dict() for c in cands], ensure_ascii=False)
        self.assertNotIn(MARK, blob)
        self.assertNotIn(str(outside), blob, "secret 内的 symlink 不得被解析出目标路径")


if __name__ == "__main__":
    unittest.main()
