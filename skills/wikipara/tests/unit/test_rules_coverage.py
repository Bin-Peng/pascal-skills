"""`test_rules_coverage`（S9 判据 1；技术方案 §3.1 的保证机制）。

断言三件事：
  1. 五主题规则齐备，且每份都有 `applies_to:` / `normative:` / `spec_refs:` 三标记；
  2. `rules/COVERAGE.md` 的 MUST 表里，每行「强制点」指向的脚本/测试**文件真实存在**
     ——这是防止「规则写了但没人强制」与「表里挂着已删文件」的硬门；
  3. 规格 §3 / §5 / §7 / §8.1 的 MUST 都有落点，§10.4 矩阵每行有落点或人工签注位。
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import _factories as F

RULES = F.PACK_ROOT / "rules"
COVERAGE = RULES / "COVERAGE.md"
FIVE = ("index-rules.md", "raw-partitions.md", "frontmatter.md",
        "secret-handling.md", "lint-categories.md")


def description_of(text: str) -> str:
    m = re.search(r'^description:\s*"(.*)"\s*$', text, re.M)
    return m.group(1) if m else ""


def table_rows(header_prefix: str) -> "list[list[str]]":
    """取 COVERAGE.md 里以 header_prefix 开头那张表的正文行。"""
    rows: "list[list[str]]" = []
    inside = False
    for line in COVERAGE.read_text(encoding="utf-8").splitlines():
        if line.startswith(header_prefix):
            inside = True
            continue
        if not inside:
            continue
        if not line.strip().startswith("|"):
            if rows or line.strip() == "":
                inside = bool(line.strip() == "")
                continue
            inside = False
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if set("".join(cells)) <= set("-: ") or not any(cells):
            continue
        rows.append(cells)
    return rows


class RuleFiles(unittest.TestCase):
    def test_five_themes_present(self):
        for name in FIVE:
            with self.subTest(rule=name):
                self.assertTrue((RULES / name).is_file(), f"缺规则文件：{name}")

    def test_no_plan_outside_files(self):
        got = sorted(p.name for p in RULES.iterdir())
        self.assertEqual(got, sorted([*FIVE, "COVERAGE.md"]),
                         "rules/ 出现计划外文件（S0 的 README.md 占位应已迁并删除）")

    def test_three_markers(self):
        for name in FIVE:
            lines = (RULES / name).read_text(encoding="utf-8").strip().splitlines()
            with self.subTest(rule=name):
                self.assertTrue(lines[0].startswith("applies_to:"), name)
                self.assertTrue(any(l.startswith("normative:") for l in lines[:3]), name)
                self.assertIn("spec_refs:", lines[-1], f"{name} 末行必须写 spec_refs")

    def test_rules_point_at_tools_instead_of_copying_them(self):
        """规则只解释「怎么做 + 为什么」，不复制规格/代码的表格式正文。"""
        for name in FIVE:
            text = (RULES / name).read_text(encoding="utf-8")
            with self.subTest(rule=name):
                self.assertLess(len(re.findall(r"^\|\s*§", text, re.M)), 3,
                                f"{name} 像是在抄规格条款表")
                self.assertNotIn("原文如下", text)


class CoverageTable(unittest.TestCase):
    def test_table_shape(self):
        rows = table_rows("| 约束")
        self.assertGreaterEqual(len(rows), 20, f"MUST 行数过少：{len(rows)}")
        for cells in rows:
            self.assertEqual(len(cells), 4, f"列数不对：{cells}")
            constraint, spec_refs, rule_file, points = cells
            self.assertTrue(constraint, "空约束")
            self.assertTrue(spec_refs.startswith("§"), spec_refs)
            if rule_file != "-":
                self.assertTrue((RULES / rule_file).is_file(), f"规则文件不存在：{rule_file}")

    def test_every_forced_point_file_exists(self):
        missing: "list[str]" = []
        for cells in table_rows("| 约束"):
            for point in [p.strip() for p in cells[3].split(",")]:
                if not point or point.startswith("见"):
                    continue
                rel = point.split("#")[0].strip()
                if not (F.PACK_ROOT / rel).is_file():
                    missing.append(f"{cells[0][:20]} → {rel}")
        self.assertEqual(missing, [], "COVERAGE.md 指向不存在的脚本/测试：" + "; ".join(missing))

    def test_must_sections_have_coverage(self):
        text = COVERAGE.read_text(encoding="utf-8")
        for section, minimum in (("§3", 3), ("§5", 5), ("§7", 3), ("§8.1", 2), ("§15", 3)):
            self.assertGreaterEqual(len(re.findall(re.escape(section), text)), minimum,
                                    f"{section} 的 MUST 覆盖不足")

    def test_invariants_are_listed(self):
        """规格点名的不变式必须在表里能找到落点。"""
        text = COVERAGE.read_text(encoding="utf-8")
        for token in ("R9", "B1", "evidence_surface", "indexes_rebuilt"):
            self.assertIn(token, text, f"不变式 {token} 没有覆盖行")

    def test_matrix_rows_have_targets(self):
        rows = table_rows("| 矩阵行")
        self.assertGreaterEqual(len(rows), 25, f"§10.4 矩阵行数不足：{len(rows)}")
        for cells in rows:
            self.assertGreaterEqual(len(cells), 3, str(cells))
            row, kind, target = cells[0], cells[1], cells[2]
            self.assertTrue(kind.startswith(("自动", "人工", "半自动", "自动 + 人工")),
                            f"{row}: 未标注自动/人工")
            self.assertTrue(target.strip(), f"{row}: 落点为空")
            self.assertNotIn("待补", target, f"{row}: 落点仍是占位")

    def test_manual_rows_have_signoff_slots(self):
        text = COVERAGE.read_text(encoding="utf-8")
        self.assertIn("人工签注位", text)
        slots = re.findall(r"^- \*\*A\d+.*?签注：_{3,}", text, re.M | re.S)
        self.assertGreaterEqual(len(slots), 6, f"人工签注位不足 6 条：{len(slots)}")


class SkillMd(unittest.TestCase):
    """SKILL.md 薄入口（判据 2；规格 §1.3、§4 硬约束 1/6）。"""

    text = (F.PACK_ROOT / "SKILL.md").read_text(encoding="utf-8")

    def test_line_budget(self):
        self.assertLessEqual(len(self.text.splitlines()), 120,
                             f"SKILL.md {len(self.text.splitlines())} 行，超 120 预算")

    def test_front_matter_version(self):
        m = __import__("re").search(r"^version:\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$",
                                    self.text, __import__("re").M)
        self.assertIsNotNone(m, "front matter 缺 version")
        self.assertEqual(m.group(1), "2.0.0")
        manifest = json.loads((F.PACK_ROOT / "default-manifest.json").read_text(encoding="utf-8"))
        lock = json.loads((F.PACK_ROOT / "skills-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["skill_version"], m.group(1), "manifest 与 SKILL.md 版本不一致")
        self.assertEqual(lock["version"], m.group(1), "锁与 SKILL.md 版本不一致")

    def test_no_legacy_dependency(self):
        self.assertNotIn("system/scripts", self.text, "旧模型的库内脚本依赖必须删掉")
        body = self.text.split("---", 2)[2]
        self.assertNotIn("Use `WIKI_PATH`", self.text)
        self.assertNotIn("Otherwise use", self.text, "残留 v1 的路径回退指引")
        for line in body.splitlines():
            if "WIKI_PATH" in line:
                self.assertTrue(line.strip().startswith("- 目标库路径只认")
                                or "无" in line.split("WIKI_PATH")[0],
                                f"WIKI_PATH 被当成可用来源：{line}")
        self.assertIn("无默认", body, "必须写明 --vault 无默认、无回退")

    def test_description_is_decidable(self):
        d = description_of(self.text)
        for token in ("该用", "不该用", "需要哪些输入", "--vault"):
            self.assertIn(token, d, f"description 缺可判定要素：{token}")

    def test_body_does_not_inline_rules(self):
        body = self.text.split("---", 2)[2]
        self.assertNotIn("applies_to:", body, "规则正文被内联进 SKILL.md")
        self.assertNotIn("AUTO-INDEX:START", body)
        self.assertIn("rules/", body, "SKILL.md 必须指向包内规则入口")


if __name__ == "__main__":
    unittest.main()
