"""default-manifest.json 数据契约（S0 判据 2/4；规格 §15.2 / 技术方案 §3.4 / R9+R10）。"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import _factories as F
from lib import schema


def load_manifest():
    with open(F.PACK_ROOT / "default-manifest.json", encoding="utf-8") as fh:
        return json.load(fh)


class ManifestContract(unittest.TestCase):
    def test_passes_own_schema(self):
        s = schema.load_schema(F.SCHEMA_DIR / "manifest.schema.json")
        self.assertEqual(schema.validate(s, load_manifest()), [])

    def test_version_pins(self):
        m = load_manifest()
        self.assertEqual(m["skill_version"], "2.0.0")        # R10 定案
        self.assertEqual(m["manifest_version"], 1)
        self.assertEqual(m["skill"], "wikipara")

    def test_knowledge_roots(self):
        # R9 定案：知识层 = raw/notes + raw/projects；wiki 不做知识层
        self.assertEqual(load_manifest()["knowledge_roots"], ["raw/notes", "raw/projects"])

    def test_seven_raw_partitions_and_aihome_children(self):
        m = load_manifest()
        dirs = {d["path"]: d for d in m["directories"]}
        for part in ("inbox", "notes", "projects", "archive", "assets", "secret", "AIHome"):
            self.assertIn(f"raw/{part}", dirs, f"缺 raw 分区 {part}")
        self.assertTrue(dirs["raw/AIHome/Roles"]["index"], "Roles 必须带 index")
        self.assertTrue(dirs["raw/AIHome/Cron-Tasks"]["index"], "Cron-Tasks 必须带 index")

    def test_secret_index_is_optional_not_required(self):
        # 规格 §3/§15.2（V2.6 B6）：raw/secret/index.md 若存在则检查，缺失不判不合规，
        # 且不计入必需、不参与 auto-apply。
        m = load_manifest()
        dirs = {d["path"]: d for d in m["directories"]}
        self.assertEqual(dirs["raw/secret"]["index"], "optional")
        self.assertIn("raw/secret/index.md", m["optional_files"])
        self.assertNotIn("raw/secret/index.md", m["required_files"])
        self.assertIn("raw/secret/index.md", m["auto_apply_exclude"])

    def test_required_files_and_blacklist_and_exempt(self):
        m = load_manifest()
        self.assertEqual(sorted(m["required_files"]), sorted(["AGENTS.md", "index.md"]))
        for needle in ("system", "docs/rules", "raw/**/schema", "raw/**/templates",
                       "raw/**/scripts", "runs", "maintenance-log.md", "acceptance-*.md"):
            self.assertIn(needle, m["forbidden"])
        self.assertEqual(m["exempt"], [".agents/skills/**"])
        self.assertEqual(m["declaration"]["file"], "AGENTS.md")
        re.compile(m["declaration"]["pattern"])

    def test_manifest_version_bumped_together(self):
        # §3.4：清单只能「改清单 + 升版本」，不得只改清单不升版本。
        # S0 锚点：manifest_version 与 skill_version 同步演进（发布流程在 S9 收口，
        # 这条先钉住「两者都是整数/semver 且同时出现在锁与 manifest」）。
        m = load_manifest()
        lock_path = F.PACK_ROOT / "skills-lock.json"
        self.assertTrue(lock_path.is_file(), "skills-lock.json 应由 pack_tool.py lock 生成")
        with open(lock_path, encoding="utf-8") as fh:
            lock = json.load(fh)
        self.assertEqual(lock["version"], m["skill_version"])


if __name__ == "__main__":
    unittest.main()
