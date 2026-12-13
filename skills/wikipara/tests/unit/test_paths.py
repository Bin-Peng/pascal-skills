"""lib/paths.py（S0 判据：vault_id 同值类 + 记录寻址；技术方案 §11.1 paths 组）。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401  (sys.path bootstrap)
from lib import paths
from lib.errors import Refused


class VaultId(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="wp-test-"))
        self.vault = self.base / "W"
        (self.vault / "raw").mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_four_input_forms_same_id(self):
        link = self.base / "link"
        os.symlink(self.vault, link)
        plain = paths.vault_id(self.vault)
        forms = [
            paths.resolve_vault(str(self.vault)),
            paths.resolve_vault(str(self.vault) + "/"),
            paths.resolve_vault(str(link)),
            paths.resolve_vault(str(self.base / "." / self.vault.name)),
        ]
        ids = {paths.vault_id(v) for v in forms}
        self.assertEqual(ids, {plain}, "realpath/尾斜杠/符号链接/.. 四种输入必须同值")
        self.assertRegex(plain, r"^[0-9a-f]{12}$")

    def test_id_is_sha256_prefix_of_resolved_string(self):
        import hashlib
        want = hashlib.sha256(str(self.vault.resolve()).encode()).hexdigest()[:12]
        self.assertEqual(paths.vault_id(self.vault), want)


class NormalizeRelpath(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="wp-test-"))
        self.vault = self.base / "W"
        (self.vault / "raw" / "notes").mkdir(parents=True)
        (self.vault / "raw" / "notes" / "a.md").write_text("x")
        self.outside = self.base / "other.md"
        self.outside.write_text("x")

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_ok(self):
        self.assertEqual(paths.normalize_relpath(self.vault, "raw/notes/a.md"),
                         "raw/notes/a.md")

    def test_rejections(self):
        for raw, why in [
            ("", "空串"),
            ("/etc/passwd", "绝对路径"),
            ("../outside", ".. 越界"),
            ("raw/notes/nope.md", "解析后不存在"),
            ("raw/notes/../../other.md", "含 .. 逃逸"),
        ]:
            with self.subTest(raw=raw):
                with self.assertRaises(Refused, msg=why):
                    paths.normalize_relpath(self.vault, raw)

    def test_symlink_escape_rejected(self):
        link = self.vault / "raw" / "notes" / "escape"
        os.symlink(self.outside, link)
        with self.assertRaises(Refused):
            paths.normalize_relpath(self.vault, "raw/notes/escape")


class EvidenceRoot(unittest.TestCase):
    def setUp(self):
        self.vault = Path(tempfile.mkdtemp(prefix="wp-v-"))

    def tearDown(self):
        shutil.rmtree(self.vault, ignore_errors=True)

    def test_required_missing(self):
        with self.assertRaises(Refused):
            paths.evidence_root(self.vault, None, required=True)

    def test_relative_rejected(self):
        with self.assertRaises(Refused):
            paths.evidence_root(self.vault, "relative/path", required=True)

    def test_inside_vault_rejected(self):
        with self.assertRaises(Refused):
            paths.evidence_root(self.vault, str(self.vault / "ER"), required=True)

    def test_file_path_rejected(self):
        f = self.vault.parent / (self.vault.name + "-afile")
        f.write_text("x")
        try:
            with self.assertRaises(Refused):
                paths.evidence_root(self.vault, str(f), required=True)
        finally:
            f.unlink()

    def test_plan_optional(self):
        self.assertIsNone(paths.evidence_root(self.vault, None, required=False))


class RecordAddressing(unittest.TestCase):
    def setUp(self):
        self.er = Path(tempfile.mkdtemp(prefix="wp-er-"))
        self.vid = "3a7f1c9d2b4e"
        self.head = "abc123"

    def tearDown(self):
        shutil.rmtree(self.er, ignore_errors=True)

    def _mk(self, name):
        d = self.er / self.vid / self.head
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text("{}")

    def test_zero_hit(self):
        with self.assertRaises(Refused):
            paths.find_record(self.er, self.vid, "20251213-143201-a3f9")

    def test_one_hit_apply_record(self):
        self._mk("20251213-143201-a3f9.json")
        p = paths.find_record(self.er, self.vid, "20251213-143201-a3f9")
        self.assertTrue(p.name.endswith("20251213-143201-a3f9.json"))

    def test_one_hit_upgrade_record(self):
        self._mk("upgrade-20251213-143201-a3f9.json")
        p = paths.find_record(self.er, self.vid, "20251213-143201-a3f9")
        self.assertEqual(p.name, "upgrade-20251213-143201-a3f9.json")

    def test_two_kinds_same_id_is_ambiguous(self):
        self._mk("20251213-143201-a3f9.json")
        self._mk("upgrade-20251213-143201-a3f9.json")
        with self.assertRaises(Refused):
            paths.find_record(self.er, self.vid, "20251213-143201-a3f9")

    def test_bad_run_id_shape(self):
        with self.assertRaises(Refused):
            paths.record_candidates(self.er, self.vid, "not-a-run-id")


if __name__ == "__main__":
    unittest.main()
