#!/usr/bin/env python3
"""Local browser + Skill market for the three Skill layers on this machine.

Layers shown:
  1. public pool   ~/.agents/skills/{external,general,scenario,learned}/<name>/
  2. bot private   ~/.orca/bots/<bot>/skills/<name>/
  3. project       <project>/.agents/skills/<name>/  (projects from ~/.agents/skill-audit.json)

Plus client projections (~/.claude/skills, ~/.codex/skills, ~/.pi/agent/skills,
~/.dsh/skills, ~/.config/opencode/skills) with link health.

Browse/audit endpoints are GET/HEAD only.  Market write endpoints (POST
/api/market/plan|install|update|uninstall) are implemented in skill_market.py
and require a per-process random token injected into the page
(X-SkillManage-Token) plus same-origin checks; every path is realpath-checked
against the write whitelist.  --export stays a read-only static snapshot.

Usage:
  python3 skill-browser.py                      # serve on 127.0.0.1:8765
  python3 skill-browser.py --port 8799
  python3 skill-browser.py --export /tmp/skills.html
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.dont_write_bytecode = True
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import skill_market as market  # noqa: E402  (same directory, released together)
import skill_assets as assets_scan  # noqa: E402  (read-only unified scanner)
import skill_ops as ops  # noqa: E402  (confirmed, backup/rollback Skill operations)
import skill_version  # noqa: E402  (single-source VERSION/BUILD)

SKILL_VERSION = skill_version.read_version()
SKILL_BUILD = skill_version.read_build()
SERVER_VERSION = skill_version.server_version(SKILL_VERSION)

HOME = Path.home()
POOL = HOME / ".agents/skills"
CATEGORIES = ("external", "general", "scenario", "learned")
REGISTRY = HOME / ".agents/skill-audit.json"
AUDIT_SCRIPT = POOL / "general/skill-management/scripts/skill-audit.sh"
BOTS_ROOT = HOME / ".orca/bots"
CLIENTS = (
    ".claude/skills",
    ".codex/skills",
    ".pi/agent/skills",
    ".dsh/skills",
    ".config/opencode/skills",
)
# ego lite recreates this top-level link on launch/upgrade; owner 2026-12-21
# accepted it as a known exception, so it is reported but never failed.
KNOWN_TOPLEVEL_EXCEPTIONS = {"ego-browser"}
IGNORED_TOPLEVEL = {"AGENTS.md", "CLAUDE.md", "README.md"}
FRONTMATTER_KEYS = ("name", "description", "when_to_use", "license", "version")
PREVIEW_CHARS = 4000
PREVIEW_LINES = 60
CACHE_TTL = 5.0
AUDIT_TIMEOUT = 60

_CACHE: dict = {"at": 0.0, "data": None}
_LOCK = threading.Lock()
WRITE_METHODS = ("POST",)
WRITE_TOKEN_HEADER = "X-SkillManage-Token"
TRANSLATION_CONFIG_REL = ".agents/skill-manage/translation.json"


def invalidate_inventory() -> None:
    with _LOCK:
        _CACHE["at"] = 0.0
        _CACHE["data"] = None


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _resolve(path: Path) -> str | None:
    try:
        return str(Path(path).resolve(strict=True))
    except (OSError, RuntimeError):
        return None


def _read_text(path: Path, limit: int = 400_000) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return None


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Minimal YAML frontmatter reader: top-level keys plus folded blocks."""
    if not text.startswith("---"):
        return {}, ""
    lines = text.splitlines()
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            end = index
            break
    if end is None:
        return {}, ""
    raw = "\n".join(lines[1:end])
    data: dict[str, str] = {}
    key = None
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1] in (" ", "\t"):
            if key:
                data[key] = (data[key] + " " + stripped).strip() if data[key] else stripped
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            key = None
            continue
        key = match.group(1)
        value = match.group(2).strip()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            value = ""
        data[key] = _unquote(value)
    return {k: data[k] for k in FRONTMATTER_KEYS if k in data}, raw


def read_skill_md(real_dir: str | None) -> dict:
    if not real_dir:
        return {"has_skill_md": False, "frontmatter": {}, "frontmatter_raw": "", "preview": ""}
    entry = Path(real_dir) / "SKILL.md"
    if not entry.is_file():
        return {"has_skill_md": False, "frontmatter": {}, "frontmatter_raw": "", "preview": ""}
    text = _read_text(entry)
    if text is None:
        return {"has_skill_md": False, "frontmatter": {}, "frontmatter_raw": "", "preview": ""}
    frontmatter, raw = parse_frontmatter(text)
    preview_lines = text.splitlines()[:PREVIEW_LINES]
    preview = "\n".join(preview_lines)[:PREVIEW_CHARS]
    return {
        "has_skill_md": True,
        "frontmatter": frontmatter,
        "frontmatter_raw": raw,
        "preview": preview,
    }


def registry() -> dict:
    try:
        raw = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"ok": False, "projects": [], "sources": [], "error": f"missing {REGISTRY}"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "projects": [], "sources": [], "error": f"{REGISTRY}: {exc}"}
    projects, sources = [], []
    for value in raw.get("projects", []) or []:
        try:
            projects.append(str(Path(os.path.expanduser(value)).resolve(strict=False)))
        except (OSError, RuntimeError):
            continue
    for value in raw.get("sources", []) or []:
        try:
            sources.append(str(Path(os.path.expanduser(value)).resolve(strict=False)))
        except (OSError, RuntimeError):
            continue
    return {"ok": True, "projects": projects, "sources": sources, "error": None}


def layer_roots() -> list[Path]:
    """Every directory a skill body may live in on this machine."""
    roots: list[Path] = []
    if POOL.is_dir():
        roots.append(POOL.resolve())
    try:
        bot_dirs = sorted(p for p in BOTS_ROOT.glob("*/skills") if p.is_dir())
    except OSError:
        bot_dirs = []
    roots.extend(Path(p).resolve() for p in bot_dirs)
    for project in registry()["projects"]:
        candidate = Path(project) / ".agents/skills"
        if candidate.is_dir():
            roots.append(candidate.resolve())
    # Installed skills recorded in the market index may live in a manual
    # project root that is not in skill-audit.json; allow reading their roots
    # only after the same whitelist validation used for writes.
    try:
        for entry in market.load_index()["skills"].values():
            try:
                root_real, _meta = market.resolve_root(
                    {
                        "layer": entry.get("layer"),
                        "category": entry.get("category"),
                        "bot": entry.get("bot"),
                        "project": entry.get("project"),
                    },
                    create=False,
                )
            except market.MarketError:
                continue
            if root_real.is_dir() and root_real not in roots:
                roots.append(root_real)
    except Exception:
        pass
    return roots


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


# --------------------------------------------------------------------------
# scan
# --------------------------------------------------------------------------
def _record(path: Path, layer: str, **extra) -> dict:
    record = {
        "name": path.name,
        "layer": layer,
        "path": str(path),
        "kind": "symlink" if path.is_symlink() else "dir",
        "link_target": None,
        "real_path": None,
    }
    if path.is_symlink():
        try:
            record["link_target"] = os.readlink(path)
        except OSError:
            record["link_target"] = None
    record["real_path"] = _resolve(path)
    record.update(extra)
    record.update(read_skill_md(record["real_path"]))
    return record


def _scan_dir(root: Path, layer: str, **extra) -> list[dict]:
    records: list[dict] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return records
    for name in names:
        if name.startswith("."):
            continue
        entry = root / name
        if entry.is_dir() or entry.is_symlink():
            records.append(_record(entry, layer, **extra))
    return records


def _client_status(resolved: str | None, pool_real: Path | None) -> tuple[str, str]:
    if resolved is None:
        return "broken", "target does not resolve"
    target = Path(resolved)
    if pool_real is None:
        return "outside-pool", "no public pool on this machine"
    if _within(target, pool_real):
        rel = target.relative_to(pool_real).parts
        if not rel:
            return "points-to-pool-root", "link lands on the pool root, not a category body"
        if rel[0] in CATEGORIES:
            return "ok", f"category {rel[0]}"
        return "points-to-toplevel", f"pool top level entry {rel[0]!r} is not a category dir"
    return "outside-pool", "target lives outside the public pool (upstream or project)"


def scan_clients(pool_real: Path | None) -> list[dict]:
    clients: list[dict] = []
    for rel in CLIENTS:
        root = HOME / rel
        client = {
            "client": "~/" + rel,
            "path": str(root),
            "exists": root.is_dir(),
            "entries": [],
            "counts": {},
        }
        if not root.is_dir():
            clients.append(client)
            continue
        try:
            names = sorted(os.listdir(root))
        except OSError:
            names = []
        counts: dict[str, int] = {}
        for name in names:
            if name.startswith("."):
                continue
            entry_path = root / name
            link_target = None
            if entry_path.is_symlink():
                try:
                    link_target = os.readlink(entry_path)
                except OSError:
                    link_target = None
                resolved = _resolve(entry_path)
                status, note = _client_status(resolved, pool_real)
            else:
                resolved = _resolve(entry_path)
                status, note = "local", "real directory inside the client dir"
            counts[status] = counts.get(status, 0) + 1
            client["entries"].append(
                {
                    "client": "~/" + rel,
                    "name": name,
                    "path": str(entry_path),
                    "kind": "symlink" if entry_path.is_symlink() else "dir",
                    "link_target": link_target,
                    "resolved": resolved,
                    "status": status,
                    "note": note,
                }
            )
        client["counts"] = counts
        clients.append(client)
    return clients


def scan_all() -> dict:
    started = time.time()
    reg = registry()
    pool_real: Path | None = POOL.resolve() if POOL.is_dir() else None
    bot_roots: list[Path] = []
    try:
        bot_roots = sorted(p for p in BOTS_ROOT.glob("*/skills") if p.is_dir())
    except OSError:
        bot_roots = []
    project_roots = []
    for project in reg["projects"]:
        candidate = Path(project) / ".agents/skills"
        project_roots.append((project, candidate))

    anomalies: list[dict] = []

    def note(severity: str, scope: str, message: str) -> None:
        anomalies.append({"severity": severity, "scope": scope, "message": message})

    # --- layer 1: public pool categories ---------------------------------
    public: list[dict] = []
    for category in CATEGORIES:
        root = POOL / category
        if not root.is_dir():
            note("info", "public", f"分类目录缺失：{root}")
            continue
        for record in _scan_dir(root, "public", category=category):
            public.append(record)

    # --- pool top level (must stay empty except categories/AGENTS.md) -----
    toplevel: list[dict] = []
    if POOL.is_dir():
        try:
            children = sorted(os.listdir(POOL))
        except OSError:
            children = []
        for name in children:
            if name.startswith(".") or name in IGNORED_TOPLEVEL or name in CATEGORIES:
                continue
            child = POOL / name
            if not (child.is_symlink() or child.is_dir()):
                continue
            known = name in KNOWN_TOPLEVEL_EXCEPTIONS
            record = _record(
                child,
                "toplevel",
                category="toplevel",
                is_known_exception=known,
            )
            toplevel.append(record)
            if known:
                note(
                    "info",
                    "public",
                    f"已知例外：顶层软链 {name} -> {record['link_target']}"
                    "（ego lite 每次启动/升级重建；owner 2026-12-21 接受，不算违例）",
                )
            elif record["kind"] == "symlink":
                note("check", "public", f"顶层软链不允许：{name} -> {record['link_target']}")
            elif record["has_skill_md"]:
                note("check", "public", f"顶层 Skill 真身不允许：{child}")
            else:
                note("info", "public", f"顶层出现非分类目录：{child}")

    # --- layer 2: bot private --------------------------------------------
    bot: list[dict] = []
    for root in bot_roots:
        bot_name = root.parent.name
        records = _scan_dir(root, "bot", bot=bot_name)
        if not records:
            note("info", "bot", f"Bot {bot_name} 的 skills 目录为空：{root}")
        bot.extend(records)

    # --- layer 3: project ------------------------------------------------
    project: list[dict] = []
    for project_path, skills_dir in project_roots:
        project_name = Path(project_path).name
        if not skills_dir.is_dir():
            note("check", "project", f"登记项目缺少 .agents/skills：{skills_dir}")
            continue
        project.extend(_scan_dir(skills_dir, "project", project=project_name, project_root=str(Path(project_path).resolve())))
    if not reg["ok"]:
        note(
            "info",
            "project",
            f"未读到项目登记表（{reg['error']}），项目层按空处理；公共层与 Bot 层照常显示",
        )

    # --- clients ---------------------------------------------------------
    clients = scan_clients(pool_real)
    for client in clients:
        if not client["exists"]:
            note("info", "client", f"客户端目录不存在：{client['client']}")
            continue
        for entry in client["entries"]:
            if entry["status"] == "broken":
                note("check", "client", f"悬空投影：{entry['path']} -> {entry['link_target']}")
            elif entry["status"] == "points-to-pool-root":
                note("check", "client", f"投影指向池根：{entry['path']}")
            elif entry["status"] == "points-to-toplevel":
                note("check", "client", f"投影指向池顶层：{entry['path']} -> {entry['link_target']}")
            elif entry["status"] == "outside-pool":
                note("info", "client", f"投影指向池外：{entry['path']} -> {entry['link_target']}")

    # --- per-skill facts -------------------------------------------------
    everything = public + toplevel + bot + project
    pool_roots = [Path(r) for r in ([str(pool_real)] if pool_real else [])]
    scoped_roots = pool_roots + [Path(p).resolve() for p in bot_roots]
    scoped_roots += [c.resolve() for _, c in project_roots if c.is_dir()]

    names: dict[str, set[str]] = {}
    names_layers: dict[str, set[str]] = {}
    for record in everything:
        names.setdefault(record["name"], set()).add(record["real_path"] or record["path"])
        names_layers.setdefault(record["name"], set()).add(record["layer"])

    conflicts: set[str] = set()
    cross_project: list[str] = []
    for name, paths in names.items():
        if len(paths) <= 1:
            continue
        if names_layers[name] & {"public", "toplevel", "bot"}:
            conflicts.add(name)
        else:
            cross_project.append(name)

    client_entries = [e for c in clients for e in c["entries"]]

    for record in everything:
        real = record["real_path"]
        if record["kind"] == "symlink" and real:
            inside = any(_within(Path(real), root) for root in scoped_roots)
            record["upstream_external"] = not inside
        else:
            record["upstream_external"] = False
        record["is_known_exception"] = bool(record.get("is_known_exception"))
        record["duplicate_name"] = record["name"] in conflicts
        record["referenced_by"] = sorted(
            {
                f"{entry['client'].replace('~/', '').split('/')[0].lstrip('.')}/{entry['name']}"
                for entry in client_entries
                if real and entry["resolved"] == real
            }
        )
        declared = (record["frontmatter"] or {}).get("name")
        record["name_mismatch"] = bool(declared and declared != record["name"])
        if record["name_mismatch"]:
            severity = "check" if record["layer"] in ("public", "toplevel") else "info"
            note(severity, record["layer"], f"SKILL.md name 与目录名不一致：{record['path']} 声明 {declared!r}")
        if not record["has_skill_md"]:
            severity = "check" if record["layer"] in ("public", "toplevel") else "info"
            note(severity, record["layer"], f"缺少可读 SKILL.md：{record['path']}")

    for name in sorted(conflicts):
        note("check", "cross-layer", f"同名多实体：{name} -> {', '.join(sorted(names[name]))}")
    if cross_project:
        note(
            "info",
            "project",
            f"跨项目同名 Skill {len(cross_project)} 个（各项目各自保留副本，符合池规则 §7）："
            + "，".join(sorted(cross_project)[:6])
            + ("…" if len(cross_project) > 6 else ""),
        )

    for record in everything:
        flags = ["link" if record["kind"] == "symlink" else "body"]
        if record["upstream_external"]:
            flags.append("up")
        if record["is_known_exception"]:
            flags.append("exc")
        if record["duplicate_name"]:
            flags.append("dup")
        if not record["has_skill_md"]:
            flags.append("nosmd")
        record["flags"] = flags

    stats = {
        "public": len(public),
        "toplevel": len(toplevel),
        "bot": len(bot),
        "project": len(project),
        "bot_dirs": len(bot_roots),
        "projects": len(project_roots),
        "clients": len(clients),
        "client_entries": len(client_entries),
        "check": sum(1 for a in anomalies if a["severity"] == "check"),
        "info": sum(1 for a in anomalies if a["severity"] == "info"),
        "elapsed_ms": 0,
    }
    stats["elapsed_ms"] = int((time.time() - started) * 1000)

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pool_root": str(POOL),
        "layers": {"public": public, "toplevel": toplevel, "bot": bot, "project": project},
        "clients": clients,
        "anomalies": anomalies,
        "registry": {
            "path": str(REGISTRY),
            "ok": reg["ok"],
            "error": reg["error"],
            "projects": reg["projects"],
            "sources": reg["sources"],
        },
        "stats": stats,
    }


def inventory(force: bool = False) -> dict:
    now = time.time()
    with _LOCK:
        if not force and _CACHE["data"] is not None and now - _CACHE["at"] < CACHE_TTL:
            return _CACHE["data"]
    data = assets_scan.scan_all(
        home=market.HOME,
        pool=market.POOL,
        registry_path=market.REGISTRY,
        market_index_path=market.INDEX_FILE,
        market_cache_path=market.CACHE_DIR,
    )
    with _LOCK:
        _CACHE["at"] = time.time()
        _CACHE["data"] = data
    return data


def assets_api(query: dict) -> tuple[int, dict]:
    force = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    data = inventory(force=force)
    q = (query.get("q") or [""])[0]
    asset_type = (query.get("type") or ["all"])[0]
    layer = (query.get("layer") or ["all"])[0]
    agent = (query.get("agent") or ["all"])[0]
    status = (query.get("status") or ["all"])[0]
    source = (query.get("source") or ["all"])[0]
    transport = (query.get("transport") or ["all"])[0]
    filtered = assets_scan.filter_assets(
        data.get("assets") or [],
        query=q,
        asset_type=asset_type,
        layer=layer,
        agent=agent,
        status=status,
        source=source,
        transport=transport,
    )
    return 200, {
        "ok": True,
        "generated_at": data.get("generated_at"),
        "total": len(data.get("assets") or []),
        "shown": len(filtered),
        "items": filtered,
        "stats": data.get("stats") or {},
        "diagnostics": data.get("diagnostics") or {},
    }


def sources_api(query: dict) -> tuple[int, dict]:
    force = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    data = inventory(force=force)
    sources = data.get("sources") or []
    category = (query.get("category") or ["all"])[0]
    status = (query.get("status") or ["all"])[0]
    q = (query.get("q") or [""])[0].strip().lower()
    out = []
    for source in sources:
        if category != "all" and source.get("category") != category:
            continue
        if status != "all" and source.get("status") != status:
            continue
        if q:
            hay = " ".join(
                str(source.get(key) or "")
                for key in ("name", "provider", "address", "origin", "detail", "category")
            ).lower()
            if q not in hay:
                continue
        out.append(source)
    return 200, {
        "ok": True,
        "generated_at": data.get("generated_at"),
        "total": len(sources),
        "shown": len(out),
        "items": out,
        "providers": data.get("providers") or [],
        "adapters": data.get("adapters") or [],
        "warnings": data.get("warnings") or [],
        "diagnostics": data.get("diagnostics") or {},
    }


def _translation_config() -> dict:
    """Read only provider metadata; never reads tokens or skill content."""
    path = HOME / TRANSLATION_CONFIG_REL
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    provider = str(raw.get("provider") or "macos_translation").strip()[:80]
    target = str(raw.get("target_language") or "zh-Hans").strip()[:40]
    enabled = bool(raw.get("enabled", False))
    return {"provider": provider, "target_language": target, "enabled": enabled, "config_path": str(path)}


def translation_status_api() -> tuple[int, dict]:
    config = _translation_config()
    return 200, {
        "ok": True,
        "provider": config["provider"],
        "target_language": config["target_language"],
        "configured": config["enabled"],
        "available": False,
        "status": "unavailable",
        "error_code": "translation_language_pack_not_installed",
        "message": "macOS Translation.framework 在当前 Python/WKWebView 服务中未检测到已安装语言包；未发送原文，也未伪造译文。",
        "read_only": True,
        "cache": {"enabled": True, "key": "asset-id/source-language/target-language/content-hash", "entries": 0},
    }


def translation_api(query: dict) -> tuple[int, dict]:
    """Return an explicit provider failure without putting source text in URLs/logs."""
    status, payload = translation_status_api()
    payload["requested"] = bool((query.get("asset") or [""])[0])
    return status, payload


def _provider_context():
    return assets_scan.ScanContext(
        HOME,
        POOL,
        REGISTRY,
        market.INDEX_FILE,
        market.CACHE_DIR,
    )


def _provider_instances() -> list:
    return [
        assets_scan.PascalLocalProvider(),
        assets_scan.BuiltinMarketProvider(assets_scan.PROVIDER_SKILLS_SH, "skills.sh", "https://www.skills.sh/"),
        assets_scan.BuiltinMarketProvider(assets_scan.PROVIDER_ANTHROPICS, "anthropics/skills", "https://github.com/anthropics/skills"),
        assets_scan.HarnessKitMarketplaceProvider(),
    ]


def providers_api(query: dict) -> tuple[int, dict]:
    """List normalized providers with capabilities, sources, and config notes."""
    force = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    data = inventory(force=force)
    providers = []
    by_id = {p["id"]: p for p in (data.get("providers") or [])}
    for instance in _provider_instances():
        desc = instance.describe()
        desc["capabilities"] = instance.capabilities()
        desc["sources"] = [
            s.to_dict() if hasattr(s, "to_dict") else dict(s)
            for s in (data.get("sources") or [])
            if (s.get("provider") if isinstance(s, dict) else getattr(s, "provider", None)) == instance.provider_id
        ]
        providers.append(desc)
    # Keep any provider described by the scanner that is not in this list.
    known = {p["id"] for p in providers}
    for provider_id, desc in by_id.items():
        if provider_id not in known:
            providers.append(desc)
    return 200, {
        "ok": True,
        "generated_at": data.get("generated_at"),
        "providers": providers,
        "warnings": data.get("warnings") or [],
        "diagnostics": data.get("diagnostics") or {},
        "read_only": True,
    }


def _provider_by_id(provider_id: str):
    for provider in _provider_instances():
        if provider.provider_id == provider_id:
            return provider
    return None


def provider_browse_api(query: dict) -> tuple[int, dict]:
    provider_id = (query.get("provider") or query.get("source") or [""])[0]
    provider = _provider_by_id(provider_id)
    if provider is None:
        return 404, {"ok": False, "error": f"未知 provider：{provider_id!r}", "error_code": "unknown_provider"}
    view = (query.get("view") or [None])[0]
    refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    limit = query.get("limit", ["200"])[0]
    result = provider.browse(_provider_context(), view=view, refresh=refresh, limit=limit)
    if result.get("ok") or result.get("error_code") in ("unsupported", "unverified"):
        return 200, result
    return 502, result


def provider_search_api(query: dict) -> tuple[int, dict]:
    provider_id = (query.get("provider") or query.get("source") or [""])[0]
    provider = _provider_by_id(provider_id)
    if provider is None:
        return 404, {"ok": False, "error": f"未知 provider：{provider_id!r}", "error_code": "unknown_provider"}
    q = (query.get("q") or [""])[0]
    view = (query.get("view") or [None])[0]
    refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    limit = query.get("limit", ["200"])[0]
    result = provider.search(_provider_context(), q, view=view, refresh=refresh, limit=limit)
    if result.get("ok") or result.get("error_code") in ("unsupported", "unverified"):
        return 200, result
    return 502, result


def provider_detail_api(query: dict) -> tuple[int, dict]:
    provider_id = (query.get("provider") or query.get("source") or [""])[0]
    provider = _provider_by_id(provider_id)
    if provider is None:
        return 404, {"ok": False, "error": f"未知 provider：{provider_id!r}", "error_code": "unknown_provider"}
    skill_id = (query.get("skill_id") or query.get("name") or [""])[0]
    repo = (query.get("repo") or [None])[0]
    refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    result = provider.detail(_provider_context(), skill_id=skill_id, repo=repo, refresh=refresh)
    if result.get("ok"):
        return 200, result
    status = result.get("status") if isinstance(result.get("status"), int) else 502
    return status, result


def provider_updates_api(query: dict) -> tuple[int, dict]:
    provider_id = (query.get("provider") or query.get("source") or ["all"])[0]
    refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    keys = query.get("keys") or None
    if keys:
        keys = [item for item in keys if item]
    if provider_id in ("all", ""):
        providers = _provider_instances()
    else:
        provider = _provider_by_id(provider_id)
        if provider is None:
            return 404, {"ok": False, "error": f"未知 provider：{provider_id!r}", "error_code": "unknown_provider"}
        providers = [provider]
    items: list[dict] = []
    per_provider: list[dict] = []
    for provider in providers:
        if not provider.supports("update_check"):
            per_provider.append({"provider": provider.provider_id, "supported": False, "items": 0})
            continue
        result = provider.update_check(_provider_context(), refresh=refresh, keys=keys)
        entries = result.get("items") or []
        for entry in entries:
            entry = dict(entry)
            entry["provider"] = provider.provider_id
            items.append(entry)
        per_provider.append(
            {
                "provider": provider.provider_id,
                "supported": True,
                "ok": bool(result.get("ok")),
                "items": len(entries),
                "summary": result.get("summary") or {},
                "error": result.get("error"),
                "network_used": result.get("network_used"),
            }
        )
    return 200, {
        "ok": True,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "providers": per_provider,
        "items": items,
        "summary": assets_scan.update_candidate_summary(items),
        "read_only": True,
        "auto_apply": False,
    }


def ops_capabilities_api() -> tuple[int, dict]:
    return 200, ops.capability_matrix()


def ops_records_api(query: dict) -> tuple[int, dict]:
    limit = query.get("limit", ["50"])[0]
    return 200, ops.list_records(limit)


def ops_meta_api() -> tuple[int, dict]:
    reg = registry()
    bots = []
    try:
        bots = sorted(
            p.name
            for p in BOTS_ROOT.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name != "group-ai"
        )
    except OSError:
        bots = []
    return 200, {
        "ok": True,
        "capabilities": ops.capability_matrix(),
        "categories": list(CATEGORIES),
        "bots": bots,
        "projects": reg.get("projects") or [],
        "write_token_present": True,
        "read_only": True,
    }


def version_api() -> tuple[int, dict]:
    info = skill_version.version_info()
    return 200, {
        "ok": True,
        "name": "skillManage",
        "version": info["version"],
        "build": int(info["build"]),
        "server": info["server_version"],
        "read_only": True,
    }


def health_api() -> tuple[int, dict]:
    info = skill_version.version_info()
    return 200, {
        "ok": True,
        "status": "ok",
        "version": info["version"],
        "build": int(info["build"]),
        "server": info["server_version"],
        "read_only": True,
    }


# --------------------------------------------------------------------------
# endpoints
# --------------------------------------------------------------------------
def read_skill(path_arg: str, lines: int) -> tuple[int, dict]:
    """Read SKILL.md inside the whitelisted skill roots only."""
    if not path_arg or not path_arg.startswith("/"):
        return 400, {"error": "path must be an absolute path"}
    requested = Path(path_arg)
    real = _resolve(requested)
    if real is None:
        return 404, {"error": "path does not resolve", "path": path_arg}
    resolved = Path(real)
    roots = layer_roots()
    allowed = [root for root in roots if _within(resolved, root)]
    if not allowed:
        return 400, {
            "error": "path is outside the read-only whitelist",
            "path": path_arg,
            "resolved": real,
            "allowed_roots": [str(r) for r in roots],
        }
    if resolved.is_dir():
        entry = resolved / "SKILL.md"
        if not entry.is_file():
            return 404, {"error": "no SKILL.md in directory", "path": str(resolved)}
        resolved_entry = Path(_resolve(entry) or str(entry))
    elif resolved.is_file():
        if resolved.name != "SKILL.md":
            return 400, {"error": "only SKILL.md may be read", "path": str(resolved)}
        resolved_entry = resolved
    else:
        return 404, {"error": "not a regular file or directory", "path": str(resolved)}
    if not _within(resolved_entry, allowed[0]):
        return 400, {"error": "resolved file escapes the whitelisted root", "path": str(resolved_entry)}
    text = _read_text(resolved_entry)
    if text is None:
        return 500, {"error": "cannot read file", "path": str(resolved_entry)}
    all_lines = text.splitlines()
    frontmatter, raw = parse_frontmatter(text)
    return 200, {
        "path": path_arg,
        "real_path": str(resolved_entry),
        "root": str(allowed[0]),
        "total_lines": len(all_lines),
        "returned_lines": min(lines, len(all_lines)),
        "frontmatter": frontmatter,
        "frontmatter_raw": raw,
        "content": "\n".join(all_lines[:lines]),
    }


def run_audit() -> tuple[int, dict]:
    if not AUDIT_SCRIPT.is_file():
        return 500, {"error": f"audit script not found: {AUDIT_SCRIPT}", "exit_code": None}
    started = time.time()
    try:
        proc = subprocess.run(
            ["/bin/bash", str(AUDIT_SCRIPT)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=AUDIT_TIMEOUT,
            cwd="/tmp",
        )
    except subprocess.TimeoutExpired:
        return 504, {
            "error": f"audit timed out after {AUDIT_TIMEOUT}s",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }
    except OSError as exc:
        return 500, {"error": f"cannot run audit: {exc}", "exit_code": None, "stdout": "", "stderr": ""}
    return 200, {
        "script": str(AUDIT_SCRIPT),
        "exit_code": proc.returncode,
        "ok": proc.returncode == 0,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "duration_ms": int((time.time() - started) * 1000),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# --------------------------------------------------------------------------
# market helpers
# --------------------------------------------------------------------------
def _installed_by_name() -> dict:
    data = inventory()
    out: dict = {}
    for layer in ("public", "bot", "project"):
        for record in data["layers"].get(layer, []) or []:
            out.setdefault(record["name"], []).append(
                {
                    "layer": layer,
                    "path": record["path"],
                    "real_path": record["real_path"],
                    "category": record.get("category"),
                    "bot": record.get("bot"),
                    "project": record.get("project"),
                    "kind": record.get("kind"),
                    "has_skill_md": record.get("has_skill_md"),
                }
            )
    # merge market index entries (covers manual project roots not in the registry)
    try:
        seen_paths = {hit["path"] for hits in out.values() for hit in hits}
        for entry in market.load_index()["skills"].values():
            path = entry.get("path")
            name = entry.get("name")
            if not path or not name or path in seen_paths:
                continue
            real = Path(path)
            if not real.is_dir() or real.is_symlink():
                continue
            out.setdefault(name, []).append(
                {
                    "layer": entry.get("layer"),
                    "path": path,
                    "real_path": str(real.resolve()),
                    "category": entry.get("category"),
                    "bot": entry.get("bot"),
                    "project": entry.get("project"),
                    "kind": "dir",
                    "has_skill_md": (real / "SKILL.md").is_file(),
                }
            )
            seen_paths.add(path)
    except Exception:
        pass
    return out


def market_listing(source: str, view: str, refresh: bool, q: str, limit: int) -> tuple[int, dict]:
    result = market.list_market(source, view=view or None, refresh=refresh)
    installed = _installed_by_name()
    needle = (q or "").strip().lower()
    items = []
    for item in result.get("items", []):
        if needle:
            hay = " ".join(
                str(item.get(key) or "")
                for key in ("name", "skill_id", "repo", "source", "description", "path")
            ).lower()
            if needle not in hay:
                continue
        entry = dict(item)
        hits = installed.get(item.get("name"), [])
        entry["installed"] = hits
        entry["is_installed"] = bool(hits)
        items.append(entry)
    total = len(items)
    try:
        limit = max(1, min(int(limit), 600))
    except (TypeError, ValueError):
        limit = 200
    payload = {
        "ok": True,
        "provider": result.get("provider", source),
        "view": result.get("view", view),
        "mode": result.get("mode"),
        "endpoint": result.get("endpoint"),
        "fetched_at": result.get("fetched_at"),
        "cached": result.get("cached", False),
        "warning": result.get("warning"),
        "api_note": result.get("api_note"),
        "commit": result.get("commit"),
        "repo": result.get("repo"),
        "stars": result.get("stars"),
        "repo_description": result.get("repo_description"),
        "total": total,
        "shown": min(total, limit),
        "limit": limit,
        "items": items[:limit],
    }
    return 200, payload


def market_detail(query: dict) -> tuple[int, dict]:
    source = (query.get("source") or query.get("provider") or [""])[0]
    name = (query.get("name") or query.get("skill_id") or [""])[0]
    repo = (query.get("repo") or [""])[0]
    refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
    if source not in ("skills.sh", "anthropics"):
        return 400, {"ok": False, "error": "source 必须是 skills.sh 或 anthropics"}
    try:
        name = market._valid_name(name)
    except market.MarketError as exc:
        return exc.status, exc.as_dict()
    installed = _installed_by_name().get(name, [])
    for hit in installed:
        real = hit.get("real_path")
        if not real:
            continue
        entry = Path(real) / "SKILL.md"
        if not entry.is_file():
            continue
        text = _read_text(entry)
        if text is None:
            continue
        frontmatter, raw = parse_frontmatter(text)
        return 200, {
            "ok": True,
            "local": True,
            "name": name,
            "source": source,
            "repo": repo or ("anthropics/skills" if source == "anthropics" else ""),
            "skill_id": name,
            "path": str(entry),
            "installed": installed,
            "frontmatter": frontmatter,
            "frontmatter_raw": raw,
            "content": text,
            "note": "从本机已安装副本读取 SKILL.md",
        }
    payload = {"provider": source, "skill_id": name, "name": name, "repo": repo}
    try:
        data = market.fetch_remote_skill_md(payload, refresh=refresh)
    except market.MarketError as exc:
        return exc.status, exc.as_dict()
    data["source"] = source
    data["installed"] = installed
    data["local"] = False
    return 200, data


def market_updates(force: bool) -> tuple[int, dict]:
    payload = market.check_updates(force=force)
    entries = market.load_index()["skills"]
    data = inventory(force=False)
    indexed_paths = set(entries.keys())
    seen = set()
    for layer in ("public", "bot", "project"):
        for record in data["layers"].get(layer, []) or []:
            path = record["path"]
            if path in seen or path in indexed_paths:
                continue
            seen.add(path)
            payload["items"].append(
                {
                    "key": path,
                    "name": record["name"],
                    "path": path,
                    "layer": record["layer"],
                    "category": record.get("category"),
                    "bot": record.get("bot"),
                    "project": record.get("project"),
                    "kind": record.get("kind"),
                    "source": {},
                    "installed_commit": None,
                    "latest_commit": None,
                    "status": "unknown_source",
                    "local_modified": False,
                    "error": None,
                    "note": "本机已安装但无市场来源记录" if record.get("kind") != "symlink" else "软链条目，来源由上游管理",
                    "uninstallable": record.get("kind") != "symlink" and record.get("has_skill_md", False),
                }
            )
    summary = {"update_available": 0, "up_to_date": 0, "unknown_source": 0, "error": 0, "local_modified": 0, "missing": 0}
    for item in payload["items"]:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
        if item.get("local_modified"):
            summary["local_modified"] += 1
        item.setdefault("uninstallable", status != "missing")
    payload["summary"] = summary
    payload["total"] = len(payload["items"])
    return 200, payload


def market_status_payload() -> dict:
    bots = []
    try:
        bots = sorted(
            p.name
            for p in BOTS_ROOT.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name != "group-ai"
        )
    except OSError:
        bots = []
    reg = registry()
    status = market.market_status()
    status.update(
        {
            "ok": True,
            "bots": bots,
            "projects": reg["projects"],
            "registry_ok": reg["ok"],
            "registry_error": reg["error"],
            "views": list(market.SKILLS_SH_VIEWS.keys()),
            "static": False,
        }
    )
    return status


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = SERVER_VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def version_string(self):
        return SERVER_VERSION

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def log_message(self, fmt, *args):  # keep stdout/stderr tidy
        message = fmt % args
        message = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1[redacted]@", message)
        message = re.sub(r"([?&](?:token|access_token|api_key|key|secret|password)=)[^&\s]+", r"\1[redacted]", message, flags=re.IGNORECASE)
        sys.stderr.write("%s - %s\n" % (self.address_string(), message))

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None, head_only: bool = False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, code: int, payload: dict, head_only: bool = False):
        body = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", head_only=head_only)

    def _method_not_allowed(self):
        body = json.dumps(
            {"error": "method not allowed: GET/HEAD for reads, POST for token-protected market writes"},
            ensure_ascii=False,
        ).encode()
        self._send(405, body, "application/json; charset=utf-8", {"Allow": "GET, HEAD, POST"})

    def do_GET(self):
        self._dispatch(False)

    def do_HEAD(self):
        self._dispatch(True)

    def do_POST(self):
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        try:
            if route not in (
                "/api/market/plan",
                "/api/market/install",
                "/api/market/update",
                "/api/market/uninstall",
                "/api/ops/plan",
                "/api/ops/execute",
            ):
                self.close_connection = True
                self._json(404, {"ok": False, "error": "not found", "path": route})
                return
            auth_error = self._check_write_auth()
            if auth_error is not None:
                self.close_connection = True
                self._json(auth_error[0], auth_error[1])
                return
            try:
                body = self._read_json_body()
            except market.MarketError as exc:
                self.close_connection = True
                self._json(exc.status, exc.as_dict())
                return
            try:
                if route == "/api/market/plan":
                    action = body.get("action")
                    if action == "install":
                        payload = market.plan_install(body)
                    elif action == "uninstall":
                        payload = market.plan_uninstall(body)
                    elif action == "update":
                        payload = market.plan_update(body)
                    else:
                        raise market.ValidationError("action 必须是 install / update / uninstall")
                elif route == "/api/market/install":
                    payload = market.execute_install(body)
                    invalidate_inventory()
                elif route == "/api/market/update":
                    payload = market.execute_update(body)
                    invalidate_inventory()
                elif route == "/api/ops/plan":
                    payload = ops.plan_operation(body)
                elif route == "/api/ops/execute":
                    payload = ops.execute_operation(body)
                    invalidate_inventory()
                else:
                    payload = market.execute_uninstall(body)
                    invalidate_inventory()
                self._json(200, payload)
            except market.MarketError as exc:
                if route in ("/api/market/install", "/api/market/update", "/api/market/uninstall", "/api/ops/execute"):
                    invalidate_inventory()
                self._json(exc.status, exc.as_dict())
            except Exception as exc:
                self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}", "code": "internal_error"})
        except Exception as exc:
            try:
                self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass

    def _allowed_hosts(self) -> set:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts |= {"127.0.0.1", "localhost"}
        return hosts

    def _check_write_auth(self):
        hosts = self._allowed_hosts()
        host_header = (self.headers.get("Host") or "").strip().lower()
        if host_header not in hosts:
            return 403, {"ok": False, "error": "Host 头不是本机回环地址，拒绝写请求", "code": "bad_host"}
        token = self.headers.get(WRITE_TOKEN_HEADER) or ""
        if not token:
            return 403, {"ok": False, "error": "缺少写操作 token（X-SkillManage-Token）", "code": "missing_token"}
        if not hmac.compare_digest(token, self.server.token):
            return 403, {"ok": False, "error": "写操作 token 无效", "code": "invalid_token"}
        origin = self.headers.get("Origin")
        if origin:
            o = urlparse(origin)
            if o.scheme != "http" or o.netloc.lower() not in hosts:
                return 403, {"ok": False, "error": "Origin 不是同源页面，拒绝写请求", "code": "bad_origin"}
        referer = self.headers.get("Referer")
        if referer:
            r = urlparse(referer)
            if r.scheme != "http" or r.netloc.lower() not in hosts:
                return 403, {"ok": False, "error": "Referer 不是同源页面，拒绝写请求", "code": "bad_referer"}
        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch and sec_fetch not in ("same-origin", "none"):
            return 403, {"ok": False, "error": "跨站写请求被拒绝", "code": "cross_site"}
        return None

    def _read_json_body(self) -> dict:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise market.ValidationError(f"Content-Length 非法：{raw_len!r}") from exc
        if length <= 0:
            raise market.ValidationError("POST 请求体为空（需要 JSON）")
        if length > market.MAX_POST_BYTES:
            err = market.ValidationError(f"POST 请求体超过 {market.MAX_POST_BYTES} bytes")
            err.status = 413
            raise err
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            err = market.ValidationError("Content-Type 必须是 application/json")
            err.status = 415
            raise err
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise market.ValidationError(f"JSON 解析失败：{exc}") from exc
        if not isinstance(data, dict):
            raise market.ValidationError("请求体必须是 JSON 对象")
        return data

    def _dispatch(self, head_only: bool):
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if route in ("/", "/index.html"):
                page = render_page(self.server.token)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8", head_only=head_only)
            elif route == "/api/inventory":
                force = query.get("refresh", ["0"])[0] not in ("0", "", "false")
                self._json(200, inventory(force=force), head_only=head_only)
            elif route == "/api/assets":
                code, payload = assets_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/sources":
                code, payload = sources_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/translation/status":
                code, payload = translation_status_api()
                self._json(code, payload, head_only=head_only)
            elif route == "/api/translation":
                code, payload = translation_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/providers":
                code, payload = providers_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/provider/browse":
                code, payload = provider_browse_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/provider/search":
                code, payload = provider_search_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/provider/detail":
                code, payload = provider_detail_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/provider/updates":
                code, payload = provider_updates_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/ops/capabilities":
                code, payload = ops_capabilities_api()
                self._json(code, payload, head_only=head_only)
            elif route == "/api/ops/records":
                code, payload = ops_records_api(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/ops/meta":
                code, payload = ops_meta_api()
                self._json(code, payload, head_only=head_only)
            elif route == "/api/skill":
                try:
                    limit = int(query.get("lines", ["120"])[0])
                except ValueError:
                    limit = 120
                limit = max(1, min(limit, 2000))
                code, payload = read_skill(query.get("path", [""])[0], limit)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/audit":
                code, payload = run_audit()
                self._json(code, payload, head_only=head_only)
            elif route == "/api/market":
                source = (query.get("source") or ["skills.sh"])[0]
                view = (query.get("view") or ["all-time"])[0]
                refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
                q = (query.get("q") or [""])[0]
                limit = query.get("limit", ["200"])[0]
                try:
                    code, payload = market_listing(source, view, refresh, q, limit)
                except market.MarketError as exc:
                    code, payload = exc.status, exc.as_dict()
                self._json(code, payload, head_only=head_only)
            elif route == "/api/market/detail":
                code, payload = market_detail(query)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/market/updates":
                refresh = (query.get("refresh") or ["0"])[0] not in ("0", "", "false")
                code, payload = market_updates(force=refresh)
                self._json(code, payload, head_only=head_only)
            elif route == "/api/market/status":
                self._json(200, market_status_payload(), head_only=head_only)
            elif route == "/api/version":
                code, payload = version_api()
                self._json(code, payload, head_only=head_only)
            elif route == "/api/health":
                code, payload = health_api()
                self._json(code, payload, head_only=head_only)
            else:
                self._json(404, {"error": "not found", "path": route}, head_only=head_only)
        except Exception as exc:  # never take the server down
            try:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"}, head_only=head_only)
            except Exception:
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, token: str):
        self.token = token
        super().__init__(server_address, handler_class)


# --------------------------------------------------------------------------
# page
# --------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Skill 管理与市场</title>
<link rel="icon" href="data:,">
<script>
(function(){try{var m=localStorage.getItem('skill-browser-theme');if(m==='light'||m==='dark')document.documentElement.dataset.theme=m;}catch(e){}})();
</script>
<script>window.__SM_TOKEN__ = "__SM_TOKEN__";</script>
<style>
:root{
  color-scheme:dark;
  --bg:#14171c;--panel:#1b1f26;--line:#2b313b;--fg:#e6e9ee;--dim:#98a2b3;--acc:#5aa9e6;--ok:#3fb950;--warn:#d29922;--bad:#f85149;
  --field-bg:#0f1216;--btn-bg:#232a33;--nav-bg:#171b21;--hover-bg:#222833;--row-hover:#1e242c;--row-line:#21262e;--sel-bg:#243040;--sel-fg:#fff;--tab-on-fg:#fff;--anom-bg:#1a1f26;
  --badge-body-fg:#7ee787;--badge-body-line:#2b5a33;
  --badge-link-fg:#79c0ff;--badge-link-line:#264b6b;
  --badge-up-fg:#d29922;--badge-up-line:#5c4615;
  --badge-exc-fg:#c297ff;--badge-exc-line:#4b3a6b;
  --badge-dup-fg:#ffa657;--badge-dup-line:#6b3d16;
  --badge-nosmd-fg:#f85149;--badge-nosmd-line:#6b2622;
  --pill-ok-line:#2b5a33;--pill-bad-line:#6b2622;--pill-warn-line:#5c4615;
}
@media (prefers-color-scheme: light){
  :root:not([data-theme="dark"]){
    color-scheme:light;
    --bg:#f6f7f9;--panel:#ffffff;--line:#d5dae1;--fg:#1f2328;--dim:#5c6673;--acc:#0969da;--ok:#1a7f37;--warn:#9a6700;--bad:#cf222e;
    --field-bg:#ffffff;--btn-bg:#f3f4f6;--nav-bg:#fbfbfc;--hover-bg:#eef1f5;--row-hover:#f1f4f8;--row-line:#e6e9ee;--sel-bg:#dbeafe;--sel-fg:#0b3d91;--tab-on-fg:#0969da;--anom-bg:#f1f4f8;
    --badge-body-fg:#1a7f37;--badge-body-line:#94d3a2;
    --badge-link-fg:#0969da;--badge-link-line:#9ac7f5;
    --badge-up-fg:#9a6700;--badge-up-line:#e0c060;
    --badge-exc-fg:#6639ba;--badge-exc-line:#c9b3ec;
    --badge-dup-fg:#bc4c00;--badge-dup-line:#f0b37e;
    --badge-nosmd-fg:#cf222e;--badge-nosmd-line:#f0a8a8;
    --pill-ok-line:#94d3a2;--pill-bad-line:#f0a8a8;--pill-warn-line:#e0c060;
  }
}
:root[data-theme="light"]{
  color-scheme:light;
  --bg:#f6f7f9;--panel:#ffffff;--line:#d5dae1;--fg:#1f2328;--dim:#5c6673;--acc:#0969da;--ok:#1a7f37;--warn:#9a6700;--bad:#cf222e;
  --field-bg:#ffffff;--btn-bg:#f3f4f6;--nav-bg:#fbfbfc;--hover-bg:#eef1f5;--row-hover:#f1f4f8;--row-line:#e6e9ee;--sel-bg:#dbeafe;--sel-fg:#0b3d91;--tab-on-fg:#0969da;--anom-bg:#f1f4f8;
  --badge-body-fg:#1a7f37;--badge-body-line:#94d3a2;
  --badge-link-fg:#0969da;--badge-link-line:#9ac7f5;
  --badge-up-fg:#9a6700;--badge-up-line:#e0c060;
  --badge-exc-fg:#6639ba;--badge-exc-line:#c9b3ec;
  --badge-dup-fg:#bc4c00;--badge-dup-line:#f0b37e;
  --badge-nosmd-fg:#cf222e;--badge-nosmd-line:#f0a8a8;
  --pill-ok-line:#94d3a2;--pill-bad-line:#f0a8a8;--pill-warn-line:#e0c060;
}
:root[data-theme="dark"]{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro SC","PingFang SC",sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;flex-wrap:wrap;gap:10px;align-items:center;padding:10px 14px;background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
h1{font-size:15px;margin:0 12px 0 0;font-weight:600}
input[type=search]{background:var(--field-bg);border:1px solid var(--line);color:var(--fg);padding:6px 10px;border-radius:6px;min-width:320px}
button{background:var(--btn-bg);color:var(--fg);border:1px solid var(--line);padding:6px 12px;border-radius:6px;cursor:pointer}
button:hover{border-color:var(--acc)}
button.tab{border-radius:0;border:0;border-bottom:2px solid transparent;background:transparent}
button.tab.on{border-bottom-color:var(--acc);color:var(--tab-on-fg)}
.meta{color:var(--dim);font-size:12px}
main{display:grid;grid-template-columns:var(--nav-width,230px) 6px minmax(0,1fr) 6px var(--detail-width,430px);height:calc(100vh - 56px);min-width:0}
nav,section,aside{overflow:auto;padding:10px 12px;min-width:0;min-height:0}
nav{background:var(--nav-bg)}
aside{background:var(--nav-bg)}
.splitter{position:relative;cursor:col-resize;touch-action:none;user-select:none;background:transparent;z-index:2;min-width:6px}
.splitter::before{content:"";position:absolute;top:0;bottom:0;left:50%;width:1px;transform:translateX(-50%);background:var(--line);transition:background .12s,width .12s}
.splitter:hover,.splitter.dragging{background:var(--hover-bg)}
.splitter:hover::before,.splitter.dragging::before,.splitter:focus-visible::before{width:3px;background:var(--acc)}
.splitter:focus-visible{outline:none}
body.resizing,body.resizing *{cursor:col-resize!important;user-select:none!important}
nav h2{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--dim);margin:14px 0 6px}
nav a{display:flex;justify-content:space-between;gap:8px;padding:5px 8px;border-radius:6px;color:var(--fg);text-decoration:none;cursor:pointer;font-size:13px}
nav a:hover{background:var(--hover-bg)}
nav a.on{background:var(--sel-bg);color:var(--sel-fg)}
nav a span.n{color:var(--dim);font-size:12px}
.row{display:grid;grid-template-columns:minmax(120px,1.1fr) 150px minmax(90px,1fr) 150px;gap:8px;align-items:center;padding:6px 8px;border-bottom:1px solid var(--row-line);cursor:pointer;border-radius:4px;font-size:13px}
.row:hover{background:var(--row-hover)}
.row.on{background:var(--sel-bg);color:var(--sel-fg)}
.row:focus{outline:2px solid var(--acc);outline-offset:-2px}
.row .nm{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .pth,.row .tg{color:var(--dim);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;direction:rtl;text-align:left}
.badge{display:inline-block;font-size:11px;padding:1px 6px;border-radius:999px;border:1px solid var(--line);margin:0 4px 2px 0;color:var(--dim)}
.badge.body{color:var(--badge-body-fg);border-color:var(--badge-body-line)}
.badge.link{color:var(--badge-link-fg);border-color:var(--badge-link-line)}
.badge.up{color:var(--badge-up-fg);border-color:var(--badge-up-line)}
.badge.exc{color:var(--badge-exc-fg);border-color:var(--badge-exc-line)}
.badge.dup{color:var(--badge-dup-fg);border-color:var(--badge-dup-line)}
.badge.nosmd{color:var(--badge-nosmd-fg);border-color:var(--badge-nosmd-line)}
aside h3{margin:4px 0 6px;font-size:15px}
dl{display:grid;grid-template-columns:88px 1fr;gap:4px 8px;margin:8px 0;font-size:13px}
dt{color:var(--dim)}
dd{margin:0;word-break:break-all}
pre{background:var(--field-bg);border:1px solid var(--line);border-radius:6px;padding:10px;overflow:auto;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;word-break:break-word;max-height:46vh}
pre.wide{max-height:none}
.anom{font-size:13px;padding:6px 8px;border-left:3px solid var(--line);margin-bottom:6px;background:var(--anom-bg);border-radius:4px}
.anom.check{border-left-color:var(--bad)}
.anom.info{border-left-color:var(--warn)}
.anom .sc{color:var(--dim);font-size:11px;margin-right:6px}
.empty{color:var(--dim);padding:12px 4px}
.stats{color:var(--dim);font-size:12px;margin:4px 0 10px}
.stats b{color:var(--fg)}
.pill{font-size:11px;padding:1px 7px;border-radius:999px;border:1px solid var(--line);color:var(--dim)}
.pill.ok{color:var(--ok);border-color:var(--pill-ok-line)}
.pill.bad{color:var(--bad);border-color:var(--pill-bad-line)}
.pill.warn{color:var(--warn);border-color:var(--pill-warn-line)}
.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.toolbar select,header select{background:var(--field-bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 6px}
.hide{display:none!important}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
button.danger{color:var(--bad);border-color:var(--pill-bad-line)}
button:disabled{opacity:.5;cursor:not-allowed}
.row.mk{grid-template-columns:minmax(120px,1.15fr) 108px 78px minmax(100px,1.4fr) 88px!important}
.row.asset{grid-template-columns:var(--asset-cols,180px 84px 96px 160px 130px 170px)!important;width:var(--asset-table-width,876px);min-width:100%}
.row.asset>div{min-width:0;overflow:hidden;white-space:nowrap;line-height:1.35}
.row.asset .asset-layer,.row.asset .asset-agent,.row.asset .asset-source{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row.asset .asset-health{display:flex;flex-direction:column;gap:2px}
.row.asset .asset-health .pill{align-self:flex-start;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row.asset .asset-health .meta{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#list.asset-mode{display:flex;flex-direction:column;overflow:hidden}
#list.asset-mode #listbar,#list.asset-mode #assetFilters,#list.asset-mode #assetHeadWrap{flex:0 0 auto}
#list.asset-mode #rows{flex:1 1 auto;min-height:0;overflow:auto;padding-right:2px}
.asset-head-wrap{overflow:hidden;position:relative;border-bottom:1px solid var(--line);background:var(--panel)}
.asset-head{display:grid;grid-template-columns:var(--asset-cols,180px 84px 96px 160px 130px 170px);gap:8px;align-items:center;padding:6px 8px;background:var(--panel);font-size:12px;font-weight:600;color:var(--dim);user-select:none;flex:0 0 auto;width:var(--asset-table-width,876px);min-width:100%;will-change:transform}
.asset-hcell{position:relative;min-width:0;white-space:nowrap;user-select:none}
.asset-hlabel{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding-right:6px}
.col-resizer{position:absolute;top:-6px;bottom:-6px;right:-4px;width:12px;cursor:col-resize;touch-action:none;z-index:3}
.col-resizer::after{content:"";position:absolute;top:0;bottom:0;left:5px;width:2px;background:transparent;border-radius:1px;transition:background .12s}
.asset-hcell:hover .col-resizer::after,.col-resizer:hover::after,.col-resizer.dragging::after,.col-resizer:focus-visible::after{background:var(--acc)}
.col-resizer:focus-visible{outline:none}
.row.asset .body-col-resizer{position:absolute;top:0;right:0;width:10px;height:100%;cursor:col-resize;z-index:4;touch-action:none}
.row.asset .body-col-resizer::after{content:"";position:absolute;top:0;bottom:0;left:4px;width:2px;background:transparent;transition:background .12s}
.row.asset:hover .body-col-resizer:hover::after,.row.asset .body-col-resizer.dragging::after{background:var(--acc)}
.row.source{grid-template-columns:minmax(130px,1fr) 74px 84px minmax(140px,1.6fr) 70px!important}
.badge.type{color:var(--badge-link-fg);border-color:var(--badge-link-line)}
.badge.err{color:var(--badge-nosmd-fg);border-color:var(--badge-nosmd-line)}
.badge.warn{color:var(--badge-up-fg);border-color:var(--badge-up-line)}
.badge.broken{color:var(--badge-nosmd-fg);border-color:var(--badge-nosmd-line)}
.badge.mismatch{color:var(--badge-up-fg);border-color:var(--badge-up-line)}
.filter-row{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:6px}
.filter-row select,.filter-row input{background:var(--field-bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 6px;font-size:12px}
.mk-form{border:1px solid var(--line);border-radius:8px;padding:10px;margin:10px 0;background:var(--panel)}
.mk-field{display:grid;grid-template-columns:92px 1fr;gap:6px 8px;align-items:center;margin:6px 0}
.mk-field label{color:var(--dim);font-size:12px}
.mk-field input[type=text],.mk-field select{background:var(--field-bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:5px 8px;width:100%}
.mk-field input[type=checkbox]{justify-self:start}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:100;padding:20px}
.modal-panel{background:var(--panel);color:var(--fg);border:1px solid var(--line);border-radius:10px;max-width:820px;width:100%;max-height:86vh;overflow:auto;padding:16px;box-shadow:0 12px 40px rgba(0,0,0,.35)}
.modal-panel h3{margin:0 0 8px;font-size:15px}
.modal-actions{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
.badge.inst{color:var(--badge-body-fg);border-color:var(--badge-body-line)}
.badge.upd{color:var(--badge-up-fg);border-color:var(--badge-up-line)}
.badge.unk{color:var(--dim)}
.badge.bad{color:var(--badge-nosmd-fg);border-color:var(--badge-nosmd-line)}
.result-ok{color:var(--ok);font-weight:600}
.result-bad{color:var(--bad);font-weight:600}
</style></head><body>
<header>
  <h1>Skill 管理 <span class="meta">本地 · 127.0.0.1</span></h1>
  <input id="q" type="search" placeholder="按名称 / 描述 / 路径过滤…" autocomplete="off">
  <button id="refresh" title="重新扫描 / 刷新市场">刷新</button>
  <button class="tab on" data-tab="browse">浏览</button>
  <button class="tab" data-tab="assets">资产</button>
  <button class="tab" data-tab="sources">来源</button>
  <button class="tab" data-tab="market">市场</button>
  <button class="tab" data-tab="audit">审计</button>
  <select id="theme" title="页面主题" aria-label="页面主题">
    <option value="auto">主题：自动</option>
    <option value="light">主题：浅色</option>
    <option value="dark">主题：深色</option>
  </select>
  <span class="meta" id="stamp"></span>
</header>
<main>
  <nav id="nav"></nav>
  <div id="navSplitter" class="splitter" role="separator" aria-orientation="vertical" aria-label="调整左侧筛选栏宽度" aria-valuemin="180" aria-valuemax="420" aria-valuenow="230" tabindex="0"></div>
  <section id="list">
    <div class="toolbar" id="listbar">
      <span class="stats" id="stats"></span>
      <select id="sort"><option value="name">按名称</option><option value="layer">按层级</option><option value="path">按路径</option></select>
      <select id="marketView" class="hide"><option value="all-time">skills.sh 总榜</option><option value="hot">skills.sh 热门（hot）</option><option value="trending">skills.sh 趋势（trending）</option></select>
    </div>
    <div class="filter-row hide" id="assetFilters">
      <select id="assetType"><option value="all">全部类型</option><option value="skill">Skill</option><option value="mcp">MCP</option><option value="plugin">Plugin</option><option value="hook">Hook</option><option value="cli">CLI</option></select>
      <select id="assetLayer"><option value="all">全部层级</option><option value="public">公共池</option><option value="toplevel">池顶层</option><option value="bot">Bot 私有</option><option value="project">项目</option><option value="client">客户端投影</option></select>
      <select id="assetAgent"><option value="all">全部 Agent</option><option value="claude">claude</option><option value="codex">codex</option><option value="pi">pi</option><option value="dsh">dsh</option><option value="opencode">opencode</option></select>
      <select id="assetStatus"><option value="all">全部状态</option><option value="ok">无告警</option><option value="warning">有警告</option><option value="error">有错误</option><option value="disabled">未启用/失效</option></select>
      <select id="assetTransport"><option value="all">全部传输/类型</option><option value="http">HTTP</option><option value="stdio">stdio</option><option value="executable">可执行</option></select>
      <select id="assetSource"><option value="all">全部来源</option></select>
    </div>
    <div class="filter-row hide" id="sourceFilters">
      <select id="sourceCategory"><option value="all">全部分类</option><option value="local_source">本地来源</option><option value="bot_root">Bot 根</option><option value="project_root">项目根</option><option value="client_root">客户端投影根</option><option value="asset_config">资产配置</option><option value="market_index">市场索引</option><option value="market_provider">市场 Provider</option></select>
      <select id="sourceStatus"><option value="all">全部状态</option><option value="available">可用</option><option value="missing">缺失</option><option value="unverified">未验证</option><option value="error">错误</option></select>
    </div>
    <div id="assetHeadWrap" class="asset-head-wrap hide">
      <div id="assetHead" class="asset-head" role="row">
        <div class="asset-hcell" data-asset-col="0"><span class="asset-hlabel">名称</span><div class="col-resizer" role="separator" aria-orientation="vertical" aria-label="调整名称列宽" aria-valuemin="140" aria-valuemax="420" aria-valuenow="180" tabindex="0"></div></div>
        <div class="asset-hcell" data-asset-col="1"><span class="asset-hlabel">层级</span><div class="col-resizer" role="separator" aria-orientation="vertical" aria-label="调整层级列宽" aria-valuemin="64" aria-valuemax="220" aria-valuenow="84" tabindex="0"></div></div>
        <div class="asset-hcell" data-asset-col="2"><span class="asset-hlabel">Agent</span><div class="col-resizer" role="separator" aria-orientation="vertical" aria-label="调整 Agent 列宽" aria-valuemin="70" aria-valuemax="260" aria-valuenow="96" tabindex="0"></div></div>
        <div class="asset-hcell" data-asset-col="3"><span class="asset-hlabel">路径 / 配置</span><div class="col-resizer" role="separator" aria-orientation="vertical" aria-label="调整路径列宽" aria-valuemin="120" aria-valuemax="640" aria-valuenow="160" tabindex="0"></div></div>
        <div class="asset-hcell" data-asset-col="4"><span class="asset-hlabel">来源</span><div class="col-resizer" role="separator" aria-orientation="vertical" aria-label="调整来源列宽" aria-valuemin="90" aria-valuemax="360" aria-valuenow="130" tabindex="0"></div></div>
        <div class="asset-hcell" data-asset-col="5"><span class="asset-hlabel">健康 / 版本</span><div class="col-resizer" role="separator" aria-orientation="vertical" aria-label="调整健康与版本列宽" aria-valuemin="120" aria-valuemax="420" aria-valuenow="170" tabindex="0"></div></div>
      </div>
    </div>
    <div id="rows" onscroll="syncAssetHeadScroll()"></div>
  </section>
  <div id="detailSplitter" class="splitter" role="separator" aria-orientation="vertical" aria-label="调整右侧详情栏宽度" aria-valuemin="260" aria-valuemax="760" aria-valuenow="430" tabindex="0"></div>
  <aside id="detail"><div class="empty">左侧选择一个 Skill 查看真身、软链链路与投影。</div></aside>
</main>
<template id="auditTpl"></template>
<script>
const STATIC = window.__STATIC__ === true;
const EMBEDDED = window.__INVENTORY__ || null;
const state = {data:null, scope:'all', group:null, q:'', sel:null, sort:'name', tab:'browse',
  assetFilters:{type:'all', layer:'all', agent:'all', status:'all', transport:'all', source:'all'},
  sourceFilters:{category:'all', status:'all'}, assetSel:null, sourceSel:null,
  layout:{navWidth:null, detailWidth:null, assetCols:null},
  opsMeta:null, opsRecords:null,
  market:{source:'skills.sh', view:'all-time', scope:'source', q:'', items:[], meta:null, loaded:false,
          loading:false, error:null, selected:null, detail:null, updates:null, updatesLoading:false,
          updatesError:null, status:null, statusLoading:false, statusError:null,
          providerScope:'legacy', providers:null, providerLoading:false, providerError:null,
          providerItems:[], providerMeta:null, providerSelected:null, providerDetail:null,
          providerUpdates:null, providerUpdatesLoading:false, providerUpdatesError:null}};
const WRITE_TOKEN = window.__SM_TOKEN__ || '';
const $ = s => document.querySelector(s);
const el = (t, cls, txt) => { const n = document.createElement(t); if (cls) n.className = cls; if (txt !== undefined && txt !== null) n.textContent = txt; return n; };
const esc = s => String(s == null ? '' : s);
const LAYOUT_KEY = 'skill-browser-layout';
const NAV_MIN = 180, NAV_MAX = 420, DETAIL_MIN = 260, DETAIL_MAX = 760, CENTER_MIN = 320;
const ASSET_COL_MIN = [140, 64, 70, 120, 90, 120];
const ASSET_COL_MAX = [420, 220, 260, 640, 360, 420];
const ASSET_COL_DEFAULT = [180, 84, 96, 160, 130, 170];
const ASSET_GAP = 8, ASSET_ROW_PAD = 16;

function clampNum(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }
function loadLayout() {
  state.layout.navWidth = 230;
  state.layout.detailWidth = 430;
  state.layout.assetCols = ASSET_COL_DEFAULT.slice();
  try {
    const raw = JSON.parse(localStorage.getItem(LAYOUT_KEY) || 'null');
    if (raw && typeof raw === 'object') {
      if (Number.isFinite(Number(raw.navWidth))) state.layout.navWidth = clampNum(Number(raw.navWidth), NAV_MIN, NAV_MAX);
      if (Number.isFinite(Number(raw.detailWidth))) state.layout.detailWidth = clampNum(Number(raw.detailWidth), DETAIL_MIN, DETAIL_MAX);
      if (Array.isArray(raw.assetCols) && raw.assetCols.length === 6) {
        state.layout.assetCols = raw.assetCols.map((v, i) => Number.isFinite(Number(v)) ? clampNum(Number(v), ASSET_COL_MIN[i], ASSET_COL_MAX[i]) : ASSET_COL_DEFAULT[i]);
      }
    }
  } catch (e) {}
}
function saveLayout() {
  try {
    localStorage.setItem(LAYOUT_KEY, JSON.stringify({
      navWidth: Math.round(state.layout.navWidth),
      detailWidth: Math.round(state.layout.detailWidth),
      assetCols: state.layout.assetCols.map(v => Math.round(v))
    }));
  } catch (e) {}
}
function effectivePanelWidths() {
  let nav = clampNum(Number(state.layout.navWidth) || 230, NAV_MIN, NAV_MAX);
  let detail = clampNum(Number(state.layout.detailWidth) || 430, DETAIL_MIN, DETAIL_MAX);
  const minCenter = Math.max(240, CENTER_MIN);
  const avail = Math.max(NAV_MIN + DETAIL_MIN, window.innerWidth - 12 - minCenter);
  if (nav + detail > avail) {
    const dReduce = Math.min(Math.max(0, detail - DETAIL_MIN), nav + detail - avail);
    detail -= dReduce;
    if (nav + detail > avail) nav = Math.max(NAV_MIN, avail - detail);
  }
  return { nav: Math.round(nav), detail: Math.round(detail) };
}
function syncAssetHeadScroll() {
  const rows = $('#rows'), head = $('#assetHead');
  if (!rows || !head) return;
  head.style.transform = 'translateX(' + (-rows.scrollLeft) + 'px)';
}
function applyAssetCols() {
  const list = $('#list'), rows = $('#rows');
  const cols = state.layout.assetCols || ASSET_COL_DEFAULT;
  const contentWidth = cols.reduce((a, b) => a + b, 0) + ASSET_GAP * (cols.length - 1) + ASSET_ROW_PAD;
  const availWidth = rows ? rows.clientWidth : 0;
  const tableWidth = Math.max(contentWidth, availWidth);
  if (list) {
    list.style.setProperty('--asset-cols', cols.map(v => v + 'px').join(' '));
    list.style.setProperty('--asset-table-width', tableWidth + 'px');
  }
  document.querySelectorAll('.col-resizer').forEach(res => {
    const cell = res.closest('.asset-hcell');
    const i = cell ? Number(cell.dataset.assetCol) : -1;
    if (i >= 0 && i < cols.length) res.setAttribute('aria-valuenow', String(Math.round(cols[i])));
  });
  syncAssetHeadScroll();
}
function applyLayout() {
  const main = $('main');
  if (main) {
    const w = effectivePanelWidths();
    main.style.setProperty('--nav-width', w.nav + 'px');
    main.style.setProperty('--detail-width', w.detail + 'px');
    const ns = $('#navSplitter'), ds = $('#detailSplitter');
    if (ns) ns.setAttribute('aria-valuenow', String(w.nav));
    if (ds) ds.setAttribute('aria-valuenow', String(w.detail));
  }
  applyAssetCols();
}
function bindPanelSplitter(splitter, which) {
  if (!splitter) return;
  splitter.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    e.preventDefault();
    const startX = e.clientX;
    const startNav = $('#nav').getBoundingClientRect().width;
    const startDetail = $('#detail').getBoundingClientRect().width;
    const total = window.innerWidth;
    const minCenter = Math.max(240, CENTER_MIN);
    document.body.classList.add('resizing');
    splitter.classList.add('dragging');
    try { splitter.setPointerCapture(e.pointerId); } catch (_) {}
    const onMove = ev => {
      const dx = ev.clientX - startX;
      if (which === 'nav') {
        const maxNav = Math.max(NAV_MIN, Math.min(NAV_MAX, total - startDetail - 12 - minCenter));
        state.layout.navWidth = Math.round(clampNum(startNav + dx, NAV_MIN, maxNav));
      } else {
        const maxDetail = Math.max(DETAIL_MIN, Math.min(DETAIL_MAX, total - startNav - 12 - minCenter));
        state.layout.detailWidth = Math.round(clampNum(startDetail - dx, DETAIL_MIN, maxDetail));
      }
      applyLayout();
    };
    const stop = () => {
      document.body.classList.remove('resizing');
      splitter.classList.remove('dragging');
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', stop);
      window.removeEventListener('pointercancel', stop);
      saveLayout();
      applyLayout();
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', stop);
    window.addEventListener('pointercancel', stop);
  });
  splitter.addEventListener('keydown', e => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight' && e.key !== 'Home') return;
    e.preventDefault();
    const step = e.shiftKey ? 24 : 8;
    if (e.key === 'Home') {
      if (which === 'nav') state.layout.navWidth = 230;
      else state.layout.detailWidth = 430;
    } else {
      const dir = e.key === 'ArrowRight' ? 1 : -1;
      if (which === 'nav') state.layout.navWidth = clampNum(effectivePanelWidths().nav + dir * step, NAV_MIN, NAV_MAX);
      else state.layout.detailWidth = clampNum(effectivePanelWidths().detail - dir * step, DETAIL_MIN, DETAIL_MAX);
    }
    applyLayout();
    saveLayout();
  });
}
function bindColumnResizers() {
  document.querySelectorAll('.col-resizer').forEach(res => {
    res.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const cell = res.closest('.asset-hcell');
      const i = cell ? Number(cell.dataset.assetCol) : -1;
      if (!(i >= 0 && i < ASSET_COL_DEFAULT.length)) return;
      const startX = e.clientX;
      const startW = state.layout.assetCols[i];
      document.body.classList.add('resizing');
      res.classList.add('dragging');
      try { res.setPointerCapture(e.pointerId); } catch (_) {}
      const onMove = ev => {
        const next = clampNum(startW + (ev.clientX - startX), ASSET_COL_MIN[i], ASSET_COL_MAX[i]);
        state.layout.assetCols[i] = Math.round(next);
        applyAssetCols();
      };
      const stop = () => {
        document.body.classList.remove('resizing');
        res.classList.remove('dragging');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', stop);
        window.removeEventListener('pointercancel', stop);
        saveLayout();
        applyAssetCols();
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', stop);
      window.addEventListener('pointercancel', stop);
    });
    res.addEventListener('keydown', e => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight' && e.key !== 'Home') return;
      e.preventDefault();
      e.stopPropagation();
      const cell = res.closest('.asset-hcell');
      const i = cell ? Number(cell.dataset.assetCol) : -1;
      if (!(i >= 0 && i < ASSET_COL_DEFAULT.length)) return;
      const step = e.shiftKey ? 24 : 8;
      if (e.key === 'Home') state.layout.assetCols[i] = ASSET_COL_DEFAULT[i];
      else state.layout.assetCols[i] = clampNum(state.layout.assetCols[i] + (e.key === 'ArrowRight' ? step : -step), ASSET_COL_MIN[i], ASSET_COL_MAX[i]);
      applyAssetCols();
      saveLayout();
    });
  });
}
function bindBodyColumnResizers() {
  document.querySelectorAll('.body-col-resizer').forEach(res => {
    if (res.dataset.bound === '1') return;
    res.dataset.bound = '1';
    res.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const i = Number(res.dataset.assetCol);
      if (!(i >= 0 && i < ASSET_COL_DEFAULT.length)) return;
      const startX = e.clientX;
      const startW = state.layout.assetCols[i];
      document.body.classList.add('resizing');
      res.classList.add('dragging');
      try { res.setPointerCapture(e.pointerId); } catch (_) {}
      const onMove = ev => {
        state.layout.assetCols[i] = Math.round(clampNum(startW + ev.clientX - startX, ASSET_COL_MIN[i], ASSET_COL_MAX[i]));
        applyAssetCols();
      };
      const stop = () => {
        document.body.classList.remove('resizing');
        res.classList.remove('dragging');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', stop);
        window.removeEventListener('pointercancel', stop);
        saveLayout();
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', stop);
      window.addEventListener('pointercancel', stop);
    });
  });
}

function items(d){
  const out = [];
  const take = (arr, layer) => (arr || []).forEach(x => out.push(Object.assign({layer}, x)));
  take(d.layers && d.layers.public, 'public');
  take(d.layers && d.layers.toplevel, 'toplevel');
  take(d.layers && d.layers.bot, 'bot');
  take(d.layers && d.layers.project, 'project');
  return out;
}
function layerName(l){ return l === 'public' ? '公共池' : l === 'toplevel' ? '池顶层' : l === 'bot' ? 'Bot 私有' : l === 'client' ? '客户端投影' : '项目'; }
function groupOf(it){
  if (it.layer === 'public') return 'public/' + it.category;
  if (it.layer === 'toplevel') return 'public/__toplevel__';
  if (it.layer === 'bot') return 'bot/' + it.bot;
  return 'project/' + it.project;
}
function badge(it, kind){
  const labels = {body:'真身', link:'软链', up:'上游外置', exc:'已知例外', dup:'同名多实体', nosmd:'无 SKILL.md'};
  return el('span', 'badge ' + kind, labels[kind]);
}
function flagsOf(it){ return it.flags || []; }

async function load(force){
  if (EMBEDDED && !force) return EMBEDDED;
  const r = await fetch('/api/inventory' + (force ? '?refresh=1' : ''));
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return await r.json();
}

function visibleItems(){
  const all = items(state.data);
  const q = state.q.trim().toLowerCase();
  return all.filter(it => {
    if (state.scope === 'clients' || state.scope === 'anomalies') return false;
    if (state.scope === 'all') { if (state.group && groupOf(it) !== state.group) return false; }
    else if (state.scope !== it.layer && !(state.scope === 'public' && it.layer === 'toplevel')) return false;
    else if (state.group && groupOf(it) !== state.group) return false;
    if (!q) return true;
    const hay = [it.name, it.path, (it.frontmatter||{}).name, (it.frontmatter||{}).description, it.link_target, it.bot, it.project, it.category].join(' ').toLowerCase();
    return hay.indexOf(q) >= 0;
  }).sort((a,b) => {
    if (state.sort === 'layer') return (a.layer+a.name).localeCompare(b.layer+b.name);
    if (state.sort === 'path') return a.path.localeCompare(b.path);
    return a.name.localeCompare(b.name);
  });
}

function navCount(fn){ return items(state.data).filter(fn).length; }
function navLink(label, count, scope, group){
  const a = el('a', (state.scope === scope && state.group === (group||null)) ? 'on' : '');
  a.appendChild(el('span', null, label));
  a.appendChild(el('span', 'n', count));
  a.tabIndex = 0;
  const go = () => { state.scope = scope; state.group = group || null; state.sel = null; render(); };
  a.onclick = go;
  a.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } };
  return a;
}
function renderNav(){
  const d = state.data, nav = $('#nav');
  nav.innerHTML = '';
  nav.appendChild(el('h2', null, '总览'));
  nav.appendChild(navLink('全部 Skill', items(d).length, 'all', null));
  nav.appendChild(el('h2', null, '公共分类池'));
  const cats = ['external','general','scenario','learned'];
  cats.forEach(c => nav.appendChild(navLink(c, navCount(it => it.layer === 'public' && it.category === c), 'public', 'public/' + c)));
  const top = (d.layers.toplevel || []).length;
  if (top) nav.appendChild(navLink('顶层入口（异常/例外）', top, 'public', 'public/__toplevel__'));
  nav.appendChild(el('h2', null, 'Bot 私有'));
  const bots = [...new Set((d.layers.bot || []).map(x => x.bot))];
  if (!bots.length) nav.appendChild(el('div', 'empty', '无'));
  bots.forEach(b => nav.appendChild(navLink(b, navCount(it => it.layer === 'bot' && it.bot === b), 'bot', 'bot/' + b)));
  nav.appendChild(el('h2', null, '项目'));
  const projs = [...new Set((d.layers.project || []).map(x => x.project))];
  if (!projs.length) nav.appendChild(el('div', 'empty', '项目层为空'));
  projs.forEach(p => nav.appendChild(navLink(p, navCount(it => it.layer === 'project' && it.project === p), 'project', 'project/' + p)));
  nav.appendChild(el('h2', null, '客户端投影'));
  const ce = (d.clients || []).reduce((n, c) => n + c.entries.length, 0);
  nav.appendChild(navLink('投影与软链', ce, 'clients', null));
  nav.appendChild(el('h2', null, '异常'));
  nav.appendChild(navLink('检查项 / 提示', (d.anomalies || []).length, 'anomalies', null));
}

function renderList(){
  const rows = $('#rows'), list = $('#list');
  rows.innerHTML = '';
  const st = state.data.stats || {};
  $('#stats').innerHTML = '';
  const s = $('#stats');
  s.appendChild(el('b', null, String(items(state.data).length)));
  s.appendChild(document.createTextNode(' 个 Skill · 公共 ' + (st.public||0) + ' · Bot ' + (st.bot||0) + ' · 项目 ' + (st.project||0) + ' · 投影条目 ' + (st.client_entries||0) + ' · 检查项 ' + (st.check||0) + ' · 扫描 ' + (st.elapsed_ms||0) + 'ms'));

  if (state.scope === 'anomalies') {
    (state.data.anomalies || []).forEach(a => {
      const box = el('div', 'anom ' + a.severity);
      box.appendChild(el('span', 'sc', a.severity === 'check' ? 'CHECK' : 'INFO'));
      box.appendChild(el('span', 'sc', a.scope));
      box.appendChild(document.createTextNode(a.message));
      rows.appendChild(box);
    });
    if (!(state.data.anomalies||[]).length) rows.appendChild(el('div', 'empty', '无异常'));
    return;
  }
  if (state.scope === 'clients') {
    (state.data.clients || []).forEach(c => {
      const head = el('div', 'anom ' + (Object.keys(c.counts||{}).some(k => k !== 'ok' && k !== 'local') ? 'check' : 'info'));
      head.appendChild(el('b', null, c.client));
      head.appendChild(document.createTextNode('  ' + (c.exists ? c.entries.length + ' 条' : '目录不存在')));
      rows.appendChild(head);
      c.entries.forEach(e => {
        const row = el('div', 'row');
        row.appendChild(el('div', 'nm', e.name));
        row.appendChild(el('div', null, (function(){
          const p = el('span', 'pill ' + (e.status === 'ok' ? 'ok' : e.status === 'local' ? '' : e.status === 'outside-pool' ? 'warn' : 'bad'), e.status);
          return p;
        })()));
        row.appendChild(el('div', 'pth', e.path)).title = e.path;
        const tg = el('div', 'tg', e.link_target || '（实体目录）');
        tg.title = (e.link_target || '') + ' → ' + (e.resolved || '');
        row.appendChild(tg);
        rows.appendChild(row);
      });
    });
    return;
  }
  const list2 = visibleItems();
  if (!list2.length) { rows.appendChild(el('div', 'empty', '没有匹配的 Skill')); return; }
  list2.forEach(it => {
    const row = el('div', 'row' + (state.sel && state.sel.path === it.path ? ' on' : ''));
    row.tabIndex = 0;
    const nm = el('div', 'nm');
    nm.appendChild(document.createTextNode(it.name));
    nm.appendChild(document.createTextNode(' '));
    flagsOf(it).forEach(f => nm.appendChild(badge(it, f)));
    row.appendChild(nm);
    row.appendChild(el('div', null, layerName(it.layer) + (it.category ? ' / ' + it.category : it.bot ? ' / ' + it.bot : it.project ? ' / ' + it.project : '')));
    const p = el('div', 'pth', it.path);
    p.title = it.path;
    row.appendChild(p);
    const tg = el('div', 'tg', it.link_target || (it.real_path && it.real_path !== it.path ? it.real_path : ''));
    tg.title = it.link_target || '';
    row.appendChild(tg);
    const pick = () => { state.sel = it; renderList(); renderDetail(); };
    row.onclick = pick;
    row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
    rows.appendChild(row);
  });
}

function detailPair(dl, k, v, mono){
  dl.appendChild(el('dt', null, k));
  const dd = el('dd');
  if (mono) { const pre = el('pre', null, v); pre.style.maxHeight = '120px'; pre.style.margin = '0'; dd.appendChild(pre); }
  else dd.textContent = v;
  dl.appendChild(dd);
}
function renderTranslationSupplement(box, source){
  const section = el('div', 'translation-supplement mk-form');
  section.appendChild(el('div', 'meta', '自动翻译 / 翻译补充（附加内容，不覆盖原文）'));
  const status = el('div', 'meta', '正在检查本机翻译 Provider…');
  const result = el('pre', null, '尚未生成翻译；原始名称、description 与 SKILL.md 保持不变。');
  const bar = el('div', 'toolbar');
  const retry = el('button', null, '重试翻译');
  retry.disabled = true;
  bar.appendChild(retry);
  section.appendChild(status);
  section.appendChild(bar);
  section.appendChild(result);
  const load = async () => {
    retry.disabled = true;
    status.textContent = '检查本机 Provider…';
    try {
      const r = await fetch('/api/translation/status');
      const data = await r.json();
      const provider = data.provider || '未配置';
      const target = data.target_language || '未知';
      if (data.available && data.translation) {
        status.textContent = '来源：' + provider + ' · 目标：' + target + ' · 已缓存/本次生成：' + (data.generated_at || '未知');
        result.textContent = data.translation;
      } else {
        status.textContent = '来源：' + provider + ' · 状态：不可用（' + (data.error_code || 'unavailable') + '）';
        result.textContent = (data.message || '未配置可用的本地翻译 Provider；未发送原文，也未伪造译文。')
          + '\n缓存：' + JSON.stringify(data.cache || {enabled:true}, null, 1);
      }
    } catch (e) {
      status.textContent = '翻译 Provider 失败（可重试）：' + e.message;
      result.textContent = '原文保留；本次未生成翻译。';
    } finally { retry.disabled = false; }
  };
  retry.onclick = load;
  box.appendChild(section);
  load();
}

async function renderDetail(){
  const box = $('#detail');
  box.innerHTML = '';
  if (state.scope === 'anomalies') { box.appendChild(el('div', 'empty', '异常明细在中间列表。')); return; }
  if (state.scope === 'clients') { box.appendChild(el('div', 'empty', '投影明细在中间列表；status 含义：ok=落在分类目录，points-to-pool-root=指向池根，points-to-toplevel=指向池顶层，outside-pool=池外上游，broken=悬空，local=客户端目录内实体。')); return; }
  const it = state.sel;
  if (!it) { box.appendChild(el('div', 'empty', '左侧选择一个 Skill 查看详情。')); return; }
  const h = el('h3');
  h.appendChild(document.createTextNode(it.name + ' '));
  flagsOf(it).forEach(f => h.appendChild(badge(it, f)));
  box.appendChild(h);
  const dl = el('dl');
  detailPair(dl, '层级', layerName(it.layer) + (it.category ? ' / ' + it.category : '') + (it.bot ? ' / ' + it.bot : '') + (it.project ? ' / ' + it.project : ''));
  detailPair(dl, '路径', it.path);
  detailPair(dl, '真身', it.real_path || '（无法解析）');
  detailPair(dl, '类型', it.kind === 'symlink' ? '软链 → ' + (it.link_target || '?') : '实体目录');
  if (it.upstream_external) detailPair(dl, '外置', '真身在本机公共池/Bot/项目目录之外（上游安装路径）');
  detailPair(dl, 'SKILL.md', it.has_skill_md ? '存在' : '缺失');
  detailPair(dl, '被引用', (it.referenced_by && it.referenced_by.length) ? it.referenced_by.join('，') : '（无客户端软链指向）');
  const fm = it.frontmatter || {};
  if (fm.name) detailPair(dl, 'name', fm.name);
  if (fm.description) detailPair(dl, 'description', fm.description);
  if (it.duplicate_name) detailPair(dl, '同名', '同名多实体：请对照其他层的同名项');
  box.appendChild(dl);

  const bar = el('div', 'toolbar');
  const full = el('button', null, '读取 SKILL.md 全文（前 120 行）');
  const status = el('span', 'meta');
  bar.appendChild(full); bar.appendChild(status);
  box.appendChild(bar);
  const pre = el('pre', null, it.preview || '（无内容）');
  box.appendChild(pre);
  renderTranslationSupplement(box, it);
  full.onclick = async () => {
    if (STATIC) { status.textContent = '静态快照不支持按需读取'; return; }
    status.textContent = '读取中…';
    try {
      const r = await fetch('/api/skill?path=' + encodeURIComponent(it.real_path || it.path) + '&lines=120');
      const j = await r.json();
      if (!r.ok) { status.textContent = 'HTTP ' + r.status + '：' + (j.error || ''); return; }
      pre.textContent = j.content || '（空）';
      status.textContent = j.total_lines + ' 行，返回 ' + j.returned_lines + ' 行';
    } catch (e) { status.textContent = '读取失败：' + e.message; }
  };
}

function renderAudit(){
  const rows = $('#rows');
  rows.innerHTML = '';
  const box = $('#detail');
  box.innerHTML = '';
  if (STATIC) {
    rows.appendChild(el('div', 'empty', '静态快照不包含审计输出。要审计请在启动服务的页面里打开本页签。'));
    return;
  }
  const bar = el('div', 'toolbar');
  const run = el('button', null, '重新运行审计');
  const status = el('span', 'meta', '运行中…');
  bar.appendChild(run); bar.appendChild(status);
  rows.appendChild(bar);
  const pre = el('pre', 'wide', '');
  pre.style.maxHeight = 'calc(100vh - 190px)';
  rows.appendChild(pre);
  const exec = async () => {
    pre.textContent = '';
    status.textContent = '运行中…';
    try {
      const r = await fetch('/api/audit');
      const j = await r.json();
      status.textContent = 'exit code ' + (j.exit_code === null || j.exit_code === undefined ? 'N/A' : j.exit_code)
        + (j.duration_ms ? ' · ' + j.duration_ms + 'ms' : '') + (j.generated_at ? ' · ' + j.generated_at : '');
      pre.textContent = j.error ? ('[error] ' + j.error + '\n\n' + (j.stdout || '') + (j.stderr || '')) : ((j.stdout || '') + (j.stderr ? '\n--- stderr ---\n' + j.stderr : ''));
    } catch (e) { status.textContent = '失败：' + e.message; }
  };
  run.onclick = exec;
  exec();
}

function assetTypeLabel(t){ return ({skill:'Skill',mcp:'MCP',plugin:'Plugin',hook:'Hook',cli:'CLI'})[t] || t || '?'; }
function updateStatusLabel(s){ return ({version_recorded:'已记录版本',unknown:'未知（未检查更新）',not_checked:'未检查（本阶段不联网）'})[s] || s || '未知'; }
function healthSummary(a){
  const list = a.health || [];
  if (!list.length) return '正常';
  const errs = list.filter(h => h.severity === 'error').length;
  const warns = list.filter(h => h.severity === 'warning').length;
  const infos = list.filter(h => h.severity === 'info').length;
  const parts = [];
  if (errs) parts.push('错误 ' + errs);
  if (warns) parts.push('警告 ' + warns);
  if (infos) parts.push('提示 ' + infos);
  return parts.join(' · ');
}
function healthStatus(a){
  const list = a.health || [];
  if (list.some(h => h.severity === 'error')) return 'err';
  if (list.some(h => h.severity === 'warning')) return 'warn';
  if (list.some(h => h.severity === 'info')) return 'unk';
  return 'ok';
}
function visibleAssets(){
  const all = (state.data && state.data.assets) || [];
  const f = state.assetFilters;
  const q = state.q.trim().toLowerCase();
  return all.filter(a => {
    if (f.type !== 'all' && a.type !== f.type) return false;
    if (f.layer !== 'all' && a.layer !== f.layer) return false;
    if (f.agent !== 'all' && !(a.agents || []).includes(f.agent)) return false;
    if (f.status === 'ok' && (a.health || []).some(h => h.severity === 'warning' || h.severity === 'error')) return false;
    if (f.status === 'warning' && !(a.health || []).some(h => h.severity === 'warning')) return false;
    if (f.status === 'error' && !(a.health || []).some(h => h.severity === 'error')) return false;
    if (f.status === 'disabled' && a.enabled !== false) return false;
    if (f.transport !== 'all' && a.transport !== f.transport) return false;
    if (f.source !== 'all' && a.source_id !== f.source && a.source !== f.source) return false;
    if (!q) return true;
    const hay = [a.name, a.type, a.description, a.path, a.real_path, a.config_path, a.source, a.source_url, a.source_name, a.category, a.bot, a.project, a.transport, a.command, a.endpoint, (a.events || []).join(' '), (a.agents || []).join(' '), (a.health || []).map(h => h.category + ' ' + h.message).join(' ')].join(' ').toLowerCase();
    return hay.indexOf(q) >= 0;
  }).sort((a, b) => {
    if (state.sort === 'layer') return (a.layer + a.name).localeCompare(b.layer + b.name);
    if (state.sort === 'path') return String(a.path).localeCompare(String(b.path));
    return a.name.localeCompare(b.name);
  });
}
function renderAssetNav(){
  const nav = $('#nav'), d = state.data, all = d.assets || [];
  nav.innerHTML = '';
  nav.appendChild(el('h2', null, '统一资产'));
  const byType = t => all.filter(a => a.type === t).length;
  ['all','skill','mcp','plugin','hook','cli'].forEach(t => {
    const a = mkNavLink(t === 'all' ? '全部类型' : assetTypeLabel(t), state.assetFilters.type === t, () => {
      state.assetFilters.type = t; state.assetSel = null; render();
    }, byType(t));
    nav.appendChild(a);
  });
  nav.appendChild(el('h2', null, '按层级'));
  [['public','公共池'],['bot','Bot 私有'],['project','项目'],['toplevel','池顶层'],['client','客户端投影']].forEach(([v, label]) => {
    nav.appendChild(mkNavLink(label, state.assetFilters.layer === v, () => {
      state.assetFilters.layer = state.assetFilters.layer === v ? 'all' : v; state.assetSel = null; render();
    }, all.filter(a => a.layer === v).length));
  });
  nav.appendChild(el('h2', null, '诊断'));
  const errors = all.filter(a => (a.health || []).some(h => h.severity === 'error')).length;
  const warnings = all.filter(a => (a.health || []).some(h => h.severity === 'warning')).length;
  nav.appendChild(mkNavLink('有错误', state.assetFilters.status === 'error', () => {
    state.assetFilters.status = state.assetFilters.status === 'error' ? 'all' : 'error'; state.assetSel = null; render();
  }, errors));
  nav.appendChild(mkNavLink('有警告', state.assetFilters.status === 'warning', () => {
    state.assetFilters.status = state.assetFilters.status === 'warning' ? 'all' : 'warning'; state.assetSel = null; render();
  }, warnings));
  nav.appendChild(el('h2', null, '说明'));
  const diag = d.diagnostics || {};
  nav.appendChild(el('div', 'meta', '阶段 2 只读扫描：Skill / MCP / Plugin / Hook / CLI 均已发现；写入仍禁用。'));
  nav.appendChild(el('div', 'meta', (diag.network_used ? '已联网' : '未联网') + ' · ' + (diag.write_performed ? '有写入' : '未写入') + ' · 不依赖 Rust'));
}
function renderAssetList(){
  const rows = $('#rows');
  rows.innerHTML = '';
  const foo = document.querySelectorAll('.filter-row').forEach(n => n.classList.add('hide'));
  $('#assetFilters').classList.remove('hide');
  const f = state.assetFilters;
  ['assetType','assetLayer','assetAgent','assetStatus','assetTransport','assetSource'].forEach(id => {
    const node = $('#' + id);
    if (node) node.value = id === 'assetType' ? f.type : id === 'assetLayer' ? f.layer : id === 'assetAgent' ? f.agent : id === 'assetStatus' ? f.status : id === 'assetTransport' ? f.transport : f.source;
  });
  const list = visibleAssets();
  const total = (state.data.assets || []).length;
  const stats = $('#stats');
  stats.textContent = '';
  stats.appendChild(el('b', null, String(list.length)));
  stats.appendChild(document.createTextNode(' / ' + total + ' 个统一资产 · 类型 ' + assetTypeLabel(state.assetFilters.type === 'all' ? '全部' : state.assetFilters.type) + ' · 来源 ' + ((state.data.sources || []).length) + ' 个'));
  if (!list.length) {
    const type = state.assetFilters.type;
    rows.appendChild(el('div', 'empty', '没有匹配的统一资产' + (type !== 'all' ? '（类型：' + assetTypeLabel(type) + '）' : '')));
    return;
  }
  list.forEach(a => {
    const row = el('div', 'row asset' + (state.assetSel && state.assetSel.id === a.id ? ' on' : ''));
    row.tabIndex = 0;
    const nm = el('div', 'nm');
    nm.appendChild(document.createTextNode(a.name));
    nm.appendChild(document.createTextNode(' '));
    nm.appendChild(el('span', 'badge type', assetTypeLabel(a.type)));
    (a.flags || []).filter(f => ['broken','nosmd','dup','exc','mismatch','disabled','multi_agent'].includes(f)).forEach(f => {
      const labels = {broken:'失效软链',nosmd:'缺元数据',dup:'同名多实体',exc:'已知例外',mismatch:'名称不一致',disabled:'已禁用',multi_agent:'多 Agent 共享'};
      nm.appendChild(el('span', 'badge ' + f, labels[f] || f));
    });
    row.appendChild(nm);
    const layer = el('div', 'asset-layer', layerName(a.layer));
    layer.title = layerName(a.layer) + (a.category ? ' / ' + a.category : '') + (a.bot ? ' / ' + a.bot : '') + (a.project ? ' / ' + a.project : '');
    row.appendChild(layer);
    const agents = el('div', 'meta asset-agent', (a.agents || []).join(', ') || '—');
    agents.title = agents.textContent;
    row.appendChild(agents);
    const p = el('div', 'pth', a.config_path || a.path || '');
    p.title = (a.config_path || a.path || '') + (a.transport ? ' · ' + a.transport : '');
    row.appendChild(p);
    const src = el('div', 'meta asset-source', a.source_name || a.source || '—');
    src.title = src.textContent;
    row.appendChild(src);
    const hs = el('div', 'meta asset-health');
    hs.appendChild(el('span', 'pill ' + (healthStatus(a) === 'err' ? 'bad' : healthStatus(a) === 'warn' ? 'warn' : healthStatus(a) === 'ok' ? 'ok' : ''), healthSummary(a)));
    const ver = el('div', 'meta', (a.transport ? a.transport + ' · ' : '') + (a.version ? ('v' + a.version) : updateStatusLabel(a.update_status)));
    ver.title = ver.textContent;
    hs.appendChild(ver);
    row.appendChild(hs);
    row.querySelectorAll(':scope > div').forEach((cell, index) => {
      if (index >= 5) return;
      const handle = el('div', 'body-col-resizer');
      handle.dataset.assetCol = String(index);
      handle.setAttribute('role', 'separator');
      handle.setAttribute('aria-label', '调整' + ['名称', '层级', 'Agent', '路径', '来源'][index] + '列宽');
      cell.style.position = 'relative';
      cell.appendChild(handle);
    });
    const pick = () => { state.assetSel = a; renderAssetList(); renderAssetDetail(); };
    row.onclick = pick;
    row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
    rows.appendChild(row);
  });
  applyAssetCols();
  bindBodyColumnResizers();
}
function renderAssetDetail(){
  const box = $('#detail');
  box.innerHTML = '';
  const a = state.assetSel;
  if (!a) { box.appendChild(el('div', 'empty', '左侧选择一个统一资产查看类型、来源、权限与健康信息。')); return; }
  const back = el('div', 'toolbar');
  const backBtn = el('button', null, '← 返回 Skill 安装与操作记录');
  backBtn.onclick = () => { state.assetSel = null; render(); };
  back.appendChild(backBtn);
  box.appendChild(back);
  const h = el('h3');
  h.appendChild(document.createTextNode(a.name + ' '));
  h.appendChild(el('span', 'badge type', assetTypeLabel(a.type)));
  box.appendChild(h);
  const dl = el('dl');
  detailPair(dl, '类型', assetTypeLabel(a.type));
  detailPair(dl, '层级', layerName(a.layer) + (a.category ? ' / ' + a.category : '') + (a.bot ? ' / ' + a.bot : '') + (a.project ? ' / ' + a.project : ''));
  detailPair(dl, 'Agent', (a.agents || []).join('，') || '未知 / 无投影');
  detailPair(dl, '来源', a.source || '未知');
  if (a.source_name) detailPair(dl, '来源来源', a.source_name);
  detailPair(dl, '来源地址', a.source_url || '未知 / 不适用');
  detailPair(dl, '版本', a.version || '未知');
  detailPair(dl, '更新状态', updateStatusLabel(a.update_status));
  detailPair(dl, '权限', (a.permissions || []).length ? a.permissions.join('，') : '未知 / 未声明');
  detailPair(dl, '启用', a.enabled === false ? '否 / 失效' : a.enabled === true ? '是' : '未知');
  detailPair(dl, '路径', a.path || '');
  detailPair(dl, '真身', a.real_path || '（无法解析）');
  if (a.transport) detailPair(dl, '传输/形态', a.transport);
  if (a.command) detailPair(dl, '命令摘要', a.command);
  if (a.endpoint) detailPair(dl, '端点（脱敏）', a.endpoint);
  if (a.events && a.events.length) detailPair(dl, '事件', a.events.join('，'));
  if (a.credentials_present) detailPair(dl, '凭据', '配置声明了凭据/密钥（值未读取、未展示）');
  if (a.provider_name) detailPair(dl, 'Provider', a.provider_name);
  if (a.source_scope) detailPair(dl, '配置范围', a.source_scope);
  detailPair(dl, '归并键', a.merge_key || '');
  if (a.referenced_by && a.referenced_by.length) detailPair(dl, '被引用', a.referenced_by.join('，'));
  box.appendChild(dl);
  const health = el('div');
  health.appendChild(el('div', 'meta', '健康 / 审计（只读）'));
  if (!(a.health || []).length) health.appendChild(el('div', 'empty', '无健康告警'));
  (a.health || []).forEach(f => {
    const item = el('div', 'anom ' + (f.severity === 'error' ? 'check' : 'info'));
    item.appendChild(el('span', 'sc', String(f.severity || '').toUpperCase()));
    item.appendChild(el('span', 'sc', f.category || ''));
    item.appendChild(document.createTextNode(f.message || ''));
    if (f.evidence) item.appendChild(el('div', 'meta', f.evidence));
    health.appendChild(item);
  });
  box.appendChild(health);
  if (a.description) { box.appendChild(el('div', 'meta', '描述')); box.appendChild(el('pre', null, a.description)); }
  if (a.preview) { box.appendChild(el('div', 'meta', 'SKILL.md 预览')); box.appendChild(el('pre', null, a.preview)); }
  renderTranslationSupplement(box, a);
  if (a.type === 'skill') {
    renderAssetOps(box, a);
  } else {
    box.appendChild(el('div', 'meta', '只读视图：MCP/Plugin/Hook/CLI 写入语义未充分验证（D2/D4），仅只读预览；敏感环境变量与请求头值未进入模型。'));
  }
}
function opsTargetFor(a) {
  const target = {layer:a.layer, category:a.category || undefined, bot:a.bot || undefined, project:(a.project_root || a.project) || undefined, name:a.name};
  if (a.type === 'skill' && a.layer === 'project' && a.project_root) target.project = a.project_root;
  return target;
}
function isWritableSkillAsset(a) {
  if (!a || a.type !== 'skill') return false;
  if (a.kind === 'symlink' || (a.real_path && a.path && a.real_path !== a.path)) return false;
  if (a.layer === 'public') return ['external','general','scenario','learned'].includes(a.category || '');
  if (a.layer === 'bot') return !!(a.bot && a.name);
  if (a.layer === 'project') return !!(a.project_root && a.name);
  return false;
}
function formatOpsPlan(plan) {
  const p = plan || {};
  const preview = p.preview || {};
  const target = preview.target || p.target || {};
  const source = preview.source || p.source || {};
  const changes = preview.changes || p.changes || {};
  const backup = preview.backup || p.backup || {};
  const rollback = preview.rollback || p.rollback || {};
  const version = preview.version || p.version || {};
  const risks = preview.risks || p.risks || [];
  const warnings = p.warnings || [];
  const lines = [
    '动作：' + (p.action || '?') + ' / 类型：' + (p.asset_type || 'skill'),
    '名称：' + (p.name || '?'),
    '目标层级：' + [target.layer, target.category, target.bot, target.project].filter(Boolean).join(' / '),
    '写入/删除路径：' + (target.path || '不适用'),
    '允许根：' + (target.root || '未知'),
    '来源：' + (source.type || '未知') + (source.provider ? ' / ' + source.provider : '') + (source.repo ? ' / ' + source.repo : '') + (source.path || source.repo_path ? ' / ' + (source.path || source.repo_path) : ''),
    '来源 URL（脱敏）：' + (source.source_url || '不适用'),
    '版本/commit：' + (version.commit || source.commit || '未知') + (version.ref ? ' @ ' + version.ref : ''),
    'tree_hash：' + [version.tree_hash || (p.after && p.after.tree_hash) || '未知', (p.before && p.before.tree_hash) ? '← 当前 ' + p.before.tree_hash : ''].filter(Boolean).join(' '),
    '文件数 / 大小：' + (p.file_count || 0) + ' 个 / ' + fmtBytes(p.total_size || 0),
    '变化：新增 ' + ((changes.added || []).length) + '，修改 ' + ((changes.modified || []).length) + '，删除 ' + ((changes.removed || []).length),
    '备份位置：' + (backup.backup_path || backup.planned_dir || '操作前无目录，无旧版本备份'),
    '回滚动作：' + (rollback.description || rollback.action || '不适用'),
    '风险：' + ((risks || []).join('，') || '无'),
    '提示：' + ((warnings || []).join('；') || '无'),
  ];
  if (!p.supported) lines.push('不支持：' + (p.blocked_reason || '该类型仅只读预览'));
  if (p.blocked_reason) lines.push('阻断原因：' + p.blocked_reason);
  (changes.added || []).slice(0, 40).forEach(x => lines.push('  + ' + x));
  (changes.modified || []).slice(0, 40).forEach(x => lines.push('  ~ ' + x));
  (changes.removed || []).slice(0, 40).forEach(x => lines.push('  - ' + x));
  if (p.plan_id) lines.push('plan_id：' + p.plan_id);
  if (p.expires_at) lines.push('确认有效期至：' + p.expires_at);
  return lines.join('\n');
}
function showOpsPreviewModal(title, plan, execPayload, onDone) {
  if (!plan || !plan.ok) {
    showMessageModal(title + ' · 计划失败', (plan && (plan.error || JSON.stringify(plan))) || '未知错误');
    return;
  }
  const pre = el('pre', 'wide', formatOpsPlan(plan));
  const cancel = el('button', null, '取消');
  const confirm = el('button', 'primary', '明确确认并执行');
  confirm.disabled = !(plan.can_execute && plan.plan_id && plan.confirm_token && WRITE_TOKEN);
  const wrap = el('div');
  wrap.appendChild(pre);
  wrap.appendChild(el('div', 'meta', '预览阶段没有落盘；点击确认后才会校验目标漂移、备份并执行。'));
  const modal = showModal(title + ' · 写入预览', wrap, [cancel, confirm]);
  cancel.onclick = () => modal.close();
  confirm.onclick = async () => {
    confirm.disabled = true; cancel.disabled = true; confirm.textContent = '执行中…';
    const res = await writeApi('/api/ops/execute', Object.assign({}, execPayload, {confirm:true, plan_id:plan.plan_id, confirm_token:plan.confirm_token}));
    modal.close();
    showResultModal(title + ' · 执行结果', res);
    if (res.ok) {
      try { state.data = await load(true); } catch(e) {}
      try { state.opsRecords = null; } catch(e) {}
      if (state.assetSel) {
        const fresh = (state.data.assets || []).find(x => x.id === state.assetSel.id);
        if (fresh) state.assetSel = fresh;
      }
      render();
      if (onDone) onDone(res);
    }
  };
}
async function planOpsAndPreview(title, payload) {
  if (STATIC) { showMessageModal(title, '静态快照不支持写操作'); return; }
  if (!WRITE_TOKEN) { showMessageModal(title, '当前页面没有写 token，写操作已禁用'); return; }
  const res = await writeApi('/api/ops/plan', payload);
  showOpsPreviewModal(title, res.data, payload);
}
function renderAssetOps(box, a) {
  const section = el('div', 'mk-form');
  section.appendChild(el('div', 'meta', '受控写入（所有动作先预览，明确确认后执行；写入前自动备份，失败自动回滚）'));
  if (!isWritableSkillAsset(a)) {
    section.appendChild(el('div', 'empty', '该 Skill 条目不是可直接写入的实体（可能为软链、池顶层或客户端投影），仅展示只读信息。'));
    box.appendChild(section);
    return;
  }
  const status = el('span', 'meta', STATIC ? '静态快照：写操作已禁用' : (!WRITE_TOKEN ? '无写 token：写操作已禁用' : ''));
  section.appendChild(status);
  const local = el('input'); local.type = 'text'; local.placeholder = '本地源目录绝对路径（含 SKILL.md）';
  local.id = 'opsUpdateLocal';
  const git = el('input'); git.type = 'text'; git.placeholder = '本地 Git 仓库绝对路径（可选）';
  git.id = 'opsUpdateGit';
  const gitsub = el('input'); gitsub.type = 'text'; gitsub.placeholder = 'Git 子目录（如 skills/foo，可选）';
  gitsub.id = 'opsUpdateGitSub';
  const gitref = el('input'); gitref.type = 'text'; gitref.value = 'HEAD';
  gitref.id = 'opsUpdateGitRef';
  const prov = el('select'); ['skills.sh', 'anthropics'].forEach(v => { const o = el('option', null, v); o.value = v; prov.appendChild(o); });
  prov.id = 'opsUpdateProvider';
  const repo = el('input'); repo.type = 'text'; repo.placeholder = 'repo（skills.sh 必填：owner/repo；anthropics 可留空）';
  repo.id = 'opsUpdateRepo';
  const sid = el('input'); sid.type = 'text'; sid.placeholder = 'skill_id（默认当前 Skill 名称）'; sid.value = a.name;
  sid.id = 'opsUpdateSkillId';
  const allow = el('input'); allow.type = 'checkbox'; allow.id = 'opsUpdateAllowLocal';
  const allowWrap = el('div'); allowWrap.appendChild(allow); allowWrap.appendChild(document.createTextNode(' 我已核对预览，允许覆盖本地有改动的目标（旧版本仍先备份）'));
  const gf = (label, node) => { const f = el('div', 'mk-field'); f.appendChild(el('label', null, label)); f.appendChild(node); section.appendChild(f); };
  gf('更新来源', local);
  gf('Git 仓库', git);
  gf('Git 子路径', gitsub);
  gf('Git ref', gitref);
  gf('Marketplace', prov);
  gf('Marketplace repo', repo);
  gf('Marketplace skill_id', sid);
  gf('允许覆盖本地改动', allowWrap);
  const bar = el('div', 'toolbar');
  const updateBtn = el('button', 'primary', '预览更新计划…');
  const unBtn = el('button', 'danger', '预览卸载计划…');
  updateBtn.disabled = !WRITE_TOKEN; unBtn.disabled = !WRITE_TOKEN;
  bar.appendChild(updateBtn); bar.appendChild(unBtn);
  section.appendChild(bar);
  const hint = el('div', 'meta', '更新默认拒绝覆盖本地已改动；卸载只删除该 Skill 目录，不自动改客户端软链。');
  section.appendChild(hint);
  updateBtn.onclick = () => {
    const src = local.value.trim()
      ? {type:'local_path', path:local.value.trim()}
      : (git.value.trim()
        ? {type:'git', repo_path:git.value.trim(), subpath:gitsub.value.trim() || undefined, ref:gitref.value.trim() || 'HEAD'}
        : {type:'marketplace', provider:prov.value, repo:repo.value.trim() || undefined, skill_id:sid.value.trim() || a.name});
    planOpsAndPreview('更新 ' + a.name, {action:'update', asset_type:'skill', key:a.path, target:opsTargetFor(a), source:src, allow_local_modified:allow.checked});
  };
  unBtn.onclick = () => {
    planOpsAndPreview('卸载 ' + a.name, {action:'uninstall', asset_type:'skill', key:a.path, target:opsTargetFor(a)});
  };
  box.appendChild(section);
}
function renderOpsInstallForm(box, group) {
  const section = el('div', 'mk-form');
  section.appendChild(el('div', 'meta', '受控安装（本地路径 / 本地 Git / Marketplace；先 dry-run 预览，再明确确认）'));
  if (STATIC) { section.appendChild(el('div', 'empty', '静态快照不支持写操作。')); box.appendChild(section); return; }
  const kind = el('select');
  kind.id = 'opsInstallKind';
  [['local_path','本地路径'],['git','本地 Git 仓库'],['marketplace','Marketplace（skills.sh / anthropics）']].forEach(([v,label]) => { const o = el('option', null, label); o.value = v; kind.appendChild(o); });
  const pathIn = el('input'); pathIn.type = 'text'; pathIn.placeholder = '本地源目录或 Git 仓库绝对路径';
  pathIn.id = 'opsInstallPath';
  const subIn = el('input'); subIn.type = 'text'; subIn.placeholder = 'Git 子路径（可选）';
  subIn.id = 'opsInstallSubpath';
  const refIn = el('input'); refIn.type = 'text'; refIn.value = 'HEAD';
  refIn.id = 'opsInstallRef';
  const provIn = el('select'); ['skills.sh','anthropics'].forEach(v => { const o = el('option', null, v); o.value = v; provIn.appendChild(o); });
  provIn.id = 'opsInstallProvider';
  const repoIn = el('input'); repoIn.type = 'text'; repoIn.placeholder = 'repo（skills.sh: owner/repo；anthropics 可留空）';
  repoIn.id = 'opsInstallRepo';
  const sidIn = el('input'); sidIn.type = 'text'; sidIn.placeholder = 'skill_id';
  sidIn.id = 'opsInstallSkillId';
  const nameIn = el('input'); nameIn.type = 'text'; nameIn.placeholder = '目标名称（默认读取 SKILL.md name）';
  nameIn.id = 'opsInstallName';
  const destSel = el('select');
  destSel.id = 'opsInstallDest';
  [['public_general','公共池 / general'],['public_external','公共池 / external'],['public_scenario','公共池 / scenario'],['public_learned','公共池 / learned'],['project','项目根'],['bot','Bot 私有']].forEach(([v,label]) => { const o = el('option', null, label); o.value = v; destSel.appendChild(o); });
  const projIn = el('input'); projIn.type = 'text'; projIn.placeholder = '项目根绝对路径（选择项目时必填）';
  projIn.id = 'opsInstallProject';
  const botIn = el('input'); botIn.type = 'text'; botIn.placeholder = 'Bot 名称（选择 Bot 时必填）';
  botIn.id = 'opsInstallBot';
  const overwrite = el('input'); overwrite.type = 'checkbox';
  overwrite.id = 'opsInstallOverwrite';
  const owWrap = el('div'); owWrap.appendChild(overwrite); owWrap.appendChild(document.createTextNode(' 同名目标已存在时允许覆盖（先备份旧版本）'));
  const gf = (label, node) => { const f = el('div', 'mk-field'); f.appendChild(el('label', null, label)); f.appendChild(node); section.appendChild(f); };
  gf('来源类型', kind); gf('路径', pathIn); gf('Git 子路径', subIn); gf('Git ref', refIn);
  gf('Marketplace Provider', provIn); gf('repo', repoIn); gf('skill_id', sidIn); gf('目标名称', nameIn);
  gf('目标层级', destSel); gf('项目根', projIn); gf('Bot', botIn); gf('覆盖已有', owWrap);
  const updateFields = () => {
    const k = kind.value;
    const isMarket = k === 'marketplace', isGit = k === 'git';
    pathIn.parentElement.classList.toggle('hide', isMarket);
    subIn.parentElement.classList.toggle('hide', !isGit);
    refIn.parentElement.classList.toggle('hide', !isGit);
    provIn.parentElement.classList.toggle('hide', !isMarket);
    repoIn.parentElement.classList.toggle('hide', !isMarket);
    sidIn.parentElement.classList.toggle('hide', !isMarket);
    projIn.parentElement.classList.toggle('hide', destSel.value !== 'project');
    botIn.parentElement.classList.toggle('hide', destSel.value !== 'bot');
  };
  kind.onchange = updateFields; destSel.onchange = updateFields; updateFields();
  const bar = el('div', 'toolbar');
  const planBtn = el('button', 'primary', '预览安装计划…');
  planBtn.disabled = !WRITE_TOKEN;
  bar.appendChild(planBtn);
  if (!WRITE_TOKEN) bar.appendChild(el('span', 'meta', '无写 token，安装已禁用'));
  section.appendChild(bar);
  planBtn.onclick = () => {
    const target = {};
    const d = destSel.value;
    if (d.startsWith('public_')) { target.layer = 'public'; target.category = d.split('_')[1]; }
    else if (d === 'project') { target.layer = 'project'; target.project = projIn.value.trim(); }
    else { target.layer = 'bot'; target.bot = botIn.value.trim(); }
    if (nameIn.value.trim()) target.name = nameIn.value.trim();
    const payload = {action:'install', asset_type:'skill', target, overwrite:overwrite.checked};
    if (nameIn.value.trim()) payload.name = nameIn.value.trim();
    if (kind.value === 'local_path') payload.source = {type:'local_path', path:pathIn.value.trim()};
    else if (kind.value === 'git') payload.source = {type:'git', repo_path:pathIn.value.trim(), subpath:subIn.value.trim() || undefined, ref:refIn.value.trim() || 'HEAD'};
    else payload.source = {type:'marketplace', provider:provIn.value, repo:repoIn.value.trim() || undefined, skill_id:sidIn.value.trim()};
    planOpsAndPreview('安装 Skill', payload);
  };
  box.appendChild(section);
}
function renderOpsRecords(box) {
  const section = el('div', 'mk-form');
  const bar = el('div', 'toolbar');
  bar.appendChild(el('div', 'meta', '操作记录与回滚（来自 ~/orca-archives/skill-installs/）'));
  const refresh = el('button', null, '刷新记录');
  refresh.disabled = STATIC;
  bar.appendChild(refresh);
  section.appendChild(bar);
  const pre = el('pre', null, '点击记录右侧的“预览回滚”查看将恢复/删除的文件、备份与风险；确认后才执行。');
  section.appendChild(pre);
  const rows = el('div');
  section.appendChild(rows);
  box.appendChild(section);
  const renderRows = () => {
    rows.innerHTML = '';
    const data = state.opsRecords;
    if (!data) { rows.appendChild(el('div', 'empty', STATIC ? '静态快照不读取操作记录。' : '点击“刷新记录”加载操作记录。')); return; }
    if (!data.ok) { rows.appendChild(el('div', 'empty', '加载失败：' + (data.error || '未知错误'))); return; }
    const items = data.records || [];
    if (!items.length) { rows.appendChild(el('div', 'empty', '暂无操作记录')); return; }
    items.forEach(r => {
      const line = el('div', 'anom ' + (r.status === 'success' ? 'info' : 'check'));
      line.appendChild(el('span', 'sc', String(r.status || '?').toUpperCase()));
      line.appendChild(el('span', 'sc', String(r.action || '?')));
      line.appendChild(document.createTextNode((r.name || '?') + ' · ' + (r.record_id || '') + ' · ' + (r.completed_at || r.timestamp || '')));
      if (r.error) line.appendChild(el('div', 'meta', '错误：' + r.error));
      if (r.status === 'success' && r.rollback_available) {
        const rb = el('button', null, '预览回滚此操作…');
        rb.disabled = !WRITE_TOKEN;
        rb.onclick = async () => {
          if (!WRITE_TOKEN) return;
          const res = await writeApi('/api/ops/plan', {action:'rollback', asset_type:'skill', record_id:r.record_id});
          if (!res.ok || !res.data || !res.data.ok) {
            showMessageModal('回滚预览失败', (res.data && (res.data.error || JSON.stringify(res.data))) || '未知错误');
            return;
          }
          const planPre = el('pre', 'wide', formatOpsPlan(res.data));
          pre.textContent = formatOpsPlan(res.data);
          const cancel = el('button', null, '取消');
          const confirm = el('button', 'primary', '明确确认并回滚');
          confirm.disabled = !(res.data.can_execute && res.data.plan_id && res.data.confirm_token);
          const modal = showModal('回滚 ' + (r.name || '?') + ' · 预览', planPre, [cancel, confirm]);
          cancel.onclick = () => modal.close();
          confirm.onclick = async () => {
            confirm.disabled = true; cancel.disabled = true; confirm.textContent = '执行中…';
            const execRes = await writeApi('/api/ops/execute', {action:'rollback', asset_type:'skill', record_id:r.record_id, confirm:true, plan_id:res.data.plan_id, confirm_token:res.data.confirm_token});
            modal.close();
            showResultModal('回滚 ' + (r.name || '?') + ' · 执行结果', execRes);
            if (execRes.ok) {
              state.opsRecords = null;
              try { state.data = await load(true); } catch(e) {}
              render();
            }
          };
        };
        line.appendChild(rb);
      } else {
        line.appendChild(el('div', 'meta', '该记录不可回滚（仅成功且仍有备份的操作可回滚）'));
      }
      rows.appendChild(line);
    });
  };
  refresh.onclick = async () => {
    refresh.disabled = true;
    try {
      const r = await fetch('/api/ops/records?limit=50');
      state.opsRecords = await r.json();
    } catch (e) { state.opsRecords = {ok:false, error:e.message}; }
    refresh.disabled = false;
    renderRows();
  };
  if (!STATIC && !state.opsRecords) {
    fetch('/api/ops/records?limit=50').then(r => r.json()).then(j => { state.opsRecords = j; renderRows(); }).catch(e => { state.opsRecords = {ok:false, error:e.message}; renderRows(); });
  } else {
    renderRows();
  }
}
function sourceCategoryLabel(c){ return ({local_source:'本地来源',bot_root:'Bot 根',project_root:'项目根',client_root:'客户端投影根',asset_config:'资产配置',market_index:'市场索引',market_provider:'市场 Provider'})[c] || c || '?'; }
function sourceStatusLabel(s){ return ({available:'可用',missing:'缺失',unverified:'未验证',error:'错误'})[s] || s || '?'; }
function visibleSources(){
  const all = (state.data && state.data.sources) || [];
  const f = state.sourceFilters;
  const q = state.q.trim().toLowerCase();
  return all.filter(s => {
    if (f.category !== 'all' && s.category !== f.category) return false;
    if (f.status !== 'all' && s.status !== f.status) return false;
    if (!q) return true;
    const hay = [s.id, s.name, s.provider, s.address, s.origin, s.detail, s.error, s.category, s.local_path].join(' ').toLowerCase();
    return hay.indexOf(q) >= 0;
  });
}
function renderSourceNav(){
  const nav = $('#nav'), all = (state.data && state.data.sources) || [];
  nav.innerHTML = '';
  nav.appendChild(el('h2', null, '来源总览'));
  nav.appendChild(mkNavLink('全部来源', state.sourceFilters.category === 'all', () => { state.sourceFilters.category = 'all'; state.sourceSel = null; render(); }, all.length));
  const cats = [...new Set(all.map(s => s.category))];
  cats.forEach(c => nav.appendChild(mkNavLink(sourceCategoryLabel(c), state.sourceFilters.category === c, () => { state.sourceFilters.category = c; state.sourceSel = null; render(); }, all.filter(s => s.category === c).length)));
  nav.appendChild(el('h2', null, 'Provider / Adapter'));
  nav.appendChild(el('div', 'meta', 'Providers：' + ((state.data.providers || []).map(p => p.id).join('，') || '无')));
  nav.appendChild(el('div', 'meta', 'Adapters：' + ((state.data.adapters || []).map(a => a.id + (a.capabilities && a.capabilities.supported === false ? '（未支持）' : '')).join('，') || '无')));
  if ((state.data.warnings || []).length) {
    nav.appendChild(el('h2', null, '降级提示'));
    (state.data.warnings || []).forEach(w => nav.appendChild(el('div', 'anom info', String(w))));
  }
}
function renderSourceList(){
  const rows = $('#rows');
  rows.innerHTML = '';
  document.querySelectorAll('.filter-row').forEach(n => n.classList.add('hide'));
  $('#sourceFilters').classList.remove('hide');
  const f = state.sourceFilters;
  const cs = $('#sourceCategory'), ss = $('#sourceStatus');
  if (cs) cs.value = f.category;
  if (ss) ss.value = f.status;
  const list = visibleSources();
  const stats = $('#stats'); stats.textContent = '';
  stats.appendChild(el('b', null, String(list.length)));
  stats.appendChild(document.createTextNode(' / ' + ((state.data.sources || []).length) + ' 个来源 · 本阶段只读本地元数据，不发起网络请求'));
  if (!list.length) { rows.appendChild(el('div', 'empty', '没有匹配的来源')); return; }
  list.forEach(s => {
    const row = el('div', 'row source' + (state.sourceSel && state.sourceSel.id === s.id ? ' on' : ''));
    row.tabIndex = 0;
    row.appendChild(el('div', 'nm', s.name || s.id));
    row.appendChild(el('div', null, sourceCategoryLabel(s.category)));
    row.appendChild(el('div', null, (() => { const p = el('span', 'pill ' + (s.status === 'available' ? 'ok' : s.status === 'error' ? 'bad' : 'warn'), sourceStatusLabel(s.status)); return p; })()));
    const ad = el('div', 'pth', s.address || '');
    ad.title = s.address || '';
    row.appendChild(ad);
    row.appendChild(el('div', 'meta', s.skill_count == null ? '—' : String(s.skill_count)));
    const pick = () => { state.sourceSel = s; renderSourceList(); renderSourceDetail(); };
    row.onclick = pick;
    row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
    rows.appendChild(row);
  });
}
function renderSourceDetail(){
  const box = $('#detail');
  box.innerHTML = '';
  const s = state.sourceSel;
  if (!s) { box.appendChild(el('div', 'empty', '左侧选择一个来源查看脱敏地址、Provider 能力与降级信息。')); return; }
  box.appendChild(el('h3', null, s.name || s.id));
  const dl = el('dl');
  detailPair(dl, '分类', sourceCategoryLabel(s.category));
  detailPair(dl, 'Provider', s.provider || '未知');
  detailPair(dl, '状态', sourceStatusLabel(s.status));
  detailPair(dl, '地址（脱敏）', s.address || '');
  detailPair(dl, '来源模块', s.origin || '');
  detailPair(dl, '条目数', s.skill_count == null ? '未知' : String(s.skill_count));
  if (s.provider_configurable) detailPair(dl, '可配置', '是（本地配置文件配置后仍需人工验证，不发起网络请求）');
  if (s.detail) detailPair(dl, '说明', s.detail);
  if (s.error) detailPair(dl, '错误', s.error);
  if (s.redacted) detailPair(dl, '脱敏', (s.redactions || []).join('，') || '已移除敏感段');
  detailPair(dl, '能力', JSON.stringify(s.capabilities || {}, null, 1));
  box.appendChild(dl);
  if (s.local_path) { box.appendChild(el('div', 'meta', '本地路径')); box.appendChild(el('pre', null, s.local_path)); }
  box.appendChild(el('div', 'meta', '原始凭据、token 与 userinfo 不进入领域模型、页面、API 或导出。'));
}
function renderAssetsTab(){
  renderAssetNav();
  $('#listbar').classList.remove('hide');
  $('#sort').classList.remove('hide');
  $('#marketView').classList.add('hide');
  renderAssetList();
  renderAssetDetail();
  renderOpsSidePanel();
}
function renderOpsSidePanel(){
  const box = $('#detail');
  if (state.assetSel || state.tab !== 'assets') return;
  box.innerHTML = '';
  box.appendChild(el('h3', null, 'Skill 安装'));
  renderOpsInstallForm(box);
  renderOpsRecords(box);
}
function renderSourcesTab(){
  renderSourceNav();
  $('#listbar').classList.remove('hide');
  $('#sort').classList.add('hide');
  $('#marketView').classList.add('hide');
  renderSourceList();
  renderSourceDetail();
}

function fmtBytes(n){
  n = Number(n||0);
  if (n < 1024) return n + ' B';
  if (n < 1024*1024) return (n/1024).toFixed(1) + ' KB';
  return (n/1024/1024).toFixed(2) + ' MB';
}
function shortSha(v){ return v ? String(v).slice(0,10) : '—'; }
function statusLabel(s){
  return ({update_available:'有更新', up_to_date:'已最新', unknown_source:'来源未知', error:'错误', missing:'缺失'})[s] || s || '?';
}
function statusClass(s){
  return s === 'update_available' ? 'warn' : s === 'up_to_date' ? 'ok' : s === 'error' || s === 'missing' ? 'bad' : '';
}
async function writeApi(path, body){
  try {
    const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json','X-SkillManage-Token':WRITE_TOKEN}, body:JSON.stringify(body)});
    let j;
    try { j = await r.json(); } catch(e) { j = {ok:false, error:'HTTP ' + r.status + ' 非 JSON 响应'}; }
    if (!r.ok && j.ok === undefined) j.ok = false;
    if (!r.ok && !j.error) j.error = 'HTTP ' + r.status;
    return {status:r.status, ok: r.ok && j.ok !== false, data:j};
  } catch(e) {
    return {status:0, ok:false, data:{ok:false, error:'网络错误：' + e.message}};
  }
}
function showModal(title, contentNode, buttons){
  const overlay = el('div', 'modal');
  const panel = el('div', 'modal-panel');
  panel.appendChild(el('h3', null, title));
  panel.appendChild(contentNode);
  const actions = el('div', 'modal-actions');
  (buttons || []).forEach(b => actions.appendChild(b));
  panel.appendChild(actions);
  overlay.appendChild(panel);
  document.body.appendChild(overlay);
  return {overlay, close(){ try { overlay.remove(); } catch(e) {} }};
}
function showMessageModal(title, message){
  const pre = el('pre', 'wide', message);
  const close = el('button', 'primary', '关闭');
  const m = showModal(title, pre, [close]);
  close.onclick = () => m.close();
}
function showResultModal(title, res){
  const ok = !!(res && res.ok);
  const wrap = el('div');
  wrap.appendChild(el('div', ok ? 'result-ok' : 'result-bad', ok ? '操作成功' : '操作失败（详见下方结果对象与回滚日志）'));
  const text = JSON.stringify((res && res.data) || res, null, 1);
  const pre = el('pre', 'wide', text.length > 24000 ? text.slice(0, 24000) + '\n…（已截断）' : text);
  wrap.appendChild(pre);
  const close = el('button', 'primary', '关闭');
  const m = showModal(title, wrap, [close]);
  close.onclick = () => m.close();
}
function formatPlan(plan){
  const L = [];
  L.push('动作：' + plan.action);
  if (plan.action === 'install') {
    L.push('名称：' + plan.name);
    L.push('来源：' + plan.provider + ' / ' + plan.repo + ' / ' + plan.skill_id + '（repo 内路径 ' + plan.source_prefix + '）');
    L.push('来源 URL：' + plan.source_url);
    L.push('commit：' + plan.commit);
    L.push('目标层级：' + plan.target.layer + (plan.target.category ? ' / ' + plan.target.category : '') + (plan.target.bot ? ' / ' + plan.target.bot : '') + (plan.target.project ? ' / ' + plan.target.project : ''));
    L.push('写入路径：' + plan.target.path);
    L.push('目标当前存在：' + (plan.exists ? '是' : '否') + '；覆盖已有：' + (plan.overwrite ? '是（先备份旧版本）' : '否'));
    L.push('文件数：' + plan.file_count + '，总大小：' + fmtBytes(plan.total_size));
    L.push('tree_hash：' + plan.tree_hash);
    L.push('备份归档根：' + plan.archive_root + '/<timestamp>-' + plan.name + '/');
    (plan.warnings || []).forEach(w => L.push('提示：' + w));
    L.push('');
    L.push('将写入的文件：');
    (plan.files || []).slice(0, 200).forEach(f => L.push('  ' + f.path + '  (' + f.size + ' B, sha256 ' + String(f.sha256).slice(0,12) + '…)'));
    if ((plan.files || []).length > 200) L.push('  … 其余 ' + (plan.files.length - 200) + ' 个文件');
  } else if (plan.action === 'uninstall') {
    L.push('名称：' + plan.name);
    L.push('目标层级：' + plan.target.layer + (plan.target.category ? ' / ' + plan.target.category : '') + (plan.target.bot ? ' / ' + plan.target.bot : '') + (plan.target.project ? ' / ' + plan.target.project : ''));
    L.push('将删除路径：' + plan.target.path);
    L.push('文件数：' + plan.file_count + '，总大小：' + fmtBytes(plan.total_size));
    L.push('删除前先备份到：' + plan.archive_root + '/<timestamp>-' + plan.name + '/backup/');
    (plan.warnings || []).forEach(w => L.push('提示：' + w));
    L.push('');
    L.push('将备份并删除的文件：');
    (plan.files || []).slice(0, 200).forEach(f => L.push('  ' + f.path + '  (' + f.size + ' B)'));
    if ((plan.files || []).length > 200) L.push('  … 其余 ' + (plan.files.length - 200) + ' 个文件');
  } else if (plan.action === 'update') {
    L.push('共 ' + plan.items.length + ' 个已装条目；其中可更新 ' + plan.executable_keys.length + ' 个，其余跳过。');
    plan.items.forEach(it => {
      L.push('  - ' + it.name + ' [' + statusLabel(it.status) + '] ' + it.path);
      if (it.installed_commit || it.latest_commit) L.push('      commit ' + shortSha(it.installed_commit) + ' → ' + shortSha(it.latest_commit));
      if (it.local_modified) L.push('      注意：本机文件与安装时 hash 不一致（本地有改动），更新会覆盖，旧版本先备份');
      if (it.changed) L.push('      变化：新增 ' + (it.changed.added||[]).length + '，修改 ' + (it.changed.modified||[]).length + '，删除 ' + (it.changed.removed||[]).length);
      if (it.note) L.push('      说明：' + it.note);
      if (it.error) L.push('      错误：' + it.error);
    });
    L.push('');
    L.push('每个待更新 skill 会先备份到 ' + '~/orca-archives/skill-installs/<timestamp>-<name>/' + '，再覆盖并校验；单项失败自动回滚。');
    (plan.warnings || []).forEach(w => L.push('提示：' + w));
  }
  L.push('');
  L.push('plan_id：' + plan.plan_id);
  return L.join('\n');
}
function showPlanModal(title, plan, execPath, execBody, afterDone){
  const pre = el('pre', 'wide', formatPlan(plan));
  pre.style.maxHeight = '56vh';
  const cancel = el('button', null, '取消');
  const ok = el('button', 'primary', '确认执行');
  const m = showModal(title, pre, [cancel, ok]);
  cancel.onclick = () => m.close();
  ok.onclick = async () => {
    ok.disabled = true; cancel.disabled = true; ok.textContent = '执行中…';
    const res = await writeApi(execPath, execBody);
    m.close();
    showResultModal(title + ' · 结果', res);
    if (afterDone) afterDone(res);
  };
}
async function runPlan(title, planPayload, execPath, afterDone){
  const r = await writeApi('/api/market/plan', planPayload);
  if (!r.ok) {
    showMessageModal(title + ' · 计划失败', (r.data && (r.data.error || JSON.stringify(r.data))) || ('HTTP ' + r.status));
    return;
  }
  const plan = r.data;
  const execBody = Object.assign({}, planPayload, {plan_id: plan.plan_id});
  showPlanModal(title + ' · 确认计划', plan, execPath, execBody, afterDone);
}
async function refreshAfterWrite(){
  try { state.data = await load(true); } catch(e) {}
  if (state.market.scope === 'updates' || state.market.updates) { loadUpdates(false); }
  loadMarket(false);
}
function mkNavLink(label, on, onclick, count){
  const a = el('a', on ? 'on' : '');
  a.appendChild(el('span', null, label));
  if (count !== undefined && count !== null) a.appendChild(el('span', 'n', String(count)));
  a.tabIndex = 0;
  a.onclick = onclick;
  a.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onclick(); } };
  return a;
}
function setMarketSource(source){
  const m = state.market;
  if (m.source === source && m.scope === 'source') return;
  m.providerScope = 'legacy';
  m.source = source; m.scope = 'source'; m.items = []; m.meta = null; m.loaded = false;
  m.error = null; m.selected = null; m.detail = null;
  renderMarket();
}
function setMarketScope(scope){
  const m = state.market;
  m.providerScope = 'legacy';
  m.scope = scope; m.selected = null; m.detail = null;
  renderMarket();
}
async function loadMarket(force){
  const m = state.market;
  if (m.loading) return;
  m.loading = true; m.error = null;
  const q = new URLSearchParams({source:m.source, view:m.view, refresh: force ? '1' : '0', limit:'600'});
  try {
    const r = await fetch('/api/market?' + q.toString());
    const j = await r.json();
    if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
    m.items = j.items || []; m.meta = j; m.loaded = true;
  } catch(e) {
    m.error = e.message; m.items = []; m.loaded = true;
  } finally {
    m.loading = false;
    if (state.tab === 'market') renderMarket();
  }
}
async function loadUpdates(force){
  const m = state.market;
  if (m.updatesLoading) return;
  m.updatesLoading = true; m.updatesError = null;
  if (state.tab === 'market') renderMarketList();
  try {
    const r = await fetch('/api/market/updates' + (force ? '?refresh=1' : ''));
    const j = await r.json();
    if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
    m.updates = j;
  } catch(e) {
    m.updatesError = e.message;
  } finally {
    m.updatesLoading = false;
    if (state.tab === 'market') renderMarket();
  }
}
function ensureMarket(){
  const m = state.market;
  if (STATIC) return;
  if (!m.status && !m.statusLoading && !m.statusError) {
    m.statusLoading = true;
    fetch('/api/market/status').then(r => r.json()).then(j => {
      m.status = j; m.statusLoading = false; m.statusError = j.ok === false ? (j.error || 'status failed') : null;
      if (state.tab === 'market') renderMarket();
    }).catch(e => { m.statusError = e.message; m.statusLoading = false; if (state.tab === 'market') renderMarket(); });
  }
  if (m.scope === 'source' && !m.loaded && !m.loading && !m.error) { loadMarket(false); }
  if (m.scope === 'updates' && m.updates === null && !m.updatesLoading && !m.updatesError) { loadUpdates(false); }
  if (m.providerScope === 'unified' || m.providerScope === 'unified_updates') {
    ensureProviders();
  }
}

async function ensureProviders(force){
  const m = state.market;
  if (STATIC) return;
  if (!force && m.providers) return;
  if (m.providerLoading) return;
  m.providerLoading = true;
  m.providerError = null;
  try {
    const r = await fetch('/api/providers' + (force ? '?refresh=1' : ''));
    const j = await r.json();
    if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
    m.providers = j.providers || [];
  } catch(e) {
    m.providerError = e.message;
    m.providers = [];
  } finally {
    m.providerLoading = false;
    if (state.tab === 'market' && m.providerScope === 'unified') renderMarket();
  }
}
async function loadProviderBrowse(providerId, force){
  const m = state.market;
  m.providerScope = 'unified';
  m.providerLoading = true;
  m.providerError = null;
  m.providerSelected = null;
  m.providerDetail = null;
  if (state.tab === 'market') renderMarket();
  const q = new URLSearchParams({provider: providerId, refresh: force ? '1' : '0', limit: '600'});
  try {
    const r = await fetch('/api/provider/browse?' + q.toString());
    const j = await r.json();
    m.providerMeta = j;
    m.providerItems = (j.ok === false) ? [] : (j.items || []);
    if (j.ok === false) m.providerError = j.error || '浏览失败';
  } catch(e) {
    m.providerError = e.message;
    m.providerItems = [];
    m.providerMeta = null;
  } finally {
    m.providerLoading = false;
    if (state.tab === 'market') renderMarket();
  }
}
async function loadProviderUpdates(force){
  const m = state.market;
  m.providerUpdatesLoading = true;
  m.providerUpdatesError = null;
  try {
    const r = await fetch('/api/provider/updates?provider=all' + (force ? '&refresh=1' : ''));
    const j = await r.json();
    if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
    m.providerUpdates = j;
  } catch(e) {
    m.providerUpdatesError = e.message;
  } finally {
    m.providerUpdatesLoading = false;
    if (state.tab === 'market' && m.scope === 'unified_updates') renderMarket();
  }
}
function renderMarketNav(){
  const m = state.market, nav = $('#nav');
  nav.innerHTML = '';
  nav.appendChild(el('h2', null, '统一 Provider'));
  const providers = m.providers || [];
  if (!providers.length) {
    nav.appendChild(el('div', 'empty', m.providerLoading ? '加载中…' : (m.providerError || '暂无 Provider')));
    if (!m.providerLoading && !m.providerError && !STATIC) ensureProviders();
  }
  providers.forEach(p => {
    const caps = p.capabilities || {};
    const label = p.name + (caps.browse ? '' : '（未验证/只读占位）');
    nav.appendChild(mkNavLink(label, m.providerScope === 'unified' && m.selectedProvider === p.id, () => {
      m.selectedProvider = p.id;
      loadProviderBrowse(p.id, false);
    }, caps.browse ? '' : '未验证'));
  });
  nav.appendChild(mkNavLink('统一更新候选（只读）', m.providerScope === 'unified_updates', () => {
    m.providerScope = 'unified_updates';
    m.selectedProvider = null;
    m.scope = 'unified_updates';
    if (!m.providerUpdates) loadProviderUpdates(false);
    renderMarket();
  }, m.providerUpdates ? (m.providerUpdates.items || []).length : ''));
  nav.appendChild(el('h2', null, '原市场面板'));
  nav.appendChild(el('h2', null, '市场来源'));
  nav.appendChild(mkNavLink('skills.sh 热门榜', m.scope === 'source' && m.source === 'skills.sh', () => setMarketSource('skills.sh'), m.source === 'skills.sh' && m.meta ? m.meta.total : ''));
  nav.appendChild(mkNavLink('anthropics/skills', m.scope === 'source' && m.source === 'anthropics', () => setMarketSource('anthropics'), m.source === 'anthropics' && m.meta ? m.meta.total : ''));
  nav.appendChild(el('h2', null, '已安装'));
  nav.appendChild(mkNavLink('更新 / 卸载', m.scope === 'updates', () => setMarketScope('updates'), m.updates ? m.updates.items.length : items(state.data).length));
  nav.appendChild(el('h2', null, '说明'));
  const note = el('div', 'meta');
  note.appendChild(document.createTextNode('两个来源内置。安装/更新/卸载需页面内确认，写请求带启动时随机 token 并做同源校验；所有路径经 realpath 白名单校验，写前备份到 ~/orca-archives/skill-installs/。'));
  nav.appendChild(note);
}
function marketFiltered(){
  const m = state.market;
  const q = (m.q || '').trim().toLowerCase();
  if (!q) return m.items || [];
  return (m.items || []).filter(it => {
    const hay = [it.name, it.skill_id, it.source, it.repo, it.description, it.path, it.provider].join(' ').toLowerCase();
    return hay.indexOf(q) >= 0;
  });
}
function selectMarketItem(item){
  const m = state.market;
  m.selected = item;
  m.detail = {loading:true, id:item.id};
  renderMarketList();
  renderMarketDetail();
  const params = new URLSearchParams({source:item.provider || m.source, name: item.skill_id || item.name, repo: item.repo || ''});
  fetch('/api/market/detail?' + params.toString()).then(async r => {
    let j; try { j = await r.json(); } catch(e) { j = {ok:false, error:'HTTP ' + r.status}; }
    if (m.selected === item) { m.detail = {id:item.id, status:r.status, data:j}; renderMarketDetail(); }
  }).catch(e => { if (m.selected === item) { m.detail = {id:item.id, status:0, data:{ok:false, error:e.message}}; renderMarketDetail(); } });
}
function renderMarketList(){
  if (STATIC) return;
  const m = state.market, rows = $('#rows');
  rows.innerHTML = '';
  if (m.providerScope === 'unified_updates') {
    renderUnifiedUpdates();
    return;
  }
  if (m.providerScope === 'unified') {
    renderUnifiedProviderList();
    return;
  }
  if (m.scope === 'updates') {
    const bar = el('div', 'toolbar');
    const check = el('button', null, '检查更新');
    check.disabled = m.updatesLoading;
    const all = el('button', 'primary', '全部更新…');
    all.disabled = m.updatesLoading || !m.updates || !m.updates.items || !m.updates.items.length;
    const st = el('span', 'meta');
    bar.appendChild(check); bar.appendChild(all); bar.appendChild(st);
    rows.appendChild(bar);
    check.onclick = () => loadUpdates(true);
    all.onclick = () => runPlan('全部更新', {action:'update', all:true, refresh:true}, '/api/market/update', refreshAfterWrite);
    if (m.updatesLoading && !m.updates) { st.textContent = '检查中…（会请求 GitHub 上游，可能几秒）'; return; }
    if (m.updatesError) { rows.appendChild(el('div', 'empty', '检查更新失败：' + m.updatesError)); return; }
    if (!m.updates) { st.textContent = '加载中…'; return; }
    const sum = m.updates.summary || {};
    st.textContent = '可更新 ' + (sum.update_available||0) + ' · 已最新 ' + (sum.up_to_date||0) + ' · 来源未知 ' + (sum.unknown_source||0) + ' · 错误 ' + (sum.error||0) + ' · 缺失 ' + (sum.missing||0) + (sum.local_modified ? ' · 本地有改动 ' + sum.local_modified : '') + ' · ' + (m.updates.generated_at || '');
    if (!m.updates.items.length) { rows.appendChild(el('div', 'empty', '本机没有已安装的 Skill')); return; }
    m.updates.items.forEach(it => {
      const row = el('div', 'row' + (m.selected === it ? ' on' : ''));
      row.tabIndex = 0;
      const nm = el('div', 'nm');
      nm.appendChild(document.createTextNode(it.name || '?'));
      nm.appendChild(document.createTextNode(' '));
      if (it.local_modified) nm.appendChild(el('span', 'badge upd', '本地有改动'));
      row.appendChild(nm);
      row.appendChild(el('div', null, layerName(it.layer || '') + (it.category ? ' / ' + it.category : '') + (it.bot ? ' / ' + it.bot : '') + (it.project ? ' / ' + it.project : '')));
      const p = el('div', 'pth', it.path || '');
      p.title = it.path || '';
      row.appendChild(p);
      const right = el('div');
      right.appendChild(el('span', 'pill ' + statusClass(it.status), statusLabel(it.status)));
      right.appendChild(el('div', 'meta', shortSha(it.installed_commit) + ' → ' + shortSha(it.latest_commit)));
      row.appendChild(right);
      const pick = () => { m.selected = it; renderMarketList(); renderMarketDetail(); };
      row.onclick = pick;
      row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
      rows.appendChild(row);
    });
    return;
  }
  const mv = $('#marketView');
  if (mv) {
    mv.classList.toggle('hide', m.source !== 'skills.sh');
    if (m.source === 'skills.sh') mv.value = m.view;
  }
  const stats = $('#stats');
  stats.textContent = '';
  if (m.meta) {
    stats.appendChild(el('b', null, String(m.meta.total)));
    stats.appendChild(document.createTextNode(' 条 · 显示 ' + m.meta.shown + ' · ' + (m.meta.cached ? '缓存' : '新抓取') + (m.meta.fetched_at ? ' · ' + m.meta.fetched_at : '') + (m.meta.mode ? ' · ' + m.meta.mode : '')));
    if (m.meta.warning) stats.appendChild(document.createTextNode(' · ' + m.meta.warning));
  } else {
    stats.appendChild(document.createTextNode(m.loading ? '加载中…' : ''));
  }
  if (m.loading && !m.items.length) { rows.appendChild(el('div', 'empty', '加载市场数据中…（skills.sh 会解析首页内嵌数据，anthropics 会请求 GitHub API）')); return; }
  if (m.error) { rows.appendChild(el('div', 'empty', '加载失败：' + m.error)); return; }
  const list = marketFiltered();
  if (!list.length) { rows.appendChild(el('div', 'empty', '没有匹配的市场条目')); return; }
  list.forEach(it => {
    const row = el('div', 'row mk' + (m.selected === it ? ' on' : ''));
    row.tabIndex = 0;
    const nm = el('div', 'nm');
    nm.appendChild(document.createTextNode(it.name));
    nm.appendChild(document.createTextNode(' '));
    if (it.is_official) nm.appendChild(el('span', 'badge exc', '官方'));
    if (it.is_installed) nm.appendChild(el('span', 'badge inst', '已安装'));
    row.appendChild(nm);
    const src = el('div', null, it.repo || it.source || '');
    src.title = it.repo || it.source || '';
    row.appendChild(src);
    const heat = el('div', null, it.provider === 'skills.sh' ? ('⬇ ' + Number(it.installs||0).toLocaleString()) : (it.stars ? ('★ ' + Number(it.stars).toLocaleString()) : '—'));
    if (it.provider === 'skills.sh' && it.weekly_installs_latest) heat.title = '最近一周 ' + it.weekly_installs_latest;
    row.appendChild(heat);
    const desc = el('div', 'meta', it.description || it.path || it.install_cmd || '');
    desc.style.overflow = 'hidden'; desc.style.textOverflow = 'ellipsis'; desc.style.whiteSpace = 'nowrap';
    desc.title = it.description || it.path || '';
    row.appendChild(desc);
    const inst = el('div', 'meta');
    if (it.installed && it.installed.length) {
      inst.textContent = it.installed.map(x => x.layer + (x.category ? '/' + x.category : x.bot ? '/' + x.bot : x.project ? '/' + x.project : '')).join('，');
      inst.title = it.installed.map(x => x.path).join('\n');
    } else {
      inst.textContent = '未安装';
    }
    row.appendChild(inst);
    const pick = () => selectMarketItem(it);
    row.onclick = pick;
    row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
    rows.appendChild(row);
  });
}
function updateLayerFields(){
  const layer = ($('#mkLayer') || {}).value || 'public';
  const set = (id, show) => { const n = $(id); if (n) n.classList.toggle('hide', !show); };
  set('#mkRowCategory', layer === 'public');
  set('#mkRowBot', layer === 'bot');
  set('#mkRowProject', layer === 'project');
}
function updateCandidateLabel(s){
  return ({update_available:'有更新', up_to_date:'已最新', unknown_source:'来源未知', local_modified:'本地有改动', uncheckable:'不可检查', missing:'缺失'})[s] || s || '未知';
}
function updateCandidateClass(s){
  return ({update_available:'warn', up_to_date:'ok', local_modified:'warn', uncheckable:'bad', missing:'bad', unknown_source:''})[s] || '';
}
function renderUnifiedProviderList(){
  const m = state.market, rows = $('#rows');
  if (m.providerLoading && !m.providerItems.length) { rows.appendChild(el('div', 'empty', '加载 Provider 数据中…')); return; }
  const stats = $('#stats'); stats.textContent = '';
  if (m.providerMeta) {
    stats.appendChild(el('b', null, String(m.providerMeta.total || 0)));
    stats.appendChild(document.createTextNode(' 条 · 显示 ' + (m.providerMeta.shown || 0)
      + (m.providerMeta.cached ? ' · 缓存' : '') + (m.providerMeta.stale ? ' · 旧缓存' : '')
      + (m.providerMeta.fetched_at ? ' · ' + m.providerMeta.fetched_at : '')));
    if (m.providerMeta.warning) stats.appendChild(document.createTextNode(' · ' + m.providerMeta.warning));
  }
  if (m.providerError) { rows.appendChild(el('div', 'empty', 'Provider 加载失败：' + m.providerError)); return; }
  const q = (m.q || '').trim().toLowerCase();
  let list = m.providerItems || [];
  if (q) {
    list = list.filter(it => [it.name, it.skill_id, it.repo, it.source, it.description, it.path, it.commit, it.version].join(' ').toLowerCase().indexOf(q) >= 0);
  }
  if (!list.length) { rows.appendChild(el('div', 'empty', '没有匹配的 Provider 条目')); return; }
  list.forEach(it => {
    const row = el('div', 'row mk' + (m.providerSelected && m.providerSelected.id === it.id ? ' on' : ''));
    row.tabIndex = 0;
    const nm = el('div', 'nm');
    nm.appendChild(document.createTextNode(it.name || '?'));
    nm.appendChild(document.createTextNode(' '));
    if (it.is_official) nm.appendChild(el('span', 'badge exc', '官方'));
    if (it.is_installed) nm.appendChild(el('span', 'badge inst', '已安装'));
    row.appendChild(nm);
    row.appendChild(el('div', null, it.repo || it.source || '—'));
    row.appendChild(el('div', 'meta', it.version ? ('v' + it.version) : (it.commit ? String(it.commit).slice(0,10) : '版本未知')));
    const pth = el('div', 'pth', it.path || it.description || '');
    pth.title = it.path || it.description || '';
    row.appendChild(pth);
    row.appendChild(el('div', 'meta', it.is_installed ? '已安装' : '未安装'));
    const pick = () => {
      m.providerSelected = it;
      m.providerDetail = {loading:true, id:it.id};
      renderMarketList(); renderMarketDetail();
      const params = new URLSearchParams({provider: it.provider, skill_id: it.skill_id || it.name, repo: it.repo || ''});
      fetch('/api/provider/detail?' + params.toString()).then(async r => {
        let j; try { j = await r.json(); } catch(e) { j = {ok:false, error:'HTTP ' + r.status}; }
        if (m.providerSelected === it) { m.providerDetail = {id:it.id, status:r.status, data:j}; renderMarketDetail(); }
      }).catch(e => {
        if (m.providerSelected === it) { m.providerDetail = {id:it.id, status:0, data:{ok:false, error:e.message}}; renderMarketDetail(); }
      });
    };
    row.onclick = pick;
    row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } };
    rows.appendChild(row);
  });
}
function renderUnifiedProviderDetail(){
  const m = state.market, box = $('#detail');
  const it = m.providerSelected;
  if (!it) {
    const p = (m.providers || []).find(x => x.id === m.selectedProvider);
    box.appendChild(el('div', 'empty', p
      ? (p.name + '：' + (p.capabilities && p.capabilities.browse ? '选择左侧条目查看统一详情（来源、版本、安装状态）。' : '尚未配置或未验证真实来源；不伪造地址或数据。'))
      : '左侧选择一个 Provider 条目查看统一详情。'));
    return;
  }
  const h = el('h3');
  h.appendChild(document.createTextNode((it.name || '?') + ' '));
  if (it.is_official) h.appendChild(el('span', 'badge exc', '官方'));
  if (it.is_installed) h.appendChild(el('span', 'badge inst', '已安装'));
  box.appendChild(h);
  const dl = el('dl');
  detailPair(dl, 'Provider', it.provider || '');
  detailPair(dl, '来源', it.repo || it.source || '未知');
  detailPair(dl, 'skill_id', it.skill_id || it.name || '');
  detailPair(dl, 'repo 路径', it.path || '未知 / 不适用');
  detailPair(dl, '版本 / commit', it.version || (it.commit ? String(it.commit).slice(0,12) : '未知'));
  detailPair(dl, '更新状态', updateCandidateLabel(it.update_status));
  detailPair(dl, '安装状态', it.is_installed ? '已安装' : '未安装');
  detailPair(dl, '更新时间', it.updated_at || '未知');
  if (it.url) detailPair(dl, '链接（脱敏）', it.url);
  if (it.install_cmd) detailPair(dl, '官方 CLI', it.install_cmd);
  if (it.description) detailPair(dl, 'description', it.description);
  box.appendChild(dl);
  const det = m.providerDetail;
  if (det && det.id === it.id) {
    if (det.loading) box.appendChild(el('div', 'empty', '读取详情中…'));
    else if (!det.data || det.data.ok === false) box.appendChild(el('div', 'empty', '详情读取失败：' + ((det.data && det.data.error) || ('HTTP ' + det.status))));
    else {
      const d = det.data;
      const ddl = el('dl');
      if (d.commit) detailPair(ddl, '上游 commit', String(d.commit).slice(0,12));
      if (d.file_count) detailPair(ddl, '文件数', String(d.file_count));
      if (d.note) detailPair(ddl, '说明', d.note);
      box.appendChild(ddl);
      const content = String(d.content || d.preview || '');
      if (content) box.appendChild(el('pre', null, content.slice(0, 20000)));
    }
  }
  box.appendChild(el('div', 'meta', '只读视图：统一 Provider 不执行安装/更新/卸载；写操作仍只通过原市场面板的用户确认流程。'));
}
function renderUnifiedUpdates(){
  const m = state.market, rows = $('#rows');
  const bar = el('div', 'toolbar');
  const check = el('button', null, '检查更新候选（只读）');
  check.disabled = m.providerUpdatesLoading;
  const st = el('span', 'meta');
  bar.appendChild(check); bar.appendChild(st);
  rows.appendChild(bar);
  check.onclick = () => { m.providerUpdatesLoading = true; renderMarketList(); loadProviderUpdates(true); };
  if (m.providerUpdatesLoading && !m.providerUpdates) { st.textContent = '检查中…（本地只读；联网比较由显式刷新触发）'; return; }
  if (m.providerUpdatesError) { rows.appendChild(el('div', 'empty', '检查失败：' + m.providerUpdatesError)); return; }
  const data = m.providerUpdates;
  if (!data) { st.textContent = '点击按钮检查更新候选'; return; }
  const sum = data.summary || {};
  st.textContent = '有更新 ' + (sum.update_available||0) + ' · 已最新 ' + (sum.up_to_date||0) + ' · 本地有改动 ' + (sum.local_modified||0)
    + ' · 来源未知 ' + (sum.unknown_source||0) + ' · 不可检查 ' + (sum.uncheckable||0) + ' · 缺失 ' + (sum.missing||0);
  if (!(data.items || []).length) { rows.appendChild(el('div', 'empty', '没有可检查的已安装 Skill')); return; }
  data.items.forEach(it => {
    const row = el('div', 'row');
    row.appendChild(el('div', 'nm', it.name || '?'));
    row.appendChild(el('div', null, it.layer || ''));
    const p = el('div', 'pth', it.path || ''); p.title = it.path || '';
    row.appendChild(p);
    const right = el('div');
    right.appendChild(el('span', 'pill ' + updateCandidateClass(it.status), updateCandidateLabel(it.status)));
    right.appendChild(el('div', 'meta', it.error || it.note || ''));
    row.appendChild(right);
    rows.appendChild(row);
  });
}
function renderUnifiedUpdatesDetail(){
  const box = $('#detail');
  const data = state.market.providerUpdates;
  if (!data) { box.appendChild(el('div', 'empty', '点击“检查更新候选（只读）”查看结果。')); return; }
  box.appendChild(el('h3', null, '统一更新候选'));
  const dl = el('dl');
  detailPair(dl, '生成时间', data.generated_at || '未知');
  detailPair(dl, '只读', data.read_only ? '是' : '否');
  detailPair(dl, '自动应用', data.auto_apply ? '是' : '否');
  detailPair(dl, '来源统计', JSON.stringify(data.summary || {}, null, 1));
  box.appendChild(dl);
  const pre = el('pre', null, JSON.stringify(data.providers || [], null, 2));
  box.appendChild(pre);
  box.appendChild(el('div', 'meta', '更新候选只读生成，不会修改任何安装目录或自动执行更新。'));
}
function renderMarketDetail(){
  if (STATIC) return;
  const m = state.market, box = $('#detail');
  box.innerHTML = '';
  if (m.providerScope === 'unified_updates') {
    renderUnifiedUpdatesDetail();
    return;
  }
  if (m.providerScope === 'unified') {
    renderUnifiedProviderDetail();
    return;
  }
  const item = m.selected;
  if (!item) { box.appendChild(el('div', 'empty', m.scope === 'updates' ? '左侧选择一个已安装的 Skill 查看更新/卸载。' : '左侧选择一个市场条目查看详情、预览 SKILL.md 并安装。')); return; }
  if (m.scope === 'updates') {
    const h = el('h3');
    h.appendChild(document.createTextNode((item.name || '?') + ' '));
    h.appendChild(el('span', 'pill ' + statusClass(item.status), statusLabel(item.status)));
    box.appendChild(h);
    const dl = el('dl');
    detailPair(dl, '路径', item.path || '');
    detailPair(dl, '层级', layerName(item.layer || '') + (item.category ? ' / ' + item.category : '') + (item.bot ? ' / ' + item.bot : '') + (item.project ? ' / ' + item.project : ''));
    const src = item.source || {};
    detailPair(dl, '来源', src.provider ? (src.provider + ' / ' + (src.repo || '') + ' / ' + (src.skill_id || '')) : '来源未知（无市场安装记录）');
    if (item.installed_commit || item.latest_commit) detailPair(dl, 'commit', shortSha(item.installed_commit) + ' → ' + shortSha(item.latest_commit));
    if (item.changed) detailPair(dl, '变化', '新增 ' + (item.changed.added||[]).length + '，修改 ' + (item.changed.modified||[]).length + '，删除 ' + (item.changed.removed||[]).length);
    if (item.local_modified) detailPair(dl, '本地改动', '本机文件与安装记录 hash 不一致（更新前会备份旧版本）');
    if (item.note) detailPair(dl, '说明', item.note);
    if (item.error) detailPair(dl, '错误', item.error);
    if (item.warning) detailPair(dl, '上游提示', item.warning);
    box.appendChild(dl);
    const bar = el('div', 'toolbar');
    if (item.status === 'update_available') {
      const up = el('button', 'primary', '更新此 Skill…（先备份）');
      up.disabled = !WRITE_TOKEN;
      up.onclick = () => runPlan('更新 ' + item.name, {action:'update', keys:[item.key], refresh:true}, '/api/market/update', refreshAfterWrite);
      bar.appendChild(up);
    }
    if (item.uninstallable !== false && item.layer && item.key) {
      const del = el('button', 'danger', '卸载此 Skill…（先备份）');
      del.disabled = !WRITE_TOKEN;
      del.onclick = () => runPlan('卸载 ' + item.name, {action:'uninstall', key:item.key}, '/api/market/uninstall', refreshAfterWrite);
      bar.appendChild(del);
    }
    if (!WRITE_TOKEN) bar.appendChild(el('span', 'meta', '当前页面没有写 token（静态快照或非服务页面），写操作已禁用'));
    box.appendChild(bar);
    const pre = el('pre', null, '读取本机 SKILL.md…');
    box.appendChild(pre);
    fetch('/api/skill?path=' + encodeURIComponent(item.path) + '&lines=200').then(r => r.json()).then(j => {
      pre.textContent = j.error ? ('[无法读取] ' + j.error) : (j.content || '（空）');
    }).catch(e => { pre.textContent = '读取失败：' + e.message; });
    return;
  }
  const h = el('h3');
  h.appendChild(document.createTextNode((item.name || '?') + ' '));
  if (item.is_official) h.appendChild(el('span', 'badge exc', '官方'));
  if (item.is_installed) h.appendChild(el('span', 'badge inst', '已安装'));
  box.appendChild(h);
  const dl = el('dl');
  detailPair(dl, '来源', item.provider + ' / ' + (item.repo || item.source || ''));
  detailPair(dl, 'skill_id', item.skill_id || item.name);
  if (item.path) detailPair(dl, 'repo 路径', item.path);
  if (item.provider === 'skills.sh') {
    detailPair(dl, '安装次数', Number(item.installs || 0).toLocaleString() + '（最近一周 ' + Number(item.weekly_installs_latest || 0).toLocaleString() + '）');
    detailPair(dl, '官方 CLI', item.install_cmd || ('npx skills add ' + (item.repo || '')));
  } else {
    if (item.stars) detailPair(dl, '仓库星数', Number(item.stars).toLocaleString());
    detailPair(dl, '官方 CLI', item.install_cmd || '');
  }
  detailPair(dl, '链接', item.url || '');
  if (item.is_installed) detailPair(dl, '已安装于', item.installed.map(x => x.path).join('\n'));
  if (item.description) detailPair(dl, 'description', item.description);
  box.appendChild(dl);

  const det = m.detail;
  if (det && det.id === item.id) {
    if (det.loading) {
      box.appendChild(el('div', 'empty', '读取 SKILL.md 预览…'));
    } else if (!det.data || det.data.ok === false) {
      box.appendChild(el('div', 'empty', '预览读取失败：' + ((det.data && det.data.error) || ('HTTP ' + det.status))));
    } else {
      const d = det.data;
      const ddl = el('dl');
      detailPair(ddl, '预览来源', d.local ? ('本机副本 ' + (d.path || '')) : ((d.provider || '') + ' @ ' + (d.commit || '?')));
      if (d.source_prefix) detailPair(ddl, 'repo 路径', d.source_prefix);
      if (d.file_count) detailPair(ddl, '文件数 / 大小', d.file_count + ' 个 / ' + fmtBytes(d.total_size));
      if (d.note) detailPair(ddl, '说明', d.note);
      box.appendChild(ddl);
      const content = String(d.content || '');
      const shown = content.length > 20000 ? content.slice(0, 20000) + '\n…（仅预览前 20000 字符）' : content;
      const pre = el('pre', null, shown || '（空）');
      box.appendChild(pre);
    }
  }

  const form = el('div', 'mk-form');
  form.appendChild(el('div', 'meta', '安装到本机（先看计划，再确认执行）'));
  const status = m.status || {};
  const row = (id, label, node) => {
    const r = el('div', 'mk-field hide'); r.id = id;
    r.appendChild(el('label', null, label));
    r.appendChild(node);
    form.appendChild(r);
    return r;
  };
  const layerSel = el('select'); layerSel.id = 'mkLayer';
  ['public', 'bot', 'project'].forEach(v => {
    const o = el('option', null, v === 'public' ? '公共池分类（external/general/scenario/learned）' : v === 'bot' ? 'Bot 私有（~/.orca/bots/<bot>/skills/）' : '项目（<project>/.agents/skills/）');
    o.value = v; layerSel.appendChild(o);
  });
  const layRow = el('div', 'mk-field'); layRow.appendChild(el('label', null, '目标层级')); layRow.appendChild(layerSel); form.appendChild(layRow);
  const catSel = el('select'); catSel.id = 'mkCategory';
  ['external','general','scenario','learned'].forEach(c => { const o = el('option', null, c); o.value = c; catSel.appendChild(o); });
  row('mkRowCategory', '公共池分类', catSel);
  const botSel = el('select'); botSel.id = 'mkBot';
  const bots = (status.bots || []);
  if (!bots.length) { const o = el('option', null, '（没有可用 Bot 目录）'); o.value = ''; botSel.appendChild(o); }
  bots.forEach(b => { const o = el('option', null, b); o.value = b; botSel.appendChild(o); });
  row('mkRowBot', 'Bot', botSel);
  const projInput = el('input'); projInput.type = 'text'; projInput.id = 'mkProject'; projInput.placeholder = '项目根绝对路径，如 /Users/you/work/proj';
  projInput.setAttribute('list', 'mkProjectList');
  const dlProjects = el('datalist'); dlProjects.id = 'mkProjectList';
  (status.projects || []).forEach(p => { const o = el('option'); o.value = p; dlProjects.appendChild(o); });
  const projWrap = el('div'); projWrap.appendChild(projInput); projWrap.appendChild(dlProjects);
  row('mkRowProject', '项目根', projWrap);
  const owRow = el('div', 'mk-field');
  owRow.appendChild(el('label', null, '覆盖已有'));
  const owWrap = el('div');
  const ow = el('input'); ow.type = 'checkbox'; ow.id = 'mkOverwrite';
  owWrap.appendChild(ow);
  owWrap.appendChild(document.createTextNode(' 目标已存在同名 skill 时允许覆盖（后端会先备份旧版本）'));
  owRow.appendChild(owWrap); form.appendChild(owRow);
  const bar = el('div', 'toolbar');
  const installBtn = el('button', 'primary', '查看计划并安装…');
  installBtn.disabled = !WRITE_TOKEN;
  bar.appendChild(installBtn);
  if (!WRITE_TOKEN) bar.appendChild(el('span', 'meta', '当前页面没有写 token，安装已禁用'));
  if (item.is_installed) bar.appendChild(el('span', 'meta', '同名 skill 已安装；默认会因命名冲突拒绝，需勾选覆盖或换目标层级'));
  form.appendChild(bar);
  box.appendChild(form);
  layerSel.onchange = updateLayerFields;
  updateLayerFields();
  installBtn.onclick = () => {
    const layer = layerSel.value;
    const target = {layer};
    if (layer === 'public') target.category = catSel.value;
    if (layer === 'bot') target.bot = botSel.value;
    if (layer === 'project') target.project = projInput.value.trim();
    const payload = {
      action: 'install',
      provider: item.provider,
      repo: item.repo || '',
      skill_id: item.skill_id || item.name,
      name: item.skill_id || item.name,
      overwrite: ow.checked,
      target,
    };
    runPlan('安装 ' + (item.skill_id || item.name), payload, '/api/market/install', refreshAfterWrite);
  };
}
function renderMarket(){
  const m = state.market, nav = $('#nav'), rows = $('#rows'), box = $('#detail'), bar = $('#listbar');
  $('#stamp').textContent = '生成于 ' + ((state.data && state.data.generated_at) || '?');
  document.querySelectorAll('.filter-row').forEach(n => n.classList.add('hide'));
  if (STATIC) {
    nav.innerHTML = ''; rows.innerHTML = ''; box.innerHTML = ''; bar.classList.add('hide');
    rows.appendChild(el('div', 'empty', '静态快照不包含市场数据与写操作（安装/更新/卸载）。请打开 skillManage App 或本地服务使用市场页签。'));
    return;
  }
  renderMarketNav();
  const unified = m.providerScope === 'unified' || m.providerScope === 'unified_updates';
  if (m.scope === 'updates') {
    bar.classList.add('hide');
  } else if (unified) {
    bar.classList.remove('hide');
    $('#sort').classList.add('hide');
    $('#marketView').classList.add('hide');
    const stats = $('#stats'); stats.textContent = '';
  } else {
    bar.classList.remove('hide');
    $('#sort').classList.add('hide');
    if (m.source === 'skills.sh') { $('#marketView').classList.remove('hide'); $('#marketView').value = m.view; }
    else { $('#marketView').classList.add('hide'); }
    if (m.meta) {
      const stats = $('#stats'); stats.textContent = '';
      stats.appendChild(el('b', null, String(m.meta.total)));
      stats.appendChild(document.createTextNode(' 条 · 显示 ' + m.meta.shown + ' · ' + (m.meta.cached ? '缓存' : '新抓取') + (m.meta.fetched_at ? ' · ' + m.meta.fetched_at : '') + (m.meta.warning ? ' · ' + m.meta.warning : '')));
    }
  }
  renderMarketList();
  renderMarketDetail();
  ensureMarket();
}

function render(){
  $('#stamp').textContent = '生成于 ' + (state.data.generated_at || '?');
  const list = $('#list');
  if (list) list.classList.toggle('asset-mode', state.tab === 'assets');
  const assetHeadWrap = $('#assetHeadWrap');
  if (assetHeadWrap) assetHeadWrap.classList.toggle('hide', state.tab !== 'assets');
  if (state.data) {
    const sel = $('#assetSource');
    if (sel && sel.options.length <= 1) {
      const seen = new Set();
      (state.data.assets || []).forEach(a => {
        if (a.source_id && !seen.has(a.source_id)) {
          seen.add(a.source_id);
          const o = el('option', null, (a.source_name || a.source_id));
          o.value = a.source_id;
          sel.appendChild(o);
        }
      });
    }
  }
  if (state.tab === 'market') { renderMarket(); return; }
  if (state.tab === 'assets') { renderAssetsTab(); return; }
  if (state.tab === 'sources') { renderSourcesTab(); return; }
  document.querySelectorAll('.filter-row').forEach(n => n.classList.add('hide'));
  $('#sort').classList.remove('hide');
  $('#marketView').classList.add('hide');
  renderNav();
  const isAudit = state.tab === 'audit';
  const showBar = !isAudit && state.scope !== 'clients' && state.scope !== 'anomalies';
  $('#listbar').classList.toggle('hide', !showBar);
  if (isAudit) { renderAudit(); return; }
  renderList();
  renderDetail();
}

(function boot(){
  loadLayout();
  bindPanelSplitter($('#navSplitter'), 'nav');
  bindPanelSplitter($('#detailSplitter'), 'detail');
  bindColumnResizers();
  applyLayout();
  window.addEventListener('resize', () => applyLayout());
  const THEME_KEY = 'skill-browser-theme';
  const themeSel = $('#theme');
  let themeMode = 'auto';
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'light' || saved === 'dark' || saved === 'auto') themeMode = saved;
  } catch (e) {}
  const applyTheme = mode => {
    if (mode === 'light' || mode === 'dark') document.documentElement.dataset.theme = mode;
    else delete document.documentElement.dataset.theme;
    if (themeSel) themeSel.value = mode;
  };
  applyTheme(themeMode);
  if (themeSel) themeSel.onchange = () => {
    themeMode = themeSel.value;
    applyTheme(themeMode);
    try { localStorage.setItem(THEME_KEY, themeMode); } catch (e) {}
  };
  if (window.matchMedia) {
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onSchemeChange = () => { if (themeMode === 'auto') applyTheme('auto'); };
    if (mq.addEventListener) mq.addEventListener('change', onSchemeChange);
    else if (mq.addListener) mq.addListener(onSchemeChange);
  }
  const sortSel = $('#sort');
  sortSel.onchange = () => {
    state.sort = sortSel.value;
    if (state.tab === 'assets') renderAssetList();
    else renderList();
  };
  const marketViewSel = $('#marketView');
  marketViewSel.onchange = () => {
    const m = state.market;
    m.view = marketViewSel.value; m.loaded = false; m.items = []; m.meta = null; m.error = null;
    m.selected = null; m.detail = null;
    loadMarket(false);
  };
  const qInput = $('#q');
  qInput.oninput = e => {
    if (state.tab === 'market') { state.market.q = e.target.value; renderMarketList(); }
    else if (state.tab === 'assets') { state.q = e.target.value; renderAssetList(); }
    else if (state.tab === 'sources') { state.q = e.target.value; renderSourceList(); }
    else { state.q = e.target.value; renderList(); }
  };
  const bindSelect = (id, apply) => {
    const node = $('#' + id);
    if (!node) return;
    node.onchange = () => { apply(node.value); state.assetSel = null; state.sourceSel = null; render(); };
  };
  bindSelect('assetType', v => { state.assetFilters.type = v; });
  bindSelect('assetLayer', v => { state.assetFilters.layer = v; });
  bindSelect('assetAgent', v => { state.assetFilters.agent = v; });
  bindSelect('assetStatus', v => { state.assetFilters.status = v; });
  bindSelect('assetTransport', v => { state.assetFilters.transport = v; });
  bindSelect('assetSource', v => { state.assetFilters.source = v; });
  bindSelect('sourceCategory', v => { state.sourceFilters.category = v; });
  bindSelect('sourceStatus', v => { state.sourceFilters.status = v; });
  document.querySelectorAll('button.tab').forEach(b => {
    b.onclick = () => {
      document.querySelectorAll('button.tab').forEach(x => x.classList.remove('on'));
      b.classList.add('on');
      state.tab = b.dataset.tab;
      if (state.tab === 'market') {
        qInput.value = state.market.q || '';
        qInput.placeholder = '过滤市场条目（名称 / 描述 / repo）…';
      } else if (state.tab === 'assets') {
        qInput.value = state.q || '';
        qInput.placeholder = '过滤统一资产（名称 / 类型 / 来源 / 路径 / 告警）…';
      } else if (state.tab === 'sources') {
        qInput.value = state.q || '';
        qInput.placeholder = '过滤来源（名称 / Provider / 地址 / 状态）…';
      } else {
        qInput.value = state.q || '';
        qInput.placeholder = '按名称 / 描述 / 路径过滤…';
      }
      render();
    };
  });
  $('#refresh').onclick = async () => {
    const btn = $('#refresh');
    btn.disabled = true;
    if (state.tab === 'market') {
      btn.textContent = '刷新市场…';
      try {
        if (state.market.scope === 'updates') { await loadUpdates(true); }
        else { state.market.loaded = false; await loadMarket(true); }
        render();
      } catch (e) {
        $('#stamp').textContent = '刷新失败：' + e.message;
      } finally { btn.disabled = false; btn.textContent = '刷新'; }
      return;
    }
    btn.textContent = '扫描中…';
    try {
      state.data = await load(true);
      render();
    } catch (e) {
      $('#stamp').textContent = '刷新失败：' + e.message;
    } finally { btn.disabled = false; btn.textContent = '刷新'; }
  };
  load(false).then(d => { state.data = d; render(); })
            .catch(e => { $('#rows').innerHTML = ''; $('#rows').appendChild(el('div', 'empty', '加载失败：' + e.message)); });
})();
</script></body></html>
"""


def render_page(token: str) -> str:
    return PAGE.replace('"__SM_TOKEN__"', json.dumps(token), 1)


def render_export(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    inject = (
        "<script>window.__STATIC__ = true;</script>\n"
        "<script>window.__INVENTORY__ = " + payload + ";</script>\n"
    )
    page = PAGE.replace('"__SM_TOKEN__"', '""', 1)
    return page.replace("<script>\nconst STATIC", inject + "<script>\nconst STATIC", 1)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Local Skill browser + market (three layers, token-protected writes).")
    parser.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default 8765)")
    parser.add_argument("--export", metavar="PATH", help="write a static snapshot and exit")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="open a browser after start")
    parser.add_argument("--no-open", dest="open_browser", action="store_false", help="never open a browser (default)")
    parser.set_defaults(open_browser=False)
    args = parser.parse_args(argv)

    if args.export:
        data = inventory(force=True)
        target = Path(os.path.expanduser(args.export))
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(render_export(data))
        size = target.stat().st_size
        print(f"wrote static snapshot: {target} ({size} bytes)")
        print(
            "counts: public={} toplevel={} bot={} project={} clients={} anomalies={}".format(
                len(data["layers"]["public"]),
                len(data["layers"]["toplevel"]),
                len(data["layers"]["bot"]),
                len(data["layers"]["project"]),
                len(data["clients"]),
                len(data["anomalies"]),
            )
        )
        return 0

    data = inventory(force=True)
    token = secrets.token_urlsafe(32)
    try:
        server = Server(("127.0.0.1", args.port), Handler, token)
    except OSError as exc:
        print(f"cannot bind 127.0.0.1:{args.port}: {exc}", file=sys.stderr)
        print("try another port, for example --port 8799", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"{SERVER_VERSION} (127.0.0.1 only; reads GET/HEAD, market writes POST + per-process token)")
    print(f"  version    {SKILL_VERSION} (build {SKILL_BUILD})")
    print(f"  url        {url}")
    print(f"  pool       {data['pool_root']}")
    print(f"  market     index={market.INDEX_FILE} archive={market.ARCHIVE_ROOT}")
    print("  write token generated for this process and injected into the page; not printed")
    print(
        "  inventory  public={} toplevel={} bot={} project={} clients={} anomalies={} scan={}ms".format(
            len(data["layers"]["public"]),
            len(data["layers"]["toplevel"]),
            len(data["layers"]["bot"]),
            len(data["layers"]["project"]),
            len(data["clients"]),
            len(data["anomalies"]),
            data["stats"]["elapsed_ms"],
        )
    )
    print("  stop       Ctrl-C")
    sys.stdout.flush()
    if args.open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
