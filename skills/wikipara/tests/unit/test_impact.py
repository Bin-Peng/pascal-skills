"""影响清单规范化与 impact_hash（S7 判据 3；规格 §15.4，技术方案 §10.1）。

钉三件事：① 键的插入序不影响 hash（递归排序）② 数值规范化 `1.0` == `1`
③ 同一清单两次生成同 hash、不同内容必不同 hash，且清单内容 == 被 hash 的字节。
"""
from __future__ import annotations

import hashlib
import json
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import _factories  # noqa: F401
import _vaultfix as V
from lib import compliance, jsonio, paths as paths_mod, skillpack, upgrade

PACK = V.PACK


def shuffle_keys(obj):
    """递归打乱 dict 的插入序（数组保持原序——规格要求「数组保持原序」）。"""
    if isinstance(obj, dict):
        items = list(obj.items())
        random.shuffle(items)
        return {k: shuffle_keys(v) for k, v in items}
    if isinstance(obj, list):
        return [shuffle_keys(v) for v in obj]
    return obj


class Normalization(unittest.TestCase):
    def test_integral_float_becomes_int(self):
        self.assertEqual(upgrade.normalize_numbers({"a": 1.0, "b": [2.0, {"c": 3.0}]}),
                         {"a": 1, "b": [2, {"c": 3}]})

    def test_one_point_zero_and_one_hash_equal(self):
        a = {"add_dirs": ["x"], "count": 1}
        b = {"add_dirs": ["x"], "count": 1.0}
        self.assertEqual(upgrade.impact_hash(a), upgrade.impact_hash(b))

    def test_bool_not_collapsed_to_int(self):
        self.assertNotEqual(upgrade.impact_hash({"f": True}), upgrade.impact_hash({"f": 1}),
                            "True 不该被当成 1")

    def test_canonical_bytes_shape(self):
        blob = jsonio.dumps_canonical({"b": 1, "a": [1, {"z": 1, "y": 2}]})
        self.assertFalse(blob.endswith(b"\n"))
        self.assertNotIn(b", ", blob)
        self.assertEqual(blob, jsonio.dumps_canonical({"a": [1, {"y": 2, "z": 1}], "b": 1}))


class HashStability(unittest.TestCase):
    def setUp(self):
        random.seed(20251213)
        self.impact = {
            "schema_version": 1, "from": "1.9.0", "to": "2.0.0",
            "add_dirs": ["raw/AIHome/Cron-Tasks", "raw/AIHome/Roles"],
            "add_indexes": ["raw/AIHome/Cron-Tasks/index.md"],
            "structure": [{"kind": "add", "path": "raw/AIHome/Cron-Tasks"},
                          {"kind": "index-missing", "path": "raw/notes/index.md"}],
            "declaration": {"current": "1.9.0", "target": "2.0.0"},
            "optional_extensions_kept": ["raw/notes/Learning"],
            "unchanged": ["raw", "raw/notes"],
            "cleanup_hint": [],
        }

    def test_insertion_order_does_not_matter(self):
        base = upgrade.impact_hash(self.impact)
        for _ in range(8):
            shuffled = shuffle_keys(self.impact)
            self.assertEqual(upgrade.impact_hash(shuffled), base)
            self.assertEqual(json.loads(jsonio.dumps_canonical(upgrade.normalize_numbers(shuffled)))
                             ["to"], "2.0.0")

    def test_array_order_is_preserved_and_matters(self):
        a = upgrade.impact_hash({"add_dirs": ["x", "y"]})
        b = upgrade.impact_hash({"add_dirs": ["y", "x"]})
        self.assertNotEqual(a, b, "数组保持原序（规格 §15.4），所以顺序变化要能被察觉")

    def test_content_change_changes_hash(self):
        base = upgrade.impact_hash(self.impact)
        other = dict(self.impact, to="2.1.0")
        self.assertNotEqual(upgrade.impact_hash(other), base)

    def test_hash_equals_sha256_of_canonical_bytes(self):
        blob = jsonio.dumps_canonical(upgrade.normalize_numbers(self.impact))
        self.assertEqual(upgrade.impact_hash(self.impact), hashlib.sha256(blob).hexdigest())

    def test_impact_passes_schema(self):
        self.assertEqual(upgrade.check_impact_schema(self.impact), [])
        self.assertEqual(upgrade.check_impact_schema(upgrade.empty_impact("2.0.0", "2.0.0")), [])


class BuildImpact(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-imp-"))
        self.w = self.tmp / "W"
        V.run([str(PACK / "scripts" / "create_vault.py"), "--vault", str(self.w)])
        self.manifest = compliance.load_manifest(PACK)
        self.old = dict(self.manifest, skill_version="1.9.0",
                        directories=[d for d in self.manifest["directories"]
                                     if d["path"] != "raw/AIHome/Cron-Tasks"])

    def tearDown(self):
        skillpack.rmtree_writable(self.w)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_dir_becomes_add_dirs_and_indexes(self):
        shutil.rmtree(self.w / "raw" / "AIHome" / "Cron-Tasks")
        impact = upgrade.build_impact(self.w, self.manifest, "1.9.0", self.old)
        self.assertEqual(impact["add_dirs"], ["raw/AIHome/Cron-Tasks"])
        self.assertEqual(impact["add_indexes"], ["raw/AIHome/Cron-Tasks/index.md"])
        self.assertIn({"kind": "add", "path": "raw/AIHome/Cron-Tasks"}, impact["structure"])
        self.assertEqual(upgrade.check_impact_schema(impact), [])

    def test_optional_extensions_are_recorded_not_added(self):
        (self.w / "raw" / "notes" / "Learning" / "deep").mkdir(parents=True)
        (self.w / "extra-topic").mkdir()          # 根级非清单目录：不算默认项
        impact = upgrade.build_impact(self.w, self.manifest, "2.0.0", self.manifest)
        self.assertIn("raw/notes/Learning", impact["optional_extensions_kept"])
        self.assertIn("raw/notes/Learning/deep", impact["optional_extensions_kept"])
        self.assertEqual(impact["add_dirs"], [], "可选扩展不得被当成待新增项")
        self.assertNotIn("extra-topic", impact["add_dirs"])
        self.assertNotIn("extra-topic", impact["optional_extensions_kept"])

    def test_secret_index_absence_is_not_a_diff(self):
        impact = upgrade.build_impact(self.w, self.manifest, "2.0.0", self.manifest)
        self.assertFalse([x for x in impact["add_indexes"] if "secret" in x],
                         impact["add_indexes"])

    def test_removed_dir_lands_in_cleanup_hint_and_structure(self):
        impact = upgrade.build_impact(self.w, self.manifest, "1.9.0", self.old)
        self.assertEqual(impact["cleanup_hint"], [])
        new_old = dict(self.old, directories=list(self.old["directories"]) +
                       [{"path": "raw/extra", "index": "required"}])
        (self.w / "raw" / "extra").mkdir(parents=True)
        impact = upgrade.build_impact(self.w, self.manifest, "1.9.0", new_old)
        self.assertIn("raw/extra", impact["cleanup_hint"])
        self.assertIn({"kind": "remove", "path": "raw/extra"}, impact["structure"])

    def test_written_list_bytes_equal_hashed_input(self):
        class Ctx:
            er = self.tmp / "ER"
            vid = "v" * 12
            head_before = "h" * 40
            record_paths: "list[str]" = []
        Ctx.er.mkdir(parents=True, exist_ok=True)
        impact = upgrade.build_impact(self.w, self.manifest, "1.9.0", self.old)
        path, h = upgrade.write_impact(Ctx, impact)
        self.assertEqual(path.name, f"upgrade-impact-{h}.json")
        raw = path.read_bytes()
        self.assertEqual(raw, jsonio.dumps_canonical(upgrade.normalize_numbers(impact)))
        self.assertFalse(raw.endswith(b"\n"))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), h)
        self.assertEqual(json.loads(raw)["to"], "2.0.0")


class UpgradeCLI(unittest.TestCase):
    """CLI 层的零写入与 record 命名（判据 1/2/6 的最小自动化）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-uc-"))
        self.w = self.tmp / "W"
        self.old = self.tmp / "oldpack"
        shutil.copytree(PACK, self.old, ignore=shutil.ignore_patterns("__pycache__", ".git"))
        mpath = self.old / "default-manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["skill_version"] = "1.9.0"
        m["directories"] = [d for d in m["directories"] if d["path"] != "raw/AIHome/Cron-Tasks"]
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n")
        subprocess.run(["python3", str(self.old / "scripts" / "pack_tool.py"), "lock",
                        "--dir", str(self.old)], capture_output=True, check=True)
        V.run([str(self.old / "scripts" / "create_vault.py"), "--vault", str(self.w),
               "--version", "1.9.0", "--with-snapshot"])
        shutil.rmtree(self.w / "raw" / "AIHome" / "Cron-Tasks")
        subprocess.run(["git", "-C", str(self.w), "init", "-q"], capture_output=True)
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "old vault"], capture_output=True)
        V.run([str(self.old / "scripts" / "maintenance.py"), "install", "--vault", str(self.w),
               "--source", str(self.old)])
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "install old copy"], capture_output=True)
        self.er = self.tmp / "ER"

    def tearDown(self):
        skillpack.rmtree_writable(self.w)
        skillpack.rmtree_writable(self.old)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def check(self, *extra: str):
        return V.run([str(PACK / "scripts" / "maintenance.py"), "upgrade", "--vault", str(self.w),
                      "--evidence-root", str(self.er), "--check", "--json", *extra])

    def test_reports_change_and_zero_vault_writes(self):
        before = V.digest_map(self.w)
        r = self.check()
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertTrue(rep["changed"])
        self.assertEqual(rep["from"], "1.9.0")
        self.assertEqual(rep["to"], "2.0.0")
        self.assertEqual(V.digest_map(self.w), before, "upgrade --check 必须库内零写入")

    def test_tools_pack_is_authoritative_pack(self):
        rep = json.loads(self.check().stdout)
        self.assertEqual(rep["baseline"]["tools_pack"], str(Path(PACK).resolve()))

    def test_impact_only_writes_list_and_twice_same_hash(self):
        h1 = json.loads(self.check().stdout)["impact_hash"]
        files = sorted(p.name for p in self.er.rglob("*") if p.is_file() and ".git" not in p.parts)
        self.assertTrue(all(n.startswith("upgrade-impact-") for n in files), files)
        h2 = json.loads(self.check().stdout)["impact_hash"]
        self.assertEqual(h1, h2)

    def test_apply_before_upgrade_is_refused(self):
        """规格 §10.6 第 1 步：未升级直接 apply → 2、零写入。"""
        (self.w / "raw" / "notes" / "n.md").write_text("# n\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "page"], capture_output=True)
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                   "--evidence-root", str(self.er)])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("version_mismatch", r.stderr)

    def test_hash_kill_writes_upgrade_record(self):
        """规格 §8.4：退出码 3 必须已建 ER 并写记录 + 日志；记录名 upgrade-<run_id>.json。"""
        snap = self.w / "raw" / "notes" / "Immutable-Snapshot.md"
        snap.write_text(snap.read_text(encoding="utf-8") + "\n<!-- tampered -->\n",
                        encoding="utf-8")
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "add", "-A"], capture_output=True)
        subprocess.run(["git", "-C", str(self.w), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "tamper"], capture_output=True)
        r = self.check()
        self.assertEqual(r.returncode, 3, r.stderr)
        vid = paths_mod.vault_id(self.w)
        recs = sorted((self.er / vid).glob("*/upgrade-*.json"))
        recs = [p for p in recs if not p.name.startswith("upgrade-impact-")]
        self.assertEqual(len(recs), 1, [str(p) for p in recs])
        rec = json.loads(recs[0].read_text(encoding="utf-8"))
        self.assertEqual(rec["kind"], "upgrade")
        self.assertEqual(rec["status"], "finished")
        self.assertEqual(rec["outcome"], "aborted-kill-condition")
        self.assertEqual(rec["exit_code"], 3)
        self.assertTrue(rec["evidence_surface"]["log_appended"])
        self.assertEqual(rec["evidence_commit"], "ok")
        log = self.er / vid / "maintenance-log.md"
        self.assertTrue(log.is_file() and rec["run_id"] in log.read_text(encoding="utf-8"))
        self.assertEqual(subprocess.run(["git", "-C", str(self.er), "status", "--porcelain"],
                                        capture_output=True, text=True).stdout.strip(), "")

    def test_intent_on_upgrade_is_two(self):
        r = self.check("--intent", "edit", "--path", "raw/notes/index.md")
        self.assertEqual(r.returncode, 2, r.stderr)


if __name__ == "__main__":
    unittest.main()
