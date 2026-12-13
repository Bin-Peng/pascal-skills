"""Offline end-to-end run of the acceptance driver against an in-memory client."""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import acceptance  # noqa: E402
import ov_pilot as ov  # noqa: E402

FIXTURES = HERE / "fixtures"


class FakeClient:
    base_url = "http://fake.local"
    namespace = "fake-ns"
    timeout = 2
    enabled = True
    run_id = "20260101-000000-abcdef"

    def __init__(self):
        self.run_root = f"viking://resources/{self.namespace}/{self.run_id}"
        self.files: dict[str, str] = {}
        self.dirs: set[str] = set()

    def health(self):
        return {"status": "ok", "ok": True, "version": "fake", "auth_mode": "dev"}

    def ready(self):
        return {"status": "ready"}

    def system_status(self):
        return {"user": "default"}

    def vector_count(self):
        return len(self.files)

    def stat(self, uri):
        if uri in self.dirs:
            return {"uri": uri, "isDir": True}
        if uri in self.files:
            return {"uri": uri, "isDir": False}
        return None

    def list_tree(self, uri, level_limit=2):
        prefix = uri.rstrip("/") + "/"
        entries = [{"uri": key, "isDir": False} for key in self.files if key.startswith(prefix)]
        entries += [{"uri": key, "isDir": True} for key in self.dirs if key.startswith(prefix)]
        return entries

    def read(self, uri, raw=True):
        if uri not in self.files:
            raise ov.PilotError("not found", status=404)
        return self.files[uri]

    def read_or_none(self, uri, **kwargs):
        try:
            return self.read(uri)
        except ov.PilotError as exc:
            if exc.status == 404:
                return None
            raise

    def upload(self, fixture):
        ov.assert_synthetic(fixture, fixture_root=FIXTURES)
        return Path(fixture).name

    def add_resource(self, temp_file_id, target_uri, tags=None, wait=False, timeout=30):
        name = temp_file_id
        text = (FIXTURES / name).read_text(encoding="utf-8")
        root = target_uri.rstrip("/")
        self.files[f"{root}/{name}"] = text
        self.files[f"{root}/.abstract.md"] = "---\ndirectory: synthetic\n---\n"
        self.files[f"{root}/.overview.md"] = text
        self.dirs.add(root)
        self.dirs.add(self.run_root)
        return {"status": "success", "task_id": "fake-task", "root_uri": root}

    def wait_task(self, task_id, timeout=180, interval=2):
        return {"task_id": task_id, "status": "completed"}

    def find(self, query, target_uri=None, limit=5, **_kwargs):
        hits = self.find_hits(query, target_uri=target_uri, limit=limit)
        return {"resources": hits, "memories": [], "skills": [], "total": len(hits)}

    def find_hits(self, query, target_uri=None, limit=5, **_kwargs):
        tokens = [token for token in re.findall(r"[a-z0-9]+", query.lower()) if len(token) > 2]
        hits = []
        for uri, text in self.files.items():
            if target_uri and not uri.startswith(target_uri.rstrip("/") + "/"):
                continue
            lowered = text.lower()
            if not tokens or any(token in lowered for token in tokens):
                hits.append({"uri": uri, "score": 0.9, "level": 2, "context_type": "resource", "_bucket": "resources"})
        return hits[:limit]

    def write_text(self, uri, content, *, defer_processing=True, mode="replace", timeout=15):
        self.files[uri] = content
        if not defer_processing:
            root = uri.rsplit("/", 1)[0]
            self.files[f"{root}/.overview.md"] = content
            return {"status": "ok", "task_id": "fake-write-task"}
        return {"status": "ok"}

    def reindex(self, uri, *, mode="vectors_only", wait=True, timeout=60):
        return {"status": "completed", "failed_records": 0}

    def delete_resource(self, uri, *, recursive=True, wait=False, timeout=30):
        return self.delete(uri, recursive=recursive, wait=wait, timeout=timeout)

    def delete(self, uri, *, recursive=False, wait=False, timeout=20):
        if recursive:
            prefix = uri.rstrip("/") + "/"
            for key in list(self.files):
                if key == uri or key.startswith(prefix):
                    self.files.pop(key, None)
            for key in list(self.dirs):
                if key == uri or key.startswith(prefix):
                    self.dirs.discard(key)
        else:
            self.files.pop(uri, None)
        return {"status": "deleted"}

    def purge_run_root(self, timeout=30):
        self.delete(self.run_root, recursive=True)
        return {"status": "purged", "uri": self.run_root}


class OfflineAcceptance(acceptance.Acceptance):
    def fresh_query(self, query):
        return self.client.find_hits(query, target_uri=self.client.run_root, limit=5), "offline fake fresh session"


class AcceptanceOfflineTests(unittest.TestCase):
    def test_acceptance_passes_against_fake_client(self):
        old = os.environ.get("OV_PILOT_REPORT_DIR")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["OV_PILOT_REPORT_DIR"] = tmp
            try:
                driver = OfflineAcceptance(FakeClient(), deadline=5)
                report = driver.run()
                self.assertTrue(Path(report["report_json"]).exists())
                self.assertTrue(Path(report["report_md"]).exists())
            finally:
                if old is None:
                    os.environ.pop("OV_PILOT_REPORT_DIR", None)
                else:
                    os.environ["OV_PILOT_REPORT_DIR"] = old
        statuses = {item["name"]: item["status"] for item in report["checks"]}
        self.assertEqual(report["outcome"], "passed", statuses)
        for name in ("preflight", "baseline", "ingest", "retrieval", "provenance", "duplicate_write", "correction", "forget", "degradation", "cleanup"):
            self.assertEqual(statuses.get(name), acceptance.PASS, (name, statuses))


if __name__ == "__main__":
    unittest.main()
