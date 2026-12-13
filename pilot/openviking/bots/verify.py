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
import subprocess
import sys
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
COMBINED_SUBJECT = "OpenViking memory check 2"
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




def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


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


def tasks_evidence() -> dict[str, Any]:
    data = http_json(f"{OV_BASE}/api/v1/tasks?limit=200")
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


def existing_resources() -> dict[str, Any]:
    out = {}
    for uri in ("viking://resources/pilot-synthetic", "viking://resources/ov-pilot-pascal-skills"):
        try:
            stat = http_json(f"{OV_BASE}/api/v1/fs/stat?uri={urllib.parse.quote(uri, safe='')}")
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
        "openviking_tasks": tasks_evidence(),
        "existing_resources": existing_resources(),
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
