"""upgrade — 影响清单与 `impact_hash`（技术方案 §10.1/§10.5；规格 §15.4/§15.6）。

切片归属：S7 交付 `--check` 路径（只读 + 库外影响清单）；`--approve` / `--repair`
与副本换代、升级记录归 S8（本文件里它们显式抛 NotImplementedError，不即兴实现）。

`--check` 的三条硬口径：
  - **库内零写入**（规格 §6）：只写 `<ER>` 下的影响清单，且只在基线捕获通过之后建 ER（⑤）；
  - **不套用 §8.2 的版本一致性前检查**——upgrade 自己就是版本变更的执行者（§15.6）；
  - **副本 hash 不符不拦 upgrade**（B-7），但形态/挂起/git/干净树/空 HEAD 照拦。

`impact_hash` 算法（规格 §15.4 写死）：键名字母序递归排序 → 数值规范化（`1.0` → `1`）
→ 紧凑 JSON（`separators=(",",":")`、`ensure_ascii=False`）→ UTF-8 无 BOM 无尾随换行
→ 对字节串 sha256 取小写 hex。同一库同一状态两次生成必须同 hash。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from lib import baseline as baseline_mod
from lib import compliance, evidence, jsonio, pipeline, skillpack
from lib.errors import Aborted, Failed, Refused

IMPACT_SCHEMA = "impact.schema.json"


# ---------------------------------------------------------------- 规范化与 hash

def normalize_numbers(obj):
    """递归把「数学上为整数的 float」写成 int（1.0 → 1），保证同值同字节。

    非整数 float 保留字面（定点小数由调用方负责；规格只要求整数型归一）。
    """
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        if obj.is_integer():
            return int(obj)
        return repr(obj)
    if isinstance(obj, list):
        return [normalize_numbers(v) for v in obj]
    if isinstance(obj, tuple):
        return [normalize_numbers(v) for v in obj]
    if isinstance(obj, dict):
        return {k: normalize_numbers(v) for k, v in obj.items()}
    return obj


def canonical_bytes(impact: dict) -> "bytes":
    return jsonio.dumps_canonical(normalize_numbers(impact))


def impact_hash(impact: dict) -> str:
    return hashlib.sha256(canonical_bytes(impact)).hexdigest()


# ---------------------------------------------------------------- 影响清单

def _manifest_dirs(manifest: dict) -> "dict[str, dict]":
    return {d["path"]: d for d in (manifest or {}).get("directories", []) if "path" in d}


def old_manifest_of(copy: Path) -> "dict | None":
    """库内运行时副本自带的 default-manifest.json = 库当前声明版本的那份清单。

    被篡改 / 缺失时返回 None：差异计算退化为「只算新增」，删除项本轮不猜。
    """
    path = Path(copy) / "default-manifest.json"
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def build_impact(vault: Path, new_manifest: dict, declared: str,
                 old_manifest: "dict | None") -> dict:
    """默认清单 vs 库现状的差异（**不含可选扩展**、不含 raw/secret/index.md 缺失）。

    - add_dirs / add_indexes：新版要求而库里没有的；
    - 旧版清单有、新版已不再要求的目录：进 structure(kind=remove) 与 cleanup_hint（待批准，不自动删）；
    - structure：机器可读的逐项动作（add / remove / index-missing）；
    - optional_extensions_kept：库里存在但不在新清单里的目录——只记录、不删（规格 §15.2/§15.3）。
    """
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
    # 删除项只通过 structure(kind=remove) 与 cleanup_hint 表达：
    # impact.schema.json 的键集是 S0 定的契约，不在这里私自加字段。

    declared_dirs = {p for p in (vault.rglob("*")) if p.is_dir()}
    kept: "list[str]" = []
    for d in sorted(declared_dirs):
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
        "cleanup_hint": sorted(removed),
    }


def empty_impact(declared: str, to_version: str) -> dict:
    """`--repair` 用的「无结构差异」清单（技术方案 §10.6 规则 3，S8 使用）。"""
    return {
        "schema_version": 1, "from": declared, "to": to_version,
        "add_dirs": [], "add_indexes": [], "structure": [],
        "declaration": {"current": declared, "target": to_version},
        "optional_extensions_kept": [], "unchanged": [], "cleanup_hint": [],
    }


def write_impact(ctx, impact: dict) -> "tuple[Path, str]":
    """写清单（内容 == 被 hash 的字节，无尾随换行）并返回 (路径, impact_hash)。"""
    blob = canonical_bytes(impact)
    h = hashlib.sha256(blob).hexdigest()
    path = evidence.impact_path(ctx, h)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    ctx.record_paths.append(str(path))
    return path, h


# ---------------------------------------------------------------- 子命令实现体

class UpgradeOperation(pipeline.Operation):
    """`upgrade --check`（S7）。`--approve` / `--repair` 归 S8。

    GATE 开关：判挂起、建 ER、判 hash 关停；**不**做版本一致性、**不**校验副本锁（B-7）。
    """

    judges_suspend = True
    creates_evidence_root = True
    judges_hash_kill = True

    def __init__(self, mode: str, as_json: bool) -> None:
        if mode != "check":
            raise NotImplementedError(
                f"upgrade --{mode} 归 S8（令牌校验、目录迁移执行、副本换代、升级记录）")
        self.mode = mode
        self.as_json = as_json

    def preflight(self, ctx) -> None:
        # 必须从权威源执行（规格 §10.5 / 方案 §10.5 第 3 条）
        copy = skillpack.runtime_copy(ctx.vault)
        if Path(ctx.pack).resolve() == copy.resolve():
            raise Refused("upgrade_from_runtime_copy",
                          "upgrade 必须从权威源 <AUTH_PACK> 执行，不得用库内旧副本（规格 §2）")
        manifest = compliance.load_manifest(ctx.pack)
        # 形态按「库自己那版清单」判（副本里的 manifest）：新版要求、库里还没有的目录
        # 属于本次升级要报的差异，不能当成不合规（否则 --check 永远走不到差异计算）。
        compliance.check_shape(ctx.vault,
                               old_manifest_of(skillpack.runtime_copy(ctx.vault)) or manifest)
        # 版本一致性/副本锁都不查：upgrade 是版本变更的执行者，且 B-7 允许在副本 hash
        # 不符时运行以完成修复
        ctx.manifest = manifest
        state = pipeline.git_state(ctx.vault)               # git 仓库 / 空 HEAD / 干净树
        ctx.head_before = state["head"]
        ctx.declared = compliance.declared_version(ctx.vault, manifest)
        if ctx.declared is None:
            raise Refused("declaration_unparsable",
                          "AGENTS.md 版本声明缺失或不可解析；用 upgrade --repair 修复（S8）")
        ctx.old_manifest = old_manifest_of(copy)
        ctx.tools_pack = Path(ctx.pack).resolve()           # O3：upgrade 的基线走权威源

    def baseline(self, ctx) -> baseline_mod.Baseline:
        return baseline_mod.capture(ctx.vault, ctx.tools_pack, git={"head": ctx.head_before})

    def execute(self, ctx, base) -> int:
        from lib import kill
        registry = kill.load_registry(ctx.tools_pack)
        hits = kill.kill_findings(base.lint, kill.kill_categories(registry))
        if hits:
            # 规格 §6/§8.4：退出码 3 必须已建 ER，并写库外记录 + 日志。
            # 记录名必须是 upgrade-<run_id>.json（evidence.record_path 按 kind 派生），
            # 否则 §6 的两类寻址与 §8.4 的排除都会漏掉它。
            ctx.record_kind = "upgrade"
            ctx.record = evidence.new_record(ctx, "upgrade", base.as_record())
            note = "kill condition: " + ", ".join(sorted({f.get("path", "") for f in hits}))
            ctx.record["evidence_surface"]["indexes_rebuilt"] = []
            ctx.record["applied"] = [{"action": "none", "target": "", "planned": [],
                                      "files_changed": []}]
            rp = evidence.write_record(ctx, ctx.record)                  # T4
            evidence.mark_finished(ctx, ctx.record, "aborted-kill-condition",
                                   int(Aborted.code))
            ctx.record["post_check"] = None
            logged = evidence.append_log(
                ctx, f"## {ctx.run_id} · aborted-kill-condition\n"
                     f"- Evidence: {rp}\n- Exit: {int(Aborted.code)}\n- Note: {note}\n")
            ctx.record["evidence_surface"]["log_appended"] = logged
            ctx.record["evidence_commit"] = "ok"
            evidence.write_record(ctx, ctx.record)                       # 同一份文件
            try:
                evidence.commit_root(ctx, f"run: {ctx.run_id} aborted-kill-condition",
                                     ctx.record_paths)
            except Failed:
                ctx.record["evidence_commit"] = "failed"
                evidence.write_record(ctx, ctx.record)
                raise
            raise Aborted("hash_kill_condition", note)

        impact = build_impact(ctx.vault, ctx.manifest, ctx.declared, ctx.old_manifest)
        changed = bool(impact["add_dirs"] or impact["add_indexes"] or impact["cleanup_hint"])
        path, h = write_impact(ctx, impact)
        evidence.commit_root(ctx, f"upgrade --check: {ctx.run_id} {h[:12]}", ctx.record_paths)
        report = {
            "command": "upgrade", "mode": self.mode,
            "from": ctx.declared, "to": ctx.manifest["skill_version"],
            "changed": changed, "impact_hash": h,
            "impact_list_path": str(path.resolve()),
            "summary": {
                "add_dirs": len(impact["add_dirs"]),
                "add_indexes": len(impact["add_indexes"]),
                "removes": len([x for x in impact["structure"] if x["kind"] == "remove"]),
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
        if self.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"upgrade --check: {'有变更' if changed else '无变更'} "
                  f"{ctx.declared} -> {ctx.manifest['skill_version']}")
            print(f"impact_hash={h}")
            print(f"impact_list={path}")
            print(f"add_dirs={impact['add_dirs']} add_indexes={impact['add_indexes']} "
                  f"cleanup_hint={impact['cleanup_hint']}")
            print("库内零写入（规格 §6：--check 只写库外影响清单）")
        return 0


def report_from_check(stdout: str) -> dict:
    return json.loads(stdout)


def check_impact_schema(impact: dict) -> "list[str]":
    from lib import schema
    s = schema.load_schema(Path(__file__).resolve().parents[2] / "schemas" / IMPACT_SCHEMA)
    return schema.validate(s, impact)


