"""合规库形态、声明解析、版本一致性与清单差异（技术方案 §4.2 ③；规格 §3/§15.2/§15.3）。

切片归属：S3（自 S2 的 pipeline.py 抽出——S2 报告已声明该暂住点）。

职责（顺序固定且显式，先撞者先报，全部抛 Refused(2)、零写入）：
  1. 形态：`AGENTS.md` + 默认清单目录 + 具名路径黑名单（`.agents/skills/**` 整棵豁免）；
  2. 版本声明解析：缺失 / 不可解析 / 库比 skill 新 → 2，提示 `upgrade --repair`；
  3. **version_drift（规格 §15.3 第 4 项）**：声明 ≠ 执行版本时计算默认清单差异——
     有差异 → 2 提示先 `upgrade`；无差异 → 放行并由调用方在记录里标注 `version_drift: true`；
     差异计算**豁免可选扩展**（库中不在默认清单里的目录不算差异），
     且**不计 `raw/secret/index.md` 缺失**（规格 §15.2/§15.3 + V2.6 B6）；
  4. 运行时副本锁校验（规格 §4.1/§4.2 B-7：只拦 plan/apply）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from lib import skillpack
from lib.errors import Refused

RUNTIME_COPY = Path(".agents") / "skills" / "wikipara"


def load_manifest(pack: Path) -> dict:
    with open(Path(pack) / "default-manifest.json", "r", encoding="utf-8") as fh:
        return json.load(fh)


def semver(raw: str) -> "tuple[int, int, int]":
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", (raw or "").strip())
    if not m:
        raise Refused("bad_version", f"版本号不可解析：{raw!r}")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def declared_version(vault: Path, manifest: dict) -> "str | None":
    """AGENTS.md 的机读声明行；文件缺失或不可解析 → None。"""
    agents = Path(vault) / manifest["declaration"]["file"]
    if not agents.is_file():
        return None
    try:
        m = re.search(manifest["declaration"]["pattern"],
                      agents.read_text(encoding="utf-8"))
    except OSError:
        return None
    return m.group(1) if m else None


def _glob_hit(rel: str, pattern: str) -> bool:
    """具名黑名单匹配：既支持字面路径，也支持 `raw/**/schema` 这类「按目录名」的 glob。"""
    parts = Path(rel).parts
    pat = pattern.strip("/")
    if pat.endswith("/**"):
        head = tuple(Path(pat[:-3]).parts)
        return parts[: len(head)] == head and len(parts) > len(head)
    if "**" in pat:                      # raw/**/schema → 任意深度下的该名字
        segs = [s for s in pat.split("/") if s != "**"]
        tail = Path(pat).name
        return tail in parts and parts[:1] == tuple(segs[:1])
    if "*" in pat:
        return re.fullmatch(pat.replace("*", ".*"), rel) is not None
    return rel == pat


def forbidden_hits(vault: Path, manifest: dict) -> "list[str]":
    """具名路径黑名单（规格 §3；`.agents/skills/**` 豁免；项目自有主题目录不检）。"""
    vault = Path(vault)
    exempt = manifest.get("exempt", [])
    hits: "list[str]" = []
    candidates: "list[str]" = []
    for p in sorted(vault.rglob("*")):
        rel = p.relative_to(vault).as_posix()
        if any(rel == e.rstrip("/") or rel.startswith(e.rstrip("/") + "/") for e in exempt):
            continue
        depth = len(Path(rel).parts)
        if depth > 4:                     # 黑名单都是浅层路径，深遍历只为 raw/**/schema 类
            continue
        candidates.append(rel)
    for rel in candidates:
        for pat in manifest.get("forbidden", []):
            if _glob_hit(rel, pat):
                hits.append(f"{rel} ~ {pat}")
                break
    return hits


def check_shape(vault: Path, manifest: dict) -> None:
    vault = Path(vault)
    if not (vault / manifest["declaration"]["file"]).is_file():
        raise Refused("not_compliant_vault",
                      f"缺 {manifest['declaration']['file']}（规格 §3 最小形态）")
    if not (vault / "index.md").is_file():
        raise Refused("not_compliant_vault", "缺根 index.md（规格 §3 最小形态）")
    for entry in manifest["directories"]:
        if entry.get("index") == "optional":
            continue
        if not (vault / entry["path"]).is_dir():
            raise Refused("not_compliant_vault", f"缺必需目录 {entry['path']}/（规格 §3）")
    hits = forbidden_hits(vault, manifest)
    if hits:
        raise Refused("forbidden_path",
                      "库内出现具名规则/过程产物副本：" + "; ".join(sorted(hits)) + "（规格 §3）")


def manifest_diff(vault: Path, manifest: dict) -> "list[str]":
    """默认清单 vs 库现状的差异（只算 directories + required_files）。

    不计：可选扩展（不在清单里的目录/文件）、`optional_files`（含 raw/secret/index.md）。
    """
    vault = Path(vault)
    diffs: "list[str]" = []
    for entry in manifest["directories"]:
        rel = entry["path"]
        d = vault / rel
        if not d.is_dir():
            diffs.append(f"missing-dir:{rel}")
            continue
        if entry.get("index") == "required" and not (d / "index.md").is_file():
            diffs.append(f"missing-index:{rel}/index.md")
    for rel in manifest.get("required_files", []):
        if not (vault / rel).is_file():
            diffs.append(f"missing-file:{rel}")
    return diffs


def check_version(ctx, vault: Path, pack: Path, manifest: dict) -> bool:
    """返回 version_drift 布尔；不一致且清单有差异 → Refused。"""
    declared = declared_version(vault, manifest)
    executing = manifest["skill_version"]
    if declared is None:
        raise Refused("declaration_unparsable",
                      "AGENTS.md 版本声明缺失或不可解析；先执行 upgrade --repair（规格 §15.3）")
    try:
        d, e = semver(declared), semver(executing)
    except Refused:
        raise Refused("declaration_unparsable",
                      f"声明版本号不可解析：{declared!r}；先执行 upgrade --repair（规格 §15.3）")
    if d > e:
        raise Refused("version_ahead",
                      f"库声明 {declared} 高于执行版本 {executing}；先 upgrade 到权威源最新版（规格 §15.3 第 2 项）")
    if d == e:
        return False
    diffs = manifest_diff(vault, manifest)
    if diffs:
        raise Refused("version_mismatch",
                      f"声明 {declared} ≠ 执行 {executing} 且默认清单有差异："
                      + ", ".join(diffs) + "；先执行 upgrade（规格 §15.3 第 3 项）")
    return True                         # 仅版本号不同、结构一致 → 放行 + 标注 version_drift


def verify_runtime_copy(vault: Path) -> Path:
    """运行时副本必须存在且与其自带锁一致（B-7：只有 plan/apply 走这里）。"""
    copy = Path(vault) / RUNTIME_COPY
    if not copy.is_dir():
        raise Refused("runtime_copy_missing", f"未安装运行时副本：{copy}（先执行 install）")
    lock_path = copy / "skills-lock.json"
    if not lock_path.is_file():
        raise Refused("runtime_copy_lock_missing", f"运行时副本缺 skills-lock.json：{copy}")
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Refused("runtime_copy_lock_unparsable", f"副本锁 JSON 非法：{exc}")
    files = skillpack.locked_file_set(copy)
    if sorted(lock.get("files", {})) != sorted(files):
        raise Refused("lock_mismatch", "运行时副本锁文件集与覆盖集不一致（B1）")
    for rel in files:
        if lock["files"][rel] != skillpack.file_sha256(copy / rel):
            raise Refused("lock_mismatch", f"运行时副本内容被改动：{rel}")
    if lock.get("pack_digest") != skillpack.pack_digest(copy):
        raise Refused("lock_mismatch", "运行时副本 pack_digest 与锁不一致")
    return copy
