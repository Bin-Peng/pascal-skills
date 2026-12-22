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
        project.extend(_scan_dir(skills_dir, "project", project=project_name))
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
    data = scan_all()
    with _LOCK:
        _CACHE["at"] = time.time()
        _CACHE["data"] = data
    return data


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
    server_version = "skill-browser/2.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def log_message(self, fmt, *args):  # keep stdout/stderr tidy
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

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
                else:
                    payload = market.execute_uninstall(body)
                    invalidate_inventory()
                self._json(200, payload)
            except market.MarketError as exc:
                if route in ("/api/market/install", "/api/market/update", "/api/market/uninstall"):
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
main{display:grid;grid-template-columns:230px minmax(420px,1fr) 430px;height:calc(100vh - 56px)}
nav,section,aside{overflow:auto;padding:10px 12px}
nav{border-right:1px solid var(--line);background:var(--nav-bg)}
section{border-right:1px solid var(--line)}
aside{background:var(--nav-bg)}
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
  <section id="list">
    <div class="toolbar" id="listbar">
      <span class="stats" id="stats"></span>
      <select id="sort"><option value="name">按名称</option><option value="layer">按层级</option><option value="path">按路径</option></select>
      <select id="marketView" class="hide"><option value="all-time">skills.sh 总榜</option><option value="hot">skills.sh 热门（hot）</option><option value="trending">skills.sh 趋势（trending）</option></select>
    </div>
    <div id="rows"></div>
  </section>
  <aside id="detail"><div class="empty">左侧选择一个 Skill 查看真身、软链链路与投影。</div></aside>
</main>
<template id="auditTpl"></template>
<script>
const STATIC = window.__STATIC__ === true;
const EMBEDDED = window.__INVENTORY__ || null;
const state = {data:null, scope:'all', group:null, q:'', sel:null, sort:'name', tab:'browse',
  market:{source:'skills.sh', view:'all-time', scope:'source', q:'', items:[], meta:null, loaded:false,
          loading:false, error:null, selected:null, detail:null, updates:null, updatesLoading:false,
          updatesError:null, status:null, statusLoading:false, statusError:null}};
const WRITE_TOKEN = window.__SM_TOKEN__ || '';
const $ = s => document.querySelector(s);
const el = (t, cls, txt) => { const n = document.createElement(t); if (cls) n.className = cls; if (txt !== undefined && txt !== null) n.textContent = txt; return n; };
const esc = s => String(s == null ? '' : s);

function items(d){
  const out = [];
  const take = (arr, layer) => (arr || []).forEach(x => out.push(Object.assign({layer}, x)));
  take(d.layers && d.layers.public, 'public');
  take(d.layers && d.layers.toplevel, 'toplevel');
  take(d.layers && d.layers.bot, 'bot');
  take(d.layers && d.layers.project, 'project');
  return out;
}
function layerName(l){ return l === 'public' ? '公共池' : l === 'toplevel' ? '池顶层' : l === 'bot' ? 'Bot 私有' : '项目'; }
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
  m.source = source; m.scope = 'source'; m.items = []; m.meta = null; m.loaded = false;
  m.error = null; m.selected = null; m.detail = null;
  renderMarket();
}
function setMarketScope(scope){
  const m = state.market;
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
}
function renderMarketNav(){
  const m = state.market, nav = $('#nav');
  nav.innerHTML = '';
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
function renderMarketDetail(){
  if (STATIC) return;
  const m = state.market, box = $('#detail');
  box.innerHTML = '';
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
  if (STATIC) {
    nav.innerHTML = ''; rows.innerHTML = ''; box.innerHTML = ''; bar.classList.add('hide');
    rows.appendChild(el('div', 'empty', '静态快照不包含市场数据与写操作（安装/更新/卸载）。请打开 skillManage App 或本地服务使用市场页签。'));
    return;
  }
  renderMarketNav();
  if (m.scope === 'updates') {
    bar.classList.add('hide');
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
  if (state.tab === 'market') { renderMarket(); return; }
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
  sortSel.onchange = () => { state.sort = sortSel.value; renderList(); };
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
    else { state.q = e.target.value; renderList(); }
  };
  document.querySelectorAll('button.tab').forEach(b => {
    b.onclick = () => {
      document.querySelectorAll('button.tab').forEach(x => x.classList.remove('on'));
      b.classList.add('on');
      state.tab = b.dataset.tab;
      if (state.tab === 'market') {
        qInput.value = state.market.q || '';
        qInput.placeholder = '过滤市场条目（名称 / 描述 / repo）…';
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
    print("skill-browser (127.0.0.1 only; reads GET/HEAD, market writes POST + per-process token)")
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
