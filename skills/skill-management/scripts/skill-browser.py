#!/usr/bin/env python3
"""Read-only local browser for the three Skill layers on this machine.

Layers shown:
  1. public pool   ~/.agents/skills/{external,general,scenario,learned}/<name>/
  2. bot private   ~/.orca/bots/<bot>/skills/<name>/
  3. project       <project>/.agents/skills/<name>/  (projects from ~/.agents/skill-audit.json)

Plus client projections (~/.claude/skills, ~/.codex/skills, ~/.pi/agent/skills,
~/.dsh/skills, ~/.config/opencode/skills) with link health.

Read-only by construction: the only HTTP methods handled are GET and HEAD; the
single file-reading endpoint is whitelisted to skill roots; every scan opens
files for reading only and keeps its cache in memory.

Usage:
  python3 skill-browser.py                      # serve on 127.0.0.1:8765
  python3 skill-browser.py --port 8799
  python3 skill-browser.py --export /tmp/skills.html
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "skill-browser/1.0"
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
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, code: int, payload: dict, head_only: bool = False):
        body = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", head_only=head_only)

    def _method_not_allowed(self):
        body = json.dumps({"error": "read-only server: only GET and HEAD are allowed"}, ensure_ascii=False).encode()
        self._send(405, body, "application/json; charset=utf-8", {"Allow": "GET, HEAD"})

    def do_GET(self):
        self._dispatch(False)

    def do_HEAD(self):
        self._dispatch(True)

    def _dispatch(self, head_only: bool):
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if route in ("/", "/index.html"):
                page = render_page()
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


# --------------------------------------------------------------------------
# page
# --------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Skill 三层浏览（只读）</title>
<script>
(function(){try{var m=localStorage.getItem('skill-browser-theme');if(m==='light'||m==='dark')document.documentElement.dataset.theme=m;}catch(e){}})();
</script>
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
</style></head><body>
<header>
  <h1>Skill 三层浏览 <span class="meta">只读</span></h1>
  <input id="q" type="search" placeholder="按名称 / 描述 / 路径过滤…" autocomplete="off">
  <button id="refresh" title="重新扫描">刷新</button>
  <button class="tab on" data-tab="browse">浏览</button>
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
    </div>
    <div id="rows"></div>
  </section>
  <aside id="detail"><div class="empty">左侧选择一个 Skill 查看真身、软链链路与投影。</div></aside>
</main>
<template id="auditTpl"></template>
<script>
const STATIC = window.__STATIC__ === true;
const EMBEDDED = window.__INVENTORY__ || null;
const state = {data:null, scope:'all', group:null, q:'', sel:null, sort:'name', tab:'browse'};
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

function render(){
  $('#stamp').textContent = '生成于 ' + (state.data.generated_at || '?');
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
  $('#q').oninput = e => { state.q = e.target.value; renderList(); };
  document.querySelectorAll('button.tab').forEach(b => {
    b.onclick = () => {
      document.querySelectorAll('button.tab').forEach(x => x.classList.remove('on'));
      b.classList.add('on');
      state.tab = b.dataset.tab;
      render();
    };
  });
  $('#refresh').onclick = async () => {
    const btn = $('#refresh');
    btn.disabled = true; btn.textContent = '扫描中…';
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


def render_page() -> str:
    return PAGE


def render_export(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    inject = (
        "<script>window.__STATIC__ = true;</script>\n"
        "<script>window.__INVENTORY__ = " + payload + ";</script>\n"
    )
    return PAGE.replace("<script>\nconst STATIC", inject + "<script>\nconst STATIC", 1)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Read-only local Skill browser (three layers).")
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
    try:
        server = Server(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print(f"cannot bind 127.0.0.1:{args.port}: {exc}", file=sys.stderr)
        print("try another port, for example --port 8799", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print("skill-browser (read-only, 127.0.0.1 only)")
    print(f"  url        {url}")
    print(f"  pool       {data['pool_root']}")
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
