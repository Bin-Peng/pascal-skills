"""create_vault.py（S1 判据 1；规格 §9 / 技术方案 §9.5）。"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _factories as F
from lib import indexing

PACK = F.PACK_ROOT
CLI = PACK / "scripts" / "create_vault.py"


def run_create(*argv):
    return subprocess.run([sys.executable, str(CLI), *argv], capture_output=True, text=True)


class CreateVault(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-cv-"))
        self.vault = self.tmp / "W"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_minimal_shape_no_system(self):
        r = run_create("--vault", str(self.vault))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.vault / "system").exists(), "新模型无 system/")
        self.assertFalse((self.vault / "scripts").exists())
        for part in ("inbox", "notes", "projects", "archive", "assets", "AIHome"):
            self.assertTrue((self.vault / "raw" / part / "index.md").is_file(), part)
        self.assertTrue((self.vault / "raw" / "AIHome" / "Roles" / "index.md").is_file())
        self.assertTrue((self.vault / "raw" / "AIHome" / "Cron-Tasks" / "index.md").is_file())
        self.assertFalse((self.vault / "raw" / "secret" / "index.md").exists(),
                         "raw/secret/index.md 默认不生成（可选文件）")
        self.assertTrue((self.vault / "raw" / "secret").is_dir())
        self.assertTrue((self.vault / "index.md").is_file())
        self.assertTrue((self.vault / "wiki" / "index.md").is_file())
        self.assertTrue((self.vault / "AGENTS.md").is_file())

    def test_agents_declaration_matches_manifest_pattern(self):
        self.assertEqual(run_create("--vault", str(self.vault)).returncode, 0)
        manifest = json.loads((PACK / "default-manifest.json").read_text(encoding="utf-8"))
        pattern = manifest["declaration"]["pattern"]
        text = (self.vault / "AGENTS.md").read_text(encoding="utf-8")
        m = re.search(pattern, text)
        self.assertIsNotNone(m, "AGENTS.md 必须有可机读版本声明行（R11）")
        self.assertEqual(m.group(1), manifest["skill_version"])

    def test_check_clean_after_create(self):
        self.assertEqual(run_create("--vault", str(self.vault)).returncode, 0)
        r = indexing.check(self.vault)
        self.assertTrue(r.ok, f"missing={r.missing} stale={r.stale}")
        self.assertEqual(r.secret_missing, ["raw/secret/index.md"])

    def test_snapshot_sha256_matches_lint_convention(self):
        self.assertEqual(run_create("--vault", str(self.vault), "--with-snapshot").returncode, 0)
        p = self.vault / "raw" / "notes" / "Immutable-Snapshot.md"
        text = p.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        fm, body = text.split("\n---\n", 1)
        want = hashlib.sha256(body.lstrip("\n").encode("utf-8")).hexdigest()
        self.assertIn(f"sha256: {want}", fm)
        self.assertIn("retention: immutable", fm)

    def test_refuses_non_empty_dir(self):
        self.vault.mkdir(parents=True)
        (self.vault / "x.md").write_text("x")
        r = run_create("--vault", str(self.vault))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((self.vault / "AGENTS.md").exists())

    def test_relative_vault_refused(self):
        r = run_create("--vault", "W")
        self.assertEqual(r.returncode, 2)

    def test_no_index_flag(self):
        self.assertEqual(run_create("--vault", str(self.vault), "--no-index").returncode, 0)
        self.assertFalse((self.vault / "index.md").exists())
        self.assertTrue((self.vault / "AGENTS.md").is_file())

    def test_variant_second_heterogeneous(self):
        r = run_create("--vault", str(self.vault), "--variant", "second",
                       "--with-snapshot")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.vault / "system").exists())
        self.assertTrue((self.vault / "raw" / "notes" / "Learning" / "index.md").is_file())
        self.assertTrue((self.vault / "raw" / "projects" / "Alpha" / "index.md").is_file())
        self.assertTrue((self.vault / "wiki" / "Old-Notes.md").is_file())
        self.assertTrue(indexing.check(self.vault).ok)

    def test_version_override(self):
        self.assertEqual(run_create("--vault", str(self.vault), "--version", "2.1.0").returncode, 0)
        self.assertIn("version=2.1.0",
                      (self.vault / "AGENTS.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
