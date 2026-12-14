#!/usr/bin/env python3
"""Offline tests for the per-bot memory adapter (no OpenViking, no Orca).

Run with the pilot venv, which supplies the MCP package:

    "$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" -m unittest discover -s pilot/openviking/bots/tests -v
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import memory_adapter as adapter  # noqa: E402

BOT_A = "11111111-1111-4111-8111-111111111111"
BOT_B = "22222222-2222-4222-8222-222222222222"
TOKEN_A = "A" * 43
TOKEN_B = "B" * 43


class FakeClient:
    def __init__(self) -> None:
        self.find_calls: list[dict] = []
        self.read_calls: list[dict] = []
        self.write_calls: list[dict] = []
        self.health_calls = 0

    def find(self, *, query, scope, limit):
        self.find_calls.append({"query": query, "scope": scope, "limit": limit})
        return {
            "resources": [
                {
                    "uri": f"{scope}/own.md",
                    "score": 0.91,
                    "abstract": "own hit",
                    "context_type": "resource",
                },
                {
                    "uri": "viking://resources/orca-bot-memory/other-bot/leak.md",
                    "score": 0.99,
                    "abstract": "must be filtered",
                    "context_type": "resource",
                },
            ],
            "memories": [],
            "total": 2,
        }

    def read(self, *, uri):
        self.read_calls.append({"uri": uri})
        return "SYNTHETIC-ONLY read body"

    def write(self, *, uri, content, tags):
        self.write_calls.append({"uri": uri, "content": content, "tags": tags})
        return {
            "uri": uri,
            "task_id": "task-1",
            "semantic_status": "skipped",
            "vector_status": "queued",
        }

    def health(self, timeout_seconds=1.5):
        self.health_calls += 1
        return {"status": "ok", "version": "0.5.8"}


def make_config() -> adapter.AdapterConfig:
    principals = (
        adapter.Principal(BOT_A, "Bot A", adapter._scope_for_bot(BOT_A), adapter._sha256_hex(TOKEN_A)),
        adapter.Principal(BOT_B, "Bot B", adapter._scope_for_bot(BOT_B), adapter._sha256_hex(TOKEN_B)),
    )
    return adapter.AdapterConfig(
        host="127.0.0.1",
        port=19347,
        base_url="http://127.0.0.1:19345",
        timeout_seconds=8,
        default_limit=6,
        max_content_chars=8000,
        max_read_chars=20000,
        proposal_ttl_seconds=600,
        principals=principals,
    )


class ScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_config()
        self.client = FakeClient()
        self.memory = adapter.BotMemory(self.config.principals[0], self.client, self.config)

    def test_own_uri_allowed(self) -> None:
        uri = f"{self.memory.scope}/memory.md"
        self.assertEqual(self.memory.validate_uri(uri), uri)
        self.assertTrue(self.memory.in_scope(uri))

    def test_cross_bot_uri_denied(self) -> None:
        other = f"{adapter._scope_for_bot(BOT_B)}/secret.md"
        with self.assertRaises(adapter.ScopeDenied):
            self.memory.read(other)
        self.assertEqual(self.client.read_calls, [])

    def test_traversal_and_encoding_denied(self) -> None:
        bad = [
            f"{self.memory.scope}/../{BOT_B}/secret.md",
            f"{self.memory.scope}/%2e%2e/{BOT_B}/secret.md",
            f"{self.memory.scope}/%252e%252e/{BOT_B}/secret.md",
            f"{self.memory.scope}//secret.md",
            "viking://resources/other/secret.md",
            f"{self.memory.scope}/bad\\path.md",
        ]
        for uri in bad:
            with self.subTest(uri=uri):
                with self.assertRaises(adapter.ScopeDenied):
                    self.memory.validate_uri(uri)

    def test_find_forces_scope_and_filters(self) -> None:
        result = self.memory.find("nimbus window", 5)
        self.assertEqual(self.client.find_calls[0]["scope"], self.memory.scope)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["matches"][0]["uri"], f"{self.memory.scope}/own.md")

    def test_read_own(self) -> None:
        result = self.memory.read(f"{self.memory.scope}/memory.md")
        self.assertEqual(result["content"], "SYNTHETIC-ONLY read body")
        self.assertFalse(result["truncated"])


class WriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_config()
        self.client = FakeClient()
        self.memory_a = adapter.BotMemory(self.config.principals[0], self.client, self.config)
        self.memory_b = adapter.BotMemory(self.config.principals[1], self.client, self.config)

    def test_commit_requires_proposal(self) -> None:
        with self.assertRaises(adapter.ProposalError):
            self.memory_a.commit("nope", True)
        self.assertEqual(self.client.write_calls, [])

    def test_commit_requires_confirmation(self) -> None:
        proposal = self.memory_a.propose("Nimbus", "The relay window is 23 minutes.")
        with self.assertRaises(adapter.ProposalError):
            self.memory_a.commit(proposal["proposal_id"], False)
        self.assertEqual(self.client.write_calls, [])

    def test_proposal_is_bot_bound(self) -> None:
        proposal = self.memory_a.propose("Nimbus", "The relay window is 23 minutes.")
        with self.assertRaises(adapter.ProposalError):
            self.memory_b.commit(proposal["proposal_id"], True)
        self.assertEqual(self.client.write_calls, [])

    def test_commit_writes_only_own_scope_with_vectors_only_tags(self) -> None:
        proposal = self.memory_a.propose("Nimbus", "The relay window is 23 minutes.")
        result = self.memory_a.commit(proposal["proposal_id"], True)
        self.assertEqual(result["status"], "written")
        call = self.client.write_calls[0]
        self.assertTrue(call["uri"].startswith(self.memory_a.scope + "/memory-"))
        self.assertIn(f"bot={BOT_A}", call["tags"])
        self.assertIn("origin=explicit", call["tags"])
        self.assertIn("confirmed=true", call["tags"])
        self.assertIn("confirmed=true", call["content"])

    def test_secret_content_refused(self) -> None:
        with self.assertRaises(adapter.RefusedContent):
            self.memory_a.propose("credential", "api_key = sk-synthetic-placeholder-not-real")
        with self.assertRaises(adapter.RefusedContent):
            self.memory_a.propose("credential", "password: synthetic-placeholder-not-real")

    def test_expired_proposal_refused(self) -> None:
        self.memory_a.config = adapter.AdapterConfig(
            **{**self.config.__dict__, "proposal_ttl_seconds": 60}
        )
        proposal = self.memory_a.propose("Nimbus", "The relay window is 23 minutes.")
        with self.memory_a._lock:
            self.memory_a._proposals[proposal["proposal_id"]].expires_at = 0
        with self.assertRaises(adapter.ProposalError):
            self.memory_a.commit(proposal["proposal_id"], True)


class AuthTests(unittest.TestCase):
    def test_token_maps_to_exactly_one_scope(self) -> None:
        config = make_config()
        client = FakeClient()
        app = adapter.TokenScopedApp(inner=None, config=config, client=client)
        self.assertEqual(app.principal_for_token(TOKEN_A).principal.bot_id, BOT_A)
        self.assertEqual(app.principal_for_token(TOKEN_B).principal.bot_id, BOT_B)
        self.assertIsNone(app.principal_for_token("C" * 43))
        self.assertIsNone(app.principal_for_token("short"))

    def test_config_rejects_non_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "listen": {"host": "0.0.0.0", "port": 19347},
                        "principals": [
                            {
                                "bot_id": BOT_A,
                                "name": "A",
                                "scope": adapter._scope_for_bot(BOT_A),
                                "token_sha256": adapter._sha256_hex(TOKEN_A),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(adapter.ConfigError):
                adapter.load_config(path)

    def test_config_loads_0600_api_key_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "backend-api-key"
            key.write_text("A" * 64 + "\n", encoding="utf-8")
            key.chmod(0o600)
            path = root / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "listen": {"host": "127.0.0.1", "port": 19347},
                        "openviking": {
                            "base_url": "http://127.0.0.1:19345",
                            "api_key_file": str(key),
                        },
                        "principals": [
                            {
                                "bot_id": BOT_A,
                                "name": "A",
                                "scope": adapter._scope_for_bot(BOT_A),
                                "token_sha256": adapter._sha256_hex(TOKEN_A),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            config = adapter.load_config(path)
            self.assertEqual(config.api_key, "A" * 64)
            key.chmod(0o644)
            with self.assertRaises(adapter.ConfigError):
                adapter.load_config(path)

    def test_config_rejects_scope_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "listen": {"host": "127.0.0.1", "port": 19347},
                        "principals": [
                            {
                                "bot_id": BOT_A,
                                "name": "A",
                                "scope": adapter._scope_for_bot(BOT_B),
                                "token_sha256": adapter._sha256_hex(TOKEN_A),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(adapter.ConfigError):
                adapter.load_config(path)


class ToolSurfaceTests(unittest.TestCase):
    def test_tools_are_only_recall_and_explicit_write(self) -> None:
        tools = asyncio.run(adapter.MCP.list_tools())
        names = {tool.name for tool in tools}
        self.assertEqual(names, {"memory_find", "memory_read", "memory_propose", "memory_commit"})
        for forbidden in ("write", "remember", "forget", "add_resource", "set_acl"):
            self.assertNotIn(forbidden, names)


if __name__ == "__main__":
    unittest.main()
