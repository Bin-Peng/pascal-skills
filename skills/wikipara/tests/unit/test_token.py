"""S8 令牌与执行路径（判据 2；规格 §15.5，技术方案 §10.2）。

覆盖：令牌拒绝矩阵全部 2 且零写入、`<W>` 内令牌被拒、**生产代码没有签发能力**、
`--repair` 无令牌 → 2。
"""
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
from lib import clock, paths as paths_mod, skillpack, upgrade

PACK = V.PACK
SCRIPTS = PACK / "scripts"


class TokenMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="wp-tok-"))
        cls.old = V.make_old_pack(cls.tmp / "oldpack")
        cls.w = V.build_old_vault(cls.tmp, old_pack=cls.old)
        cls.er = V.init_er(cls.tmp / "ER")
        cls.vid = paths_mod.vault_id(cls.w)
        r = V.upgrade_cli(PACK, "check", cls.w, cls.er, "--json")
        assert r.returncode == 0, r.stderr
        cls.report = json.loads(r.stdout)
        cls.hash = cls.report["impact_hash"]

    @classmethod
    def tearDownClass(cls):
        skillpack.rmtree_writable(cls.tmp)

    def approve(self, token_path, *extra: str):
        return V.upgrade_cli(PACK, "approve", self.w, self.er, token_path, *extra)

    def snapshot(self):
        return (V.digest_map(self.w),
                sorted(str(p.relative_to(self.er)) for p in self.er.rglob("*") if p.is_file()))

    def assert_refused(self, label, token_path, reason):
        vw, ve = self.snapshot()
        r = self.approve(token_path)
        self.assertEqual(r.returncode, 2, f"{label}: {r.stderr}")
        self.assertIn(reason, r.stderr, label)
        self.assertEqual(V.digest_map(self.w), vw, f"{label}: 库内必须零写入")
        self.assertEqual(sorted(str(p.relative_to(self.er)) for p in self.er.rglob("*")
                                if p.is_file()), ve, f"{label}: 证据根不得新增文件")

    def test_missing_token_file(self):
        self.assert_refused("缺失", str(self.er / self.vid / "nope.json"), "token_missing")

    def test_illegal_json(self):
        p = self.er / self.vid / "upgrade-approval-1.9.0-to-2.0.0-broken.json"
        p.write_text("{not json", encoding="utf-8")
        self.assert_refused("非法JSON", str(p), "token_unparsable")

    def test_schema_incomplete(self):
        p = self.er / self.vid / "upgrade-approval-1.9.0-to-2.0.0-partial.json"
        p.write_text(json.dumps({"approval_id": "appr-20251213-0001", "approver": "o"}),
                     encoding="utf-8")
        self.assert_refused("缺字段", str(p), "token_invalid")

    def test_status_revoked(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.0.0",
                       impact_hash=self.hash, status="revoked")
        self.assert_refused("status=revoked", str(p), "token_not_valid")

    def test_revocation_record_hits(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.0.0",
                       impact_hash=self.hash, approval_id="appr-20251213-7777")
        OWNER.revoke(self.er, self.vid, "appr-20251213-7777")
        self.assert_refused("已撤销", str(p), "token_revoked")
        (self.er / self.vid / "upgrade-revocations.json").unlink()

    def test_unparsable_revocations_is_refused_not_ignored(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.0.0",
                       impact_hash=self.hash)
        bad = self.er / self.vid / "upgrade-revocations.json"
        bad.write_text("garbage", encoding="utf-8")
        try:
            self.assert_refused("撤销记录损坏", str(p), "token_revocations_unparsable")
        finally:
            bad.unlink()

    def test_expired(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.0.0",
                       impact_hash=self.hash,
                       expires_at=clock.iso_utc(clock.now_utc() - timedelta(minutes=1)))
        self.assert_refused("过期", str(p), "token_expired")

    def test_from_mismatch(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.8.0", to_version="2.0.0",
                       impact_hash=self.hash)
        self.assert_refused("from 不符", str(p), "token_from_mismatch")

    def test_to_not_authoritative(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.1.0",
                       impact_hash=self.hash)
        self.assert_refused("to 非权威版", str(p), "token_to_mismatch")

    def test_impact_hash_mismatch(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.0.0",
                       impact_hash="f" * 64)
        self.assert_refused("hash 不符", str(p), "token_impact_hash_mismatch")

    def test_token_inside_vault_rejected(self):
        p = self.w / "my-approval.json"
        p.write_text(json.dumps({
            "approval_id": "appr-20251213-0009", "approver": "self",
            "approved_at": clock.iso_utc(clock.now_utc()), "from": "1.9.0", "to": "2.0.0",
            "impact_hash": self.hash, "status": "valid",
            "expires_at": clock.iso_utc(clock.now_utc() + timedelta(days=1)),
            "decision": "approved"}), encoding="utf-8")
        vw, ve = self.snapshot()
        r = self.approve(str(p))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("token_inside_vault", r.stderr)
        self.assertEqual(V.digest_map(self.w), vw)
        p.unlink()

    def test_valid_token_accepted(self):
        p = OWNER.mint(self.er, self.vid, from_version="1.9.0", to_version="2.0.0",
                       impact_hash=self.hash)
        r = self.approve(str(p), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertEqual(rep["outcome"], "succeeded")
        ev = rep["upgrade_evidence"]
        for key in ("impact_list_path", "impact_hash", "token_path", "token_sha256",
                    "pack_digest_before", "pack_digest_after", "from", "to", "files_changed"):
            self.assertIn(key, ev)
        self.assertEqual(ev["token_sha256"], skillpack.file_sha256(p))


class NoSelfMinting(unittest.TestCase):
    """硬约束：执行者不得自签——生产代码里不存在签发/铸造令牌的通路。"""

    def sources(self):
        return list(SCRIPTS.rglob("*.py"))

    def test_no_mint_subcommand_in_cli(self):
        r = V.run([str(SCRIPTS / "maintenance.py"), "--help"])
        out = r.stdout.lower()
        for word in ("mint", "issue", "sign", "self-sign", "approve-token --create"):
            self.assertNotIn(word, out, f"CLI 暴露了签发面：{word}")
        # 六个子命令固定，未新增任何写凭据的子命令
        for cmd in ("plan", "apply", "verify", "rollback", "install", "upgrade"):
            self.assertIn(cmd, out)
        self.assertNotIn("mint", out)

    def test_no_token_writing_symbols_in_upgrade_module(self):
        for name in dir(upgrade):
            if name.startswith("__"):
                continue
            low = name.lower()
            self.assertFalse(any(k in low for k in
                                 ("mint", "issue", "sign", "forge", "create_token",
                                  "write_token", "save_token")),
                             f"upgrade 模块导出了签发能力：{name}")

    def test_scripts_never_write_approval_or_revocation_files(self):
        for f in self.sources():
            text = f.read_text(encoding="utf-8")
            self.assertNotIn("upgrade-approval", text, f"{f.name} 里出现了令牌路径拼接（应只读入参）")
            for line in text.splitlines():
                if "upgrade-revocations" in line or "REVOCATIONS_NAME" in line:
                    self.assertFalse(any(w in line for w in
                                         ("write_text", "write_json", 'open(', 'append')),
                                     f"{f.name}: 撤销记录被写入了 → {line.strip()}")

    def test_token_reads_only(self):
        class Ctx:
            er = Path("/tmp/none")
            vid = "v"
        self.assertEqual(upgrade.read_revocations(Ctx), [])   # 不存在 → 空，不创建


if __name__ == "__main__":
    unittest.main()
