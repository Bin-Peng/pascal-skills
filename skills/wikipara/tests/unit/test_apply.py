"""lib/apply.py + GATE ⑤⑥⑦（S3 判据 3–5；技术方案 §4.2/§4.3/§5.1/§6.1）。

覆盖面：T4–T9 调用次序、auto-apply 唯一写入与 `indexes_rebuilt` 相等、
pending-approval-only 零库内写入、hash kill → 3、B2 / B4 各行、version_drift、
「不 commit 目标库 / 库内零过程产物」。
"""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import clock, evidence, indexing, jsonio, paths as paths_mod, pipeline

PACK = V.PACK
RUNTIME = ".agents/skills/wikipara"


def git(w: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(w), *args],
                          capture_output=True, text=True).stdout


def make_ctx(w: Path, er: Path, *, rel=None, intent=None, as_json=False):
    return pipeline.Ctx(vault=w, vid=paths_mod.vault_id(w), pack=PACK,
                        tools_pack=w / pipeline.RUNTIME_COPY, argv=["apply"],
                        er=er, rel_paths=rel or [], intent=intent, as_json=as_json)


def staged(w: Path, rel: str, text: str = "# n\n") -> Path:
    """写一个内容页并提交：使索引 stale 而工作树干净。"""
    p = w / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    V.git(w, "add", "-A")
    V.git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"add {rel}")
    return p


class Apply(unittest.TestCase):
    def setUp(self):
        self.w = V.build()
        self.er = self.w.parent / "ER"

    def tearDown(self):
        V.cleanup(self.w)

    def run_apply(self, *extra):
        return V.run([str(PACK / "scripts" / "maintenance.py"), "apply",
                      "--vault", str(self.w), "--evidence-root", str(self.er), *extra])

    def record(self):
        hits = sorted((self.er / paths_mod.vault_id(self.w)).glob("*/*.json"))
        self.assertEqual(len(hits), 1, f"记录必须恰好一份：{hits}")
        return hits[0], json.loads(hits[0].read_text(encoding="utf-8"))

    # ---- 时序（§5.1）----

    def test_sequence_T4_T9(self):
        staged(self.w, "raw/notes/One.md")
        calls: "list[str]" = []
        orig = {n: getattr(evidence, n) for n in ("write_record", "append_log", "commit_root")}
        orig_write = indexing.write_index

        def wrap(name, fn, tag):
            def inner(*a, **kw):
                calls.append(tag)
                return fn(*a, **kw)
            return inner

        for name, tag in (("write_record", "record"), ("append_log", "log"),
                          ("commit_root", "commit")):
            setattr(evidence, name, wrap(name, orig[name], tag))
        indexing.write_index = wrap("write_index", orig_write, "index")
        try:
            rc = pipeline.run(pipeline.ApplyOperation(), make_ctx(self.w, self.er))
        finally:
            for name in orig:
                setattr(evidence, name, orig[name])
            indexing.write_index = orig_write
        self.assertEqual(rc, 0, calls)
        self.assertEqual(calls[0], "record", "T4 必须先落 in_progress 记录")
        self.assertTrue(all(c in ("record", "index") for c in calls[:calls.index("log")]),
                        "任何 index 写入都不得晚于日志追加")
        self.assertIn("index", calls)
        self.assertGreater(calls.count("record"), calls.count("index"),
                           "T5 每个文件先记账再落盘（§6.1）")
        self.assertEqual(calls[-1], "commit", "T9 收尾提交")
        self.assertLess(calls.index("log"), len(calls) - 1, "T8 日志在提交之前")
        self.assertLess(calls.index("index"), calls.index("log"), "T5 写入早于 T8")
        self.assertLess(calls.index("log"), len(calls) - 1)
        self.assertEqual(calls.count("commit"), 1, "一次运行一次 ER 提交")

    def test_indexes_rebuilt_equals_actual_changes(self):
        staged(self.w, "raw/notes/Two.md")
        r = self.run_apply("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, rec = self.record()
        rebuilt = rec["evidence_surface"]["indexes_rebuilt"]
        changed = [ln[3:].strip() for ln in
                   git(self.w, "status", "--porcelain").splitlines() if ln.strip()]
        self.assertEqual(sorted(rebuilt), sorted(changed),
                         "indexes_rebuilt 必须与实际发生的 index.md 改写集合相等")
        self.assertTrue(all(p.endswith("index.md") for p in rebuilt))

    def test_never_commits_vault(self):
        head_before = git(self.w, "rev-parse", "HEAD").strip()
        staged(self.w, "raw/projects/Three.md")
        head_staged = git(self.w, "rev-parse", "HEAD").strip()
        r = self.run_apply()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(self.w, "rev-parse", "HEAD").strip(), head_staged,
                         "apply 绝不 commit 目标库（R3）")
        self.assertNotEqual(head_before, head_staged)

    def test_no_vault_artifacts(self):
        staged(self.w, "raw/notes/Four.md")
        self.run_apply()
        for bad in ("runs", "maintenance-log.md"):
            self.assertFalse((self.w / bad).exists(), f"库内出现过程产物 {bad}")
        self.assertFalse(list(self.w.glob("acceptance-*.md")))

    # ---- 阻断型 / 仅登记型 ----

    def test_intent_gives_pending_approval_only(self):
        staged(self.w, "raw/notes/Five.md")            # 有可做的 auto-apply，仍必须让位
        before = V.digest_map(self.w)
        r = self.run_apply("--intent", "edit", "--path", "raw/notes/Five.md", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, rec = self.record()
        self.assertEqual(rec["outcome"], "pending-approval-only")
        self.assertEqual(rec["evidence_surface"]["indexes_rebuilt"], [])
        self.assertEqual(rec["intent"], {"kind": "edit", "paths": ["raw/notes/Five.md"]})
        self.assertTrue(rec["blocking"])
        self.assertEqual(rec["blocking"][0]["tier"], "pending-approval/blocking")
        self.assertEqual(V.digest_map(self.w), before, "阻断型待批运行必须库内零写入")
        self.assertEqual(git(self.w, "status", "--porcelain").strip(), "")

    def test_secret_intent_stays_advisory_and_auto_apply_runs(self):
        V.write_secret(self.w, "canary.md")
        staged(self.w, "raw/notes/Six.md")
        r = self.run_apply("--intent", "delete", "--path", "raw/secret/canary.md", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, rec = self.record()
        self.assertEqual(rec["outcome"], "succeeded")
        self.assertEqual(rec["blocking"], [])
        self.assertIn("raw/notes/index.md", rec["evidence_surface"]["indexes_rebuilt"])
        self.assertNotIn("raw/secret/index.md", rec["evidence_surface"]["indexes_rebuilt"])

    def test_advisory_never_blocks(self):
        V.write_secret(self.w, "canary.md")
        staged(self.w, "raw/notes/Seven.md")
        r = self.run_apply("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, rec = self.record()
        self.assertEqual(rec["outcome"], "succeeded")
        self.assertIn("secret-path", {c["type"] for c in rec["candidates"]})

    # ---- ⑥ hash kill ----

    def test_hash_error_aborts_with_three(self):
        snap = self.w / "raw" / "notes" / "Immutable-Snapshot.md"
        snap.write_text(snap.read_text(encoding="utf-8") + "\n<!-- tampered -->\n",
                        encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "inject hash")
        before = V.digest_map(self.w)
        r = self.run_apply("--json")
        self.assertEqual(r.returncode, 3, r.stderr)
        _, rec = self.record()
        self.assertEqual(rec["outcome"], "aborted-kill-condition")
        self.assertEqual(rec["evidence_surface"]["indexes_rebuilt"], [])
        self.assertEqual(V.digest_map(self.w), before, "关停分支不得写库内")
        log = evidence.log_path(self.er, paths_mod.vault_id(self.w)).read_text(encoding="utf-8")
        self.assertEqual(len([l for l in log.splitlines() if l.startswith("- Evidence:")]), 1)
        self.assertIn("aborted-kill-condition", git(self.er, "log", "--oneline"))

    # ---- ③ 前置（B2 / 脏树 / 空 HEAD / 非 git / 挂起）----

    def test_er_exists_but_not_git_is_two(self):
        self.er.mkdir(parents=True)
        staged(self.w, "raw/notes/Eight.md")
        before = V.digest_map(self.w)
        r = self.run_apply()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((self.er / ".git").exists(), "B2：绝不 git init")
        self.assertEqual(V.digest_map(self.w), before)

    def test_dirty_tree_is_two_and_zero_writes(self):
        staged(self.w, "raw/notes/Nine.md")
        (self.w / "wiki" / "index.md").write_text("# dirty\n", encoding="utf-8")
        before = V.digest_map(self.w)
        r = self.run_apply()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("dirty_tree", r.stderr)
        self.assertEqual(V.digest_map(self.w), before)
        self.assertFalse(self.er.exists(), "2 分支不得创建 ER")

    def test_empty_head_is_two(self):
        w2 = self.w.parent / "W2"
        (w2 / "raw" / "notes").mkdir(parents=True)
        (w2 / "wiki").mkdir()
        (w2 / "AGENTS.md").write_text("# a\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(w2), "init", "-q"], capture_output=True)
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(w2),
                   "--evidence-root", str(self.w.parent / "ER2")])
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_vault_not_git_is_two(self):
        staged(self.w, "raw/notes/Ten.md")
        subprocess.run(["rm", "-rf", str(self.w / ".git")], check=True)
        r = self.run_apply()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("vault_not_git", r.stderr)

    def _force_suspend(self):
        vid = paths_mod.vault_id(self.w)
        er = self.er
        ctx = evidence
        er.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(er), "init", "-q"], capture_output=True)
        head = git(self.w, "rev-parse", "HEAD").strip()
        for i in range(3):
            rid = f"20251213-10000{i}-aa0{i}"
            c = type("C", (), {"er": er, "vid": vid, "head_before": head, "run_id": rid,
                               "started_at": clock.now_utc(), "vault": self.w,
                               "record_paths": [], "intent": None,
                               "version_drift": False, "skill_version": "2.0.0",
                               "evidence_root_changed": False})()
            rec = evidence.new_record(c, "apply", {"tools_pack": str(self.w / RUNTIME)})
            evidence.mark_finished(c, rec, "failed", 1)
            evidence.write_record(c, rec)

    def test_suspended_plus_illegal_path_is_two(self):
        """B4 第一行：已挂起 + 参数非法 → 2（① 在 ② 之前）。"""
        self._force_suspend()
        before = V.digest_map(self.er)
        r = self.run_apply("--path", "../x")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(V.digest_map(self.er), before)

    def test_suspended_with_valid_params_is_four(self):
        """B4 第二行：已挂起 + 参数合法（即便脏树）→ 4，零写入（② 在 ③ 之前）。"""
        self._force_suspend()
        (self.w / "wiki" / "index.md").write_text("# dirty\n", encoding="utf-8")
        before_w = V.digest_map(self.w)
        before_er = V.digest_map(self.er)
        r = self.run_apply()                      # 挂起态就在 self.er 里
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("vault_suspended", r.stderr)
        self.assertEqual(V.digest_map(self.w), before_w, "4 必须库内零写入")
        self.assertEqual(V.digest_map(self.er), before_er, "4 必须库外零写入（含不新建记录）")

    def test_suspended_plan_with_er_is_four(self):
        self._force_suspend()
        r = V.plan(self.w, "--evidence-root", str(self.er))
        self.assertEqual(r.returncode, 4, r.stderr)

    def test_plan_with_er_ok_when_not_suspended(self):
        r = V.plan(self.w, "--evidence-root", str(self.er), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.er.exists(), "plan 带 ER 也不得创建它")

    # ---- version_drift ----

    def test_version_drift_allowed_and_flagged(self):
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=1.9.0"), encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "decl 1.9.0")
        r = self.run_apply("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, rec = self.record()
        self.assertTrue(rec["version_drift"], "声明≠执行但清单无差异 → 放行并标注（§15.3）")

    def test_version_mismatch_with_diff_is_two(self):
        # 形态检查只看目录，清单差异看 index 文件：删掉一个必需 index 制造「有差异」
        (self.w / "raw" / "notes" / "index.md").unlink()
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "drop index")
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=1.9.0"), encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "decl 1.9.0")
        r = self.run_apply()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("version_mismatch", r.stderr)

    def test_optional_extensions_are_not_a_diff(self):
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=1.9.0"), encoding="utf-8")
        ext = self.w / "raw" / "notes" / "Learning" / "Deep"
        ext.mkdir(parents=True)
        (ext / "page.md").write_text("# p\n", encoding="utf-8")
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "ext + decl")
        r = self.run_apply()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((ext / "page.md").exists(), "可选扩展不得被拒或被删")

    # ---- 失败注入 ----

    def test_write_failure_is_failed_and_keeps_partial_writes(self):
        staged(self.w, "raw/notes/A.md")
        staged(self.w, "raw/projects/B.md")
        (self.w / "raw" / "notes" / "index.md").chmod(0o444)
        (self.w / "raw" / "notes").chmod(0o555)
        try:
            r = self.run_apply("--json")
        finally:
            (self.w / "raw" / "notes").chmod(0o755)
            (self.w / "raw" / "notes" / "index.md").chmod(0o644)
        self.assertEqual(r.returncode, 1, r.stderr)
        _, rec = self.record()
        self.assertEqual(rec["outcome"], "failed")
        applied = rec["applied"][0]
        partial = set(applied["files_changed"]) | set(applied["planned"])
        self.assertTrue(partial, "失败动作的部分写入必须记账（§6.1）")
        for rel in applied["files_changed"]:
            self.assertTrue((self.w / rel).exists() or git(self.w, "status", "--porcelain"))


if __name__ == "__main__":
    unittest.main()
