#!/usr/bin/env python3
"""Unified read-only inventory for skillManage phases 1-2.

This module is the single source of truth for:

* sanitized URLs and source references,
* local source discovery (public pool, bot roots, projects, clients,
  skill-audit.json, skill-market/index.json, market cache metadata),
* normalized Skill/MCP/Plugin/Hook/CLI assets with health findings,
* provider and asset-adapter interfaces that can extend to Marketplace
  without changing the read-only scan.

The scanner never follows skill content, never opens credential files, and
never writes the machine configuration.  All URLs are sanitized before they
enter the domain model.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from skill_market import CATEGORIES, parse_frontmatter

ASSET_TYPES = ("skill", "mcp", "plugin", "hook", "cli")
SKILL_CATEGORIES = CATEGORIES
CLIENTS = (
    ".claude/skills",
    ".codex/skills",
    ".pi/agent/skills",
    ".dsh/skills",
    ".config/opencode/skills",
)
KNOWN_TOPLEVEL_EXCEPTIONS = {"ego-browser"}
IGNORED_TOPLEVEL = {"AGENTS.md", "CLAUDE.md", "README.md"}
DSH_EXPECTED = ("acp", "dsh-tui", "headless")
DSH_ACCEPTED_GAP = ("desktop", "web")

PROVIDER_SKILLS_SH = "skills.sh"
PROVIDER_ANTHROPICS = "anthropics"
PROVIDER_PASCAL_LOCAL = "pascal_local"
PROVIDER_HARNESSKIT_MARKETPLACE = "harnesskit_marketplace"

STATUS_AVAILABLE = "available"
STATUS_MISSING = "missing"
STATUS_UNVERIFIED = "unverified"
STATUS_ERROR = "error"

ASSET_READ_ONLY = "read_only"
ASSET_PLAN_ONLY = "plan_only"
ASSET_WRITABLE = "writable"

SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_ERROR = "error"

UPDATE_VERSION_RECORDED = "version_recorded"
UPDATE_UNKNOWN = "unknown"
UPDATE_NOT_CHECKED = "not_checked"

# Phase 3 marketplace/update-candidate statuses (read-only).
UPDATE_CANDIDATE_AVAILABLE = "update_available"
UPDATE_CANDIDATE_UP_TO_DATE = "up_to_date"
UPDATE_CANDIDATE_UNKNOWN_SOURCE = "unknown_source"
UPDATE_CANDIDATE_LOCAL_MODIFIED = "local_modified"
UPDATE_CANDIDATE_UNCHECKABLE = "uncheckable"
UPDATE_CANDIDATE_MISSING = "missing"

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
MAX_DESCRIPTION = 600
MAX_ERROR = 500
MAX_CACHE_SUMMARY = 64
MAX_MARKET_ITEMS = 600
PROVIDER_CONFIG_REL = ".agents/skill-manage/providers.json"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _clean_text(value: Any, limit: int = 200) -> str:
    if value is None:
        return ""
    text = "".join(ch for ch in str(value) if ord(ch) >= 32 or ch in "\t\n")
    return text.strip()[:limit]


def _read_bytes_limited(path: Path, limit: int = MAX_JSON_BYTES) -> bytes:
    st = path.stat()
    if st.st_size > limit:
        raise ValueError(f"file exceeds {limit} bytes")
    with open(path, "rb") as handle:
        return handle.read(limit + 1)


def _read_json_object(path: Path) -> tuple[dict | None, str | None]:
    try:
        raw = _read_bytes_limited(path)
    except FileNotFoundError:
        return None, "missing"
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, "JSON root must be an object"
    return data, None


def sanitize_url(raw: Any) -> dict:
    """Return a display-safe URL plus redaction flags.

    The original input is never included in the returned structure or in
    errors, so callers can safely place it in the domain model.
    """
    result = {
        "ok": False,
        "display": "(invalid URL)",
        "had_userinfo": False,
        "had_query": False,
        "had_fragment": False,
        "had_unsafe_text": False,
        "http": False,
        "host": None,
    }
    text = str(raw or "").strip()
    result["had_unsafe_text"] = any(ch.isspace() or ord(ch) < 32 for ch in text)
    if not text or result["had_unsafe_text"]:
        return result
    try:
        parts = urlsplit(text)
    except ValueError:
        return result
    if not parts.scheme or not parts.netloc:
        return result
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*$", parts.scheme):
        return result
    if parts.scheme.lower() not in ("http", "https"):
        return result
    result["had_userinfo"] = bool(parts.username is not None or parts.password is not None or "@" in parts.netloc)
    result["had_query"] = bool(parts.query)
    result["had_fragment"] = bool(parts.fragment)
    try:
        host = parts.hostname
    except ValueError:
        return result
    if not host:
        return result
    result["host"] = host.lower()
    result["http"] = parts.scheme.lower() == "http"
    # Preserve only scheme, host, and path. Drop userinfo, query and fragment.
    port = ""
    try:
        if parts.port is not None:
            port = f":{parts.port}"
    except ValueError:
        return result
    path = parts.path or ""
    host_display = host.lower()
    if ":" in host_display and not host_display.startswith("["):
        host_display = f"[{host_display}]"
    result["display"] = f"{parts.scheme.lower()}://{host_display}{port}{path}"
    result["ok"] = True
    return result


def sanitize_source_url(raw: Any) -> dict:
    result = sanitize_url(raw)
    result["notes"] = []
    if result["had_userinfo"]:
        result["notes"].append("userinfo redacted")
    if result["had_query"]:
        result["notes"].append("query omitted")
    if result["had_fragment"]:
        result["notes"].append("fragment omitted")
    return result


def sanitize_repo(raw: Any) -> str | None:
    text = _clean_text(raw, 160)
    if not text:
        return None
    try:
        parts = urlsplit(text)
        if parts.scheme and parts.netloc:
            path = parts.path.strip("/")
            text = path
    except ValueError:
        pass
    if text.endswith(".git"):
        text = text[:-4]
    pieces = text.split("/")
    if len(pieces) != 2:
        return None
    valid = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
    if not all(valid.match(piece) and piece not in (".", "..") for piece in pieces):
        return None
    return f"{pieces[0]}/{pieces[1]}"


def sanitize_provider(raw: Any) -> str:
    text = _clean_text(raw, 64)
    if not text or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", text):
        return ""
    return text


def sanitize_command(raw: Any) -> str | None:
    """Return a display-safe command/executable path without arguments or env."""
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    text = _clean_text(raw, 240)
    if not text:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Never echo inline secrets carried as URL credentials or token flags.
    text = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1[redacted]@", text)
    text = re.sub(r"([?&](?:token|access_token|api_key|key|secret|password)=)[^&\s]+", r"\1[redacted]", text, flags=re.IGNORECASE)
    return text[:240]


def _executable_basename(command: str | None) -> str | None:
    if not command:
        return None
    text = command.strip().strip("\"'")
    if not text:
        return None
    base = os.path.basename(text)
    return _clean_text(base, 80) or None


def _safe_int(value: Any) -> int | None:
    try:
        if isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def resolve_display_path(home: Path, raw: Any) -> tuple[str, Path | None]:
    text = str(raw or "").strip()
    if not text:
        return "(empty path)", None
    if text == "~":
        expanded = home
    elif text.startswith("~/"):
        expanded = home / text[2:]
    else:
        expanded = Path(text)
    if not expanded.is_absolute():
        expanded = home / expanded
    try:
        resolved = expanded.resolve(strict=False)
    except (OSError, RuntimeError):
        return str(expanded), expanded
    return str(resolved), resolved


@dataclass
class SourceRecord:
    id: str
    provider: str
    kind: str
    category: str
    name: str
    address: str
    origin: str
    status: str = STATUS_AVAILABLE
    detail: str | None = None
    error: str | None = None
    skill_count: int | None = None
    has_userinfo: bool = False
    has_query_or_fragment: bool = False
    redactions: list[str] = field(default_factory=list)
    local_path: str | None = None
    capabilities: dict[str, bool] = field(default_factory=dict)
    provider_configurable: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "provider": self.provider,
            "kind": self.kind,
            "category": self.category,
            "name": self.name,
            "address": self.address,
            "origin": self.origin,
            "status": self.status,
            "detail": self.detail,
            "error": self.error,
            "skill_count": self.skill_count,
            "local_path": self.local_path,
            "redacted": bool(self.has_userinfo or self.has_query_or_fragment),
            "has_userinfo": self.has_userinfo,
            "has_query_or_fragment": self.has_query_or_fragment,
            "redactions": list(self.redactions),
            "capabilities": dict(self.capabilities),
            "provider_configurable": self.provider_configurable,
            "notes": list(self.notes),
        }


@dataclass
class AssetRecord:
    id: str
    name: str
    type: str
    layer: str
    agents: list[str]
    description: str
    path: str
    real_path: str | None
    kind: str
    link_target: str | None
    source_ref: str | None
    version: str | None
    enabled: bool | None
    health: list[dict]
    errors: list[str]
    category: str | None = None
    bot: str | None = None
    project: str | None = None
    project_path: str | None = None
    has_skill_md: bool = False
    frontmatter: dict = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    referenced_by: list[str] = field(default_factory=list)
    duplicate_name: bool = False
    upstream_external: bool = False
    is_known_exception: bool = False
    source_url: str | None = None
    source_version: str | None = None
    source_installed_at: str | None = None
    origin_scope: str | None = None
    source_id: str | None = None
    source_name: str | None = None
    merge_key: str | None = None
    update_status: str = "unknown"
    occurrences: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    audit: list[dict] = field(default_factory=list)
    capabilities: dict[str, str] = field(default_factory=dict)
    config_path: str | None = None
    transport: str | None = None
    events: list[str] = field(default_factory=list)
    command: str | None = None
    endpoint: str | None = None
    credentials_present: bool = False
    provider_name: str | None = None
    source_scope: str | None = None
    preview: str = ""
    preview_text: str = ""
    frontmatter_raw: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "layer": self.layer,
            "agents": list(self.agents),
            "description": self.description,
            "path": self.path,
            "real_path": self.real_path,
            "kind": self.kind,
            "link_target": self.link_target,
            "source": self.source_ref,
            "source_ref": self.source_ref,
            "source_url": self.source_url,
            "source_version": self.source_version,
            "source_installed_at": self.source_installed_at,
            "origin_scope": self.origin_scope,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "merge_key": self.merge_key,
            "update_status": self.update_status,
            "occurrences": list(self.occurrences),
            "version": self.version,
            "permissions": list(self.permissions),
            "enabled": self.enabled,
            "health": [dict(item) for item in self.health],
            "audit": [dict(item) for item in self.audit],
            "errors": list(self.errors),
            "category": self.category,
            "bot": self.bot,
            "project": self.project,
            "project_root": self.project_path,
            "has_skill_md": self.has_skill_md,
            "frontmatter": dict(self.frontmatter),
            "flags": list(self.flags),
            "referenced_by": list(self.referenced_by),
            "duplicate_name": self.duplicate_name,
            "upstream_external": self.upstream_external,
            "is_known_exception": self.is_known_exception,
            "capabilities": dict(self.capabilities),
            "config_path": self.config_path,
            "transport": self.transport,
            "events": list(self.events),
            "command": self.command,
            "endpoint": self.endpoint,
            "credentials_present": self.credentials_present,
            "provider_name": self.provider_name,
            "source_scope": self.source_scope,
            # Compatibility fields consumed by the existing page.
            "preview": self.preview,
        }


@dataclass
class InventoryResult:
    generated_at: str
    pool_root: str
    layers: dict
    clients: list
    anomalies: list
    registry: dict
    stats: dict
    sources: list
    assets: list
    providers: list
    adapters: list
    warnings: list
    diagnostics: dict
    schema_version: int = 1

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "pool_root": self.pool_root,
            "layers": self.layers,
            "clients": self.clients,
            "anomalies": self.anomalies,
            "registry": self.registry,
            "stats": self.stats,
            "sources": [source.to_dict() for source in self.sources],
            "assets": [asset.to_dict() for asset in self.assets],
            "providers": self.providers,
            "adapters": self.adapters,
            "warnings": list(self.warnings),
            "diagnostics": self.diagnostics,
        }


class Provider:
    """Read-only provider contract for local sources and marketplaces.

    Providers return normalized domain dicts for browse/search/detail and
    update candidates.  ``supports`` is explicit so callers never advertise an
    unavailable capability.  Implementations must not perform writes.
    """

    provider_id = "provider"
    display_name = "Provider"

    def capabilities(self) -> dict[str, bool]:
        return {
            "browse": False,
            "search": False,
            "detail": False,
            "update_check": False,
            "download_plan": False,
        }

    def supports(self, capability: str) -> bool:
        return bool(self.capabilities().get(capability, False))

    def describe(self) -> dict:
        return {
            "id": self.provider_id,
            "name": self.display_name,
            "capabilities": self.capabilities(),
        }

    def discover_sources(self, context: "ScanContext") -> list[SourceRecord]:
        return []

    def browse(self, context: "ScanContext", *, view: str | None = None, refresh: bool = False, limit: int = 200) -> dict:
        return _provider_unsupported(self, "browse")

    def search(self, context: "ScanContext", query: str = "", *, view: str | None = None, refresh: bool = False, limit: int = 200) -> dict:
        if not self.supports("search"):
            return _provider_unsupported(self, "search")
        result = self.browse(context, view=view, refresh=refresh, limit=limit)
        if not result.get("ok"):
            return result
        needle = (query or "").strip().lower()
        items = result.get("items") or []
        if needle:
            items = [item for item in items if needle in _market_item_haystack(item)]
        return {**result, "query": query, "total": len(items), "shown": min(len(items), max(1, int(limit or 200))), "items": items[: max(1, int(limit or 200))]}

    def detail(self, context: "ScanContext", *, skill_id: str, repo: str | None = None, refresh: bool = False) -> dict:
        return _provider_unsupported(self, "detail")

    def update_check(self, context: "ScanContext", *, refresh: bool = False, keys: list[str] | None = None) -> dict:
        return _provider_unsupported(self, "update_check")


def _provider_unsupported(provider: Provider, capability: str) -> dict:
    return {
        "ok": False,
        "provider": provider.provider_id,
        "capability": capability,
        "supported": False,
        "error": f"{provider.display_name} 不支持 {capability}",
        "error_code": "unsupported",
    }


def _market_item_haystack(item: dict) -> str:
    return " ".join(
        str(item.get(key) or "")
        for key in (
            "name",
            "skill_id",
            "repo",
            "source",
            "description",
            "path",
            "provider",
            "version",
            "commit",
        )
    ).lower()


def normalize_market_item(item: dict, *, provider_id: str, installed: list[dict] | None = None) -> dict:
    """Normalize a provider item so the UI/API exposes one stable shape."""
    raw_url = item.get("url") or item.get("source_url")
    clean_url = sanitize_source_url(raw_url) if isinstance(raw_url, str) and raw_url.strip() else None
    repo = sanitize_repo(item.get("repo") or item.get("source"))
    name = _clean_text(item.get("name") or item.get("skill_id"), 160)
    skill_id = _clean_text(item.get("skill_id") or name, 160)
    commit = _clean_text(item.get("commit"), 80) or None
    version = _clean_text(item.get("version"), 80) or None
    source = _clean_text(item.get("repo") or item.get("source") or item.get("provider"), 160) or None
    return {
        "id": _clean_text(item.get("id") or f"{provider_id}:{skill_id}", 240),
        "provider": provider_id,
        "name": name or skill_id or "?",
        "skill_id": skill_id or name or "?",
        "repo": repo,
        "source": source,
        "path": _clean_text(item.get("path"), 240) or None,
        "description": _clean_text(item.get("description"), MAX_DESCRIPTION),
        "license": _clean_text(item.get("license"), 80) or None,
        "version": version,
        "commit": commit,
        "installed_commit": _clean_text(item.get("installed_commit"), 80) or None,
        "latest_commit": _clean_text(item.get("latest_commit"), 80) or None,
        "update_status": _clean_text(item.get("status") or item.get("update_status"), 40) or UPDATE_CANDIDATE_UNKNOWN_SOURCE,
        "is_official": bool(item.get("is_official")),
        "installs": item.get("installs") if isinstance(item.get("installs"), (int, float)) else None,
        "weekly_installs_latest": item.get("weekly_installs_latest") if isinstance(item.get("weekly_installs_latest"), (int, float)) else None,
        "stars": item.get("stars") if isinstance(item.get("stars"), (int, float)) else None,
        "url": clean_url["display"] if clean_url and clean_url["ok"] else None,
        "redacted": bool(clean_url and (clean_url["had_userinfo"] or clean_url["had_query"] or clean_url["had_fragment"])),
        "install_cmd": _clean_text(item.get("install_cmd"), 200) or None,
        "installed": list(installed or []),
        "is_installed": bool(installed),
        "updated_at": _clean_text(item.get("updated_at") or item.get("fetched_at") or item.get("installed_at"), 80) or None,
        "warning": _clean_text(item.get("warning"), MAX_ERROR) or None,
        "error": _clean_text(item.get("error"), MAX_ERROR) or None,
    }


def normalize_update_candidate(item: dict, *, local_modified: bool = False, error: str | None = None, warning: str | None = None) -> dict:
    """Map legacy update statuses into the five phase-3 candidate states."""
    status = str(item.get("status") or "").strip()
    if item.get("local_modified"):
        candidate = UPDATE_CANDIDATE_LOCAL_MODIFIED
    elif status in (UPDATE_CANDIDATE_AVAILABLE, UPDATE_CANDIDATE_UP_TO_DATE, UPDATE_CANDIDATE_UNKNOWN_SOURCE, UPDATE_CANDIDATE_MISSING):
        candidate = status
    elif status == "error" or error:
        candidate = UPDATE_CANDIDATE_UNCHECKABLE
    else:
        candidate = UPDATE_CANDIDATE_UNKNOWN_SOURCE
    return {
        "key": item.get("key") or item.get("path"),
        "name": item.get("name"),
        "path": item.get("path") or item.get("key"),
        "layer": item.get("layer"),
        "category": item.get("category"),
        "bot": item.get("bot"),
        "project": item.get("project"),
        "source": item.get("source") if isinstance(item.get("source"), dict) else {},
        "installed_commit": item.get("installed_commit"),
        "latest_commit": item.get("latest_commit"),
        "status": candidate,
        "legacy_status": status or None,
        "local_modified": bool(local_modified or item.get("local_modified")),
        "changed": item.get("changed"),
        "error": _clean_text(error or item.get("error"), MAX_ERROR) or None,
        "warning": _clean_text(warning or item.get("warning"), MAX_ERROR) or None,
        "note": _clean_text(item.get("note"), MAX_ERROR) or None,
        "checked_at": _clean_text(item.get("checked_at") or item.get("generated_at"), 80) or _now_iso(),
    }


def update_candidate_summary(items: list[dict]) -> dict:
    summary = {
        UPDATE_CANDIDATE_AVAILABLE: 0,
        UPDATE_CANDIDATE_UP_TO_DATE: 0,
        UPDATE_CANDIDATE_UNKNOWN_SOURCE: 0,
        UPDATE_CANDIDATE_LOCAL_MODIFIED: 0,
        UPDATE_CANDIDATE_UNCHECKABLE: 0,
        UPDATE_CANDIDATE_MISSING: 0,
    }
    for item in items:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
    return summary


class HarnessKitMarketplaceProvider(Provider):
    """Configurable, unverified placeholder for HarnessKit Marketplace.

    Phase 2 does not invent endpoints or data.  If the user supplies an
    explicit allowlisted configuration file (for example through a later
    owner decision), this provider can report its status; otherwise it stays
    clearly ``unverified``.
    """

    provider_id = PROVIDER_HARNESSKIT_MARKETPLACE
    display_name = "HarnessKit Marketplace"

    def capabilities(self) -> dict[str, bool]:
        return {
            "browse": False,
            "search": False,
            "detail": False,
            "update_check": False,
            "download_plan": False,
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        config_path = ctx.home / PROVIDER_CONFIG_REL
        configured = None
        detail = "Deferred: concrete sources are an owner decision (D3)."
        notes = [
            "No endpoint, repository, or marketplace data is fabricated.",
            "Configure an explicit allowlisted source later; this phase never makes network requests.",
        ]
        if config_path.is_file():
            payload, error = _read_json_object(config_path)
            if payload:
                entry = payload.get("harnesskit_marketplace")
                if isinstance(entry, dict):
                    raw_address = entry.get("address")
                    if isinstance(raw_address, str) and raw_address.strip():
                        clean = sanitize_source_url(raw_address)
                        if clean["ok"]:
                            configured = clean["display"]
                        else:
                            notes.append("Configured address is invalid or not a safe HTTP(S) URL; not displayed.")
                    status_value = sanitize_provider(entry.get("status")) or STATUS_UNVERIFIED
                    if configured:
                        return [
                            SourceRecord(
                                id="provider:harnesskit-marketplace",
                                provider=PROVIDER_HARNESSKIT_MARKETPLACE,
                                kind="market_provider",
                                category="market_provider",
                                name=self.display_name,
                                address=configured,
                                origin="providers.json",
                                status=STATUS_UNVERIFIED,
                                detail=f"Configured by local file (declared status: {status_value}); not verified in phase 2 (no network request).",
                                notes=notes,
                                provider_configurable=True,
                                capabilities=self.capabilities(),
                            )
                        ]
                    notes.append("Local provider config exists but has no usable address.")
            elif error and error != "missing":
                notes.append("Local provider config is unreadable; falling back to unverified placeholder.")
        return [
            SourceRecord(
                id="provider:harnesskit-marketplace",
                provider=PROVIDER_HARNESSKIT_MARKETPLACE,
                kind="market_provider",
                category="market_provider",
                name=self.display_name,
                address="(not configured; D3 pending)",
                origin="phase-2-placeholder",
                status=STATUS_UNVERIFIED,
                detail=detail,
                notes=notes,
                provider_configurable=True,
                capabilities=self.capabilities(),
            )
        ]

    def browse(self, ctx: "ScanContext", *, view: str | None = None, refresh: bool = False, limit: int = 200) -> dict:
        # Phase 3: only a configured, real source with verified data may be
        # browsed.  No fabricated endpoints or data are ever returned.
        config_path = ctx.home / PROVIDER_CONFIG_REL
        payload, _error = _read_json_object(config_path) if config_path.is_file() else (None, "missing")
        entry = payload.get("harnesskit_marketplace") if isinstance(payload, dict) else None
        if not isinstance(entry, dict) or not entry.get("verified"):
            return {
                "ok": False,
                "provider": self.provider_id,
                "capability": "browse",
                "supported": False,
                "error": "HarnessKit Marketplace 尚未配置或未验证真实来源（D3 待定）；阶段 3 不伪造地址或数据。",
                "error_code": "unverified",
                "sources": [source.to_dict() for source in self.discover_sources(ctx)],
            }
        return _provider_unsupported(self, "browse")


class AssetAdapter:
    """Read-only asset adapter contract."""

    asset_type = "skill"

    def capabilities(self) -> dict[str, Any]:
        return {
            "discover": True,
            "describe": True,
            "health": True,
            "supports_write": False,
            "write_level": ASSET_READ_ONLY,
            "supported": True,
        }

    def describe(self) -> dict:
        return {
            "id": self.asset_type,
            "name": self.asset_type.title(),
            "capabilities": self.capabilities(),
        }

    def discover(self, context: "ScanContext") -> list[AssetRecord]:
        return []

    def describe_asset(self, asset: AssetRecord) -> dict:
        return asset.to_dict()

    def check_health(self, asset: AssetRecord) -> list[dict]:
        return list(asset.health)

    def supports_write(self) -> bool:
        return bool(self.capabilities().get("supports_write", False))

    def plan_install(self, payload: dict) -> dict:
        return {"ok": False, "supported": False, "reason": f"{self.asset_type} install planning is not enabled"}

    def plan_update(self, payload: dict) -> dict:
        return {"ok": False, "supported": False, "reason": f"{self.asset_type} update planning is not enabled"}

    def plan_uninstall(self, payload: dict) -> dict:
        return {"ok": False, "supported": False, "reason": f"{self.asset_type} uninstall planning is not enabled"}

    def apply(self, plan: dict) -> dict:
        return {"ok": False, "supported": False, "reason": "read-only phase: apply is unavailable"}

    def rollback(self, record: dict) -> dict:
        return {"ok": False, "supported": False, "reason": "read-only phase: rollback is unavailable"}


class ScanContext:
    def __init__(self, home: Path, pool: Path, registry_path: Path, market_index_path: Path, market_cache_path: Path):
        self.home = home
        self.pool = pool
        self.registry_path = registry_path
        self.market_index_path = market_index_path
        self.market_cache_path = market_cache_path
        self.pool_real = pool.resolve() if pool.is_dir() else None
        self.command_search_path = os.environ.get("PATH", "")

    def display_path(self, path: Path) -> str:
        try:
            return str(path.resolve(strict=False))
        except (OSError, RuntimeError):
            return str(path)

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.home))
        except ValueError:
            return str(path)


def load_registry(ctx: ScanContext) -> dict:
    data, error = _read_json_object(ctx.registry_path)
    if error == "missing":
        return {
            "ok": False,
            "projects": [],
            "sources": [],
            "error": f"missing {ctx.registry_path}",
            "path": str(ctx.registry_path),
            "status": STATUS_MISSING,
        }
    if error:
        # Deliberately omit raw parser messages that could echo file content.
        return {
            "ok": False,
            "projects": [],
            "sources": [],
            "error": f"invalid {ctx.registry_path}: {error.splitlines()[0][:120]}",
            "path": str(ctx.registry_path),
            "status": STATUS_ERROR,
        }
    projects: list[str] = []
    sources: list[str] = []
    problems: list[str] = []
    raw_projects = data.get("projects")
    if raw_projects is not None:
        if not isinstance(raw_projects, list):
            problems.append("`projects` is not an array; skipped")
        else:
            for index, item in enumerate(raw_projects):
                if not isinstance(item, str):
                    problems.append(f"`projects[{index}]` is not a string; skipped")
                    continue
                display, _resolved = resolve_display_path(ctx.home, item)
                projects.append(display)
    raw_sources = data.get("sources")
    if raw_sources is not None:
        if not isinstance(raw_sources, list):
            problems.append("`sources` is not an array; skipped")
        else:
            for index, item in enumerate(raw_sources):
                if not isinstance(item, str):
                    problems.append(f"`sources[{index}]` is not a string; skipped")
                    continue
                display, _resolved = resolve_display_path(ctx.home, item)
                sources.append(display)
    return {
        "ok": not problems,
        "projects": projects,
        "sources": sources,
        "error": "; ".join(problems) if problems else None,
        "path": str(ctx.registry_path),
        "status": STATUS_AVAILABLE if not problems else STATUS_ERROR,
    }


def load_market_index(ctx: ScanContext) -> dict:
    data, error = _read_json_object(ctx.market_index_path)
    if error == "missing":
        return {
            "ok": False,
            "skills": {},
            "updated_at": None,
            "error": f"missing {ctx.market_index_path}",
            "path": str(ctx.market_index_path),
            "status": STATUS_MISSING,
        }
    if error:
        return {
            "ok": False,
            "skills": {},
            "updated_at": None,
            "error": f"invalid {ctx.market_index_path}: {error.splitlines()[0][:120]}",
            "path": str(ctx.market_index_path),
            "status": STATUS_ERROR,
        }
    skills = data.get("skills")
    if not isinstance(skills, dict):
        return {
            "ok": False,
            "skills": {},
            "updated_at": data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
            "error": "`skills` is missing or not an object; skipped",
            "path": str(ctx.market_index_path),
            "status": STATUS_ERROR,
        }
    return {
        "ok": True,
        "skills": skills,
        "updated_at": data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
        "error": None,
        "path": str(ctx.market_index_path),
        "status": STATUS_AVAILABLE,
    }


def _skill_entry_count(directory: Path, require_skill_md: bool = False) -> int:
    count = 0
    try:
        entries = os.listdir(directory)
    except OSError:
        raise
    for name in entries:
        if name.startswith("."):
            continue
        entry = directory / name
        try:
            st = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            continue
        if require_skill_md and not (entry / "SKILL.md").is_file():
            continue
        count += 1
    return count


def _skill_tree_info(directory: Path) -> dict | None:
    """Reuse skill_market's local tree hashing for installed-skill comparison."""
    import skill_market as market

    try:
        return market.local_tree_info(directory)
    except (OSError, RuntimeError, ValueError):
        return None


def _install_index_entry_tree_hash(entry: dict) -> str | None:
    import skill_market as market

    if isinstance(entry.get("tree_hash"), str) and entry["tree_hash"]:
        return entry["tree_hash"]
    files = entry.get("files") if isinstance(entry.get("files"), list) else None
    if isinstance(files, list) and files:
        try:
            return market.files_tree_hash([f for f in files if isinstance(f, dict) and f.get("path") and f.get("sha256")])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def _installed_skill_index(ctx: "ScanContext") -> dict[str, list[dict]]:
    """Map skill name -> installed locations from public/bot/project layers."""
    result = scan_inventory(
        home=ctx.home,
        pool=ctx.pool,
        registry_path=ctx.registry_path,
        market_index_path=ctx.market_index_path,
        market_cache_path=ctx.market_cache_path,
    )
    out: dict[str, list[dict]] = {}
    for asset in result.assets:
        if asset.type != "skill":
            continue
        out.setdefault(asset.name, []).append(
            {
                "layer": asset.layer,
                "path": asset.path,
                "real_path": asset.real_path,
                "category": asset.category,
                "bot": asset.bot,
                "project": asset.project,
            }
        )
    return out


class PascalLocalProvider(Provider):
    provider_id = PROVIDER_PASCAL_LOCAL
    display_name = "Pascal Local"

    def capabilities(self) -> dict[str, bool]:
        return {
            "browse": True,
            "search": True,
            "detail": True,
            "update_check": True,
            "download_plan": False,
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        sources: list[SourceRecord] = []
        for index, category in enumerate(SKILL_CATEGORIES):
            root = ctx.pool / category
            sources.append(_local_root_source(ctx, root, "pool", f"pool-root:{index}", category, "local_source", category, False))
        try:
            bot_roots = sorted(p for p in ctx.home.joinpath(".orca/bots").glob("*/skills") if p.is_dir())
        except OSError:
            bot_roots = []
        for index, root in enumerate(bot_roots):
            label = _clean_text(root.parent.name, 80)
            sources.append(_local_root_source(ctx, root, "bots", f"bot-root:{index}", label, "bot_root", "bot", False))
        for index, rel in enumerate(CLIENTS):
            root = ctx.home / rel
            sources.append(_local_root_source(ctx, root, "clients", f"client-root:{index}", rel, "client_root", "client", True))

        registry = load_registry(ctx)
        for index, raw in enumerate(registry["sources"]):
            sources.append(_registry_source(ctx, raw, f"registry-source:{index}", "source", "skill-audit.json:sources", False))
        for index, raw in enumerate(registry["projects"]):
            sources.append(_registry_source(ctx, raw, f"registry-project:{index}", "project", "skill-audit.json:projects", True))

        market_index = load_market_index(ctx)
        for index, (key, entry) in enumerate(sorted(market_index["skills"].items())):
            if not isinstance(entry, dict):
                sources.append(
                    SourceRecord(
                        id=f"market-index:{index}",
                        provider=PROVIDER_PASCAL_LOCAL,
                        kind="market_index",
                        category="market_index",
                        name=_clean_text(key, 120) or f"index:{index}",
                        address="(invalid market index entry)",
                        origin="skill-market/index.json",
                        status=STATUS_ERROR,
                        error="market index entry is not an object",
                        capabilities=self.capabilities(),
                    )
                )
                continue
            sources.append(_market_index_source(ctx, key, entry))
        return sources

    def browse(self, ctx: "ScanContext", *, view: str | None = None, refresh: bool = False, limit: int = 200) -> dict:
        result = scan_inventory(
            home=ctx.home,
            pool=ctx.pool,
            registry_path=ctx.registry_path,
            market_index_path=ctx.market_index_path,
            market_cache_path=ctx.market_cache_path,
        )
        items = []
        for asset in result.assets:
            if asset.type != "skill":
                continue
            items.append(
                normalize_market_item(
                    {
                        "id": asset.id,
                        "provider": self.provider_id,
                        "name": asset.name,
                        "skill_id": asset.name,
                        "repo": None,
                        "source": asset.source_ref,
                        "path": asset.path,
                        "description": asset.description,
                        "version": asset.version,
                        "commit": asset.source_version,
                        "status": asset.update_status,
                        "url": asset.source_url,
                        "installed": [{"layer": asset.layer, "path": asset.path, "real_path": asset.real_path}],
                        "is_installed": True,
                        "updated_at": asset.source_installed_at,
                    },
                    provider_id=self.provider_id,
                    installed=[{"layer": asset.layer, "path": asset.path, "real_path": asset.real_path}],
                )
            )
        items.sort(key=lambda item: (item["name"].lower(), item["path"] or ""))
        try:
            limit_value = max(1, min(int(limit), MAX_MARKET_ITEMS))
        except (TypeError, ValueError):
            limit_value = 200
        return {
            "ok": True,
            "provider": self.provider_id,
            "view": view or "installed",
            "mode": "local-scan",
            "endpoint": result.pool_root,
            "fetched_at": result.generated_at,
            "cached": False,
            "total": len(items),
            "shown": min(len(items), limit_value),
            "limit": limit_value,
            "items": items[:limit_value],
            "capabilities": self.capabilities(),
            "read_only": True,
        }

    def detail(self, ctx: "ScanContext", *, skill_id: str, repo: str | None = None, refresh: bool = False) -> dict:
        result = scan_inventory(
            home=ctx.home,
            pool=ctx.pool,
            registry_path=ctx.registry_path,
            market_index_path=ctx.market_index_path,
            market_cache_path=ctx.market_cache_path,
        )
        matches = [asset for asset in result.assets if asset.type == "skill" and asset.name == skill_id]
        if not matches:
            return {
                "ok": False,
                "provider": self.provider_id,
                "capability": "detail",
                "supported": True,
                "error": f"本机没有名为 {skill_id!r} 的 Skill",
                "error_code": "not_found",
                "status": 404,
            }
        asset = matches[0]
        return {
            "ok": True,
            "provider": self.provider_id,
            "local": True,
            "name": asset.name,
            "skill_id": asset.name,
            "path": asset.path,
            "real_path": asset.real_path,
            "layer": asset.layer,
            "agents": list(asset.agents),
            "version": asset.version,
            "source": asset.source_ref,
            "source_url": asset.source_url,
            "source_version": asset.source_version,
            "update_status": asset.update_status,
            "health": [dict(item) for item in asset.health],
            "installed": [{"layer": item.layer, "path": item.path, "real_path": item.real_path} for item in matches],
            "is_installed": True,
            "frontmatter": dict(asset.frontmatter),
            "preview": asset.preview,
            "capabilities": self.capabilities(),
            "read_only": True,
        }

    def update_check(self, ctx: "ScanContext", *, refresh: bool = False, keys: list[str] | None = None) -> dict:
        """Read-only local candidate check.

        Phase 3 compares installed local assets against the recorded market
        index provenance.  Network comparison is delegated to the built-in
        providers; this method never writes or contacts the network.
        """
        index = load_market_index(ctx)
        indexed = index.get("skills") if isinstance(index.get("skills"), dict) else {}
        result = scan_inventory(
            home=ctx.home,
            pool=ctx.pool,
            registry_path=ctx.registry_path,
            market_index_path=ctx.market_index_path,
            market_cache_path=ctx.market_cache_path,
        )
        selected = set(keys) if keys else None
        items: list[dict] = []
        for asset in result.assets:
            if asset.type != "skill":
                continue
            if selected is not None and asset.path not in selected and asset.name not in selected:
                continue
            entry = indexed.get(asset.path) if isinstance(indexed, dict) else None
            if not isinstance(entry, dict):
                candidate = normalize_update_candidate(
                    {
                        "key": asset.path,
                        "name": asset.name,
                        "path": asset.path,
                        "layer": asset.layer,
                        "category": asset.category,
                        "bot": asset.bot,
                        "project": asset.project,
                        "source": {},
                        "installed_commit": asset.source_version,
                        "status": UPDATE_CANDIDATE_UNKNOWN_SOURCE,
                        "error": "无市场来源记录",
                    }
                )
            else:
                local_dir = Path(asset.real_path or asset.path)
                if not local_dir.is_dir() or local_dir.is_symlink():
                    status = UPDATE_CANDIDATE_MISSING
                    error = "本机目录不存在或已变成软链"
                    local_modified = False
                else:
                    recorded_hash = _install_index_entry_tree_hash(entry)
                    local_info = _skill_tree_info(local_dir)
                    current_hash = local_info.get("tree_hash") if isinstance(local_info, dict) else None
                    local_modified = bool(recorded_hash and current_hash and recorded_hash != current_hash)
                    status = UPDATE_CANDIDATE_LOCAL_MODIFIED if local_modified else UPDATE_CANDIDATE_UNKNOWN_SOURCE
                    error = None if local_modified else "本地无上游版本快照，暂不能判断是否有新版本"
                    if not recorded_hash or not current_hash:
                        status = UPDATE_CANDIDATE_UNCHECKABLE
                        error = "无法计算本地树哈希，不能判断是否有本地改动"
                        local_modified = False
                candidate = normalize_update_candidate(
                    {
                        "key": asset.path,
                        "name": asset.name,
                        "path": asset.path,
                        "layer": entry.get("layer") or asset.layer,
                        "category": entry.get("category") or asset.category,
                        "bot": entry.get("bot") or asset.bot,
                        "project": entry.get("project") or asset.project,
                        "source": entry.get("source") if isinstance(entry.get("source"), dict) else {},
                        "installed_commit": entry.get("commit"),
                        "latest_commit": entry.get("commit"),
                        "status": status,
                        "local_modified": local_modified,
                        "error": error,
                    }
                )
            items.append(candidate)
        return {
            "ok": True,
            "provider": self.provider_id,
            "capability": "update_check",
            "supported": True,
            "generated_at": _now_iso(),
            "items": items,
            "summary": update_candidate_summary(items),
            "warnings": [],
            "read_only": True,
            "auto_apply": False,
            "network_used": False,
        }


def _local_root_source(
    ctx: ScanContext,
    root: Path,
    origin_kind: str,
    source_id: str,
    label: str | None,
    category: str,
    source_kind: str,
    client: bool,
) -> SourceRecord:
    display = ctx.display_path(root)
    name = _clean_text(label, 120) or _clean_text(root.name, 120)
    base = SourceRecord(
        id=source_id,
        provider=PROVIDER_PASCAL_LOCAL,
        kind=source_kind,
        category=category,
        name=name,
        address=display,
        origin=f"skill-browser.py:{origin_kind}",
        local_path=display,
        capabilities={
            "browse": True,
            "search": True,
            "detail": True,
            "update_check": False,
            "download_plan": False,
        },
    )
    try:
        exists = root.exists()
    except OSError as exc:
        base.status = STATUS_ERROR
        base.error = _clean_text(f"cannot stat: {exc}", MAX_ERROR)
        return base
    if not exists:
        base.status = STATUS_MISSING
        base.detail = "Client skill directory does not exist" if client else "Skill directory does not exist"
        return base
    if not root.is_dir():
        base.status = STATUS_ERROR
        base.error = "Skill root is not a directory"
        return base
    try:
        count = _skill_entry_count(root, require_skill_md=False)
    except OSError as exc:
        base.status = STATUS_ERROR
        base.error = _clean_text(f"Skill root is not readable: {exc}", MAX_ERROR)
        return base
    base.status = STATUS_AVAILABLE
    base.skill_count = count
    base.detail = f"{count} entries"
    return base


def _registry_source(ctx: ScanContext, raw: str, source_id: str, source_kind: str, origin: str, project: bool) -> SourceRecord:
    display, resolved = resolve_display_path(ctx.home, raw)
    category = "project_root" if project else "local_source"
    base = SourceRecord(
        id=source_id,
        provider=PROVIDER_PASCAL_LOCAL,
        kind=source_kind,
        category=category,
        name=_clean_text(resolved.name if resolved else display, 120),
        address=display,
        origin=origin,
        local_path=display,
        capabilities={
            "browse": True,
            "search": True,
            "detail": True,
            "update_check": False,
            "download_plan": False,
        },
    )
    if not str(raw or "").strip():
        base.status = STATUS_ERROR
        base.error = "Source path is empty"
        base.address = "(empty path)"
        return base
    assert resolved is not None
    if not resolved.exists():
        base.status = STATUS_MISSING
        base.detail = "Project root does not exist" if project else "Directory does not exist"
        return base
    if project:
        if not resolved.is_dir():
            base.status = STATUS_ERROR
            base.error = "Project root is not a directory"
            return base
        skill_dirs = [rel for rel in (".agents/skills", ".claude/skills", "skills") if (resolved / rel).is_dir()]
        if not skill_dirs:
            base.status = STATUS_MISSING
            base.detail = "Project root has no skill directory"
            return base
        total = 0
        for rel in skill_dirs:
            try:
                total += _skill_entry_count(resolved / rel, require_skill_md=True)
            except OSError as exc:
                base.status = STATUS_ERROR
                base.error = _clean_text(f"{rel} is not readable: {exc}", MAX_ERROR)
                return base
        base.status = STATUS_AVAILABLE
        base.detail = f"{total} entries in {', '.join(skill_dirs)}"
        base.skill_count = total
        return base
    if not resolved.is_dir():
        base.status = STATUS_ERROR
        base.error = "Path is not a directory"
        return base
    try:
        count = _skill_entry_count(resolved, require_skill_md=True)
    except OSError as exc:
        base.status = STATUS_ERROR
        base.error = _clean_text(f"Directory is not readable: {exc}", MAX_ERROR)
        return base
    base.status = STATUS_AVAILABLE
    base.detail = f"{count} entries"
    base.skill_count = count
    return base


def _market_index_source(ctx: ScanContext, key: str, entry: dict) -> SourceRecord:
    raw_source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
    provider = sanitize_provider(raw_source.get("provider"))
    address = "(no source address)"
    errors: list[str] = []
    notes: list[str] = []
    redactions: list[str] = []
    had_userinfo = False
    had_query_or_fragment = False
    raw_url = raw_source.get("source_url")
    repo = sanitize_repo(raw_source.get("repo"))
    if isinstance(raw_url, str) and raw_url.strip():
        clean = sanitize_source_url(raw_url)
        had_userinfo = bool(clean["had_userinfo"])
        had_query_or_fragment = bool(clean["had_query"] or clean["had_fragment"])
        redactions = list(clean["notes"])
        if clean["ok"]:
            address = clean["display"]
            if had_userinfo:
                errors.append("Address contained credentials; userinfo was redacted")
            if clean["http"]:
                errors.append("Source URL must use HTTPS")
            if had_query_or_fragment:
                notes.append("query/fragment omitted")
        else:
            address = "(invalid source URL)"
            errors.append("Source URL is invalid")
    elif repo:
        address = repo
        notes.append("repository identifier recorded")
    else:
        errors.append("Market index entry has no source address")

    target_raw = entry.get("path") if isinstance(entry.get("path"), str) and entry.get("path", "").strip() else key
    display, resolved = resolve_display_path(ctx.home, target_raw)
    local_status = STATUS_AVAILABLE
    if not str(target_raw or "").strip():
        errors.append("Market index entry has no installed path")
        local_status = STATUS_ERROR
    elif resolved is not None:
        try:
            is_link = resolved.is_symlink()
        except OSError:
            is_link = False
        if is_link:
            errors.append("Installed path is a symlink")
            local_status = STATUS_ERROR
        elif not resolved.exists():
            local_status = STATUS_MISSING
        elif not resolved.is_dir():
            errors.append("Installed path is not a directory")
            local_status = STATUS_ERROR
        elif not (resolved / "SKILL.md").is_file():
            local_status = STATUS_MISSING
            notes.append("installed directory has no SKILL.md")

    detail_parts: list[str] = []
    layer = _clean_text(entry.get("layer"), 32)
    category = _clean_text(entry.get("category"), 64)
    bot = _clean_text(entry.get("bot"), 80)
    project = _clean_text(entry.get("project"), 120)
    if layer:
        suffix = ""
        if category:
            suffix = f"/{category}"
        elif bot:
            suffix = f"/{bot}"
        elif project:
            suffix = f"/{project}"
        detail_parts.append(f"Installed in {layer}{suffix}")
    commit = _clean_text(entry.get("commit"), 40)
    if commit:
        detail_parts.append(f"commit {commit[:12]}")
    detail_parts.extend(notes)
    status = STATUS_ERROR if errors else local_status
    return SourceRecord(
        id=f"market-index:{hashlib.sha1(key.encode('utf-8')).hexdigest()[:16]}",
        provider=provider or PROVIDER_PASCAL_LOCAL,
        kind="market_index",
        category="market_index",
        name=_clean_text(entry.get("name") or key, 120),
        address=address,
        origin="skill-market/index.json",
        status=status,
        detail=" · ".join(detail_parts) if detail_parts else None,
        error="; ".join(errors) if errors else None,
        has_userinfo=had_userinfo,
        has_query_or_fragment=had_query_or_fragment,
        redactions=redactions,
        local_path=display,
        capabilities={
            "browse": True,
            "search": True,
            "detail": True,
            "update_check": False,
            "download_plan": False,
        },
    )


class BuiltinMarketProvider(Provider):
    """Read-only adapter around the existing skills.sh / anthropics market code.

    Browse/search/detail/update-check delegate to ``skill_market`` so the
    existing whitelist, redirect validation, caching and rate-limit handling
    remain the single implementation.  Results are normalized and URLs
    sanitized before returning to callers.
    """

    def __init__(self, provider_id: str, display_name: str, address: str):
        self.provider_id = provider_id
        self.display_name = display_name
        self.address = address

    def capabilities(self) -> dict[str, bool]:
        return {
            "browse": True,
            "search": True,
            "detail": True,
            "update_check": True,
            "download_plan": True,
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        if self.provider_id == PROVIDER_SKILLS_SH:
            out: list[SourceRecord] = []
            for view, path_part in (("all-time", ""), ("hot", "hot"), ("trending", "trending")):
                info = _skills_sh_cache_summary(ctx.market_cache_path, view)
                out.append(
                    SourceRecord(
                        id=f"provider:skills.sh:{view}",
                        provider=PROVIDER_SKILLS_SH,
                        kind="market_provider",
                        category="market_provider",
                        name=f"skills.sh · {view}",
                        address=f"https://www.skills.sh/{path_part}",
                        origin="skill_market.py",
                        status=info["status"],
                        detail=info["detail"],
                        error=info["error"],
                        skill_count=info["skill_count"],
                        capabilities=self.capabilities(),
                    )
                )
            return out
        info = _anthropics_cache_summary(ctx.market_cache_path)
        return [
            SourceRecord(
                id="provider:anthropics",
                provider=PROVIDER_ANTHROPICS,
                kind="market_provider",
                category="market_provider",
                name="anthropics/skills",
                address="https://github.com/anthropics/skills",
                origin="skill_market.py",
                status=info["status"],
                detail=info["detail"],
                error=info["error"],
                skill_count=info["skill_count"],
                capabilities=self.capabilities(),
            )
        ]

    def browse(self, ctx: "ScanContext", *, view: str | None = None, refresh: bool = False, limit: int = 200) -> dict:
        import skill_market as market

        try:
            if self.provider_id == PROVIDER_SKILLS_SH:
                raw = market.skills_sh_list(view or "all-time", refresh=refresh)
            else:
                raw = market.anthropics_list(refresh=refresh)
        except market.MarketError as exc:
            return {
                "ok": False,
                "provider": self.provider_id,
                "capability": "browse",
                "supported": True,
                "error": _clean_text(str(exc), MAX_ERROR),
                "error_code": getattr(exc, "code", "upstream_error"),
                "status": getattr(exc, "status", 502),
                "items": [],
                "total": 0,
                "shown": 0,
                "cached": False,
            }
        installed = _installed_skill_index(ctx)
        items = []
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("skill_id")
            items.append(normalize_market_item(item, provider_id=self.provider_id, installed=installed.get(name, [])))
        try:
            limit_value = max(1, min(int(limit), MAX_MARKET_ITEMS))
        except (TypeError, ValueError):
            limit_value = 200
        return {
            "ok": True,
            "provider": self.provider_id,
            "view": raw.get("view") or view or ("all-time" if self.provider_id == PROVIDER_SKILLS_SH else "skills"),
            "mode": raw.get("mode"),
            "endpoint": raw.get("endpoint") or self.address,
            "fetched_at": raw.get("fetched_at"),
            "cached": bool(raw.get("cached")),
            "stale": bool(raw.get("stale")),
            "warning": _clean_text(raw.get("warning"), MAX_ERROR) or None,
            "api_note": _clean_text(raw.get("api_note"), 300) or None,
            "commit": raw.get("commit"),
            "repo": raw.get("repo"),
            "stars": raw.get("stars"),
            "repo_description": raw.get("repo_description"),
            "total": len(items),
            "shown": min(len(items), limit_value),
            "limit": limit_value,
            "items": items[:limit_value],
            "capabilities": self.capabilities(),
        }

    def detail(self, ctx: "ScanContext", *, skill_id: str, repo: str | None = None, refresh: bool = False) -> dict:
        import skill_market as market

        try:
            skill_id = market._valid_name(skill_id)
        except market.MarketError as exc:
            return {
                "ok": False,
                "provider": self.provider_id,
                "capability": "detail",
                "supported": True,
                "error": _clean_text(str(exc), MAX_ERROR),
                "error_code": getattr(exc, "code", "validation_error"),
                "status": getattr(exc, "status", 400),
            }
        installed = _installed_skill_index(ctx).get(skill_id, [])
        # Prefer a local installed copy, matching existing market detail.
        for hit in installed:
            real = hit.get("real_path")
            if not real:
                continue
            entry_file = Path(real) / "SKILL.md"
            if not entry_file.is_file() or entry_file.is_symlink():
                continue
            try:
                data = _read_bytes_limited(entry_file, MAX_TEXT_BYTES)
                text = data.decode("utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            frontmatter, raw = parse_frontmatter(text)
            return {
                "ok": True,
                "provider": self.provider_id,
                "local": True,
                "name": skill_id,
                "skill_id": skill_id,
                "repo": repo or (market.ANTHROPICS_REPO if self.provider_id == PROVIDER_ANTHROPICS else ""),
                "path": str(entry_file),
                "installed": installed,
                "is_installed": True,
                "frontmatter": frontmatter,
                "frontmatter_raw": raw,
                "content": text,
                "note": "从本机已安装副本读取 SKILL.md",
                "capabilities": self.capabilities(),
            }
        payload = {"provider": self.provider_id, "skill_id": skill_id, "name": skill_id, "repo": repo or ""}
        try:
            data = market.fetch_remote_skill_md(payload, refresh=refresh)
        except market.MarketError as exc:
            return {
                "ok": False,
                "provider": self.provider_id,
                "capability": "detail",
                "supported": True,
                "error": _clean_text(str(exc), MAX_ERROR),
                "error_code": getattr(exc, "code", "upstream_error"),
                "status": getattr(exc, "status", 502),
            }
        raw_url = data.get("source_url")
        clean = sanitize_source_url(raw_url) if isinstance(raw_url, str) and raw_url.strip() else None
        data["source_url"] = clean["display"] if clean and clean["ok"] else None
        data["provider"] = self.provider_id
        data["installed"] = installed
        data["is_installed"] = bool(installed)
        data["local"] = False
        data["capabilities"] = self.capabilities()
        return data

    def update_check(self, ctx: "ScanContext", *, refresh: bool = False, keys: list[str] | None = None) -> dict:
        import skill_market as market

        try:
            raw = market.check_updates(force=refresh, keys=keys) if keys is not None else market.check_updates(force=refresh)
        except market.MarketError as exc:
            return {
                "ok": False,
                "provider": self.provider_id,
                "capability": "update_check",
                "supported": True,
                "error": _clean_text(str(exc), MAX_ERROR),
                "error_code": getattr(exc, "code", "upstream_error"),
                "items": [],
                "summary": update_candidate_summary([]),
            }
        items = [
            normalize_update_candidate(item)
            for item in (raw.get("items") or [])
            if isinstance(item, dict)
        ]
        return {
            "ok": True,
            "provider": self.provider_id,
            "capability": "update_check",
            "supported": True,
            "generated_at": raw.get("generated_at") or _now_iso(),
            "index_path": raw.get("index_path"),
            "items": items,
            "summary": update_candidate_summary(items),
            "warnings": list(raw.get("warnings") or []),
            "read_only": True,
            "auto_apply": False,
        }


def _cache_files(cache_dir: Path, prefix: str) -> tuple[list[Path], str | None]:
    if not cache_dir.exists():
        return [], None
    if not cache_dir.is_dir():
        return [], "Market cache path is not a directory"
    try:
        return sorted(p for p in cache_dir.iterdir() if p.name.startswith(prefix) and p.name.endswith(".json")), None
    except OSError as exc:
        return [], f"Market cache is not readable: {exc}"


def _skills_sh_cache_summary(cache_dir: Path, view: str) -> dict:
    files, error = _cache_files(cache_dir, "skills-sh-")
    if error:
        return {"status": STATUS_ERROR, "detail": "Market cache is not readable", "error": _clean_text(error, MAX_ERROR), "skill_count": None}
    matching = [p for p in files if p.stem[len("skills-sh-"):].lower() == view.lower()]
    if not matching:
        return {"status": STATUS_UNVERIFIED, "detail": "Built-in provider; no cached view yet", "error": None, "skill_count": None}
    counts: list[int] = []
    fetched: list[str] = []
    errors: list[str] = []
    for path in matching:
        data, err = _read_json_object(path)
        if err:
            errors.append(f"{path.name}: {err}")
            continue
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        provider = payload.get("provider")
        if provider is not None and provider != PROVIDER_SKILLS_SH:
            errors.append(f"{path.name}: provider mismatch")
            continue
        count = payload.get("count")
        if isinstance(count, int):
            counts.append(count)
        elif isinstance(payload.get("items"), list):
            counts.append(len(payload["items"]))
        fetched_at = payload.get("fetched_at") or data.get("fetched_at")
        if isinstance(fetched_at, str):
            fetched.append(_clean_text(fetched_at, 80))
    if not counts and not fetched:
        return {
            "status": STATUS_ERROR,
            "detail": f"skills.sh {view} cache could not be parsed",
            "error": _clean_text("; ".join(errors) or "unrecognized cache metadata", MAX_ERROR),
            "skill_count": None,
        }
    detail = "Built-in provider; cached"
    if counts:
        detail += f", {max(counts)} entries"
    if fetched:
        detail += f" · fetched {sorted(fetched)[-1]}"
    if errors:
        detail += f" · {len(errors)} cache file(s) unreadable"
    return {"status": STATUS_AVAILABLE, "detail": detail, "error": None, "skill_count": max(counts) if counts else None}


def _anthropics_cache_summary(cache_dir: Path) -> dict:
    files, error = _cache_files(cache_dir, "anthropics-")
    if error:
        return {"status": STATUS_ERROR, "detail": "Market cache is not readable", "error": _clean_text(error, MAX_ERROR), "skill_count": None}
    if not files:
        return {"status": STATUS_UNVERIFIED, "detail": "Built-in provider; no local market cache yet", "error": None, "skill_count": None}
    best: tuple[float, str, int] | None = None
    errors: list[str] = []
    for path in files:
        data, err = _read_json_object(path)
        if err:
            errors.append(f"{path.name}: {err}")
            continue
        descriptions = data.get("descriptions")
        if not isinstance(descriptions, dict):
            errors.append(f"{path.name}: cache file has no descriptions map")
            continue
        commit_raw = data.get("commit")
        commit = _clean_text(commit_raw, 12) if isinstance(commit_raw, str) else ""
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0.0
        candidate = (modified, commit, len(descriptions))
        if best is None or candidate[0] >= best[0]:
            best = candidate
    if best is None:
        return {
            "status": STATUS_ERROR,
            "detail": "anthropics/skills cache could not be parsed",
            "error": _clean_text("; ".join(errors), MAX_ERROR),
            "skill_count": None,
        }
    _, commit, count = best
    detail = f"Built-in provider; cache: {count} skills"
    if commit:
        detail += f" @ {commit}"
    if errors:
        detail += f" · {len(errors)} cache file(s) unreadable"
    return {"status": STATUS_AVAILABLE, "detail": detail, "error": None, "skill_count": count}


class SkillAdapter(AssetAdapter):
    asset_type = "skill"

    def capabilities(self) -> dict[str, Any]:
        return {
            "discover": True,
            "describe": True,
            "health": True,
            "supports_write": False,
            "write_level": ASSET_READ_ONLY,
            "write_via": "skill_ops",
            "write_actions": ["install", "update", "uninstall", "rollback"],
            "write_sources": ["marketplace", "local_path", "local_git"],
            "notes": "Writes require an explicit OperationPlan confirmation token and stay inside Skill whitelist roots; enable/disable remains unsupported.",
            "supported": True,
            "scan_only": False,
            "note": "Scanning is read-only; confirmed writes are handled separately by skill_ops with backup and rollback.",
        }


def _adapter_asset(
    *,
    asset_id: str,
    name: str,
    asset_type: str,
    layer: str,
    agents: list[str],
    description: str,
    path: str,
    real_path: str | None,
    config_path: str | None,
    source_ref: str,
    source_id: str,
    source_name: str,
    version: str | None = None,
    enabled: bool | None = True,
    transport: str | None = None,
    command: str | None = None,
    endpoint: str | None = None,
    events: list[str] | None = None,
    credentials_present: bool = False,
    permissions: list[str] | None = None,
    provider_name: str | None = None,
    source_scope: str | None = None,
    capabilities: dict[str, str] | None = None,
) -> AssetRecord:
    return AssetRecord(
        id=asset_id,
        name=name,
        type=asset_type,
        layer=layer,
        agents=sorted(set(agents)),
        description=_clean_text(description, MAX_DESCRIPTION),
        path=path,
        real_path=real_path,
        kind="config" if config_path else "entry",
        link_target=None,
        source_ref=source_ref,
        version=version,
        enabled=enabled,
        health=[],
        errors=[],
        source_url=None,
        source_version=version,
        source_id=source_id,
        source_name=source_name,
        merge_key=f"{asset_type}:{name}:{source_ref}",
        occurrences=[path],
        update_status=UPDATE_NOT_CHECKED,
        permissions=list(permissions or []),
        capabilities=capabilities or {
            "scan": ASSET_READ_ONLY,
            "install": ASSET_READ_ONLY,
            "update": ASSET_READ_ONLY,
            "uninstall": ASSET_READ_ONLY,
        },
        config_path=config_path,
        transport=transport,
        events=sorted(set(events or [])),
        command=command,
        endpoint=endpoint,
        credentials_present=credentials_present,
        provider_name=provider_name,
        source_scope=source_scope,
    )


def _mcp_entry(
    name: str,
    cfg: dict,
    *,
    agent: str,
    config_path: Path,
    source_id: str,
    source_name: str,
    scope: str,
    layer: str = "config",
) -> AssetRecord:
    raw_url = cfg.get("url") or cfg.get("serverUrl") or cfg.get("server_url")
    endpoint = None
    credentials_present = False
    transport = "stdio"
    if isinstance(raw_url, str) and raw_url.strip():
        transport = "http"
        clean = sanitize_source_url(raw_url)
        if clean["ok"]:
            endpoint = clean["display"]
            credentials_present = bool(clean["had_userinfo"] or clean["had_query"])
        else:
            endpoint = "(invalid URL)"
    elif cfg.get("command"):
        transport = "stdio"
    elif isinstance(cfg.get("type"), str) and cfg["type"].lower() in ("remote", "http", "sse"):
        transport = "http"
    elif isinstance(cfg.get("type"), str) and cfg["type"].lower() in ("local", "stdio"):
        transport = "stdio"
    raw_command = cfg.get("command")
    command = sanitize_command(raw_command) if raw_command is not None else None
    enabled = _bool_or_none(cfg.get("enabled"))
    permissions = []
    if cfg.get("env") or cfg.get("environment") or cfg.get("http_headers") or cfg.get("headers"):
        permissions.append("credentials/config via env/headers (values are not read into the model)")
        credentials_present = True
    asset = _adapter_asset(
        asset_id=f"mcp:{agent}:{name}",
        name=name,
        asset_type="mcp",
        layer=layer,
        agents=[agent],
        description=f"MCP server ({transport}) configured for {agent}",
        path=str(config_path),
        real_path=str(config_path.resolve()) if config_path.exists() else None,
        config_path=str(config_path),
        source_ref=f"{agent}:mcp/{name}",
        source_id=source_id,
        source_name=source_name,
        enabled=True if enabled is None else enabled,
        transport=transport,
        command=command,
        endpoint=endpoint,
        credentials_present=credentials_present,
        permissions=permissions,
        provider_name="mcp",
        source_scope=scope,
    )
    asset.flags = ["config"]
    if enabled is False:
        asset.flags.append("disabled")
        _with_health(asset, "disabled", SEVERITY_INFO, "MCP server is disabled in configuration", asset.path)
    if transport == "http" and not endpoint:
        _with_health(asset, "missing_metadata", SEVERITY_WARNING, "HTTP MCP server has no usable URL", asset.path)
    if transport == "stdio" and not command:
        _with_health(asset, "missing_metadata", SEVERITY_WARNING, "stdio MCP server has no command", asset.path)
    return asset


def _mcp_sources(ctx: ScanContext) -> list[SourceRecord]:
    out: list[SourceRecord] = []
    candidates = [
        ctx.home / ".codex/config.toml",
        ctx.home / ".claude.json",
        ctx.home / ".claude/settings.json",
        ctx.home / ".pi/agent/mcp.json",
        ctx.home / ".config/opencode/opencode.json",
        ctx.home / ".dsh/settings.yaml",
    ]
    for path in candidates:
        relative = ctx.rel(path)
        exists = path.is_file()
        out.append(
            SourceRecord(
                id=f"mcp-config:{relative}",
                provider=PROVIDER_PASCAL_LOCAL,
                kind="mcp_config",
                category="asset_config",
                name=relative,
                address=str(path),
                origin="phase2:mcp",
                status=STATUS_AVAILABLE if exists else STATUS_MISSING,
                detail="MCP configuration file (structure only; env/header values are not read into the model)" if exists else "MCP configuration file not present",
                error=None,
                local_path=str(path),
                capabilities={"browse": True, "search": True, "detail": True, "update_check": False, "download_plan": False},
            )
        )
    return out


def _parse_toml_file(path: Path) -> tuple[dict | None, str | None]:
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover
        return None, "tomllib unavailable"
    try:
        raw = _read_bytes_limited(path)
        data = tomllib.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return None, "TOML root must be a table"
    return data, None


class McpAdapter(AssetAdapter):
    asset_type = "mcp"

    def capabilities(self) -> dict[str, Any]:
        return {
            "discover": True,
            "describe": True,
            "health": True,
            "supports_write": False,
            "write_level": ASSET_READ_ONLY,
            "supported": True,
            "note": "Phase 2 read-only discovery from Codex/Claude/Pi/OpenCode/DSH configs; env/header values are never returned.",
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        return _mcp_sources(ctx)

    def discover(self, ctx: ScanContext) -> list[AssetRecord]:
        records: list[AssetRecord] = []
        codex_config = ctx.home / ".codex/config.toml"
        data, _err = _parse_toml_file(codex_config)
        if data:
            servers = data.get("mcp_servers")
            if isinstance(servers, dict):
                for name, cfg in sorted(servers.items()):
                    if isinstance(cfg, dict) and isinstance(name, str) and name.strip():
                        records.append(_mcp_entry(name, cfg, agent="codex", config_path=codex_config, source_id="mcp-config:.codex/config.toml", source_name=".codex/config.toml", scope="user"))

        for rel, agent, key in (
            (".claude.json", "claude", "mcpServers"),
            (".claude/settings.json", "claude", "mcpServers"),
            (".pi/agent/mcp.json", "pi", "mcpServers"),
            (".config/opencode/opencode.json", "opencode", "mcp"),
        ):
            path = ctx.home / rel
            if not path.is_file():
                continue
            payload, _err = _read_json_object(path)
            if not payload:
                continue
            servers = payload.get(key)
            if isinstance(servers, dict):
                for name, cfg in sorted(servers.items()):
                    if isinstance(cfg, dict) and isinstance(name, str) and name.strip():
                        records.append(_mcp_entry(name, cfg, agent=agent, config_path=path, source_id=f"mcp-config:{rel}", source_name=rel, scope="user"))
            # Claude per-project MCP servers: only record names/config presence,
            # never project data or credentials.
            if rel == ".claude.json":
                projects = payload.get("projects")
                if isinstance(projects, dict):
                    for project_path, project_cfg in sorted(projects.items()):
                        if not isinstance(project_cfg, dict):
                            continue
                        project_servers = project_cfg.get("mcpServers")
                        if not isinstance(project_servers, dict):
                            continue
                        project_name = Path(str(project_path)).name or "project"
                        for name, cfg in sorted(project_servers.items()):
                            if isinstance(cfg, dict) and isinstance(name, str) and name.strip():
                                records.append(_mcp_entry(name, cfg, agent=agent, config_path=path, source_id=f"mcp-config:{rel}", source_name=rel, scope=f"project:{project_name}", layer="project"))
        return records


class PluginAdapter(AssetAdapter):
    asset_type = "plugin"

    def capabilities(self) -> dict[str, Any]:
        return {
            "discover": True,
            "describe": True,
            "health": True,
            "supports_write": False,
            "write_level": ASSET_READ_ONLY,
            "supported": True,
            "note": "Phase 2 read-only discovery from Claude/Codex/OpenCode manifests and DSH profile config; no enable/disable writes.",
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        out = []
        for rel, label in (
            (".claude/plugins/installed_plugins.json", "Claude installed plugins"),
            (".claude/settings.json", "Claude settings"),
            (".codex/config.toml", "Codex plugins"),
            (".config/opencode/plugins", "OpenCode plugins"),
            (".dsh/profiles", "DSH profiles"),
        ):
            path = ctx.home / rel
            out.append(
                SourceRecord(
                    id=f"plugin-source:{rel}",
                    provider=PROVIDER_PASCAL_LOCAL,
                    kind="plugin_source",
                    category="asset_config",
                    name=label,
                    address=str(path),
                    origin="phase2:plugin",
                    status=STATUS_AVAILABLE if path.exists() else STATUS_MISSING,
                    detail="Read-only plugin discovery",
                    error=None,
                    local_path=str(path),
                    capabilities={"browse": True, "search": True, "detail": True, "update_check": False, "download_plan": False},
                )
            )
        return out

    def discover(self, ctx: ScanContext) -> list[AssetRecord]:
        records: list[AssetRecord] = []
        # Claude installed_plugins.json
        claude_installed = ctx.home / ".claude/plugins/installed_plugins.json"
        payload, _err = _read_json_object(claude_installed)
        if payload:
            plugins = payload.get("plugins")
            if isinstance(plugins, dict):
                for plugin_id, entries in sorted(plugins.items()):
                    entry_list = entries if isinstance(entries, list) else []
                    install_path = None
                    version = None
                    scope = None
                    for entry in entry_list:
                        if not isinstance(entry, dict):
                            continue
                        install_path = install_path or (entry.get("installPath") if isinstance(entry.get("installPath"), str) else None)
                        version = version or _clean_text(entry.get("version"), 64) or None
                        scope = scope or _clean_text(entry.get("scope"), 32) or None
                    plugin_dir = Path(install_path) if install_path else None
                    exists = bool(plugin_dir and plugin_dir.is_dir())
                    asset = _adapter_asset(
                        asset_id=f"plugin:claude:{plugin_id}",
                        name=plugin_id,
                        asset_type="plugin",
                        layer="config",
                        agents=["claude"],
                        description="Claude installed plugin",
                        path=install_path or str(claude_installed),
                        real_path=str(plugin_dir.resolve()) if exists and plugin_dir else None,
                        config_path=str(claude_installed),
                        source_ref="claude:plugins",
                        source_id="plugin-source:.claude/plugins/installed_plugins.json",
                        source_name="Claude installed plugins",
                        version=version,
                        enabled=True,
                        permissions=[f"scope={scope}"] if scope else [],
                        provider_name="claude",
                        source_scope=scope,
                    )
                    asset.flags = ["plugin"]
                    if not exists:
                        asset.enabled = False
                        asset.flags.append("missing")
                        _with_health(asset, "missing_path", SEVERITY_WARNING, "Installed plugin path is missing on disk", asset.path)
                    records.append(asset)
        # Claude settings enabledPlugins (enabled/disabled state)
        claude_settings = ctx.home / ".claude/settings.json"
        settings_payload, _err = _read_json_object(claude_settings)
        if settings_payload:
            enabled_plugins = settings_payload.get("enabledPlugins")
            if isinstance(enabled_plugins, dict):
                for plugin_id, enabled in sorted(enabled_plugins.items()):
                    if not isinstance(plugin_id, str) or not isinstance(enabled, bool):
                        continue
                    asset = _adapter_asset(
                        asset_id=f"plugin:claude:settings:{plugin_id}",
                        name=plugin_id,
                        asset_type="plugin",
                        layer="config",
                        agents=["claude"],
                        description="Claude plugin setting",
                        path=str(claude_settings),
                        real_path=str(claude_settings.resolve()) if claude_settings.exists() else None,
                        config_path=str(claude_settings),
                        source_ref="claude:enabledPlugins",
                        source_id="plugin-source:.claude/settings.json",
                        source_name="Claude settings",
                        enabled=enabled,
                        provider_name="claude",
                        source_scope="user",
                    )
                    asset.flags = ["plugin", "enabled" if enabled else "disabled"]
                    if not enabled:
                        _with_health(asset, "disabled", SEVERITY_INFO, "Plugin is disabled in Claude settings", asset.path)
                    records.append(asset)
        # Codex plugins
        codex_config = ctx.home / ".codex/config.toml"
        codex_data, _err = _parse_toml_file(codex_config)
        if codex_data:
            plugins = codex_data.get("plugins")
            if isinstance(plugins, dict):
                for plugin_id, cfg in sorted(plugins.items()):
                    if not isinstance(plugin_id, str):
                        continue
                    enabled = _bool_or_none(cfg.get("enabled")) if isinstance(cfg, dict) else None
                    asset = _adapter_asset(
                        asset_id=f"plugin:codex:{plugin_id}",
                        name=plugin_id,
                        asset_type="plugin",
                        layer="config",
                        agents=["codex"],
                        description="Codex plugin setting",
                        path=str(codex_config),
                        real_path=str(codex_config.resolve()) if codex_config.exists() else None,
                        config_path=str(codex_config),
                        source_ref="codex:plugins",
                        source_id="plugin-source:.codex/config.toml",
                        source_name="Codex plugins",
                        enabled=True if enabled is None else enabled,
                        provider_name="codex",
                        source_scope="user",
                    )
                    asset.flags = ["plugin", "enabled" if enabled is not False else "disabled"]
                    records.append(asset)
        # OpenCode plugin directory entries
        opencode_plugins = ctx.home / ".config/opencode/plugins"
        if opencode_plugins.is_dir():
            try:
                names = sorted(opencode_plugins.iterdir())
            except OSError:
                names = []
            for entry in names:
                if entry.name.startswith("."):
                    continue
                asset = _adapter_asset(
                    asset_id=f"plugin:opencode:{entry.name}",
                    name=entry.name,
                    asset_type="plugin",
                    layer="config",
                    agents=["opencode"],
                    description="OpenCode plugin entry",
                    path=str(entry),
                    real_path=str(entry.resolve()) if entry.exists() else None,
                    config_path=str(opencode_plugins),
                    source_ref="opencode:plugins",
                    source_id="plugin-source:.config/opencode/plugins",
                    source_name="OpenCode plugins",
                    enabled=True,
                    provider_name="opencode",
                    source_scope="user",
                )
                asset.flags = ["plugin", "dir" if entry.is_dir() else "file"]
                records.append(asset)
        # DSH profile plugin declarations (structure only; no secrets)
        dsh_profiles = ctx.home / ".dsh/profiles"
        if dsh_profiles.is_dir():
            try:
                profiles = sorted(p for p in dsh_profiles.iterdir() if p.is_dir())
            except OSError:
                profiles = []
            for profile in profiles:
                for filename in ("cordis.patch.yml", "cordis.yml"):
                    config = profile / filename
                    if not config.is_file():
                        continue
                    declarations = _parse_dsh_plugin_declarations(config)
                    for name in declarations:
                        asset = _adapter_asset(
                            asset_id=f"plugin:dsh:{profile.name}:{name}",
                            name=name,
                            asset_type="plugin",
                            layer="config",
                            agents=["dsh"],
                            description=f"DSH profile plugin declaration ({profile.name})",
                            path=str(config),
                            real_path=str(config.resolve()) if config.exists() else None,
                            config_path=str(config),
                            source_ref=f"dsh:{profile.name}:plugins",
                            source_id="plugin-source:.dsh/profiles",
                            source_name="DSH profiles",
                            enabled=True,
                            provider_name="dsh",
                            source_scope=profile.name,
                        )
                        asset.flags = ["plugin", "declared"]
                        records.append(asset)
        return records


def _parse_dsh_plugin_declarations(path: Path) -> list[str]:
    """Read only DSH plugin declaration names from a cordis YAML file.

    Values (URLs, env, keys) are never returned.  We look for plugin entries
    under a `plugins:` section (including nested preset plugins lists) and
    capture the package-style `name:` values.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    names: list[str] = []
    in_plugins = False
    plugins_indent = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if stripped == "plugins:" or stripped.startswith("plugins: #"):
            in_plugins = True
            plugins_indent = indent
            continue
        if in_plugins and indent <= plugins_indent and not stripped.startswith("-"):
            in_plugins = False
        if not in_plugins:
            continue
        if stripped.startswith("- "):
            rest = stripped[2:].strip()
            rest = rest.strip("\"'")
            if rest and ":" not in rest and re.match(r"^[@A-Za-z0-9._/-]+$", rest):
                names.append(_clean_text(rest, 120))
                continue
            key, _, value = rest.partition(":")
            key = key.strip()
            value = value.strip().strip("\"'")
            if key in ("name", "id") and value and re.match(r"^[@A-Za-z0-9._/-]+$", value):
                if key == "name":
                    names.append(_clean_text(value, 120))
            continue
        if stripped.startswith("name:"):
            value = stripped.split(":", 1)[1].strip().strip("\"'")
            if value and re.match(r"^[@A-Za-z0-9._/-]+$", value):
                names.append(_clean_text(value, 120))
    # Preserve order and dedupe
    return list(dict.fromkeys(item for item in names if item))


class HookAdapter(AssetAdapter):
    asset_type = "hook"

    def capabilities(self) -> dict[str, Any]:
        return {
            "discover": True,
            "describe": True,
            "health": True,
            "supports_write": False,
            "write_level": ASSET_READ_ONLY,
            "supported": True,
            "note": "Phase 2 read-only discovery from Claude/Codex/DSH hook config; commands are summarized without argument values or env.",
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        out = []
        for rel in (".claude/settings.json", ".codex/hooks.json", ".codex/config.toml", ".dsh/settings.yaml"):
            path = ctx.home / rel
            out.append(
                SourceRecord(
                    id=f"hook-source:{rel}",
                    provider=PROVIDER_PASCAL_LOCAL,
                    kind="hook_source",
                    category="asset_config",
                    name=rel,
                    address=str(path),
                    origin="phase2:hook",
                    status=STATUS_AVAILABLE if path.is_file() else STATUS_MISSING,
                    detail="Read-only hook configuration source",
                    error=None,
                    local_path=str(path),
                    capabilities={"browse": True, "search": True, "detail": True, "update_check": False, "download_plan": False},
                )
            )
        return out

    def discover(self, ctx: ScanContext) -> list[AssetRecord]:
        records: list[AssetRecord] = []
        # Claude hooks in settings.json
        claude_settings = ctx.home / ".claude/settings.json"
        claude_data, _err = _read_json_object(claude_settings)
        if claude_data:
            hooks = claude_data.get("hooks")
            if isinstance(hooks, dict):
                for event, entries in sorted(hooks.items()):
                    if not isinstance(event, str):
                        continue
                    for index, entry in enumerate(entries if isinstance(entries, list) else []):
                        if not isinstance(entry, dict):
                            continue
                        items = entry.get("hooks")
                        command = None
                        matcher = _clean_text(entry.get("matcher"), 80) if isinstance(entry.get("matcher"), str) else None
                        for hook in items if isinstance(items, list) else []:
                            if isinstance(hook, dict):
                                raw_cmd = hook.get("command")
                                if isinstance(raw_cmd, str):
                                    command = _summarize_hook_command(raw_cmd)
                                    break
                        name = f"claude:{event}:{index}"
                        asset = _adapter_asset(
                            asset_id=f"hook:claude:{event}:{index}",
                            name=name,
                            asset_type="hook",
                            layer="config",
                            agents=["claude"],
                            description=f"Claude {event} hook",
                            path=str(claude_settings),
                            real_path=str(claude_settings.resolve()) if claude_settings.exists() else None,
                            config_path=str(claude_settings),
                            source_ref=f"claude:hooks:{event}",
                            source_id="hook-source:.claude/settings.json",
                            source_name=".claude/settings.json",
                            enabled=True,
                            command=command,
                            events=[event],
                            permissions=[f"matcher={matcher}"] if matcher else [],
                            provider_name="claude",
                            source_scope="user",
                        )
                        asset.flags = ["hook", "executable"]
                        if not command:
                            _with_health(asset, "missing_metadata", SEVERITY_WARNING, "Hook has no readable command summary", asset.path)
                        records.append(asset)
        # Codex hooks.json (hooks are tracked in config.toml under hooks.state keys)
        codex_hooks = ctx.home / ".codex/hooks.json"
        codex_hooks_data, _err = _read_json_object(codex_hooks)
        if codex_hooks_data:
            hooks = codex_hooks_data.get("hooks")
            if isinstance(hooks, dict):
                for event, entries in sorted(hooks.items()):
                    if not isinstance(event, str):
                        continue
                    for index, entry in enumerate(entries if isinstance(entries, list) else []):
                        if not isinstance(entry, dict):
                            continue
                        command = None
                        items = entry.get("hooks")
                        for hook in items if isinstance(items, list) else []:
                            if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                                command = _summarize_hook_command(hook["command"])
                                break
                        normalized_event = _normalize_hook_event(event)
                        asset = _adapter_asset(
                            asset_id=f"hook:codex:event:{normalized_event}:{index}",
                            name=f"codex:{normalized_event}:{index}",
                            asset_type="hook",
                            layer="config",
                            agents=["codex"],
                            description=f"Codex {event} hook",
                            path=str(codex_hooks),
                            real_path=str(codex_hooks.resolve()) if codex_hooks.exists() else None,
                            config_path=str(codex_hooks),
                            source_ref=f"codex:hooks:{normalized_event}:{index}",
                            source_id="hook-source:.codex/hooks.json",
                            source_name=".codex/hooks.json",
                            enabled=True,
                            command=command,
                            events=[normalized_event],
                            provider_name="codex",
                            source_scope="user",
                        )
                        asset.flags = ["hook", "executable"]
                        records.append(asset)
        # Codex hooks.state trust/enabled map
        codex_config = ctx.home / ".codex/config.toml"
        codex_data, _err = _parse_toml_file(codex_config)
        if codex_data:
            hooks = codex_data.get("hooks")
            state = hooks.get("state") if isinstance(hooks, dict) else None
            if isinstance(state, dict):
                for key, info in sorted(state.items()):
                    if not isinstance(key, str):
                        continue
                    enabled = _bool_or_none(info.get("enabled")) if isinstance(info, dict) else None
                    parts = key.split(":")
                    event = _normalize_hook_event(parts[-3] if len(parts) >= 3 else "hook")
                    asset = _adapter_asset(
                        asset_id=f"hook:codex:event:{event}:{parts[-2] if len(parts) >= 2 else '0'}",
                        name=f"codex:{event}:{parts[-2] if len(parts) >= 2 else '0'}",
                        asset_type="hook",
                        layer="state",
                        agents=["codex"],
                        description=f"Codex {event} hook trust state",
                        path=str(codex_config),
                        real_path=str(codex_config.resolve()) if codex_config.exists() else None,
                        config_path=str(codex_config),
                        source_ref=f"codex:hooks:{event}:{parts[-2] if len(parts) >= 2 else '0'}",
                        source_id="hook-source:.codex/config.toml",
                        source_name=".codex/config.toml",
                        enabled=True if enabled is None else enabled,
                        events=[event],
                        provider_name="codex",
                        source_scope="state",
                    )
                    asset.flags = ["hook", "state"]
                    records.append(asset)
        return records


def _summarize_hook_command(raw: str) -> str | None:
    """Extract a safe summary of a hook command.

    Only the executable basename (or first short token) is returned so inline
    payloads, environment values, and secrets are never reflected into the
    domain model or UI.  This is intentionally not an execution command.
    """
    text = raw.strip()
    if not text:
        return None
    # If the command is a wrapper shell snippet, derive a stable label without
    # exposing its payload.
    if text.startswith("if ") or text.startswith("sh ") or text.startswith("/bin/sh") or " -c " in text[:40]:
        if "claude-hook.sh" in text:
            return "claude-hook.sh"
        if "codex" in text.lower():
            return "codex hook"
        return "shell hook"
    if text.startswith(": "):
        # Shell no-op prefix used by agent hook wrappers.
        if "orca-agent-hook" in text:
            return "orca-agent-hook"
        if "claude-hook" in text:
            return "claude-hook.sh"
        return "shell hook"
    tokens = text.split()
    first = tokens[0].strip("\"'")
    base = os.path.basename(first)
    if base:
        return _clean_text(base, 80)
    return "hook"


def _normalize_hook_event(event: str) -> str:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(event or "")).lower()
    return text or "hook"


KNOWN_CLI_NAMES = (
    "node",
    "npm",
    "npx",
    "pnpm",
    "yarn",
    "bun",
    "python3",
    "pip3",
    "uv",
    "git",
    "gh",
    "jq",
    "curl",
    "rg",
    "magpie",
    "orca",
    "codex",
    "claude",
    "swiftc",
    "browser-use",
    "ego-browser",
)


def _which(name: str, search_path: str) -> str | None:
    for directory in (search_path or "").split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / name
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


class CliAdapter(AssetAdapter):
    asset_type = "cli"

    def capabilities(self) -> dict[str, Any]:
        return {
            "discover": True,
            "describe": True,
            "health": True,
            "supports_write": False,
            "write_level": ASSET_READ_ONLY,
            "supported": True,
            "note": "Phase 2 read-only CLI discovery from PATH and known binary names; no version execution and no install/update writes.",
        }

    def discover_sources(self, ctx: ScanContext) -> list[SourceRecord]:
        dirs = [d for d in (ctx.command_search_path or "").split(os.pathsep) if d]
        return [
            SourceRecord(
                id="cli-source:path",
                provider=PROVIDER_PASCAL_LOCAL,
                kind="cli_path",
                category="asset_config",
                name="PATH",
                address=":".join(dirs[:8]) + ("…" if len(dirs) > 8 else ""),
                origin="phase2:cli",
                status=STATUS_AVAILABLE if dirs else STATUS_UNVERIFIED,
                detail="Read-only executable discovery on PATH; versions are not executed",
                error=None,
                local_path=None,
                capabilities={"browse": True, "search": True, "detail": True, "update_check": False, "download_plan": False},
            )
        ]

    def discover(self, ctx: ScanContext) -> list[AssetRecord]:
        records: list[AssetRecord] = []
        for name in KNOWN_CLI_NAMES:
            resolved = _which(name, ctx.command_search_path)
            if not resolved:
                continue
            path = Path(resolved)
            try:
                real = str(path.resolve(strict=True))
                is_exec = os.access(path, os.X_OK)
            except OSError:
                real = resolved
                is_exec = False
            asset = _adapter_asset(
                asset_id=f"cli:{name}",
                name=name,
                asset_type="cli",
                layer="system",
                agents=["shared"],
                description="Executable discovered on PATH (version not probed in read-only phase)",
                path=str(path),
                real_path=real,
                config_path=None,
                source_ref="system:path",
                source_id="cli-source:path",
                source_name="PATH",
                enabled=True,
                transport="executable",
                command=str(path),
                permissions=["execute"],
                provider_name="system",
                source_scope="path",
            )
            asset.flags = ["cli", "executable" if is_exec else "not-executable"]
            if not is_exec:
                asset.enabled = False
                _with_health(asset, "permission_risk", SEVERITY_WARNING, "Resolved CLI path is not executable", asset.path)
            records.append(asset)
        return records


def parse_skill_md(real_dir: str | None) -> dict:
    if not real_dir:
        return {"has_skill_md": False, "frontmatter": {}, "frontmatter_raw": "", "preview": ""}
    entry = Path(real_dir) / "SKILL.md"
    if not entry.is_file() or entry.is_symlink():
        return {"has_skill_md": False, "frontmatter": {}, "frontmatter_raw": "", "preview": ""}
    try:
        data = _read_bytes_limited(entry, MAX_TEXT_BYTES)
        text = data.decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return {"has_skill_md": False, "frontmatter": {}, "frontmatter_raw": "", "preview": ""}
    frontmatter, raw = parse_frontmatter(text)
    metadata_version, metadata_requires = _parse_metadata_fields(raw)
    preview_lines = text.splitlines()[:60]
    preview = "\n".join(preview_lines)[:4000]
    return {
        "has_skill_md": True,
        "frontmatter": {
            **frontmatter,
            **({"version": metadata_version} if metadata_version else {}),
            **({"requires": metadata_requires} if metadata_requires else {}),
        },
        "frontmatter_raw": raw,
        "preview": preview,
    }


def _parse_metadata_fields(raw: str) -> tuple[str | None, list[str]]:
    if not raw:
        return None, []
    version = None
    requires: list[str] = []
    in_metadata = False
    in_requires = False
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            in_metadata = line.split(":", 1)[0].strip() == "metadata"
            in_requires = False
            continue
        if not in_metadata:
            continue
        if line.startswith("  ") and not line.startswith("    "):
            stripped = line.strip()
            if stripped.startswith("requires:"):
                rest = stripped.split(":", 1)[1].strip()
                in_requires = True
                if rest:
                    value = rest
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    if value:
                        requires.append(_clean_text(value, 160))
                continue
            in_requires = False
            match = re.match(r"^version\s*:\s*(.+?)\s*$", stripped)
            if match:
                value = match.group(1).strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                version = _clean_text(value, 64) or None
            continue
        if in_requires and line.startswith("    "):
            stripped = line.strip()
            if stripped.startswith("- "):
                value = stripped[2:].strip()
                value = value.split("#", 1)[0].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if value:
                    requires.append(_clean_text(value, 160))
    return version, requires


def _resolve_strict(path: Path) -> str | None:
    try:
        return str(path.resolve(strict=True))
    except (OSError, RuntimeError):
        return None


def _with_health(asset: AssetRecord, category: str, severity: str, message: str, evidence: str | None = None) -> None:
    asset.health.append(
        {
            "category": category,
            "severity": severity,
            "message": message,
            "evidence": evidence or asset.path,
        }
    )


def _client_agent_label(rel: str) -> str:
    return rel.split("/", 1)[0].lstrip(".")


def scan_clients(ctx: ScanContext) -> list[dict]:
    clients: list[dict] = []
    pool_real = ctx.pool_real
    for rel in CLIENTS:
        root = ctx.home / rel
        client_agent = _client_agent_label(rel)
        client = {
            "client": "~/" + rel,
            "agent": client_agent,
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
                resolved = _resolve_strict(entry_path)
                status, note = _client_link_status(resolved, pool_real)
            else:
                resolved = _resolve_strict(entry_path)
                status, note = "local", "real directory inside the client dir"
            counts[status] = counts.get(status, 0) + 1
            client["entries"].append(
                {
                    "client": "~/" + rel,
                    "agent": client_agent,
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


def _client_link_status(resolved: str | None, pool_real: Path | None) -> tuple[str, str]:
    if resolved is None:
        return "broken", "target does not resolve"
    target = Path(resolved)
    if pool_real is None:
        return "outside-pool", "no public pool on this machine"
    if _within(target, pool_real):
        rel = target.relative_to(pool_real).parts
        if not rel:
            return "points-to-pool-root", "link lands on the pool root, not a category body"
        if rel[0] in SKILL_CATEGORIES:
            return "ok", f"category {rel[0]}"
        return "points-to-toplevel", f"pool top level entry {rel[0]!r} is not a category dir"
    return "outside-pool", "target lives outside the public pool (upstream or project)"


def _scan_skill_entries(root: Path, layer: str, **extra) -> list[dict]:
    records: list[dict] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return records
    for name in names:
        if name.startswith("."):
            continue
        path = root / name
        try:
            is_dir = path.is_dir()
            is_link = path.is_symlink()
        except OSError:
            continue
        if not is_dir and not is_link:
            continue
        record = {
            "name": name,
            "layer": layer,
            "path": str(path),
            "kind": "symlink" if is_link else "dir",
            "link_target": None,
            "real_path": None,
        }
        if is_link:
            try:
                record["link_target"] = os.readlink(path)
            except OSError:
                record["link_target"] = None
        record["real_path"] = _resolve_strict(path)
        record.update(extra)
        record.update(parse_skill_md(record["real_path"]))
        records.append(record)
    return records


def _make_asset(record: dict, agent_map: dict[str, list[str]]) -> AssetRecord:
    real = record.get("real_path")
    fm = record.get("frontmatter") or {}
    name = record["name"]
    kind = record["kind"]
    path = record["path"]
    flags: list[str] = list(record.get("flags") or [])
    health: list[dict] = []
    errors: list[str] = []
    source_ref = _default_source_ref(record)
    asset = AssetRecord(
        id=f"skill:{record['layer']}:{path}",
        name=name,
        type="skill",
        layer=record["layer"],
        agents=[],
        description=_clean_text(fm.get("description"), MAX_DESCRIPTION),
        path=path,
        real_path=real,
        kind=kind,
        link_target=record.get("link_target"),
        source_ref=source_ref,
        version=_clean_text(fm.get("version"), 64) or None,
        enabled=True if real else False,
        health=health,
        errors=errors,
        category=record.get("category"),
        bot=record.get("bot"),
        project=record.get("project"),
        project_path=record.get("project_root"),
        has_skill_md=bool(record.get("has_skill_md")),
        frontmatter=dict(fm),
        preview=record.get("preview", ""),
        preview_text=record.get("preview", ""),
        frontmatter_raw=record.get("frontmatter_raw", ""),
        flags=flags,
        merge_key=f"skill:{(real or path)}:{source_ref}",
        capabilities={"scan": ASSET_READ_ONLY, "install": ASSET_READ_ONLY, "update": ASSET_READ_ONLY, "uninstall": ASSET_READ_ONLY},
    )
    if record["layer"] in ("public", "bot", "project") and kind != "symlink" and real:
        asset.capabilities.update(
            {
                "install": ASSET_PLAN_ONLY,
                "update": ASSET_WRITABLE,
                "uninstall": ASSET_WRITABLE,
                "rollback": ASSET_WRITABLE,
            }
        )
    if kind == "symlink" and real is None:
        asset.enabled = False
        flags.append("broken")
        _with_health(asset, "broken_symlink", SEVERITY_ERROR, "Symlink target does not resolve", path)
        errors.append("broken symlink")
    if not asset.has_skill_md:
        flags.append("nosmd")
        _with_health(asset, "missing_metadata", SEVERITY_WARNING if record["layer"] == "project" else SEVERITY_ERROR, "SKILL.md is missing or unreadable", path)
        errors.append("missing SKILL.md")
    else:
        if not _clean_text(record.get("frontmatter_raw"), MAX_TEXT_BYTES):
            _with_health(asset, "missing_metadata", SEVERITY_WARNING, "SKILL.md frontmatter is missing", path)
        declared = _clean_text(fm.get("name"), 120)
        if not declared:
            _with_health(asset, "missing_metadata", SEVERITY_WARNING, "SKILL.md frontmatter has no name", path)
        elif declared != name:
            asset.flags.append("name_mismatch")
            _with_health(asset, "name_mismatch", SEVERITY_WARNING, f"SKILL.md declares name={declared!r}, directory is {name!r}", path)
    return asset


def _default_source_ref(record: dict) -> str:
    layer = record.get("layer") or "unknown"
    if layer == "public":
        return f"local:public/{record.get('category') or 'unknown'}"
    if layer == "toplevel":
        return "local:public/toplevel"
    if layer == "bot":
        return f"local:bot/{record.get('bot') or 'unknown'}"
    if layer == "project":
        return f"local:project/{record.get('project') or 'unknown'}"
    if layer == "client":
        return f"local:client/{record.get('agent') or 'unknown'}"
    return f"local:{layer}"


def _update_status(version: str | None) -> str:
    return "version_recorded" if version else "unknown"


def scan_inventory(
    home: Path | None = None,
    pool: Path | None = None,
    registry_path: Path | None = None,
    market_index_path: Path | None = None,
    market_cache_path: Path | None = None,
) -> InventoryResult:
    """Scan local Skill sources and return both legacy and unified views.

    The parameters default to the current machine and make fixed fixtures
    possible in tests.  No network call and no write is performed.
    """
    started = time.time()
    home = Path(home) if home is not None else Path.home()
    pool = Path(pool) if pool is not None else home / ".agents/skills"
    registry_path = Path(registry_path) if registry_path is not None else home / ".agents/skill-audit.json"
    market_index_path = Path(market_index_path) if market_index_path is not None else home / ".agents/skill-market/index.json"
    market_cache_path = Path(market_cache_path) if market_cache_path is not None else home / ".agents/skill-market/cache"
    ctx = ScanContext(home, pool, registry_path, market_index_path, market_cache_path)
    reg = load_registry(ctx)
    market_index = load_market_index(ctx)

    warnings: list[str] = []
    if not reg["ok"]:
        warnings.append(str(reg["error"]))
    if not market_index["ok"]:
        warnings.append(str(market_index["error"]))

    anomalies: list[dict] = []

    def note(severity: str, scope: str, message: str) -> None:
        anomalies.append({"severity": severity, "scope": scope, "message": _clean_text(message, 600)})

    public: list[dict] = []
    for category in SKILL_CATEGORIES:
        root = pool / category
        if not root.is_dir():
            note("info", "public", f"分类目录缺失：{root}")
            continue
        public.extend(_scan_skill_entries(root, "public", category=category))

    toplevel: list[dict] = []
    if pool.is_dir():
        try:
            children = sorted(os.listdir(pool))
        except OSError:
            children = []
        for name in children:
            if name.startswith(".") or name in IGNORED_TOPLEVEL or name in SKILL_CATEGORIES:
                continue
            child = pool / name
            if not (child.is_symlink() or child.is_dir()):
                continue
            known = name in KNOWN_TOPLEVEL_EXCEPTIONS
            record = {
                "name": name,
                "layer": "toplevel",
                "path": str(child),
                "kind": "symlink" if child.is_symlink() else "dir",
                "link_target": None,
                "real_path": _resolve_strict(child),
                "category": "toplevel",
                "is_known_exception": known,
            }
            if child.is_symlink():
                try:
                    record["link_target"] = os.readlink(child)
                except OSError:
                    record["link_target"] = None
            record.update(parse_skill_md(record["real_path"]))
            toplevel.append(record)
            if known:
                note("info", "public", f"已知例外：顶层软链 {name} -> {record['link_target']}（ego lite 每次启动/升级重建；owner 2026-12-21 接受，不算违例）")
            elif record["kind"] == "symlink":
                note("check", "public", f"顶层软链不允许：{name} -> {record['link_target']}")
            elif record["has_skill_md"]:
                note("check", "public", f"顶层 Skill 真身不允许：{child}")
            else:
                note("info", "public", f"顶层出现非分类目录：{child}")

    bot: list[dict] = []
    try:
        bot_roots = sorted(p for p in home.joinpath(".orca/bots").glob("*/skills") if p.is_dir())
    except OSError:
        bot_roots = []
    for root in bot_roots:
        bot_name = _clean_text(root.parent.name, 80)
        records = _scan_skill_entries(root, "bot", bot=bot_name)
        if not records:
            note("info", "bot", f"Bot {bot_name} 的 skills 目录为空：{root}")
        bot.extend(records)

    project: list[dict] = []
    project_roots: list[tuple[str, Path]] = []
    for project_path in reg["projects"]:
        project_name = _clean_text(Path(project_path).name, 120)
        skills_dir = Path(project_path) / ".agents/skills"
        project_roots.append((project_path, skills_dir))
        if not skills_dir.is_dir():
            note("check", "project", f"登记项目缺少 .agents/skills：{skills_dir}")
            continue
        project.extend(
            _scan_skill_entries(
                skills_dir,
                "project",
                project=project_name,
                project_root=str(Path(project_path).resolve(strict=False)),
            )
        )

    clients = scan_clients(ctx)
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

    everything = public + toplevel + bot + project
    pool_roots = [ctx.pool_real] if ctx.pool_real else []
    scoped_roots = list(pool_roots) + [p.resolve() for p in bot_roots]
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

    client_entries = [entry for client in clients for entry in client["entries"]]
    agent_map: dict[str, list[str]] = {}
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
        agent_map[record["path"]] = sorted(
            {
                entry["agent"]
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

    def _next_flags(record: dict) -> list[str]:
        result = ["link" if record["kind"] == "symlink" else "body"]
        if record.get("upstream_external"):
            result.append("up")
        if record.get("is_known_exception"):
            result.append("exc")
        if record.get("duplicate_name"):
            result.append("dup")
        if not record.get("has_skill_md"):
            result.append("nosmd")
        if record.get("name_mismatch"):
            result.append("mismatch")
        if record.get("kind") == "symlink" and not record.get("real_path"):
            result.append("broken")
        return result

    # Materialize normalized assets from the legacy records.
    normalized_assets: list[AssetRecord] = []
    asset_by_path: dict[str, AssetRecord] = {}
    asset_by_real: dict[str, AssetRecord] = {}
    for record in everything:
        asset = _make_asset(record, agent_map)
        asset.agents = list(agent_map.get(record["path"], []))
        asset.referenced_by = list(record.get("referenced_by", []))
        asset.duplicate_name = bool(record.get("duplicate_name"))
        asset.upstream_external = bool(record.get("upstream_external"))
        asset.is_known_exception = bool(record.get("is_known_exception"))
        if asset.duplicate_name:
            _with_health(asset, "same_name_conflict", SEVERITY_WARNING, f"same name exists at multiple real paths: {', '.join(sorted(names[asset.name]))}", asset.path)
        if asset.upstream_external:
            _with_health(asset, "upstream_external", SEVERITY_INFO, "real path lives outside the managed local roots", asset.real_path or asset.path)
        if asset.is_known_exception:
            _with_health(asset, "known_exception", SEVERITY_INFO, "known exception accepted by owner", asset.path)
        normalized_assets.append(asset)
        asset_by_path[asset.path] = asset
        if asset.real_path:
            asset_by_real[asset.real_path] = asset
        asset.flags = _next_flags(record)
        asset.update_status = _update_status(asset.version or asset.source_version)
        if record["layer"] in ("public", "bot", "project") and record.get("kind") != "symlink" and asset.real_path:
            asset.capabilities.update(
                {
                    "install": ASSET_PLAN_ONLY,
                    "update": ASSET_WRITABLE,
                    "uninstall": ASSET_WRITABLE,
                    "rollback": ASSET_WRITABLE,
                }
            )

    # Projection-only entries (broken links, external targets and real dirs
    # placed directly in a client root) appear once in the unified asset view.
    # Normal projections to a known body are merged into that body through
    # agents/referenced_by and are not duplicated.
    for client in clients:
        for entry in client["entries"]:
            resolved = entry.get("resolved")
            # Only broken symlinks and anomalous projections need a stand-alone
            # row.  Healthy projections are merged into their target asset via
            # agents/referenced_by; unrelated client files are not Skills.
            if entry["status"] != "broken":
                continue
            if resolved and resolved in asset_by_real:
                continue
            record = {
                "name": entry["name"],
                "layer": "client",
                "path": entry["path"],
                "kind": entry["kind"],
                "link_target": entry.get("link_target"),
                "real_path": resolved,
                "agent": entry.get("agent"),
                "flags": ["link" if entry["kind"] == "symlink" else "body"],
            }
            if entry["status"] == "broken":
                record["flags"].append("broken")
            record.update(parse_skill_md(resolved))
            asset = _make_asset(record, agent_map)
            asset.agents = [entry["agent"]] if entry.get("agent") else []
            asset.referenced_by = [entry["name"]]
            asset.update_status = "unknown"
            if entry["status"] == "broken":
                asset.enabled = False
                _with_health(asset, "broken_symlink", SEVERITY_ERROR, "Projection symlink target does not resolve", asset.path)
                asset.errors.append("broken projection")
            elif entry["status"] == "outside-pool":
                _with_health(asset, "upstream_external", SEVERITY_INFO, "Projection target lives outside the public pool", asset.real_path or asset.path)
            elif entry["status"] in ("points-to-pool-root", "points-to-toplevel"):
                _with_health(asset, "path_anomaly", SEVERITY_ERROR, entry.get("note") or "Projection path is invalid", asset.path)
            normalized_assets.append(asset)
            asset_by_path[asset.path] = asset
            if resolved:
                asset_by_real[resolved] = asset

    providers: list[Provider] = [
        PascalLocalProvider(),
        BuiltinMarketProvider(PROVIDER_SKILLS_SH, "skills.sh", "https://www.skills.sh/"),
        BuiltinMarketProvider(PROVIDER_ANTHROPICS, "anthropics/skills", "https://github.com/anthropics/skills"),
        HarnessKitMarketplaceProvider(),
    ]
    sources: list[SourceRecord] = []
    for provider in providers:
        try:
            sources.extend(provider.discover_sources(ctx))
        except Exception as exc:
            warnings.append(f"{provider.provider_id}: {type(exc).__name__}: {_clean_text(exc, MAX_ERROR)}")

    # Attach the matching local source id/name by longest root prefix before
    # merge keys are finalized, so same-body records with the same provenance
    # can be collapsed into one unified Asset.
    local_sources = [
        source
        for source in sources
        if source.local_path and source.category in ("local_source", "bot_root", "project_root", "client_root")
    ]
    for asset in normalized_assets:
        candidates: list[tuple[int, SourceRecord]] = []
        candidate_paths = [Path(asset.path)]
        if asset.real_path:
            candidate_paths.append(Path(asset.real_path))
        for candidate_path in candidate_paths:
            for source in local_sources:
                try:
                    root = Path(source.local_path)
                    if _within(candidate_path, root):
                        candidates.append((len(root.parts), source))
                except (OSError, RuntimeError, ValueError):
                    continue
            if candidates:
                break
        if candidates:
            source = max(candidates, key=lambda item: item[0])[1]
            asset.source_id = source.id
            asset.source_name = source.name
        asset.merge_key = f"skill:{(asset.real_path or asset.path)}:{asset.source_id or asset.source_ref}"

    assets: list[AssetRecord] = []
    merged_by_key: dict[str, AssetRecord] = {}
    for asset in normalized_assets:
        key = asset.merge_key or asset.id
        existing = merged_by_key.get(key)
        if existing is None:
            asset.occurrences = [asset.path]
            merged_by_key[key] = asset
            assets.append(asset)
            continue
        if asset.path not in existing.occurrences:
            existing.occurrences.append(asset.path)
        for agent in asset.agents:
            if agent not in existing.agents:
                existing.agents.append(agent)
        for ref in asset.referenced_by:
            if ref not in existing.referenced_by:
                existing.referenced_by.append(ref)
        for finding in asset.health:
            if finding not in existing.health:
                existing.health.append(finding)
        for item in asset.errors:
            if item not in existing.errors:
                existing.errors.append(item)
        for flag in asset.flags:
            if flag not in existing.flags:
                existing.flags.append(flag)
        existing.enabled = existing.enabled or asset.enabled
    assets = sorted(assets, key=lambda item: (item.name.lower(), item.layer, item.path))

    # Attach market provenance by path, then by skill name.  Keep mismatches
    # as explicit health findings instead of silently hiding them.
    for key, entry in sorted(market_index["skills"].items()):
        if not isinstance(entry, dict):
            continue
        entry_path = entry.get("path") if isinstance(entry.get("path"), str) else key
        display, resolved = resolve_display_path(ctx.home, entry_path)
        target_asset = (
            asset_by_path.get(str(resolved))
            or asset_by_path.get(display)
            or asset_by_real.get(str(resolved))
            or asset_by_real.get(display)
        )
        if target_asset is None:
            name = _clean_text(entry.get("name") or Path(entry_path).name, 120)
            matches = [a for a in assets if a.name == name and a.layer == "project"]
            if len(matches) == 1:
                target_asset = matches[0]
        if target_asset is None:
            continue
        raw_source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
        provider = sanitize_provider(raw_source.get("provider"))
        raw_type = _clean_text(raw_source.get("type"), 32).lower()
        if raw_type in ("local_path", "git"):
            provider = provider or raw_type
        repo = sanitize_repo(raw_source.get("repo"))
        if not repo and raw_source.get("repo"):
            repo = _clean_text(raw_source.get("repo"), 160) or None
        if not repo and raw_source.get("repo_path"):
            repo = _clean_text(raw_source.get("repo_path"), 160) or None
        raw_url = raw_source.get("source_url")
        clean = sanitize_source_url(raw_url) if isinstance(raw_url, str) and raw_url.strip() else None
        provenance_parts = [part for part in (provider, repo, _clean_text(raw_source.get("skill_id"), 80)) if part]
        if provenance_parts:
            target_asset.source_ref = " / ".join(provenance_parts)
        elif clean and clean["ok"]:
            target_asset.source_ref = clean["display"]
        elif raw_source.get("path"):
            target_asset.source_ref = _clean_text(raw_source.get("path"), 200)
        if clean and clean["ok"]:
            target_asset.source_url = clean["display"]
        target_asset.source_version = _clean_text(entry.get("commit") or entry.get("fetched_at"), 80) or None
        target_asset.origin_scope = _clean_text(entry.get("layer"), 32) or None
        target_asset.source_installed_at = _clean_text(entry.get("installed_at"), 64) or None
        target_asset.update_status = _update_status(target_asset.version or target_asset.source_version)
        if clean:
            if clean["had_userinfo"]:
                _with_health(target_asset, "redacted_source", SEVERITY_WARNING, "Source URL contained userinfo; redacted before display", target_asset.path)
            if clean["had_query"] or clean["had_fragment"]:
                _with_health(target_asset, "redacted_source", SEVERITY_INFO, "Source URL query/fragment omitted", target_asset.path)

    # Add read-only audit facts from frontmatter metadata only.
    for asset in assets:
        fm = asset.frontmatter or {}
        metadata = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
        requires = fm.get("requires") or metadata.get("requires")
        if isinstance(requires, str):
            requires = [requires]
        if isinstance(requires, list) and requires:
            asset.permissions = [_clean_text(item, 160) for item in requires if _clean_text(item, 160)]
        asset.audit = [
            {
                "rule": finding["category"],
                "severity": finding["severity"],
                "summary": finding["message"],
                "source": "phase-1-health-audit",
            }
            for finding in asset.health
            if finding.get("severity") in (SEVERITY_WARNING, SEVERITY_ERROR)
        ]

    adapters: list[AssetAdapter] = [
        SkillAdapter(),
        McpAdapter(),
        PluginAdapter(),
        HookAdapter(),
        CliAdapter(),
    ]
    phase2_assets: list[AssetRecord] = []
    for adapter in adapters:
        if adapter.asset_type == "skill":
            continue
        try:
            sources.extend(adapter.discover_sources(ctx))
        except Exception as exc:
            warnings.append(f"{adapter.asset_type}:{type(exc).__name__}: {_clean_text(exc, MAX_ERROR)}")
        try:
            discovered = adapter.discover(ctx)
        except Exception as exc:
            warnings.append(f"{adapter.asset_type}.discover:{type(exc).__name__}: {_clean_text(exc, MAX_ERROR)}")
            continue
        for asset in discovered:
            asset.merge_key = asset.merge_key or f"{asset.type}:{asset.name}:{asset.source_ref}"
            if not asset.occurrences:
                asset.occurrences = [asset.path]
            phase2_assets.append(asset)

    # Merge phase-2 duplicate discoveries (same type + name + source) while
    # keeping distinct agents visible as merged agents[].
    phase2_by_key: dict[str, AssetRecord] = {}
    for asset in phase2_assets:
        key = asset.merge_key or f"{asset.type}:{asset.name}:{asset.source_ref}"
        existing = phase2_by_key.get(key)
        if existing is None:
            phase2_by_key[key] = asset
            continue
        for agent in asset.agents:
            if agent not in existing.agents:
                existing.agents.append(agent)
        for event in asset.events:
            if event not in existing.events:
                existing.events.append(event)
        for finding in asset.health:
            if finding not in existing.health:
                existing.health.append(finding)
        for permission in asset.permissions:
            if permission not in existing.permissions:
                existing.permissions.append(permission)
        if asset.path not in existing.occurrences:
            existing.occurrences.append(asset.path)
        existing.credentials_present = existing.credentials_present or asset.credentials_present
        if asset.enabled is False:
            existing.enabled = False
        for flag in asset.flags:
            if flag not in existing.flags:
                existing.flags.append(flag)
    assets.extend(phase2_by_key.values())
    assets = sorted(assets, key=lambda item: (item.name.lower(), item.type, item.layer, item.path))

    # Phase-2 cross-agent visibility: the same non-skill name configured for
    # multiple agents is a legitimate shared install, not an error.  Mark it
    # explicitly so the UI can explain why multiple rows exist.
    phase2_groups: dict[tuple[str, str], list[AssetRecord]] = {}
    for asset in assets:
        if asset.type != "skill":
            phase2_groups.setdefault((asset.type, asset.name), []).append(asset)
    for (asset_type, name), group in phase2_groups.items():
        agents = sorted({agent for item in group for agent in item.agents})
        if len(agents) <= 1:
            continue
        for item in group:
            if "multi_agent" not in item.flags:
                item.flags.append("multi_agent")
            _with_health(
                item,
                "shared_asset",
                SEVERITY_INFO,
                f"{asset_type} {name!r} is configured for multiple agents: {', '.join(agents)}",
                item.path,
            )

    # Health/audit roll-up for all asset types.
    for asset in assets:
        if not asset.audit:
            asset.audit = [
                {
                    "rule": finding["category"],
                    "severity": finding["severity"],
                    "summary": finding["message"],
                    "source": "phase-2-health-audit",
                }
                for finding in asset.health
                if finding.get("severity") in (SEVERITY_WARNING, SEVERITY_ERROR)
            ]

    stats = {
        "public": len(public),
        "toplevel": len(toplevel),
        "bot": len(bot),
        "project": len(project),
        "bot_dirs": len(bot_roots),
        "projects": len(project_roots),
        "clients": len(clients),
        "client_entries": len(client_entries),
        "sources": len(sources),
        "assets": len(assets),
        "assets_by_type": {
            asset_type: sum(1 for asset in assets if asset.type == asset_type)
            for asset_type in ASSET_TYPES
        },
        "check": sum(1 for item in anomalies if item["severity"] == "check"),
        "info": sum(1 for item in anomalies if item["severity"] == "info"),
        "elapsed_ms": int((time.time() - started) * 1000),
    }

    diagnostics = {
        "scan_scope": "read_only_local",
        "network_used": False,
        "write_performed": False,
        "rust_required": False,
        "skill_only_in_phase_1": False,
        "phase": 2,
        "supported_asset_types": list(ASSET_TYPES),
        "deferred_asset_types": [],
        "deferred_items": [
            "Remote Marketplace fetch/update checks remain the existing explicit user actions",
            "HarnessKit Marketplace mapping is pending D3",
            "MCP/Plugin/Hook/CLI writes remain out of scope until D2/D4",
        ],
    }

    layers = {"public": public, "toplevel": toplevel, "bot": bot, "project": project}
    result = InventoryResult(
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        pool_root=str(pool),
        layers=layers,
        clients=clients,
        anomalies=anomalies,
        registry={
            "path": str(registry_path),
            "ok": reg["ok"],
            "error": reg["error"],
            "projects": list(reg["projects"]),
            "sources": list(reg["sources"]),
        },
        stats=stats,
        sources=sources,
        assets=assets,
        providers=[provider.describe() for provider in providers],
        adapters=[adapter.describe() for adapter in adapters],
        warnings=warnings,
        diagnostics=diagnostics,
    )
    return result


def to_legacy_dict(result: InventoryResult) -> dict:
    """Compatibility view for existing skill-browser.py consumers."""
    payload = {
        "generated_at": result.generated_at,
        "pool_root": result.pool_root,
        "layers": result.layers,
        "clients": result.clients,
        "anomalies": result.anomalies,
        "registry": result.registry,
        "stats": result.stats,
        "sources": [source.to_dict() for source in result.sources],
        "assets": [asset.to_dict() for asset in result.assets],
        "providers": result.providers,
        "adapters": result.adapters,
        "warnings": list(result.warnings),
        "diagnostics": result.diagnostics,
        "schema_version": result.schema_version,
    }
    return payload


def scan_all(**kwargs) -> dict:
    return to_legacy_dict(scan_inventory(**kwargs))


def filter_assets(
    assets: Iterable[dict],
    query: str = "",
    asset_type: str = "",
    layer: str = "",
    agent: str = "",
    status: str = "",
    source: str = "",
    transport: str = "",
) -> list[dict]:
    """Pure, testable filter used by the API/UI contract."""
    needle = (query or "").strip().lower()
    result: list[dict] = []
    for asset in assets:
        if asset_type and asset_type != "all" and asset.get("type") != asset_type:
            continue
        if layer and layer != "all" and asset.get("layer") != layer:
            continue
        if agent and agent != "all" and agent not in (asset.get("agents") or []):
            continue
        if transport and transport != "all" and asset.get("transport") != transport:
            continue
        if status and status != "all":
            if status == "ok" and any(item.get("severity") in (SEVERITY_WARNING, SEVERITY_ERROR) for item in asset.get("health") or []):
                continue
            if status == "error" and not any(item.get("severity") == SEVERITY_ERROR for item in asset.get("health") or []):
                continue
            if status == "warning" and not any(item.get("severity") == SEVERITY_WARNING for item in asset.get("health") or []):
                continue
            if status == "disabled" and asset.get("enabled") is not False:
                continue
        if source and source != "all":
            source_text = str(asset.get("source_id") or "")
            source_ref = str(asset.get("source") or "")
            source_url = str(asset.get("source_url") or "")
            if source != source_text and source not in source_ref and source not in source_url:
                continue
        if needle:
            hay = " ".join(
                str(item or "")
                for item in (
                    asset.get("name"),
                    asset.get("type"),
                    asset.get("description"),
                    asset.get("path"),
                    asset.get("config_path"),
                    asset.get("source"),
                    asset.get("source_name"),
                    asset.get("category"),
                    asset.get("bot"),
                    asset.get("project"),
                    asset.get("transport"),
                    asset.get("command"),
                    asset.get("endpoint"),
                    " ".join(asset.get("events") or []),
                    " ".join(asset.get("agents") or []),
                )
            ).lower()
            if needle not in hay:
                continue
        result.append(asset)
    return result

