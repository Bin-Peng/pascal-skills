"""lib/rollback.py（S4 判据 2–5；规格 §8.3，技术方案 §6.1/§6.2/§5.4）。"""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import clock, evidence, paths as paths_mod, rollback as rb, verify as verify_mod

PACK = V.PACK


def apply(w: Path, er: Path) -> dict:
    r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(w),
               "--evidence-root", str(er), "--json"])
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def rollback(w: Path, er: Path, rid: str, *extra: str):
    return V.run([str(PACK / "scripts" / "maintenance.py"), "rollback", "--vault", str(w),
                  "--evidence-root", str(er), "--run", rid, *extra])


def commit(w: Path, msg: str) -> None:
    V.git(w, "add", "-A")
    V.git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)


class RestoreTargetsUnit(unittest.TestCase):
    """两类恢复（§8.3.1/§8.3.2）直测，不受收尾重建干扰。"""

    def setUp(self):
        self.tmp = Path(tempfile_mkdtemp(prefix="wp-rb-"))
        self.w = self.tmp / "W"
        (self.w / "raw" / "notes").mkdir(parents=True)
        (self.w / "raw" / "notes" / "index.md").write_text("# old\n", encoding="utf-8")
        commit_head = subprocess.run(["bash", "-c",
                                      f"cd {self.w} && git init -q && git add -A && "
                                      "git -c user.name=t -c user.email=t commit -qm base"],
                                     capture_output=True, text=True)
        self.assertEqual(commit_head.returncode, 0, commit_head.stderr)
        self.head = subprocess.run(["git", "-C", str(self.w), "rev-parse", "HEAD"],
                                   capture_output=True, text=True).stdout.strip()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_existing_file_restored(self):
        (self.w / "raw" / "notes" / "index.md").write_text("# tampered\n", encoding="utf-8")
        out = rb.restore_targets(self.w, self.head, ["raw/notes/index.md"])
        self.assertEqual(out["restored"], ["raw/notes/index.md"])
        self.assertEqual(out["removed"], [])
        self.assertEqual((self.w / "raw" / "notes" / "index.md").read_text(encoding="utf-8"),
                         "# old\n")

    def test_new_file_removed_no_residue(self):
        fresh = self.w / "raw" / "notes" / "new-index.md"
        fresh.write_text("# created by the run\n", encoding="utf-8")
        out = rb.restore_targets(self.w, self.head, ["raw/notes/new-index.md"])
        self.assertEqual(out["removed"], ["raw/notes/new-index.md"])
        self.assertFalse(fresh.exists(), "新建文件必须消失，不留半成品")
        self.assertTrue((self.w / "raw" / "notes").is_dir(), "只删文件，不递归删目录")

    def test_absent_and_unknown_targets_are_noop(self):
        out = rb.restore_targets(self.w, self.head, ["raw/notes/never-existed.md"])
        self.assertEqual(out["removed"], ["raw/notes/never-existed.md"])
        self.assertEqual(out["failures"], [])

    def test_failure_recorded(self):
        """失败进 failures：目标是目录（本次运行没建过目录）→ unlink 抛 IsADirectoryError。"""
        (self.w / "raw" / "notes" / "Sub").mkdir()
        out = rb.restore_targets(self.w, self.head, ["raw/notes/Sub"])
        self.assertEqual(out["removed"], [])
        self.assertEqual(out["restored"], [])
        self.assertTrue(out["failures"], "失败必须进 failures（§8.3 转人工）")
        self.assertEqual(out["failures"][0]["op"], "rm")
        self.assertTrue((self.w / "raw" / "notes" / "Sub").is_dir(), "失败不得误删目录")


def tempfile_mkdtemp(prefix):
    import tempfile
    return Path(tempfile.mkdtemp(prefix=prefix))


class RollbackIntegration(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"
        self.vid = paths_mod.vault_id(self.w)
        (self.w / "raw" / "notes" / "P.md").write_text("# p\n", encoding="utf-8")
        commit(self.w, "page")
        self.rec = apply(self.w, self.er)
        self.rid = self.rec["run_id"]

    def tearDown(self):
        V.cleanup(self.w)

    def record(self) -> dict:
        p = paths_mod.find_record(self.er, self.vid, self.rid)
        return json.loads(p.read_text(encoding="utf-8"))

    def test_record_fields_and_outcome_untouched(self):
        """判据 2：rolled_back True / rollback_result succeeded / outcome 未被改写。"""
        before = self.record()
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        after = self.record()
        self.assertIs(after["rolled_back"], True)
        self.assertEqual(after["rollback_result"], "succeeded")
        self.assertEqual(after["outcome"], before["outcome"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["exit_code"], before["exit_code"])
        self.assertEqual(after["recorded_at"], before["recorded_at"],
                         "回滚改写不得刷新原运行时间戳（否则挂起计次会复活旧失败）")

    def test_idempotent_second_call(self):
        """判据 1 后半：第二次 rollback 仍 0，日志行数不变、git status 不变。"""
        rollback(self.w, self.er, self.rid)
        log = evidence.log_path(self.er, self.vid)
        lines1 = len(log.read_text(encoding="utf-8").splitlines())
        status1 = subprocess.run(["git", "-C", str(self.w), "status", "--porcelain"],
                                 capture_output=True, text=True).stdout
        wd1 = V.digest_map(self.w)
        ed1 = V.digest_map(self.er)
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already rolled back", r.stdout)
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), lines1,
                         "重复回滚不得追加第二条日志")
        self.assertEqual(subprocess.run(["git", "-C", str(self.w), "status", "--porcelain"],
                                        capture_output=True, text=True).stdout, status1)
        self.assertEqual(V.digest_map(self.w), wd1, "重复回滚零写入（库内）")
        self.assertEqual(V.digest_map(self.er), ed1, "重复回滚零写入（证据根）")

    def test_log_gets_one_rollback_entry_with_evidence_line(self):
        rollback(self.w, self.er, self.rid)
        text = evidence.log_path(self.er, self.vid).read_text(encoding="utf-8")
        blocks, cur = [], None
        for line in text.splitlines():
            if line.startswith("## "):
                cur = [line]
                blocks.append(cur)
            elif cur is not None:
                cur.append(line)
        mine = [b for b in blocks if b[0].startswith(f"## {self.rid}")]
        self.assertEqual(len(mine), 2, "运行条目 + 回滚条目")
        self.assertTrue(any("rollback succeeded" in b[0] for b in mine), [b[0] for b in mine])
        for b in mine:
            self.assertEqual(len([l for l in b if l.startswith("- Evidence:")]), 1)

    def test_no_new_evidence_files(self):
        """回滚只改写既有记录，不新增证据文件。"""
        files_before = {p for p in self.er.rglob("*") if p.is_file() and ".git" not in p.parts}
        rollback(self.w, self.er, self.rid)
        files_after = {p for p in self.er.rglob("*") if p.is_file() and ".git" not in p.parts}
        self.assertEqual({str(p) for p in files_after}, {str(p) for p in files_before})

    def test_er_porcelain_clean_after_rollback(self):
        rollback(self.w, self.er, self.rid)
        out = subprocess.run(["git", "-C", str(self.er), "status", "--porcelain"],
                             capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), "", out)
        self.assertIn(f"rollback: {self.rid} succeeded",
                      subprocess.run(["git", "-C", str(self.er), "log", "--oneline"],
                                     capture_output=True, text=True).stdout)

    def test_recovery_set_is_changed_union_planned(self):
        """恢复集 = files_changed ∪ planned：planned 里的新建文件也要被清掉。"""
        rec = self.record()
        fresh = self.w / "raw" / "projects" / "planned-index.md"
        fresh.write_text("# half-written\n", encoding="utf-8")
        rec["applied"].append({"action": "probe", "target": "raw/projects",
                               "planned": ["raw/projects/planned-index.md"],
                               "files_changed": []})
        p = paths_mod.find_record(self.er, self.vid, self.rid)
        evidence.jsonio.write_json(p, rec)
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(fresh.exists(), "planned 路径按「可能已写」处理（§6.1）")

    def test_non_index_content_restored_byte_exact(self):
        """真实内容改写（模拟 upgrade 写 AGENTS.md）必须逐字节还原。"""
        rec = self.record()
        original = (self.w / "AGENTS.md").read_bytes()
        head = rec["head_before"]
        (self.w / "AGENTS.md").write_bytes(b"# rewritten by a run\n")
        rec["applied"].append({"action": "rewrite-declaration", "target": "AGENTS.md",
                               "planned": [], "files_changed": ["AGENTS.md"]})
        p = paths_mod.find_record(self.er, self.vid, self.rid)
        evidence.jsonio.write_json(p, rec)
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.w / "AGENTS.md").read_bytes(), original,
                         f"head={head} 的内容应逐字节还原")

    def test_readonly_runtime_copy_still_rolls_back(self):
        """判据 4：副本置 444/555 后 rollback 仍 0。"""
        copy = self.w / ".agents" / "skills" / "wikipara"
        for f in copy.rglob("*"):
            f.chmod(0o444 if f.is_file() else 0o555)
        copy.chmod(0o555)
        try:
            r = rollback(self.w, self.er, self.rid)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        finally:
            for f in sorted(copy.rglob("*"), reverse=True):
                f.chmod(0o755 if f.is_dir() else 0o644)
            copy.chmod(0o755)

    def test_failure_path_marks_failed_and_returns_one(self):
        """恢复失败（目标是本次运行没写过的目录 → rm 抛错）→ rollback_result=failed、退出 1。"""
        (self.w / "raw" / "notes" / "Stray-Dir").mkdir()
        rec = self.record()
        rec["applied"].append({"action": "probe", "target": "raw/notes/Stray-Dir",
                               "planned": [], "files_changed": ["raw/notes/Stray-Dir"]})
        evidence.jsonio.write_json(paths_mod.find_record(self.er, self.vid, self.rid), rec)
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        after = self.record()
        self.assertIs(after["rolled_back"], False)
        self.assertEqual(after["rollback_result"], "failed")
        self.assertEqual(after["outcome"], self.rec["outcome"], "失败也不改写 outcome")

    def test_rollback_not_blocked_by_suspend_or_dirty_or_version(self):
        """硬约束：挂起 / 脏树 / 版本不一致都不得挡住回滚（规格 §6/§8.3）。"""
        head = self.rec["head_before"]
        for i in range(3):
            c = _CtxLike(self.er, self.vid, head, f"20251213-10000{i}-qq0{i}")
            rec = evidence.new_record(c, "apply", {"tools_pack": str(self.w)})
            evidence.mark_finished(c, rec, "failed", 1)
            evidence.write_record(c, rec)
        (self.w / "wiki" / "index.md").write_text("# dirty\n", encoding="utf-8")
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=9.9.9"), encoding="utf-8")
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("suspended", r.stderr)

    def test_secret_index_never_written_by_rollback(self):
        secret = self.w / "raw" / "secret" / "index.md"
        secret.write_text("# hand-written\n", encoding="utf-8")
        st = secret.stat()
        r = rollback(self.w, self.er, self.rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(secret.read_bytes(), b"# hand-written\n")
        self.assertEqual(secret.stat().st_mtime_ns, st.st_mtime_ns)


class _CtxLike:
    def __init__(self, er, vid, head, run_id, vault=None):
        self.er = Path(er)
        self.vault = Path(vault) if vault else Path(er).parent
        self.vid = vid
        self.head_before = head
        self.run_id = run_id
        self.started_at = clock.now_utc()
        self.record_paths: "list[str]" = []


class SelfHeal(unittest.TestCase):
    """判据 5 后半：崩溃残留 → rollback 0 → stale_in_progress 不再包含它。"""

    def test_crash_then_rollback_clears_stale(self):
        w = V.build()
        try:
            er = w.parent / "ER"
            (w / "raw" / "notes" / "A.md").write_text("# a\n", encoding="utf-8")
            (w / "raw" / "projects" / "B.md").write_text("# b\n", encoding="utf-8")
            commit(w, "two pages")
            env = dict(os.environ)
            env["WIKIPARA_CRASH_AFTER"] = "1"
            subprocess.run(["python3", str(PACK / "scripts" / "maintenance.py"), "apply",
                            "--vault", str(w), "--evidence-root", str(er), "--json"],
                           capture_output=True, text=True, env=env)
            vid = paths_mod.vault_id(w)
            rid = sorted(p.stem for p in (er / vid).glob("*/*.json"))[0]
            self.assertEqual(evidence.stale_unfinished(er, vid, threshold=0), [rid])

            r = rollback(w, er, rid)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(evidence.stale_unfinished(er, vid, threshold=0), [])

            p = V.plan(w, "--evidence-root", str(er), "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn(rid, json.loads(p.stdout)["stale_in_progress"],
                             "回滚后 plan 不再告警该未终结记录")
            rec = json.loads(paths_mod.find_record(er, vid, rid).read_text(encoding="utf-8"))
            self.assertEqual(rec["status"], "in_progress", "回滚不得终结 status")
            self.assertIsNone(rec["outcome"])
            self.assertIs(rec["rolled_back"], True)
            v = verify_mod.verify(w, er, vid, rid, w / ".agents" / "skills" / "wikipara")
            self.assertNotEqual(v["verify_result"], "incomplete-run",
                                "已终结（rolled_back）后 verify 走正常比对路径")
        finally:
            V.cleanup(w)


if __name__ == "__main__":
    unittest.main()
