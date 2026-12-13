"""`test_rules_budget`（S9 判据 1 后半；技术方案 §3.1 + 评审 O9）。

口径：单项预算 ±10% 弹性、五份总额 ≤440。
**超预算不算失败**，但必须在 `rules/COVERAGE.md` 增补「## 省略条款」，
逐条写明「为实现预算省略了哪条规格约束 + 该约束由哪个脚本/测试强制」；
没列明才算失败——预算不能变成悄悄丢约束的借口。
"""
from __future__ import annotations

import unittest
from pathlib import Path

import _factories as F

RULES = F.PACK_ROOT / "rules"
BUDGETS = {"index-rules.md": 70, "raw-partitions.md": 90, "frontmatter.md": 70,
           "secret-handling.md": 60, "lint-categories.md": 70}
TOTAL_LIMIT = 440


def counts() -> "dict[str, int]":
    return {name: len((RULES / name).read_text(encoding="utf-8").splitlines())
            for name in BUDGETS}


class Budget(unittest.TestCase):
    def test_total_within_limit_or_declared(self):
        total = sum(counts().values())
        if total <= TOTAL_LIMIT:
            return
        text = (RULES / "COVERAGE.md").read_text(encoding="utf-8")
        self.assertIn("## 省略条款", text,
                      f"规则束总额 {total} 超 {TOTAL_LIMIT}，且未列明被省略条款")

    def test_per_file_within_elasticity_or_declared(self):
        over = {k: n for k, n in counts().items() if n > BUDGETS[k] * 1.1}
        if not over:
            return
        text = (RULES / "COVERAGE.md").read_text(encoding="utf-8")
        self.assertIn("## 省略条款", text, f"以下文件超单项预算 ±10% 且未声明：{over}")

    def test_every_file_is_substantive(self):
        """预算也不能用来藏空壳：每份至少 30 行有效内容。"""
        for name, n in counts().items():
            with self.subTest(rule=name):
                self.assertGreaterEqual(n, 30, f"{name} 只有 {n} 行，像占位")

    def test_no_rule_duplicates_the_lock_algorithm(self):
        text = "".join((RULES / n).read_text(encoding="utf-8") for n in BUDGETS)
        self.assertNotIn("f\"{rel}", text, "digest 算法只应住在 lib/skillpack.py 与规格 §4.2")


if __name__ == "__main__":
    unittest.main()
