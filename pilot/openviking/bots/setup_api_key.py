#!/usr/bin/env python3
"""Create or rotate the backend API key that the memory adapter uses.

The OpenViking server's ROOT key is intentionally not used for data APIs in
``api_key`` mode (OpenViking rejects ROOT on tenant data routes).  This script
uses the ROOT key only for admin calls, ensures an account user exists, and
writes that user's key to the adapter's 0600 key file.  It never prints the
key.

The existing data lives in the auto-created ``default`` account, so the default
target is ``default`` / ``bot-memory``.  Changing it would point the adapter at
an empty resources tree.

Usage:
    "$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" setup_api_key.py
    "$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" setup_api_key.py --check
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SERVICE_HOME = Path(os.environ.get("OPENVIKING_RUNTIME_HOME", str(Path.home() / "Library" / "Application Support" / "OpenVikingPilot"))).expanduser()
ROOT_KEY_FILE = SERVICE_HOME / "config" / "root-api-key"
ADAPTER_HOME = Path(os.environ.get("OV_BOT_MEMORY_HOME", "~/.openviking-bot-memory")).expanduser()
ADAPTER_KEY_FILE = ADAPTER_HOME / "backend-api-key"
BASE_URL = "http://127.0.0.1:19345"
ACCOUNT = "default"
USER = "bot-memory"


def read_key(path: Path) -> str:
    if not path.is_file():
        raise SystemExit(f"missing key file: {path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise SystemExit(f"key file must be mode 0600/0400: {path} ({oct(mode)})")
    value = path.read_text(encoding="utf-8").strip()
    if len(value) < 16 or any(ch.isspace() for ch in value):
        raise SystemExit(f"invalid key content in {path}")
    return value


def call(method: str, path: str, key: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-API-Key": key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:400]


def status(path: str, key: str | None) -> int | None:
    headers = {"Accept": "application/json"}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(BASE_URL + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


def ensure_user(root_key: str) -> str:
    status_code, data = call("GET", "/api/v1/admin/accounts", root_key)
    if status_code != 200:
        raise SystemExit(f"root admin call failed: HTTP {status_code}")
    accounts = data.get("result") or []
    if not any(item.get("account_id") == ACCOUNT for item in accounts):
        status_code, data = call(
            "POST", "/api/v1/admin/accounts", root_key, {"account_id": ACCOUNT, "admin_user_id": USER}
        )
        if status_code != 200 or not data.get("result", {}).get("user_key"):
            raise SystemExit(f"account creation failed: HTTP {status_code}")
        return data["result"]["user_key"]
    status_code, data = call("GET", f"/api/v1/admin/accounts/{ACCOUNT}/users", root_key)
    if status_code != 200:
        raise SystemExit(f"user list failed: HTTP {status_code}")
    users = data.get("result") or []
    if not any(item.get("user_id") == USER for item in users):
        status_code, data = call(
            "POST",
            f"/api/v1/admin/accounts/{ACCOUNT}/users",
            root_key,
            {"user_id": USER, "role": "admin"},
        )
    else:
        status_code, data = call(
            "POST", f"/api/v1/admin/accounts/{ACCOUNT}/users/{USER}/key", root_key, {}
        )
    if status_code != 200 or not data.get("result", {}).get("user_key"):
        raise SystemExit(f"user key operation failed: HTTP {status_code}")
    return data["result"]["user_key"]


def write_key(path: Path, key: str, backup_root: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = backup_root / f"{stamp}-backend-api-key"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(path.read_bytes())
        backup.chmod(0o600)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    tmp.write_text(key + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def restart_adapter() -> None:
    import subprocess

    label = "local.openviking.bot-memory"
    uid = os.getuid()
    proc = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
            check=False,
            capture_output=True,
            text=True,
        )
        print("adapter: launchd job restarted")
    else:
        print("adapter: not launchd-managed; run bots/run.sh to load the new key")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision the adapter's OpenViking API key")
    parser.add_argument("--root-key-file", type=Path, default=ROOT_KEY_FILE)
    parser.add_argument("--key-file", type=Path, default=ADAPTER_KEY_FILE)
    parser.add_argument("--check", action="store_true", help="only validate the current key")
    args = parser.parse_args(argv)

    if args.check:
        key = read_key(args.key_file)
        print("adapter key: present, mode 0600/0400")
        print("pilot-synthetic stat:", status("/api/v1/fs/stat?uri=" + urllib.parse.quote("viking://resources/pilot-synthetic", safe=""), key))
        print("no-key stat:", status("/api/v1/fs/stat?uri=" + urllib.parse.quote("viking://resources", safe=""), None))
        return 0

    root_key = read_key(args.root_key_file)
    user_key = ensure_user(root_key)
    write_key(args.key_file, user_key, ADAPTER_HOME / "backups")
    restart_adapter()
    print(f"adapter key: written to {args.key_file} (mode 0600, value not printed)")
    for uri in ("viking://resources", "viking://resources/pilot-synthetic", "viking://resources/orca-bot-memory"):
        print(uri, status("/api/v1/fs/stat?uri=" + urllib.parse.quote(uri, safe=""), user_key))
    print("no-key check:", status("/api/v1/fs/stat?uri=" + urllib.parse.quote("viking://resources", safe=""), None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
