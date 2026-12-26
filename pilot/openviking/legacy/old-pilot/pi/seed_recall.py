#!/usr/bin/env python3
"""Seed the fixed synthetic scope used by the Pi active-recall test.

Ingests project facts v1 + a distractor, applies the v2 correction through the
normal async content-write path, and verifies that the canonical file, the
vector retrieval, and the semantic overview all use the corrected value.

The scope is fixed (default run id ``pi-recall``) so the Pi project rule can
point at it. Run with ``--cleanup`` to remove it. Off by default.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PILOT = HERE.parent
sys.path.insert(0, str(PILOT))

import ov_pilot as ov  # noqa: E402

FACT_FILE = "project-facts.md"
V1_NEEDLE = "41 minutes"
V2_NEEDLE = "23 minutes"
V2_ONLY_NAME = "Tomas"
FIXTURES = PILOT / "fixtures"


def sidecars(client: ov.PilotClient, root: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in client.list_tree(root, level_limit=4):
        uri = str(entry.get("uri") or "") if isinstance(entry, dict) else ""
        if uri.endswith((".abstract.md", ".overview.md")):
            try:
                found[uri] = client.read(uri)
            except (ov.PilotUnavailable, ov.PilotError):
                pass
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the Pi recall test scope")
    parser.add_argument("--run-id", default=os.environ.get("OV_PILOT_PI_RUN_ID", "pi-recall"))
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--deadline", type=float, default=300)
    args = parser.parse_args(argv)

    if not ov._env_flag("OV_PILOT_ENABLED"):  # noqa: SLF001
        print("OpenViking pilot is off by default. Set OV_PILOT_ENABLED=1.", file=sys.stderr)
        return 3
    client = ov.PilotClient(enabled=True, run_id=args.run_id)
    if args.cleanup:
        try:
            result = client.purge_run_root(timeout=45)
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            print(getattr(exc, "detail", str(exc)), file=sys.stderr)
            return 2
        print(json.dumps({"status": "cleaned", "scope": client.run_root, "result": result}, ensure_ascii=False, indent=2))
        return 0

    health = client.health()
    if not health.get("ok"):
        print(json.dumps({"status": "unavailable", "health": health}, ensure_ascii=False, indent=2))
        return 2

    # Clean baseline: the fixed scope is ours and synthetic only.
    if client.stat(client.run_root) is not None:
        client.purge_run_root(timeout=45)

    summary: dict = {
        "scope": client.run_root,
        "run_id": client.run_id,
        "service": health,
        "tasks": [],
        "checks": {},
    }
    try:
        for name in (FACT_FILE, "noise.md"):
            target = f"{client.run_root}/{name}"
            temp_id = client.upload(FIXTURES / name)
            added = client.add_resource(
                temp_id,
                target,
                tags=["pilot=synthetic", f"run={client.run_id}"],
                timeout=30,
            )
            task_id = added.get("task_id")
            task = client.wait_task(task_id, timeout=args.deadline) if task_id else {}
            summary["tasks"].append(
                {
                    "fixture": name,
                    "task_id": task_id,
                    "status": task.get("status"),
                    "processing_seconds": task.get("processing_seconds"),
                }
            )
            if str(task.get("status", "")).lower() != "completed":
                raise RuntimeError(f"ingest task did not complete for {name}: {task.get('status')}")
        facts_uri = f"{client.run_root}/{FACT_FILE}/{FACT_FILE}"
        v2 = ov.assert_synthetic(FIXTURES / "project-facts.corrected.md", fixture_root=FIXTURES)
        written = client.write_text(facts_uri, v2, defer_processing=False, timeout=30)
        write_task_id = written.get("task_id")
        write_task = client.wait_task(write_task_id, timeout=min(args.deadline, 240)) if write_task_id else {}
        summary["correction_task"] = {
            "task_id": write_task_id,
            "status": write_task.get("status"),
            "processing_seconds": write_task.get("processing_seconds"),
            "queue_status": (write_task.get("result") or {}).get("queue_status")
            if isinstance(write_task.get("result"), dict)
            else None,
        }
        if str(write_task.get("status", "")).lower() != "completed":
            raise RuntimeError(f"content_write task did not complete: {write_task.get('status')}")

        deadline = time.monotonic() + 120
        canonical = ""
        overviews: dict[str, str] = {}
        while time.monotonic() < deadline:
            canonical = client.read(facts_uri)
            overviews = sidecars(client, f"{client.run_root}/{FACT_FILE}")
            stale = [uri for uri, text in overviews.items() if V1_NEEDLE in text]
            fresh = any(uri.endswith("/.overview.md") and V2_NEEDLE in text for uri, text in overviews.items())
            if canonical.strip() == v2.strip() and not stale and fresh:
                break
            time.sleep(2)

        hits = client.find_hits("Nimbus relay window duration", target_uri=client.run_root, limit=8)
        canonical_hit = next((h for h in hits if str(h.get("uri", "")).endswith("/" + FACT_FILE)), None)
        v2_hits = client.find_hits("synthetic maintainer name", target_uri=client.run_root, limit=5)
        v2_retrieved = any(
            str(h.get("uri", "")).endswith("/" + FACT_FILE) and V2_ONLY_NAME in client.read(str(h.get("uri")))
            for h in v2_hits
        )
        summary["checks"] = {
            "canonical_is_v2": canonical.strip() == v2.strip(),
            "canonical_has_v2": V2_NEEDLE in canonical and V2_ONLY_NAME in canonical,
            "canonical_has_v1": V1_NEEDLE in canonical,
            "overview_fresh": any(uri.endswith("/.overview.md") and V2_NEEDLE in text for uri, text in overviews.items()),
            "stale_sidecars": [uri for uri, text in overviews.items() if V1_NEEDLE in text],
            "retrieval_hit": canonical_hit,
            "v2_only_fact_retrieved": v2_retrieved,
            "facts_uri": facts_uri,
        }
        ok = (
            summary["checks"]["canonical_is_v2"]
            and summary["checks"]["overview_fresh"]
            and not summary["checks"]["stale_sidecars"]
            and canonical_hit is not None
            and v2_retrieved
        )
        summary["status"] = "ready" if ok else "failed"
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    except (ov.PilotUnavailable, ov.PilotError, RuntimeError) as exc:
        summary["status"] = "error"
        summary["error"] = getattr(exc, "detail", str(exc))
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
