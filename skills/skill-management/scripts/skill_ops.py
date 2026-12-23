#!/usr/bin/env python3
"""Unified, confirmed Skill operations for skillManage phase 4.

This module is intentionally separate from the legacy market write endpoints
so existing install/update/uninstall behaviour remains intact.  It provides:

* a unified OperationPlan preview (dry-run, no filesystem writes),
* one-time confirmation tokens with expiry and target/source drift checks,
* safe Skill install from Marketplace / local path / local Git repository,
* update and uninstall with automatic backup, verification and rollback,
* explicit rollback of a recorded operation (including uninstall),
* read-only capability refusal for MCP/Plugin/Hook/CLI and enable/disable.

All filesystem writes stay inside the existing Skill target whitelist
(``~/.agents/skills/<category>/<name>``, bot ``skills/<name>`` and project
``.agents/skills/<name>``) and the archive root under ``~/orca-archives``.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import skill_assets as assets
import skill_market as market

PLAN_TTL = 900.0
MAX_PLANS = 64
MAX_SOURCE_FILES = market.MAX_FILES
MAX_SOURCE_FILE_BYTES = market.MAX_FILE_BYTES
MAX_SOURCE_TOTAL_BYTES = market.MAX_TOTAL_BYTES

OPERATION_ACTIONS = ("install", "update", "uninstall", "enable", "disable", "rollback")
WRITABLE_ASSET_TYPES = ("skill",)

_LOCK = threading.RLock()
_EXEC_LOCK = threading.RLock()
_OPS: dict[str, dict] = {}

_SENSITIVE_BASENAMES = {
    ".env",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "auth.json",
    "credentials",
    "credentials.json",
    "credentials.yaml",
    "credentials.yml",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "secret.json",
    "secrets.json",
    "token",
    "token.json",
}
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
_SENSITIVE_DIR_NAMES = {".git", ".ssh", ".aws", ".kube", ".docker"}
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
_HEX_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")


class OperationError(market.MarketError):
    status = 500
    code = "operation_failed"

    def __init__(self, message: str, record: dict | None = None):
        super().__init__(message)
        self.record = record or {}

    def as_dict(self) -> dict:
        return {
            "ok": False,
            "error": str(self),
            "code": self.code,
            "status": self.record.get("status"),
            "rolled_back": bool(self.record.get("rolled_back")),
            "record_id": self.record.get("record_id"),
            "record": _public_record(self.record) if self.record else None,
        }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean(value: Any, limit: int = 240) -> str:
    if value is None:
        return ""
    text = "".join(ch for ch in str(value) if ord(ch) >= 32 or ch in "\t\n")
    return text.strip()[:limit]


def _safe_log(text: Any) -> str:
    value = _clean(text, 600)
    value = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1[redacted]@", value)
    value = re.sub(
        r"([?&](?:token|access_token|api_key|key|secret|password)=)[^&\s]+",
        r"\1[redacted]",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*[^\s,;]+",
        r"\1=[redacted]",
        value,
    )
    return value


def _sanitize_error_text(text: Any) -> str:
    return _safe_log(text)


def _absent_target(spec: dict, name: str) -> dict:
    """Resolve an install target without requiring the layer root to exist yet."""
    name = market._valid_name(name)
    layer = spec.get("layer")
    if layer == "public":
        category = spec.get("category")
        if category not in market.CATEGORIES:
            raise market.ValidationError(f"公共池分类必须是 {', '.join(market.CATEGORIES)} 之一")
        if not market.POOL.is_dir() or market.POOL.is_symlink():
            raise market.ForbiddenError(f"公共池不存在或为软链：{market.POOL}")
        pool_real = market.POOL.resolve(strict=True)
        cat = market.POOL / category
        if cat.is_symlink():
            raise market.ForbiddenError(f"分类目录是软链：{cat}")
        if cat.exists():
            return market.validate_target({"layer": "public", "category": category}, name, must_exist=False, create_root=False)
        return {
            "layer": "public",
            "category": category,
            "name": name,
            "root": str(pool_real / category),
            "path": str(pool_real / category / name),
            "exists": False,
        }
    if layer == "bot":
        return market.validate_target({"layer": "bot", "bot": spec.get("bot")}, name, must_exist=False, create_root=False)
    if layer == "project":
        project = market._project_real(str(spec.get("project") or ""), create=False)
        agents = project / ".agents"
        skills = agents / "skills"
        if agents.is_symlink() or skills.is_symlink():
            raise market.ForbiddenError(f"项目 .agents/skills 含软链，拒绝写入：{skills}")
        if skills.exists():
            if not skills.is_dir() or not agents.is_dir():
                raise market.ValidationError(f"项目 skills 不是目录：{skills}")
            skills_real = skills.resolve(strict=True)
            if skills_real.parent != agents.resolve(strict=True) or skills_real.name != "skills":
                raise market.ForbiddenError(f"项目 skills realpath 越界：{skills_real}")
            root = skills_real
        else:
            if agents.exists() and not agents.is_dir():
                raise market.ValidationError(f"项目 .agents 不是目录：{agents}")
            root = project / ".agents" / "skills"
        candidate = root / name
        if candidate.is_symlink():
            raise market.ForbiddenError(f"目标是软链，拒绝写入/删除：{candidate}")
        if candidate.exists() and not candidate.is_dir():
            raise market.ValidationError(f"目标已存在且不是目录：{candidate}")
        exists = candidate.exists()
        real = candidate.resolve(strict=True) if exists else candidate
        if exists:
            rel = real.relative_to(project).parts
            if len(rel) != 3 or rel[0] != ".agents" or rel[1] != "skills" or rel[2] != name:
                raise market.ForbiddenError(f"项目只允许 .agents/skills/<name>：{real}")
        return {
            "layer": "project",
            "project": str(project),
            "name": name,
            "root": str(root),
            "path": str(real),
            "exists": exists,
        }
    raise market.ValidationError("目标层级必须是 public / bot / project 之一")


def _install_target(spec: dict, name: str) -> dict:
    try:
        return market.validate_target(spec, name, must_exist=False, create_root=False)
    except market.NotFoundError:
        return _absent_target(spec, name)
    except market.ValidationError:
        if spec.get("layer") in ("public", "project"):
            return _absent_target(spec, name)
        raise


def _clean_url(raw: Any) -> dict:
    clean = assets.sanitize_url(raw)
    if not clean.get("ok"):
        return {
            "ok": False,
            "display": None,
            "had_userinfo": bool(clean.get("had_userinfo")),
            "had_query": bool(clean.get("had_query")),
            "had_fragment": bool(clean.get("had_fragment")),
        }
    return {
        "ok": True,
        "display": clean["display"],
        "had_userinfo": bool(clean.get("had_userinfo")),
        "had_query": bool(clean.get("had_query")),
        "had_fragment": bool(clean.get("had_fragment")),
    }


def _normalize_source(source: Any) -> dict:
    if not isinstance(source, dict):
        return {}
    out: dict[str, Any] = {}
    for key in (
        "type",
        "provider",
        "repo",
        "repo_path",
        "skill_id",
        "source_prefix",
        "subpath",
        "ref",
        "commit",
        "version",
        "path",
        "name",
        "install_cmd",
        "label",
    ):
        value = source.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            out[key] = _clean(value, 400)
    raw_url = source.get("source_url") or source.get("url")
    if isinstance(raw_url, str) and raw_url.strip():
        clean = _clean_url(raw_url)
        out["source_url"] = clean["display"]
        out["redacted"] = bool(clean["had_userinfo"] or clean["had_query"] or clean["had_fragment"])
    return out


def _sanitize_index_entry(entry: Any) -> dict | None:
    if not isinstance(entry, dict):
        return None
    copied = copy.deepcopy(entry)
    raw_source = copied.get("source")
    if isinstance(raw_source, dict):
        copied["source"] = _normalize_source(raw_source)
    return copied


def _is_sensitive_rel(rel: str) -> bool:
    parts = [part for part in rel.replace("\\", "/").split("/") if part]
    if not parts:
        return True
    lowered = [part.lower() for part in parts]
    for part in lowered[:-1]:
        if part in _SENSITIVE_DIR_NAMES:
            return True
    base = lowered[-1]
    if base in _SENSITIVE_BASENAMES:
        return True
    if base.startswith(".env.") or base.startswith("credentials"):
        return True
    if base.startswith(".vmrc") or base in (".secret", ".secrets", "auth", "auth.conf"):
        return True
    if base.endswith((".secret", ".secrets", ".cred", ".creds", ".token", "-token", "_token")):
        return True
    if base.endswith(_SENSITIVE_SUFFIXES):
        return True
    return False


def _validate_rel(rel: str) -> str:
    if not isinstance(rel, str):
        raise market.ValidationError("文件路径必须是字符串")
    cleaned = rel.replace("\\", "/")
    if cleaned.startswith("/") or "\0" in cleaned:
        raise market.ForbiddenError(f"拒绝绝对/非法文件路径：{rel!r}")
    parts = cleaned.split("/")
    try:
        safe = market._safe_rel(parts)
    except market.MarketError as exc:
        raise market.ForbiddenError(f"拒绝路径穿越：{rel!r}") from exc
    if _is_sensitive_rel(safe):
        raise market.ForbiddenError(f"拒绝凭据/敏感文件：{safe}")
    return safe


def _validate_content_files(files: list[dict], name: str) -> tuple[list[dict], str, int]:
    """Validate a skill content set; returns (files metadata+data, tree_hash, total_size)."""
    market._valid_name(name)
    if not isinstance(files, list) or not files:
        raise market.ValidationError("来源没有文件")
    if len(files) > MAX_SOURCE_FILES:
        raise market.ValidationError(f"来源文件数超过上限 {MAX_SOURCE_FILES}")
    normalized: list[dict] = []
    seen: set[str] = set()
    total = 0
    for raw in files:
        if not isinstance(raw, dict):
            raise market.ValidationError("文件条目格式非法")
        rel = _validate_rel(str(raw.get("path") or raw.get("rel") or ""))
        if rel in seen:
            raise market.ValidationError(f"重复文件路径：{rel}")
        seen.add(rel)
        data = raw.get("data")
        if not isinstance(data, (bytes, bytearray)):
            raise market.ValidationError(f"缺少文件内容：{rel}")
        data = bytes(data)
        if len(data) > MAX_SOURCE_FILE_BYTES:
            raise market.ValidationError(f"单个文件超过大小上限：{rel}")
        total += len(data)
        if total > MAX_SOURCE_TOTAL_BYTES:
            raise market.ValidationError("Skill 总大小超过上限")
        normalized.append(
            {
                "path": rel,
                "data": data,
                "size": len(data),
                "sha256": _sha256(data),
            }
        )
    normalized.sort(key=lambda item: item["path"])
    try:
        market._verify_skill_md(name, [{"path": item["path"], "data": item["data"]} for item in normalized])
    except market.MarketError as exc:
        raise market.ValidationError(str(exc)) from exc
    tree_hash = market.files_tree_hash(
        [{"path": item["path"], "size": item["size"], "sha256": item["sha256"]} for item in normalized]
    )
    return normalized, tree_hash, total


def _public_files(files: list[dict], *, action: str | None = None) -> list[dict]:
    out = []
    for item in files:
        entry = {
            "path": item["path"],
            "size": int(item.get("size") or 0),
            "sha256": item.get("sha256"),
        }
        if action:
            entry["action"] = action
        out.append(entry)
    return out


def _asset_type(payload: dict) -> str:
    source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    raw = payload.get("asset_type") or payload.get("type") or source.get("asset_type") or "skill"
    value = _clean(raw, 40).lower()
    if value not in assets.ASSET_TYPES:
        raise market.ValidationError(f"未知资产类型：{value!r}")
    return value


def _action(payload: dict) -> str:
    action = _clean(payload.get("action"), 40).lower()
    if action not in OPERATION_ACTIONS:
        raise market.ValidationError(f"action 必须是 {', '.join(OPERATION_ACTIONS)} 之一")
    return action


def _run_git(args: list[str], repo: Path, timeout: int = 30) -> subprocess.CompletedProcess:
    git = shutil.which("git") or "/usr/bin/git"
    if not Path(git).exists():
        raise market.ValidationError("本机没有 git 可执行文件，无法从 Git 来源读取")
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        [git, "-C", str(repo), "--no-pager", "-c", "core.autocrlf=false", *args],
        capture_output=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _read_local_source(path_value: Any, *, label: str | None = None) -> dict:
    raw = str(path_value or "").strip()
    if not raw:
        raise market.ValidationError("缺少本地源路径")
    raw_path = Path(os.path.expanduser(raw))
    if not raw_path.is_absolute():
        raise market.ValidationError("本地源路径必须是绝对路径")
    if raw_path.is_symlink():
        raise market.ForbiddenError(f"本地源路径是软链，拒绝读取：{raw_path}")
    if not raw_path.exists():
        raise market.NotFoundError(f"本地源路径不存在：{raw_path}")
    if not raw_path.is_dir():
        raise market.ValidationError(f"本地源路径不是目录：{raw_path}")
    real = raw_path.resolve(strict=True)
    forbidden_roots = {Path("/"), market.HOME.resolve(strict=True)}
    if real in forbidden_roots:
        raise market.ForbiddenError(f"拒绝把该路径当作 Skill 源：{real}")
    for part in real.parts:
        if part.lower() in _SENSITIVE_DIR_NAMES:
            raise market.ForbiddenError(f"拒绝从敏感目录读取 Skill 源：{real}")
    files: list[dict] = []
    total = 0
    try:
        for dirpath, dirnames, filenames in os.walk(real, followlinks=False):
            dirnames.sort()
            for dirname in dirnames:
                candidate_dir = Path(dirpath) / dirname
                if candidate_dir.is_symlink():
                    raise market.ForbiddenError(f"来源包含软链目录，拒绝：{candidate_dir.relative_to(real)}")
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                if full.is_symlink():
                    raise market.ForbiddenError(f"来源包含软链文件，拒绝：{full.relative_to(real)}")
                rel = _validate_rel(str(full.relative_to(real)))
                if len(files) >= MAX_SOURCE_FILES:
                    raise market.ValidationError(f"来源文件数超过上限 {MAX_SOURCE_FILES}")
                try:
                    st = full.stat()
                    if st.st_size > MAX_SOURCE_FILE_BYTES:
                        raise market.ValidationError(f"单个文件超过大小上限：{rel}")
                    data = full.read_bytes()
                except OSError as exc:
                    raise market.ValidationError(f"读取本地源失败：{rel}") from exc
                total += len(data)
                if total > MAX_SOURCE_TOTAL_BYTES:
                    raise market.ValidationError("Skill 总大小超过上限")
                files.append({"path": rel, "data": data})
    except market.MarketError:
        raise
    except OSError as exc:
        raise market.ValidationError(f"扫描本地源失败：{type(exc).__name__}") from exc
    fallback_name = real.name
    name = fallback_name
    for item in files:
        if item["path"] == "SKILL.md":
            front, _ = market.parse_frontmatter(item["data"].decode("utf-8", errors="replace"))
            name = _clean(front.get("name"), 120) or fallback_name
            break
    validated, tree_hash, size = _validate_content_files(files, name)
    return {
        "type": "local_path",
        "name": name,
        "path": str(real),
        "files": validated,
        "tree_hash": tree_hash,
        "total_size": size,
        "source": {"type": "local_path", "path": str(real), "name": name, **({"label": label} if label else {})},
    }


def _read_git_source(repo_value: Any, subpath_value: Any, ref_value: Any, *, label: str | None = None) -> dict:
    raw = str(repo_value or "").strip()
    if not raw:
        raise market.ValidationError("缺少 Git 仓库路径")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw) or raw.startswith("git@"):
        raise market.ValidationError("阶段 4 仅支持本地 Git 仓库；远程 Git 来源需先通过 allowlist 与人工确认")
    raw_repo = Path(os.path.expanduser(raw))
    if not raw_repo.is_absolute():
        raise market.ValidationError("Git 仓库路径必须是绝对路径")
    if raw_repo.is_symlink():
        raise market.ForbiddenError(f"Git 仓库路径是软链：{raw_repo}")
    if not raw_repo.is_dir():
        raise market.NotFoundError(f"Git 仓库不存在或不是目录：{raw_repo}")
    repo = raw_repo.resolve(strict=True)
    for part in repo.parts:
        if part.lower() in _SENSITIVE_DIR_NAMES and part.lower() != ".git":
            raise market.ForbiddenError(f"拒绝从敏感目录读取 Git 来源：{repo}")
    if not (repo / ".git").exists():
        raise market.ValidationError(f"目录不是 Git 仓库：{repo}")

    ref = _clean(ref_value, 120) or "HEAD"
    if not _REF_RE.match(ref) or ref.startswith("-") or ".." in ref:
        raise market.ValidationError(f"非法 Git ref：{ref!r}")
    subpath = ""
    if subpath_value is not None and str(subpath_value).strip():
        subpath = _validate_rel(str(subpath_value).strip().strip("/"))

    try:
        rev = _run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo, timeout=15)
        if rev.returncode != 0:
            raise market.ValidationError(f"无法解析 Git ref {ref!r}：" + _safe_log(rev.stderr.decode("utf-8", errors="replace")[:200]))
        commit = _clean(rev.stdout.decode("utf-8", errors="replace"), 80)
        if not _HEX_COMMIT_RE.match(commit):
            raise market.ValidationError("Git commit 格式非法")
        archive_args = ["archive", "--format=tar", commit]
        if subpath:
            archive_args.append(subpath)
        proc = _run_git(archive_args, repo, timeout=30)
        if proc.returncode != 0 or not proc.stdout:
            raise market.ValidationError("读取 Git archive 失败：" + _safe_log(proc.stderr.decode("utf-8", errors="replace")[:200]))
    except subprocess.TimeoutExpired as exc:
        raise market.ValidationError("Git 读取超时") from exc
    except OSError as exc:
        raise market.ValidationError(f"无法运行 git：{type(exc).__name__}") from exc

    files: list[dict] = []
    total = 0
    prefix = (subpath.rstrip("/") + "/") if subpath else ""
    try:
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
            for member in archive.getmembers():
                if member.isdir():
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise market.ForbiddenError(f"Git 来源包含非普通文件，拒绝：{member.name}")
                name = member.name.replace("\\", "/")
                if prefix:
                    if name == prefix.rstrip("/"):
                        continue
                    if not name.startswith(prefix):
                        raise market.ForbiddenError(f"Git archive 路径越界：{member.name}")
                    name = name[len(prefix):]
                rel = _validate_rel(name)
                if len(files) >= MAX_SOURCE_FILES:
                    raise market.ValidationError(f"来源文件数超过上限 {MAX_SOURCE_FILES}")
                if member.size > MAX_SOURCE_FILE_BYTES:
                    raise market.ValidationError(f"单个文件超过大小上限：{rel}")
                handle = archive.extractfile(member)
                if handle is None:
                    raise market.ValidationError(f"无法读取 Git 文件：{rel}")
                data = handle.read(MAX_SOURCE_FILE_BYTES + 1)
                if len(data) > MAX_SOURCE_FILE_BYTES:
                    raise market.ValidationError(f"单个文件超过大小上限：{rel}")
                total += len(data)
                if total > MAX_SOURCE_TOTAL_BYTES:
                    raise market.ValidationError("Skill 总大小超过上限")
                files.append({"path": rel, "data": data})
    except tarfile.TarError as exc:
        raise market.ValidationError("Git archive 解析失败") from exc

    fallback_name = Path(subpath).name if subpath else repo.name
    name = fallback_name
    for item in files:
        if item["path"] == "SKILL.md":
            front, _ = market.parse_frontmatter(item["data"].decode("utf-8", errors="replace"))
            name = _clean(front.get("name"), 120) or fallback_name
            break
    validated, tree_hash, size = _validate_content_files(files, name)
    source = {
        "type": "git",
        "repo_path": str(repo),
        "subpath": subpath or None,
        "ref": ref,
        "commit": commit,
        "name": name,
        **({"label": label} if label else {}),
    }
    return {
        "type": "git",
        "name": name,
        "path": str(repo),
        "subpath": subpath or None,
        "ref": ref,
        "commit": commit,
        "files": validated,
        "tree_hash": tree_hash,
        "total_size": size,
        "source": source,
    }


def _read_marketplace_source(provider: str, repo: str | None, skill_id: str, refresh: bool = False) -> dict:
    if provider not in ("skills.sh", "anthropics"):
        raise market.ValidationError("Marketplace provider 必须是 skills.sh 或 anthropics")
    payload = {"provider": provider, "skill_id": skill_id}
    if repo:
        payload["repo"] = repo
    resolved = market.resolve_skill_source(payload, refresh=refresh)
    entries = market._collect_prefix_entries(resolved["tree"], resolved["source_prefix"])
    content = market.fetch_skill_files(dict(resolved, _entries=entries), refresh=refresh)
    raw_files = [
        {"path": item["path"], "data": item["data"]}
        for item in content.get("files", [])
        if isinstance(item, dict)
    ]
    name = _clean(content.get("name") or skill_id, 120)
    validated, tree_hash, size = _validate_content_files(raw_files, name)
    clean_url = _clean_url(content.get("source_url"))
    source = {
        "type": "marketplace",
        "provider": provider,
        "repo": content.get("repo"),
        "skill_id": content.get("skill_id"),
        "source_prefix": content.get("source_prefix"),
        "source_url": clean_url["display"] if clean_url["ok"] else None,
        "commit": content.get("commit"),
        "ref": content.get("ref"),
        "name": name,
        "label": _clean(content.get("install_cmd"), 200) or None,
    }
    return {
        "type": "marketplace",
        "name": name,
        "files": validated,
        "tree_hash": tree_hash,
        "total_size": size,
        "commit": content.get("commit"),
        "ref": content.get("ref"),
        "source": source,
    }


def _source_spec_from_payload(payload: dict, fallback_entry: dict | None = None) -> dict:
    source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    provider = _clean(source.get("provider") or payload.get("provider"), 40).lower()
    if provider in ("skills.sh", "anthropics"):
        return {
            "provider": provider,
            "repo": _clean(source.get("repo") or payload.get("repo"), 200) or None,
            "skill_id": _clean(source.get("skill_id") or payload.get("skill_id") or payload.get("name"), 120),
        }
    if isinstance(payload.get("source"), str) and payload.get("source").strip().lower() in ("skills.sh", "anthropics"):
        return {
            "provider": payload["source"].strip().lower(),
            "repo": _clean(payload.get("repo"), 200) or None,
            "skill_id": _clean(payload.get("skill_id") or payload.get("name"), 120),
        }
    kind = _clean(source.get("type") or payload.get("source_type"), 40).lower()
    if kind in ("local", "local_path", "path") or payload.get("local_path") or payload.get("source_path"):
        return {
            "type": "local_path",
            "path": payload.get("local_path") or payload.get("source_path") or source.get("path"),
            "label": source.get("label"),
        }
    if kind in ("git", "local_git") or payload.get("git_repo") or payload.get("git_path"):
        return {
            "type": "git",
            "repo": payload.get("git_repo") or payload.get("git_path") or source.get("repo_path") or source.get("repo"),
            "subpath": payload.get("git_subpath") or source.get("subpath"),
            "ref": payload.get("git_ref") or source.get("ref") or "HEAD",
            "label": source.get("label"),
        }
    if fallback_entry:
        entry_source = fallback_entry.get("source") if isinstance(fallback_entry.get("source"), dict) else {}
        fallback_provider = _clean(entry_source.get("provider"), 40).lower()
        if fallback_provider in ("skills.sh", "anthropics"):
            return {
                "provider": fallback_provider,
                "repo": entry_source.get("repo"),
                "skill_id": entry_source.get("skill_id") or fallback_entry.get("name"),
            }
        if entry_source.get("type") == "local_path" and entry_source.get("path"):
            return {"type": "local_path", "path": entry_source["path"]}
        if entry_source.get("type") == "git" and entry_source.get("repo_path"):
            return {
                "type": "git",
                "repo": entry_source["repo_path"],
                "subpath": entry_source.get("subpath"),
                "ref": entry_source.get("ref") or "HEAD",
            }
    raise market.ValidationError("缺少可识别的来源：需要 Marketplace(provider/repo/skill_id)、local_path 或本地 git_repo")


def _read_source(payload: dict, fallback_entry: dict | None = None) -> dict:
    spec = _source_spec_from_payload(payload, fallback_entry=fallback_entry)
    if spec.get("type") == "local_path":
        return _read_local_source(spec.get("path"), label=_clean(spec.get("label") or payload.get("source_label"), 200) or None)
    if spec.get("type") == "git":
        return _read_git_source(spec.get("repo"), spec.get("subpath"), spec.get("ref"), label=_clean(spec.get("label") or payload.get("source_label"), 200) or None)
    if spec.get("provider"):
        return _read_marketplace_source(spec["provider"], spec.get("repo"), spec.get("skill_id") or "", refresh=bool(payload.get("refresh")))
    raise market.ValidationError("无法识别的来源")


def _resolve_existing_target(payload: dict) -> dict:
    target_spec = payload.get("target") if isinstance(payload.get("target"), dict) else None
    key = payload.get("key") or payload.get("path") or payload.get("target_path")
    if target_spec and target_spec.get("path"):
        key = target_spec["path"]
    if target_spec:
        if key:
            real, target = market._resolve_by_key(str(key))
            target["path"] = str(real)
            for field in ("layer", "category", "bot", "project"):
                if target_spec.get(field) and target_spec.get(field) != target.get(field):
                    raise market.ForbiddenError("target 与 key 指向不一致，拒绝操作")
            if target_spec.get("name") and str(target_spec.get("name")) != target.get("name"):
                raise market.ForbiddenError("target.name 与 key 指向不一致，拒绝操作")
            return target
        name = _clean(target_spec.get("name") or payload.get("name"), 120)
        if not name:
            raise market.ValidationError("target 缺少 name")
        target = market.validate_target(target_spec, name, must_exist=True, create_root=False)
        return target
    if key:
        real, target = market._resolve_by_key(str(key))
        target["path"] = str(real)
        return target
    raise market.ValidationError("需要 target 或 key（已安装 Skill 的绝对路径）")


def _target_spec(target: dict) -> dict:
    return {
        "layer": target.get("layer"),
        "category": target.get("category"),
        "bot": target.get("bot"),
        "project": target.get("project"),
    }


def _scan_target_tree(path: Path) -> dict:
    if path.is_symlink():
        raise market.ForbiddenError(f"目标是软链，拒绝操作：{path}")
    if not path.exists():
        return {"exists": False, "tree_hash": None, "files": [], "file_count": 0, "total_size": 0}
    if not path.is_dir():
        raise market.ValidationError(f"目标不是目录：{path}")
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for dirname in dirnames:
            full = Path(dirpath) / dirname
            if full.is_symlink():
                raise market.ForbiddenError(f"目标目录包含软链，拒绝操作：{full.relative_to(path)}")
        for filename in filenames:
            full = Path(dirpath) / filename
            rel = str(full.relative_to(path))
            if full.is_symlink():
                raise market.ForbiddenError(f"目标包含软链文件，拒绝操作：{rel}")
            _validate_rel(rel)
    info = market.local_tree_info(path)
    return {
        "exists": True,
        "tree_hash": info["tree_hash"],
        "files": info["files"],
        "file_count": info["file_count"],
        "total_size": info["total_size"],
    }


def _target_matches(path: Path, expected: dict) -> bool:
    try:
        current = _scan_target_tree(path)
    except market.MarketError:
        return False
    if current["exists"] != bool(expected.get("exists")):
        return False
    if not current["exists"]:
        return True
    return current.get("tree_hash") == expected.get("tree_hash")


def _file_map(files: list[dict]) -> dict[str, dict]:
    return {item["path"]: item for item in files if isinstance(item, dict) and item.get("path")}


def _compare_files(old_files: list[dict], new_files: list[dict]) -> dict:
    old = _file_map(old_files)
    new = _file_map(new_files)
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    modified = sorted(
        path
        for path in set(old) & set(new)
        if (old[path].get("sha256") or old[path].get("size")) != (new[path].get("sha256") or new[path].get("size"))
    )
    return {"added": added, "modified": modified, "removed": removed, "same": not added and not removed and not modified}


def _plan_backup_info(name: str, before_exists: bool) -> dict:
    root = market.ARCHIVE_ROOT
    planned_dir = root / f"<timestamp>-{name}"
    return {
        "archive_root": str(root),
        "planned_dir": str(planned_dir),
        "backup_path": str(planned_dir / "backup") if before_exists else None,
        "note": "实际归档目录在确认执行时创建；计划阶段不落盘",
    }


def _plan_rollback_info(before_exists: bool) -> dict:
    return {
        "available": True,
        "action": "restore_previous" if before_exists else "remove_installed",
        "description": "从操作前备份恢复目标目录与市场索引条目" if before_exists else "删除本次新安装的目录与索引条目",
    }


def _signature(core: dict) -> str:
    canonical = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256(canonical)


def _public_plan(plan: dict) -> dict:
    return {key: value for key, value in plan.items() if not key.startswith("_")}


def _public_record(record: dict) -> dict:
    out = {key: value for key, value in record.items() if not key.startswith("_")}
    if isinstance(out.get("source"), dict):
        out["source"] = _normalize_source(out["source"])
    if out.get("error"):
        out["error"] = _sanitize_error_text(out["error"])
    if isinstance(out.get("log"), list):
        out["log"] = [_safe_log(item) for item in out["log"]]
    return out


def _unsupported_plan(payload: dict, asset_type: str, action: str, reason: str) -> dict:
    preview_target = None
    try:
        target_spec = payload.get("target") if isinstance(payload.get("target"), dict) else None
        if target_spec and (target_spec.get("name") or target_spec.get("path")):
            if target_spec.get("path"):
                _, target = market._resolve_by_key(str(target_spec["path"]))
            else:
                target = _install_target(target_spec, str(target_spec["name"]))
            preview_target = {
                "layer": target.get("layer"),
                "category": target.get("category"),
                "bot": target.get("bot"),
                "project": target.get("project"),
                "name": target.get("name"),
                "path": target.get("path"),
                "root": target.get("root"),
                "exists": bool(target.get("exists")),
            }
    except market.MarketError:
        preview_target = None
    return {
        "ok": True,
        "supported": False,
        "can_execute": False,
        "dry_run": True,
        "asset_type": asset_type,
        "action": action,
        "name": _clean(payload.get("name"), 120) or None,
        "target": preview_target,
        "source": _normalize_source(payload.get("source") if isinstance(payload.get("source"), dict) else {}),
        "blocked_reason": reason,
        "warnings": [reason],
        "files": [],
        "file_count": 0,
        "total_size": 0,
        "changes": {"added": [], "modified": [], "removed": [], "same": True},
        "backup": None,
        "rollback": {"available": False, "action": "unsupported"},
        "confirm_token": None,
        "expires_at": None,
        "plan_id": None,
    }


def capability_matrix() -> dict:
    skill = {
        "install": True,
        "update": True,
        "uninstall": True,
        "enable": False,
        "disable": False,
        "rollback": True,
        "sources": ["marketplace", "local_path", "local_git"],
    }
    read_only = {
        "install": False,
        "update": False,
        "uninstall": False,
        "enable": False,
        "disable": False,
        "rollback": False,
        "sources": [],
        "preview_only": True,
    }
    reasons = {
        "mcp": "MCP 配置写入涉及多 agent 配置与凭据边界（D2/D4 未定），阶段 4 仅提供只读预览，不猜测写入。",
        "plugin": "Plugin 格式与启用语义因 agent 而异，阶段 4 仅提供只读预览，不写插件目录/配置。",
        "hook": "Hook 涉及可执行命令与信任状态，阶段 4 仅提供只读预览，不写 hook 配置。",
        "cli": "CLI 安装/升级涉及系统或用户目录，阶段 4 仅提供只读预览，不写可执行文件。",
    }
    types = {"skill": skill}
    for asset_type in ("mcp", "plugin", "hook", "cli"):
        types[asset_type] = {**read_only, "reason": reasons[asset_type]}
    return {
        "ok": True,
        "supported_asset_types": list(WRITABLE_ASSET_TYPES),
        "types": types,
        "confirmation": {
            "required": True,
            "confirm_param": "confirm=true",
            "token_param": "confirm_token",
            "plan_param": "plan_id",
            "one_time": True,
            "ttl_seconds": int(PLAN_TTL),
        },
        "dry_run_default": True,
        "write_scope": "仅 Skill 目标根（公共池分类 / Bot skills / 项目 .agents/skills）与 ~/orca-archives 归档根",
    }


def capabilities() -> dict:
    return capability_matrix()


def _compute_install(payload: dict) -> dict:
    target_spec = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    if target_spec.get("path"):
        try:
            _, resolved = market._resolve_by_key(str(target_spec["path"]))
            target_spec = {**_target_spec(resolved), "name": resolved["name"]}
        except market.NotFoundError:
            raise
    if not target_spec:
        raise market.ValidationError("安装需要 target（layer/category/bot/project）")
    explicit_name = _clean(payload.get("name") or target_spec.get("name"), 120)
    source_data = _read_source(payload)
    name = explicit_name or source_data["name"]
    if not name:
        raise market.ValidationError("无法确定 Skill 名称")
    if explicit_name and source_data["name"] and explicit_name != source_data["name"]:
        raise market.ValidationError(f"目标名 {explicit_name!r} 与来源 SKILL.md name {source_data['name']!r} 不一致")
    target_spec = dict(target_spec)
    target_spec["name"] = name
    target = _install_target(target_spec, name)
    target_path = Path(target["path"])
    before = _scan_target_tree(target_path)
    if before["exists"] and not bool(payload.get("overwrite", False)):
        raise market.ConflictError(
            f"目标已存在同名 Skill：{target_path}；如确认覆盖（会先备份旧版本）请显式传 overwrite=true"
        )
    validated, tree_hash, total_size = _validate_content_files(source_data["files"], name)
    changes = _compare_files(before.get("files", []), validated)
    after = {"exists": True, "tree_hash": tree_hash, "file_count": len(validated), "total_size": total_size}
    source = _normalize_source(source_data["source"])
    warnings = []
    risks = []
    if before["exists"]:
        warnings.append("目标已存在，确认后将先备份旧版本再原子替换")
        risks.append("overwrite_existing_target")
        if _has_unconfirmed_local_changes(target_path, before):
            warnings.append("目标目录存在本地改动或非本工具安装记录；覆盖前会先备份，但确认前请核对差异")
            risks.append("overwrite_local_changes")
    if source_data.get("type") == "git":
        risks.append("local_git_source")
    if source_data.get("type") == "marketplace":
        risks.append("network_marketplace_source")
    core = {
        "action": "install",
        "asset_type": "skill",
        "name": name,
        "target": {
            "layer": target.get("layer"),
            "category": target.get("category"),
            "bot": target.get("bot"),
            "project": target.get("project"),
            "name": name,
            "path": str(target_path),
            "root": target.get("root"),
        },
        "source": source,
        "before_tree_hash": before.get("tree_hash"),
        "after_tree_hash": tree_hash,
        "changes": changes,
        "files": _public_files(validated),
        "file_count": len(validated),
        "total_size": total_size,
    }
    return {
        "ok": True,
        "supported": True,
        "can_execute": True,
        "dry_run": True,
        "action": "install",
        "asset_type": "skill",
        "name": name,
        "target": core["target"],
        "source": source,
        "version": {
            "commit": source_data.get("commit"),
            "ref": source_data.get("ref"),
            "tree_hash": tree_hash,
        },
        "files": _public_files(validated, action="add"),
        "file_count": len(validated),
        "total_size": total_size,
        "changes": changes,
        "risks": risks,
        "warnings": warnings,
        "before": {
            "exists": before["exists"],
            "tree_hash": before.get("tree_hash"),
            "file_count": before.get("file_count", 0),
            "total_size": before.get("total_size", 0),
        },
        "after": {
            "exists": True,
            "tree_hash": tree_hash,
            "file_count": len(validated),
            "total_size": total_size,
        },
        "backup": _plan_backup_info(name, before["exists"]),
        "rollback": _plan_rollback_info(before["exists"]),
        "preview": {
            "target": core["target"],
            "source": source,
            "version": {
                "commit": source_data.get("commit"),
                "ref": source_data.get("ref"),
                "tree_hash": tree_hash,
            },
            "changes": changes,
            "risks": risks,
            "backup": _plan_backup_info(name, before["exists"]),
            "rollback": _plan_rollback_info(before["exists"]),
        },
        "signature": _signature(core),
        "expires_in": int(PLAN_TTL),
        "_request": copy.deepcopy(payload),
        "_content_files": validated,
        "_before_files": before.get("files", []),
        "_before_index_entry": _sanitize_index_entry(_index_entry_for_path(target_path)),
        "_effective_target": target,
        "_effective_name": name,
    }


def _has_unconfirmed_local_changes(target_path: Path, before: dict) -> bool:
    entry = _index_entry_for_path(target_path)
    if not isinstance(entry, dict):
        return True
    recorded_hash = entry.get("tree_hash")
    if not recorded_hash and isinstance(entry.get("files"), list) and entry["files"]:
        try:
            recorded_hash = market.files_tree_hash(
                [item for item in entry["files"] if isinstance(item, dict) and item.get("path") and item.get("sha256")]
            )
        except (KeyError, TypeError, ValueError):
            recorded_hash = None
    return bool(recorded_hash and recorded_hash != before.get("tree_hash"))


def _index_entry_for_path(target_path: Path) -> dict | None:
    index = market.load_index()
    entries = index.get("skills") if isinstance(index.get("skills"), dict) else {}
    candidates = {Path(str(target_path)).resolve(strict=False), Path(str(target_path.resolve(strict=False))).resolve(strict=False)}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if key in {str(target_path), str(target_path.resolve(strict=False))}:
            return entry
        recorded = entry.get("path")
        if isinstance(recorded, str) and recorded:
            try:
                if Path(recorded).resolve(strict=False) in candidates:
                    return entry
            except OSError:
                continue
    return None


def _compute_update(payload: dict) -> dict:
    target = _resolve_existing_target(payload)
    name = target["name"]
    target_path = Path(target["path"])
    before = _scan_target_tree(target_path)
    if not before["exists"]:
        raise market.NotFoundError(f"目标不存在：{target_path}")
    entry = _index_entry_for_path(target_path)
    recorded_hash = None
    if isinstance(entry, dict):
        if isinstance(entry.get("tree_hash"), str) and entry["tree_hash"]:
            recorded_hash = entry["tree_hash"]
        elif isinstance(entry.get("files"), list) and entry["files"]:
            try:
                recorded_hash = market.files_tree_hash(
                    [item for item in entry["files"] if isinstance(item, dict) and item.get("path") and item.get("sha256")]
                )
            except (KeyError, TypeError, ValueError):
                recorded_hash = None
    local_modified = bool(recorded_hash and recorded_hash != before["tree_hash"])
    source_data = _read_source(payload, fallback_entry=entry)
    source_name = source_data["name"]
    if source_name and source_name != name:
        raise market.ValidationError(f"来源 SKILL.md name={source_name!r} 与目标名 {name!r} 不一致")
    validated, tree_hash, total_size = _validate_content_files(source_data["files"], name)
    changes = _compare_files(before.get("files", []), validated)
    source = _normalize_source(source_data["source"])
    warnings = []
    risks = []
    blocked_reason = None
    if local_modified and not bool(payload.get("allow_local_modified", False)):
        blocked_reason = "local_modified"
        warnings.append("本地文件与安装记录不一致（本地有改动）；默认拒绝自动覆盖，需显式 allow_local_modified=true")
        risks.append("local_modified")
    if not recorded_hash:
        warnings.append("未找到可校验的安装哈希（无法判断本地是否改动）；默认拒绝覆盖，需显式 allow_local_modified=true")
        risks.append("unknown_local_baseline")
        if not bool(payload.get("allow_local_modified", False)):
            blocked_reason = blocked_reason or "unknown_local_baseline"
    if changes["same"]:
        blocked_reason = blocked_reason or "already_up_to_date"
        warnings.append("来源内容与当前本机副本一致，无需更新")
    core = {
        "action": "update",
        "asset_type": "skill",
        "name": name,
        "target": {
            "layer": target.get("layer"),
            "category": target.get("category"),
            "bot": target.get("bot"),
            "project": target.get("project"),
            "name": name,
            "path": str(target_path),
            "root": target.get("root"),
        },
        "source": source,
        "before_tree_hash": before.get("tree_hash"),
        "after_tree_hash": tree_hash,
        "changes": changes,
        "files": _public_files(validated),
        "file_count": len(validated),
        "total_size": total_size,
    }
    can_execute = blocked_reason is None
    return {
        "ok": True,
        "supported": True,
        "can_execute": can_execute,
        "blocked_reason": blocked_reason,
        "dry_run": True,
        "action": "update",
        "asset_type": "skill",
        "name": name,
        "target": core["target"],
        "source": source,
        "version": {
            "commit": source_data.get("commit"),
            "ref": source_data.get("ref"),
            "tree_hash": tree_hash,
            "previous_commit": entry.get("commit") if isinstance(entry, dict) else None,
        },
        "files": _public_files(validated, action="modify_or_add"),
        "file_count": len(validated),
        "total_size": total_size,
        "changes": changes,
        "risks": risks,
        "warnings": warnings,
        "before": {
            "exists": True,
            "tree_hash": before.get("tree_hash"),
            "file_count": before.get("file_count", 0),
            "total_size": before.get("total_size", 0),
        },
        "after": {
            "exists": True,
            "tree_hash": tree_hash,
            "file_count": len(validated),
            "total_size": total_size,
        },
        "backup": _plan_backup_info(name, True),
        "rollback": _plan_rollback_info(True),
        "preview": {
            "target": core["target"],
            "source": source,
            "version": {
                "commit": source_data.get("commit"),
                "ref": source_data.get("ref"),
                "tree_hash": tree_hash,
                "previous_commit": entry.get("commit") if isinstance(entry, dict) else None,
            },
            "changes": changes,
            "risks": risks,
            "backup": _plan_backup_info(name, True),
            "rollback": _plan_rollback_info(True),
        },
        "signature": _signature(core),
        "expires_in": int(PLAN_TTL),
        "_request": copy.deepcopy(payload),
        "_content_files": validated,
        "_before_files": before.get("files", []),
        "_before_index_entry": _sanitize_index_entry(entry),
        "_effective_target": target,
        "_effective_name": name,
    }


def _compute_uninstall(payload: dict) -> dict:
    target = _resolve_existing_target(payload)
    name = target["name"]
    target_path = Path(target["path"])
    before = _scan_target_tree(target_path)
    if not before["exists"]:
        raise market.NotFoundError(f"目标不存在：{target_path}")
    entry = _index_entry_for_path(target_path)
    source = _normalize_source(entry.get("source") if isinstance(entry, dict) else {}) or {"type": "installed"}
    files = [dict(item, action="delete") for item in before.get("files", [])]
    warnings = ["卸载只删除该 Skill 目录，不会自动修改客户端投影；若仍有投影指向它，审计会报悬空软链。"]
    core = {
        "action": "uninstall",
        "asset_type": "skill",
        "name": name,
        "target": {
            "layer": target.get("layer"),
            "category": target.get("category"),
            "bot": target.get("bot"),
            "project": target.get("project"),
            "name": name,
            "path": str(target_path),
            "root": target.get("root"),
        },
        "source": source,
        "before_tree_hash": before.get("tree_hash"),
        "after_tree_hash": None,
        "files": files,
        "file_count": before.get("file_count", 0),
        "total_size": before.get("total_size", 0),
    }
    return {
        "ok": True,
        "supported": True,
        "can_execute": True,
        "dry_run": True,
        "action": "uninstall",
        "asset_type": "skill",
        "name": name,
        "target": core["target"],
        "source": source,
        "version": {"commit": entry.get("commit") if isinstance(entry, dict) else None, "tree_hash": before.get("tree_hash")},
        "files": files,
        "file_count": before.get("file_count", 0),
        "total_size": before.get("total_size", 0),
        "changes": {"added": [], "modified": [], "removed": sorted(item["path"] for item in before.get("files", [])), "same": False},
        "risks": ["destructive_delete_with_backup"],
        "warnings": warnings,
        "before": {
            "exists": True,
            "tree_hash": before.get("tree_hash"),
            "file_count": before.get("file_count", 0),
            "total_size": before.get("total_size", 0),
        },
        "after": {"exists": False, "tree_hash": None, "file_count": 0, "total_size": 0},
        "backup": _plan_backup_info(name, True),
        "rollback": {
            "available": True,
            "action": "restore_from_backup",
            "description": "从归档备份恢复已卸载目录与索引条目",
        },
        "preview": {
            "target": core["target"],
            "source": source,
            "changes": {"added": [], "modified": [], "removed": sorted(item["path"] for item in before.get("files", [])), "same": False},
            "risks": ["destructive_delete_with_backup"],
            "backup": _plan_backup_info(name, True),
            "rollback": {
                "available": True,
                "action": "restore_from_backup",
                "description": "从归档备份恢复已卸载目录与索引条目",
            },
        },
        "signature": _signature(core),
        "expires_in": int(PLAN_TTL),
        "_request": copy.deepcopy(payload),
        "_before_files": before.get("files", []),
        "_before_index_entry": _sanitize_index_entry(entry),
        "_effective_target": target,
        "_effective_name": name,
    }


def _find_record(record_id: str | None = None, manifest_path: str | None = None) -> tuple[dict, Path]:
    archive_root = market.ARCHIVE_ROOT
    if manifest_path:
        raw = Path(os.path.expanduser(str(manifest_path)))
        if raw.is_symlink():
            raise market.ForbiddenError("manifest 路径不允许软链")
        try:
            resolved = raw.resolve(strict=True)
            if not market._within(resolved, archive_root.resolve(strict=False)):
                raise market.ForbiddenError("manifest 不在归档白名单内")
            if resolved.parent.parent != archive_root.resolve(strict=True):
                raise market.ForbiddenError("manifest 必须直接位于归档目录下")
        except OSError as exc:
            raise market.NotFoundError("manifest 不存在") from exc
        if raw.parent.is_symlink():
            raise market.ForbiddenError("归档目录不允许软链")
        if resolved.name != "manifest.json":
            raise market.ValidationError("只允许读取归档目录中的 manifest.json")
        data, error = _read_json(resolved)
        if error or not isinstance(data, dict):
            raise market.ValidationError("manifest 无法解析")
        return data, resolved.parent
    if not record_id or not re.match(r"^[A-Za-z0-9._-]{1,96}$", record_id):
        raise market.ValidationError("需要有效的 record_id 或 manifest_path")
    if not archive_root.is_dir():
        raise market.NotFoundError("没有归档目录")
    try:
        candidates = sorted(archive_root.iterdir())
    except OSError as exc:
        raise market.ValidationError("无法读取归档目录") from exc
    for directory in candidates:
        if directory.is_symlink() or not directory.is_dir():
            continue
        manifest = directory / "manifest.json"
        if not manifest.is_file() or manifest.is_symlink():
            continue
        data, error = _read_json(manifest)
        if not error and isinstance(data, dict) and data.get("record_id") == record_id:
            return data, directory
    raise market.NotFoundError(f"操作记录不存在：{record_id}")


def _read_json(path: Path) -> tuple[dict | None, str | None]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}"
    if not isinstance(data, dict):
        return None, "root_not_object"
    return data, None


def _record_target(record: dict) -> tuple[dict, Path]:
    target_info = record.get("target") if isinstance(record.get("target"), dict) else {}
    spec = {
        "layer": target_info.get("layer"),
        "category": target_info.get("category"),
        "bot": target_info.get("bot"),
        "project": target_info.get("project"),
    }
    name = _clean(target_info.get("name") or record.get("name"), 120)
    if not name:
        raise market.ValidationError("操作记录缺少目标名称")
    target = market.validate_target(spec, name, must_exist=False, create_root=False)
    if target_info.get("path") and str(target["path"]) != str(target_info.get("path")):
        raise market.ForbiddenError("记录中的目标路径与白名单解析结果不一致")
    return target, Path(target["path"])


def _validate_record_backup(record: dict, archive_dir: Path) -> dict:
    before = record.get("before") if isinstance(record.get("before"), dict) else {}
    backup_dir = record.get("before_backup_dir")
    if before.get("exists"):
        if not backup_dir:
            raise market.ConflictError("操作记录缺少操作前备份路径，无法回滚")
        backup_path = Path(str(backup_dir))
        if backup_path.is_symlink():
            raise market.ForbiddenError("备份目录是软链，拒绝恢复")
        try:
            resolved = backup_path.resolve(strict=True)
            if not market._within(resolved, market.ARCHIVE_ROOT.resolve(strict=False)):
                raise market.ForbiddenError("备份目录不在归档白名单内")
            if resolved != (archive_dir / "backup").resolve(strict=False):
                raise market.ForbiddenError("备份目录与操作归档不匹配")
        except OSError as exc:
            raise market.NotFoundError("操作前备份不存在，无法回滚") from exc
        info = market.local_tree_info(resolved)
        if info["tree_hash"] != before.get("tree_hash"):
            raise market.ConflictError("操作前备份校验不一致，拒绝回滚")
        previous_files = record.get("previous_files")
        if isinstance(previous_files, list) and previous_files:
            actual = [(item.get("path"), item.get("size"), item.get("sha256")) for item in info["files"]]
            expected = [(item.get("path"), item.get("size"), item.get("sha256")) for item in previous_files if isinstance(item, dict)]
            if actual != expected:
                raise market.ConflictError("操作前备份文件清单与 manifest 不一致，拒绝回滚")
        return {"backup_dir": str(resolved), "tree_hash": info["tree_hash"], "files": info["files"]}
    return {"backup_dir": None, "tree_hash": None, "files": []}


def _compute_rollback(payload: dict) -> dict:
    record, archive_dir = _find_record(payload.get("record_id"), payload.get("manifest_path"))
    if record.get("asset_type") not in (None, "skill"):
        return _unsupported_plan(payload, str(record.get("asset_type")), "rollback", "阶段 4 仅支持 Skill 回滚")
    target, target_path = _record_target(record)
    after = record.get("after") if isinstance(record.get("after"), dict) else {}
    before = record.get("before") if isinstance(record.get("before"), dict) else {}
    current = _scan_target_tree(target_path)
    expected_exists = bool(after.get("exists"))
    if record.get("status") != "success" or not record.get("rollback_available"):
        raise market.ConflictError("源操作记录未完成，拒绝回滚")
    if current["exists"] != expected_exists or (expected_exists and current.get("tree_hash") != after.get("tree_hash")):
        raise market.ConflictError("目标在操作后已变化，拒绝回滚；请重新检查当前状态")
    backup_info = _validate_record_backup(record, archive_dir)
    name = target["name"]
    before_exists = bool(before.get("exists"))
    if before_exists:
        prev_files = backup_info["files"]
        plan_files = [
            {
                "path": item["path"],
                "size": item.get("size", 0),
                "sha256": item.get("sha256"),
                "action": "restore",
            }
            for item in prev_files
        ]
    else:
        prev_files = []
        plan_files = [dict(item, action="delete") for item in current.get("files", [])]
    core = {
        "action": "rollback",
        "asset_type": "skill",
        "name": name,
        "rollback_of": record.get("record_id"),
        "target": {
            "layer": target.get("layer"),
            "category": target.get("category"),
            "bot": target.get("bot"),
            "project": target.get("project"),
            "name": name,
            "path": str(target_path),
            "root": target.get("root"),
        },
        "before_tree_hash": current.get("tree_hash"),
        "after_tree_hash": before.get("tree_hash"),
        "files": plan_files,
    }
    return {
        "ok": True,
        "supported": True,
        "can_execute": True,
        "dry_run": True,
        "action": "rollback",
        "asset_type": "skill",
        "name": name,
        "rollback_of": record.get("record_id"),
        "target": core["target"],
        "source": {"type": "rollback", "record_id": record.get("record_id")},
        "version": {"commit": None, "tree_hash": before.get("tree_hash")},
        "files": plan_files,
        "file_count": len(plan_files),
        "total_size": sum(int(item.get("size") or 0) for item in plan_files),
        "changes": {
            "added": sorted(item["path"] for item in plan_files if item.get("action") == "restore"),
            "modified": [],
            "removed": sorted(item["path"] for item in plan_files if item.get("action") == "delete"),
            "same": False,
        },
        "risks": ["rollback_restores_previous_state"],
        "warnings": ["回滚会恢复目标目录与市场索引；若目标在操作后发生变化将拒绝执行。"],
        "before": {
            "exists": current["exists"],
            "tree_hash": current.get("tree_hash"),
            "file_count": current.get("file_count", 0),
            "total_size": current.get("total_size", 0),
        },
        "after": {
            "exists": before_exists,
            "tree_hash": before.get("tree_hash"),
            "file_count": len(prev_files),
            "total_size": sum(int(item.get("size") or 0) for item in prev_files),
        },
        "backup": _plan_backup_info(name, current["exists"]),
        "rollback": {
            "available": True,
            "action": "restore_previous" if current["exists"] else "remove_installed",
            "description": "回滚操作本身会先备份当前状态，支持再次恢复",
        },
        "preview": {
            "target": core["target"],
            "source": {"type": "rollback", "record_id": record.get("record_id")},
            "changes": {
                "added": sorted(item["path"] for item in plan_files if item.get("action") == "restore"),
                "modified": [],
                "removed": sorted(item["path"] for item in plan_files if item.get("action") == "delete"),
                "same": False,
            },
            "risks": ["rollback_restores_previous_state"],
            "backup": _plan_backup_info(name, current["exists"]),
            "rollback": {
                "available": True,
                "action": "restore_previous" if current["exists"] else "remove_installed",
                "description": "回滚操作本身会先备份当前状态，支持再次恢复",
            },
        },
        "signature": _signature(core),
        "expires_in": int(PLAN_TTL),
        "_request": copy.deepcopy(payload),
        "_record": record,
        "_record_archive_dir": str(archive_dir),
        "_record_backup": backup_info,
        "_before_index_entry": _sanitize_index_entry(_index_entry_for_path(target_path)),
        "_effective_target": target,
        "_effective_name": name,
    }


def _compute_plan(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise market.ValidationError("请求体必须是 JSON 对象")
    action = _action(payload)
    asset_type = _asset_type(payload)
    if asset_type != "skill":
        return _unsupported_plan(
            payload,
            asset_type,
            action,
            f"{asset_type.upper()} 的写入语义与格式未充分验证（D2/D4 未定），阶段 4 仅提供只读预览，不写入配置。",
        )
    if action in ("enable", "disable"):
        return _unsupported_plan(
            payload,
            asset_type,
            action,
            "阶段 4 不实现 enable/disable：Skill 以目录存在为启用状态，其他类型的启用语义需逐类型定义（D2）。",
        )
    if action == "install":
        return _compute_install(payload)
    if action == "update":
        return _compute_update(payload)
    if action == "uninstall":
        return _compute_uninstall(payload)
    if action == "rollback":
        return _compute_rollback(payload)
    raise market.ValidationError(f"不支持的 action：{action}")


def plan_operation(payload: dict) -> dict:
    """Dry-run OperationPlan; no filesystem writes."""
    plan = _compute_plan(payload)
    if not plan.get("supported") or not plan.get("can_execute"):
        plan["plan_id"] = None
        plan["confirm_token"] = None
        plan["expires_at"] = None
        return _public_plan(plan)
    plan_id = secrets.token_hex(16)
    confirm_token = secrets.token_urlsafe(32)
    expires_at_epoch = time.time() + PLAN_TTL
    plan["plan_id"] = plan_id
    plan["confirm_token"] = confirm_token
    plan["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(expires_at_epoch))
    with _LOCK:
        expired = [key for key, value in _OPS.items() if value["expires_at_epoch"] <= time.time()]
        for key in expired:
            _OPS.pop(key, None)
        while len(_OPS) >= MAX_PLANS:
            oldest = min(_OPS.items(), key=lambda item: item[1]["created_at"])[0]
            _OPS.pop(oldest, None)
        _OPS[plan_id] = {
            "created_at": time.time(),
            "expires_at_epoch": expires_at_epoch,
            "token_hash": hashlib.sha256(confirm_token.encode("utf-8")).digest(),
            "signature": plan["signature"],
            "plan": plan,
            "used": False,
        }
    return _public_plan(plan)


def _reject_unconfirmed(payload: dict) -> tuple[str, dict]:
    if payload.get("confirm") is not True:
        raise market.ValidationError("需要显式确认 confirm=true 与一次性 confirm_token 才能执行；当前仅返回预览，不落盘")
    plan_id = _clean(payload.get("plan_id"), 80)
    token = payload.get("confirm_token")
    if not plan_id or not isinstance(token, str) or not token:
        raise market.ValidationError("缺少 plan_id 或 confirm_token；请先生成计划并显式确认")
    now = time.time()
    with _LOCK:
        entry = _OPS.get(plan_id)
        if not entry:
            raise market.ForbiddenError("确认凭证不存在或已过期，请重新生成计划")
        if entry.get("used"):
            raise market.ConflictError("确认凭证已使用（一次性），请重新生成计划")
        if entry["expires_at_epoch"] <= now:
            _OPS.pop(plan_id, None)
            raise market.ForbiddenError("确认凭证已过期，请重新生成计划")
        expected = entry.get("token_hash") or b""
        actual = hashlib.sha256(token.encode("utf-8")).digest()
        if not expected or not hmac.compare_digest(actual, expected):
            raise market.ForbiddenError("confirm_token 无效")
        entry["used"] = True
        stored = entry["plan"]
    return plan_id, stored


def _ensure_parent_root(plan: dict) -> dict:
    target_info = plan["target"]
    spec = {
        "layer": target_info.get("layer"),
        "category": target_info.get("category"),
        "bot": target_info.get("bot"),
        "project": target_info.get("project"),
    }
    target = market.validate_target(spec, plan["name"], must_exist=False, create_root=True)
    if str(target["path"]) != str(target_info["path"]):
        raise market.ConflictError("目标路径与计划不一致")
    return target


def _write_manifest(archive_dir: Path, manifest: dict) -> Path:
    path = archive_dir / "manifest.json"
    market._write_json_atomic(path, manifest)
    return path


def _backup_target(target_path: Path, archive_dir: Path, expected_tree_hash: str | None, log: list[str]) -> dict | None:
    if not target_path.exists():
        return None
    if target_path.is_symlink():
        raise market.ForbiddenError(f"目标是软链，拒绝操作：{target_path}")
    backup_dir = archive_dir / "backup"
    log.append(f"备份旧版本 {target_path} -> {backup_dir}")
    market._copy_tree(target_path, backup_dir)
    info = market.local_tree_info(backup_dir)
    if expected_tree_hash and info["tree_hash"] != expected_tree_hash:
        raise market.ConflictError("备份树哈希与计划不一致，取消写入")
    return {"path": str(backup_dir), "tree_hash": info["tree_hash"], "files": info["files"]}


def _remove_directory_safely(target: Path, log: list[str]) -> Path:
    if target.is_symlink():
        raise market.ForbiddenError(f"目标是软链，拒绝删除：{target}")
    token = f"{os.getpid()}-{threading.get_ident()}-{int(time.time() * 1000) % 1000000}"
    staging = target.parent / f".skillmanage-remove-{target.name}-{token}"
    if staging.exists():
        raise market.ConflictError("删除临时目录已存在，稍后重试")
    os.rename(target, staging)
    log.append(f"移出待删除目录 -> {staging}")
    try:
        shutil.rmtree(staging)
    except Exception:
        if staging.exists() and not target.exists():
            try:
                os.rename(staging, target)
            except OSError:
                pass
        raise
    log.append(f"已删除 {target}")
    return staging


def _restore_tree_atomically(backup_dir: Path, target: Path, expected_tree_hash: str, log: list[str]) -> None:
    if target.is_symlink():
        raise market.ForbiddenError(f"目标是软链，拒绝恢复：{target}")
    token = f"{os.getpid()}-{threading.get_ident()}-{int(time.time() * 1000) % 1000000}"
    tmp = target.parent / f".skillmanage-restore-{target.name}-{token}"
    old = target.parent / f".skillmanage-old-{target.name}-{token}"
    if tmp.exists() or old.exists():
        raise market.ConflictError("恢复临时目录已存在")
    log.append(f"复制备份到临时目录 {tmp}")
    market._copy_tree(backup_dir, tmp)
    copied = market.local_tree_info(tmp)
    if copied["tree_hash"] != expected_tree_hash:
        shutil.rmtree(tmp, ignore_errors=True)
        raise market.ConflictError("恢复文件校验不一致")
    try:
        if target.exists():
            os.rename(target, old)
            log.append(f"移开当前目录 -> {old}")
        os.rename(tmp, target)
        log.append(f"恢复落位 {target}")
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
    except Exception:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        if old.exists() and not target.exists():
            try:
                os.rename(old, target)
            except OSError:
                pass
        raise


def _next_index_entry(plan: dict, content_files: list[dict], archive_dir: Path, now: str) -> dict:
    target = plan["target"]
    source = plan["source"]
    previous = plan.get("_before_index_entry")
    previous_installed_at = previous.get("installed_at") if isinstance(previous, dict) else None
    return {
        "name": plan["name"],
        "layer": target.get("layer"),
        "category": target.get("category"),
        "bot": target.get("bot"),
        "project": target.get("project"),
        "path": target.get("path"),
        "root": target.get("root"),
        "source": source,
        "commit": plan.get("version", {}).get("commit") or source.get("commit"),
        "version": plan.get("version", {}).get("commit") or source.get("version"),
        "fetched_at": now,
        "installed_at": previous_installed_at or now,
        "updated_at": now,
        "file_count": len(content_files),
        "total_size": sum(int(item.get("size") or 0) for item in content_files),
        "tree_hash": plan["after"]["tree_hash"],
        "files": [
            {
                "path": item["path"],
                "size": int(item.get("size") or 0),
                "sha256": item.get("sha256"),
            }
            for item in content_files
        ],
        "archive": str(archive_dir),
    }


def _base_manifest(plan: dict, record_id: str, archive_dir: Path) -> dict:
    return {
        "version": 1,
        "kind": "OperationRecord",
        "record_id": record_id,
        "plan_id": plan.get("plan_id"),
        "action": plan["action"],
        "asset_type": plan["asset_type"],
        "name": plan["name"],
        "status": "in_progress",
        "timestamp": _now_iso(),
        "target": plan["target"],
        "source": plan["source"],
        "version_info": plan.get("version") or {},
        "files": plan.get("files") or [],
        "file_count": plan.get("file_count", 0),
        "total_size": plan.get("total_size", 0),
        "before": plan.get("before") or {},
        "after": plan.get("after") or {},
        "before_backup_dir": None,
        "previous_files": None,
        "before_index_entry": plan.get("_before_index_entry"),
        "rollback_of": plan.get("rollback_of"),
        "rollback_available": False,
        "archive_dir": str(archive_dir),
        "log": [],
        "error": None,
        "confirmed": True,
    }


def _fail_record(
    archive_dir: Path,
    manifest: dict,
    record: dict,
    exc: Exception,
    log: list[str],
    rolled_back: bool,
) -> None:
    record["status"] = "rolled_back" if rolled_back else "failed"
    record["rolled_back"] = rolled_back
    record["error"] = _sanitize_error_text(f"{type(exc).__name__}: {exc}")
    record["completed_at"] = _now_iso()
    record["log"] = [_safe_log(item) for item in log]
    record["manifest"] = str(archive_dir / "manifest.json")
    record["archive_dir"] = str(archive_dir)
    manifest["status"] = record["status"]
    manifest["rolled_back"] = rolled_back
    manifest["error"] = record["error"]
    manifest["completed_at"] = record["completed_at"]
    manifest["log"] = record["log"]
    try:
        _write_manifest(archive_dir, manifest)
    except Exception:
        pass


def _execute_install_or_update(plan: dict, archive_dir: Path, manifest: dict, record: dict, log: list[str]) -> dict:
    target = _ensure_parent_root(plan)
    target_path = Path(target["path"])
    before_state = _scan_target_tree(target_path)
    expected_before = plan.get("before") or {}
    if before_state["exists"] != bool(expected_before.get("exists")) or (
        before_state["exists"] and before_state.get("tree_hash") != expected_before.get("tree_hash")
    ):
        raise market.ConflictError("目标在计划后发生变化，请重新生成计划")
    content_files = plan["_content_files"]
    _validate_content_files(content_files, plan["name"])
    backup_info = None
    old_index = copy.deepcopy(market.load_index())
    old = None
    swapped = False
    index_attempted = False
    try:
        if before_state["exists"]:
            backup_info = _backup_target(target_path, archive_dir, expected_before.get("tree_hash"), log)
            manifest["before_backup_dir"] = backup_info["path"]
            manifest["previous_files"] = backup_info["files"]
            manifest["previous_tree_hash"] = backup_info["tree_hash"]
            _write_manifest(archive_dir, manifest)
        old = market._swap_in(target_path, content_files, plan["name"], log)
        swapped = True
        landed = market.local_tree_info(target_path)
        if landed["tree_hash"] != plan["after"]["tree_hash"]:
            raise market.ValidationError("落盘后 tree_hash 校验不一致")
        index = market.load_index()
        index.setdefault("skills", {})[str(target_path)] = _next_index_entry(plan, content_files, archive_dir, _now_iso())
        index_attempted = True
        market._save_index(index)
        market._commit_swap(old, log)
        old = None
        record["status"] = "success"
        record["rollback_available"] = True
        record["completed_at"] = _now_iso()
        record["log"] = [_safe_log(item) for item in log]
        manifest["status"] = "success"
        manifest["rollback_available"] = True
        manifest["completed_at"] = record["completed_at"]
        manifest["log"] = record["log"]
        manifest["tree_hash"] = plan["after"]["tree_hash"]
        manifest["archive_dir"] = str(archive_dir)
        manifest_path = _write_manifest(archive_dir, manifest)
        record["manifest"] = str(manifest_path)
        record["archive_dir"] = str(archive_dir)
        record["backup_dir"] = backup_info["path"] if backup_info else None
        return record
    except Exception as exc:
        rolled_back = False
        if swapped:
            if old is not None:
                market._rollback_swap(target_path, old, log)
                rolled_back = _target_matches(target_path, before_state)
            elif target_path.exists():
                shutil.rmtree(target_path, ignore_errors=True)
                rolled_back = not target_path.exists()
                log.append(f"回滚：删除新安装目录 {target_path}")
        if not rolled_back:
            try:
                if before_state["exists"] and backup_info:
                    _restore_tree_atomically(Path(backup_info["path"]), target_path, before_state["tree_hash"], log)
                    rolled_back = _target_matches(target_path, before_state)
                elif not before_state["exists"] and target_path.exists():
                    shutil.rmtree(target_path, ignore_errors=True)
                    rolled_back = not target_path.exists()
            except Exception as restore_exc:
                log.append(f"回滚恢复失败：{type(restore_exc).__name__}: {_safe_log(restore_exc)}")
        if index_attempted:
            try:
                market._save_index(old_index)
            except Exception as idx_exc:
                log.append(f"索引回滚警告：{type(idx_exc).__name__}: {_safe_log(idx_exc)}")
        record["rolled_back"] = rolled_back
        _fail_record(archive_dir, manifest, record, exc, log, rolled_back)
        raise OperationError(f"操作失败：{_sanitize_error_text(exc)}", record=record) from exc


def _execute_uninstall(plan: dict, archive_dir: Path, manifest: dict, record: dict, log: list[str]) -> dict:
    target = _ensure_parent_root(plan)
    target_path = Path(target["path"])
    before_state = _scan_target_tree(target_path)
    expected_before = plan.get("before") or {}
    if not before_state["exists"] or before_state.get("tree_hash") != expected_before.get("tree_hash"):
        raise market.ConflictError("目标在计划后发生变化，请重新生成计划")
    old_index = copy.deepcopy(market.load_index())
    backup_info = None
    index_attempted = False
    try:
        backup_info = _backup_target(target_path, archive_dir, expected_before.get("tree_hash"), log)
        if not backup_info:
            raise market.ValidationError("目标不存在，无法卸载")
        manifest["before_backup_dir"] = backup_info["path"]
        manifest["previous_files"] = backup_info["files"]
        manifest["previous_tree_hash"] = backup_info["tree_hash"]
        _write_manifest(archive_dir, manifest)
        recheck = _scan_target_tree(target_path)
        if not recheck["exists"] or recheck.get("tree_hash") != expected_before.get("tree_hash"):
            raise market.ConflictError("卸载前目标发生变化")
        _remove_directory_safely(target_path, log)
        index = market.load_index()
        entries = index.setdefault("skills", {})
        entries.pop(str(target_path), None)
        resolved = str(target_path.resolve(strict=False))
        for key in list(entries):
            entry = entries[key]
            if not isinstance(entry, dict):
                continue
            recorded = entry.get("path")
            if key == resolved or (isinstance(recorded, str) and str(Path(recorded).resolve(strict=False)) == resolved):
                entries.pop(key, None)
        index_attempted = True
        market._save_index(index)
        record["status"] = "success"
        record["rollback_available"] = True
        record["completed_at"] = _now_iso()
        record["log"] = [_safe_log(item) for item in log]
        manifest["status"] = "success"
        manifest["rollback_available"] = True
        manifest["completed_at"] = record["completed_at"]
        manifest["log"] = record["log"]
        manifest["archive_dir"] = str(archive_dir)
        manifest_path = _write_manifest(archive_dir, manifest)
        record["manifest"] = str(manifest_path)
        record["archive_dir"] = str(archive_dir)
        record["backup_dir"] = backup_info["path"]
        record["deleted_path"] = str(target_path)
        return record
    except Exception as exc:
        rolled_back = False
        try:
            if not target_path.exists():
                _restore_tree_atomically(Path(backup_info["path"]), target_path, before_state["tree_hash"], log)
                rolled_back = _target_matches(target_path, before_state)
        except Exception as restore_exc:
            log.append(f"回滚恢复失败：{type(restore_exc).__name__}: {_safe_log(restore_exc)}")
        if index_attempted:
            try:
                market._save_index(old_index)
            except Exception as idx_exc:
                log.append(f"索引回滚警告：{type(idx_exc).__name__}: {_safe_log(idx_exc)}")
        record["rolled_back"] = rolled_back
        _fail_record(archive_dir, manifest, record, exc, log, rolled_back)
        raise OperationError(f"卸载失败：{_sanitize_error_text(exc)}", record=record) from exc


def _execute_rollback(plan: dict, archive_dir: Path, manifest: dict, record: dict, log: list[str]) -> dict:
    source_record = plan["_record"]
    before = plan.get("before") or {}
    after = plan.get("after") or {}
    target = _ensure_parent_root(plan)
    target_path = Path(target["path"])
    current = _scan_target_tree(target_path)
    src_after = source_record.get("after") if isinstance(source_record.get("after"), dict) else {}
    if current["exists"] != bool(src_after.get("exists")) or (
        current["exists"] and current.get("tree_hash") != src_after.get("tree_hash")
    ):
        raise market.ConflictError("目标在操作后已变化，拒绝回滚")
    if source_record.get("status") != "success" or not source_record.get("rollback_available"):
        raise market.ConflictError("源操作记录未完成，拒绝回滚")
    backup_info = None
    old_index = copy.deepcopy(market.load_index())
    source_archive = Path(plan["_record_archive_dir"])
    index_attempted = False
    try:
        if current["exists"]:
            backup_info = _backup_target(target_path, archive_dir, current.get("tree_hash"), log)
            manifest["before_backup_dir"] = backup_info["path"]
            manifest["previous_files"] = backup_info["files"]
            manifest["previous_tree_hash"] = backup_info["tree_hash"]
            _write_manifest(archive_dir, manifest)
        if after.get("exists"):
            record_backup = plan["_record_backup"]
            _restore_tree_atomically(Path(record_backup["backup_dir"]), target_path, after["tree_hash"], log)
        else:
            if target_path.exists():
                _remove_directory_safely(target_path, log)
        landed = _scan_target_tree(target_path)
        if landed["exists"] != bool(after.get("exists")) or (landed["exists"] and landed.get("tree_hash") != after.get("tree_hash")):
            raise market.ValidationError("回滚落盘后 tree_hash 校验不一致")
        index = market.load_index()
        entries = index.setdefault("skills", {})
        previous_entry = source_record.get("before_index_entry")
        if isinstance(previous_entry, dict):
            entries[str(target_path)] = _sanitize_index_entry(previous_entry)
        else:
            entries.pop(str(target_path), None)
        index_attempted = True
        market._save_index(index)
        record["status"] = "success"
        record["rollback_available"] = True
        record["completed_at"] = _now_iso()
        record["log"] = [_safe_log(item) for item in log]
        manifest["status"] = "success"
        manifest["rollback_available"] = True
        manifest["completed_at"] = record["completed_at"]
        manifest["log"] = record["log"]
        manifest["tree_hash"] = after.get("tree_hash")
        manifest_path = _write_manifest(archive_dir, manifest)
        record["manifest"] = str(manifest_path)
        record["archive_dir"] = str(archive_dir)
        record["backup_dir"] = backup_info["path"] if backup_info else None
        record["source_record_archive"] = str(source_archive)
        return record
    except Exception as exc:
        rolled_back = False
        try:
            if current["exists"] and backup_info:
                _restore_tree_atomically(Path(backup_info["path"]), target_path, current["tree_hash"], log)
                rolled_back = _target_matches(target_path, current)
            elif not current["exists"] and target_path.exists():
                _remove_directory_safely(target_path, log)
                rolled_back = not target_path.exists()
        except Exception as restore_exc:
            log.append(f"回滚操作恢复失败：{type(restore_exc).__name__}: {_safe_log(restore_exc)}")
        if index_attempted:
            try:
                market._save_index(old_index)
            except Exception as idx_exc:
                log.append(f"索引回滚警告：{type(idx_exc).__name__}: {_safe_log(idx_exc)}")
        record["rolled_back"] = rolled_back
        _fail_record(archive_dir, manifest, record, exc, log, rolled_back)
        raise OperationError(f"回滚失败：{_sanitize_error_text(exc)}", record=record) from exc


def execute_operation(payload: dict) -> dict:
    """Execute a previously confirmed OperationPlan; requires confirm + one-time token."""
    if not isinstance(payload, dict):
        raise market.ValidationError("请求体必须是 JSON 对象")
    if payload.get("dry_run") is True:
        return plan_operation(payload)
    plan_id, stored = _reject_unconfirmed(payload)
    with _EXEC_LOCK:
        request = stored.get("_request") or {}
        fresh = _compute_plan(request)
        if fresh.get("signature") != stored.get("signature"):
            raise market.ConflictError("计划已变化（目标或来源改变），拒绝执行；请重新生成计划并确认")
        if not fresh.get("supported") or not fresh.get("can_execute"):
            raise market.ConflictError("计划不可执行：" + _clean(fresh.get("blocked_reason"), 200))
        action = fresh["action"]
        name = fresh["name"]
        archive_dir = market._make_archive_dir(name)
        record_id = secrets.token_hex(12)
        record = _base_manifest(fresh, record_id, archive_dir)
        log: list[str] = record["log"]
        manifest = dict(record)
        try:
            _write_manifest(archive_dir, manifest)
            if action in ("install", "update"):
                return _public_record(_execute_install_or_update(fresh, archive_dir, manifest, record, log))
            if action == "uninstall":
                return _public_record(_execute_uninstall(fresh, archive_dir, manifest, record, log))
            if action == "rollback":
                return _public_record(_execute_rollback(fresh, archive_dir, manifest, record, log))
            raise market.ValidationError(f"不支持的 action：{action}")
        except OperationError:
            raise
        except market.MarketError as exc:
            _fail_record(archive_dir, manifest, record, exc, log, False)
            raise
        except Exception as exc:
            _fail_record(archive_dir, manifest, record, exc, log, False)
            raise OperationError(f"操作失败：{_sanitize_error_text(exc)}", record=record) from exc


def list_records(limit: int = 50) -> dict:
    """List OperationRecord summaries from the archive root (no backup content)."""
    root = market.ARCHIVE_ROOT
    records: list[dict] = []
    if root.is_dir():
        try:
            dirs = sorted([p for p in root.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            dirs = []
        for directory in dirs:
            manifest = directory / "manifest.json"
            if not manifest.is_file() or manifest.is_symlink():
                continue
            data, error = _read_json(manifest)
            if error or not isinstance(data, dict):
                continue
            if not data.get("record_id") and not data.get("plan_id"):
                continue
            summary = {
                "record_id": data.get("record_id"),
                "plan_id": data.get("plan_id"),
                "action": data.get("action"),
                "asset_type": data.get("asset_type"),
                "name": data.get("name"),
                "status": data.get("status"),
                "timestamp": data.get("timestamp"),
                "completed_at": data.get("completed_at"),
                "target": data.get("target"),
                "source": _normalize_source(data.get("source")) if isinstance(data.get("source"), dict) else {},
                "rollback_of": data.get("rollback_of"),
                "rollback_available": bool(data.get("rollback_available")),
                "rolled_back": bool(data.get("rolled_back")),
                "archive_dir": str(directory),
                "manifest": str(manifest),
                "error": _sanitize_error_text(data.get("error")) if data.get("error") else None,
            }
            records.append(summary)
            if len(records) >= max(1, min(int(limit), 200)):
                break
    return {"ok": True, "records": records, "total": len(records), "read_only": True}

