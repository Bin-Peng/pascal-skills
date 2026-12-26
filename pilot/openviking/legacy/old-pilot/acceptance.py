#!/usr/bin/env python3
"""Synthetic acceptance run for the project-scoped OpenViking pilot.

Scenarios (live, opt-in):
  preflight   service health, readiness, identity
  baseline    the run namespace starts empty
  ingest      upload synthetic fixtures through temp_upload + add_resource
  retrieval   a fresh process retrieves project facts from the run scope
  provenance  the hit's canonical URI reads back to the exact source fixture
  duplicate   a second identical ingest does not duplicate files or hits
  correction  in-place write + vectors-only reindex returns the corrected fact
  forget      deleting the canonical file removes it from reads and retrieval
  degradation disabled client is inert; dead service fails fast and bounded
  cleanup     the run scope is removed (unless --keep)

Exit codes: 0 all pass, 1 failures, 2 degraded/skipped/live-unavailable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ov_pilot as ov  # noqa: E402

PASS, FAIL, SKIP, DEGRADED = "PASS", "FAIL", "SKIP", "DEGRADED"
FACT_FILE = "project-facts.md"
FACTS_QUERY = "Nimbus relay window duration"
CORRECTION_QUERY = "synthetic maintainer name"
V1_NEEDLE = "41 minutes"
V2_NEEDLE = "23 minutes"
V1_ONLY_NAME = "Mira"
V2_ONLY_NAME = "Tomas"


def norm(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").strip().split("\n"))


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    seconds: float = 0.0
    evidence: dict = field(default_factory=dict)


class Acceptance:
    def __init__(
        self,
        client: ov.PilotClient,
        *,
        keep: bool = False,
        deadline: float = 300,
        include_runbook: bool = False,
    ):
        self.client = client
        self.keep = keep
        self.deadline = deadline
        self.fixtures = [FACT_FILE, "noise.md"] + (["runbook.md"] if include_runbook else [])
        self.checks: list[Check] = []
        self.service: dict = {}
        self.facts_uri: str | None = None
        self.facts_resource_root: str | None = None
        self.facts_v1: str = ""
        self.facts_v2: str = ""
        self.ingest_tasks: list[dict] = []
        self.created = False
        self.vector_baseline: int | None = None

    # ---------------- helpers ----------------

    def check(self, name: str, status: str, detail: str = "", seconds: float = 0.0, **evidence) -> Check:
        item = Check(name=name, status=status, detail=detail, seconds=round(seconds, 2), evidence=evidence)
        self.checks.append(item)
        print(f"[{item.status:8s}] {item.name} ({item.seconds:.1f}s) {detail}")
        return item

    def fixture_text(self, name: str) -> str:
        return ov.assert_synthetic(HERE / "fixtures" / name, fixture_root=HERE / "fixtures")

    def resolve_file_uri(self, filename: str) -> str | None:
        direct = f"{self.client.run_root}/{filename}"
        stat = self.client.stat(direct)
        if stat and not stat.get("isDir"):
            return direct
        candidates = []
        for entry in self.client.list_tree(self.client.run_root, level_limit=4):
            if not isinstance(entry, dict) or entry.get("isDir"):
                continue
            uri = str(entry.get("uri") or "")
            if uri.endswith("/" + filename):
                candidates.append(uri)
        return max(candidates, key=lambda u: u.count("/")) if candidates else None

    def hit_summary(self, hits: list[dict], limit: int = 5) -> list[dict]:
        return [
            {
                "uri": hit.get("uri"),
                "bucket": hit.get("_bucket"),
                "score": hit.get("score"),
                "level": hit.get("level"),
            }
            for hit in hits[:limit]
        ]

    def fresh_query(self, query: str) -> tuple[list[dict], str]:
        """Run one query in a brand-new process: no session, no local cache."""
        env = dict(os.environ)
        env.update(
            {
                "OV_PILOT_ENABLED": "1",
                "OV_PILOT_BASE_URL": self.client.base_url,
                "OV_PILOT_NAMESPACE": self.client.namespace,
                "OV_PILOT_TIMEOUT": str(min(self.client.timeout, 15)),
            }
        )
        command = [
            sys.executable,
            str(HERE / "ov_pilot.py"),
            "query",
            query,
            "--target",
            self.client.run_root,
            "--limit",
            "5",
            "--json",
        ]
        started = time.monotonic()
        try:
            proc = subprocess.run(
                command,
                env=env,
                capture_output=True,
                text=True,
                timeout=max(20, min(self.client.timeout * 4, 60)),
            )
        except subprocess.TimeoutExpired:
            return [], f"fresh query timed out after {self.client.timeout * 4:.0f}s"
        elapsed = time.monotonic() - started
        if proc.returncode != 0:
            return [], f"fresh query exit {proc.returncode}: {proc.stderr.strip()[:500]}"
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return [], f"fresh query returned non-JSON: {proc.stdout[:300]}"
        hits = payload.get("hits") or []
        return hits, f"{len(hits)} hits in fresh process ({elapsed:.1f}s)"

    # ---------------- scenarios ----------------

    def preflight(self) -> bool:
        started = time.monotonic()
        health = self.client.health()
        self.service = {"health": health}
        if not health.get("ok"):
            self.check(
                "preflight",
                SKIP,
                f"service unavailable: {health.get('detail')}",
                time.monotonic() - started,
                health=health,
            )
            return False
        ready = {}
        status = {}
        try:
            ready = self.client.ready()
            self.service["ready"] = ready
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            self.service["ready_error"] = getattr(exc, "detail", str(exc))
        try:
            status = self.client.system_status()
            self.service["system"] = status
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            self.service["system_error"] = getattr(exc, "detail", str(exc))
        self.check(
            "preflight",
            PASS,
            f"OpenViking {health.get('version')} auth={health.get('auth_mode')} "
            f"ready={bool(ready)} user={(status or {}).get('user')}",
            time.monotonic() - started,
            health=health,
            ready=ready,
            system=status,
        )
        return True

    def baseline(self) -> bool:
        started = time.monotonic()
        existing = self.client.list_tree(self.client.run_root, level_limit=1)
        stat = self.client.stat(self.client.run_root)
        if existing or stat:
            self.client.delete(self.client.run_root, recursive=True, wait=False)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if not self.client.list_tree(self.client.run_root, level_limit=1) and not self.client.stat(self.client.run_root):
                    break
                time.sleep(1)
        remaining = self.client.list_tree(self.client.run_root, level_limit=1)
        ok = not remaining and not self.client.stat(self.client.run_root)
        self.check(
            "baseline",
            PASS if ok else FAIL,
            "run scope starts empty" if ok else f"run scope is not empty: {remaining[:3]}",
            time.monotonic() - started,
            run_root=self.client.run_root,
            preexisting=bool(existing or stat),
            remaining=remaining[:5],
        )
        return ok

    def ingest(self) -> bool:
        started = time.monotonic()
        budget = time.monotonic() + self.deadline
        tags = [f"pilot=synthetic", f"run={self.client.run_id}", "project=pascal-skills"]
        failures: list[dict] = []
        missing: list[str] = []
        for name in self.fixtures:
            text = self.fixture_text(name)
            target = f"{self.client.run_root}/{name}"
            try:
                temp_id = self.client.upload(HERE / "fixtures" / name)
                added = self.client.add_resource(temp_id, target, tags=tags, timeout=30)
                task_id = added.get("task_id")
                record = {
                    "fixture": name,
                    "temp_file_id": temp_id,
                    "add": added,
                    "task": None,
                }
                if task_id:
                    remaining = max(10, int(budget - time.monotonic()))
                    task = self.client.wait_task(task_id, timeout=min(remaining, self.deadline))
                    record["task"] = {
                        "task_id": task_id,
                        "status": task.get("status"),
                        "stage": task.get("stage"),
                        "processing_seconds": task.get("processing_seconds"),
                        "context_count": (task.get("result") or {}).get("context_count")
                        if isinstance(task.get("result"), dict)
                        else None,
                        "error": task.get("error"),
                        "queue_status": (task.get("result") or {}).get("queue_status")
                        if isinstance(task.get("result"), dict)
                        else None,
                    }
                    if str(task.get("status", "")).lower() != "completed":
                        failures.append(record["task"])
                self.ingest_tasks.append(record)
            except (ov.PilotUnavailable, ov.PilotError) as exc:
                failures.append({"fixture": name, "error": getattr(exc, "detail", str(exc))})
        # The canonical file should be visible after the tasks complete.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self.facts_uri = self.resolve_file_uri(FACT_FILE)
            if self.facts_uri:
                break
            time.sleep(2)
        if not self.facts_uri:
            missing.append(FACT_FILE)
        self.facts_resource_root = f"{self.client.run_root}/{FACT_FILE}"
        self.facts_v1 = self.fixture_text(FACT_FILE)
        self.created = True
        ok = not failures and not missing
        self.check(
            "ingest",
            PASS if ok else FAIL,
            "synthetic fixtures accepted with async tasks completed"
            if ok
            else f"failures={len(failures)} missing={missing}",
            time.monotonic() - started,
            tags=tags,
            tasks=self.ingest_tasks,
            failures=failures,
            facts_uri=self.facts_uri,
            run_root_exists=bool(self.client.stat(self.client.run_root)),
        )
        return ok

    def retrieval(self) -> bool:
        started = time.monotonic()
        if not self.facts_uri:
            self.check("retrieval", SKIP, "no canonical facts file to retrieve", time.monotonic() - started)
            return False
        deadline = time.monotonic() + min(self.deadline, 120)
        last_hits: list[dict] = []
        last_note = ""
        while time.monotonic() < deadline:
            hits, note = self.fresh_query(FACTS_QUERY)
            last_hits, last_note = hits, note
            for hit in hits:
                uri = str(hit.get("uri") or "")
                if not uri.endswith("/" + FACT_FILE):
                    continue
                try:
                    body = self.client.read(uri)
                except (ov.PilotUnavailable, ov.PilotError):
                    continue
                if V1_NEEDLE in body:
                    self.check(
                        "retrieval",
                        PASS,
                        f"fresh session hit {uri} (score={hit.get('score')})",
                        time.monotonic() - started,
                        query=FACTS_QUERY,
                        fresh_process=note,
                        hit={"uri": uri, "score": hit.get("score"), "bucket": hit.get("_bucket")},
                        hits=self.hit_summary(last_hits),
                    )
                    return True
            time.sleep(3)
        self.check(
            "retrieval",
            FAIL,
            f"fresh session did not retrieve {FACT_FILE}: {last_note}",
            time.monotonic() - started,
            query=FACTS_QUERY,
            hits=self.hit_summary(last_hits),
        )
        return False

    def provenance(self) -> bool:
        started = time.monotonic()
        if not self.facts_uri:
            self.check("provenance", SKIP, "no canonical facts file to read back", time.monotonic() - started)
            return False
        try:
            body = self.client.read(self.facts_uri)
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            self.check("provenance", FAIL, f"canonical read failed: {getattr(exc, 'detail', str(exc))}", time.monotonic() - started)
            return False
        same = norm(body) == norm(self.facts_v1)
        uri_ok = self.facts_uri.startswith(self.client.run_root) and self.facts_uri.endswith("/" + FACT_FILE)
        payload = ""
        try:
            payload = json.dumps(self.client.find(FACTS_QUERY, target_uri=self.client.run_root, limit=3), ensure_ascii=False)
        except (ov.PilotUnavailable, ov.PilotError):
            pass
        provenance_field = any(key in payload for key in ("provenance", "source_path", "source_name"))
        ok = same and uri_ok
        self.check(
            "provenance",
            PASS if ok else FAIL,
            "canonical URI reads back the exact synthetic source"
            if ok
            else ("canonical URI outside run scope" if not uri_ok else "read-back differs from source"),
            time.monotonic() - started,
            uri=self.facts_uri,
            source_sha256=sha256(norm(self.facts_v1)),
            read_sha256=sha256(norm(body)),
            exact_match=same,
            provenance_field_in_find=provenance_field,
            read_bytes=len(body.encode("utf-8")),
        )
        return ok

    def duplicate(self) -> bool:
        started = time.monotonic()
        if not self.facts_uri:
            self.check("duplicate_write", SKIP, "no canonical facts file", time.monotonic() - started)
            return False
        before_count = self.client.vector_count()
        task_state = "not-submitted"
        error = ""
        try:
            temp_id = self.client.upload(HERE / "fixtures" / FACT_FILE)
            added = self.client.add_resource(
                temp_id,
                self.facts_resource_root or f"{self.client.run_root}/{FACT_FILE}",
                tags=["pilot=synthetic", f"run={self.client.run_id}"],
                timeout=30,
            )
            task_id = added.get("task_id")
            if task_id:
                task = self.client.wait_task(task_id, timeout=min(self.deadline, 180))
                task_state = str(task.get("status", ""))
                error = str(task.get("error") or "")
            else:
                task_state = "completed-sync"
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            task_state = "error"
            error = getattr(exc, "detail", str(exc))
        files = []
        for entry in self.client.list_tree(self.client.run_root, level_limit=4):
            if isinstance(entry, dict) and not entry.get("isDir") and str(entry.get("uri", "")).endswith("/" + FACT_FILE):
                files.append(entry.get("uri"))
        files = sorted(set(files))
        try:
            hits = self.client.find_hits(FACTS_QUERY, target_uri=self.client.run_root, limit=10)
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            hits = []
            error = error or getattr(exc, "detail", str(exc))
        canonical_hits = [h for h in hits if str(h.get("uri", "")).endswith("/" + FACT_FILE)]
        canonical_uris = {str(h.get("uri")) for h in canonical_hits}
        after_count = self.client.vector_count()
        ok = task_state in {"completed", "completed-sync"} and len(files) == 1 and len(canonical_uris) <= 1
        self.check(
            "duplicate_write",
            PASS if ok else (DEGRADED if task_state in {"timeout"} else FAIL),
            f"same fixture ingested twice: files={len(files)} hit_uris={len(canonical_uris)} task={task_state}",
            time.monotonic() - started,
            task=task_state,
            error=error,
            canonical_files=files,
            canonical_hit_uris=sorted(canonical_uris),
            vector_count_before=before_count,
            vector_count_after=after_count,
            hits=self.hit_summary(hits),
        )
        return ok

    def correction(self) -> bool:
        started = time.monotonic()
        if not self.facts_uri:
            self.check("correction", SKIP, "no canonical facts file", time.monotonic() - started)
            return False
        self.facts_v2 = self.fixture_text("project-facts.corrected.md")
        write_state = "ok"
        write_task_state = "not-run"
        reindex_state = "not-run"
        error = ""
        # A normal (non-deferred) async write refreshes the file semantics and
        # enqueues the parent directory refresh. That is what updates .overview.md.
        try:
            written = self.client.write_text(self.facts_uri, self.facts_v2, defer_processing=False, timeout=30)
            task_id = written.get("task_id")
            if task_id:
                task = self.client.wait_task(task_id, timeout=min(self.deadline, 240))
                write_task_state = str(task.get("status", ""))
                if write_task_state != "completed":
                    error = str(task.get("error") or f"content_write task {write_task_state}")
            else:
                write_task_state = "completed-direct"
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            write_state = "error"
            write_task_state = "error"
            error = getattr(exc, "detail", str(exc))
        if write_task_state not in {"completed", "completed-direct"}:
            # Keep a corrected canonical file even when the semantic worker is down,
            # but do not pretend the sidecars were refreshed.
            write_state = "fallback"
            try:
                self.client.write_text(self.facts_uri, self.facts_v2, defer_processing=True, timeout=20)
                result = self.client.reindex(self.facts_uri, mode="vectors_only", wait=True, timeout=90)
                reindex_state = str(result.get("status") or "ok")
            except (ov.PilotUnavailable, ov.PilotError) as exc:
                error = error or getattr(exc, "detail", str(exc))
                reindex_state = "error"
        # Storage-level correction is expected immediately after the write returns.
        deadline = time.monotonic() + 20
        body = None
        while time.monotonic() < deadline:
            try:
                body = self.client.read(self.facts_uri)
            except (ov.PilotUnavailable, ov.PilotError) as exc:
                error = error or getattr(exc, "detail", str(exc))
                body = None
            if body is not None and norm(body) == norm(self.facts_v2):
                break
            time.sleep(1)
        stored = body is not None and norm(body) == norm(self.facts_v2)
        # Retrieval of a v2-only fact proves the new vector content, not just the file.
        deadline = time.monotonic() + (60 if stored else 0)
        found = False
        last_hits: list[dict] = []
        while stored and time.monotonic() < deadline:
            try:
                last_hits = self.client.find_hits(CORRECTION_QUERY, target_uri=self.client.run_root, limit=5)
            except (ov.PilotUnavailable, ov.PilotError) as exc:
                error = error or getattr(exc, "detail", str(exc))
                last_hits = []
            for hit in last_hits:
                uri = str(hit.get("uri") or "")
                if not uri.endswith("/" + FACT_FILE):
                    continue
                try:
                    if V2_ONLY_NAME in self.client.read(uri):
                        found = True
                        break
                except (ov.PilotUnavailable, ov.PilotError):
                    continue
            if found:
                break
            time.sleep(3)
        # The resource root carries the semantic sidecars that summaries read.
        resource_root = self.facts_resource_root or f"{self.client.run_root}/{FACT_FILE}"
        sidecars: dict[str, str] = {}
        stale_sidecars: list[str] = []
        overview_fresh = False
        sidecar_deadline = time.monotonic() + (90 if write_task_state in {"completed", "completed-direct"} else 0)
        while stored and time.monotonic() < sidecar_deadline:
            sidecars = {}
            for entry in self.client.list_tree(resource_root, level_limit=4):
                uri = str(entry.get("uri") or "") if isinstance(entry, dict) else ""
                if not uri.endswith((".abstract.md", ".overview.md")):
                    continue
                try:
                    sidecars[uri] = self.client.read(uri)
                except (ov.PilotUnavailable, ov.PilotError):
                    pass
            stale_sidecars = [uri for uri, text in sidecars.items() if V1_NEEDLE in text]
            overview_fresh = any(
                uri.endswith("/.overview.md") and V2_NEEDLE in text
                for uri, text in sidecars.items()
            )
            if not stale_sidecars and overview_fresh:
                break
            time.sleep(3)
        if not stored:
            status, detail = FAIL, "storage did not return the corrected content"
        elif found:
            status, detail = PASS, "corrected fact is stored, refreshed, and retrieved"
        else:
            status, detail = DEGRADED, f"storage corrected; retrieval of {V2_ONLY_NAME} not confirmed ({write_task_state})"
        self.check(
            "correction",
            status,
            detail,
            time.monotonic() - started,
            write_state=write_state,
            write_task_state=write_task_state,
            reindex_state=reindex_state,
            error=error,
            stored_matches_v2=stored,
            v2_only_fact_retrieved=found,
            stale_sidecars=stale_sidecars,
            sidecars=list(sidecars),
            hits=self.hit_summary(last_hits),
        )
        if not stored:
            semantic_status, semantic_detail = SKIP, "canonical content is not corrected"
        elif not sidecars:
            semantic_status, semantic_detail = DEGRADED, "no semantic sidecars found to verify"
        elif stale_sidecars:
            semantic_status, semantic_detail = DEGRADED, f"{len(stale_sidecars)} semantic sidecar(s) still say {V1_NEEDLE}"
        elif not overview_fresh:
            semantic_status, semantic_detail = DEGRADED, f"sidecars have no stale value, but .overview.md does not contain {V2_NEEDLE}"
        else:
            semantic_status, semantic_detail = PASS, "canonical file and semantic overview both use the corrected value"
        self.check(
            "correction_semantics",
            semantic_status,
            semantic_detail,
            time.monotonic() - started,
            write_task_state=write_task_state,
            reindex_state=reindex_state,
            stale_sidecars=stale_sidecars,
            sidecars={uri: {"has_v1": V1_NEEDLE in text, "has_v2": V2_NEEDLE in text} for uri, text in sidecars.items()},
            hits=self.hit_summary(last_hits),
        )
        return status == PASS and semantic_status == PASS

    def forget(self) -> bool:
        started = time.monotonic()
        if not self.facts_uri:
            self.check("forget", SKIP, "no canonical facts file", time.monotonic() - started)
            return False
        delete_state = "ok"
        error = ""
        try:
            self.client.delete_resource(
                self.facts_resource_root or f"{self.client.run_root}/{FACT_FILE}",
                recursive=True,
                wait=False,
                timeout=30,
            )
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            delete_state = "error"
            error = getattr(exc, "detail", str(exc))
        deadline = time.monotonic() + 30
        still_readable = True
        while time.monotonic() < deadline:
            try:
                still_readable = self.client.read_or_none(self.facts_uri) is not None
            except (ov.PilotUnavailable, ov.PilotError) as exc:
                error = error or getattr(exc, "detail", str(exc))
                still_readable = True
            if not still_readable and self.client.stat(self.facts_uri) is None:
                break
            time.sleep(2)
        gone = not still_readable and self.client.stat(self.facts_uri) is None
        residual_hits: list[dict] = []
        if gone:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    hits = self.client.find_hits(FACTS_QUERY, target_uri=self.client.run_root, limit=10)
                except (ov.PilotUnavailable, ov.PilotError):
                    hits = []
                residual_hits = [h for h in hits if str(h.get("uri", "")).endswith("/" + FACT_FILE)]
                if not residual_hits:
                    break
                time.sleep(3)
        scope_intact = self.client.stat(self.client.run_root) is not None
        if not gone:
            status, detail = FAIL, "canonical file is still readable after delete"
        elif residual_hits:
            status, detail = DEGRADED, f"file gone but {len(residual_hits)} stale hit(s) remain"
        elif not scope_intact:
            status, detail = FAIL, "run scope disappeared while deleting one file"
        else:
            status, detail = PASS, "canonical file gone; no stale canonical hits; scope intact"
        self.check(
            "forget",
            status,
            detail,
            time.monotonic() - started,
            delete_state=delete_state,
            error=error,
            gone=gone,
            residual_hits=self.hit_summary(residual_hits, limit=10),
            run_scope_intact=scope_intact,
        )
        return status == PASS

    def degradation(self) -> bool:
        started = time.monotonic()
        details: dict = {}
        ok = True
        disabled = ov.PilotClient(base_url="http://127.0.0.1:9", enabled=False, timeout=1, run_id=self.client.run_id)
        before = disabled._requests
        health = disabled.health()
        try:
            disabled.find("anything")
            disabled_raised = False
        except ov.PilotDisabled:
            disabled_raised = True
        details["disabled"] = {
            "health": health.get("status"),
            "find_raises_disabled": disabled_raised,
            "requests": disabled._requests - before,
        }
        ok = ok and health.get("status") == "disabled" and disabled_raised and disabled._requests == before

        dead = ov.PilotClient(base_url="http://127.0.0.1:9", enabled=True, timeout=1, run_id=self.client.run_id)
        dead_started = time.monotonic()
        dead_health = dead.health()
        dead_elapsed = time.monotonic() - dead_started
        dead_raised = False
        try:
            dead.find("anything")
        except ov.PilotUnavailable:
            dead_raised = True
        details["dead_port"] = {
            "health": dead_health.get("status"),
            "health_elapsed_s": round(dead_elapsed, 2),
            "find_raises_unavailable": dead_raised,
        }
        ok = ok and dead_health.get("status") == "degraded" and dead_raised and dead_elapsed < 5
        self.check(
            "degradation",
            PASS if ok else FAIL,
            "disabled client is inert; dead service fails fast and bounded",
            time.monotonic() - started,
            **details,
        )
        return ok

    def cleanup(self) -> bool:
        started = time.monotonic()
        if self.keep:
            self.check("cleanup", SKIP, f"--keep set; run scope left at {self.client.run_root}", time.monotonic() - started)
            return True
        if not self.created:
            self.check("cleanup", SKIP, "nothing was created", time.monotonic() - started)
            return True
        try:
            result = self.client.purge_run_root(timeout=45)
            remaining = self.client.list_tree(self.client.run_root, level_limit=1)
            ok = not remaining and self.client.stat(self.client.run_root) is None
            self.check(
                "cleanup",
                PASS if ok else FAIL,
                "run scope removed" if ok else f"run scope still present: {remaining[:3]}",
                time.monotonic() - started,
                purge=result,
                remaining=remaining[:5],
                vector_count=self.client.vector_count(),
            )
            return ok
        except (ov.PilotUnavailable, ov.PilotError) as exc:
            self.check(
                "cleanup",
                FAIL,
                f"purge failed: {getattr(exc, 'detail', str(exc))}",
                time.monotonic() - started,
                run_root=self.client.run_root,
            )
            return False

    # ---------------- orchestration ----------------

    def run(self) -> dict:
        started = time.monotonic()
        live_available = self.preflight()
        if live_available:
            try:
                self.vector_baseline = self.client.vector_count()
                self.baseline()
                self.ingest()
                self.retrieval()
                self.provenance()
                self.duplicate()
                self.correction()
                self.forget()
            except Exception as exc:  # keep the report and cleanup reachable
                import traceback

                self.check(
                    "live_run",
                    FAIL,
                    f"aborted by unexpected error: {exc}",
                    traceback=traceback.format_exc()[-3000:],
                )
        else:
            for name in ("baseline", "ingest", "retrieval", "provenance", "duplicate_write", "correction", "forget"):
                self.check(name, SKIP, "service unavailable at preflight")
        self.degradation()
        self.cleanup()
        return self.report(live_available, time.monotonic() - started)

    def report(self, live_available: bool, total_seconds: float) -> dict:
        statuses = [c.status for c in self.checks]
        if FAIL in statuses:
            outcome = "failed"
        elif DEGRADED in statuses or SKIP in statuses:
            outcome = "partial"
        else:
            outcome = "passed"
        fixture_meta = {}
        for name in self.fixtures:
            path = HERE / "fixtures" / name
            fixture_meta[name] = {"bytes": path.stat().st_size, "sha256": sha256(path.read_text(encoding="utf-8"))}
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "outcome": outcome,
            "live_available": live_available,
            "total_seconds": round(total_seconds, 1),
            "environment": {
                "base_url": self.client.base_url,
                "namespace": self.client.namespace,
                "run_id": self.client.run_id,
                "run_root": self.client.run_root,
                "enabled": self.client.enabled,
                "python": sys.version.split()[0],
                "keep": self.keep,
                "deadline_s": self.deadline,
            },
            "service": self.service,
            "fixtures": fixture_meta,
            "checks": [c.__dict__ for c in self.checks],
        }
        report_dir = Path(os.environ.get("OV_PILOT_REPORT_DIR") or (HERE / "artifacts"))
        report_dir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        json_path = report_dir / f"acceptance-{stamp}-{self.client.run_id}.json"
        md_path = json_path.with_suffix(".md")
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(self.render_markdown(report), encoding="utf-8")
        report["report_json"] = str(json_path)
        report["report_md"] = str(md_path)
        print(f"\nreport: {json_path}")
        print(f"report: {md_path}")
        return report

    def render_markdown(self, report: dict) -> str:
        lines = [
            "# OpenViking pilot acceptance",
            "",
            f"- generated: {report['generated_at']}",
            f"- outcome: **{report['outcome']}**",
            f"- live available: {report['live_available']}",
            f"- scope: `{report['environment']['run_root']}`",
            f"- service: {json.dumps(self.service.get('health', {}), ensure_ascii=False)}",
            f"- total: {report['total_seconds']}s",
            "",
            "| check | status | detail | seconds |",
            "| --- | --- | --- | --- |",
        ]
        for item in report["checks"]:
            detail = str(item["detail"]).replace("|", "\\|")
            lines.append(f"| {item['name']} | {item['status']} | {detail} | {item['seconds']} |")
        lines += ["", "## Evidence", ""]
        for item in report["checks"]:
            lines += [
                f"### {item['name']}",
                "",
                "```json",
                json.dumps(item["evidence"], ensure_ascii=False, indent=2)[:8000],
                "```",
                "",
            ]
        return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synthetic acceptance for the project-scoped OpenViking pilot")
    parser.add_argument("--base-url", default=os.environ.get("OV_PILOT_BASE_URL", ov.DEFAULT_BASE_URL))
    parser.add_argument("--namespace", default=os.environ.get("OV_PILOT_NAMESPACE", ov.DEFAULT_NAMESPACE))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--deadline", type=float, default=300, help="per-ingest wait budget in seconds")
    parser.add_argument("--keep", action="store_true", help="leave the synthetic run scope for inspection")
    parser.add_argument("--with-runbook", action="store_true", help="ingest the third fixture too")
    args = parser.parse_args(argv)

    if not (os.environ.get("OV_PILOT_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}):
        print("OpenViking pilot is off by default. Re-run with OV_PILOT_ENABLED=1.", file=sys.stderr)
        return 3
    client = ov.PilotClient(
        base_url=args.base_url,
        namespace=args.namespace,
        run_id=args.run_id,
        enabled=True,
    )
    driver = Acceptance(client, keep=args.keep, deadline=args.deadline, include_runbook=args.with_runbook)
    report = driver.run()
    if report["outcome"] == "passed":
        return 0
    if report["outcome"] == "failed":
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
