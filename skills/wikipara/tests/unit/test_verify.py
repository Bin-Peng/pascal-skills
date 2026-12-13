"""lib/verify.py（S4 判据 5–6；规格 §6/§8.1，技术方案 §5.4/§6.2）。"""
from __future__ import annotations

import json
import subprocess
import unittest
from datetime import timedelta
from pathlib import Path

import _factories as F
import _vaultfix as V
from lib import clock, evidence, jsonio, paths as paths_mod, pipeline, schema

PACK = V.PACK


def apply(w: Path, er: Path):
    return V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(w),
                  "--evidence-root", str(er), "--json"])


def verify(w: Path, er: Path, rid: str, extra: "tuple[str, ...]" = ()):
    return V.run([str(PACK / "scripts" / "maintenance.py"), "verify", "--vault", str(w),
                  "--evidence-root", str(er), "--run", rid, *extra])


def commit(w: Path, msg: str) -> None:
    V.git(w, "add", "-A")
    V.git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)


class VerifyBasics(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        self.vid = paths_mod.vault_id(self.w)
        (self.w / "raw" / "notes" / "P.md").write_text("# p\n", encoding="utf-8")
        commit(self.w, "page")
        r = apply(self.w, self.er)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.rid = json.loads(r.stdout)["run_id"]

    def tearDown(self):
        V.cleanup(self.w)

    def test_consistent_returns_zero(self):
        r = verify(self.w, self.er, self.rid, ("--json",))
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertEqual(rep["verify_result"], "consistent")
        self.assertEqual(rep["regressions"], [])
        self.assertEqual(rep["evidence_problems"], [])

    def test_new_stale_index_is_regression(self):
        (self.w / "raw" / "projects" / "Q.md").write_text("# q\n", encoding="utf-8")
        commit(self.w, "new page makes index stale")
        r = verify(self.w, self.er, self.rid, ("--json",))
        self.assertEqual(r.returncode, 1)
        rep = json.loads(r.stdout)
        self.assertEqual(rep["verify_result"], "regressions")
        self.assertTrue(any("stale" in x for x in rep["regressions"]), rep["regressions"])

    def test_new_error_is_regression(self):
        snap = self.w / "raw" / "notes" / "Immutable-Snapshot.md"
        snap.write_text(snap.read_text(encoding="utf-8") + "\n<!-- tampered -->\n",
                        encoding="utf-8")
        commit(self.w, "tamper snapshot")
        r = verify(self.w, self.er, self.rid, ("--json",))
        self.assertEqual(r.returncode, 1)
        rep = json.loads(r.stdout)
        self.assertTrue(any("新增 ERROR" in x and "hash" in x for x in rep["regressions"]),
                        rep["regressions"])

    def test_new_warnings_only_recorded(self):
        """WARN 棘轮：新增 WARN 只记录、不阻塞（规格 §8.1）。
        先把索引重建到位再提交，确保只引入 WARN、不引入 missing/stale。"""
        (self.w / "raw" / "notes" / "Dup.md").write_text("# d\n", encoding="utf-8")
        (self.w / "raw" / "projects" / "Dup.md").write_text("# d2\n", encoding="utf-8")
        V.run([str(PACK / "scripts" / "update_indexes.py"), "--vault", str(self.w)])
        commit(self.w, "duplicate basename, indexes refreshed")
        r = verify(self.w, self.er, self.rid, ("--json",))
        rep = json.loads(r.stdout)
        self.assertTrue(rep["new_warnings"], "应记录新增 WARN")
        self.assertNotIn("duplicate-names", " ".join(rep["regressions"]))
        self.assertEqual(rep["exit_code"], 0, rep["regressions"])

    def test_dirty_tree_and_suspended_do_not_block(self):
        """verify 只读比对：不要求干净树、不因挂起阻断（规格 §6）。"""
        head = evidence.read_record(self.record_path())["head_before"]
        for i in range(3):
            c = _rc(self.er, self.vid, head, f"20251213-10000{i}-zz0{i}", self.w)
            rec = evidence.new_record(c, "apply", {"tools_pack": str(self.w)})
            evidence.mark_finished(c, rec, "failed", 1)
            evidence.write_record(c, rec)
        (self.w / "wiki" / "index.md").write_text("# dirty\n", encoding="utf-8")
        r = verify(self.w, self.er, self.rid, ("--json",))
        self.assertIn(r.returncode, (0, 1), r.stderr)
        self.assertNotEqual(r.returncode, 4)
        self.assertNotEqual(r.returncode, 2)

    def record_path(self) -> Path:
        return paths_mod.find_record(self.er, self.vid, self.rid)


def _rc(er: Path, vid: str, head: str, run_id: str, vault: "Path | None" = None):
    return _AdHoc(er, vid, head, run_id, vault)


class _AdHoc:
    def __init__(self, er, vid, head, run_id, vault=None):
        self.er = Path(er)
        self.vault = Path(vault) if vault else Path(er).parent
        self.vid = vid
        self.head_before = head
        self.run_id = run_id
        self.started_at = clock.now_utc()
        self.record_paths: "list[str]" = []


class VerifyRefusals(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        self.vid = paths_mod.vault_id(self.w)
        (self.w / "raw" / "notes" / "P.md").write_text("# p\n", encoding="utf-8")
        commit(self.w, "page")
        r = apply(self.w, self.er)
        self.rid = json.loads(r.stdout)["run_id"]

    def tearDown(self):
        V.cleanup(self.w)

    def test_missing_record_is_two(self):
        r = verify(self.w, self.er, "20200101-000000-ffff")
        self.assertEqual(r.returncode, 2)
        self.assertIn("record_not_found", r.stderr)

    def test_ambiguous_record_is_two(self):
        """判据 6：同一 run_id 同时有 <rid>.json 与 upgrade-<rid>.json → 2。"""
        p = paths_mod.find_record(self.er, self.vid, self.rid)
        (p.parent / f"upgrade-{self.rid}.json").write_text("{}", encoding="utf-8")
        for cmd in ("verify", "rollback"):
            with self.subTest(cmd=cmd):
                r = V.run([str(PACK / "scripts" / "maintenance.py"), cmd, "--vault", str(self.w),
                           "--evidence-root", str(self.er), "--run", self.rid])
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("record_ambiguous", r.stderr)

    def test_bad_run_id_shape(self):
        r = verify(self.w, self.er, "yesterday")
        self.assertEqual(r.returncode, 2)

    def test_er_missing_or_not_git(self):
        r = verify(self.w, self.w.parent / "nope", self.rid)
        self.assertEqual(r.returncode, 2)
        bad = self.w.parent / "ER-bad"
        bad.mkdir()
        r2 = verify(self.w, bad, self.rid)
        self.assertEqual(r2.returncode, 2)
        self.assertFalse((bad / ".git").exists())

    def test_verify_writes_nothing(self):
        before_w = V.digest_map(self.w)
        before_er = V.digest_map(self.er)
        r = verify(self.w, self.er, self.rid, ("--json",))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(V.digest_map(self.w), before_w)
        self.assertEqual(V.digest_map(self.er), before_er)


class VerifyUnfinished(unittest.TestCase):
    def test_incomplete_run_is_one(self):
        """判据 5 前半：verify --run <in_progress> → 1（verify_result: incomplete-run）。"""
        w = V.build()
        try:
            er = w.parent / "ER"
            (w / "raw" / "notes" / "P1.md").write_text("# p1\n", encoding="utf-8")
            (w / "raw" / "projects" / "P2.md").write_text("# p2\n", encoding="utf-8")
            commit(w, "two pages")
            env = dict(__import__("os").environ)
            env["WIKIPARA_CRASH_AFTER"] = "1"
            r = subprocess.run(["python3", str(PACK / "scripts" / "maintenance.py"), "apply",
                                "--vault", str(w), "--evidence-root", str(er), "--json"],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 70)
            vid = paths_mod.vault_id(w)
            rid = sorted(p.stem for p in (er / vid).glob("*/*.json"))[0]
            v = verify(w, er, rid, ("--json",))
            self.assertEqual(v.returncode, 1, v.stderr)
            rep = json.loads(v.stdout)
            self.assertEqual(rep["verify_result"], "incomplete-run")
            self.assertEqual(rep["status"], "in_progress")
            self.assertIn("known", rep, "输出需带已知 baseline/post 片段（§5.4）")
        finally:
            V.cleanup(w)


if __name__ == "__main__":
    unittest.main()
