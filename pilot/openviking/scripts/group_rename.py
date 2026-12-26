#!/usr/bin/env python3
"""Rename shared memory groups by copying old group scopes to new group scopes.

Renames a group by name only: every file of an old group scope is copied to the
matching new group scope through the OpenViking API, and the copy is verified by
file name, byte size, and raw-content sha256.  Old scopes are never deleted, no
memory body and no token is ever printed.

Usage:
  python3 scripts/group_rename.py inventory
  python3 scripts/group_rename.py copy [--apply]
  python3 scripts/group_rename.py labels [--apply]
  python3 scripts/group_rename.py verify

Set OV_GROUP_RENAME_MAP='{"old-group":"new-group"}' before running.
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
GROUPS_DIR = f"{SCOPE_ROOT}/groups"
KEY_FILE = Path.home() / ".openviking-bot-memory/backend-api-key"
REPORT_DIR = Path(
    os.environ.get(
        "OV_GROUP_REPORTS_DIR",
        str(Path.home() / ".openviking-bot-memory" / "reports"),
    )
).expanduser()
REPORT = REPORT_DIR / "group-rename.json"

def load_rename() -> dict[str, str]:
    """Load old -> new group names from OV_GROUP_RENAME_MAP JSON.

    Membership never changes here: a bot keeps the same group, only the group's
    name and scope do. Example:
      export OV_GROUP_RENAME_MAP='{"old-group":"new-group"}'
    """
    raw = os.environ.get("OV_GROUP_RENAME_MAP", "").strip()
    if not raw:
        raise SystemExit("OV_GROUP_RENAME_MAP is required (JSON old -> new group names)")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"OV_GROUP_RENAME_MAP is not valid JSON: {exc}") from exc
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and k and v for k, v in value.items()
    ):
        raise SystemExit("OV_GROUP_RENAME_MAP must map old group names to new group names")
    return value
# Scope-internal dot files carry the directory summary; they are copied by a
# recursive fs copy but are not listed by fs/ls, so verify reads them directly.
SIDE_FILES = (".abstract.md", ".overview.md")


def api_key() -> str:
    return KEY_FILE.read_text(encoding="utf-8").strip()


def call(method: str, path: str, *, body: dict | None = None, query: dict | None = None,
         timeout: float = 60.0):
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
        result = call("GET", "/api/v1/fs/ls",
                      query={"uri": scope, "output": "original", "recursive": "true"})
    except SystemExit:
        if tolerant:
            return []
        raise
    return [
        {"uri": entry["uri"], "name": entry["name"], "size": entry.get("size")}
        for entry in result or []
        if not entry.get("isDir")
    ]


def read_raw(uri: str) -> str | None:
    try:
        result = call("GET", "/api/v1/content/read", query={"uri": uri, "raw": "true"})
    except SystemExit:
        return None
    if isinstance(result, str):
        return result
    for key in ("content", "text", "body"):
        if isinstance(result.get(key), str):
            return result[key]
    return None


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot(scope: str) -> dict[str, dict]:
    """name -> {size, sha256} for the listed files plus the scope side files."""
    out: dict[str, dict] = {}
    for f in list_files(scope, tolerant=True):
        raw = read_raw(f["uri"])
        out[f["name"]] = {
            "size": len(raw.encode("utf-8")) if raw is not None else f.get("size"),
            "sha256": digest(raw) if raw is not None else None,
        }
    for name in SIDE_FILES:
        raw = read_raw(f"{scope}/{name}")
        if raw is not None:
            out[name] = {"size": len(raw.encode("utf-8")), "sha256": digest(raw)}
    return out


def inventory() -> dict:
    rename = load_rename()
    report: dict = {"rename": dict(rename), "groups": {}, "totals": {}}
    src_total = tgt_total = 0
    for old, new in rename.items():
        src_scope = f"{GROUPS_DIR}/{old}"
        tgt_scope = f"{GROUPS_DIR}/{new}"
        src = snapshot(src_scope)
        tgt = snapshot(tgt_scope)
        src_total += len(src)
        tgt_total += len(tgt)
        report["groups"][old] = {
            "old_scope": src_scope,
            "new_group": new,
            "new_scope": tgt_scope,
            "source_files": len(src),
            "source_names": sorted(src),
            "target_files": len(tgt),
        }
    report["totals"] = {"source_files": src_total, "target_files": tgt_total}
    return report


def copy(apply: bool) -> dict:
    rename = load_rename()
    report: dict = {"rename": dict(rename), "groups": {}, "totals": {}}
    totals = {"copied": 0, "skipped_existing": 0, "failed": 0}
    for old, new in rename.items():
        src_scope = f"{GROUPS_DIR}/{old}"
        tgt_scope = f"{GROUPS_DIR}/{new}"
        entry: dict = {"old_scope": src_scope, "new_scope": tgt_scope}
        if list_files(tgt_scope, tolerant=True):
            # Never overwrite or merge into a scope that already holds memories.
            entry["status"] = "skipped_existing"
            entry["target_files"] = len(list_files(tgt_scope, tolerant=True))
            totals["skipped_existing"] += 1
            report["groups"][old] = entry
            continue
        if not apply:
            entry["status"] = "would_copy"
            report["groups"][old] = entry
            continue
        try:
            result = call("POST", "/api/v1/fs/cp", body={
                "from_uri": src_scope,
                "to_uri": tgt_scope,
                "recursive": True,
            })
        except SystemExit as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            totals["failed"] += 1
            report["groups"][old] = entry
            continue
        entry["status"] = "copied"
        entry["files_created"] = (result or {}).get("files_created")
        entry["vectors"] = (result or {}).get("vectors")
        totals["copied"] += 1
        report["groups"][old] = entry
    report["totals"] = totals
    report["applied"] = bool(apply)
    return report


def normalize_generated(text: str, old: str, new: str) -> str:
    """Compare helper for generated directory summaries.

    The only acceptable differences are the group name itself and the blank-line
    runs that the content API collapses on write; memory files are compared
    byte-for-byte and never go through this.
    """
    text = text.replace(old, new)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


def labels(apply: bool) -> dict:
    """Rewrite the copied L1 overview heading, which still names the old group.

    ``fs/cp`` brings ``.overview.md`` over verbatim, and its H1 is the directory
    name, so the copied file says the old group name until the directory summary
    is regenerated.  Only that one generated heading line changes here; memory
    files are never touched and no summary body is rewritten.
    """
    rename = load_rename()
    report: dict = {"rename": dict(rename), "groups": {}, "applied": bool(apply)}
    for old, new in rename.items():
        scope = f"{GROUPS_DIR}/{new}"
        uri = f"{scope}/.overview.md"
        raw = read_raw(uri)
        entry: dict = {"uri": uri, "source_of_truth": f"{GROUPS_DIR}/{old}/.overview.md"}
        if raw is None:
            entry["status"] = "absent"
            report["groups"][old] = entry
            continue
        line = f"# {old}"
        if not re.search(rf"^{re.escape(line)}\s*$", raw, re.MULTILINE):
            entry["status"] = "already_new"
            report["groups"][old] = entry
            continue
        updated = re.sub(rf"^{re.escape(line)}\s*$", f"# {new}", raw, count=1, flags=re.MULTILINE)
        entry["sha256_before"] = digest(raw)
        entry["sha256_after"] = digest(updated)
        entry["bytes_before"] = len(raw.encode("utf-8"))
        entry["bytes_after"] = len(updated.encode("utf-8"))
        if not apply:
            entry["status"] = "would_relabel"
            report["groups"][old] = entry
            continue
        try:
            call("POST", "/api/v1/content/write", body={
                "uri": uri,
                "content": updated,
                "mode": "replace",
                "wait": True,
                "processing_mode": "vectors_only",
                "tags": ["origin=group-rename", f"group={new}", f"renamed_from={old}"],
                "tag_mode": "replace",
            })
        except SystemExit as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            report["groups"][old] = entry
            continue
        entry["status"] = "relabelled"
        report["groups"][old] = entry
    return report


def verify() -> dict:
    rename = load_rename()
    report: dict = {"rename": dict(rename), "groups": {}, "ok": True}
    for old, new in rename.items():
        src = snapshot(f"{GROUPS_DIR}/{old}")
        tgt = snapshot(f"{GROUPS_DIR}/{new}")
        missing = sorted(set(src) - set(tgt))
        extra = sorted(set(tgt) - set(src))
        mismatched = []
        renamed = []
        for name in sorted(set(src) & set(tgt)):
            s, t = src[name], tgt[name]
            if s["sha256"] is None or t["sha256"] is None:
                mismatched.append({"name": name, "source": s, "target": t})
                continue
            if s["sha256"] == t["sha256"] and s["size"] == t["size"]:
                continue
            # A generated directory summary may differ only by the group name
            # that appears in it (URI / heading); that difference is the rename.
            if name in SIDE_FILES:
                s_raw = read_raw(f"{GROUPS_DIR}/{old}/{name}") or ""
                t_raw = read_raw(f"{GROUPS_DIR}/{new}/{name}") or ""
                if normalize_generated(s_raw, old, new) == normalize_generated(t_raw, old, new):
                    renamed.append({"name": name, "note": "differs only by group name/whitespace"})
                    continue
            mismatched.append({"name": name, "source": s, "target": t})
        ok = not (missing or extra or mismatched)
        report["ok"] = report["ok"] and ok
        report["groups"][old] = {
            "old_scope": f"{GROUPS_DIR}/{old}",
            "new_scope": f"{GROUPS_DIR}/{new}",
            "source_files": len(src),
            "target_files": len(tgt),
            "bytes_source": sum(v["size"] or 0 for v in src.values()),
            "bytes_target": sum(v["size"] or 0 for v in tgt.values()),
            "missing_in_target": missing,
            "extra_in_target": extra,
            "renamed_side_files": renamed,
            "content_mismatch": mismatched,
            "ok": ok,
        }
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["inventory", "copy", "labels", "verify"])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    if args.action == "inventory":
        data = inventory()
    elif args.action == "copy":
        data = copy(args.apply)
    elif args.action == "labels":
        data = labels(args.apply)
    else:
        data = verify()
    prev = json.loads(REPORT.read_text()) if REPORT.exists() else {}
    prev[args.action] = data
    REPORT.write_text(json.dumps(prev, indent=2), encoding="utf-8")
    print(json.dumps(data, indent=2))
    print(f"report={REPORT}")
    if args.action == "verify":
        return 0 if data["ok"] else 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
