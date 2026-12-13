"""样例构造器（派工单 S0 风险条款：S3 必须复用本文件的构造器）。

提供过 schema 校验用的合法样例，以及配套的「非法样例」构造器——
每个 schema 至少一正一负（S0 判据 3）。全部为纯数据，不触盘。
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = PACK_ROOT / "schemas"
SCRIPTS_DIR = PACK_ROOT / "scripts"
import sys

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

RECORD_PATH = "/tmp/wikipara-fixtures/ER/3a7f1c9d2b4e/6f0aa11/run-1.json"


def _h(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def valid_record(kind: str = "apply", status: str = "finished") -> dict:
    rec = {
        "run_id": "20251213-143201-a3f9",
        "kind": kind,
        "status": status,
        "outcome": "succeeded" if status == "finished" else None,
        "exit_code": 0 if status == "finished" else None,
        "started_at": "2025-12-13T14:32:01+00:00",
        "recorded_at": "2025-12-13T14:32:09+00:00",
        "finished_at": "2025-12-13T14:32:09+00:00" if status == "finished" else None,
        "vault": "/tmp/wikipara-fixtures/W",
        "vault_id": "3a7f1c9d2b4e",
        "head_before": "6f0aa11" + "0" * 57,
        "evidence_root": "/tmp/wikipara-fixtures/ER",
        "evidence_root_changed": False,
        "version_drift": False,
        "skill_version": "2.0.0",
        "intent": None,
        "baseline": {
            "tools_pack": "/tmp/wikipara-fixtures/W/.agents/skills/wikipara",
            "captured_at": "2025-12-13T14:32:02+00:00",
            "git": {"clean": True},
            "update_indexes": {"exit_code": 1, "checked": 10, "missing": [],
                                "stale": ["raw/notes/index.md"],
                                "secret_index": {"missing": ["raw/secret/index.md"], "stale": [],
                                                 "scope": "whole-vault",
                                                 "tier": "pending-approval/advisory"}},
            "lint": {"exit_code": 0, "errors": 0, "warnings": 3, "findings_count": 3,
                     "categories": {"links": 2, "inbox": 1}, "findings_digest": _h("f"),
                     "findings": []},
        },
        "post_check": {"update_indexes": {"exit_code": 0, "missing": [], "stale": []},
                        "lint": {"exit_code": 0, "errors": 0, "warnings": 3, "findings_count": 3},
                        "regressions": []},
        "candidates": [valid_candidate()],
        "blocking": [],
        "applied": [{
            "action": "rebuild-index",
            "target": "raw/notes/index.md",
            "planned": [],
            "files_changed": ["raw/notes/index.md"],
        }],
        "commands": [{"argv": ["update_indexes.py", "--vault", "…", "--check"], "exit_code": 1}],
        "evidence_surface": {
            "record_path": RECORD_PATH,
            "log_appended": True,
            "indexes_rebuilt": ["raw/notes/index.md"],
        },
        "evidence_commit": "ok",
        "stale_in_progress": [],
        "unknown_categories": [],
        "rolled_back": None,
        "rollback_result": None,
        "upgrade_evidence": None,
    }
    if kind == "upgrade":
        rec["kind"] = "upgrade"
        rec["baseline"]["tools_pack"] = str(PACK_ROOT)
        rec["upgrade_evidence"] = valid_upgrade_evidence()
    return rec


def invalid_record() -> dict:
    """缺 required（evidence_surface）+ 非法 run_id + 非法 status 三处违规。"""
    rec = copy.deepcopy(valid_record())
    del rec["evidence_surface"]
    rec["run_id"] = "run-1"
    rec["status"] = "done"
    return rec


def valid_candidate() -> dict:
    return {
        "id": "cnd-" + _h("c1")[:8],
        "tier": "auto-apply",
        "type": "index-stale",
        "target": "raw/notes/index.md",
        "detail": "子目录新增 1 页未登记",
        "scope": "path",
        "source": "indexing",
        "severity": "WARN",
    }


def invalid_candidate() -> dict:
    cand = copy.deepcopy(valid_candidate())
    cand["tier"] = "pending-approval/manual"  # 三档穷尽性之外的档位
    cand["scope"] = "vault"                    # 枚举外
    return cand


def valid_impact() -> dict:
    return {
        "schema_version": 1,
        "from": "2.0.0",
        "to": "2.1.0",
        "add_dirs": ["raw/AIHome/Agents"],
        "add_indexes": ["raw/AIHome/Agents/index.md"],
        "structure": [{"kind": "add", "path": "raw/AIHome/Agents"}],
        "declaration": {"current": "2.0.0", "target": "2.1.0"},
        "optional_extensions_kept": ["raw/notes/Learning"],
        "unchanged": ["raw/notes", "raw/projects"],
    }


def invalid_impact() -> dict:
    imp = copy.deepcopy(valid_impact())
    imp["to"] = "v2.1"                          # 非 semver
    imp["structure"] = [{"kind": "shrink", "path": "x"}]  # 枚举外
    return imp


def valid_token() -> dict:
    return {
        "approval_id": "appr-20251213-0001",
        "approver": "vault-owner",
        "approved_at": "2025-12-13T10:00:00+08:00",
        "from": "2.0.0",
        "to": "2.1.0",
        "impact_hash": _h("impact"),
        "status": "valid",
        "expires_at": "2025-12-20T10:00:00+08:00",
        "decision": "approved",
    }


def invalid_token() -> dict:
    tok = copy.deepcopy(valid_token())
    tok["status"] = "approved-once"              # 枚举外
    del tok["expires_at"]                        # 缺必填（过期即无效的依据）
    return tok


def valid_upgrade_evidence() -> dict:
    return {
        "impact_list_path": "/tmp/wikipara-fixtures/ER/3a7f1c9d2b4e/6f0aa11/upgrade-impact-" + _h("i") + ".json",
        "impact_hash": _h("impact"),
        "token_path": "/tmp/wikipara-fixtures/ER/3a7f1c9d2b4e/upgrade-approval-2.0.0-to-2.1.0.json",
        "token_sha256": _h("token"),
        "pack_digest_before": _h("before"),
        "pack_digest_after": _h("after"),
        "from": "2.0.0",
        "to": "2.1.0",
        "files_changed": ["AGENTS.md", "raw/AIHome/Agents/index.md"],
        "runtime_copy_version_after": "2.1.0",
        "repaired": False,
    }


def invalid_upgrade_evidence() -> dict:
    ev = copy.deepcopy(valid_upgrade_evidence())
    ev["pack_digest_after"] = "tooshshort"       # 非 64hex
    ev["files_changed"] = "AGENTS.md"            # 应为数组
    return ev


def valid_lock(files=None) -> dict:
    return {
        "skill": "wikipara",
        "version": "2.0.0",
        "pack_digest": _h("digest"),
        "files": files or {
            "SKILL.md": _h("skillmd"),
            "default-manifest.json": _h("manifest"),
            "scripts/maintenance.py": _h("maint"),
        },
    }


def invalid_lock() -> dict:
    lock = copy.deepcopy(valid_lock())
    lock["pack_digest"] = "Z" * 64               # 非小写 hex
    lock["files"]["rules/x.md"] = "nothash"      # 值非法
    return lock


def invalid_manifest(manifest: dict) -> dict:
    m = copy.deepcopy(manifest)
    m["skill_version"] = "2.0"                   # 非 semver（R10 定案 2.0.0 的形态约束）
    m["directories"][6]["index"] = "recommended"  # raw/secret 的 optional 档改坏
    return m
