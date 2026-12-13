"""lib/candidates.py（S2 判据 6；规格 §5/§6，技术方案 §2.3/§10.8）。"""
from __future__ import annotations

import json
import unittest

import _factories as F
import _vaultfix as V
from lib import candidates as C
from lib import schema


def lint_findings(*items):
    return [{"severity": s, "category": c, "path": p, "message": m} for s, c, p, m in items]


class Tiering(unittest.TestCase):
    def test_index_missing_and_stale_are_auto_apply(self):
        ui = {"missing": ["raw/notes/index.md"], "stale": ["raw/projects/index.md"],
              "secret_index": {"missing": [], "stale": []}}
        cands = C.index_candidates(ui, narrowed=False)
        self.assertEqual({c.tier for c in cands}, {C.TIER_AUTO})
        self.assertEqual({c.scope for c in cands}, {"whole-vault"})
        narrowed = C.index_candidates(ui, narrowed=True)
        self.assertEqual({c.scope for c in narrowed}, {"path"})

    def test_lint_findings_are_report_only_and_whole_vault_when_narrowed(self):
        findings = lint_findings(("WARN", "inbox", "raw/inbox/a.md", "滞留"),
                                 ("INFO", "contested", "raw/notes/b.md", "stale"),
                                 ("WARN", "wiki-nav", "wiki/c.md", "未登记"),
                                 ("WARN", "links", "raw/notes/d.md", "断链"))
        cands = C.lint_candidates(findings, narrowed=True)
        self.assertEqual({c.tier for c in cands}, {C.TIER_REPORT})
        scopes = {c.type: c.scope for c in cands}
        self.assertEqual(scopes["inbox"], "whole-vault")
        self.assertEqual(scopes["contested"], "whole-vault")
        self.assertEqual(scopes["wiki-nav"], "whole-vault")
        self.assertEqual(scopes["links"], "path")

    def test_advisory_from_secret_index_entries(self):
        ui = {"missing": [], "stale": [],
              "secret_index": {"missing": ["raw/secret/index.md"], "stale": []}}
        cands = C.index_candidates(ui, narrowed=False)
        self.assertEqual([c.tier for c in cands], [C.TIER_ADVISORY])
        self.assertEqual(cands[0].scope, "whole-vault")


class SecretEnumeration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = V.build()
        V.write_secret(cls.w, "canary.md", "TOP-SECRET-BODY\n")
        (cls.w / "raw" / "secret" / "nested").mkdir(exist_ok=True)
        V.write_secret(cls.w, "nested/other.key", "SECRET-KEY\n")

    @classmethod
    def tearDownClass(cls):
        V.cleanup(cls.w)

    def test_path_level_only_no_content_in_output(self):
        cands = C.secret_candidates(self.w)
        targets = {c.target for c in cands}
        self.assertIn("raw/secret/canary.md", targets)
        self.assertIn("raw/secret/nested/other.key", targets)
        for c in cands:
            self.assertEqual(c.tier, C.TIER_ADVISORY)
            self.assertEqual(c.scope, "whole-vault")
            self.assertEqual(c.source, "secret-enum")
            self.assertEqual(c.detail, "路径级仅登记型待批，未读取内容")
            joined = json.dumps(c.as_dict(), ensure_ascii=False)
            self.assertNotIn("TOP-SECRET-BODY", joined)
            self.assertNotIn("SECRET-KEY", joined)

    def test_never_opens_secret_files(self):
        import builtins
        opened = []
        real_open = builtins.open

        def spy(file, *a, **kw):
            opened.append(str(file))
            return real_open(file, *a, **kw)

        builtins.open = spy
        try:
            C.collect(self.w, {"missing": [], "stale": [], "secret_index": {"missing": [], "stale": []}},
                      [], narrowed=False)
        finally:
            builtins.open = real_open
        self.assertFalse([p for p in opened if "/raw/secret/" in p],
                         f"secret 枚举打开了文件：{opened}")

    def test_dedupe_same_target(self):
        ui = {"missing": [], "stale": [],
              "secret_index": {"missing": [], "stale": ["raw/secret/canary.md"]}}
        cands = C.collect(self.w, ui, [], narrowed=False)
        hits = [c for c in cands if c.target == "raw/secret/canary.md"]
        self.assertEqual(len(hits), 1, "secret 双命中必须去重（保留一个 advisory）")
        self.assertEqual(hits[0].tier, C.TIER_ADVISORY)


class ScopeAndDedupe(unittest.TestCase):
    def test_same_path_different_categories_kept(self):
        findings = lint_findings(("WARN", "index", "raw/notes/a.md", "未登记"),
                                 ("INFO", "orphans", "raw/notes/a.md", "无入链"),
                                 ("WARN", "links", "raw/notes/a.md", "断链"))
        cands = C._dedupe(C.lint_candidates(findings, narrowed=False))
        self.assertEqual(len(cands), 3, "同一路径的不同类别发现不得互相顶掉")

    def test_advisory_double_hit_keeps_one(self):
        ui = {"missing": [], "stale": [],
              "secret_index": {"missing": ["raw/secret/index.md"], "stale": []}}
        cands = C._dedupe(C.index_candidates(ui, narrowed=False)
                          + [C._mk(C.TIER_ADVISORY, "secret-path", "raw/secret/index.md",
                                   "x", "whole-vault", "secret-enum", "INFO")])
        self.assertEqual(len(cands), 1)

    def test_in_scope_rules(self):
        self.assertTrue(C.in_scope("raw/notes/index.md", ["raw/notes/foo.md"]))
        self.assertTrue(C.in_scope("raw/notes/a/b.md", ["raw/notes"]))
        self.assertFalse(C.in_scope("raw/projects/index.md", ["raw/notes/foo.md"]))
        self.assertTrue(C.in_scope("anything.md", None))

    def test_collect_narrows_path_type_but_not_whole_vault(self):
        findings = lint_findings(("WARN", "inbox", "raw/inbox/x.md", "滞留"),
                                 ("WARN", "index", "raw/projects/y.md", "未登记"),
                                 ("WARN", "index", "raw/notes/z.md", "未登记"))
        ui = {"missing": ["raw/notes/index.md"], "stale": ["raw/projects/index.md"],
              "secret_index": {"missing": [], "stale": []}}
        cands = C.collect(V.PACK, ui, findings, narrowed=True, paths=["raw/notes/z.md"])
        self.assertIn("raw/notes/index.md", [c.target for c in cands if c.tier == C.TIER_AUTO])
        self.assertNotIn("raw/projects/index.md", [c.target for c in cands if c.tier == C.TIER_AUTO])
        self.assertIn("raw/inbox/x.md", [c.target for c in cands if c.type == "inbox"])
        self.assertIn("raw/notes/z.md", [c.target for c in cands if c.type == "index"])
        self.assertNotIn("raw/projects/y.md", [c.target for c in cands])

    def test_secret_lint_finding_is_advisory_not_report_only(self):
        findings = lint_findings(("INFO", "index", "raw/secret", "缺 index.md"))
        cands = C.lint_candidates(findings, narrowed=False)
        self.assertEqual([c.tier for c in cands], [C.TIER_ADVISORY])
        self.assertEqual([c.scope for c in cands], ["whole-vault"])


class Blocking(unittest.TestCase):
    def test_intent_edit_is_blocking(self):
        cands = C.blocking_candidates("edit", ["raw/notes/x.md"])
        self.assertEqual([c.tier for c in cands], [C.TIER_BLOCKING])

    def test_secret_target_stays_advisory(self):
        cands = C.blocking_candidates("delete", ["raw/secret/x.md"])
        self.assertEqual([c.tier for c in cands], [C.TIER_ADVISORY])
        self.assertFalse([c for c in cands if c.tier == C.TIER_BLOCKING])

    def test_mixed_targets(self):
        cands = C.blocking_candidates("move", ["raw/notes/x.md", "raw/secret/y.md"])
        tiers = {c.target: c.tier for c in cands}
        self.assertEqual(tiers["raw/notes/x.md"], C.TIER_BLOCKING)
        self.assertEqual(tiers["raw/secret/y.md"], C.TIER_ADVISORY)


class SchemaConformance(unittest.TestCase):
    def test_every_candidate_passes_schema(self):
        s = schema.load_schema(F.SCHEMA_DIR / "candidate.schema.json")
        sample = (C.index_candidates({"missing": ["a/index.md"], "stale": [],
                                      "secret_index": {"missing": [], "stale": []}}, narrowed=True)
                  + C.lint_candidates(lint_findings(("WARN", "inbox", "raw/inbox/x.md", "滞留")),
                                      narrowed=False)
                  + C.blocking_candidates("delete", ["raw/notes/x.md", "raw/secret/y.md"]))
        for c in sample:
            with self.subTest(cand=c.type):
                self.assertEqual(schema.validate(s, c.as_dict()), [])

    def test_summarize(self):
        cands = C.blocking_candidates("edit", ["a", "b"])
        self.assertEqual(C.summarize(cands), {"total": 2, "by_tier": {C.TIER_BLOCKING: 2}})


if __name__ == "__main__":
    unittest.main()
