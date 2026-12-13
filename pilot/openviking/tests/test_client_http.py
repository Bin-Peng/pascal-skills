"""Offline tests for the pilot HTTP client against a local stub server."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import ov_pilot as ov  # noqa: E402


class StubState:
    def __init__(self):
        self.requests: list[dict] = []
        self.slow_health = False
        self.task_calls = 0
        self.files = {"viking://resources/ns/run/project-facts.md": "SYNTHETIC-ONLY\nrelay 41 minutes\n"}


class Handler(BaseHTTPRequestHandler):
    server_version = "ov-pilot-stub"

    def log_message(self, *_args):
        pass

    @property
    def state(self) -> StubState:
        return self.server.state  # type: ignore[attr-defined]

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, method, body=None):
        self.state.requests.append(
            {"method": method, "path": self.path, "body": body}
        )

    def do_GET(self):  # noqa: N802
        self._record("GET")
        if self.path.startswith("/health"):
            if self.state.slow_health:
                time.sleep(5)
            self._send_json({"status": "ok", "healthy": True, "version": "0.5.8", "auth_mode": "dev"})
            return
        if self.path.startswith("/ready"):
            self._send_json({"status": "ready", "checks": {"embedding": "ok"}})
            return
        if self.path.startswith("/api/v1/system/status"):
            self._send_json({"status": "ok", "result": {"initialized": True, "user": "default"}})
            return
        if self.path.startswith("/api/v1/fs/stat"):
            self._send_json({"status": "ok", "result": {"uri": "viking://x", "isDir": False}})
            return
        if self.path.startswith("/api/v1/fs/ls"):
            self._send_json({"status": "ok", "result": ["viking://resources/ns/run/project-facts.md"]})
            return
        if self.path.startswith("/api/v1/fs/tree"):
            self._send_json(
                {
                    "status": "ok",
                    "result": [
                        {"uri": "viking://resources/ns/run/project-facts.md", "isDir": False},
                        {"uri": "viking://resources/ns/run/noise.md", "isDir": False},
                    ],
                }
            )
            return
        if self.path.startswith("/api/v1/content/read"):
            uri = self.path.split("uri=", 1)[1].split("&", 1)[0]
            from urllib.parse import unquote

            text = self.state.files.get(unquote(uri))
            if text is None:
                self._send_json({"status": "error", "error": "not found"}, status=404)
            else:
                self._send_json({"status": "ok", "result": text})
            return
        if self.path.startswith("/api/v1/tasks/"):
            self.state.task_calls += 1
            status = "running" if self.state.task_calls == 1 else "completed"
            self._send_json({"status": "ok", "result": {"task_id": "t1", "status": status}})
            return
        if self.path.startswith("/api/v1/debug/vector/count"):
            self._send_json({"status": "ok", "result": {"count": 42}})
            return
        self._send_json({"status": "ok", "result": {}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        body = None
        if self.path.startswith("/api/v1/resources/temp_upload"):
            body = raw.decode("utf-8", "replace")
        elif raw:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = raw.decode("utf-8", "replace")
        self._record("POST", body)
        if self.path.startswith("/api/v1/search/find") and self.state.slow_health:
            time.sleep(5)
        if self.path.startswith("/api/v1/resources/temp_upload"):
            if ov.SYNTHETIC_MARKER not in body:
                self._send_json({"status": "error", "error": "synthetic marker missing"}, status=400)
                return
            self._send_json({"status": "ok", "result": {"temp_file_id": "upload_test.md"}})
            return
        if self.path.startswith("/api/v1/resources"):
            self._send_json({"status": "ok", "result": {"status": "success", "task_id": "t1"}})
            return
        if self.path.startswith("/api/v1/search/find"):
            self._send_json(
                {
                    "status": "ok",
                    "result": {
                        "memories": [],
                        "resources": [
                            {
                                "uri": "viking://resources/ns/run/project-facts.md",
                                "score": 0.9,
                                "level": 2,
                                "context_type": "resource",
                            }
                        ],
                        "skills": [],
                        "total": 1,
                    },
                }
            )
            return
        if self.path.startswith("/api/v1/content/write"):
            self._send_json({"status": "ok", "result": {"status": "ok"}})
            return
        if self.path.startswith("/api/v1/content/reindex"):
            self._send_json({"status": "ok", "result": {"status": "completed", "failed_records": 0}})
            return
        self._send_json({"status": "ok", "result": {}})

    def do_DELETE(self):  # noqa: N802
        self._record("DELETE")
        self._send_json({"status": "ok", "result": {"status": "deleted"}})


class StubServer:
    def __init__(self):
        self.state = StubState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.state = self.state  # type: ignore[attr-defined]
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.stub = StubServer().__enter__()
        self.addCleanup(self.stub.__exit__)

    def test_disabled_client_is_inert(self):
        client = ov.PilotClient(base_url=self.stub.url, enabled=False, timeout=1)
        self.assertEqual(client.health()["status"], "disabled")
        with self.assertRaises(ov.PilotDisabled):
            client.find("anything")
        self.assertEqual(client._requests, 0)
        self.assertEqual(self.stub.state.requests, [])

    def test_health_and_find(self):
        client = ov.PilotClient(base_url=self.stub.url, enabled=True, timeout=2, run_id="run")
        health = client.health()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["version"], "0.5.8")
        self.assertEqual(client.ready()["status"], "ready")
        hits = client.find_hits("relay", target_uri=client.run_root)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["_bucket"], "resources")
        find_body = [r for r in self.stub.state.requests if r["path"].startswith("/api/v1/search/find")][0]["body"]
        self.assertEqual(find_body["target_uri"], client.run_root)

    def test_read_and_stat(self):
        client = ov.PilotClient(base_url=self.stub.url, enabled=True, timeout=2)
        uri = "viking://resources/ns/run/project-facts.md"
        self.assertIn("41 minutes", client.read(uri))
        self.assertFalse(client.stat(uri)["isDir"])

    def test_upload_add_and_wait_task(self):
        client = ov.PilotClient(base_url=self.stub.url, enabled=True, timeout=2, run_id="run")
        temp_id = client.upload(HERE / "fixtures" / "project-facts.md")
        self.assertEqual(temp_id, "upload_test.md")
        added = client.add_resource(temp_id, client.run_root, tags=["pilot=synthetic"])
        self.assertEqual(added["task_id"], "t1")
        task = client.wait_task("t1", timeout=3, interval=0.01)
        self.assertEqual(task["status"], "completed")
        upload = [r for r in self.stub.state.requests if "temp_upload" in r["path"]][0]["body"]
        self.assertIn("SYNTHETIC-ONLY", upload)
        add_body = [r for r in self.stub.state.requests if r["path"] == "/api/v1/resources"][0]["body"]
        self.assertEqual(add_body["tags"], ["pilot=synthetic"])
        self.assertFalse(add_body["wait"])

    def test_synthetic_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.md"
            good.write_text("SYNTHETIC-ONLY\nok\n", encoding="utf-8")
            bad = root / "bad.md"
            bad.write_text("real content\n", encoding="utf-8")
            outside = root.parent / "outside-ov-pilot.md"
            outside.write_text("SYNTHETIC-ONLY\n", encoding="utf-8")
            try:
                self.assertIn("SYNTHETIC-ONLY", ov.assert_synthetic(good, fixture_root=root))
                with self.assertRaises(ov.PilotError):
                    ov.assert_synthetic(bad, fixture_root=root)
                with self.assertRaises(ov.PilotError):
                    ov.assert_synthetic(outside, fixture_root=root)
            finally:
                outside.unlink(missing_ok=True)

    def test_unavailable_is_bounded(self):
        self.stub.state.slow_health = True
        client = ov.PilotClient(base_url=self.stub.url, enabled=True, timeout=0.4)
        started = time.monotonic()
        health = client.health()
        elapsed = time.monotonic() - started
        self.assertEqual(health["status"], "degraded")
        self.assertLess(elapsed, 2.5)
        started = time.monotonic()
        with self.assertRaises(ov.PilotUnavailable):
            client.find("anything")
        self.assertLess(time.monotonic() - started, 2.5)


if __name__ == "__main__":
    unittest.main()
