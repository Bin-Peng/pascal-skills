#!/usr/bin/env python3
"""Add the OpenViking memory-usage rule to each bot's owner-controlled SOUL.md.

Orca regenerates ``AGENTS.md`` on its own, so the durable place for usage
guidance is ``SOUL.md``.  This rule is guidance only: it tells the bot when to
call the memory tools.  Isolation is enforced by the adapter, never by this
text.

Usage:
    python3 agent_rules.py plan
    python3 agent_rules.py apply
    python3 agent_rules.py rollback
    python3 agent_rules.py status
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
DEFAULT_HOME = Path(os.environ.get("OV_BOT_MEMORY_HOME", "~/.openviking-bot-memory")).expanduser()
ORCA_BOTS = Path(os.environ.get("ORCA_BOTS_DIR", "~/.orca/bots")).expanduser()
BEGIN = "<!-- ov-bot-memory:begin -->"
END = "<!-- ov-bot-memory:end -->"
BLOCK = f"""{BEGIN}
## 长期记忆（OpenViking，逐 Bot 独立作用域）

- 回答前先查记忆：任何可能涉及既往事实、决定、偏好、进行中的工作、或用户曾让你记住的内容，先用 `memory_find` 检索本 Bot 的记忆；命中后用 `memory_read` 读原文，并在回答里引用它给出的 `viking://` URI。不要只凭印象或只用本地文件回答。
- 只做显式写入：只有用户明确要求记住、或明确确认某条事实应长期保存时，才 `memory_propose`；把预览给用户看，确认后再 `memory_commit(confirmed=true)`。不要自动保存整段对话或原始回合。
- 作用域已由适配器强制隔离：不要用 shell、文件或其他 Bot 的配置去读取别的 Bot 的记忆；也不要因为这条提示而假设可以跨 Bot。
{END}
"""


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def write_private_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def discover_bots() -> list[dict[str, Any]]:
    bots: list[dict[str, Any]] = []
    for bot_json in sorted(ORCA_BOTS.glob("*/bot.json")):
        try:
            data = json.loads(bot_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not data.get("id") or not data.get("name"):
            continue
        bots.append(
            {
                "id": data["id"],
                "name": data["name"],
                "folder": bot_json.parent,
                "soul": bot_json.parent / "SOUL.md",
            }
        )
    return bots


def has_block(text: str) -> bool:
    return BEGIN in text and END in text


def apply_block(text: str) -> str:
    if has_block(text):
        return text
    separator = "" if text.endswith("\n") else "\n"
    return f"{text}{separator}\n{BLOCK}"


def remove_block(text: str) -> str:
    pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.DOTALL)
    cleaned = pattern.sub("", text)
    cleaned = re.sub(r"\n{3,}$", "\n", cleaned)
    return cleaned


def plan(bots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for bot in bots:
        text = bot["soul"].read_text(encoding="utf-8") if bot["soul"].is_file() else ""
        out.append(
            {
                "bot": bot,
                "present": has_block(text),
                "exists": bot["soul"].is_file(),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if bot["soul"].is_file() else None,
            }
        )
    return out


def print_plan(items: list[dict[str, Any]]) -> None:
    print(f"{'bot':<18} {'soul':<10} rule")
    for item in items:
        print(f"{item['bot']['name']:<18} {'yes' if item['exists'] else 'missing':<10} {'present' if item['present'] else 'to-add'}")


def cmd_plan(args: argparse.Namespace) -> int:
    print_plan(plan(discover_bots()))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    print_plan(plan(discover_bots()))
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    bots = discover_bots()
    items = plan(bots)
    if args.bot:
        wanted = {name.strip() for name in args.bot.split(",") if name.strip()}
        items = [item for item in items if item["bot"]["name"] in wanted or item["bot"]["id"] in wanted]
    if args.dry_run:
        print_plan(items)
        return 0
    stamp_text = stamp()
    backup_root = args.home / "backups" / f"{stamp_text}-soul"
    manifest_path = args.home / f"soul-rules-{stamp_text}.json"
    records = []
    for item in items:
        bot = item["bot"]
        soul = bot["soul"]
        if not soul.is_file():
            records.append({"bot_id": bot["id"], "bot_name": bot["name"], "status": "missing"})
            continue
        original = soul.read_text(encoding="utf-8")
        if has_block(original):
            records.append({"bot_id": bot["id"], "bot_name": bot["name"], "status": "unchanged"})
            continue
        backup = backup_root / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', bot['name']) or 'bot'}-{bot['id'][:8]}" / "SOUL.md"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(original, encoding="utf-8")
        backup.chmod(0o600)
        updated = apply_block(original)
        soul.write_text(updated, encoding="utf-8")
        records.append(
            {
                "bot_id": bot["id"],
                "bot_name": bot["name"],
                "status": "added",
                "backup_file": str(backup),
                "backup_sha256": hashlib.sha256(original.encode("utf-8")).hexdigest(),
                "updated_sha256": hashlib.sha256(updated.encode("utf-8")).hexdigest(),
            }
        )
    manifest = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "begin": BEGIN,
        "end": END,
        "backup_root": str(backup_root),
        "bots": records,
    }
    write_private_json(manifest_path, manifest)
    write_private_json(args.home / "soul-rules.json", manifest)
    for record in records:
        print(f"{record['bot_name']:<18} {record['status']}")
    print(f"manifest: {manifest_path}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    manifest = read_json(args.home / "soul-rules.json")
    if not isinstance(manifest, dict):
        raise SystemExit("no soul-rules.json manifest; nothing to roll back")
    results = []
    for record in manifest.get("bots") or []:
        bot_id = record.get("bot_id")
        bot = next((bot for bot in discover_bots() if bot["id"] == bot_id), None)
        if bot is None or not bot["soul"].is_file():
            results.append({"bot_id": bot_id, "bot_name": record.get("bot_name"), "status": "missing"})
            continue
        text = bot["soul"].read_text(encoding="utf-8")
        cleaned = remove_block(text)
        if cleaned == text:
            results.append({"bot_id": bot_id, "bot_name": bot["name"], "status": "no-rule"})
            continue
        bot["soul"].write_text(cleaned, encoding="utf-8")
        results.append({"bot_id": bot_id, "bot_name": bot["name"], "status": "removed"})
    out = args.home / f"soul-rules-rollback-{stamp()}.json"
    write_private_json(out, {"version": 1, "rolled_back_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "results": results})
    for result in results:
        print(f"{result['bot_name']:<18} {result['status']}")
    print(f"rollback manifest: {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Add the memory-usage rule to bot SOUL.md files")
    parser.add_argument("command", choices=["plan", "apply", "rollback", "status"])
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME)
    parser.add_argument("--bot", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    return {
        "plan": cmd_plan,
        "apply": cmd_apply,
        "rollback": cmd_rollback,
        "status": cmd_status,
    }[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
