"""schema 自检 + 七份契约的正/负样例判定（S0 判据 3）。"""
from __future__ import annotations

import unittest

import _factories as F  # noqa: F401
from lib import schema


class SchemaSelfCheck(unittest.TestCase):
    """校验器自身：每个支持的关键字都要有正/负用例（60 行子集不能「看起来对」）。"""

    def test_type_scalar(self):
        self.assertTrue(schema.is_valid({"type": "string"}, "a"))
        self.assertFalse(schema.is_valid({"type": "string"}, 1))
        self.assertFalse(schema.is_valid({"type": "integer"}, True))   # bool 不是 integer
        self.assertTrue(schema.is_valid({"type": "number"}, 1.5))
        self.assertTrue(schema.is_valid({"type": ["string", "null"]}, None))

    def test_required_and_properties(self):
        s = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
        self.assertTrue(schema.is_valid(s, {"a": 1}))
        self.assertFalse(schema.is_valid(s, {"b": 1}))
        self.assertFalse(schema.is_valid(s, {"a": "x"}))

    def test_additional_properties(self):
        s = {"type": "object", "properties": {"a": {"type": "integer"}},
             "additionalProperties": False}
        self.assertFalse(schema.is_valid(s, {"a": 1, "b": 2}))

    def test_additional_properties_schema(self):
        s = {"type": "object", "additionalProperties": {"type": "string"}}
        self.assertTrue(schema.is_valid(s, {"a": "x"}))
        self.assertFalse(schema.is_valid(s, {"a": 1}))

    def test_items(self):
        s = {"type": "array", "items": {"type": "string"}}
        self.assertTrue(schema.is_valid(s, ["a", "b"]))
        self.assertFalse(schema.is_valid(s, ["a", 2]))

    def test_enum_pattern(self):
        self.assertFalse(schema.is_valid({"enum": ["a", "b"]}, "c"))
        self.assertTrue(schema.is_valid({"enum": ["x", None]}, None))
        self.assertTrue(schema.is_valid({"pattern": "^[0-9a-f]{4}$"}, "abcd"))
        self.assertFalse(schema.is_valid({"pattern": "^[0-9a-f]{4}$"}, "xyz"))

    def test_format_datetime(self):
        s = {"type": "string", "format": "date-time"}
        self.assertTrue(schema.is_valid(s, "2025-12-13T10:00:00+08:00"))
        self.assertTrue(schema.is_valid(s, "2025-12-13T02:00:00Z"))
        self.assertFalse(schema.is_valid(s, "2025-12-13 10:00"))       # 不可解析
        self.assertFalse(schema.is_valid(s, "2025-12-13T10:00:00"))    # 无时区


class SchemasLoad(unittest.TestCase):
    NAMES = ["record", "candidate", "impact", "token", "upgrade-record", "lock", "manifest"]

    def test_all_seven_load(self):
        for n in self.NAMES:
            with self.subTest(schema=n):
                s = schema.load_schema(F.SCHEMA_DIR / f"{n}.schema.json")
                self.assertEqual(s["type"], "object")

    def test_valid_samples_pass(self):
        cases = {
            "record": F.valid_record(),
            "record-upgrade": F.valid_record("upgrade"),
            "record-inprogress": F.valid_record(status="in_progress"),
            "candidate": F.valid_candidate(),
            "impact": F.valid_impact(),
            "token": F.valid_token(),
            "upgrade-record": F.valid_upgrade_evidence(),
            "lock": F.valid_lock(),
        }
        for name, value in cases.items():
            base = "upgrade-record" if name.startswith("upgrade-record") else name.split("-")[0]
            with self.subTest(case=name):
                s = schema.load_schema(F.SCHEMA_DIR / f"{base}.schema.json")
                errs = schema.validate(s, value)
                self.assertEqual(errs, [], f"{name}: {errs}")

    def test_invalid_samples_fail(self):
        cases = {
            "record": F.invalid_record(),
            "candidate": F.invalid_candidate(),
            "impact": F.invalid_impact(),
            "token": F.invalid_token(),
            "upgrade-record": F.invalid_upgrade_evidence(),
            "lock": F.invalid_lock(),
        }
        for base, value in cases.items():
            with self.subTest(schema=base):
                s = schema.load_schema(F.SCHEMA_DIR / f"{base}.schema.json")
                self.assertTrue(schema.validate(s, value),
                                f"{base}.schema.json accepted an invalid sample")

    def test_manifest_sample(self):
        import json
        s = schema.load_schema(F.SCHEMA_DIR / "manifest.schema.json")
        with open(F.PACK_ROOT / "default-manifest.json", encoding="utf-8") as fh:
            m = json.load(fh)
        self.assertEqual(schema.validate(s, m), [])
        self.assertTrue(schema.validate(s, F.invalid_manifest(m)))

    def test_unknown_keyword_rejected_at_load(self):
        import tempfile, os
        src = '{"type": "object", "anyOf": []}'
        fd, p = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as fh:
            fh.write(src)
        try:
            with self.assertRaises(schema.SchemaError):
                schema.load_schema(p)
        finally:
            os.unlink(p)


if __name__ == "__main__":
    unittest.main()
