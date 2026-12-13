"""upgrade — 影响清单、`impact_hash`、令牌校验、目录迁移执行、副本换代与升级记录。

切片归属：S7 交付 `--check`；**S8 交付 `--approve` / `--repair`**（规格 §15.4–§15.8）。

安全边界（写在这里，也写在 rules 里）：
  - **本模块不提供任何签发/铸造令牌的能力**——规格 §15.1/§15.5 规定令牌只能由
    库所有者（协调者可代记）写，执行升级的 agent 只读。验收测试里的「模拟所有者」
    只存在于 `tests/unit/_owner.py`，生产路径没有这个能力（`test_token.py` 有断言）。
  - 令牌必须在 `<W>` 外（防止库内自签）；撤销记录 append-only，只降权不恢复。
  - `--check` 库内零写入；`--approve` 只做影响清单列出的变更；
    `--repair` 只重写 `AGENTS.md` 声明 + 换代副本，**不动目录结构**。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

from lib import baseline as baseline_mod
from lib import clock, compliance, evidence, indexing, jsonio, pipeline, skillpack
from lib.errors import Aborted, Failed, Refused

IMPACT_SCHEMA = "impact.schema.json"
TOKEN_SCHEMA = "token.schema.json"
REVOCATIONS_NAME = "upgrade-revocations.json"


# ================================================================ 规范化与 hash

def normalize_numbers(obj):
    """递归把「数学上为整数的 float」写成 int（1.0 → 1），保证同值同字节。

    非整数 float 转成定点文本（规格 §15.4：数值统一为整数或十进制定点文本）。
    bool 不参与（True 不该被当成 1）。
    """
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return int(obj) if obj.is_integer() else repr(obj)
    if isinstance(obj, (list, tuple)):
        return [normalize_numbers(v) for v in obj]
    if isinstance(obj, dict):
        return {k: normalize_numbers(v) for k, v in obj.items()}
    return obj


def canonical_bytes(impact: dict) -> "bytes":
    return jsonio.dumps_canonical(normalize_numbers(impact))


def impact_hash(impact: dict) -> str:
    return hashlib.sha256(canonical_bytes(impact)).hexdigest()


# ================================================================ 影响清单

def _manifest_dirs(manifest: dict) -> "dict[str, dict]":
    return {d["path"]: d for d in (manifest or {}).get("directories", []) if "path" in d}


def old_manifest_of(copy: Path) -> "dict | None":
    """库内运行时副本自带的 default-manifest.json = 库当前声明版本的那份清单。"""
    path = Path(copy) / "default-manifest.json"
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def build_impact(vault: Path, new_manifest: dict, declared: str,
                 old_manifest: "dict | None") -> dict:
    """默认清单 vs 库现状的差异（**不含可选扩展**、不含 raw/secret/index.md 缺失）。"""
    vault = Path(vault)
    new_dirs = _manifest_dirs(new_manifest)
    old_dirs = _manifest_dirs(old_manifest or {})
    add_dirs = [p for p in sorted(new_dirs) if not (vault / p).is_dir()]
    add_indexes: "list[str]" = []
    structure: "list[dict]" = [{"kind": "add", "path": p} for p in add_dirs]
    for p, entry in sorted(new_dirs.items()):
        if entry.get("index") != "required":
            continue
        index_rel = "index.md" if p == "." else f"{p}/index.md"
        if not (vault / index_rel).is_file():
            add_indexes.append(index_rel)
            structure.append({"kind": "index-missing", "path": index_rel})
    removed = [p for p in sorted(old_dirs) if p not in new_dirs and (vault / p).is_dir()]
    structure.extend({"kind": "remove", "path": p} for p in removed)

    kept: "list[str]" = []
    for d in sorted(p for p in vault.rglob("*") if p.is_dir()):
        rel = d.relative_to(vault).as_posix()
        parts = Path(rel).parts
        if parts[0] not in ("raw", "wiki") or rel in new_dirs:
            continue
        if parts[:2] == ("raw", "secret"):
            continue
        kept.append(rel)
    unchanged = [p for p in sorted(new_dirs) if p not in add_dirs and p not in removed]
    return {
        "schema_version": 1,
        "from": declared,
        "to": new_manifest["skill_version"],
        "add_dirs": sorted(add_dirs),
        "add_indexes": sorted(add_indexes),
        "structure": structure,
        "declaration": {"current": declared, "target": new_manifest["skill_version"]},
        "optional_extensions_kept": sorted(kept),
        "unchanged": unchanged,
        "cleanup_hint": sorted(removed),      # 删除项只提示，不自动删（V2 口径）
    }


def empty_impact(declared: str, to_version: str) -> dict:
    """`--repair` 用的「无结构差异」清单（技术方案 §10.6 规则 3）。"""
    return {
        "schema_version": 1, "from": declared, "to": to_version,
        "add_dirs": [], "add_indexes": [], "structure": [],
        "declaration": {"current": declared, "target": to_version},
        "optional_extensions_kept": [], "unchanged": [], "cleanup_hint": [],
    }


def has_structure_changes(impact: dict) -> bool:
    return bool(impact.get("add_dirs") or impact.get("add_indexes")
                or impact.get("cleanup_hint")
                or [s for s in impact.get("structure", []) if s.get("kind") != "index-missing"])


def write_impact(ctx, impact: dict) -> "tuple[Path, str]":
    """写清单（内容 == 被 hash 的字节，无尾随换行）并返回 (路径, impact_hash)。"""
    blob = canonical_bytes(impact)
    h = hashlib.sha256(blob).hexdigest()
    path = evidence.impact_path(ctx, h)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    ctx.record_paths.append(str(path))
    return path, h


# ================================================================ 令牌（§15.5）

def revocations_path(er: Path, vid: str) -> Path:
    return Path(er) / vid / REVOCATIONS_NAME


def read_revocations(ctx) -> "list[str]":
    """撤销记录（append-only 数组）。文件在但读不出结构 → 保守拒绝（无法证明未撤销）。"""
    p = revocations_path(ctx.er, ctx.vid)
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused("token_revocations_unparsable",
                      f"撤销记录不可解析，无法证明令牌未撤销：{exc}")
    if isinstance(raw, dict):
        raw = raw.get("revocations", [])
    if not isinstance(raw, list):
        raise Refused("token_revocations_unparsable", "撤销记录不是数组")
    out: "list[str]" = []
    for item in raw:
        if isinstance(item, dict) and item.get("approval_id"):
            out.append(str(item["approval_id"]))
    return out


def read_token(path: str, vault: Path) -> "tuple[Path, dict]":
    p = Path(path)
    if not p.is_absolute():
        raise Refused("token_relative_path", f"令牌路径必须是绝对路径：{path!r}")
    rp = p.resolve()
    if rp == Path(vault) or Path(vault) in rp.parents:
        raise Refused("token_inside_vault",
                      f"令牌必须在 <W> 外（防止库内自签）：{path!r}")
    if not rp.is_file():
        raise Refused("token_missing", f"令牌不存在：{rp}")
    try:
        obj = json.loads(rp.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Refused("token_unparsable", f"令牌 JSON 非法：{exc}")
    if not isinstance(obj, dict):
        raise Refused("token_unparsable", "令牌不是 JSON 对象")
    from lib import schema
    s = schema.load_schema(Path(__file__).resolve().parents[2] / "schemas" / TOKEN_SCHEMA)
    errs = schema.validate(s, obj)
    if errs:
        raise Refused("token_invalid", "; ".join(errs))
    return rp, obj


def runtime_copy_version(vault: Path) -> "str | None":
    """B7 降级链的 from 基线：副本内 skills-lock.json 的 version；读不到返回 None。"""
    try:
        return skillpack.read_lock(skillpack.runtime_copy(vault)).get("version")
    except (OSError, ValueError, FileNotFoundError):
        return None


def verify_token(ctx, token_path: str, expected_hash: str, mode: str) -> dict:
    """§10.2 的校验顺序，任一不满足 → Refused(2)、零写入。

    1 存在且可解析（含 schema 必填/类型）→ 2 status=valid → 3 不在撤销记录里
    4 `from` 比对（--repair 声明不可解析时按 B7 降级）→ 5 `to` == 权威版
    6 `impact_hash` == 当前清单重算值 → 7 未过期（与执行者 UTC 时钟比）
    """
    rp, token = read_token(token_path, ctx.vault)
    if token["status"] != "valid":
        raise Refused("token_not_valid", f"令牌 status={token['status']!r}（只接受 valid）")
    if token["approval_id"] in read_revocations(ctx):
        raise Refused("token_revoked", f"approval_id={token['approval_id']} 已被撤销")
    declared = ctx.declared
    if mode == "repair" and declared is None:
        copy_v = runtime_copy_version(ctx.vault)
        if copy_v is None:
            ctx.token_from_basis = "<跳过：声明与副本都不可信>"
        else:
            ctx.token_from_basis = f"副本版本 {copy_v}（B7 降级）"
            if token["from"] != copy_v:
                raise Refused("token_from_mismatch",
                              f"令牌 from={token['from']} ≠ 副本版本 {copy_v}")
    else:
        ctx.token_from_basis = f"声明 {declared}"
        if declared is None:
            raise Refused("declaration_unparsable",
                          "AGENTS.md 版本声明缺失或不可解析；先跑 upgrade --repair（§15.3）")
        if token["from"] != declared:
            raise Refused("token_from_mismatch",
                          f"令牌 from={token['from']} ≠ 库声明 {declared}")
    if token["to"] != ctx.manifest["skill_version"]:
        raise Refused("token_to_mismatch",
                      f"令牌 to={token['to']} ≠ 权威版 {ctx.manifest['skill_version']}")
    if token["impact_hash"] != expected_hash:
        if mode == "repair" and getattr(ctx, "structure_hash", "") == token["impact_hash"]:
            raise Refused("repair_rejects_structure_changes",
                          "--repair 只重写声明并换代副本，不动目录结构；令牌配的是含目录变更的"
                          "影响清单，请改走 upgrade --approve（规格 §15.3/§15.6）")
        raise Refused("token_impact_hash_mismatch",
                      f"令牌 impact_hash={token['impact_hash'][:12]}… ≠ 当前清单 "
                      f"{expected_hash[:12]}…（库状态变了，重新 --check 并再签）")
    try:
        expires = clock.parse_iso(token["expires_at"], field="expires_at")
    except Refused:
        raise Refused("token_invalid", f"expires_at 不可解析：{token['expires_at']!r}")
    if expires <= clock.now_utc():
        raise Refused("token_expired",
                      f"令牌已于 {token['expires_at']} 过期（解析后比较，非字符串比较）")
    ctx.token = token
    ctx.token_path = str(rp)
    ctx.token_sha256 = skillpack.file_sha256(rp)
    return token


# ================================================================ 执行（§15.6）

def _journal_write(ctx, rel: str, writer) -> None:
    """先记账再落盘（§6.1）：planned → files_changed → 写 → 记录原子替换。"""
    entry = ctx.record["applied"][0]
    if rel in entry["planned"]:
        entry["planned"] = [p for p in entry["planned"] if p != rel]
    entry["files_changed"].append(rel)
    evidence.write_record(ctx, ctx.record)
    writer()
    evidence.write_record(ctx, ctx.record)


def _write_declaration(ctx, to_version: str) -> None:
    """重写 AGENTS.md 的机读声明行（approved-migration 的受控写入）。"""
    pattern = ctx.manifest["declaration"]["pattern"]
    file_rel = ctx.manifest["declaration"]["file"]
    path = ctx.vault / file_rel
    import re
    text = path.read_text(encoding="utf-8")
    new_line = f"<!-- wikipara: version={to_version} installed={date.today().isoformat()} -->"

    def _writer():
        if re.search(pattern, text):
            replaced = re.sub(pattern, new_line, text, count=1)
        else:
            replaced = new_line + "\n" + text
        path.write_text(replaced, encoding="utf-8")
    _journal_write(ctx, file_rel, _writer)


def _index_dir(rel: str) -> Path:
    parts = Path(rel).parts
    return Path(*parts[:-1]) if len(parts) > 1 else Path(".")


def execute_changes(ctx, impact: dict) -> dict:
    """按影响清单做目录与 index 变更（受审批的内容写入，规格 §15.6）。

    每个动作都走 `_journal_write`：先记账再落盘（§6.1），使中途失败也能被
    rollback 按 files_changed ∪ planned 完整复原。
    新建目录只记 `<dir>/` 一项——git 不跟踪空目录，删除动作由 cleanup_hint 提示人工处理
    （技术方案 §6.2 末条口径）。
    """
    entry = ctx.record["applied"][0]
    created_dirs: "list[str]" = []
    for rel in impact["add_dirs"]:
        target = ctx.vault / rel
        if target.is_dir():
            continue

        def _mkdir(t=target, r=rel):
            t.mkdir(parents=True, exist_ok=True)
            entry["dirs_created"] = sorted({*entry.get("dirs_created", []), r})
            evidence.write_record(ctx, ctx.record)
        # 目录只进 dirs_created，不进 files_changed：规格 §6.2 明确回滚「只删文件、
        # 不递归删目录」，把目录写成文件项会让 rollback 的 unlink 抛 IsADirectoryError。
        _journal_write(ctx, f"{rel}/", _mkdir)
        entry["files_changed"] = [x for x in entry["files_changed"] if x != f"{rel}/"]
        created_dirs.append(rel)
    ui = indexing.check(ctx.vault)
    targets = sorted(set(ui.missing) | set(ui.stale) | set(impact["add_indexes"]))
    for rel in targets:
        directory = _index_dir(rel)
        abs_dir = ctx.vault / directory if str(directory) != "." else ctx.vault
        text = indexing.render(ctx.vault, abs_dir)

        def _write(d=abs_dir, t=text):
            indexing.write_index(ctx.vault, d, t)
        _journal_write(ctx, rel, _write)
    rebuilt = list(targets)
    evidence.assert_no_secret_index(rebuilt)
    entry["dirs_created"] = sorted({*entry.get("dirs_created", []), *created_dirs})
    return {"dirs_created": sorted(created_dirs), "indexes": rebuilt}


# ================================================================ GATE 实现体

class UpgradeOperation(pipeline.Operation):
    """`upgrade --check | --approve | --repair`。

    GATE 开关：判挂起、建 ER、判 hash 关停；**不**做版本一致性、**不**校验副本锁（B-7）。
    """

    judges_suspend = True
    creates_evidence_root = True
    judges_hash_kill = True

    def __init__(self, mode: str, as_json: bool, token_path: "str | None" = None) -> None:
        if mode not in ("check", "approve", "repair"):
            raise Refused("upgrade_mode", f"未知 upgrade 形态 {mode!r}")
        self.mode = mode
        self.as_json = as_json
        self.token_path = token_path
        if mode != "check" and not token_path:
            raise Refused("token_missing", f"upgrade --{mode} 必须带 --approve <令牌路径>（规格 §6）")

    # ---- ③ 前置 ----

    def preflight(self, ctx) -> None:
        copy = skillpack.runtime_copy(ctx.vault)
        if Path(ctx.pack).resolve() == copy.resolve():
            raise Refused("upgrade_from_runtime_copy",
                          "upgrade 必须从权威源 <AUTH_PACK> 执行，不得用库内旧副本（规格 §2）")
        # 权威源自身必须与自己的锁一致：坏包不得用来升级（install 同源约束）
        auth_lock = skillpack.verify_lock(ctx.pack, mode="auth")
        if not auth_lock.ok:
            raise Refused("source_lock_mismatch", "; ".join(auth_lock["problems"]))
        manifest = compliance.load_manifest(ctx.pack)
        compliance.check_shape(ctx.vault, old_manifest_of(copy) or manifest)
        state = pipeline.git_state(ctx.vault)
        ctx.head_before = state["head"]
        ctx.manifest = manifest
        ctx.declared = compliance.declared_version(ctx.vault, manifest)
        ctx.old_manifest = old_manifest_of(copy)
        ctx.tools_pack = Path(ctx.pack).resolve()          # O3：upgrade 的基线走权威源
        ctx.impact = build_impact(ctx.vault, manifest, ctx.declared, ctx.old_manifest)
        self.expected_hash = impact_hash(ctx.impact)
        if self.mode == "repair":
            # §10.6 规则 3：--repair 的 impact_hash 一律用「无结构差异」清单去比。
            # `from` 取 B7 降级链的同一档基线；声明与副本都不可信时回落到令牌自带 from。
            _, tok = read_token(self.token_path, ctx.vault)
            basis = ctx.declared or runtime_copy_version(ctx.vault) or tok["from"]
            ctx.repair_structural = has_structure_changes(ctx.impact)
            ctx.structure_hash = impact_hash(ctx.impact) if ctx.repair_structural else ""
            ctx.impact = empty_impact(basis, manifest["skill_version"])
            self.expected_hash = impact_hash(ctx.impact)
        elif self.mode != "check":
            self.expected_hash = impact_hash(ctx.impact)
        if self.mode != "check":
            verify_token(ctx, self.token_path, self.expected_hash, self.mode)

    def baseline(self, ctx) -> baseline_mod.Baseline:
        return baseline_mod.capture(ctx.vault, ctx.tools_pack, git={"head": ctx.head_before})

    # ---- ⑦ 执行 ----

    def execute(self, ctx, base) -> int:
        from lib import kill
        registry = kill.load_registry(ctx.tools_pack)
        hits = kill.kill_findings(base.lint, kill.kill_categories(registry))
        if hits:
            return _abort_with_record(ctx, base, hits)

        if self.mode == "check":
            return self._run_check(ctx, base)
        return self._run_change(ctx, base)

    # -- 只读 --

    def _run_check(self, ctx, base) -> int:
        impact = ctx.impact
        changed = has_structure_changes(impact) or impact["from"] != impact["to"]
        path, h = write_impact(ctx, impact)
        evidence.commit_root(ctx, f"upgrade --check: {ctx.run_id} {h[:12]}", ctx.record_paths)
        report = _check_report(ctx, base, impact, path, h, changed)
        _print(report, self.as_json, "check", ctx)
        return 0

    # -- 受审批的写入 --

    def _run_change(self, ctx, base) -> int:
        impact = ctx.impact
        list_path, h = write_impact(ctx, impact)          # 同名同内容 → 无变化可提交
        ctx.record_kind = "upgrade"
        ctx.record = evidence.new_record(ctx, "upgrade", base.as_record())
        ctx.record["applied"] = [{"action": f"upgrade-{self.mode}", "target": "structure",
                                  "planned": [], "files_changed": []}]
        ctx.record["upgrade_evidence"] = {
            "impact_list_path": str(list_path.resolve()),
            "impact_hash": h,
            "token_path": getattr(ctx, "token_path", ""),
            "token_sha256": getattr(ctx, "token_sha256", ""),
            "pack_digest_before": skillpack.pack_digest(skillpack.runtime_copy(ctx.vault))
            if skillpack.runtime_copy(ctx.vault).is_dir() else "",
            "pack_digest_after": "",
            "from": impact["from"],
            "to": impact["to"],
            "files_changed": [],
            "runtime_copy_version_after": "",
            "repaired": self.mode == "repair",
        }
        evidence.write_record(ctx, ctx.record)             # T4：in_progress
        copy = skillpack.runtime_copy(ctx.vault)
        try:
            if self.mode == "approve":
                changes = execute_changes(ctx, impact)
            else:
                changes = {"dirs_created": [], "indexes": []}
            _write_declaration_safe(ctx, impact["to"])
            copied = skillpack.install_copy(Path(ctx.pack), copy)
            # 技术方案 §6.2：升级记录的 files_changed 含副本文件——rollback 才能按
            # 「head_before 有则 restore、无则 rm」处理换代；head_before 未提交过副本时，
            # 回滚等价于删副本，下次由 install/--repair 重装（这条运维口径进验收报告）。
            entry = ctx.record["applied"][0]
            entry["files_changed"].extend(
                sorted(f"{copy.relative_to(ctx.vault).as_posix()}/{rel}" for rel in copied))
            after = skillpack.pack_digest(copy)
            if after != skillpack.pack_digest(Path(ctx.pack)):
                raise Failed("copy_digest_mismatch",
                             f"换代后副本 digest {after} ≠ 权威 release digest")
            ctx.record["upgrade_evidence"]["pack_digest_after"] = after
            ctx.record["upgrade_evidence"]["runtime_copy_version_after"] = impact["to"]
            ctx.record["upgrade_evidence"]["copy_files_swapped"] = len(copied)
            ctx.record["upgrade_evidence"]["cleanup_hint"] = impact["cleanup_hint"]
            ev = ctx.record["upgrade_evidence"]
            entry = ctx.record["applied"][0]
            entry["files_changed"] = sorted(set(entry["files_changed"]))
            ev["files_changed"] = sorted(set(entry["files_changed"]))
            ev["structure"] = impact["structure"]
            ev["dirs_created"] = changes["dirs_created"]
            post_check, regressions = _m_verify(ctx, base)
            ctx.record["post_check"] = post_check
            if regressions:
                return _finish_upgrade(ctx, "failed", int(Failed.code),
                                       note="; ".join(regressions), as_json=self.as_json)
            return _finish_upgrade(ctx, "succeeded", 0,
                                   note=f"{impact['from']}→{impact['to']}", as_json=self.as_json)
        except OSError as exc:
            entry = ctx.record["applied"][0]
            ctx.record["upgrade_evidence"]["files_changed"] = sorted(set(entry["files_changed"]))
            _finish_upgrade(ctx, "failed", int(Failed.code),
                            note=f"write failed: {type(exc).__name__}: {exc}",
                            as_json=False, quiet=True)
            raise Failed("upgrade_write_failed", f"{type(exc).__name__}: {exc}")


def _write_declaration_safe(ctx, to_version: str) -> None:
    """声明重写只认「与目标版本已经一致」这一种跳过，其余一律重写。"""
    current = compliance.declared_version(ctx.vault, ctx.manifest)
    if current == to_version:
        return
    _write_declaration(ctx, to_version)


def _m_verify(ctx, base) -> "tuple[dict, list[str]]":
    post = baseline_mod.capture(ctx.vault, ctx.tools_pack, git=base.git)

    def keys(lint, sev):
        return {(f.get("category", ""), f.get("path", ""))
                for f in lint.get("findings", []) if f.get("severity") == sev}

    regressions: "list[str]" = []
    new_errors = sorted(keys(post.lint, "ERROR") - keys(base.lint, "ERROR"))
    if new_errors:
        regressions.append("新增 ERROR: " + ", ".join("/".join(k) for k in new_errors))
    for key in ("missing", "stale"):
        grew = set(post.update_indexes.get(key, [])) - set(base.update_indexes.get(key, []))
        if grew:
            regressions.append(f"新增 {key}: " + ", ".join(sorted(grew)))
    post_check = {"tools_pack": post.tools_pack, "captured_at": post.captured_at,
                  "update_indexes": post.update_indexes,
                  "lint": {k: v for k, v in post.lint.items() if k != "findings"},
                  "regressions": regressions}
    return post_check, regressions


def _finish_upgrade(ctx, outcome: str, exit_code: int, note: str = "",
                    as_json: bool = False, quiet: bool = False) -> int:
    """T7 → T8 → T9（记录名 upgrade-<run_id>.json）。"""
    rec = ctx.record
    evidence.mark_finished(ctx, rec, outcome, exit_code)
    # D-8：只统计 <W> 内实际被改写的 index.md；副本（.agents/skills/**）里的模板不算索引
    copy_prefix = skillpack.RUNTIME_SUBPATH.as_posix() + "/"
    rec["evidence_surface"]["indexes_rebuilt"] = sorted(
        p for p in rec["applied"][0]["files_changed"]
        if (p == "index.md" or p.endswith("/index.md")) and not p.startswith(copy_prefix))
    rp = evidence.write_record(ctx, rec)
    logged = evidence.append_log(ctx, _upgrade_log_entry(ctx, outcome, exit_code, rp, note))
    rec["evidence_surface"]["log_appended"] = logged
    if not logged:
        evidence.mark_finished(ctx, rec, "failed", int(Failed.code))
        evidence.write_record(ctx, rec)
        raise Failed("log_append_failed", f"维护日志追加失败：{evidence.log_path(ctx.er, ctx.vid)}")
    rec["evidence_commit"] = "ok"
    evidence.write_record(ctx, rec)
    try:
        evidence.commit_root(ctx, f"run: {ctx.run_id} {rec['outcome']}", ctx.record_paths)
    except Failed as exc:
        rec["evidence_commit"] = "failed"
        evidence.mark_finished(ctx, rec, "failed", int(Failed.code))
        evidence.write_record(ctx, rec)
        raise Failed("evidence_commit_failed", str(exc))
    if not quiet:
        _print(_upgrade_report(ctx, rp), as_json, ctx.record["upgrade_evidence"]["repaired"]
               and "repair" or "approve", ctx)
    return int(rec["exit_code"])


def _upgrade_log_entry(ctx, outcome: str, exit_code: int, rec_path: Path, note: str) -> str:
    ev = ctx.record["upgrade_evidence"]
    lines = [
        f"## {ctx.run_id} · {outcome} (upgrade)",
        f"- When: {clock.iso_utc(clock.now_utc())}",
        f"- Vault: {ctx.vault} (vault_id={ctx.vid})",
        f"- Head: {ctx.head_before}",
        f"- Evidence: {rec_path}",
        f"- Exit: {exit_code}",
        f"- Version: {ev['from']} -> {ev['to']}",
        f"- Impact: {ev['impact_hash'][:12]}… ({ev['impact_list_path']})",
        f"- Token: {ev['token_path']} sha256={ev['token_sha256'][:12]}…",
        f"- Pack digest: {ev['pack_digest_before'][:12] or '(none)'}… -> "
        f"{ev['pack_digest_after'][:12]}…",
        f"- Files changed: {len(ev['files_changed'])}",
    ]
    if note:
        lines.append(f"- Note: {note}")
    return "\n".join(lines) + "\n"


def _upgrade_report(ctx, rec_path: Path) -> dict:
    rec = ctx.record
    return {
        "command": "upgrade", "mode": "repair" if rec["upgrade_evidence"]["repaired"] else "approve",
        "run_id": rec["run_id"], "outcome": rec["outcome"], "exit_code": rec["exit_code"],
        "record_path": str(rec_path), "upgrade_evidence": rec["upgrade_evidence"],
        "from": rec["upgrade_evidence"]["from"], "to": rec["upgrade_evidence"]["to"],
        "files_changed": rec["upgrade_evidence"]["files_changed"],
        "dirs_created": rec["upgrade_evidence"].get("dirs_created", []),
        "indexes_rebuilt": rec["evidence_surface"]["indexes_rebuilt"],
        "declared_after": compliance.declared_version(ctx.vault, ctx.manifest),
        "copy_version": runtime_copy_version(ctx.vault),
        "post_check_regressions": (rec.get("post_check") or {}).get("regressions", []),
    }


def _abort_with_record(ctx, base, hits) -> int:
    note = "kill condition: " + ", ".join(sorted({f.get("path", "") for f in hits}))
    from lib import evidence as _ev
    _ev.announce_evidence_root(ctx, to_stderr=bool(getattr(ctx, "as_json", False)))  # D-11
    ctx.record_kind = "upgrade"
    ctx.record = evidence.new_record(ctx, "upgrade", base.as_record())
    ctx.record["evidence_surface"]["indexes_rebuilt"] = []
    ctx.record["applied"] = [{"action": "none", "target": "", "planned": [], "files_changed": []}]
    rp = evidence.write_record(ctx, ctx.record)
    evidence.mark_finished(ctx, ctx.record, "aborted-kill-condition", int(Aborted.code))
    logged = evidence.append_log(
        ctx, f"## {ctx.run_id} · aborted-kill-condition\n- Evidence: {rp}\n"
             f"- Exit: {int(Aborted.code)}\n- Note: {note}\n")
    ctx.record["evidence_surface"]["log_appended"] = logged
    ctx.record["evidence_commit"] = "ok"
    evidence.write_record(ctx, ctx.record)
    try:
        evidence.commit_root(ctx, f"run: {ctx.run_id} aborted-kill-condition", ctx.record_paths)
    except Failed:
        ctx.record["evidence_commit"] = "failed"
        evidence.write_record(ctx, ctx.record)
    raise Aborted("hash_kill_condition", note)


def _check_report(ctx, base, impact, path, h, changed) -> dict:
    return {
        "command": "upgrade", "mode": "check",
        "from": ctx.declared, "to": ctx.manifest["skill_version"],
        "changed": bool(changed), "impact_hash": h,
        "impact_list_path": str(path.resolve()),
        "summary": {
            "add_dirs": len(impact["add_dirs"]),
            "add_indexes": len(impact["add_indexes"]),
            "removes": len(impact["cleanup_hint"]),
            "optional_extensions_kept": len(impact["optional_extensions_kept"]),
        },
        "impact": impact,
        "baseline": {
            "tools_pack": base.tools_pack,
            "update_indexes": {k: base.update_indexes[k] for k in ("checked", "missing", "stale")},
            "lint": {k: base.lint[k] for k in ("errors", "warnings", "findings_count")},
        },
        "vault_writes": 0,
    }


def _print(report: dict, as_json: bool, mode: str, ctx=None) -> None:
    if ctx is not None:
        from lib import evidence as _ev
        _ev.announce_evidence_root(ctx, to_stderr=bool(as_json))
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    if mode == "check":
        print(f"upgrade --check: {'有变更' if report['changed'] else '无变更'} "
              f"{report['from']} -> {report['to']}")
        print(f"impact_hash={report['impact_hash']}")
        print(f"impact_list={report['impact_list_path']}")
        imp = report["impact"]
        print(f"add_dirs={imp['add_dirs']} add_indexes={imp['add_indexes']} "
              f"cleanup_hint={imp['cleanup_hint']}")
        print("库内零写入（规格 §6：--check 只写库外影响清单）")
    else:
        print(f"outcome={report['outcome']} run_id={report.get('run_id')}")
        print(f"record={report['record_path']}")
        print(f"version {report['from']} -> {report['to']}；"
              f"声明={report['declared_after']} 副本={report['copy_version']}")
        for f in report["files_changed"]:
            print(f"  changed {f}")


def report_from_check(stdout: str) -> dict:
    return json.loads(stdout)


def check_impact_schema(impact: dict) -> "list[str]":
    from lib import schema
    s = schema.load_schema(Path(__file__).resolve().parents[2] / "schemas" / IMPACT_SCHEMA)
    return schema.validate(s, impact)
