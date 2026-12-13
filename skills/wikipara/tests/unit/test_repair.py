"""S8 B7 解锁降级链与 `--repair` 边界（判据 3、4）。"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _factories  # noqa: F401
import _owner as OWNER
import _vaultfix as V
from lib import clock, compliance, paths as paths_mod, skillpack, upgrade

PACK = V.PACK


class RepairBase(unittest.TestCase):
    """结构已合规、只是声明/副本坏了的库——`--repair` 的适用面。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wp-rep-"))
        self.w = V.build()                       # 新包建 + 新包装副本
        self.er = self.tmp / "ER"
        self.vid = paths_mod.vault_id(self.w)
        self.copy = skillpack.runtime_copy(self.w)
        self.auth_digest = skillpack.pack_digest(PACK)
        V.init_er(self.er)
        V.git(self.w, "commit", "--allow-empty", "-qm", "ready")

    def tearDown(self):
        skillpack.rmtree_writable(self.tmp)

    def commit_vault(self, msg="fix"):
        V.git(self.w, "add", "-A")
        V.git(self.w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)

    def token(self, from_version: str, to_version: str = "2.0.0",
              impact: "dict | None" = None) -> Path:
        imp = impact if impact is not None else upgrade.empty_impact(from_version, to_version)
        return OWNER.mint(self.er, self.vid, from_version=from_version, to_version=to_version,
                          impact_hash=upgrade.impact_hash(imp))

    def apply(self, *extra: str):
        return V.run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(self.w),
                      "--evidence-root", str(self.er), *extra])

    def repair(self, token: str, *extra: str):
        return V.upgrade_cli(PACK, "repair", self.w, self.er, token, *extra)


class B7FourScenarios(RepairBase):
    """§10.6 第 7 步的四种「改坏」，断言形状统一：apply 2 → repair 0 → apply 0。"""

    def assert_repair_unlocks(self, label: str, from_version: str) -> None:
        a = self.apply()
        self.assertEqual(a.returncode, 2, f"{label}: apply 应被拒 → {a.stderr[:160]}")
        no_token = V.upgrade_cli(PACK, "repair", self.w, self.er, str(self.er / "none.json"))
        self.assertEqual(no_token.returncode, 2, f"{label}: --repair 无有效令牌必须 2")
        self.assertFalse((self.er / self.vid).exists(),
                         f"{label}: 2 分支不得建证据根内容")
        r = self.repair(str(self.token(from_version)), "--json")
        self.assertEqual(r.returncode, 0, f"{label}: repair 应成功 → {r.stderr[:200]}")
        rep = json.loads(r.stdout)
        self.assertEqual(rep["outcome"], "succeeded")
        self.assertEqual(rep["declared_after"], "2.0.0", f"{label}: 声明已修复为目标版")
        self.assertEqual(rep["copy_version"], "2.0.0")
        self.assertEqual(rep["upgrade_evidence"]["pack_digest_after"], self.auth_digest,
                         f"{label}: 换代后 digest == 权威 release digest")
        self.commit_vault(f"{label} repaired")
        a2 = self.apply("--json")
        self.assertEqual(a2.returncode, 0, f"{label}: repair 后 apply 应恢复 → {a2.stderr[:200]}")

    def test_i_declaration_deleted(self):
        agents = self.w / "AGENTS.md"
        agents.write_text("\n".join(l for l in agents.read_text(encoding="utf-8").splitlines()
                                    if not l.startswith("<!-- wikipara:")) + "\n", encoding="utf-8")
        self.commit_vault("drop declaration")
        self.assertIsNone(compliance.declared_version(self.w, compliance.load_manifest(PACK)))
        self.assert_repair_unlocks("(i) 声明删除", "2.0.0")

    def test_ii_declaration_garbled(self):
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=x.y"), encoding="utf-8")
        self.commit_vault("garble declaration")
        self.assert_repair_unlocks("(ii) 版本号乱码", "2.0.0")

    def test_iii_declaration_ahead(self):
        agents = self.w / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace(
            "version=2.0.0", "version=9.9.9"), encoding="utf-8")
        self.commit_vault("ahead declaration")
        self.assert_repair_unlocks("(iii) 声明超前", "9.9.9")     # 可解析 → 严格比对

    def test_iv_copy_tampered(self):
        skillpack.chmod_writable(self.copy)
        victim = self.copy / "rules" / "index-rules.md"
        victim.write_text(victim.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
        self.commit_vault("tamper copy")
        self.assertFalse(skillpack.verify_lock(self.copy, mode="runtime").ok)
        self.assert_repair_unlocks("(iv) 副本被篡改", "2.0.0")
        self.assertTrue(skillpack.verify_lock(skillpack.runtime_copy(self.w), mode="runtime").ok,
                        "换代后副本必须重新与锁一致")

    def test_upgrade_record_indexes_rebuilt_excludes_runtime_copy(self):
        """D-8：`indexes_rebuilt` 只记 <W> 内实际改写的 index.md，副本模板一律不计。"""
        old = V.make_old_pack(self.tmp / "oldpack-d8")
        w = V.build_old_vault(self.tmp / "d8", old_pack=old)
        er = V.init_er(self.tmp / "ER-d8")
        vid = paths_mod.vault_id(w)
        chk = V.upgrade_cli(PACK, "check", w, er, "--json")
        self.assertEqual(chk.returncode, 0, chk.stderr)
        h = json.loads(chk.stdout)["impact_hash"]
        tok = OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0", impact_hash=h)
        r = V.upgrade_cli(PACK, "approve", w, er, str(tok), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(Path(json.loads(r.stdout)["record_path"]).read_text(encoding="utf-8"))
        rebuilt = rec["evidence_surface"]["indexes_rebuilt"]
        self.assertTrue(rebuilt, "本次确有 index 被改写")
        self.assertFalse([p for p in rebuilt if p.startswith(".agents/")],
                         f"副本文件不得计入 indexes_rebuilt：{rebuilt}")
        self.assertTrue(all(p == "index.md" or p.endswith("/index.md") for p in rebuilt), rebuilt)
        self.assertNotIn("raw/secret/index.md", rebuilt)

    def test_repair_without_token_is_two(self):
        a = self.apply()
        self.assertEqual(a.returncode, 0, a.stderr)          # 基线本身可用
        r = V.run([str(PACK / "scripts" / "maintenance.py"), "upgrade", "--vault", str(self.w),
                   "--evidence-root", str(self.er / "none"), "--repair"])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("repair_without_token", r.stderr)


class RepairBoundaries(RepairBase):
    def test_repair_rejects_structure_changes(self):
        """判据 4：`--repair` 配含目录变更的影响清单 → 2（结构变更只能走 --approve）。

        用「旧版库」做 fixture：副本自带 1.9.0 清单，形态检查按它判，
        于是缺分区算「待升级差异」而不是「不合规库」。
        """
        old = V.make_old_pack(self.tmp / "oldpack")
        w2 = V.build_old_vault(self.tmp / "oldvault", old_pack=old)
        er2 = V.init_er(self.tmp / "ER2")
        vid2 = paths_mod.vault_id(w2)
        chk = V.upgrade_cli(PACK, "check", w2, er2, "--json")
        self.assertEqual(chk.returncode == 0, True, chk.stderr)
        impact = json.loads(chk.stdout)["impact"]
        self.assertTrue(upgrade.has_structure_changes(impact), impact["add_dirs"])
        tok = OWNER.mint(er2, vid2, from_version="1.9.0", to_version="2.0.0",
                         impact_hash=upgrade.impact_hash(impact))
        r = V.upgrade_cli(PACK, "repair", w2, er2, str(tok))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("repair_rejects_structure_changes", r.stderr)
        self.assertFalse((w2 / "raw" / "AIHome" / "Cron-Tasks").exists(),
                         "被拒的 repair 不得建目录")
        # 同一份令牌给 --approve 才能落地结构变更
        a = V.upgrade_cli(PACK, "approve", w2, er2, str(tok), "--json")
        self.assertEqual(a.returncode, 0, a.stderr)
        self.assertTrue((w2 / "raw" / "AIHome" / "Cron-Tasks" / "index.md").is_file())

    def test_repair_creates_no_directories(self):
        before = {p.relative_to(self.w).as_posix() for p in self.w.rglob("*") if p.is_dir()}
        r = self.repair(str(self.token("2.0.0")))
        self.assertEqual(r.returncode, 0, r.stderr)
        after = {p.relative_to(self.w).as_posix() for p in self.w.rglob("*") if p.is_dir()}
        self.assertEqual(before, after, "--repair 不动目录结构")

    def test_repair_impact_hash_must_match_empty_list(self):
        bogus = OWNER.mint(self.er, self.vid, from_version="2.0.0", to_version="2.0.0",
                           impact_hash="0" * 64)
        r = self.repair(str(bogus))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("token_impact_hash_mismatch", r.stderr)

    def test_repair_uses_copy_version_when_copy_also_broken(self):
        """声明与副本都不可信 → 跳过 from 比对（B7 最末一档）。"""
        agents = self.w / "AGENTS.md"
        agents.write_text("# AGENTS.md\n\n没有声明行\n", encoding="utf-8")
        skillpack.chmod_writable(self.copy)
        (self.copy / "skills-lock.json").unlink()
        self.commit_vault("break both")
        self.assertIsNone(compliance.declared_version(self.w, compliance.load_manifest(PACK)))
        self.assertIsNone(upgrade.runtime_copy_version(self.w))
        p = OWNER.mint(self.er, self.vid, from_version="0.0.0", to_version="2.0.0",
                       impact_hash=upgrade.impact_hash(upgrade.empty_impact("0.0.0", "2.0.0")))
        r = self.repair(str(p))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(compliance.declared_version(self.w, compliance.load_manifest(PACK)),
                         "2.0.0")


if __name__ == "__main__":
    unittest.main()
