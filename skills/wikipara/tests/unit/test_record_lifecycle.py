"""记录生命周期与 B6 未终结语义（S3；技术方案 §5.4 / 派工单判据 8）。

覆盖：T4=in_progress/outcome=null → 终态 finished；崩溃注入（`WIKIPARA_CRASH_AFTER`）
留下的未终结记录在 plan 与 apply 记录里可见、不计次、阈值可注入。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _factories as F
import _vaultfix as V
from lib import clock, evidence, jsonio, paths as paths_mod, pipeline, schema

PACK = V.PACK


def apply_run(w: Path, er: Path, env: "dict | None" = None, *extra: str):
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run([sys.executable, str(PACK / "scripts" / "maintenance.py"),
                           "apply", "--vault", str(w), "--evidence-root", str(er), *extra],
                          capture_output=True, text=True, env=e)


def records(er: Path, vid: str) -> "list[Path]":
    return sorted((er / vid).glob("*/*.json"))


class HappyPath(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        self.vid = paths_mod.vault_id(self.w)
        self.stage("raw/notes/One.md")

    def tearDown(self):
        V.cleanup(self.w)

    def stage(self, rel: str) -> None:
        p = self.w / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# page\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"add {rel}")

    def test_record_transitions_and_schema(self):
        r = apply_run(self.w, self.er, None, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        hits = records(self.er, self.vid)
        self.assertEqual(len(hits), 1, "同一次运行始终同一份记录文件")
        rec = json.loads(hits[0].read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "finished")
        self.assertEqual(rec["outcome"], "succeeded")
        self.assertEqual(rec["exit_code"], 0)
        self.assertIsNotNone(rec["finished_at"])
        self.assertIsNotNone(rec["post_check"])
        s = schema.load_schema(F.SCHEMA_DIR / "record.schema.json")
        self.assertEqual(schema.validate(s, rec), [], schema.validate(s, rec))

    def test_record_path_layout(self):
        r = apply_run(self.w, self.er, None, "--json")
        rec = json.loads(records(self.er, self.vid)[0].read_text(encoding="utf-8"))
        head = rec["head_before"]
        expected = self.er / self.vid / head / f"{rec['run_id']}.json"
        self.assertTrue(expected.is_file(), expected)
        self.assertEqual(rec["evidence_surface"]["record_path"],
                         str(expected.resolve()))

    def test_in_progress_record_exists_mid_run(self):
        """T4 先落 in_progress：崩溃注入后记录可读且 outcome=null。"""
        self.stage("raw/projects/Two.md")
        r = apply_run(self.w, self.er, {"WIKIPARA_CRASH_AFTER": "1"})
        self.assertEqual(r.returncode, 70, r.stderr)
        hits = records(self.er, self.vid)
        self.assertEqual(len(hits), 1)
        rec = json.loads(hits[0].read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "in_progress")
        self.assertIsNone(rec["outcome"])
        self.assertIsNone(rec["exit_code"])
        self.assertIsNone(rec["finished_at"])
        applied = rec["applied"][0]
        self.assertTrue(applied["files_changed"], "已写文件必须记账（§6.1）")
        self.assertTrue(applied["planned"], "未写文件必须留在 planned 里供 rollback")
        s = schema.load_schema(F.SCHEMA_DIR / "record.schema.json")
        self.assertEqual(schema.validate(s, rec), [], schema.validate(s, rec))


class StaleUnfinished(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-life-"))
        self.er = self.tmp / "ER"
        self.vid = "b" * 12
        ctx = type("C", (), {"er": self.er, "vid": self.vid, "head_before": "h" * 40,
                             "run_id": "20251213-090000-aa01", "started_at": clock.now_utc(),
                             "vault": self.tmp, "record_paths": [], "intent": None,
                             "version_drift": False, "skill_version": "2.0.0",
                             "evidence_root_changed": False})()
        self.ctx = ctx
        evidence.ensure_root(ctx)
        rec = evidence.new_record(ctx, "apply", {"tools_pack": "/x"})
        old = clock.iso_utc(clock.now_utc() - timedelta(hours=2))
        rec["started_at"] = old
        p = evidence.write_record(ctx, rec)
        rec["recorded_at"] = old                       # 回拨：write_record 会刷成 now
        jsonio.write_json(p, rec)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_visible_with_injected_threshold(self):
        self.assertEqual(evidence.stale_unfinished(self.er, self.vid),
                         ["20251213-090000-aa01"])

    def test_threshold_env_override(self):
        os.environ["WIKIPARA_STALE_RUN_SECONDS"] = "999999"
        try:
            self.assertEqual(evidence.stale_unfinished(self.er, self.vid), [],
                             "阈值可注入（WIKIPARA_STALE_RUN_SECONDS）")
        finally:
            del os.environ["WIKIPARA_STALE_RUN_SECONDS"]

    def test_not_counted_as_failed(self):
        self.assertEqual(evidence.failed_streak(self.er, self.vid), 0,
                         "未终结记录不计入连续 failed（B6）")

    def test_three_crashes_do_not_suspend(self):
        for i in range(3):
            c = type("C", (), {"er": self.er, "vid": self.vid, "head_before": "h" * 40,
                               "run_id": f"20251213-10000{i}-bb{i}",
                               "started_at": clock.now_utc(), "vault": self.tmp,
                               "record_paths": [], "intent": None, "version_drift": False,
                               "skill_version": "2.0.0", "evidence_root_changed": False})()
            rec = evidence.new_record(c, "apply", {"tools_pack": "/x"})
            evidence.write_record(c, rec)
        self.assertLess(evidence.failed_streak(self.er, self.vid), 3,
                        "崩溃残留不得把库推进挂起（B6 / test_stale_in_progress_not_counted）")

    def test_rolled_back_settles_the_record(self):
        p = evidence.record_path(self.ctx)
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["rolled_back"] = True
        jsonio.write_json(p, rec)
        self.assertEqual(evidence.stale_unfinished(self.er, self.vid), [])
        self.assertEqual(rec["status"], "in_progress", "回滚不得改写 status/outcome（§5.4）")

    def test_apply_and_plan_surface_it(self):
        w = V.build()
        try:
            er = w.parent / "ER2"
            vid = paths_mod.vault_id(w)
            ctx = type("C", (), {"er": er, "vid": vid, "head_before": "c" * 40,
                                 "run_id": "20251213-080000-cc01",
                                 "started_at": clock.now_utc(), "vault": w,
                                 "record_paths": [], "intent": None, "version_drift": False,
                                 "skill_version": "2.0.0", "evidence_root_changed": False})()
            evidence.ensure_root(ctx)
            rec = evidence.new_record(ctx, "apply", {"tools_pack": "/x"})
            old = clock.iso_utc(clock.now_utc() - timedelta(hours=3))
            rec["started_at"] = old
            rp = evidence.write_record(ctx, rec)
            rec["recorded_at"] = old
            jsonio.write_json(rp, rec)

            p = V.plan(w, "--evidence-root", str(er), "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("20251213-080000-cc01",
                          json.loads(p.stdout)["stale_in_progress"])

            a = apply_run(w, er, None, "--json")
            self.assertEqual(a.returncode, 0, a.stderr)
            mine = [json.loads(x.read_text(encoding="utf-8"))
                    for x in sorted((er / vid).glob("*/*.json"))]
            fresh = [m for m in mine if m["status"] == "finished"]
            self.assertTrue(fresh and fresh[-1]["stale_in_progress"] == ["20251213-080000-cc01"],
                            "apply 记录要写 stale_in_progress（§5.4）")
            s = schema.load_schema(F.SCHEMA_DIR / "record.schema.json")
            self.assertEqual(schema.validate(s, fresh[-1]), [])
        finally:
            V.cleanup(w)


if __name__ == "__main__":
    unittest.main()
