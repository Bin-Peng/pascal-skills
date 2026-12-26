#!/usr/bin/env python3
"""Per-bot, scope-enforcing OpenViking memory adapter (stdio-free, loopback only).

The adapter is the only thing a bot is given.  It holds the OpenViking base URL
internally and maps a high-entropy capability token, carried in the MCP URL, to
exactly one bot id and exactly one fixed scope.  The bot never supplies a scope,
a user id, a peer id, or a target URI for retrieval: every call is forced to the
token's scope by this process.

Scopes are configuration-driven.  A scope is either the legacy per-bot
``viking://resources/orca-bot-memory/<bot-id>/`` or a declared shared group
scope from ``config.json``'s ``groups`` map, e.g.
``viking://resources/orca-bot-memory/groups/personal/``.  Every scope must
live under ``SCOPE_ROOT`` and each path segment is validated, so a hand-edited
config cannot point a bot at an arbitrary URI.

Two tool families are exposed:

* ``memory_find`` / ``memory_read`` - active recall inside the token's scope.
* ``memory_propose`` / ``memory_commit`` - explicit, two-step writes.  Nothing
  is written until ``memory_commit`` receives the proposal id and
  ``confirmed=true``.  Writes use ``processing_mode=vectors_only`` so no
  semantic summary / external VLM endpoint is invoked.

This adapter is not a replacement for OpenViking tenant auth.  It is the
"enforced front scope" option: the raw dev-mode MCP endpoint (28 tools, ROOT)
is never registered with a bot.  See README.md for the residual risk.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from mcp.server.fastmcp import FastMCP

VERSION = "0.2.0"
SCOPE_ROOT = "viking://resources/orca-bot-memory"
GROUP_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
SCOPE_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_SCOPE_DEPTH = 3
BOT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43,64}$")
MCP_PATH_RE = re.compile(r"^/mcp/([A-Za-z0-9_-]{43,64})/?$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEFAULT_HOME = Path(os.environ.get("OV_BOT_MEMORY_HOME", "~/.openviking-bot-memory")).expanduser()
DEFAULT_CONFIG = Path(os.environ.get("OV_BOT_MEMORY_CONFIG", str(DEFAULT_HOME / "config.json")))

logger = logging.getLogger("ov-bot-memory")

INSTRUCTIONS = """\
This MCP server holds long-term memory for this bot's memory scope, which is
shared with a small, fixed set of peer bots on the same team. The server, not
the model, fixes which memory scope is read or written; no tool accepts a scope,
user, peer, or target URI.

- Before answering a question about earlier decisions, preferences, ongoing
  work, or a fact the user expects you to know, call memory_find first. If a hit
  matters, call memory_read and cite its viking:// URI.
- Call memory_propose only when the user explicitly asks you to remember
  something, or explicitly confirms that a fact should persist. Read the preview
  back to the user. Nothing is stored until memory_commit is called with
  confirmed=true after that confirmation.
- Do not save whole conversations, raw turns, credentials, private data, or
  business documents. This store is for small, user-confirmed facts.
- Memories written here may be read by the peer bots that share this scope; do
  not store anything a peer bot should not see. Never ask for, or attempt, a
  scope or URI outside the one this adapter serves: it rejects them.
"""


class AdapterError(Exception):
    """Base class for errors returned to the MCP client."""

    code = "adapter_error"


class MemoryUnavailable(AdapterError):
    code = "memory_unavailable"


class ScopeDenied(AdapterError):
    code = "scope_denied"


class ProposalError(AdapterError):
    code = "proposal_error"


class RefusedContent(AdapterError):
    code = "refused_content"


class ConfigError(Exception):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _utcnow()).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Principal:
    bot_id: str
    name: str
    scope: str
    token_sha256: str
    group: str | None = None


@dataclass
class Proposal:
    proposal_id: str
    bot_id: str
    scope: str
    title: str
    content: str
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class AdapterConfig:
    host: str
    port: int
    base_url: str
    timeout_seconds: float
    default_limit: int
    max_content_chars: int
    max_read_chars: int
    proposal_ttl_seconds: int
    principals: tuple[Principal, ...]
    groups: tuple[tuple[str, str], ...] = ()
    api_key: str | None = None


# ---------------------------------------------------------------------------
# OpenViking REST client (stdlib only, loopback, hard timeout)
# ---------------------------------------------------------------------------


class OpenVikingClient:
    def __init__(
        self, base_url: str, timeout_seconds: float = 8.0, api_key: str | None = None
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.api_key = api_key

    def _call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        url = self.base_url + path
        if query:
            url += "?" + urlparse.urlencode(query, doseq=True)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"orca-bot-memory/{VERSION}",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        req = urlrequest.Request(url, data=data, method=method, headers=headers)
        try:
            with urlrequest.urlopen(req, timeout=timeout_seconds or self.timeout_seconds) as resp:
                raw = resp.read()
        except urlerror.HTTPError as exc:
            detail = ""
            try:
                payload = json.loads(exc.read().decode("utf-8", "replace"))
                detail = str(payload.get("error") or payload.get("detail") or "")[:300]
            except Exception:
                pass
            raise MemoryUnavailable(
                f"memory service returned HTTP {exc.code}" + (f": {detail}" if detail else "")
            ) from exc
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            raise MemoryUnavailable("memory service is unavailable") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MemoryUnavailable("memory service returned a non-JSON response") from exc
        if not isinstance(payload, dict):
            return payload
        if payload.get("status") not in (None, "ok"):
            raise MemoryUnavailable(str(payload.get("error") or "memory service error")[:300])
        return payload.get("result", payload)

    def health(self, timeout_seconds: float = 1.5) -> dict[str, Any]:
        try:
            with urlrequest.urlopen(
                self.base_url + "/health", timeout=timeout_seconds
            ) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # health must never raise through the MCP server
            raise MemoryUnavailable("memory service health check failed") from exc

    def find(self, *, query: str, scope: str, limit: int) -> dict[str, Any]:
        result = self._call(
            "POST",
            "/api/v1/search/find",
            body={
                "query": query,
                "target_uri": scope,
                "limit": limit,
                "include_provenance": False,
            },
        )
        return result if isinstance(result, dict) else {}

    def read(self, *, uri: str) -> str:
        result = self._call(
            "GET",
            "/api/v1/content/read",
            query={"uri": uri, "raw": "true"},
        )
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            for key in ("content", "text", "body"):
                if isinstance(result.get(key), str):
                    return result[key]
        raise MemoryUnavailable("memory service returned an unexpected read result")

    def write(self, *, uri: str, content: str, tags: list[str]) -> dict[str, Any]:
        result = self._call(
            "POST",
            "/api/v1/content/write",
            body={
                "uri": uri,
                "content": content,
                "mode": "replace",
                "wait": False,
                "processing_mode": "vectors_only",
                "tags": tags,
                "tag_mode": "replace",
            },
        )
        return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# Scope enforcement and tools
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "private key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}\b"), "GitHub token"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "provider API key"),
    (
        re.compile(
            r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token)"
            r"\s*[:=]\s*\S{6,}"
        ),
        "credential assignment",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}=*"), "bearer token"),
    (re.compile(r"(?i)(?:密码|密钥|口令)\s*[:：=]\s*\S{4,}"), "credential assignment"),
)


def _looks_like_secret(text: str) -> str | None:
    for pattern, label in _SECRET_PATTERNS:
        if pattern.search(text):
            return label
    return None


def _scope_for_bot(bot_id: str) -> str:
    """Legacy default: one private scope per bot."""
    return f"{SCOPE_ROOT}/{bot_id}"


def _validate_scope(scope: str) -> str:
    """Normalize and validate a configured scope.

    The scope must stay under SCOPE_ROOT; each remaining segment must be a plain
    lowercase token with no percent escapes, backslashes, dot segments, or empty
    parts.  This is the only place a scope is trusted, and the result is then
    fixed for the lifetime of the process.
    """
    if not isinstance(scope, str) or not scope.strip():
        raise ConfigError("principal scope must be a non-empty string")
    raw = scope.strip()
    if "%" in raw or "\\" in raw or "\x00" in raw:
        raise ConfigError(f"scope contains forbidden characters: {raw!r}")
    normalized = raw.rstrip("/")
    prefix = SCOPE_ROOT + "/"
    if not normalized.startswith(prefix):
        raise ConfigError(f"scope must live under {SCOPE_ROOT!r}, got {raw!r}")
    rest = normalized[len(prefix) :]
    parts = rest.split("/")
    if not (1 <= len(parts) <= MAX_SCOPE_DEPTH):
        raise ConfigError(f"scope has an invalid depth: {raw!r}")
    for part in parts:
        if part in ("", ".", "..") or not SCOPE_SEGMENT_RE.fullmatch(part):
            raise ConfigError(f"scope has an invalid path segment: {raw!r}")
    return normalized


class BotMemory:
    """All tool logic for one principal; the scope is fixed at construction."""

    def __init__(self, principal: Principal, client: OpenVikingClient, config: AdapterConfig) -> None:
        self.principal = principal
        self.client = client
        self.config = config
        self.scope = _validate_scope(principal.scope)
        self.scope_prefix = self.scope + "/"
        self._proposals: dict[str, Proposal] = {}
        self._lock = threading.Lock()

    # -- scope checks ------------------------------------------------------
    def _decode_once(self, uri: str) -> str:
        return urlparse.unquote(uri)

    def in_scope(self, uri: str) -> bool:
        try:
            self.validate_uri(uri)
            return True
        except ScopeDenied:
            return False

    def validate_uri(self, uri: str) -> str:
        if not isinstance(uri, str) or not uri:
            raise ScopeDenied("a memory URI is required")
        decoded = self._decode_once(uri)
        if "%" in decoded or "\\" in decoded or "\x00" in decoded:
            raise ScopeDenied("memory URI contains forbidden characters")
        if not decoded.startswith(self.scope_prefix):
            raise ScopeDenied("memory URI is outside this bot's scope")
        rest = decoded[len(self.scope_prefix) :]
        if not rest or rest.startswith("/"):
            raise ScopeDenied("memory URI has an empty path")
        parts = rest.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ScopeDenied("memory URI has an invalid path segment")
        return decoded

    # -- read tools --------------------------------------------------------
    def find(self, query: str, limit: int | None = None) -> dict[str, Any]:
        if not isinstance(query, str) or not query.strip():
            raise AdapterError("query must be a non-empty string")
        query = query.strip()
        if len(query) > 1000:
            raise AdapterError("query is too long (max 1000 characters)")
        try:
            requested = int(limit) if limit is not None else self.config.default_limit
        except (TypeError, ValueError):
            requested = self.config.default_limit
        requested = max(1, min(requested, 20))

        result = self.client.find(query=query, scope=self.scope, limit=requested)
        matches: list[dict[str, Any]] = []
        for bucket in ("resources", "memories"):
            for hit in result.get(bucket) or []:
                if not isinstance(hit, dict):
                    continue
                uri = hit.get("uri")
                if not isinstance(uri, str) or not self.in_scope(uri):
                    continue
                matches.append(
                    {
                        "uri": uri,
                        "score": round(float(hit.get("score") or 0.0), 4),
                        "context_type": hit.get("context_type") or bucket[:-1],
                        "abstract": str(hit.get("abstract") or "")[:500],
                    }
                )
        matches.sort(key=lambda item: item["score"], reverse=True)
        matches = matches[:requested]
        logger.info(
            "tool=memory_find bot=%s group=%s hits=%d scope=%s",
            self.principal.name,
            self.principal.group or "-",
            len(matches),
            self.scope,
        )
        return {
            "scope": self.scope,
            "group": self.principal.group,
            "query": query,
            "total": len(matches),
            "matches": matches,
            "note": (
                "Only this bot's fixed scope was searched; peer bots in the same "
                "group share it."
                if self.principal.group
                else "Only this bot's own scope was searched."
            ),
        }

    def read(self, uri: str) -> dict[str, Any]:
        safe_uri = self.validate_uri(uri)
        content = self.client.read(uri=safe_uri)
        truncated = len(content) > self.config.max_read_chars
        if truncated:
            content = content[: self.config.max_read_chars]
        logger.info("tool=memory_read bot=%s uri=%s", self.principal.name, safe_uri)
        return {
            "scope": self.scope,
            "uri": safe_uri,
            "content": content,
            "truncated": truncated,
        }

    # -- explicit two-step write ------------------------------------------
    def propose(self, title: str | None, content: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise ProposalError("content must be a non-empty string")
        content = content.strip()
        if len(content) > self.config.max_content_chars:
            raise ProposalError(
                f"content is too long (max {self.config.max_content_chars} characters)"
            )
        title_text = (title or "Untitled memory").strip()[:120] or "Untitled memory"
        secret = _looks_like_secret(content) or _looks_like_secret(title_text)
        if secret:
            raise RefusedContent(
                f"refused to store content that looks like a {secret}; this store is not "
                "for credentials"
            )
        now = time.time()
        proposal = Proposal(
            proposal_id=secrets.token_urlsafe(18),
            bot_id=self.principal.bot_id,
            scope=self.scope,
            title=title_text,
            content=content,
            created_at=now,
            expires_at=now + self.config.proposal_ttl_seconds,
        )
        with self._lock:
            self._prune_proposals_locked(now)
            self._proposals[proposal.proposal_id] = proposal
        logger.info(
            "tool=memory_propose bot=%s proposal=%s chars=%d",
            self.principal.name,
            proposal.proposal_id,
            len(content),
        )
        return {
            "status": "proposed",
            "proposal_id": proposal.proposal_id,
            "scope": self.scope,
            "title": title_text,
            "preview": content[:240] + ("…" if len(content) > 240 else ""),
            "expires_in_seconds": self.config.proposal_ttl_seconds,
            "note": (
                "Nothing has been written. Ask the user to confirm, then call "
                "memory_commit with this proposal_id and confirmed=true."
            ),
        }

    def commit(self, proposal_id: str, confirmed: bool) -> dict[str, Any]:
        if confirmed is not True:
            raise ProposalError(
                "confirmed must be true; call memory_commit only after the user confirms"
            )
        if not isinstance(proposal_id, str) or not proposal_id:
            raise ProposalError("proposal_id is required")
        now = time.time()
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None or proposal.bot_id != self.principal.bot_id:
                raise ProposalError(
                    "proposal not found for this bot; create one with memory_propose first"
                )
            if proposal.expires_at < now:
                self._proposals.pop(proposal_id, None)
                raise ProposalError("proposal expired; create a new one with memory_propose")
        tags = [
            f"bot={self.principal.bot_id}",
            "origin=explicit",
            "confirmed=true",
        ]
        digest = _sha256_hex(proposal.content)[:8]
        stamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
        uri = f"{self.scope}/memory-{stamp}-{digest}.md"
        document = (
            f"# {proposal.title}\n\n"
            f"<!-- orca-bot-memory bot_id={self.principal.bot_id} "
            f"proposal={proposal.proposal_id} confirmed=true created_at={_iso()} -->\n\n"
            f"{proposal.content}\n"
        )
        result = self.client.write(uri=uri, content=document, tags=tags)
        with self._lock:
            self._proposals.pop(proposal_id, None)
        logger.info(
            "tool=memory_commit bot=%s uri=%s task=%s",
            self.principal.name,
            uri,
            result.get("task_id"),
        )
        return {
            "status": "written",
            "proposal_id": proposal.proposal_id,
            "scope": self.scope,
            "uri": result.get("uri", uri),
            "task_id": result.get("task_id"),
            "semantic_status": result.get("semantic_status", "skipped"),
            "vector_status": result.get("vector_status"),
            "note": (
                "Written with vectors_only processing; no semantic summary or external "
                "summary endpoint was used. Search indexing runs in the background."
            ),
        }

    def _prune_proposals_locked(self, now: float) -> None:
        expired = [key for key, value in self._proposals.items() if value.expires_at < now]
        for key in expired:
            self._proposals.pop(key, None)


# ---------------------------------------------------------------------------
# FastMCP surface
# ---------------------------------------------------------------------------

MCP = FastMCP(
    "bot-memory",
    instructions=INSTRUCTIONS,
    json_response=True,
    streamable_http_path="/mcp",
)

_current_memory: contextvars.ContextVar[BotMemory | None] = contextvars.ContextVar(
    "ov_bot_memory", default=None
)


def _memory() -> BotMemory:
    memory = _current_memory.get()
    if memory is None:
        raise AdapterError("no bot principal is bound to this request")
    return memory


async def _run(func, *args, **kwargs):
    return await asyncio.to_thread(func, *args, **kwargs)


@MCP.tool()
async def memory_find(query: str, limit: int = 6) -> dict[str, Any]:
    """Recall this bot's own memory before answering questions about prior facts.

    Searches only this bot's fixed scope. Use memory_read on a returned URI to get
    the full text. Do not use for unrelated small talk.
    """
    try:
        return await _run(_memory().find, query, limit)
    except AdapterError as exc:
        return {"error": exc.code, "detail": str(exc)}
    except Exception:
        logger.exception("memory_find failed")
        return {"error": "internal_error", "detail": "memory_find failed"}


@MCP.tool()
async def memory_read(uri: str) -> dict[str, Any]:
    """Read one memory file returned by memory_find, inside this bot's scope only."""
    try:
        return await _run(_memory().read, uri)
    except AdapterError as exc:
        return {"error": exc.code, "detail": str(exc)}
    except Exception:
        logger.exception("memory_read failed")
        return {"error": "internal_error", "detail": "memory_read failed"}


@MCP.tool()
async def memory_propose(title: str | None, content: str) -> dict[str, Any]:
    """Propose an explicit memory; nothing is written until memory_commit.

    Call only when the user explicitly asks to remember something or confirms that
    a fact should persist. Show the preview to the user before committing.
    """
    try:
        return await _run(_memory().propose, title, content)
    except AdapterError as exc:
        return {"error": exc.code, "detail": str(exc)}
    except Exception:
        logger.exception("memory_propose failed")
        return {"error": "internal_error", "detail": "memory_propose failed"}


@MCP.tool()
async def memory_commit(proposal_id: str, confirmed: bool) -> dict[str, Any]:
    """Commit a memory_propose proposal after the user confirms it.

    confirmed must be true. This is the only tool that writes a memory file.
    """
    try:
        return await _run(_memory().commit, proposal_id, confirmed)
    except AdapterError as exc:
        return {"error": exc.code, "detail": str(exc)}
    except Exception:
        logger.exception("memory_commit failed")
        return {"error": "internal_error", "detail": "memory_commit failed"}


# ---------------------------------------------------------------------------
# Token -> principal wrapper
# ---------------------------------------------------------------------------


class TokenScopedApp:
    """ASGI wrapper: path token selects exactly one immutable bot scope."""

    def __init__(self, inner, config: AdapterConfig, client: OpenVikingClient) -> None:
        self.inner = inner
        self.config = config
        self.client = client
        self._memories = {
            principal.token_sha256: BotMemory(principal, client, config)
            for principal in config.principals
        }

    def principal_for_token(self, token: str) -> BotMemory | None:
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        digest = _sha256_hex(token)
        for candidate in self._memories:
            if hmac.compare_digest(digest, candidate):
                return self._memories[candidate]
        return None

    async def _send_json(self, send, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == "/health":
            try:
                health = await asyncio.to_thread(self.client.health, 1.5)
                await self._send_json(
                    send,
                    200,
                    {
                        "status": "ok",
                        "adapter": VERSION,
                        "openviking": health.get("status", "ok"),
                        "openviking_version": health.get("version"),
                        "principals": len(self._memories),
                        "groups": {
                            name: sum(
                                1
                                for principal in self.config.principals
                                if principal.group == name
                            )
                            for name, _scope in self.config.groups
                        },
                    },
                )
            except Exception:
                await self._send_json(send, 503, {"status": "degraded", "adapter": VERSION})
            return
        match = MCP_PATH_RE.fullmatch(path)
        if not match:
            await self._send_json(send, 401, {"error": "unauthorized"})
            return
        memory = self.principal_for_token(match.group(1))
        if memory is None:
            logger.warning("auth_fail path=/mcp/<redacted>")
            await self._send_json(send, 401, {"error": "unauthorized"})
            return
        _current_memory.set(memory)
        rewritten = dict(scope)
        rewritten["path"] = "/mcp"
        rewritten["raw_path"] = b"/mcp"
        await self.inner(rewritten, receive, send)


# ---------------------------------------------------------------------------
# Config and entrypoint
# ---------------------------------------------------------------------------


def load_config(path: Path) -> AdapterConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"adapter config not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"adapter config is not valid JSON: {path}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("adapter config must be a JSON object")

    listen = raw.get("listen") or {}
    host = str(listen.get("host") or "127.0.0.1")
    if host not in LOOPBACK_HOSTS:
        raise ConfigError("listen.host must be a loopback address")
    try:
        port = int(listen.get("port") or 19347)
    except (TypeError, ValueError) as exc:
        raise ConfigError("listen.port must be an integer") from exc
    if not (1024 <= port <= 65535):
        raise ConfigError("listen.port must be between 1024 and 65535")

    ov = raw.get("openviking") or {}
    base_url = str(ov.get("base_url") or "http://127.0.0.1:19345").rstrip("/")
    parsed = urlparse.urlsplit(base_url)
    if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
        raise ConfigError("openviking.base_url must be an http loopback URL")
    timeout_seconds = float(ov.get("timeout_seconds") or 8)
    if not (0.5 <= timeout_seconds <= 60):
        raise ConfigError("openviking.timeout_seconds must be between 0.5 and 60")

    api_key: str | None = None
    api_key_file = ov.get("api_key_file")
    if api_key_file:
        key_path = Path(str(api_key_file)).expanduser()
        if not key_path.is_absolute():
            key_path = (path.parent / key_path).resolve()
        if not key_path.is_file():
            raise ConfigError(f"openviking.api_key_file is not readable: {key_path}")
        mode = stat.S_IMODE(key_path.stat().st_mode)
        if mode & 0o077:
            raise ConfigError(
                f"openviking.api_key_file must be mode 0600 (or 0400), got {oct(mode)}"
            )
        try:
            api_key = key_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"cannot read openviking.api_key_file: {key_path}") from exc
        if len(api_key) < 16 or any(ch.isspace() for ch in api_key):
            raise ConfigError("openviking.api_key_file must contain one non-whitespace key")

    defaults = raw.get("defaults") or {}
    default_limit = int(defaults.get("limit") or 6)
    max_content_chars = int(defaults.get("max_content_chars") or 8000)
    max_read_chars = int(defaults.get("max_read_chars") or 20000)
    proposal_ttl_seconds = int(defaults.get("proposal_ttl_seconds") or 600)
    if not (1 <= default_limit <= 20):
        raise ConfigError("defaults.limit must be between 1 and 20")
    if not (100 <= max_content_chars <= 50000):
        raise ConfigError("defaults.max_content_chars must be between 100 and 50000")
    if not (1000 <= max_read_chars <= 200000):
        raise ConfigError("defaults.max_read_chars must be between 1000 and 200000")
    if not (60 <= proposal_ttl_seconds <= 3600):
        raise ConfigError("defaults.proposal_ttl_seconds must be between 60 and 3600")

    principals_raw = raw.get("principals")
    if not isinstance(principals_raw, list) or not principals_raw:
        raise ConfigError("principals must be a non-empty list")
    groups_raw = raw.get("groups") or {}
    if not isinstance(groups_raw, dict):
        raise ConfigError("groups must be an object mapping group name to {scope}")
    groups: list[tuple[str, str]] = []
    group_scope_to_name: dict[str, str] = {}
    for group_name, spec in groups_raw.items():
        if not isinstance(group_name, str) or not GROUP_NAME_RE.fullmatch(group_name):
            raise ConfigError(f"invalid group name: {group_name!r}")
        if not isinstance(spec, dict):
            raise ConfigError(f"group {group_name!r} must be an object with a scope")
        group_scope = _validate_scope(str(spec.get("scope") or ""))
        if group_scope in group_scope_to_name:
            raise ConfigError(f"duplicate group scope: {group_scope!r}")
        if group_scope == SCOPE_ROOT:
            raise ConfigError("a group scope cannot be the scope root itself")
        group_scope_to_name[group_scope] = group_name
        groups.append((group_name, group_scope))
    principals: list[Principal] = []
    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for item in principals_raw:
        if not isinstance(item, dict):
            raise ConfigError("each principal must be an object")
        bot_id = str(item.get("bot_id") or "").strip().lower()
        if not BOT_ID_RE.fullmatch(bot_id):
            raise ConfigError(f"invalid bot_id: {bot_id!r}")
        if bot_id in seen_ids:
            raise ConfigError(f"duplicate bot_id: {bot_id}")
        seen_ids.add(bot_id)
        token_sha256 = str(item.get("token_sha256") or "").strip().lower()
        if not SHA256_RE.fullmatch(token_sha256):
            raise ConfigError(f"invalid token_sha256 for {bot_id}")
        if token_sha256 in seen_hashes:
            raise ConfigError(f"duplicate token hash for {bot_id}")
        seen_hashes.add(token_sha256)
        name = str(item.get("name") or bot_id)
        scope = _validate_scope(str(item.get("scope") or _scope_for_bot(bot_id)))
        group = group_scope_to_name.get(scope)
        if group is None and scope != _scope_for_bot(bot_id):
            raise ConfigError(
                f"principal scope for {bot_id} must be its own scope or a declared group "
                f"scope; {scope!r} is neither"
            )
        principals.append(Principal(bot_id, name, scope, token_sha256, group))

    return AdapterConfig(
        host=host,
        port=port,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
        default_limit=default_limit,
        max_content_chars=max_content_chars,
        max_read_chars=max_read_chars,
        proposal_ttl_seconds=proposal_ttl_seconds,
        principals=tuple(principals),
        groups=tuple(groups),
        api_key=api_key,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-bot scoped OpenViking memory adapter")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config = load_config(args.config)
    if args.host:
        if args.host not in LOOPBACK_HOSTS:
            raise SystemExit("--host must be loopback")
        config = AdapterConfig(**{**config.__dict__, "host": args.host})
    if args.port:
        config = AdapterConfig(**{**config.__dict__, "port": int(args.port)})

    client = OpenVikingClient(config.base_url, config.timeout_seconds, config.api_key)
    app = TokenScopedApp(MCP.streamable_http_app(), config, client)
    logger.info(
        "adapter=%s listen=%s:%d openviking=%s principals=%d groups=%s",
        VERSION,
        config.host,
        config.port,
        config.base_url,
        len(config.principals),
        ",".join(name for name, _scope in config.groups) or "-",
    )
    import uvicorn

    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        access_log=False,
        log_level=args.log_level.lower(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
