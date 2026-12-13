#!/usr/bin/env python3
"""Seed one synthetic fact and one audit codeword per bot, through the adapter.

This is test data only.  It writes the local matrix that ``verify.py`` reads:

    ~/.../pilot/openviking/bots/artifacts/synthetic-matrix.json

Run with the pilot venv after ``provision.py apply`` and ``run.sh``.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("OV_BOT_MEMORY_HOME", "~/.openviking-bot-memory")).expanduser()
CONFIG = HOME / "config.json"
TOKENS = HOME / "tokens.json"
MATRIX = HERE / "artifacts" / "synthetic-matrix.json"
ADAPTER = "http://127.0.0.1:19347"
BOTS_DIR = Path(os.environ.get("ORCA_BOTS_DIR", "~/.orca/bots")).expanduser()

FACTS = [
    ("Zephyr relay window", "19 minutes"),
    ("Orchid relay window", "31 minutes"),
    ("Cobalt relay window", "47 minutes"),
    ("Juniper relay window", "12 minutes"),
    ("Basalt relay window", "58 minutes"),
    ("Cinder relay window", "26 minutes"),
]


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


async def call(token: str, tool: str, args: dict):
    async with streamablehttp_client(f"{ADAPTER}/mcp/{token}") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            text = (await session.call_tool(tool, args)).content[0].text
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}


async def ensure(bot_id: str, token: str, name: str, title: str, value: str, codeword: str) -> dict:
    relay = await call(token, "memory_find", {"query": title})
    if relay.get("error"):
        raise SystemExit(f"adapter error for {name}: {relay['error']}")
    if not relay.get("total"):
        proposal = await call(
            token,
            "memory_propose",
            {"title": title, "content": f"SYNTHETIC-ONLY: The {title} for this bot is {value}."},
        )
        if "proposal_id" not in proposal:
            raise SystemExit(f"propose failed for {name}: {proposal}")
        written = await call(
            token,
            "memory_commit",
            {"proposal_id": proposal["proposal_id"], "confirmed": True},
        )
        if written.get("status") != "written":
            raise SystemExit(f"commit failed for {name}: {written}")
        relay_uri = written.get("uri")
    else:
        relay_uri = relay["matches"][0]["uri"]

    found_code = await call(token, "memory_find", {"query": codeword})
    if not found_code.get("total"):
        proposal = await call(
            token,
            "memory_propose",
            {
                "title": f"Codeword {codeword}",
                "content": f"SYNTHETIC-ONLY: This bot's audit codeword is {codeword}.",
            },
        )
        if "proposal_id" not in proposal:
            raise SystemExit(f"codeword propose failed for {name}: {proposal}")
        written = await call(
            token,
            "memory_commit",
            {"proposal_id": proposal["proposal_id"], "confirmed": True},
        )
        if written.get("status") != "written":
            raise SystemExit(f"codeword commit failed for {name}: {written}")
        codeword_uri = written.get("uri")
    else:
        codeword_uri = found_code["matches"][0]["uri"]
    return {
        "name": name,
        "title": title,
        "value": value,
        "codeword": codeword,
        "relay_uri": relay_uri,
        "codeword_uri": codeword_uri,
    }


async def main() -> int:
    config = read_json(CONFIG)
    tokens = read_json(TOKENS)
    if not isinstance(config, dict) or not isinstance(tokens, dict):
        raise SystemExit("run provision.py apply and start the adapter first")
    principals = [item for item in config.get("principals") or [] if item.get("bot_id") in tokens]
    if not principals:
        raise SystemExit("no configured principals")
    previous = read_json(MATRIX) or {}
    matrix = {}
    for index, principal in enumerate(principals[: len(FACTS)]):
        bot_id = principal["bot_id"]
        name = principal.get("name") or bot_id
        title, value = FACTS[index]
        old = previous.get(bot_id) or {}
        codeword = old.get("codeword") or f"QX-{secrets.token_hex(4).upper()}"
        matrix[bot_id] = await ensure(bot_id, tokens[bot_id], name, title, value, codeword)
        print(f"seeded {index + 1}/{min(len(principals), len(FACTS))}")
    MATRIX.parent.mkdir(parents=True, exist_ok=True)
    MATRIX.write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"matrix: {MATRIX}")
    print("all facts are SYNTHETIC-ONLY")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
