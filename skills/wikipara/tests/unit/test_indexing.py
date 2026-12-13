"""lib/indexing.py + update_indexes.py（S1 判据 2–5；技术方案 §7）。

钉住的不变式：
  - raw/secret/index.md 永不重建（三层拦截的前两层；字节 + mtime 不变）；
  - 重建幂等（第二次零改动）；
  - `--path` 只收窄指定子树（目录）或指定文件的所在目录；
  - 标题覆盖表来自 templates/index-titles.json（唯一来源）；
  - 模块级不留 vault 根常量；旧脚本的 secret chmod 副作用已删除。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _factories as F
from lib import indexing

PACK = F.PACK_ROOT
CLI = PACK / "scripts" / "update_indexes.py"


def mk_vault(root: Path) -> Path:
    for rel in ("raw/inbox", "raw/notes", "raw/projects", "raw/archive", "raw/assets",
                "raw/secret", "raw/AIHome/Roles", "raw/AIHome/Cron-Tasks", "wiki"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root


class IndexEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-idx-"))
        self.vault = mk_vault(self.tmp / "W")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_excludes_secret_and_inbox(self):
        dirs = {p.relative_to(self.vault).as_posix() for p in indexing.scan(self.vault)}
        self.assertNotIn("raw/secret", dirs)
        self.assertFalse(any(d.startswith("raw/secret/") for d in dirs))
        self.assertNotIn("raw/inbox", dirs)
        self.assertNotIn("raw/inbox/Unsorted", dirs)
        self.assertIn("raw", dirs)
        self.assertIn("raw/notes", dirs)
        self.assertIn("wiki", dirs)
        self.assertIn(".", dirs)

    def test_rebuild_creates_indexes_and_never_secret(self):
        changed = indexing.rebuild(self.vault)
        self.assertIn("index.md", changed)
        self.assertIn("raw/notes/index.md", changed)
        self.assertFalse((self.vault / "raw" / "secret" / "index.md").exists())
        self.assertTrue((self.vault / "raw" / "AIHome" / "Roles" / "index.md").is_file())
        for d in ("notes", "projects", "archive", "assets", "AIHome"):
            self.assertTrue((self.vault / "raw" / d / "index.md").is_file(), d)
        # raw/inbox 自己不索引
        self.assertFalse((self.vault / "raw" / "inbox" / "index.md").exists())

    def test_rebuild_idempotent(self):
        indexing.rebuild(self.vault)
        before = {p: p.read_bytes() for p in self.vault.rglob("index.md")}
        again = indexing.rebuild(self.vault)
        self.assertEqual(again, [])
        after = {p: p.read_bytes() for p in self.vault.rglob("index.md")}
        self.assertEqual(before, after)

    def test_check_missing_then_stale(self):
        r = indexing.check(self.vault)
        self.assertFalse(r.ok)
        self.assertIn("raw/notes/index.md", r.missing)
        indexing.rebuild(self.vault)
        self.assertTrue(indexing.check(self.vault).ok)
        p = self.vault / "raw" / "notes" / "index.md"
        p.write_text("# broken\n", encoding="utf-8")
        r = indexing.check(self.vault)
        self.assertFalse(r.ok)
        self.assertIn("raw/notes/index.md", r.stale)

    def test_secret_index_advisory_and_untouched(self):
        indexing.rebuild(self.vault)
        secret_index = self.vault / "raw" / "secret" / "index.md"
        secret_index.write_text("# Secret Index\n\nhand-written\n", encoding="utf-8")
        st = secret_index.stat()
        r = indexing.check(self.vault)
        self.assertTrue(r.ok, "secret 的 missing/stale 不得让整体失败")
        self.assertEqual(r.secret_stale, ["raw/secret/index.md"])
        self.assertEqual(r.as_dict()["secret_index"]["tier"], "pending-approval/advisory")
        indexing.rebuild(self.vault)
        self.assertEqual(secret_index.read_bytes(), b"# Secret Index\n\nhand-written\n")
        self.assertEqual(secret_index.stat().st_mtime_ns, st.st_mtime_ns,
                         "raw/secret/index.md 的 mtime 也必须不变")
        # 缺失时同理：只进 secret_index.missing
        secret_index.unlink()
        r2 = indexing.check(self.vault)
        self.assertTrue(r2.ok)
        self.assertEqual(r2.secret_missing, ["raw/secret/index.md"])
        indexing.rebuild(self.vault)
        self.assertFalse(secret_index.exists(), "auto-apply 不得创建 raw/secret/index.md")

    def test_write_index_guard(self):
        with self.assertRaises(indexing.ProgrammingError):
            indexing.write_index(self.vault, self.vault / "raw" / "secret", "# x\n")

    def test_titles_from_templates(self):
        indexing.rebuild(self.vault)
        self.assertTrue((self.vault / "index.md").read_text(encoding="utf-8").startswith("# Index\n"))
        h1 = (self.vault / "raw" / "notes" / "index.md").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(h1, "# Notes Index")
        h1_roles = (self.vault / "raw" / "AIHome" / "Roles" / "index.md").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(h1_roles, "# Roles Index")

    def test_render_deterministic(self):
        self.assertEqual(indexing.render(self.vault, self.vault / "raw" / "notes"),
                         indexing.render(self.vault, self.vault / "raw" / "notes"))

    def test_path_scope_directory(self):
        indexing.rebuild(self.vault)
        proj = self.vault / "raw" / "projects" / "index.md"
        proj_before = proj.read_bytes()
        (self.vault / "raw" / "notes" / "new-note.md").write_text("# n\n", encoding="utf-8")
        changed = indexing.rebuild(self.vault, ["raw/notes"])
        self.assertIn("raw/notes/index.md", changed)
        self.assertNotIn("raw/projects/index.md", changed)
        self.assertEqual(proj.read_bytes(), proj_before, "--path 不得改写子树外的 index")
        # 全库重建也只动受影响的那个 index（内容相同时 changed 恒为空）
        self.assertNotIn("raw/projects/index.md", indexing.rebuild(self.vault))

    def test_path_scope_file_updates_parent(self):
        indexing.rebuild(self.vault)
        note = self.vault / "raw" / "notes" / "a.md"
        note.write_text("# a\n", encoding="utf-8")
        changed = indexing.rebuild(self.vault, ["raw/notes/a.md"])
        self.assertEqual(changed, ["raw/notes/index.md"])

    def test_no_module_level_vault_root_and_no_secret_chmod(self):
        src = (PACK / "scripts" / "lib" / "indexing.py").read_text(encoding="utf-8")
        self.assertNotIn("ROOT = ", src)
        self.assertNotIn("chmod(", src)
        cli = CLI.read_text(encoding="utf-8")
        self.assertNotIn("ROOT = ", cli)
        self.assertNotIn("chmod(", cli)


class UpdateIndexesCli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-idxcli-"))
        self.vault = mk_vault(self.tmp / "W")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        return subprocess.run([sys.executable, str(CLI), "--vault", str(self.vault), *argv],
                              capture_output=True, text=True)

    def test_check_zero_then_break_returns_one(self):
        indexing.rebuild(self.vault)
        r = self.run_cli("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("indexes checked=", r.stdout)
        (self.vault / "raw" / "notes" / "index.md").write_text("# broken\n", encoding="utf-8")
        r = self.run_cli("--check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("STALE raw/notes/index.md", r.stdout)

    def test_missing_reported(self):
        r = self.run_cli("--check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("MISSING raw/notes/index.md", r.stdout)

    def test_check_json_secret_field(self):
        indexing.rebuild(self.vault)
        (self.vault / "raw" / "secret" / "index.md").write_text("# s\n", encoding="utf-8")
        r = self.run_cli("--check", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        import json
        payload = json.loads(r.stdout)
        self.assertEqual(payload["secret_index"]["stale"], ["raw/secret/index.md"])
        self.assertEqual(payload["stale"], [])

    def test_write_mode_twice_and_bad_path(self):
        r = self.run_cli()
        self.assertEqual(r.returncode, 0)
        self.assertIn("indexes updated=", r.stdout)
        indexing.rebuild(self.vault)
        r = self.run_cli("--path", "raw/notes")
        self.assertEqual(r.returncode, 0, r.stderr)
        bad = self.run_cli("--path", "../escape")
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
