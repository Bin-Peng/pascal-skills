"""lib/baseline.py（S2 判据 8；规格 §8.1 / 技术方案 §8.1）。

关键定义：**捕获失败 = 命令不可执行或输出不可解析 → Refused(2)**；
工具的非零退出码与 ERROR/stale 计数本身**不是**捕获失败。
"""
from __future__ import annotations

import unittest

import _factories  # noqa: F401
import _vaultfix as V
from lib import baseline
from lib.errors import Failed, Refused


class ParseFailures(unittest.TestCase):
    def test_parse_entry_point_refuses_bytes(self):
        """判据 8：不可解析字节喂给 baseline.parse() → Refused，不是 Failed。"""
        for kind in ("lint", "update_indexes"):
            for garbage in (b"\xff\xfe not json", b"", b'{"partial": '):
                with self.subTest(kind=kind, garbage=garbage[:12]):
                    with self.assertRaises(Refused) as ctx:
                        baseline.parse(kind, garbage)
                    self.assertEqual(int(ctx.exception.code), 2)

    def test_parse_unknown_tool_refused(self):
        with self.assertRaises(Refused):
            baseline.parse("nope", "{}")

    def test_unparsable_lint_is_refused_not_failed(self):
        for garbage in ["", "not json", "[]", '{"errors": "x", "warnings": 0, "findings": []}',
                        '{"errors": 0, "warnings": 0}',
                        '{"errors": 0, "warnings": 0, "findings": [{"severity": "ERROR"}]}']:
            with self.subTest(garbage=garbage):
                with self.assertRaises(Refused):
                    baseline.parse_lint(garbage)

    def test_unparsable_update_indexes_is_refused(self):
        for garbage in ["", "oops", "[]", '{"missing": [], "stale": []}',
                        '{"checked": 1, "missing": "x", "stale": []}']:
            with self.subTest(garbage=garbage):
                with self.assertRaises(Refused):
                    baseline.parse_update_indexes(garbage)

    def test_refused_is_not_failed(self):
        try:
            baseline.parse_lint("garbage")
        except Failed:
            self.fail("捕获失败必须是 Refused(2)，不能是 Failed(1)")
        except Refused:
            pass


class Capture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = V.build()
        cls.copy = cls.w / ".agents" / "skills" / "wikipara"

    @classmethod
    def tearDownClass(cls):
        V.cleanup(cls.w)

    def test_shape_and_tools_pack(self):
        base = baseline.capture(self.w, self.copy)
        rec = base.as_record()
        self.assertEqual(rec["tools_pack"], str(self.copy.resolve()))
        self.assertIn("captured_at", rec)
        ui = rec["update_indexes"]
        for key in ("checked", "missing", "stale", "secret_index"):
            self.assertIn(key, ui)
        lt = rec["lint"]
        for key in ("exit_code", "errors", "warnings", "findings_count", "categories",
                    "findings_digest", "findings"):
            self.assertIn(key, lt)
        self.assertIsInstance(lt["errors"], int)
        self.assertEqual(len(base.tools), 2)
        for run in base.tools:
            self.assertIn("-B", run.argv, "子进程必须 -B：运行时副本不得产生 __pycache__")
            self.assertIn("--vault", run.argv)

    def test_nonzero_exit_is_not_capture_failure(self):
        notes = self.w / "raw" / "notes" / "Fresh-Note.md"
        notes.write_text("# Fresh\n", encoding="utf-8")
        base = baseline.capture(self.w, self.copy)          # 索引已 stale → update_indexes 退出 1
        self.assertEqual(base.update_indexes["stale"], ["raw/notes/index.md"])
        self.assertEqual(base.tools[0].exit_code, 1)
        notes.unlink()

    def test_missing_tool_is_refused(self):
        with self.assertRaises(Refused):
            baseline.capture(self.w, self.w / "no-such-pack")

    def test_findings_digest_stable(self):
        a = baseline.capture(self.w, self.copy)
        b = baseline.capture(self.w, self.copy)
        self.assertEqual(a.lint["findings_digest"], b.lint["findings_digest"])


if __name__ == "__main__":
    unittest.main()
