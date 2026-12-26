#!/usr/bin/env python3
"""Provision and roll back the per-bot OpenViking memory adapter registration.

This script never talks to OpenViking.  It builds the adapter's token -> bot ->
scope map, backs up each bot's current ``.orca/bot-tools.json``, and registers
one MCP server named ``bot-memory`` per Orca bot through the supported CLI
(``orca bot tools add``).  Raw tokens live only in a mode-0600 file under
``~/.openviking-bot-memory/`` and in Orca's own per-bot tool config; they are
never printed or written to the repository.

Usage
-----
    python3 provision.py plan       # show what would change (default dry run)
    python3 provision.py apply      # write config/tokens, back up, register
    python3 provision.py rollback   # remove bot-memory and restore backups
    python3 provision.py status     # show registration + adapter health

Run ``apply`` only while the adapter is listening; otherwise ``orca bot tools
add`` may still store the URL but cannot validate the tool list.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
SCOPE_ROOT = "viking://resources/orca-bot-memory"
TOOL_NAME = "bot-memory"
TOKEN_RE = re.compile(r"/mcp/([A-Za-z0-9_-]{43,64})/?$")
DEFAULT_HOME = Path(os.environ.get("OV_BOT_MEMORY_HOME", "~/.openviking-bot-memory")).expanduser()
DEFAULT_CONFIG = DEFAULT_HOME / "config.json"
DEFAULT_TOKENS = DEFAULT_HOME / "tokens.json"
DEFAULT_MANIFEST = DEFAULT_HOME / "manifest.json"
ORCA_BOTS = Path(os.environ.get("ORCA_BOTS_DIR", "~/.orca/bots")).expanduser()


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def bot_scope(bot_id: str) -> str:
    return f"{SCOPE_ROOT}/{bot_id}"


def ensure_home(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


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
    if not ORCA_BOTS.is_dir():
        raise SystemExit(f"Orca bots directory not found: {ORCA_BOTS}")
    for bot_json in sorted(ORCA_BOTS.glob("*/bot.json")):
        data = read_json(bot_json)
        if not isinstance(data, dict):
            continue
        bot_id = str(data.get("id") or "").strip()
        name = str(data.get("name") or "").strip()
        if not bot_id or not name:
            continue
        bots.append(
            {
                "id": bot_id,
                "name": name,
                "agent": data.get("agent") or "unknown",
                "folder": bot_json.parent,
                "tools_file": bot_json.parent / ".orca" / "bot-tools.json",
            }
        )
    return bots


def sanitize(text: str, tokens: list[str]) -> str:
    cleaned = str(text)
    for token in tokens:
        if token:
            cleaned = cleaned.replace(token, "<redacted>")
    return cleaned


def existing_tool(tools_file: Path) -> dict[str, Any] | None:
    data = read_json(tools_file)
    if not isinstance(data, dict):
        return None
    for server in data.get("servers") or []:
        if isinstance(server, dict) and server.get("name") == TOOL_NAME:
            return server
    return None


def token_from_url(url: str) -> str | None:
    match = TOKEN_RE.search(url)
    return match.group(1) if match else None


def run_orca(args: list[str]) -> tuple[int, dict[str, Any] | None, str]:
    try:
        proc = subprocess.run(
            ["orca", *args, "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        return 127, None, "orca CLI not found"
    except subprocess.TimeoutExpired:
        return 124, None, "orca CLI timed out"
    raw = proc.stdout.strip()
    payload = None
    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
    return proc.returncode, payload, (proc.stderr or raw).strip()


def bot_tools(bot_name: str) -> tuple[int, dict[str, Any] | None, str]:
    return run_orca(["bot", "tools", "--bot", bot_name])


def load_tokens(path: Path) -> dict[str, str]:
    data = read_json(path)
    if not isinstance(data, dict):
        return {}
    tokens: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, str) and TOKEN_RE.search(f"/mcp/{value}"):
            tokens[key] = value
    return tokens


def load_existing_principals(config_path: Path) -> dict[str, dict[str, Any]]:
    data = read_json(config_path)
    if not isinstance(data, dict):
        return {}
    principals = {}
    for item in data.get("principals") or []:
        if isinstance(item, dict) and item.get("bot_id"):
            principals[str(item["bot_id"])] = item
    return principals


def adapter_health(config_path: Path) -> dict[str, Any]:
    data = read_json(config_path)
    if not isinstance(data, dict):
        return {"status": "no-config"}
    listen = data.get("listen") or {}
    host = listen.get("host") or "127.0.0.1"
    port = listen.get("port") or 19347
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"status": "down", "detail": type(exc).__name__}


def adapter_port(config_path: Path) -> int:
    data = read_json(config_path)
    if isinstance(data, dict):
        listen = data.get("listen") or {}
        try:
            return int(listen.get("port") or 19347)
        except (TypeError, ValueError):
            pass
    return 19347


def build_plan(bots: list[dict[str, Any]], config_path: Path, tokens_path: Path) -> list[dict[str, Any]]:
    existing_principals = load_existing_principals(config_path)
    tokens = load_tokens(tokens_path)
    port = adapter_port(config_path)
    plan = []
    for bot in bots:
        bot_id = bot["id"]
        server = existing_tool(bot["tools_file"])
        discovered = token_from_url(str(server.get("url") or "")) if server else None
        configured = existing_principals.get(bot_id) or {}
        token = None
        source = None
        if discovered and configured.get("token_sha256") == sha256_hex(discovered):
            token, source = discovered, "already-registered"
        elif tokens.get(bot_id) and configured.get("token_sha256") == sha256_hex(tokens[bot_id]):
            token, source = tokens[bot_id], "tokens-file"
        elif discovered:
            token, source = discovered, "discovered-in-bot-tools"
        else:
            token, source = secrets.token_urlsafe(32), "new"
        plan.append(
            {
                "bot": bot,
                "scope": bot_scope(bot_id),
                "token": token,
                "token_source": source,
                "token_sha256": sha256_hex(token),
                "existing_server": server,
                "existing_url": str(server.get("url") or "") if server else None,
                "desired_url": f"http://127.0.0.1:{port}/mcp/{token}",
                "action": (
                    "unchanged"
                    if server and str(server.get("url") or "") == f"http://127.0.0.1:{port}/mcp/{token}"
                    else ("replace" if server else "add")
                ),
            }
        )
    return plan


def print_plan(plan: list[dict[str, Any]]) -> None:
    print(f"{'bot':<18} {'agent':<8} {'action':<10} scope")
    for item in plan:
        bot = item["bot"]
        print(f"{bot['name']:<18} {bot['agent']:<8} {item['action']:<10} {item['scope']}")


def cmd_plan(args: argparse.Namespace) -> int:
    bots = discover_bots()
    plan = build_plan(bots, args.config, args.tokens)
    print_plan(plan)
    print(f"\nconfig: {args.config}")
    print(f"tokens: {args.tokens}")
    print(f"adapter: {adapter_health(args.config)}")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    ensure_home(args.home)
    bots = discover_bots()
    if args.bot:
        wanted = {name.strip() for name in args.bot.split(",") if name.strip()}
        bots = [bot for bot in bots if bot["name"] in wanted or bot["id"] in wanted]
        missing = wanted - {bot["name"] for bot in bots} - {bot["id"] for bot in bots}
        if missing:
            raise SystemExit(f"unknown bot(s): {', '.join(sorted(missing))}")
    plan = build_plan(bots, args.config, args.tokens)
    if not plan:
        raise SystemExit("no bots selected")
    if args.dry_run:
        print_plan(plan)
        print(f"\nconfig: {args.config}")
        print(f"tokens: {args.tokens}")
        print(f"adapter: {adapter_health(args.config)}")
        return 0

    stamp = utc_stamp()
    backup_root = args.home / "backups" / stamp
    manifest_path = args.home / f"manifest-{stamp}.json"
    tokens: dict[str, str] = {}
    principals: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    # Back up each bot's old tool file and build the adapter map before any
    # registration. That lets the adapter be started (or restarted) while the
    # CLI writes the per-bot tool entries.
    for item in plan:
        bot = item["bot"]
        bot_id = bot["id"]
        name = bot["name"]
        tokens[bot_id] = item["token"]
        principals.append(
            {
                "bot_id": bot_id,
                "name": name,
                "scope": item["scope"],
                "token_sha256": item["token_sha256"],
            }
        )
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", name) or "bot"
        backup_file = backup_root / f"{safe_name}-{bot_id[:8]}" / "bot-tools.json"
        had_file = bot["tools_file"].is_file()
        backup_sha = None
        if had_file:
            backup_file.parent.mkdir(parents=True, exist_ok=True)
            backup_file.write_bytes(bot["tools_file"].read_bytes())
            backup_file.chmod(0o600)
            backup_sha = hashlib.sha256(backup_file.read_bytes()).hexdigest()
        records.append(
            {
                "bot_id": bot_id,
                "bot_name": name,
                "agent": bot["agent"],
                "scope": item["scope"],
                "action": item["action"],
                "had_tools_file": had_file,
                "backup_file": str(backup_file) if had_file else None,
                "backup_sha256": backup_sha,
                "registered": False,
                "error": None,
            }
        )

    config = {
        "version": 1,
        "listen": {"host": "127.0.0.1", "port": 19347},
        "openviking": {
            "base_url": "http://127.0.0.1:19345",
            "timeout_seconds": 8,
            "api_key_file": str(args.home / "backend-api-key"),
        },
        "defaults": {
            "limit": 6,
            "max_content_chars": 8000,
            "max_read_chars": 20000,
            "proposal_ttl_seconds": 600,
        },
        "principals": principals,
    }
    write_private_json(args.config, config)
    write_private_json(args.tokens, tokens)

    health = adapter_health(args.config)
    if health.get("status") != "ok":
        print(
            f"WARNING: adapter health is {health}; start it with "
            f"{Path(__file__).with_name('run.sh')} before opening a bot chat",
            file=sys.stderr,
        )

    for item, record in zip(plan, records):
        name = record["bot_name"]
        if item["action"] == "unchanged":
            record["registered"] = True
            record["note"] = "same URL already registered"
            continue
        if item["existing_server"] is not None:
            rc, payload, err = run_orca(["bot", "tools", "rm", TOOL_NAME, "--bot", name])
            if rc != 0:
                record["error"] = sanitize(f"rm failed rc={rc}: {err}", [item["token"]])
                continue
        rc, payload, err = run_orca(
            ["bot", "tools", "add", item["desired_url"], "--name", TOOL_NAME, "--bot", name]
        )
        if rc == 0:
            record["registered"] = True
            record["register_result"] = payload.get("result") if isinstance(payload, dict) else None
        else:
            record["error"] = sanitize(f"add failed rc={rc}: {err}", [item["token"]])

    manifest = {
        "version": 1,
        "adapter_version": VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "adapter_config": str(args.config),
        "tokens_file": str(args.tokens),
        "backup_root": str(backup_root),
        "health_before": health,
        "bots": records,
    }
    write_private_json(manifest_path, manifest)
    write_private_json(args.home / "manifest.json", manifest)

    failed = [record for record in records if not record["registered"]]
    print(f"registered {len(records) - len(failed)}/{len(records)} bot tool(s)")
    for record in failed:
        print(f"FAILED {record['bot_name']}: {record['error']}", file=sys.stderr)
    print(f"config:  {args.config}")
    print(f"tokens:  {args.tokens} (mode 0600, not printed)")
    print(f"backups: {backup_root}")
    print(f"manifest:{manifest_path}")
    if args.evidence:
        evidence = {
            "version": manifest["version"],
            "adapter_version": VERSION,
            "created_at": manifest["created_at"],
            "health_before": health,
            "bots": [
                {
                    key: value
                    for key, value in record.items()
                    if key not in {"backup_file", "backup_sha256"}
                }
                for record in records
            ],
        }
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"evidence:{args.evidence} (redacted)")
    return 0 if not failed else 1


def _current_servers(tools_file: Path) -> list[dict[str, Any]] | None:
    data = read_json(tools_file)
    if data is None:
        return None
    if isinstance(data, dict):
        servers = data.get("servers")
        if isinstance(servers, list):
            return [server for server in servers if isinstance(server, dict)]
    return None


def cmd_rollback(args: argparse.Namespace) -> int:
    manifest_path = args.manifest or (args.home / "manifest.json")
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise SystemExit(f"manifest not found: {manifest_path}")
    records = manifest.get("bots") or []
    results = []
    for record in records:
        name = record.get("bot_name")
        bot_id = record.get("bot_id")
        tools_file = ORCA_BOTS / name / ".orca" / "bot-tools.json"
        # The bot folder name is not always the display name; resolve by id.
        for bot in discover_bots():
            if bot["id"] == bot_id:
                tools_file = bot["tools_file"]
                break
        rc, payload, err = run_orca(["bot", "tools", "rm", TOOL_NAME, "--bot", name])
        result: dict[str, Any] = {
            "bot_id": bot_id,
            "bot_name": name,
            "removed": rc == 0,
            "rm_error": None if rc == 0 else err[:400],
        }
        backup_file = Path(record["backup_file"]) if record.get("backup_file") else None
        current = _current_servers(tools_file)
        if backup_file and backup_file.is_file():
            backup = _current_servers(backup_file)
            if current is None or not current:
                tools_file.parent.mkdir(parents=True, exist_ok=True)
                tools_file.write_bytes(backup_file.read_bytes())
                tools_file.chmod(0o600)
                result["restored_backup"] = True
            elif current == backup:
                result["restored_backup"] = True
                result["note"] = "current file already matches backup"
            else:
                result["restored_backup"] = False
                result["note"] = "other tools exist; backup kept for manual merge"
                result["backup_file"] = str(backup_file)
        else:
            if current is not None and not current and tools_file.is_file():
                tools_file.unlink()
                result["removed_empty_tools_file"] = True
            result["restored_backup"] = None
        results.append(result)
    rollback_manifest = {
        "version": 1,
        "rolled_back_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_manifest": str(manifest_path),
        "results": results,
    }
    out = args.home / f"rollback-{utc_stamp()}.json"
    write_private_json(out, rollback_manifest)
    print(f"rollback manifest: {out}")
    for result in results:
        status = "removed" if result["removed"] else "not-present"
        print(f"{result['bot_name']:<18} {status:<12} restored={result.get('restored_backup')}")
    return 0 if all(result["removed"] for result in results) else 1


def _mcp_initialize_status(url: str, timeout: float = 5.0) -> int | None:
    """POST a minimal MCP initialize and return the HTTP status (never the URL)."""
    import urllib.error
    import urllib.request

    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "provision-check", "version": VERSION},
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


def _restart_adapter(home: Path, config: Path) -> None:
    import subprocess
    import time

    label = "local.openviking.bot-memory"
    uid = os.getuid()
    launchd = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"],
        check=False,
        capture_output=True,
        text=True,
    )
    env = dict(os.environ)
    env["OV_BOT_MEMORY_HOME"] = str(home)
    env["OV_BOT_MEMORY_CONFIG"] = str(config)
    if launchd.returncode == 0:
        subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
            check=False,
            capture_output=True,
            text=True,
        )
    else:
        root = Path(__file__).resolve().parent
        subprocess.run([str(root / "stop.sh")], env=env, check=False, capture_output=True, text=True)
        proc = subprocess.run([str(root / "run.sh")], env=env, check=False, capture_output=True, text=True)
        if proc.returncode != 0:
            raise SystemExit(f"adapter restart failed: {sanitize(proc.stderr or proc.stdout, [])[:500]}")
    for _ in range(40):
        if adapter_health(config).get("status") == "ok":
            return
        time.sleep(0.25)
    raise SystemExit("adapter did not become healthy after restart")


def cmd_rotate(args: argparse.Namespace) -> int:
    """Rotate one bot's capability token, then prove the old URL is dead."""
    if not args.bot:
        raise SystemExit("rotate needs --bot <name-or-id>")
    bots = discover_bots()
    wanted = args.bot.strip()
    matches = [bot for bot in bots if bot["name"] == wanted or bot["id"] == wanted]
    if len(matches) != 1:
        raise SystemExit(f"expected exactly one bot for {wanted!r}, found {len(matches)}")
    bot = matches[0]
    bot_id = bot["id"]
    name = bot["name"]
    ensure_home(args.home)
    config = read_json(args.config)
    tokens = load_tokens(args.tokens)
    if not isinstance(config, dict):
        raise SystemExit(f"adapter config not found: {args.config}")
    principals = config.get("principals") or []
    target = next((item for item in principals if item.get("bot_id") == bot_id), None)
    if target is None:
        raise SystemExit(f"bot {name} is not in the adapter config; run apply first")
    server = existing_tool(bot["tools_file"])
    old_url = str(server.get("url") or "") if server else None
    old_status = _mcp_initialize_status(old_url) if old_url else None
    new_token = secrets.token_urlsafe(32)
    target["token_sha256"] = sha256_hex(new_token)
    tokens[bot_id] = new_token
    write_private_json(args.config, config)
    write_private_json(args.tokens, tokens)
    _restart_adapter(args.home, args.config)
    port = adapter_port(args.config)
    new_url = f"http://127.0.0.1:{port}/mcp/{new_token}"
    # Remove the old registration before adding the new URL, so the bot can
    # never hold two live capabilities.
    run_orca(["bot", "tools", "rm", TOOL_NAME, "--bot", name])
    rc, payload, err = run_orca(
        ["bot", "tools", "add", new_url, "--name", TOOL_NAME, "--bot", name]
    )
    if rc != 0:
        raise SystemExit(f"registration of the new token failed: {sanitize(err, [new_token])[:500]}")
    old_after = _mcp_initialize_status(old_url) if old_url else None
    new_after = _mcp_initialize_status(new_url)
    record = {
        "version": 1,
        "rotated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bot_id": bot_id,
        "bot_name": name,
        "old_url_status_before": old_status,
        "old_url_status_after": old_after,
        "new_url_status": new_after,
        "old_token_hash": sha256_hex(token_from_url(old_url)) if old_url and token_from_url(old_url) else None,
        "new_token_hash": sha256_hex(new_token),
    }
    rotations_path = args.home / "rotations.json"
    rotations = read_json(rotations_path)
    if not isinstance(rotations, list):
        rotations = []
    rotations.append(record)
    write_private_json(rotations_path, rotations)
    print(f"rotated {name}: old_url_now={old_after} new_url={new_after} registered={rc == 0}")
    print("old and new URLs were not printed; token hashes only in rotations.json")
    return 0 if old_after == 401 and new_after == 200 else 1


def cmd_status(args: argparse.Namespace) -> int:
    bots = discover_bots()
    config = read_json(args.config) or {}
    registered = {item.get("bot_id") for item in config.get("principals") or []}
    print(f"adapter: {adapter_health(args.config)}")
    print(f"{'bot':<18} {'agent':<8} {'tool':<12} {'scope'}")
    for bot in bots:
        server = existing_tool(bot["tools_file"])
        tool = "bot-memory" if server else "-"
        marker = "configured" if bot["id"] in registered else "unmapped"
        print(f"{bot['name']:<18} {bot['agent']:<8} {tool:<12} {bot_scope(bot['id'])} ({marker})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision per-bot OpenViking memory tools")
    parser.add_argument("command", choices=["plan", "apply", "rollback", "status", "rotate"])
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--tokens", type=Path, default=DEFAULT_TOKENS)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--bot", default=None, help="comma-separated bot names or ids")
    parser.add_argument("--dry-run", action="store_true", help="with apply: show the plan only")
    parser.add_argument("--evidence", type=Path, default=None, help="write a redacted evidence JSON")
    args = parser.parse_args(argv)
    if args.config == DEFAULT_CONFIG:
        args.config = args.home / "config.json"
    if args.tokens == DEFAULT_TOKENS:
        args.tokens = args.home / "tokens.json"
    return {
        "plan": cmd_plan,
        "apply": cmd_apply,
        "rollback": cmd_rollback,
        "status": cmd_status,
        "rotate": cmd_rotate,
    }[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
