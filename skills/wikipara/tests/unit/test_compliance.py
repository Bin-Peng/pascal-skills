"""lib/compliance.py（技术方案 §11.1 compliance 组；S9 补齐，此前散在 pipeline 用例里）。

覆盖：形态检查、具名路径黑名单、`.agents/skills/**` 豁免、声明解析、
清单差异（可选扩展不计、`raw/secret/index.md` 不计）、version_drift 判定。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import compliance, skillpack
from lib.errors import Refused

PACK = V.PACK


class _Ctx:
    def __init__(self, vault, pack=PACK):
        self.vault = vault
        self.pack = pack
        self.er = None
        self.head_before = None
        self.run_id = ""
        self.record_paths: "list[str]" = []


class Shape(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-comp-"))
        self.w = V.build(install=True)
        self.manifest = compliance.load_manifest(PACK)

    def tearDown(self):
        skillpack.rmtree_writable(self.tmp)
        skillpack.rmtree_writable(self.w)

    def test_pass_on_created_vault(self):
        compliance.check_shape(self.w, self.manifest)      # 不抛

    def test_missing_agents_md(self):
        (self.w / "AGENTS.md").unlink()
        with self.assertRaises(Refused) as cm:
            compliance.check_shape(self.w, self.manifest)
        self.assertEqual(cm.exception.reason, "not_compliant_vault")

    def test_missing_root_index(self):
        (self.w / "index.md").unlink()
        with self.assertRaises(Refused):
            compliance.check_shape(self.w, self.manifest)

    def test_missing_partition(self):
        skillpack.chmod_writable(skillpack.runtime_copy(self.w))
        shutil.rmtree(self.w / "raw" / "AIHome" / "Roles")
        with self.assertRaises(Refused) as cm:
            compliance.check_shape(self.w, self.manifest)
        self.assertIn("raw/AIHome/Roles", str(cm.exception))

    def test_blacklist_named_paths(self):
        for rel in ("system", "docs/rules", "scripts", "runs"):
            (self.w / rel).mkdir(parents=True, exist_ok=True)
        (self.w / "maintenance-log.md").write_text("x\n", encoding="utf-8")
        (self.w / "acceptance-20251213.md").write_text("x\n", encoding="utf-8")
        (self.w / "raw" / "notes" / "templates").mkdir()
        with self.assertRaises(Refused) as cm:
            compliance.check_shape(self.w, self.manifest)
        self.assertEqual(cm.exception.reason, "forbidden_path")
        hits = str(cm.exception)
        for needle in ("system", "docs/rules", "scripts", "runs", "maintenance-log.md",
                       "acceptance-20251213.md", "templates"):
            self.assertIn(needle, hits, needle)

    def test_dotagents_skills_exempt(self):
        c = self.w / ".agents" / "skills" / "community"
        (c / "scripts").mkdir(parents=True)
        (c / "references").mkdir(parents=True)
        (c / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
        (self.w / "system").mkdir()          # 黑名单仍然生效，豁免只覆盖 .agents 子树
        with self.assertRaises(Refused) as cm:
            compliance.check_shape(self.w, self.manifest)
        self.assertNotIn(".agents", str(cm.exception))
        self.assertIn("system", str(cm.exception))

    def test_project_topic_dirs_are_not_checked(self):
        (self.w / "raw" / "notes" / "Learning" / "deep").mkdir(parents=True)
        (self.w / "raw" / "projects" / "Alpha").mkdir()
        compliance.check_shape(self.w, self.manifest)      # 不抛：可选扩展不违规


class Declaration(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.manifest = compliance.load_manifest(PACK)

    def tearDown(self):
        skillpack.rmtree_writable(self.w)

    def test_parses(self):
        self.assertEqual(compliance.declared_version(self.w, self.manifest), "2.0.0")

    def test_missing_file(self):
        (self.w / "AGENTS.md").unlink()
        self.assertIsNone(compliance.declared_version(self.w, self.manifest))

    def test_garbled_version(self):
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=x.y"), encoding="utf-8")
        self.assertIsNone(compliance.declared_version(self.w, self.manifest))


class ManifestDiff(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.manifest = compliance.load_manifest(PACK)

    def tearDown(self):
        skillpack.rmtree_writable(self.w)

    def test_clean_vault_has_no_diff(self):
        self.assertEqual(compliance.manifest_diff(self.w, self.manifest), [])

    def test_missing_dir_and_index_counted(self):
        (self.w / "raw" / "notes" / "index.md").unlink()
        shutil.rmtree(self.w / "raw" / "archive")
        diffs = compliance.manifest_diff(self.w, self.manifest)
        self.assertIn("missing-index:raw/notes/index.md", diffs)
        self.assertIn("missing-dir:raw/archive", diffs)

    def test_optional_extensions_not_counted(self):
        (self.w / "raw" / "notes" / "Learning").mkdir()
        (self.w / "docs" / "team-notes").mkdir(parents=True)
        self.assertEqual(compliance.manifest_diff(self.w, self.manifest), [],
                         "不在默认清单里的扩展不得算差异（规格 §15.3）")

    def test_secret_index_absence_not_counted(self):
        self.assertFalse((self.w / "raw" / "secret" / "index.md").exists())
        self.assertEqual(compliance.manifest_diff(self.w, self.manifest), [])


class VersionConsistency(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.ctx = _Ctx(self.w)
        self.manifest = compliance.load_manifest(PACK)

    def tearDown(self):
        skillpack.rmtree_writable(self.w)

    def set_declared(self, version: str) -> None:
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", f"version={version}"), encoding="utf-8")

    def test_same_version_no_drift(self):
        self.assertFalse(compliance.check_version(self.ctx, self.w, PACK, self.manifest))

    def test_different_version_without_diff_flags_drift(self):
        self.set_declared("1.9.0")
        self.assertTrue(compliance.check_version(self.ctx, self.w, PACK, self.manifest),
                        "声明≠执行且清单无差异 → 放行并标注 version_drift")

    def test_different_version_with_diff_refuses(self):
        self.set_declared("1.9.0")
        (self.w / "raw" / "notes" / "index.md").unlink()
        with self.assertRaises(Refused) as cm:
            compliance.check_version(self.ctx, self.w, PACK, self.manifest)
        self.assertEqual(cm.exception.reason, "version_mismatch")

    def test_ahead_refuses(self):
        self.set_declared("9.9.9")
        with self.assertRaises(Refused) as cm:
            compliance.check_version(self.ctx, self.w, PACK, self.manifest)
        self.assertEqual(cm.exception.reason, "version_ahead")

    def test_unparsable_refuses(self):
        self.set_declared("x.y")
        with self.assertRaises(Refused) as cm:
            compliance.check_version(self.ctx, self.w, PACK, self.manifest)
        self.assertEqual(cm.exception.reason, "declaration_unparsable")


class Semver(unittest.TestCase):
    def test_ordering(self):
        self.assertGreater(compliance.semver("2.0.0"), compliance.semver("1.9.9"))
        self.assertEqual(compliance.semver("2.0.0"), compliance.semver("2.0.0"))

    def test_bad_inputs_refuse(self):
        for raw in ("", "2.0", "x.y.z", "2.0.0.1", None):
            with self.subTest(raw=raw):
                with self.assertRaises(Refused):
                    compliance.semver(raw or "")


if __name__ == "__main__":
    unittest.main()
