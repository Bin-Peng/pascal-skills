#!/usr/bin/env python3
"""End-to-end check for shared group memory: in-group read, cross-group isolation.

Talks to the bot-memory adapter exactly like a bot does: MCP over loopback with
one capability token per bot taken from ~/.openviking-bot-memory/tokens.json.
Tokens and memory bodies are never printed.

Run with the adapter's venv (it needs the `mcp` client package):
  "$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" \
      scripts/group_memory_check.py write|find|cleanup|health
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import quote

ADAPTER = "http://127.0.0.1:19347"
TOKENS = Path.home() / ".openviking-bot-memory/tokens.json"
OV = "http://127.0.0.1:19345"
OV_KEY_FILE = Path.home() / ".openviking-bot-memory/backend-api-key"
# Reports default to the runtime home so public repository checkouts never
# receive live bot identifiers or resource names.
REPORT_DIR = Path(
    os.environ.get(
        "OV_GROUP_REPORTS_DIR",
        str(Path.home() / ".openviking-bot-memory" / "reports"),
    )
).expanduser()
STATE = REPORT_DIR / "group-rename-check.json"

MARKER = "TEST-GROUP-RENAME"
CONFIG = Path(
    os.environ.get(
        "OV_BOT_MEMORY_CONFIG",
        str(Path.home() / ".openviking-bot-memory" / "config.json"),
    )
).expanduser()

BODY = (
    f"{MARKER}: adapter group-scope verification marker created on "
    f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}. "
    "This is a synthetic test entry with no private facts; it exists only to prove "
    "that bots in the same memory group can read each other's writes and that bots in "
    "the other group cannot."
)



def load_group_members() -> dict[str, list[str]]:
    """Read current group membership from the runtime adapter config."""
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    members: dict[str, list[str]] = {}
    for principal in data.get("principals") or []:
        if not isinstance(principal, dict):
            continue
        group = principal.get("group")
        bot_id = principal.get("bot_id")
        if isinstance(group, str) and group and isinstance(bot_id, str) and bot_id:
            members.setdefault(group, []).append(bot_id)
    if not members:
        raise SystemExit(f"no grouped principals in {CONFIG}")
    return dict(sorted(members.items()))


def tokens() -> dict[str, str]:
    return json.loads(TOKENS.read_text(encoding="utf-8"))


def adapter_health() -> dict:
    with urlrequest.urlopen(f"{ADAPTER}/health", timeout=5) as resp:
        return json.loads(resp.read().decode())


class Mcp:
    """Async MCP client (streamable HTTP) using the same MCP path a bot uses."""

    def __init__(self, token: str) -> None:
        self.url = f"{ADAPTER}/mcp/{token}"

    async def __aenter__(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        self._cm = streamablehttp_client(self.url)
        read, write, _ = await self._cm.__aenter__()
        self._session_cm = ClientSession(read, write)
        self.session = await self._session_cm.__aenter__()
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await self._session_cm.__aexit__(*exc)
        finally:
            await self._cm.__aexit__(*exc)

    async def tool(self, tool: str, **arguments) -> dict:
        result = await self.session.call_tool(tool, arguments)
        return result.structuredContent or {}


def group_hits(hits: dict, group: str) -> list[str]:
    prefix = f"viking://resources/orca-bot-memory/groups/{group}/"
    return [h["uri"] for h in hits.get("matches") or [] if h.get("uri", "").startswith(prefix)]


async def do_write() -> int:
    tok = tokens()
    groups = load_group_members()
    writers = {group: members[0] for group, members in groups.items()}
    out: dict = {}
    for group, bot_id in writers.items():
        async with Mcp(tok[bot_id]) as mcp:
            prop = await mcp.tool(
                "memory_propose",
                title=f"{MARKER} {group} read-isolation probe",
                content=BODY,
            )
            if "proposal_id" not in prop:
                print(json.dumps({"group": group, "propose_error": prop.get("error")}))
                return 1
            commit = await mcp.tool(
                "memory_commit", proposal_id=prop["proposal_id"], confirmed=True
            )
            out[group] = {
                "writer": bot_id,
                "scope": commit.get("scope"),
                "uri": commit.get("uri"),
                "status": commit.get("status"),
            }
            print(json.dumps({"group": group, "writer": bot_id,
                              "scope": commit.get("scope"),
                              "status": commit.get("status")}))
    STATE.parent.mkdir(parents=True, exist_ok=True)
    prev = json.loads(STATE.read_text()) if STATE.exists() else {}
    prev["written"] = out
    STATE.write_text(json.dumps(prev, indent=2))
    return 0


async def do_find(wait_seconds: int = 120) -> int:
    tok = tokens()
    groups = load_group_members()
    writers = {group: members[0] for group, members in groups.items()}
    peers = {group: members[1:] for group, members in groups.items()}
    report: dict = {"health": adapter_health(), "in_group": {}, "cross_group": {}}

    # Wait until each writer can recall its own freshly committed marker.
    deadline = time.time() + wait_seconds
    for group in writers:
        while True:
            async with Mcp(tok[writers[group]]) as mcp:
                hits = await mcp.tool("memory_find", query=MARKER, limit=10)
            found = group_hits(hits, group)
            if found:
                report["in_group"][group] = {
                    "writer_self": {"scope": hits.get("scope"), "can_read": True}
                }
                break
            if time.time() >= deadline:
                report["in_group"][group] = {
                    "writer_self": {"scope": hits.get("scope"), "can_read": False}
                }
                break
            await asyncio.sleep(5)

    # Same-group peers must see the group scope and read the marker.
    for group, group_peers in peers.items():
        for peer in group_peers:
            async with Mcp(tok[peer]) as mcp:
                hits = await mcp.tool("memory_find", query=MARKER, limit=10)
            report["in_group"][group][f"peer:{peer[:8]}"] = {
                "scope": hits.get("scope"),
                "group_hits": len(group_hits(hits, group)),
                "can_read": len(group_hits(hits, group)) > 0,
            }

    # Other-group bots must not see it, even though the query is identical.
    for group in groups:
        for other in groups:
            if other == group:
                continue
            for peer in groups[other]:
                async with Mcp(tok[peer]) as mcp:
                    hits = await mcp.tool("memory_find", query=MARKER, limit=20)
                leaked = group_hits(hits, group)
                report["cross_group"].setdefault(group, {})[f"other:{peer[:8]}"] = {
                    "scope": hits.get("scope"),
                    "leaked": len(leaked),
                    "isolated": len(leaked) == 0,
                }

    prev = json.loads(STATE.read_text()) if STATE.exists() else {}
    prev["verification"] = report
    STATE.write_text(json.dumps(prev, indent=2))
    print(json.dumps(report, indent=2))

    isolated = all(
        v.get("isolated")
        for g in report["cross_group"].values()
        for v in g.values()
    )
    readable = all(
        v.get("can_read")
        for g in report["in_group"].values()
        for v in g.values()
        if isinstance(v, dict) and "can_read" in v
    )
    return 0 if (isolated and readable) else 2


def ov_delete(uri: str) -> dict:
    key = OV_KEY_FILE.read_text(encoding="utf-8").strip()
    req = urlrequest.Request(
        f"{OV}/api/v1/fs?uri={quote(uri, safe='')}",
        method="DELETE",
        headers={"X-API-Key": key, "Accept": "application/json"},
    )
    try:
        with urlrequest.urlopen(req, timeout=20) as resp:
            return {"status": "deleted", "code": resp.status}
    except urlerror.HTTPError as exc:
        return {"status": "failed", "code": exc.code}


async def do_cleanup() -> int:
    state = json.loads(STATE.read_text())
    results = {}
    for group, info in (state.get("written") or {}).items():
        uri = info.get("uri")
        if uri:
            results[group] = {"uri": uri, **ov_delete(uri)}
    tok = tokens()
    groups = load_group_members()
    writers = {group: members[0] for group, members in groups.items()}
    recheck = {}
    for group, bot_id in writers.items():
        async with Mcp(tok[bot_id]) as mcp:
            hits = await mcp.tool("memory_find", query=MARKER, limit=20)
        recheck[group] = len(group_hits(hits, group))
    state["cleanup"] = {"deleted": results, "group_hits_after_cleanup": recheck}
    STATE.write_text(json.dumps(state, indent=2))
    print(json.dumps(state["cleanup"], indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["write", "find", "cleanup", "health"])
    ap.add_argument("--wait", type=int, default=120)
    args = ap.parse_args()
    if args.action == "health":
        print(json.dumps(adapter_health(), indent=2))
        return 0
    if args.action == "write":
        return asyncio.run(do_write())
    if args.action == "find":
        return asyncio.run(do_find(args.wait))
    return asyncio.run(do_cleanup())


if __name__ == "__main__":
    sys.exit(main())
