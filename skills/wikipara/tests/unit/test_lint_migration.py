"""lint_content.py 移植（S2 判据 1–4；技术方案 §8 / 规格 §5）。

钉住：json 三键形状、hash 类 ERROR 保留、root-layout 只允许 {raw,wiki} 且
`.agents/skills/**` 豁免、R9 知识层口径（raw/notes+raw/projects 参与页面类检查、
wiki 只做导航一致性）、raw/secret 全程不读。
"""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

import _factories  # noqa: F401  (sys.path)
import _vaultfix as V
import lint_content


class LintShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = V.build()

    @classmethod
    def tearDownClass(cls):
        V.cleanup(cls.w)

    def test_json_three_keys(self):
        r = V.lint(self.w, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertIsInstance(payload["errors"], int)
        self.assertIsInstance(payload["warnings"], int)
        self.assertIsInstance(payload["findings"], list)
        self.assertEqual(len(payload["findings"]), payload["findings_count"])

    def test_categories_subset_of_registry(self):
        payload = json.loads(V.lint(self.w, "--json").stdout)
        for f in payload["findings"]:
            self.assertIn(f["category"], lint_content.CATEGORY_REGISTRY)
        self.assertTrue(set(payload["categories"]) <= set(lint_content.CATEGORY_REGISTRY))

    def test_hash_is_registered_as_kill_condition(self):
        reg = lint_content.CATEGORY_REGISTRY["hash"]
        self.assertEqual(reg["default_sev"], "ERROR")
        self.assertTrue(reg.get("kill_condition"))

    def test_unknown_category_cli_is_refused(self):
        r = V.lint(self.w, "--check", "no-such-category")
        self.assertEqual(r.returncode, 2, r.stderr)


class HashCategory(unittest.TestCase):
    def setUp(self):
        self.w = V.build()

    def tearDown(self):
        V.cleanup(self.w)

    def test_tampered_snapshot_is_hash_error_and_exit_one(self):
        snap = self.w / "raw" / "notes" / "Immutable-Snapshot.md"
        snap.write_text(snap.read_text(encoding="utf-8") + "\n<!-- tampered -->\n",
                        encoding="utf-8")
        r = V.lint(self.w, "--json")
        self.assertEqual(r.returncode, 1, r.stderr)
        payload = json.loads(r.stdout)
        hash_findings = [f for f in payload["findings"] if f["category"] == "hash"]
        self.assertEqual(len(hash_findings), 1)
        self.assertEqual(hash_findings[0]["severity"], "ERROR")
        self.assertGreaterEqual(payload["errors"], 1)


class RootLayout(unittest.TestCase):
    def setUp(self):
        self.w = V.build()

    def tearDown(self):
        V.cleanup(self.w)

    def test_system_dir_is_error(self):
        (self.w / "system" / "rules").mkdir(parents=True)
        (self.w / "system" / "rules" / "x.md").write_text("# x\n", encoding="utf-8")
        r = V.lint(self.w, "--json")
        self.assertEqual(r.returncode, 1)
        cats = [(f["category"], f["severity"]) for f in json.loads(r.stdout)["findings"]]
        self.assertIn(("root-layout", "ERROR"), cats)

    def test_community_skill_scripts_exempt(self):
        d = self.w / ".agents" / "skills" / "some-community-skill" / "scripts"
        d.mkdir(parents=True)
        (d / "tool.py").write_text("print(1)\n", encoding="utf-8")
        (d.parent / "SKILL.md").write_text("# community skill\n", encoding="utf-8")
        r = V.lint(self.w, "--json")
        payload = json.loads(r.stdout)
        self.assertFalse([f for f in payload["findings"] if ".agents" in f["path"]],
                         "`.agents/skills/**` 必须整棵豁免（规格 §3 D5）")
        self.assertEqual(payload["errors"], 0)


class R9KnowledgeRoots(unittest.TestCase):
    def setUp(self):
        self.w = V.build()

    def tearDown(self):
        V.cleanup(self.w)

    def test_long_page_checked_in_knowledge_roots_only(self):
        long_raw = self.w / "raw" / "notes" / "Long-Note.md"
        long_raw.write_text("# Long\n\n" + "\n".join(f"line {i}" for i in range(250)),
                            encoding="utf-8")
        long_wiki = self.w / "wiki" / "Long-Compat.md"
        long_wiki.write_text("# Long compat\n\n" + "\n".join(f"line {i}" for i in range(250)),
                             encoding="utf-8")
        r = V.lint(self.w, "--json")
        payload = json.loads(r.stdout)
        paths = {f["path"] for f in payload["findings"] if f["category"] == "long"}
        self.assertIn("raw/notes/Long-Note.md", paths)
        self.assertNotIn("wiki/Long-Compat.md", paths, "wiki 不参与知识页长度判定（R9）")

    def test_wiki_only_nav_consistency(self):
        (self.w / "wiki" / "Unregistered-Redirect.md").write_text(
            "# Unregistered\n\n[dead](<missing-target.md>)\n", encoding="utf-8")
        payload = json.loads(V.lint(self.w, "--json").stdout)
        nav = [f for f in payload["findings"] if f["category"] == "wiki-nav"]
        targets = {f["path"] for f in nav}
        self.assertIn("wiki/Unregistered-Redirect.md", targets)
        self.assertTrue(any("未登记" in f["message"] or "目标不存在" in f["message"] for f in nav))
        long_cats = [f for f in payload["findings"]
                     if f["category"] == "long" and f["path"].startswith("wiki/")]
        self.assertEqual(long_cats, [])


class SecretNeverRead(unittest.TestCase):
    def setUp(self):
        self.w = V.build()

    def tearDown(self):
        V.cleanup(self.w)

    def test_lint_never_reads_secret_subtree(self):
        canary = V.write_secret(self.w, "canary.md",
                                "---\nsha256: deadbeef\n---\nTOP-SECRET-BODY\n")
        opened: "list[str]" = []
        real = lint_content.read_text

        def spy(p):
            opened.append(str(p))
            return real(p)

        with mock.patch.object(lint_content, "read_text", side_effect=spy):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = lint_content.main(["--vault", str(self.w), "--json"])
        self.assertEqual(rc, 0)
        self.assertFalse([p for p in opened if "/raw/secret/" in p],
                         f"lint 打开过 secret 文件：{opened}")
        payload = json.loads(buf.getvalue())
        self.assertFalse([f for f in payload["findings"]
                          if f["path"].startswith("raw/secret/") and f["category"] == "hash"])
        self.assertEqual(canary.read_text(encoding="utf-8"),
                         "---\nsha256: deadbeef\n---\nTOP-SECRET-BODY\n")

    def test_inbox_exempt_from_index_and_secret_missing_is_info(self):
        (self.w / "raw" / "inbox" / "index.md").unlink()
        payload = json.loads(V.lint(self.w, "--json").stdout)
        index_findings = [f for f in payload["findings"] if f["category"] == "index"]
        self.assertFalse([f for f in index_findings
                          if f["path"].startswith("raw/inbox")], "raw/inbox 不索引（旧口径保留）")
        secret_info = [f for f in index_findings if f["path"] == "raw/secret"]
        self.assertEqual([f["severity"] for f in secret_info], ["INFO"])


if __name__ == "__main__":
    unittest.main()
