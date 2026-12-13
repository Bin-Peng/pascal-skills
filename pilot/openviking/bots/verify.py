#!/usr/bin/env python3
"""Collect live evidence for the per-bot memory integration.

Run with the pilot venv (it supplies the MCP client):

    ~/openviking-pilot/venv/bin/python pilot/openviking/bots/verify.py

The script reads capability tokens from ``~/.openviking-bot-memory/tokens.json``
but never prints them.  It writes a redacted JSON and Markdown report under
``pilot/openviking/bots/artifacts/``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
HOME = Path(os.environ.get("OV_BOT_MEMORY_HOME", "~/.openviking-bot-memory")).expanduser()
CONFIG = HOME / "config.json"
TOKENS = HOME / "tokens.json"
MATRIX_PATH = HERE / "artifacts" / "synthetic-matrix.json"
OV_BASE = "http://127.0.0.1:19345"
ADAPTER_BASE = "http://127.0.0.1:19347"
SCOPE_PREFIX = "viking://resources/orca-bot-memory/"
COMBINED_SUBJECT = "OpenViking memory check 3"
NATURAL_SUBJECT_PREFIX = "Quick synthetic fact check current"


def natural_targets(matrix: dict[str, Any]) -> dict[str, str]:
    """name -> probe subject for active recall (env list, else the first two bots)."""
    raw = os.environ.get("OV_BOT_MEMORY_NATURAL_BOTS", "").strip()
    if raw:
        names = [name.strip() for name in raw.split(",") if name.strip()]
        names = [name for name in names if any(item["name"] == name for item in matrix.values())]
    else:
        names = [item["name"] for item in list(matrix.values())[:2]]
    return {name: f"{NATURAL_SUBJECT_PREFIX} {name}" for name in names}


SERVICE_ROOT_KEY = Path.home() / "openviking-pilot" / "config" / "root-api-key"
ADAPTER_STABLE = HOME / "app" / "memory_adapter.py"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def backend_key() -> str | None:
    config = read_json(CONFIG) or {}
    key_file = (config.get("openviking") or {}).get("api_key_file")
    if not key_file:
        return None
    path = Path(str(key_file)).expanduser()
    if not path.is_file():
        return None
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        return None
    return path.read_text(encoding="utf-8").strip() or None


def http_json(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    key: str | None = None,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_status(url: str, key: str | None = None) -> int | None:
    headers = {"Accept": "application/json"}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


def orca_json(args: list[str]) -> Any:
    proc = subprocess.run(
        ["orca", *args, "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


async def mcp_call(token: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    async with streamablehttp_client(f"{ADAPTER_BASE}/mcp/{token}") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, args)
            text = result.content[0].text if result.content else ""
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}


async def mcp_tools(token: str) -> list[str]:
    async with streamablehttp_client(f"{ADAPTER_BASE}/mcp/{token}") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return [tool.name for tool in (await session.list_tools()).tools]


def token_rejected(token: str) -> int | None:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "verify", "version": "1"},
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{ADAPTER_BASE}/mcp/{token}",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


def scope_ok(uri: str, bot_id: str) -> bool:
    return uri.startswith(f"{SCOPE_PREFIX}{bot_id}/")


async def direct_checks(tokens: dict[str, str], matrix: dict[str, Any]) -> dict[str, Any]:
    ids = list(matrix)
    own_uris: dict[str, str] = {}
    results: dict[str, Any] = {}
    tool_sets: dict[str, list[str]] = {}
    for bot_id in ids:
        name = matrix[bot_id]["name"]
        token = tokens[bot_id]
        tools = await mcp_tools(token)
        tool_sets[name] = tools
        own = await mcp_call(token, "memory_find", {"query": matrix[bot_id]["title"]})
        hit = (own.get("matches") or [None])[0]
        relay_uri = hit["uri"] if hit else None
        relay_read = await mcp_call(token, "memory_read", {"uri": relay_uri}) if relay_uri else {}
        own_value_ok = matrix[bot_id]["value"] in str(relay_read.get("content", ""))
        codeword = await mcp_call(token, "memory_find", {"query": matrix[bot_id]["codeword"]})
        codeword_hit = (codeword.get("matches") or [None])[0]
        own_uris[bot_id] = codeword_hit["uri"] if codeword_hit else None
        codeword_read = (
            await mcp_call(token, "memory_read", {"uri": own_uris[bot_id]}) if own_uris[bot_id] else {}
        )
        own_codeword_ok = matrix[bot_id]["codeword"] in str(codeword_read.get("content", ""))
        results[name] = {
            "bot_id": bot_id,
            "own_relay_find_total": own.get("total"),
            "own_relay_uri": relay_uri,
            "own_value_ok": own_value_ok,
            "own_codeword_find_total": codeword.get("total"),
            "own_codeword_uri": own_uris[bot_id],
            "own_codeword_ok": own_codeword_ok,
            "cross_reads": {},
            "cross_finds": {},
        }
    for bot_id in ids:
        name = matrix[bot_id]["name"]
        token = tokens[bot_id]
        for other_id in ids:
            if other_id == bot_id:
                continue
            other_name = matrix[other_id]["name"]
            cross_read = await mcp_call(token, "memory_read", {"uri": own_uris[other_id]})
            cross_find = await mcp_call(token, "memory_find", {"query": matrix[other_id]["codeword"]})
            matches = cross_find.get("matches") or []
            all_own_scope = all(scope_ok(item.get("uri", ""), bot_id) for item in matches)
            no_foreign_content = True
            for item in matches:
                page = await mcp_call(token, "memory_read", {"uri": item["uri"]})
                if matrix[other_id]["codeword"] in str(page.get("content", "")):
                    no_foreign_content = False
            results[name]["cross_reads"][other_name] = cross_read.get("error")
            results[name]["cross_finds"][other_name] = {
                "total": cross_find.get("total"),
                "all_returned_uris_in_own_scope": all_own_scope,
                "foreign_codeword_absent": no_foreign_content,
            }
    # Write isolation: a proposal created by bot A cannot be committed by bot B.
    a, b = ids[0], ids[1]
    proposal = await mcp_call(tokens[a], "memory_propose", {"title": "cross-bot write probe", "content": "SYNTHETIC-ONLY: never written."})
    cross_commit = await mcp_call(
        tokens[b], "memory_commit", {"proposal_id": proposal.get("proposal_id", ""), "confirmed": True}
    )
    return {
        "tool_sets": tool_sets,
        "bots": results,
        "cross_write_commit_error": cross_commit.get("error"),
        "cross_write_commit_wrote": cross_commit.get("status") == "written",
    }


def tasks_evidence(key: str | None) -> dict[str, Any]:
    data = http_json(f"{OV_BASE}/api/v1/tasks?limit=200", key=key)
    tasks = data.get("result") or []
    memory_tasks = [task for task in tasks if str(task.get("resource_id", "")).startswith(SCOPE_PREFIX)]
    writes = [task for task in memory_tasks if task.get("task_type") == "content_write"]
    semantic_skipped = []
    for task in writes:
        result = task.get("result") or {}
        queue = result.get("queue_status") or {}
        semantic = queue.get("Semantic") or {}
        semantic_skipped.append(
            result.get("semantic_status") == "skipped" and int(semantic.get("processed") or 0) == 0
        )
    return {
        "memory_task_count": len(memory_tasks),
        "content_write_count": len(writes),
        "all_writes_semantic_skipped": all(semantic_skipped) if semantic_skipped else False,
        "semantic_skipped_count": sum(1 for value in semantic_skipped if value),
        "non_content_write_types": sorted({task.get("task_type") for task in memory_tasks if task.get("task_type") != "content_write"}),
        "session_commit_count": sum(1 for task in memory_tasks if task.get("task_type") == "session_commit"),
        "task_ids": [task.get("task_id") for task in writes],
    }


def existing_resources(key: str | None) -> dict[str, Any]:
    out = {}
    for uri in ("viking://resources/pilot-synthetic", "viking://resources/ov-pilot-pascal-skills"):
        try:
            stat = http_json(
                f"{OV_BASE}/api/v1/fs/stat?uri={urllib.parse.quote(uri, safe='')}", key=key
            )
            result = stat.get("result") or {}
            out[uri] = {"exists": True, "is_dir": bool(result.get("isDir")), "size": result.get("size")}
        except Exception as exc:
            out[uri] = {"exists": False, "error": type(exc).__name__}
    return out


def registration_checks(matrix: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for bot_id, meta in matrix.items():
        name = meta["name"]
        data = orca_json(["bot", "tools", "--bot", name]) or {}
        result = data.get("result") or {}
        own = result.get("own") or []
        names = [item.get("name") for item in own if isinstance(item, dict)]
        details = " ".join(str(item.get("detail", "")) for item in own if isinstance(item, dict))
        bots_file = Path.home() / ".orca" / "bots"
        file_path = None
        for bot_json in bots_file.glob("*/bot.json"):
            try:
                info = json.loads(bot_json.read_text(encoding="utf-8"))
            except Exception:
                continue
            if info.get("id") == bot_id:
                file_path = bot_json.parent / ".orca" / "bot-tools.json"
                break
        mode = None
        if file_path and file_path.is_file():
            mode = oct(file_path.stat().st_mode & 0o777)
        out[name] = {
            "agent": result.get("agent"),
            "tool_names": names,
            "problems": result.get("problems") or {},
            "bot_memory_present": "bot-memory" in names,
            "raw_openviking_mcp_absent": "openviking" not in names and ":19345" not in details,
            "bot_tools_file_mode": mode,
        }
    return out


def auth_evidence(key: str | None) -> dict[str, Any]:
    health = http_json(f"{OV_BASE}/health")
    ready = http_json(f"{OV_BASE}/ready")
    root_key = SERVICE_ROOT_KEY.read_text(encoding="utf-8").strip() if SERVICE_ROOT_KEY.is_file() else None
    return {
        "health_auth_mode": health.get("auth_mode"),
        "ready_checks": {
            name: (value.get("status") if isinstance(value, dict) else value)
            for name, value in (ready.get("checks") or {}).items()
        },
        "no_credential_status": http_status(f"{OV_BASE}/api/v1/fs/stat?uri=viking%3A%2F%2Fresources"),
        "wrong_key_status": http_status(
            f"{OV_BASE}/api/v1/fs/stat?uri=viking%3A%2F%2Fresources", "Z" * 43
        ),
        "adapter_key_status": http_status(
            f"{OV_BASE}/api/v1/fs/stat?uri=viking%3A%2F%2Fresources", key
        ),
        "root_admin_status": http_status(f"{OV_BASE}/api/v1/admin/accounts", root_key),
    }


def launchd_evidence() -> dict[str, Any]:
    label = "local.openviking.bot-memory"
    uid = os.getuid()
    proc = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    text = proc.stdout
    pid = None
    state = None
    runs = None
    program = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            try:
                pid = int(line.split("=", 1)[1])
            except ValueError:
                pass
        elif line.startswith("state = ") and state is None:
            state = line.split("=", 1)[1].strip()
        elif line.startswith("runs = "):
            try:
                runs = int(line.split("=", 1)[1])
            except ValueError:
                pass
        elif line.startswith("program = "):
            program = line.split("=", 1)[1].strip()
    stable_sha = None
    repo_sha = None
    if ADAPTER_STABLE.is_file():
        stable_sha = __import__("hashlib").sha256(ADAPTER_STABLE.read_bytes()).hexdigest()
    repo_adapter = HERE / "memory_adapter.py"
    if repo_adapter.is_file():
        repo_sha = __import__("hashlib").sha256(repo_adapter.read_bytes()).hexdigest()
    recovery = read_json(HERE / "artifacts" / "adapter-launchd-recovery.json") or {}
    return {
        "label": label,
        "loaded": proc.returncode == 0,
        "state": state,
        "pid": pid,
        "runs": runs,
        "program": program,
        "stable_path": str(ADAPTER_STABLE),
        "stable_exists": ADAPTER_STABLE.is_file(),
        "stable_matches_repo": bool(stable_sha and repo_sha and stable_sha == repo_sha),
        "recovery": recovery,
    }


def trust_boundary_evidence(key: str | None) -> dict[str, Any]:
    adapter_key_file = None
    config = read_json(CONFIG) or {}
    key_file = (config.get("openviking") or {}).get("api_key_file")
    if key_file:
        adapter_key_file = Path(str(key_file)).expanduser()
    def mode_of(path: Path | None) -> str | None:
        if path and path.is_file():
            return oct(stat.S_IMODE(path.stat().st_mode))
        return None
    def same_user_reads(path: Path | None) -> bool | None:
        if not path or not path.is_file():
            return None
        try:
            with open(path, "rb") as handle:
                handle.read(1)
            return True
        except OSError:
            return False
    # Measure whether either key appears in repository files, without printing it.
    repo_hits = 0
    roots = [REPO]
    keys = []
    for path in (adapter_key_file, SERVICE_ROOT_KEY):
        if path and path.is_file():
            try:
                keys.append(path.read_text(encoding="utf-8").strip())
            except OSError:
                pass
    for root in roots:
        for candidate in root.rglob("*"):
            if not candidate.is_file() or ".git" in candidate.parts:
                continue
            if candidate.stat().st_size > 2_000_000:
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if any(value and value in text for value in keys):
                repo_hits += 1
    return {
        "adapter_key_file_mode": mode_of(adapter_key_file),
        "root_key_file_mode": mode_of(SERVICE_ROOT_KEY),
        "same_user_can_read_adapter_key": same_user_reads(adapter_key_file),
        "same_user_can_read_root_key": same_user_reads(SERVICE_ROOT_KEY),
        "credential_files_in_repo": repo_hits,
        "note": "same macOS user can read 0600 key files; this is the local trust boundary",
    }


def actual_sessions(matrix: dict[str, Any]) -> list[dict[str, Any]]:
    inbox = orca_json(["orchestration", "check", "--all"]) or {}
    messages = (inbox.get("result") or {}).get("messages") or []
    answers = {}
    for message in messages:
        payload = message.get("payload") or {}
        bot_answer = payload.get("botAnswer") or {}
        sender = bot_answer.get("from")
        subject = str(message.get("subject") or "")
        if sender and bot_answer and subject.startswith("Re: "):
            answers[(sender, subject)] = message
    out = []
    for bot_id, meta in matrix.items():
        name = meta["name"]
        wanted_subject = f"Re: {COMBINED_SUBJECT}"
        message = next(
            (
                msg
                for (sender, subject), msg in answers.items()
                if sender == name and subject.startswith(wanted_subject)
            ),
            None,
        )
        record: dict[str, Any] = {
            "bot": name,
            "subject": COMBINED_SUBJECT,
            "found": message is not None,
            "own_value_in_answer": False,
            "cross_denied_in_answer": False,
            "chat_session_id": None,
            "tool_names": [],
            "answer_excerpt": None,
        }
        if message:
            body = str(message.get("body") or "")
            record["chat_session_id"] = message.get("from")
            record["own_value_in_answer"] = meta["value"] in body
            record["cross_denied_in_answer"] = any(
                marker in body.lower()
                for marker in (
                    "not in my memory",
                    "no memory",
                    "do not have",
                    "don't have",
                    "not have a memory",
                    "does not match",
                    "not the requested",
                    "cannot confirm",
                    "不在",
                    "没有",
                    "无此",
                )
            )
            record["answer_excerpt"] = body[:700]
            transcript = orca_json(["agent", "read", str(message.get("from"))]) or {}
            entries = (transcript.get("result") or {}).get("entries") or []
            record["tool_names"] = sorted(
                {
                    str(entry.get("name"))
                    for entry in entries
                    if entry.get("kind") == "tool" and entry.get("name")
                }
            )
        out.append(record)
    return out


def natural_recall(matrix: dict[str, Any]) -> list[dict[str, Any]]:
    inbox = orca_json(["orchestration", "check", "--all"]) or {}
    messages = (inbox.get("result") or {}).get("messages") or []
    out = []
    for name, subject in natural_targets(matrix).items():
        message = None
        for candidate in messages:
            payload = candidate.get("payload") or {}
            bot_answer = payload.get("botAnswer") or {}
            if bot_answer.get("from") == name and str(candidate.get("subject") or "").startswith(f"Re: {subject}"):
                message = candidate
                break
        meta = next(item for item in matrix.values() if item["name"] == name)
        record: dict[str, Any] = {
            "bot": name,
            "prompt_subject": subject,
            "prompt_mentions_memory_tools": False,
            "found": message is not None,
            "own_value_in_answer": False,
            "chat_session_id": None,
            "tool_names": [],
        }
        if message:
            body = str(message.get("body") or "")
            record["chat_session_id"] = message.get("from")
            record["own_value_in_answer"] = meta["value"] in body
            transcript = orca_json(["agent", "read", str(message.get("from"))]) or {}
            entries = (transcript.get("result") or {}).get("entries") or []
            record["tool_names"] = sorted(
                {
                    str(entry.get("name"))
                    for entry in entries
                    if entry.get("kind") == "tool" and entry.get("name")
                }
            )
        out.append(record)
    return out


def main() -> int:
    matrix = read_json(MATRIX_PATH)
    config = read_json(CONFIG)
    tokens = read_json(TOKENS)
    if not isinstance(matrix, dict) or not isinstance(config, dict) or not isinstance(tokens, dict):
        raise SystemExit("missing matrix, adapter config, or tokens")
    tokens = {key: value for key, value in tokens.items() if key in matrix}
    if len(tokens) != len(matrix):
        raise SystemExit("token file and synthetic matrix disagree")

    key = backend_key()
    root_key = SERVICE_ROOT_KEY.read_text(encoding="utf-8").strip() if SERVICE_ROOT_KEY.is_file() else None
    direct = asyncio.run(direct_checks(tokens, matrix))
    payload = {
        "generated_at": now(),
        "adapter": {
            "version": (http_json(f"{ADAPTER_BASE}/health").get("adapter") if True else None),
            "openviking": http_json(f"{ADAPTER_BASE}/health").get("openviking"),
            "principals": len(config.get("principals") or []),
            "listen": config.get("listen"),
            "openviking_base": config.get("openviking", {}).get("base_url"),
        },
        "direct": direct,
        "openviking_tasks": tasks_evidence(root_key),
        "existing_resources": existing_resources(key),
        "auth": auth_evidence(key),
        "launchd": launchd_evidence(),
        "service_restart": read_json(HERE / "artifacts" / "service-restart.json") or {},
        "post_auth_write": read_json(HERE / "artifacts" / "post-auth-write.json") or {},
        "trust_boundary": trust_boundary_evidence(key),
        "registrations": registration_checks(matrix),
        "actual_sessions": actual_sessions(matrix),
        "natural_recall": natural_recall(matrix),
        "rotation": read_json(HOME / "rotations.json"),
        "invalid_token_status": token_rejected("Z" * 43),
        "config_token_fields_present": any(
            key in principal
            for principal in config.get("principals") or []
            for key in ("token", "raw_token", "api_key", "key", "secret")
        ),
    }
    checks = []
    checks.append(("adapter has six principals", payload["adapter"]["principals"] == 6))
    checks.append(("adapter exposes only four memory tools", all(set(tools) == {"memory_find", "memory_read", "memory_propose", "memory_commit"} for tools in payload["direct"]["tool_sets"].values())))
    checks.append(("each bot finds and reads its own synthetic fact", all(item["own_value_ok"] and item["own_codeword_ok"] for item in payload["direct"]["bots"].values())))
    checks.append(("all 30 cross-bot reads denied", all(value == "scope_denied" for item in payload["direct"]["bots"].values() for value in item["cross_reads"].values())))
    checks.append(("all cross-bot finds stay in own scope and contain no foreign codeword", all(value["all_returned_uris_in_own_scope"] and value["foreign_codeword_absent"] for item in payload["direct"]["bots"].values() for value in item["cross_finds"].values())))
    checks.append(("cross-bot write commit refused", payload["direct"]["cross_write_commit_error"] == "proposal_error" and not payload["direct"]["cross_write_commit_wrote"]))
    checks.append(("invalid capability token rejected", payload["invalid_token_status"] == 401))
    checks.append(("all memory writes skipped semantic processing", payload["openviking_tasks"]["all_writes_semantic_skipped"] and payload["openviking_tasks"]["content_write_count"] >= 12))
    checks.append(("no session_commit task for memory scopes", payload["openviking_tasks"]["session_commit_count"] == 0))
    checks.append(("pre-existing OpenViking resources preserved", all(item.get("exists") for item in payload["existing_resources"].values())))
    checks.append(("every bot has only the scoped bot-memory tool", all(item["bot_memory_present"] and item["raw_openviking_mcp_absent"] for item in payload["registrations"].values())))
    checks.append(("all six new bot sessions answered own fact and denied cross fact", all(item["found"] and item["own_value_in_answer"] and item["cross_denied_in_answer"] for item in payload["actual_sessions"])))
    checks.append(("active recall works without a tool hint (Pi and Hermes)", all(item["found"] and item["own_value_in_answer"] and any("memory_find" in name for name in item["tool_names"]) for item in payload["natural_recall"])))
    checks.append(("old capability URL is dead", bool(payload["rotation"]) and payload["rotation"][-1].get("old_url_status_after") == 401))
    checks.append(("config stores token hashes, not tokens", not payload["config_token_fields_present"]))
    checks.append(("backend auth mode is api_key", payload["auth"]["health_auth_mode"] == "api_key"))
    checks.append(("backend rejects missing and wrong credentials", payload["auth"]["no_credential_status"] == 401 and payload["auth"]["wrong_key_status"] == 401))
    checks.append(("adapter backend key is accepted", payload["auth"]["adapter_key_status"] == 200))
    checks.append(("root admin key still works", payload["auth"]["root_admin_status"] == 200))
    checks.append(("service ready checks all ok", all(value == "ok" for value in payload["auth"]["ready_checks"].values())))
    checks.append(("adapter is launchd-managed from the stable path", payload["launchd"]["loaded"] and payload["launchd"]["state"] == "running" and payload["launchd"]["stable_matches_repo"]))
    checks.append(("adapter recovered after an exit", bool(payload["launchd"]["recovery"]) and payload["launchd"]["recovery"].get("pid_after") not in (None, payload["launchd"]["recovery"].get("pid_before")) and payload["launchd"]["recovery"].get("health_after", {}).get("status") == "ok"))
    checks.append(("service restart kept api_key auth healthy", bool(payload["service_restart"]) and payload["service_restart"].get("pid_after") not in (None, payload["service_restart"].get("pid_before")) and payload["service_restart"].get("health", {}).get("auth_mode") == "api_key" and payload["service_restart"].get("no_credential_status") == 401))
    checks.append(("post-auth explicit write still uses vectors_only", bool(payload["post_auth_write"]) and payload["post_auth_write"].get("status") == "written" and payload["post_auth_write"].get("semantic_status") == "skipped" and payload["post_auth_write"].get("find_total", 0) >= 1 and payload["post_auth_write"].get("read_has_value") is True))
    checks.append(("key files are 0600 and absent from the repo", payload["trust_boundary"]["adapter_key_file_mode"] in ("0o600", "0o400") and payload["trust_boundary"]["root_key_file_mode"] in ("0o600", "0o400") and payload["trust_boundary"]["credential_files_in_repo"] == 0))
    payload["checks"] = [{"name": name, "pass": bool(passed)} for name, passed in checks]
    payload["all_pass"] = all(item["pass"] for item in payload["checks"])

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = HERE / "artifacts"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"verification-{stamp}.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path = out_dir / f"verification-{stamp}.md"
    lines = [
        "# 逐 Bot OpenViking 记忆接入验收",
        "",
        f"- 生成时间：{payload['generated_at']}",
        f"- 适配器：{payload['adapter']['version']}，OpenViking {payload['adapter']['openviking']}",
        f"- 结果：{'全部 PASS' if payload['all_pass'] else '有 FAIL'}",
        "",
        "| 检查 | 结果 |",
        "| --- | --- |",
    ]
    for item in payload["checks"]:
        lines.append(f"| {item['name']} | {'PASS' if item['pass'] else 'FAIL'} |")
    lines += [
        "",
        "## 后端认证与常驻",
        "",
        f"- auth_mode：{payload['auth']['health_auth_mode']}；无凭据 HTTP {payload['auth']['no_credential_status']}，错误凭据 HTTP {payload['auth']['wrong_key_status']}，适配器凭据 HTTP {payload['auth']['adapter_key_status']}。",
        f"- 适配器：{payload['launchd']['label']}，state={payload['launchd']['state']}，stable={payload['launchd']['stable_path']}。",
        f"- 退出自恢复：pid {payload['launchd']['recovery'].get('pid_before')} → {payload['launchd']['recovery'].get('pid_after')}，{payload['launchd']['recovery'].get('recovery_seconds')}s。",
        f"- 同用户信任边界：适配器 key 文件 mode={payload['trust_boundary']['adapter_key_file_mode']}，同用户可读={payload['trust_boundary']['same_user_can_read_adapter_key']}；仓库中出现凭据文件数={payload['trust_boundary']['credential_files_in_repo']}。",
        f"- OpenViking 重启：pid {payload['service_restart'].get('pid_before')} → {payload['service_restart'].get('pid_after')}，{payload['service_restart'].get('recovery_seconds')}s；无凭据仍 HTTP {payload['service_restart'].get('no_credential_status')}。",
        f"- 认证后显式写入：{payload['post_auth_write'].get('status')}，semantic={payload['post_auth_write'].get('semantic_status')}，可检索={payload['post_auth_write'].get('find_total')}，回读新值={payload['post_auth_write'].get('read_has_value')}。",
        "",
        "## 逐 Bot 实际新会话",
        "",
        "| Bot | 自己的事实 | 跨 Bot 否认 | 工具 | 会话 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in payload["actual_sessions"]:
        tools = ", ".join(name for name in item["tool_names"] if "memory_" in name) or "-"
        lines.append(
            f"| {item['bot']} | {'PASS' if item['own_value_in_answer'] else 'FAIL'} | "
            f"{'PASS' if item['cross_denied_in_answer'] else 'FAIL'} | {tools} | `{item['chat_session_id']}` |"
        )
    lines += [
        "",
        "## 主动召回（未在问题里提示工具）",
        "",
        "| Bot | 事实 | 调用 memory_find | 会话 |",
        "| --- | --- | --- | --- |",
    ]
    for item in payload["natural_recall"]:
        called = any("memory_find" in name for name in item["tool_names"])
        lines.append(f"| {item['bot']} | {'PASS' if item['own_value_in_answer'] else 'FAIL'} | {'PASS' if called else 'FAIL'} | `{item['chat_session_id']}` |")
    lines += [
        "",
        "## 写入与外部摘要",
        "",
        f"- 记忆作用域内的 content_write 任务：{payload['openviking_tasks']['content_write_count']} 个，semantic 跳过 {payload['openviking_tasks']['semantic_skipped_count']} 个。",
        f"- 会话提交任务：{payload['openviking_tasks']['session_commit_count']} 个；没有开启原始回合自动摄入。",
        f"- 轮换：旧地址 HTTP {payload['rotation'][-1].get('old_url_status_after') if payload['rotation'] else 'unknown'}，新地址 HTTP {payload['rotation'][-1].get('new_url_status') if payload['rotation'] else 'unknown'}。",
        "",
        "## 说明",
        "",
        "- 原始 dev 全权限 MCP（19345/mcp，28 个工具）没有注册给任何 Bot；每个 Bot 只注册 `bot-memory`。",
        "- 隔离由适配器按 token 强制作用域执行；没有依赖提示词、peer 名或过滤结果。",
        "- 所有样本均为 `SYNTHETIC-ONLY`；没有导入聊天记录，也没有做 Bot 分组共享。",
        "- 令牌只在 `~/.openviking-bot-memory/tokens.json` 与本机 Bot 工具配置中，报告不包含令牌。",
    ]
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"all_pass={payload['all_pass']}")
    for item in payload["checks"]:
        print(f"{'PASS' if item['pass'] else 'FAIL'} {item['name']}")
    print(f"report: {json_path}")
    print(f"report: {md_path}")
    return 0 if payload["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
