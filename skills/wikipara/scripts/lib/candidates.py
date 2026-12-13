"""plan 候选分级 + secret 枚举 + --intent 归口（技术方案 §2.3 / §5 / §10.8；规格 §5/§6）。

切片归属：S2。

三档穷尽性只覆盖 auto-apply / report-only / advisory（规格 §5）：
  - **auto-apply**：目录 index.md 重建（可从 update_indexes --check 的 missing/stale 直接派生）；
  - **report-only**：内容级 lint 发现、wiki 导航未登记、inbox 滞留、contested/stale/low；
  - **pending-approval/advisory**：`raw/secret/` 路径级候选（只 lstat，绝不 open）。

**blocking 不参与 plan 分级**（规格 V2.7 B-4）：它由调用者显式内容写入请求触发
（`apply --intent K --path P`），本模块只提供 `blocking_candidates()` 供 apply 归口；
`plan` 侧由 CLI 的 check_params 直接拒绝 `--intent`（→ 2）。

`--path` 交集（规格 §6 R13）：`--path` 只收窄 auto-apply 与路径型 lint；
全库类（secret 枚举、inbox 滞留、contested、wiki 导航）**始终全库评估**，
输出标注 `scope: whole-vault`。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

TIER_AUTO = "auto-apply"
TIER_REPORT = "report-only"
TIER_ADVISORY = "pending-approval/advisory"
TIER_BLOCKING = "pending-approval/blocking"

TIER_ORDER = {TIER_AUTO: 0, TIER_REPORT: 1, TIER_ADVISORY: 2, TIER_BLOCKING: 3}

# 全库类 report-only：永不因 --path 收窄（规格 §6 R13）
WHOLE_VAULT_CATEGORIES = {"inbox", "contested", "wiki-nav", "orphans", "secret-enum"}


@dataclass(frozen=True)
class Candidate:
    id: str
    tier: str
    type: str
    target: str
    detail: str
    scope: str
    source: str
    severity: str

    def as_dict(self) -> dict:
        return {
            "id": self.id, "tier": self.tier, "type": self.type,
            "target": self.target, "detail": self.detail, "scope": self.scope,
            "source": self.source, "severity": self.severity,
        }


def cid(*parts: object) -> str:
    blob = "\0".join(str(p) for p in parts)
    return "cnd-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:10]


def _mk(tier: str, type_: str, target: str, detail: str, scope: str,
        source: str, severity: str) -> Candidate:
    return Candidate(cid(tier, type_, target), tier, type_, target, detail, scope, source, severity)


def index_candidates(ui: dict, *, narrowed: bool) -> "list[Candidate]":
    """update_indexes --check 的 missing/stale → auto-apply；secret 部分 → advisory。"""
    scope = "path" if narrowed else "whole-vault"
    out: "list[Candidate]" = []
    for p in ui.get("missing", []):
        out.append(_mk(TIER_AUTO, "index-missing", p, "目录缺 index.md", scope, "indexing", "WARN"))
    for p in ui.get("stale", []):
        out.append(_mk(TIER_AUTO, "index-stale", p, "index.md 内容过期", scope, "indexing", "WARN"))
    secret = ui.get("secret_index") or {}
    for p in secret.get("missing", []):
        out.append(_mk(TIER_ADVISORY, "secret-index-missing", p,
                       "路径级仅登记型待批，未读取内容", "whole-vault", "secret-enum", "INFO"))
    for p in secret.get("stale", []):
        out.append(_mk(TIER_ADVISORY, "secret-index-stale", p,
                       "路径级仅登记型待批，未读取内容", "whole-vault", "secret-enum", "INFO"))
    return out


def is_secret_rel(rp: str) -> bool:
    parts = Path(rp).parts
    return len(parts) >= 2 and parts[0] == "raw" and parts[1] == "secret"


def in_scope(target: str, scopes: "list[str] | None") -> bool:
    """路径型候选的收窄判定（规格 §6 R13）：目标在 scope 子树内，
    或 scope 落在该目标目录里（目录 index 要列出它）。"""
    if not scopes:
        return True
    t = Path(target).parts
    for s in scopes:
        sp = Path(s).parts
        if t[: len(sp)] == sp:
            return True
        tdir = t[:-1] if Path(target).suffix else t
        if sp[: len(tdir)] == tdir:
            return True
    return False


def lint_candidates(findings: "list[dict]", *, narrowed: bool) -> "list[Candidate]":
    out: "list[Candidate]" = []
    for f in findings:
        cat = f.get("category", "")
        target = f.get("path", "")
        # 路径优先（规格 §5）：指向 raw/secret/** 的发现恒归 advisory（仅登记型）
        if is_secret_rel(target):
            out.append(_mk(TIER_ADVISORY, cat or "secret-path", target, f.get("message", ""),
                           "whole-vault", "secret-enum", f.get("severity", "INFO")))
            continue
        scope = "whole-vault" if (cat in WHOLE_VAULT_CATEGORIES or not narrowed) else "path"
        out.append(_mk(TIER_REPORT, cat, target, f.get("message", ""),
                       scope, "lint", f.get("severity", "WARN")))
    return out


def secret_candidates(vault: Path) -> "list[Candidate]":
    """raw/secret/ 路径级枚举（规格 §5 契约）：只做目录遍历与 lstat，**绝不 open**。

    输出每个常规文件（含 index.md）一条 advisory；detail 固定为契约原文，
    不写大小/mtime 之外的任何元数据，更不写内容。
    """
    root = Path(vault) / "raw" / "secret"
    out: "list[Candidate]" = []
    if not root.is_dir():
        return out
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            # 只用 lstat 级元数据判定类型：不跟随符号链接、不打开文件
            relp = Path(entry.path).relative_to(Path(vault)).as_posix()
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                out.append(_mk(TIER_ADVISORY, "secret-path", relp,
                               "路径级仅登记型待批，未读取内容",
                               "whole-vault", "secret-enum", "INFO"))
            elif entry.is_symlink():
                # D-1：secret 区内的 symlink 只做 lstat 登记，绝不解析目标
                out.append(_mk(TIER_ADVISORY, "secret-path", relp,
                               "路径级仅登记型待批，未读取内容（符号链接，未解析目标）",
                               "whole-vault", "secret-enum", "INFO"))
    return sorted(out, key=lambda c: c.target)


def blocking_candidates(intent_kind: str, targets: "list[str]") -> "list[Candidate]":
    """调用者显式内容写入请求 → blocking 归口（apply 侧使用；plan 不产出）。

    路径优先（规格 §5）：指向 raw/secret/** 的目标恒归 advisory，不得触发 blocking。
    """
    out: "list[Candidate]" = []
    for target in targets:
        if is_secret_rel(target):
            out.append(_mk(TIER_ADVISORY, "secret-path", target,
                           "路径级仅登记型待批，未读取内容",
                           "whole-vault", "intent", "INFO"))
            continue
        out.append(_mk(TIER_BLOCKING, f"content-{intent_kind}", target,
                       f"调用者请求 {intent_kind}；需库所有者审批", "path", "intent", "ERROR"))
    return out


def _dedupe(cands: "list[Candidate]") -> "list[Candidate]":
    """去重规则（§11.1 candidates 组）：advisory 按 (tier, target) 去重（secret 双命中
    只保留一条）；其余按 (tier, type, target) —— 同一路径的不同类别发现各自保留。"""
    seen: "set[tuple]" = set()
    out: "list[Candidate]" = []
    for c in sorted(cands, key=lambda c: (TIER_ORDER[c.tier], c.type, c.target)):
        key = ((c.tier, c.target) if c.tier == TIER_ADVISORY
               else (c.tier, c.type, c.target))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def collect(vault: Path, ui: dict, findings: "list[dict]", *,
            narrowed: bool, paths: "list[str] | None" = None,
            include_secret: bool = True) -> "list[Candidate]":
    """plan 的候选全集：auto-apply + report-only + advisory（不含 blocking）。

    `--path` 只收窄 auto-apply 与路径型 lint；全库类（inbox / contested / wiki-nav /
    orphans）与 secret 枚举始终全库评估（规格 §6 R13）。
    """
    scopes = paths or None
    cands = [c for c in index_candidates(ui, narrowed=bool(scopes))
             if c.tier == TIER_ADVISORY or in_scope(c.target, scopes)]
    cands += [c for c in lint_candidates(findings, narrowed=bool(scopes))
              if c.tier == TIER_ADVISORY or c.scope == "whole-vault" or in_scope(c.target, scopes)]
    if include_secret:
        existing = {(c.tier, c.target) for c in cands}
        for c in secret_candidates(vault):
            if (c.tier, c.target) not in existing:
                cands.append(c)
    return _dedupe(cands)


def summarize(cands: "list[Candidate]") -> dict:
    by_tier: "dict[str, int]" = {}
    for c in cands:
        by_tier[c.tier] = by_tier.get(c.tier, 0) + 1
    return {"total": len(cands), "by_tier": by_tier}
