#!/usr/bin/env python3
"""Project-scoped OpenViking pilot client (Python stdlib only).

Design rules:
  * Off by default: nothing touches the network unless OV_PILOT_ENABLED=1.
  * Loopback and synthetic data only; no repository, history, or credential ingest.
  * Every call has a hard timeout and degrades to a structured result instead of
    hanging an agent session.

Environment contract (all optional):
  OV_PILOT_ENABLED   "1" enables the pilot; anything else (or unset) disables it.
  OV_PILOT_BASE_URL  default http://127.0.0.1:19345
  OV_PILOT_API_KEY   optional API key (never logged)
  OV_PILOT_API_KEY_FILE
                     optional path to a 0600 API key file; used only when
                     OV_PILOT_API_KEY is empty (never logged)
  OV_PILOT_NAMESPACE default ov-pilot-pascal-skills
  OV_PILOT_TIMEOUT   per-request timeout in seconds, default 5
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "http://127.0.0.1:19345"
DEFAULT_NAMESPACE = "ov-pilot-pascal-skills"
SYNTHETIC_MARKER = "SYNTHETIC-ONLY"
RESOURCES_ROOT = "viking://resources"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"
MAX_FIXTURE_BYTES = 256 * 1024


class PilotDisabled(Exception):
    """Raised when the pilot is used while OV_PILOT_ENABLED is off."""


class PilotUnavailable(Exception):
    """The service could not be reached within the configured timeout."""

    def __init__(self, detail: str, *, elapsed_ms: int = 0):
        super().__init__(detail)
        self.detail = detail
        self.elapsed_ms = elapsed_ms


class PilotError(Exception):
    """The service answered with an error status or an unusable payload."""

    def __init__(self, detail: str, *, status: int | None = None, body: str = ""):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.body = body[:2000]


def _now_ms() -> int:
    return int(time.monotonic() * 1000)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def new_run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def assert_synthetic(path: str | Path, *, fixture_root: str | Path | None = None) -> str:
    """Read a fixture only if it is inside the pilot fixtures dir and marked synthetic."""
    root = Path(fixture_root).resolve() if fixture_root else FIXTURE_ROOT
    candidate = Path(path).resolve()
    if root != candidate.parent and root not in candidate.parents:
        raise PilotError(f"refusing non-fixture path: {candidate}")
    if not candidate.is_file():
        raise PilotError(f"fixture not found: {candidate}")
    if candidate.stat().st_size > MAX_FIXTURE_BYTES:
        raise PilotError(f"fixture too large: {candidate}")
    text = candidate.read_text(encoding="utf-8")
    if SYNTHETIC_MARKER not in text:
        raise PilotError(f"fixture is missing the {SYNTHETIC_MARKER} marker: {candidate}")
    return text


class PilotClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        enabled: bool | None = None,
        namespace: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        fixture_root: str | Path | None = None,
        run_id: str | None = None,
    ):
        self.base_url = (base_url or os.environ.get("OV_PILOT_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.enabled = _env_flag("OV_PILOT_ENABLED") if enabled is None else bool(enabled)
        self.namespace = namespace or os.environ.get("OV_PILOT_NAMESPACE") or DEFAULT_NAMESPACE
        self.namespace = self.namespace.strip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("OV_PILOT_API_KEY", "")
        if not self.api_key:
            key_file = os.environ.get("OV_PILOT_API_KEY_FILE", "").strip()
            if key_file:
                try:
                    self.api_key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
                except OSError:
                    self.api_key = ""
        self.timeout = float(timeout or os.environ.get("OV_PILOT_TIMEOUT") or 5)
        self.fixture_root = Path(fixture_root).resolve() if fixture_root else FIXTURE_ROOT
        self.run_id = run_id or new_run_id()
        self._requests = 0

    # ---------------- transport ----------------

    @property
    def run_root(self) -> str:
        return f"{RESOURCES_ROOT}/{self.namespace}/{self.run_id}"

    def uri(self, name: str) -> str:
        return f"{self.run_root}/{name.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        query: dict | None = None,
        data: bytes | None = None,
        content_type: str = "application/json",
        timeout: float | None = None,
        base_url: str | None = None,
    ):
        if not self.enabled:
            raise PilotDisabled("OpenViking pilot is disabled (set OV_PILOT_ENABLED=1 to opt in)")
        target = (base_url or self.base_url).rstrip("/") + path
        if query:
            target += "?" + urllib.parse.urlencode(query, doseq=True)
        payload = data
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(target, data=payload, method=method)
        if payload is not None:
            request.add_header("Content-Type", content_type)
        request.add_header("Accept", "application/json")
        if self.api_key:
            request.add_header("X-API-Key", self.api_key)
            request.add_header("Authorization", f"Bearer {self.api_key}")

        started = _now_ms()
        self._requests += 1
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            raise PilotError(
                f"HTTP {exc.code} for {method} {path}",
                status=exc.code,
                body=raw.decode("utf-8", "replace"),
            ) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise PilotUnavailable(
                f"{method} {path} unavailable: {reason}",
                elapsed_ms=_now_ms() - started,
            ) from None
        elapsed = _now_ms() - started
        if status >= 400:
            raise PilotError(f"HTTP {status} for {method} {path}", status=status)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise PilotError(f"non-JSON response for {method} {path}", status=status) from None
        if isinstance(parsed, dict) and parsed.get("status") == "error":
            raise PilotError(
                f"service error for {method} {path}: {parsed.get('error')}",
                status=status,
                body=json.dumps(parsed, ensure_ascii=False),
            )
        return parsed

    def _get(self, path: str, *, query: dict | None = None, **kwargs):
        return self._request("GET", path, query=query, **kwargs)

    def _post(self, path: str, body: dict, **kwargs):
        return self._request("POST", path, body=body, **kwargs)

    def _delete(self, path: str, *, query: dict | None = None, **kwargs):
        return self._request("DELETE", path, query=query, **kwargs)

    # ---------------- health ----------------

    def health(self) -> dict:
        """Never raises: returns status disabled/ok/degraded with an explanation."""
        if not self.enabled:
            return {"status": "disabled", "ok": False, "detail": "OV_PILOT_ENABLED is off"}
        started = _now_ms()
        try:
            payload = self._get("/health", timeout=min(self.timeout, 3))
        except (PilotUnavailable, PilotError) as exc:
            return {
                "status": "degraded",
                "ok": False,
                "detail": getattr(exc, "detail", str(exc)),
                "elapsed_ms": _now_ms() - started,
            }
        ok = isinstance(payload, dict) and payload.get("status") == "ok" and payload.get("healthy", True)
        return {
            "status": "ok" if ok else "degraded",
            "ok": bool(ok),
            "detail": payload if not ok else "",
            "version": payload.get("version") if isinstance(payload, dict) else None,
            "auth_mode": payload.get("auth_mode") if isinstance(payload, dict) else None,
            "elapsed_ms": _now_ms() - started,
        }

    def ready(self) -> dict:
        payload = self._get("/ready", timeout=min(self.timeout, 3))
        return payload if isinstance(payload, dict) else {"raw": payload}

    def system_status(self) -> dict:
        payload = self._get("/api/v1/system/status")
        return payload.get("result", payload) if isinstance(payload, dict) else {}

    # ---------------- retrieval / provenance ----------------

    def find(
        self,
        query: str,
        *,
        target_uri: str | None = None,
        limit: int = 5,
        include_provenance: bool = True,
        score_threshold: float | None = None,
    ) -> dict:
        body = {
            "query": query,
            "limit": limit,
            "include_provenance": include_provenance,
        }
        if target_uri:
            body["target_uri"] = target_uri
        if score_threshold is not None:
            body["score_threshold"] = score_threshold
        payload = self._post("/api/v1/search/find", body)
        result = payload.get("result", {}) if isinstance(payload, dict) else {}
        return result if isinstance(result, dict) else {"raw": result}

    @staticmethod
    def flatten_hits(result: dict) -> list[dict]:
        hits: list[dict] = []
        for bucket in ("memories", "resources", "skills"):
            for item in result.get(bucket) or []:
                if isinstance(item, dict):
                    enriched = dict(item)
                    enriched["_bucket"] = bucket
                    hits.append(enriched)
        return hits

    def find_hits(self, query: str, **kwargs) -> list[dict]:
        return self.flatten_hits(self.find(query, **kwargs))

    def read(self, uri: str, *, raw: bool = True) -> str:
        payload = self._get("/api/v1/content/read", query={"uri": uri, "raw": "true" if raw else "false"})
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, str):
            raise PilotError(f"unexpected read payload for {uri}", body=json.dumps(payload, ensure_ascii=False)[:800])
        return result

    def read_or_none(self, uri: str, **kwargs) -> str | None:
        try:
            return self.read(uri, **kwargs)
        except PilotError as exc:
            if exc.status == 404:
                return None
            raise

    def stat(self, uri: str) -> dict | None:
        try:
            payload = self._get("/api/v1/fs/stat", query={"uri": uri})
        except PilotError as exc:
            if exc.status == 404:
                return None
            raise
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, dict) else None

    def ls(self, uri: str, *, simple: bool = True) -> list:
        try:
            payload = self._get("/api/v1/fs/ls", query={"uri": uri, "simple": "true" if simple else "false"})
        except PilotError as exc:
            if exc.status == 404:
                return []
            raise
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict):
            result = result.get("entries") or result.get("items") or []
        return result if isinstance(result, list) else []

    def list_tree(self, uri: str, *, level_limit: int = 2) -> list:
        try:
            payload = self._get(
                "/api/v1/fs/tree",
                query={
                    "uri": uri,
                    "level_limit": level_limit,
                    "directories_only": "false",
                    "show_all_hidden": "true",
                },
            )
        except PilotError as exc:
            if exc.status == 404:
                return []
            raise
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, list) else []

    # ---------------- ingest (synthetic fixtures only) ----------------

    def upload(self, fixture: str | Path) -> str:
        text = assert_synthetic(fixture, fixture_root=self.fixture_root)
        path = Path(fixture)
        boundary = "----ov-pilot-" + secrets.token_hex(8)
        filename = path.name.replace('"', "_")
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: text/markdown; charset=utf-8\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        payload = self._request(
            "POST",
            "/api/v1/resources/temp_upload",
            data=head + text.encode("utf-8") + tail,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        result = payload.get("result", {}) if isinstance(payload, dict) else {}
        temp_id = result.get("temp_file_id") if isinstance(result, dict) else None
        if not temp_id:
            raise PilotError("temp_upload returned no temp_file_id", body=json.dumps(payload, ensure_ascii=False)[:800])
        return temp_id

    def add_resource(
        self,
        temp_file_id: str,
        target_uri: str,
        *,
        tags: list[str] | None = None,
        wait: bool = False,
        timeout: float = 30,
    ) -> dict:
        body = {
            "temp_file_id": temp_file_id,
            "to": target_uri,
            "wait": wait,
            "tags": tags or [],
        }
        payload = self._post("/api/v1/resources", body, timeout=timeout)
        result = payload.get("result", payload) if isinstance(payload, dict) else {}
        return result if isinstance(result, dict) else {"raw": result}

    def task(self, task_id: str) -> dict:
        payload = self._get(f"/api/v1/tasks/{task_id}")
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, dict) else {}

    def wait_task(self, task_id: str, *, timeout: float = 180, interval: float = 2.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = self.task(task_id)
            status = str(last.get("status", "")).lower()
            if status in {"completed", "failed", "error", "cancelled"}:
                return last
            time.sleep(interval)
        last = dict(last)
        last.setdefault("status", "timeout")
        last["wait_timeout_seconds"] = timeout
        return last

    def write_text(
        self,
        uri: str,
        content: str,
        *,
        defer_processing: bool = True,
        mode: str = "replace",
        timeout: float = 15,
    ) -> dict:
        body = {
            "uri": uri,
            "content": content,
            "mode": mode,
            "wait": False,
            "defer_processing": defer_processing,
        }
        payload = self._post("/api/v1/content/write", body, timeout=timeout)
        result = payload.get("result", payload) if isinstance(payload, dict) else {}
        return result if isinstance(result, dict) else {"raw": result}

    def reindex(self, uri: str, *, mode: str = "vectors_only", wait: bool = True, timeout: float = 60) -> dict:
        payload = self._post(
            "/api/v1/content/reindex",
            {"uri": uri, "mode": mode, "wait": wait},
            timeout=timeout,
        )
        result = payload.get("result", payload) if isinstance(payload, dict) else {}
        return result if isinstance(result, dict) else {"raw": result}

    # ---------------- maintenance ----------------

    def delete(
        self,
        uri: str,
        *,
        recursive: bool = False,
        wait: bool = False,
        timeout: float = 20,
    ) -> dict:
        payload = self._delete(
            "/api/v1/fs",
            query={"uri": uri, "recursive": "true" if recursive else "false", "wait": "true" if wait else "false"},
            timeout=timeout,
        )
        result = payload.get("result", payload) if isinstance(payload, dict) else {}
        return result if isinstance(result, dict) else {"raw": result}

    def delete_resource(self, uri: str, *, recursive: bool = True, wait: bool = False, timeout: float = 30) -> dict:
        """Delete a shared resource root (removes its vectors and refreshes the parent)."""
        payload = self._delete(
            "/api/v1/resources",
            query={"uri": uri, "recursive": "true" if recursive else "false", "wait": "true" if wait else "false"},
            timeout=timeout,
        )
        result = payload.get("result", payload) if isinstance(payload, dict) else {}
        return result if isinstance(result, dict) else {"raw": result}

    def purge_run_root(self, *, timeout: float = 30) -> dict:
        """Delete only this run's synthetic namespace prefix, never a shared parent."""
        if not self.run_id or len(self.run_id) < 6:
            raise PilotError("refusing to purge without a concrete run id")
        self.delete(self.run_root, recursive=True, wait=False)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.stat(self.run_root) is None and not self.list_tree(self.run_root):
                return {"status": "purged", "uri": self.run_root}
            time.sleep(1)
        raise PilotUnavailable(f"run root still present after purge: {self.run_root}")

    def purge_namespace(self, *, keep_run_id: str | None = None, timeout: float = 60) -> dict:
        """Delete every run dir under the pilot namespace, optionally sparing one run."""
        root = f"{RESOURCES_ROOT}/{self.namespace}"
        removed = []
        for entry in self.list_tree(root, level_limit=1):
            uri = entry.get("uri") if isinstance(entry, dict) else None
            if not uri or uri.rstrip("/") == root:
                continue
            if keep_run_id and uri.rstrip("/").endswith("/" + keep_run_id):
                continue
            self.delete(uri, recursive=True, wait=False)
            removed.append(uri)
        return {"status": "purged", "removed": removed}

    def vector_count(self) -> int | None:
        try:
            payload = self._get("/api/v1/debug/vector/count")
        except (PilotError, PilotUnavailable):
            return None
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict):
            return int(result.get("count", 0))
        return None

    def tasks(self) -> list[dict]:
        payload = self._get("/api/v1/tasks")
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, list) else []

    def memory_stats(self) -> dict:
        payload = self._get("/api/v1/stats/memories")
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, dict) else {}

    # ---------------- polling helpers ----------------

    def find_until(self, predicate, *, timeout: float = 90, interval: float = 3.0, **kwargs):
        deadline = time.monotonic() + timeout
        last: list[dict] = []
        while time.monotonic() < deadline:
            last = self.find_hits(**kwargs)
            matched = [hit for hit in last if predicate(hit)]
            if matched:
                return matched, last
            time.sleep(interval)
        return [], last


def _emit(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Project-scoped OpenViking pilot client (off by default)")
    parser.add_argument("--base-url", default=os.environ.get("OV_PILOT_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--namespace", default=os.environ.get("OV_PILOT_NAMESPACE", DEFAULT_NAMESPACE))
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("preflight", help="health, readiness, and identity without ingesting anything")

    query = sub.add_parser("query", help="sessionless find scoped to a URI")
    query.add_argument("text")
    query.add_argument("--target", default=None)
    query.add_argument("--limit", type=int, default=5)
    query.add_argument("--json", action="store_true")

    cleanup = sub.add_parser("cleanup", help="delete synthetic run scopes under the pilot namespace")
    cleanup.add_argument("--run-id", default=None)
    cleanup.add_argument("--all", action="store_true")

    args = parser.parse_args(argv)
    if not _env_flag("OV_PILOT_ENABLED"):
        print("OpenViking pilot is off by default. Set OV_PILOT_ENABLED=1 to opt in.", file=sys.stderr)
        return 3

    client = PilotClient(base_url=args.base_url, namespace=args.namespace, run_id=getattr(args, "run_id", None))

    if args.command == "preflight":
        health = client.health()
        payload = {"health": health}
        if health.get("ok"):
            try:
                payload["ready"] = client.ready()
            except (PilotUnavailable, PilotError) as exc:
                payload["ready_error"] = getattr(exc, "detail", str(exc))
            try:
                payload["system"] = client.system_status()
            except (PilotUnavailable, PilotError) as exc:
                payload["system_error"] = getattr(exc, "detail", str(exc))
            payload["run_root"] = client.run_root
        _emit(payload)
        return 0 if health.get("ok") else 2

    if args.command == "query":
        try:
            result = client.find(args.text, target_uri=args.target, limit=args.limit)
        except (PilotUnavailable, PilotError, PilotDisabled) as exc:
            print(getattr(exc, "detail", str(exc)), file=sys.stderr)
            return 2
        hits = client.flatten_hits(result)
        if args.json:
            _emit({"query": args.text, "target": args.target, "hits": hits, "total": result.get("total")})
        else:
            for hit in hits:
                print(f"{hit.get('score', 0):.4f}  {hit.get('uri')}")
        return 0

    if args.command == "cleanup":
        try:
            if args.all:
                result = client.purge_namespace()
            elif args.run_id:
                result = client.purge_run_root()
            else:
                print("cleanup requires --run-id or --all", file=sys.stderr)
                return 2
        except (PilotUnavailable, PilotError, PilotDisabled) as exc:
            print(getattr(exc, "detail", str(exc)), file=sys.stderr)
            return 2
        _emit(result)
        return 0

    return 2


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_NAMESPACE",
    "FIXTURE_ROOT",
    "PilotClient",
    "PilotDisabled",
    "PilotError",
    "PilotUnavailable",
    "SYNTHETIC_MARKER",
    "assert_synthetic",
    "main",
    "new_run_id",
]


if __name__ == "__main__":
    raise SystemExit(main())
