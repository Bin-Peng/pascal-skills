#!/usr/bin/env python3
"""Share one OpenViking memory scope across a group of bots (merge, dedupe, report).

Reads the per-bot legacy scopes (viking://resources/orca-bot-memory/<bot-id>),
copies every memory file into a shared group scope, and reports counts only.
Never prints memory bodies or credentials.

Usage:
  python3 scripts/group_memory_migrate.py inventory
  python3 scripts/group_memory_migrate.py migrate [--apply]
  python3 scripts/group_memory_migrate.py verify
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

BASE = "http://127.0.0.1:19345"
SCOPE_ROOT = "viking://resources/orca-bot-memory"
KEY_FILE = Path.home() / ".openviking-bot-memory/backend-api-key"

CONFIG = Path(
    os.environ.get(
        "OV_BOT_MEMORY_CONFIG",
        str(Path.home() / ".openviking-bot-memory" / "config.json"),
    )
).expanduser()


def load_groups() -> dict[str, list[str]]:
    """Read the current group membership from the runtime adapter config."""
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    groups: dict[str, list[str]] = {}
    for principal in data.get("principals") or []:
        if not isinstance(principal, dict):
            continue
        group = principal.get("group")
        bot_id = principal.get("bot_id")
        if isinstance(group, str) and group and isinstance(bot_id, str) and bot_id:
            groups.setdefault(group, []).append(bot_id)
    if not groups:
        raise SystemExit(f"no grouped principals in {CONFIG}")
    return dict(sorted(groups.items()))
REPORT_DIR = Path(
    os.environ.get(
        "OV_GROUP_REPORTS_DIR",
        str(Path.home() / ".openviking-bot-memory" / "reports"),
    )
).expanduser()
MANIFEST = REPORT_DIR / "group-memory-migration.json"

# The adapter stamps each file with a bot-specific comment line; ignore it when
# deciding whether two memories are the same fact.
STAMP_RE = re.compile(r"<!--\s*orca-bot-memory\b.*?-->", re.S)


def api_key() -> str:
    return KEY_FILE.read_text(encoding="utf-8").strip()


def call(method: str, path: str, *, body: dict | None = None, query: dict | None = None,
         timeout: float = 20.0):
    url = BASE + path
    if query:
        url += "?" + urlparse.urlencode(query)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urlrequest.Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-API-Key": api_key(),
        },
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        raise SystemExit(f"HTTP {exc.code} for {method} {path}") from exc
    if isinstance(payload, dict) and payload.get("status") not in (None, "ok"):
        raise SystemExit(f"api error for {method} {path}: {payload.get('error')}")
    return payload.get("result", payload) if isinstance(payload, dict) else payload


def list_files(scope: str, *, tolerant: bool = False) -> list[dict]:
    try:
        result = call("GET", "/api/v1/fs/ls", query={"uri": scope, "output": "original"})
    except SystemExit:
        if tolerant:
            return []
        raise
    out = []
    for entry in result or []:
        if entry.get("isDir"):
            out.extend(list_files(entry["uri"]))
        else:
            out.append({"uri": entry["uri"], "name": entry["name"], "size": entry.get("size")})
    return out


def read_raw(uri: str) -> str:
    result = call("GET", "/api/v1/content/read", query={"uri": uri, "raw": "true"})
    if isinstance(result, str):
        return result
    for key in ("content", "text", "body"):
        if isinstance(result.get(key), str):
            return result[key]
    raise SystemExit(f"unexpected read result for {uri}")


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def body_hash(text: str) -> str:
    return content_hash(STAMP_RE.sub("", text).strip())


def inventory() -> dict:
    report = {"groups": {}, "legacy_total": 0}
    for group, bots in load_groups().items():
        entries = []
        for bot_id in bots:
            for f in list_files(f"{SCOPE_ROOT}/{bot_id}"):
                raw = read_raw(f["uri"])
                entries.append(
                    {
                        "source": f["uri"],
                        "bot_id": bot_id,
                        "name": f["name"],
                        "size": len(raw.encode("utf-8")),
                        "content_sha256": content_hash(raw),
                        "body_sha256": body_hash(raw),
                    }
                )
        report["groups"][group] = {"bots": bots, "files": entries,
                                   "target": f"{SCOPE_ROOT}/groups/{group}"}
        report["legacy_total"] += len(entries)
    return report


def migrate(apply: bool) -> dict:
    report = inventory()
    stats = {"groups": {}, "totals": {}}
    grand = {"copied": 0, "deduped": 0, "conflict": 0, "failed": 0, "skipped_existing": 0}
    for group, data in report["groups"].items():
        target = data["target"]
        existing = {f["uri"]: f for f in list_files(target, tolerant=True)}
        seen_bodies: dict[str, str] = {}
        seen_names: dict[str, str] = {}
        for f in existing.values():
            seen_names[f["name"]] = f["uri"]
        gstats = {"target": target, "copied": [], "deduped": [], "conflict": [],
                  "failed": [], "skipped_existing": []}
        for entry in data["files"]:
            raw = read_raw(entry["source"])
            bh = entry["body_sha256"]
            name = entry["name"]
            dest = f"{target}/{name}"
            if bh in seen_bodies:
                gstats["deduped"].append(
                    {"source": entry["source"], "kept": seen_bodies[bh], "reason": "same body"}
                )
                continue
            if name in seen_names and seen_names[name] != dest:
                gstats["conflict"].append(
                    {"source": entry["source"], "reason": "name collision with different body"}
                )
                continue
            seen_bodies[bh] = dest
            if dest in existing:
                same = content_hash(read_raw(dest)) == entry["content_sha256"]
                if same:
                    gstats["skipped_existing"].append({"source": entry["source"], "dest": dest})
                    continue
                gstats["conflict"].append(
                    {"source": entry["source"], "dest": dest, "reason": "target differs"}
                )
                continue
            if apply:
                try:
                    call("POST", "/api/v1/content/write", body={
                        "uri": dest,
                        "content": raw,
                        "mode": "replace",
                        "wait": False,
                        "processing_mode": "vectors_only",
                        "tags": ["origin=group-migration", f"group={group}",
                                 f"migrated_from={entry['bot_id']}"],
                        "tag_mode": "replace",
                    })
                except SystemExit as exc:
                    gstats["failed"].append({"source": entry["source"], "error": str(exc)})
                    continue
                existing[dest] = {"uri": dest, "name": name}
                seen_names[name] = dest
            gstats["copied"].append({"source": entry["source"], "dest": dest})
        stats["groups"][group] = gstats
        for k in ("copied", "deduped", "conflict", "failed", "skipped_existing"):
            grand[k] += len(gstats[k])
    stats["totals"] = grand
    stats["applied"] = bool(apply)
    stats["legacy_total"] = report["legacy_total"]
    return stats


def verify() -> dict:
    out = {}
    for group in load_groups():
        target = f"{SCOPE_ROOT}/groups/{group}"
        out[group] = {"target": target, "files": [f["uri"] for f in list_files(target)]}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["inventory", "migrate", "verify"])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if args.action == "inventory":
        data = inventory()
        summary = {
            g: {"target": d["target"], "files": len(d["files"]),
                "bots": len(d["bots"])}
            for g, d in data["groups"].items()
        }
        print(json.dumps({"legacy_total": data["legacy_total"], "groups": summary}, indent=2))
        return 0
    if args.action == "migrate":
        data = migrate(args.apply)
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(json.dumps(data["totals"], indent=2))
        print("groups:", json.dumps({g: {k: len(v) for k, v in d.items() if isinstance(v, list)}
                                     for g, d in data["groups"].items()}, indent=2))
        print(f"applied={data['applied']} manifest={MANIFEST}")
        return 0
    print(json.dumps(verify(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
