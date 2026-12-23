import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import skill_assets as assets  # noqa: E402
import skill_ops as ops  # noqa: E402

SPEC = importlib.util.spec_from_file_location("skill_browser_under_test", SCRIPT_DIR / "skill-browser.py")
skill_browser = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(skill_browser)

FAKE_SECRET = "fixture-secret-never-display"
FAKE_USERINFO = f"http://{FAKE_SECRET}:{FAKE_SECRET}@example.test/repo"
FAKE_ENV_VALUE = "fixture-env-secret-123"
FAKE_HEADER_VALUE = "fixture-header-secret-456"


def write_skill(
    directory: Path,
    name: str,
    *,
    description: str | None = None,
    include_name: bool = True,
    include_frontmatter: bool = True,
    metadata_version: str | None = None,
    metadata_requires: list[str] | None = None,
) -> Path:
    target = directory / name
    target.mkdir(parents=True, exist_ok=True)
    lines = []
    if include_frontmatter:
        lines.append("---")
        if include_name:
            lines.append(f"name: {name}")
        if description is not None:
            lines.append(f"description: {description}")
        if metadata_version is not None or metadata_requires:
            lines.append("metadata:")
            if metadata_version is not None:
                lines.append(f'  version: "{metadata_version}"')
            if metadata_requires:
                lines.append("  requires:")
                lines.extend(f"    - {item}" for item in metadata_requires)
        lines.append("---")
    lines.append(f"# {name}")
    lines.append("Fixture body")
    (target / "SKILL.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


class FixtureHome:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.pool = self.home / ".agents/skills"
        self.registry = self.home / ".agents/skill-audit.json"
        self.market_index = self.home / ".agents/skill-market/index.json"
        self.market_cache = self.home / ".agents/skill-market/cache"
        self.market_cache.mkdir(parents=True)
        self.source_dir = self.home / "archive/skills"
        self.source_dir.mkdir(parents=True)
        self.project_one = self.home / "work/project-one"
        self.project_two = self.home / "work/project-two"
        self.project_one.mkdir(parents=True)
        self.project_two.mkdir(parents=True)
        for category in ("external", "general", "scenario", "learned"):
            (self.pool / category).mkdir(parents=True)

    def cleanup(self):
        self.tmp.cleanup()

    def make_base(self):
        write_skill(self.pool / "external", "alpha")
        write_skill(self.pool / "general", "beta", description="general skill")
        write_skill(self.pool / "scenario", "gamma")
        write_skill(self.pool / "learned", "delta")
        write_skill(self.source_dir, "alpha")
        write_skill(self.source_dir, "source-only")
        write_skill(self.home / ".orca/bots/ai/skills", "bot-private")
        write_skill(self.home / ".orca/bots/other/skills", "bot-other")
        write_skill(self.project_one / ".agents/skills", "project-one-skill")
        write_skill(self.project_two / ".agents/skills", "project-two-skill")
        # Same real path through a client projection: must merge into one Asset.
        claude = self.home / ".claude/skills"
        claude.mkdir(parents=True)
        os.symlink(self.pool / "general/beta", claude / "beta")
        codex = self.home / ".codex/skills"
        codex.mkdir(parents=True)
        os.symlink(self.pool / "general/beta", codex / "beta")
        os.symlink(self.project_one / ".agents/skills/project-one-skill", codex / "project-one-skill")
        # Broken projection.
        os.symlink(self.home / "does-not-exist", codex / "dangling-skill")
        # Pi, DSH, OpenCode roots should all be discovered (even when empty).
        for rel in (".pi/agent/skills", ".dsh/skills", ".config/opencode/skills"):
            (self.home / rel).mkdir(parents=True)
        os.symlink(self.pool / "external/alpha", self.home / ".pi/agent/skills/alpha")
        os.symlink(self.pool / "scenario/gamma", self.home / ".dsh/skills/gamma")
        os.symlink(self.pool / "learned/delta", self.home / ".config/opencode/skills/delta")
        # Missing frontmatter and missing SKILL.md cases.
        write_skill(self.pool / "general", "no-frontmatter", include_frontmatter=False)
        (self.pool / "general/missing-skill-md").mkdir()
        # Top-level known exception points to a distinct body (like the real
        # ego lite bundle), so the merged asset is named ego-browser.
        ego_target = self.home / "external-app/ego-skills/ego-browser"
        write_skill(ego_target.parent, "ego-browser")
        os.symlink(ego_target, self.pool / "ego-browser")
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(
            json.dumps(
                {
                    "sources": [str(self.source_dir)],
                    "projects": [str(self.project_one), str(self.project_two), str(self.home / "missing-project")],
                }
            ),
            encoding="utf-8",
        )
        self.market_index.parent.mkdir(parents=True, exist_ok=True)
        self.market_index.write_text(
            json.dumps(
                {
                    "version": 1,
                    "skills": {
                        str(self.pool / "general/beta"): {
                            "name": "beta",
                            "layer": "public",
                            "category": "general",
                            "path": str(self.pool / "general/beta"),
                            "commit": "abcdef1234567890",
                            "source": {
                                "provider": "skills.sh",
                                "repo": "acme/skills",
                                "skill_id": "beta",
                                "source_url": FAKE_USERINFO + "?token=" + FAKE_SECRET + "#" + FAKE_SECRET,
                            },
                            "installed_at": "2026-12-22T10:00:00+0700",
                        },
                        str(self.home / "missing-market-skill"): {
                            "name": "missing-market-skill",
                            "layer": "project",
                            "project": str(self.project_two),
                            "path": str(self.home / "missing-market-skill"),
                            "source": {"provider": "skills.sh", "repo": "acme/skills", "skill_id": "missing"},
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.market_cache / "skills-sh-all-time.json").write_text(
            json.dumps(
                {
                    "fetched_at": "2026-12-22T13:30:12+0700",
                    "data": {
                        "provider": "skills.sh",
                        "view": "all-time",
                        "count": 568,
                        "items": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.market_cache / "anthropics-abc123def456.json").write_text(
            json.dumps({"commit": "abc123def4567890", "descriptions": {"pdf": {"description": "demo"}}}),
            encoding="utf-8",
        )

    def make_phase2_configs(self):
        codex_dir = self.home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        (codex_dir / "config.toml").write_text(
            "\n".join(
                [
                    "[mcp_servers.local_stdio]",
                    'command = "node"',
                    'args = ["server.js"]',
                    "enabled = true",
                    "",
                    "[mcp_servers.remote_http]",
                    'url = "https://user:pass@mcp.example.test/sse?token=secret#frag"',
                    "enabled = false",
                    "",
                    "[mcp_servers.env_mcp]",
                    'url = "https://mcp2.example.test/api"',
                    'http_headers = { Authorization = "Bearer ' + FAKE_HEADER_VALUE + '" }',
                    "",
                    "[plugins]",
                    'demo-plugin = { enabled = true }',
                    'disabled-plugin = { enabled = false }',
                    "",
                    "[hooks.state]",
                    '"/tmp/hooks.json:pre_tool_use:0:0" = { enabled = true, trusted_hash = "sha256:deadbeef" }',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (codex_dir / "hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "claude-hook.sh --token=" + FAKE_SECRET,
                                    }
                                ]
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        # Claude configs: project MCP + hooks + plugin settings + installed plugins
        (self.home / ".claude").mkdir(parents=True, exist_ok=True)
        (self.home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "remote_http": {"url": "https://user:pass@mcp.example.test/sse?token=secret"},
                        "local_stdio": {"command": "python3", "args": ["-m", "server"], "env": {"API_TOKEN": FAKE_SECRET}},
                    },
                    "projects": {
                        str(self.project_one): {
                            "mcpServers": {
                                "project_probe": {"url": "https://probe.example.test/mcp"},
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.home / ".claude/settings.json").write_text(
            json.dumps(
                {
                    "enabledPlugins": {"demo@market": True, "off@market": False},
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [{"type": "command", "command": "sh /tmp/claude-hook.sh " + FAKE_SECRET}],
                            }
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        plugins_dir = self.home / ".claude/plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        installed_plugin = self.home / "fixtures/plugins/demo"
        installed_plugin.mkdir(parents=True, exist_ok=True)
        (plugins_dir / "installed_plugins.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plugins": {
                        "demo@market": [
                            {
                                "scope": "user",
                                "installPath": str(installed_plugin),
                                "version": "1.2.3",
                            }
                        ],
                        "missing@market": [
                            {
                                "scope": "user",
                                "installPath": str(self.home / "does-not-exist-plugin"),
                                "version": "0.1",
                            }
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        # Pi MCP
        pi_dir = self.home / ".pi/agent"
        pi_dir.mkdir(parents=True, exist_ok=True)
        (pi_dir / "mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "pi_http": {"url": "https://pi.example.test/mcp", "headers": {"Authorization": FAKE_HEADER_VALUE}},
                        "pi_stdio": {"command": "node", "args": ["mcp.js"]},
                    }
                }
            ),
            encoding="utf-8",
        )
        # OpenCode MCP + plugins dir
        oc_dir = self.home / ".config/opencode"
        oc_dir.mkdir(parents=True, exist_ok=True)
        (oc_dir / "opencode.json").write_text(
            json.dumps(
                {
                    "mcp": {
                        "oc_remote": {"type": "remote", "url": "https://oc.example.test/mcp", "enabled": True},
                        "oc_local": {"type": "local", "command": ["node", "srv.js"], "enabled": False},
                    }
                }
            ),
            encoding="utf-8",
        )
        oc_plugins = oc_dir / "plugins"
        oc_plugins.mkdir(parents=True, exist_ok=True)
        (oc_plugins / "oc-plugin.js").write_text("// fixture plugin\n", encoding="utf-8")
        (oc_plugins / "oc-plugin-dir").mkdir()
        # DSH profile with plugin declarations
        dsh_profile = self.home / ".dsh/profiles/acp"
        dsh_profile.mkdir(parents=True, exist_ok=True)
        (dsh_profile / "cordis.patch.yml").write_text(
            "plugins:\n  - '@deepseek-ai/dsh-tool-fs'\n  - '@deepseek-ai/dsh-tool-bash'\n",
            encoding="utf-8",
        )
        # A CLI fixture on PATH under the test home.
        bin_dir = self.home / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        fake_cli = bin_dir / "fixture-cli"
        fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_cli.chmod(0o755)
        self.command_path = str(bin_dir)

    def scan(self, **kwargs):
        return assets.scan_inventory(
            home=self.home,
            pool=self.pool,
            registry_path=self.registry,
            market_index_path=self.market_index,
            market_cache_path=self.market_cache,
            **kwargs,
        )


def snapshot_tree(root: Path) -> dict[str, tuple[str, float, int]]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            result[str(path.relative_to(root))] = ("symlink", os.readlink(path), 0)
        elif path.is_file():
            stat = path.stat()
            result[str(path.relative_to(root))] = ("file", stat.st_size, int(stat.st_mtime_ns))
        elif path.is_dir():
            result[str(path.relative_to(root))] = ("dir", 0, 0)
    return result


class UnifiedReadOnlyScanTests(unittest.TestCase):
    def setUp(self):
        self.fixture = FixtureHome()
        self.fixture.make_base()

    def tearDown(self):
        self.fixture.cleanup()

    def test_fixed_fixture_layers_projects_clients_and_health(self):
        before = snapshot_tree(self.fixture.home)
        result = self.fixture.scan()
        after = snapshot_tree(self.fixture.home)
        self.assertEqual(before, after, "read-only scan must not modify scanned files or mtimes")

        data = result.to_dict()
        self.assertEqual(len(data["layers"]["public"]), 6)
        self.assertEqual(len(data["layers"]["toplevel"]), 1)
        self.assertEqual(len(data["layers"]["bot"]), 2)
        self.assertEqual(len(data["layers"]["project"]), 2)
        self.assertTrue(data["diagnostics"]["network_used"] is False)
        self.assertTrue(data["diagnostics"]["write_performed"] is False)
        self.assertTrue(data["diagnostics"]["rust_required"] is False)

        # Every client root is represented.
        client_paths = {c["client"] for c in data["clients"]}
        self.assertEqual(
            client_paths,
            {
                "~/.claude/skills",
                "~/.codex/skills",
                "~/.pi/agent/skills",
                "~/.dsh/skills",
                "~/.config/opencode/skills",
            },
        )
        self.assertEqual(data["stats"]["clients"], 5)
        self.assertGreaterEqual(data["stats"]["client_entries"], 7)

        by_name = {}
        for item in data["assets"]:
            by_name.setdefault(item["name"], []).append(item)

        # Two projections to the same real path merge into one Asset with both agents.
        beta_assets = by_name["beta"]
        self.assertEqual(len(beta_assets), 1)
        self.assertEqual(beta_assets[0]["agents"], ["claude", "codex"])
        self.assertEqual(len(beta_assets[0]["referenced_by"]), 2)

        # Project projection merges into project body.
        proj = by_name["project-one-skill"][0]
        self.assertEqual(proj["agents"], ["codex"])

        # Broken projection is a stand-alone asset with an error-level finding.
        dangling = by_name["dangling-skill"][0]
        self.assertEqual(dangling["enabled"], False)
        self.assertTrue(any(h["category"] == "broken_symlink" and h["severity"] == "error" for h in dangling["health"]))

        # Missing SKILL.md and missing frontmatter are identified.
        no_md = by_name["missing-skill-md"][0]
        self.assertTrue(any(h["category"] == "missing_metadata" for h in no_md["health"]))
        no_fm = by_name["no-frontmatter"][0]
        self.assertTrue(any(h["category"] == "missing_metadata" for h in no_fm["health"]))

        # Known exception is reported but not treated as an anomaly error.
        # The top-level entry points to an external body and remains visible.
        ego = next(item for item in by_name["ego-browser"] if item["is_known_exception"])
        self.assertTrue(ego["is_known_exception"])
        self.assertEqual(len(ego["occurrences"]), 1)
        self.assertTrue(any(h["category"] == "known_exception" for h in ego["health"]))
        self.assertTrue(any(h["category"] == "upstream_external" for h in ego["health"]))

        # All local roots and registry entries surface as sources.
        source_by_id = {s["id"]: s for s in data["sources"]}
        self.assertEqual(source_by_id["pool-root:0"]["category"], "local_source")
        self.assertEqual(source_by_id["bot-root:0"]["skill_count"], 1)
        self.assertEqual(source_by_id["registry-project:0"]["category"], "project_root")
        self.assertEqual(source_by_id["registry-project:0"]["skill_count"], 1)
        self.assertEqual(source_by_id["registry-project:2"]["status"], "missing")
        self.assertEqual(source_by_id["provider:anthropics"]["skill_count"], 1)
        self.assertEqual(source_by_id["provider:skills.sh:all-time"]["skill_count"], 568)

        # Market provenance is attached to the matching asset.
        beta = beta_assets[0]
        self.assertEqual(beta["source"], "skills.sh / acme/skills / beta")
        self.assertEqual(beta["source_version"], "abcdef1234567890")
        self.assertEqual(beta["origin_scope"], "public")

    def test_url_redaction_and_no_secret_in_model_or_export(self):
        result = self.fixture.scan()
        data = result.to_dict()
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(FAKE_SECRET, serialized)
        self.assertNotIn("token=", serialized)

        market_sources = [s for s in data["sources"] if s["category"] == "market_index"]
        indexed = next(s for s in market_sources if s["name"] == "beta")
        self.assertTrue(indexed["redacted"])
        self.assertTrue(indexed["has_userinfo"])
        self.assertEqual(indexed["address"], "http://example.test/repo")
        self.assertTrue(any("userinfo" in note for note in indexed["redactions"]))
        self.assertIn("query/fragment omitted", indexed["detail"] or "")

        page = skill_browser.render_page("fixture-token")
        export = skill_browser.render_export(data)
        self.assertNotIn(FAKE_SECRET, page)
        self.assertNotIn(FAKE_SECRET, export)
        self.assertIn("data-tab=\"assets\"", export)
        self.assertIn("data-tab=\"sources\"", export)

    def test_sanitize_url_variants_never_echo_sensitive_parts(self):
        raw = "https://user:pass@[2001:db8::1]:8443/org/repo?token=abc#frag"
        clean = assets.sanitize_url(raw)
        self.assertTrue(clean["ok"])
        self.assertTrue(clean["had_userinfo"])
        self.assertTrue(clean["had_query"])
        self.assertTrue(clean["had_fragment"])
        self.assertNotIn("user", clean["display"])
        self.assertNotIn("pass", clean["display"])
        self.assertNotIn("token", clean["display"])
        self.assertNotIn("frag", clean["display"])
        self.assertIn("[2001:db8::1]", clean["display"])
        self.assertEqual(clean["display"], "https://[2001:db8::1]:8443/org/repo")
        invalid = assets.sanitize_url("https://user:pass@host:notaport/path?x=1")
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["display"], "(invalid URL)")
        self.assertNotIn("pass", json.dumps(invalid))

    def test_http_access_log_redacts_userinfo_and_token_query(self):
        class FakeServer:
            token = "x"

        handler = object.__new__(skill_browser.Handler)
        handler.address_string = lambda: "127.0.0.1"
        handler.server = FakeServer()
        captured = []
        original = skill_browser.sys.stderr.write
        skill_browser.sys.stderr.write = captured.append
        try:
            handler.log_message("GET /x?token=%s HTTP/1.1", FAKE_SECRET)
            handler.log_message("GET %s HTTP/1.1", "https://" + FAKE_SECRET + ":" + FAKE_SECRET + "@example.test/a?api_key=" + FAKE_SECRET)
        finally:
            skill_browser.sys.stderr.write = original
        text = "".join(captured)
        self.assertNotIn(FAKE_SECRET, text)
        self.assertIn("[redacted]", text)

    def test_missing_or_corrupted_registry_degrades_without_crash(self):
        self.fixture.registry.write_text("{not json", encoding="utf-8")
        self.fixture.market_index.write_text("[]", encoding="utf-8")
        result = self.fixture.scan().to_dict()
        self.assertFalse(result["registry"]["ok"])
        self.assertTrue(result["warnings"])
        # Public/bot layers still scan.
        self.assertEqual(len(result["layers"]["public"]), 6)
        self.assertEqual(len(result["layers"]["bot"]), 2)
        self.assertEqual(result["registry"]["projects"], [])
        # No raw malformed JSON echoed into warnings.
        self.assertNotIn("{not json", " ".join(result["warnings"]))

        self.fixture.registry.unlink()
        self.fixture.market_index.unlink()
        missing = self.fixture.scan().to_dict()
        self.assertFalse(missing["registry"]["ok"])
        self.assertTrue(any("missing" in w for w in missing["warnings"]))

    def test_provider_and_adapter_capability_contract(self):
        data = self.fixture.scan().to_dict()
        provider_ids = {p["id"] for p in data["providers"]}
        self.assertIn("pascal_local", provider_ids)
        self.assertIn("skills.sh", provider_ids)
        self.assertIn("anthropics", provider_ids)
        adapters = {a["id"]: a for a in data["adapters"]}
        self.assertEqual(set(adapters), {"skill", "mcp", "plugin", "hook", "cli"})
        for supported in ("skill", "mcp", "plugin", "hook", "cli"):
            self.assertTrue(adapters[supported]["capabilities"]["discover"])
            self.assertTrue(adapters[supported]["capabilities"]["supported"])
            self.assertFalse(adapters[supported]["capabilities"]["supports_write"])

        local = assets.PascalLocalProvider()
        self.assertTrue(local.supports("browse"))
        self.assertFalse(local.supports("download_plan"))
        skill_adapter = assets.SkillAdapter()
        self.assertFalse(skill_adapter.supports_write())
        self.assertFalse(skill_adapter.plan_install({})["supported"])
        self.assertEqual(skill_adapter.apply({})["supported"], False)

    def test_frontmatter_metadata_version_and_requires_are_parsed(self):
        write_skill(
            self.fixture.pool / "general",
            "metadata-rich",
            metadata_version="2.3",
            metadata_requires=["fixture-dep", "fixture-cli"],
        )
        data = self.fixture.scan().to_dict()
        asset = next(item for item in data["assets"] if item["name"] == "metadata-rich")
        self.assertEqual(asset["version"], "2.3")
        self.assertEqual(asset["update_status"], "version_recorded")
        self.assertEqual(asset["permissions"], ["fixture-dep", "fixture-cli"])

    def test_filter_contract_and_duplicate_same_name_not_merged(self):
        write_skill(self.fixture.pool / "general", "alpha")
        write_skill(self.fixture.home / ".orca/bots/ai/skills", "alpha")
        data = self.fixture.scan().to_dict()
        alphas = [a for a in data["assets"] if a["name"] == "alpha"]
        # Public + bot are different real paths; never auto-merged.
        self.assertGreaterEqual(len(alphas), 2)
        self.assertTrue(all(a["duplicate_name"] for a in alphas))
        filtered = assets.filter_assets(data["assets"], query="alpha", asset_type="skill", layer="public")
        self.assertTrue(filtered)
        self.assertTrue(all(item["type"] == "skill" and item["layer"] == "public" for item in filtered))
        errors = assets.filter_assets(data["assets"], status="error")
        self.assertTrue(any(item["name"] == "dangling-skill" for item in errors))
        agent_filtered = assets.filter_assets(data["assets"], agent="codex")
        self.assertTrue(agent_filtered)

    def test_same_real_path_and_source_merges_with_occurrences(self):
        # A body reachable both as a category directory and a project projection
        # (with the same source attribution) collapses into one unified asset.
        shared = write_skill(self.fixture.pool / "general", "shared-body")
        codex = self.fixture.home / ".codex/skills"
        os.symlink(shared, codex / "shared-body")
        data = self.fixture.scan().to_dict()
        hits = [a for a in data["assets"] if a["name"] == "shared-body"]
        self.assertEqual(len(hits), 1)
        self.assertGreaterEqual(len(hits[0]["occurrences"]), 1)
        self.assertEqual(sorted(hits[0]["agents"]), ["codex"])

    def test_symlinked_skill_md_is_not_followed(self):
        target = self.fixture.pool / "external/alpha/SKILL.md"
        target.unlink()
        outside = self.fixture.home / "outside-secret.md"
        outside.write_text("---\nname: alpha\ndescription: OUTSIDE-CONTENT\n---\n", encoding="utf-8")
        os.symlink(outside, target)
        data = self.fixture.scan().to_dict()
        alpha = next(a for a in data["assets"] if a["name"] == "alpha" and a["layer"] == "public")
        self.assertFalse(alpha["has_skill_md"])
        self.assertNotIn("OUTSIDE-CONTENT", json.dumps(data, ensure_ascii=False))

    def test_asset_api_filters_and_sources_api(self):
        # Point the browser module's inventory at the fixture.
        original = skill_browser.assets_scan.scan_all
        skill_browser.assets_scan.scan_all = lambda **kwargs: self.fixture.scan().to_dict()
        skill_browser.invalidate_inventory()
        try:
            code, payload = skill_browser.assets_api({"type": ["skill"], "layer": ["public"], "q": ["beta"]})
            self.assertEqual(code, 200)
            self.assertTrue(all(item["layer"] == "public" and item["type"] == "skill" for item in payload["items"]))
            self.assertTrue(any(item["name"] == "beta" for item in payload["items"]))
            code, source_payload = skill_browser.sources_api({"category": ["market_index"]})
            self.assertEqual(code, 200)
            self.assertTrue(source_payload["items"])
            self.assertTrue(all(item["category"] == "market_index" for item in source_payload["items"]))
            self.assertNotIn(FAKE_SECRET, json.dumps(source_payload, ensure_ascii=False))
        finally:
            skill_browser.assets_scan.scan_all = original
            skill_browser.invalidate_inventory()

    def test_cli_export_is_read_only_and_contains_redacted_inventory(self):
        result = self.fixture.scan().to_dict()
        before = snapshot_tree(self.fixture.home)
        export_path = self.fixture.home.parent / "export-fixture.html"
        html = skill_browser.render_export(result)
        export_path.write_text(html, encoding="utf-8")
        after = snapshot_tree(self.fixture.home)
        self.assertEqual(before, after, "static export must not write scanned directories")
        self.assertNotIn(FAKE_SECRET, html)
        self.assertIn('"schema_version": 1', html)
        self.assertIn('"sources"', html)
        self.assertIn('"assets"', html)

    def test_asset_page_layout_resizers_and_persistence_hooks_are_present(self):
        page = skill_browser.render_page("fixture-token")
        export = skill_browser.render_export(self.fixture.scan().to_dict())
        for html in (page, export):
            self.assertIn('id="navSplitter"', html)
            self.assertIn('id="detailSplitter"', html)
            self.assertIn('id="assetHeadWrap"', html)
            self.assertIn('id="assetHead"', html)
            self.assertEqual(html.count('class="col-resizer"'), 6)
            self.assertIn("const LAYOUT_KEY = 'skill-browser-layout'", html)
            self.assertIn("localStorage.setItem(LAYOUT_KEY", html)
            self.assertIn("grid-template-columns:var(--nav-width,230px) 6px minmax(0,1fr) 6px var(--detail-width,430px)", html)
            self.assertIn("--asset-cols", html)
            self.assertIn("overflow:auto", html)
            self.assertIn('role="separator"', html)
            self.assertIn("addEventListener('pointerdown'", html)
            self.assertIn("bindPanelSplitter", html)
            self.assertIn("bindColumnResizers", html)
            self.assertIn("bindBodyColumnResizers", html)
            self.assertIn("body-col-resizer", html)
            self.assertIn("syncAssetHeadScroll", html)

    def test_translation_provider_is_explicitly_unavailable_without_language_pack(self):
        code, status = skill_browser.translation_status_api()
        self.assertEqual(code, 200)
        self.assertFalse(status["available"])
        self.assertEqual(status["status"], "unavailable")
        self.assertIn("language_pack", status["error_code"])
        self.assertTrue(status["read_only"])
        code, result = skill_browser.translation_api({"asset": ["fixture-skill"]})
        self.assertEqual(code, 200)
        self.assertTrue(result["requested"])
        self.assertNotIn("fixture", json.dumps(result.get("translation"), ensure_ascii=False))
        page = skill_browser.render_page("fixture-token")
        self.assertIn("自动翻译 / 翻译补充", page)
        self.assertIn("/api/translation/status", page)


class Phase2AdapterTests(unittest.TestCase):
    def setUp(self):
        self.fixture = FixtureHome()
        self.fixture.make_base()
        self.fixture.make_phase2_configs()
        self.original_path = os.environ.get("PATH", "")

    def tearDown(self):
        os.environ["PATH"] = self.original_path
        self.fixture.cleanup()

    def scan_phase2(self):
        os.environ["PATH"] = self.fixture.command_path + os.pathsep + self.original_path
        return self.fixture.scan().to_dict()

    def test_phase2_discovers_all_five_asset_types_and_counts(self):
        data = self.scan_phase2()
        self.assertEqual(set(data["stats"]["assets_by_type"]), {"skill", "mcp", "plugin", "hook", "cli"})
        self.assertEqual(data["stats"]["assets_by_type"]["skill"], data["stats"]["assets_by_type"]["skill"])
        self.assertGreater(data["stats"]["assets_by_type"]["mcp"], 0)
        self.assertGreater(data["stats"]["assets_by_type"]["plugin"], 0)
        self.assertGreater(data["stats"]["assets_by_type"]["hook"], 0)
        self.assertGreater(data["stats"]["assets_by_type"]["cli"], 0)
        self.assertEqual(data["stats"]["assets"], len(data["assets"]))
        self.assertEqual({a["type"] for a in data["assets"]}, {"skill", "mcp", "plugin", "hook", "cli"})

        adapters = {a["id"]: a["capabilities"] for a in data["adapters"]}
        for asset_type in ("skill", "mcp", "plugin", "hook", "cli"):
            self.assertTrue(adapters[asset_type]["discover"])
            self.assertTrue(adapters[asset_type]["supported"])
            self.assertFalse(adapters[asset_type]["supports_write"])

    def test_mcp_parsed_from_all_agents_with_sanitized_urls_and_no_secret_values(self):
        data = self.scan_phase2()
        mcp = [a for a in data["assets"] if a["type"] == "mcp"]
        by_name = {}
        for item in mcp:
            by_name.setdefault(item["name"], []).append(item)

        # Codex + Claude + Pi + OpenCode all expose local_stdio/remote_http.
        for name in ("local_stdio", "remote_http"):
            agents = {agent for item in by_name[name] for agent in item["agents"]}
            self.assertIn("codex", agents)
            self.assertIn("claude", agents)
        self.assertTrue(any("pi" in a["agents"] for a in by_name["pi_stdio"]))
        self.assertTrue(any("opencode" in a["agents"] for a in by_name["oc_remote"]))
        # Project-scoped Claude MCP appears with layer project.
        project_hits = [a for a in by_name["project_probe"] if a["layer"] == "project"]
        self.assertTrue(project_hits)

        remote = next(item for item in by_name["remote_http"] if item["enabled"] is False)
        self.assertEqual(remote["transport"], "http")
        self.assertEqual(remote["endpoint"], "https://mcp.example.test/sse")
        self.assertTrue(remote["credentials_present"])
        self.assertTrue(any(h["category"] == "disabled" for h in remote["health"]))
        self.assertFalse(remote["enabled"])

        env_mcp = by_name["env_mcp"][0]
        self.assertTrue(env_mcp["credentials_present"])
        self.assertTrue(any("env/headers" in p for p in env_mcp["permissions"]))

        serialized = json.dumps(data, ensure_ascii=False)
        for secret in (FAKE_SECRET, FAKE_ENV_VALUE, FAKE_HEADER_VALUE):
            self.assertNotIn(secret, serialized)
        self.assertNotIn("http_headers", serialized)
        self.assertNotIn("Bearer ", serialized)

    def test_hooks_are_normalized_merged_and_command_payload_is_never_returned(self):
        data = self.scan_phase2()
        hooks = [a for a in data["assets"] if a["type"] == "hook"]
        codex = [a for a in hooks if "codex" in a["agents"]]
        claude = [a for a in hooks if "claude" in a["agents"]]
        self.assertEqual(len(codex), 1)
        self.assertEqual(codex[0]["events"], ["pre_tool_use"])
        self.assertTrue(codex[0]["enabled"])
        self.assertEqual(codex[0]["command"], "claude-hook.sh")
        self.assertIn("executable", codex[0]["flags"])
        self.assertIn("state", codex[0]["flags"])
        self.assertTrue(any(a["events"] == ["PreToolUse"] for a in claude))
        self.assertEqual(claude[0]["command"], "claude-hook.sh")
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(FAKE_SECRET, serialized)
        self.assertNotIn("--token=", serialized)

    def test_plugins_discovered_with_enabled_state_and_missing_path_health(self):
        data = self.scan_phase2()
        plugins = [a for a in data["assets"] if a["type"] == "plugin"]
        names = {a["name"] for a in plugins}
        self.assertIn("demo@market", names)
        self.assertIn("missing@market", names)
        self.assertIn("demo-plugin", names)
        self.assertIn("oc-plugin.js", names)
        self.assertIn("@deepseek-ai/dsh-tool-fs", names)

        missing = [a for a in plugins if a["name"] == "missing@market"][0]
        self.assertTrue(any(h["category"] == "missing_path" for h in missing["health"]))
        self.assertFalse(missing["enabled"])

        disabled = [a for a in plugins if a["name"] == "off@market" and a["enabled"] is False]
        self.assertTrue(disabled)
        self.assertTrue(any(h["category"] == "disabled" for h in disabled[0]["health"]))

        self.assertTrue(any("claude" in a["agents"] and a["name"] == "demo@market" for a in plugins))
        self.assertTrue(any("codex" in a["agents"] and a["name"] == "demo-plugin" for a in plugins))
        self.assertTrue(any("opencode" in a["agents"] for a in plugins))
        self.assertTrue(any("dsh" in a["agents"] for a in plugins))

    def test_cli_discovery_is_controlled_and_does_not_execute_binaries(self):
        data = self.scan_phase2()
        cli = [a for a in data["assets"] if a["type"] == "cli"]
        self.assertTrue(cli)
        self.assertTrue(all(a["transport"] == "executable" for a in cli))
        self.assertTrue(all(a["source_id"] == "cli-source:path" for a in cli))
        # Every CLI asset must come from the PATH-anchored source.
        sources = {"cli-source:path"}
        self.assertTrue({a["source_id"] for a in cli} <= sources)
        # The fixture PATH prefix is honored; a known candidate in that dir
        # wins over the system copy.
        fixture_bin = Path(self.fixture.command_path) / "jq"
        fixture_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fixture_bin.chmod(0o755)
        data2 = self.scan_phase2()
        jq = next(a for a in data2["assets"] if a["type"] == "cli" and a["name"] == "jq")
        self.assertEqual(jq["path"], str(fixture_bin))
        self.assertNotIn("--version", jq["command"])

    def test_phase2_filter_contract_and_source_provider_structure(self):
        data = self.scan_phase2()
        mcp_only = assets.filter_assets(data["assets"], asset_type="mcp")
        self.assertTrue(mcp_only)
        self.assertTrue(all(a["type"] == "mcp" for a in mcp_only))

        codex_mcp = assets.filter_assets(data["assets"], asset_type="mcp", agent="codex")
        self.assertTrue(codex_mcp)
        self.assertTrue(all("codex" in a["agents"] for a in codex_mcp))

        disabled = assets.filter_assets(data["assets"], status="disabled")
        self.assertTrue(disabled)
        self.assertTrue(all(a["enabled"] is False for a in disabled))

        by_source = assets.filter_assets(data["assets"], source="mcp-config:.codex/config.toml")
        self.assertTrue(by_source)
        self.assertTrue(all(a["source_id"] == "mcp-config:.codex/config.toml" for a in by_source))

        http_only = assets.filter_assets(data["assets"], transport="http")
        self.assertTrue(http_only)
        self.assertTrue(all(a["transport"] == "http" for a in http_only))

        ok_only = assets.filter_assets(data["assets"], status="ok")
        self.assertTrue(ok_only)
        self.assertTrue(
            all(
                not any(h["severity"] in ("warning", "error") for h in a["health"])
                for a in ok_only
            )
        )

        providers = {p["id"]: p for p in data["providers"]}
        self.assertEqual(
            set(providers),
            {"pascal_local", "skills.sh", "anthropics", "harnesskit_marketplace"},
        )
        hk = providers["harnesskit_marketplace"]
        self.assertFalse(hk["capabilities"]["browse"])
        hk_sources = [s for s in data["sources"] if s["provider"] == "harnesskit_marketplace"]
        self.assertEqual(len(hk_sources), 1)
        self.assertEqual(hk_sources[0]["status"], "unverified")
        self.assertTrue(hk_sources[0]["provider_configurable"])
        self.assertNotIn("http", hk_sources[0]["address"].split("://")[0] if "://" in hk_sources[0]["address"] else "")

    def test_phase2_config_sources_exist_and_page_exports_phase2_fields(self):
        data = self.scan_phase2()
        source_ids = {s["id"] for s in data["sources"]}
        for expected in (
            "mcp-config:.codex/config.toml",
            "hook-source:.codex/hooks.json",
            "plugin-source:.claude/plugins/installed_plugins.json",
            "cli-source:path",
        ):
            self.assertIn(expected, source_ids)
        for asset in data["assets"]:
            if asset["type"] != "skill":
                self.assertIn(asset["source_id"], source_ids)
        html = skill_browser.render_export(data)
        self.assertIn("cli-source:path", html)
        self.assertNotIn(FAKE_SECRET, html)
        self.assertNotIn(FAKE_ENV_VALUE, html)
        self.assertNotIn(FAKE_HEADER_VALUE, html)
        page = skill_browser.render_page("t")
        self.assertIn("阶段 2 只读扫描", page)
        self.assertIn("assetTransport", page)

    def test_harnesskit_provider_can_be_configured_without_fabricating_status(self):
        config_root = self.fixture.home / ".agents/skill-manage"
        config_root.mkdir(parents=True, exist_ok=True)
        (config_root / "providers.json").write_text(
            json.dumps(
                {
                    "harnesskit_marketplace": {
                        "address": "https://harnesskit.example.test/marketplace?token=hidden",
                        "status": "unverified",
                    }
                }
            ),
            encoding="utf-8",
        )
        data = self.scan_phase2()
        hk = next(s for s in data["sources"] if s["provider"] == "harnesskit_marketplace")
        self.assertEqual(hk["address"], "https://harnesskit.example.test/marketplace")
        self.assertEqual(hk["status"], "unverified")
        self.assertTrue(hk["redacted"] or "token" not in json.dumps(hk, ensure_ascii=False))
        self.assertNotIn("hidden", json.dumps(data, ensure_ascii=False))


class Phase3MarketplaceTests(unittest.TestCase):
    """Offline + network-boundary tests for phase-3 unified providers."""

    def setUp(self):
        self.fixture = FixtureHome()
        self.fixture.make_base()
        import skill_market as market

        self.market = market
        self.original_market_constants = {
            "HOME": market.HOME,
            "POOL": market.POOL,
            "BOTS_ROOT": market.BOTS_ROOT,
            "MARKET_ROOT": market.MARKET_ROOT,
            "INDEX_FILE": market.INDEX_FILE,
            "CACHE_DIR": market.CACHE_DIR,
            "GH_CACHE_FILE": market.GH_CACHE_FILE,
        }
        market.HOME = self.fixture.home
        market.POOL = self.fixture.pool
        market.BOTS_ROOT = self.fixture.home / ".orca/bots"
        market.MARKET_ROOT = self.fixture.home / ".agents/skill-market"
        market.INDEX_FILE = self.fixture.market_index
        market.CACHE_DIR = self.fixture.market_cache
        market.GH_CACHE_FILE = self.fixture.market_cache / "github-cache.json"
        market.reset_memory_cache()
        self._write_market_cache()

    def tearDown(self):
        market = self.market
        for key, value in self.original_market_constants.items():
            setattr(market, key, value)
        market.reset_memory_cache()
        self.fixture.cleanup()

    def _write_market_cache(self):
        cache = self.fixture.market_cache
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "skills-sh-all-time.json").write_text(
            json.dumps(
                {
                    "fetched_at": "2026-12-22T13:30:00+0700",
                    "fetched_at_epoch": 9999999999,
                    "data": {
                        "provider": "skills.sh",
                        "view": "all-time",
                        "endpoint": "https://www.skills.sh/",
                        "mode": "html-rsc-initialSkills",
                        "fetched_at": "2026-12-22T13:30:00+0700",
                        "count": 2,
                        "cached": False,
                        "items": [
                            {
                                "id": "skills.sh:acme/skills:alpha",
                                "provider": "skills.sh",
                                "name": "alpha",
                                "skill_id": "alpha",
                                "source": "acme/skills",
                                "repo": "acme/skills",
                                "installs": 100,
                                "weekly_installs_latest": 10,
                                "is_official": False,
                                "url": "https://www.skills.sh/acme/skills/alpha",
                                "install_cmd": "npx skills add acme/skills",
                            },
                            {
                                "id": "skills.sh:acme/skills:bad",
                                "provider": "skills.sh",
                                "name": "bad",
                                "skill_id": "bad",
                                "source": "acme/skills",
                                "repo": "acme/skills",
                                "url": "https://" + FAKE_SECRET + ":" + FAKE_SECRET + "@www.skills.sh/x?token=" + FAKE_SECRET,
                                "install_cmd": "npx skills add acme/skills",
                            },
                        ],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (cache / "anthropics-abc123def456.json").write_text(
            json.dumps(
                {
                    "commit": "abc123def4567890",
                    "descriptions": {
                        "pdf": {"description": "PDF fixture", "license": "MIT"},
                    },
                }
            ),
            encoding="utf-8",
        )
        (cache / "github-cache.json").write_text(
            json.dumps(
                {
                    "https://api.github.com/repos/anthropics/skills": {
                        "fetched_at": 9999999999,
                        "body": {"default_branch": "main", "stargazers_count": 1234, "description": "Anthropic skills"},
                    },
                    "https://api.github.com/repos/anthropics/skills/commits/main": {
                        "fetched_at": 9999999999,
                        "body": {"sha": "abc123def4567890"},
                    },
                    "https://api.github.com/repos/anthropics/skills/git/trees/abc123def4567890?recursive=1": {
                        "fetched_at": 9999999999,
                        "body": {
                            "truncated": False,
                            "tree": [
                                {"path": "skills/pdf/SKILL.md", "type": "blob", "mode": "100644", "size": 100, "sha": "sha-pdf"},
                            ],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    def _ctx(self):
        return assets.ScanContext(
            self.fixture.home,
            self.fixture.pool,
            self.fixture.registry,
            self.fixture.market_index,
            self.fixture.market_cache,
        )

    def test_unified_provider_contract_and_harnesskit_placeholder(self):
        ctx = self._ctx()
        providers = [assets.PascalLocalProvider(), assets.BuiltinMarketProvider("skills.sh", "skills.sh", "https://www.skills.sh/"), assets.BuiltinMarketProvider("anthropics", "anthropics/skills", "https://github.com/anthropics/skills"), assets.HarnessKitMarketplaceProvider()]
        ids = {p.provider_id for p in providers}
        self.assertEqual(ids, {"pascal_local", "skills.sh", "anthropics", "harnesskit_marketplace"})
        hk = next(p for p in providers if p.provider_id == "harnesskit_marketplace")
        self.assertFalse(hk.supports("browse"))
        result = hk.browse(ctx)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "unverified")
        self.assertIn("不伪造", result["error"])

        # No fabricated addresses or data when no config exists.
        sources = hk.discover_sources(ctx)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].status, "unverified")
        self.assertTrue(sources[0].provider_configurable)

    def test_offline_cache_browse_search_detail_for_skills_sh_and_anthropics(self):
        ctx = self._ctx()
        skills = assets.BuiltinMarketProvider("skills.sh", "skills.sh", "https://www.skills.sh/")
        result = skills.browse(ctx, refresh=False, limit=50)
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 2)
        self.assertTrue(result["cached"])
        by_name = {item["name"]: item for item in result["items"]}
        self.assertEqual(by_name["alpha"]["repo"], "acme/skills")
        self.assertEqual(by_name["alpha"]["installs"], 100)
        self.assertTrue(by_name["bad"]["redacted"])
        self.assertNotIn(FAKE_SECRET, json.dumps(result, ensure_ascii=False))

        search = skills.search(ctx, "alpha", refresh=False)
        self.assertEqual([item["name"] for item in search["items"]], ["alpha"])
        self.assertTrue(any("已安装" == ("已安装" if item["is_installed"] else "未安装") for item in search["items"]))

        anthropics = assets.BuiltinMarketProvider("anthropics", "anthropics/skills", "https://github.com/anthropics/skills")
        aresult = anthropics.browse(ctx, refresh=False, limit=50)
        self.assertTrue(aresult["ok"])
        self.assertEqual(aresult["total"], 1)
        self.assertEqual(aresult["items"][0]["name"], "pdf")
        self.assertEqual(aresult["items"][0]["commit"], "abc123def4567890")
        self.assertEqual(aresult["items"][0]["version"], None)  # missing field stays unknown, not invented

    def test_provider_network_boundary_whitelist_and_redirect(self):
        market = self.market
        # Existing whitelist rejects unknown host and http.
        for bad in ("http://www.skills.sh/", "https://evil.example.test/x", "https://www.skills.sh:8443/"):
            with self.assertRaises(market.ValidationError):
                market._validate_url(bad)
        self.assertEqual(market._validate_url("https://www.skills.sh/hot"), "https://www.skills.sh/hot")
        # Redirect must pass the same validation.
        self.assertTrue(issubclass(market._SafeRedirect, object))
        req = market.urllib.request.Request("https://www.skills.sh/")
        with self.assertRaises(market.ValidationError):
            market._SafeRedirect().redirect_request(req, None, 302, "Found", {}, "https://evil.example.test/")

    def test_provider_network_failure_and_rate_limit_are_readable(self):
        market = self.market
        ctx = self._ctx()
        # Force cache expiry and simulate an unreachable host through the
        # existing _http_get boundary.
        (self.fixture.market_cache / "skills-sh-all-time.json").unlink()
        hot = self.fixture.market_cache / "skills-sh-hot.json"
        if hot.exists():
            hot.unlink()
        original_get = market._http_get

        def fail_get(url, *args, **kwargs):
            raise market.UpstreamError("网络请求失败：连接被拒绝")

        market._http_get = fail_get
        try:
            provider = assets.BuiltinMarketProvider("skills.sh", "skills.sh", "https://www.skills.sh/")
            result = provider.browse(ctx, view="all-time", refresh=True)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_code"], "upstream_error")
            self.assertIn("网络", result["error"])
        finally:
            market._http_get = original_get

        # Rate limit: existing GitHub cache is stale and 403 is returned.
        (self.fixture.market_cache / "github-cache.json").write_text(
            json.dumps(
                {
                    "https://api.github.com/repos/anthropics/skills": {
                        "fetched_at": 0,
                        "body": {"default_branch": "main"},
                    }
                }
            ),
            encoding="utf-8",
        )
        market.reset_memory_cache()
        original_http_get = market._http_get

        def rate_limited(url, *args, **kwargs):
            return 403, {"x-ratelimit-reset": "9999999999"}, b"rate limited"

        market._http_get = rate_limited
        try:
            data, meta = market.github_json("https://api.github.com/repos/anthropics/skills", ttl=0)
            self.assertTrue(meta.get("cached"))
            self.assertTrue(meta.get("stale"))
            self.assertIn("限流", meta.get("error", ""))
        finally:
            market._http_get = original_http_get

    def test_update_candidates_cover_five_states_and_stay_read_only(self):
        # Build four installed-skill scenarios:
        #   up_to_date, update_available, local_modified, unknown_source
        # and an uncheckable case (no local dir / index mismatch).
        market = self.market
        beta = self.fixture.pool / "general/beta"
        beta_info = market.local_tree_info(beta)
        gamma = self.fixture.pool / "scenario/gamma"
        gamma_info = market.local_tree_info(gamma)
        delta = self.fixture.pool / "learned/delta"
        delta_info = market.local_tree_info(delta)
        index = {
            "version": 1,
            "skills": {
                str(beta): {
                    "name": "beta",
                    "layer": "public",
                    "category": "general",
                    "path": str(beta),
                    "commit": "aaaaaaaaaaaa",
                    "tree_hash": beta_info["tree_hash"],
                    "files": beta_info["files"],
                    "source": {"provider": "skills.sh", "repo": "acme/skills", "skill_id": "beta", "source_prefix": "skills/beta"},
                },
                str(gamma): {
                    "name": "gamma",
                    "layer": "public",
                    "category": "scenario",
                    "path": str(gamma),
                    "commit": "bbbbbbbbbbbb",
                    "tree_hash": gamma_info["tree_hash"],
                    "files": gamma_info["files"],
                    "source": {"provider": "anthropics", "repo": "anthropics/skills", "skill_id": "gamma", "source_prefix": "skills/gamma"},
                },
                str(delta): {
                    "name": "delta",
                    "layer": "public",
                    "category": "learned",
                    "path": str(delta),
                    "commit": "cccccccccccc",
                    "tree_hash": "deadbeef",
                    "files": delta_info["files"],
                    "source": {"provider": "skills.sh", "repo": "acme/skills", "skill_id": "delta", "source_prefix": "skills/delta"},
                },
            },
        }
        self.fixture.market_index.write_text(json.dumps(index), encoding="utf-8")

        # Network is intentionally unavailable; the local Pascal check remains read-only.
        ctx = self._ctx()
        local = assets.PascalLocalProvider()
        result = local.update_check(ctx)
        self.assertTrue(result["ok"])
        self.assertTrue(result["read_only"])
        self.assertFalse(result["auto_apply"])
        self.assertFalse(result["network_used"])
        statuses = {item["name"]: item["status"] for item in result["items"]}
        self.assertEqual(statuses["beta"], assets.UPDATE_CANDIDATE_UNKNOWN_SOURCE)
        self.assertEqual(statuses["gamma"], assets.UPDATE_CANDIDATE_UNKNOWN_SOURCE)
        self.assertEqual(statuses["delta"], assets.UPDATE_CANDIDATE_LOCAL_MODIFIED)
        self.assertEqual(result["summary"][assets.UPDATE_CANDIDATE_LOCAL_MODIFIED], 1)

        # Verifies all five normalized statuses via the shared candidate model.
        for raw, expected in (
            ({"status": "update_available"}, assets.UPDATE_CANDIDATE_AVAILABLE),
            ({"status": "up_to_date"}, assets.UPDATE_CANDIDATE_UP_TO_DATE),
            ({"status": "unknown_source"}, assets.UPDATE_CANDIDATE_UNKNOWN_SOURCE),
            ({"status": "error"}, assets.UPDATE_CANDIDATE_UNCHECKABLE),
            ({"status": "up_to_date", "local_modified": True}, assets.UPDATE_CANDIDATE_LOCAL_MODIFIED),
        ):
            self.assertEqual(assets.normalize_update_candidate(raw)["status"], expected)

        # Built-in provider update check must not write the install index.
        before = self.fixture.market_index.read_text(encoding="utf-8")
        original_http_get = market._http_get
        market._http_get = lambda *a, **k: (_ for _ in ()).throw(market.UpstreamError("offline"))
        try:
            builtin = assets.BuiltinMarketProvider("skills.sh", "skills.sh", "https://www.skills.sh/")
            checked = builtin.update_check(ctx, refresh=False)
            self.assertTrue(checked["ok"])
            self.assertTrue(checked["read_only"])
            self.assertFalse(checked["auto_apply"])
        finally:
            market._http_get = original_http_get
        self.assertEqual(before, self.fixture.market_index.read_text(encoding="utf-8"))

    def test_provider_redacts_malicious_urls_and_never_writes_scan_tree(self):
        ctx = self._ctx()
        before = snapshot_tree(self.fixture.home)
        skills = assets.BuiltinMarketProvider("skills.sh", "skills.sh", "https://www.skills.sh/")
        result = skills.browse(ctx, refresh=False, limit=50)
        detail = assets.PascalLocalProvider().detail(ctx, skill_id="beta")
        after = snapshot_tree(self.fixture.home)
        self.assertEqual(before, after)
        serialized = json.dumps([result, detail], ensure_ascii=False)
        self.assertNotIn(FAKE_SECRET, serialized)
        self.assertNotIn("?token=", serialized)
        bad = next(item for item in result["items"] if item["name"] == "bad")
        self.assertTrue(bad["redacted"])
        self.assertEqual(bad["url"], "https://www.skills.sh/x")


class Phase4OperationsTests(unittest.TestCase):
    """Isolated-HOME tests for confirmed install/update/uninstall/rollback."""

    def setUp(self):
        self.fixture = FixtureHome()
        self.fixture.make_base()
        import skill_market as market

        self.market = market
        self.original_market = {
            key: getattr(market, key)
            for key in (
                "HOME",
                "POOL",
                "BOTS_ROOT",
                "ARCHIVE_ROOT",
                "MARKET_ROOT",
                "INDEX_FILE",
                "CACHE_DIR",
                "GH_CACHE_FILE",
            )
        }
        market.HOME = self.fixture.home
        market.POOL = self.fixture.pool
        market.BOTS_ROOT = self.fixture.home / ".orca/bots"
        market.ARCHIVE_ROOT = self.fixture.home / "orca-archives/skill-installs"
        market.MARKET_ROOT = self.fixture.home / ".agents/skill-market"
        market.INDEX_FILE = self.fixture.market_index
        market.CACHE_DIR = self.fixture.market_cache
        market.GH_CACHE_FILE = self.fixture.market_cache / "github-cache.json"
        market.reset_memory_cache()
        ops._OPS.clear()

    def tearDown(self):
        for key, value in self.original_market.items():
            setattr(self.market, key, value)
        self.market.reset_memory_cache()
        ops._OPS.clear()
        self.fixture.cleanup()

    def _local_source(self, name: str, body: str, extra: dict[str, str] | None = None) -> Path:
        root = self.fixture.home / "sources" / name
        root.mkdir(parents=True, exist_ok=True)
        (root / "SKILL.md").write_text(f"---\nname: {name}\ndescription: fixture\n---\n{body}\n", encoding="utf-8")
        for rel, content in (extra or {}).items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return root

    def _git_source(self, name: str) -> tuple[Path, Path]:
        repo = self.fixture.home / "repos" / f"{name}-repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "fixture@example.test"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Fixture"], check=True)
        skill_dir = repo / "skills" / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: git fixture\n---\n# {name}\n", encoding="utf-8")
        (skill_dir / "notes.txt").write_text("git fixture\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
        return repo, skill_dir

    def _confirm(self, plan: dict, **overrides) -> dict:
        payload = {
            "action": plan["action"],
            "asset_type": plan["asset_type"],
            "target": plan["target"],
            "source": plan["source"],
            "confirm": True,
            "plan_id": plan["plan_id"],
            "confirm_token": plan["confirm_token"],
        }
        payload.update(overrides)
        return ops.execute_operation(payload)

    def test_capabilities_and_unsupported_types_are_readonly(self):
        matrix = ops.capability_matrix()
        self.assertEqual(matrix["supported_asset_types"], ["skill"])
        self.assertTrue(matrix["types"]["skill"]["install"])
        self.assertTrue(matrix["types"]["skill"]["uninstall"])
        self.assertFalse(matrix["types"]["skill"]["enable"])
        for asset_type in ("mcp", "plugin", "hook", "cli"):
            self.assertFalse(matrix["types"][asset_type]["install"])
            self.assertTrue(matrix["types"][asset_type]["preview_only"])
        for action in ("install", "update", "uninstall", "enable", "disable"):
            plan = ops.plan_operation({"action": action, "asset_type": "mcp", "name": "fixture"})
            self.assertFalse(plan["supported"])
            self.assertFalse(plan["can_execute"])
            self.assertIsNone(plan["confirm_token"])
            self.assertIsNone(plan["plan_id"])
        for action in ("enable", "disable"):
            plan = ops.plan_operation({"action": action, "asset_type": "skill", "name": "alpha"})
            self.assertFalse(plan["supported"])
            self.assertIn("enable/disable", plan["blocked_reason"])

    def test_plan_is_dry_run_and_requires_explicit_confirmation(self):
        source = self._local_source("dry-skill", "# dry")
        before = snapshot_tree(self.fixture.home)
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["can_execute"])
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["file_count"], 1)
        self.assertEqual(plan["target"]["path"], str((self.fixture.pool / "general/dry-skill").resolve()))
        self.assertTrue(plan["confirm_token"])
        self.assertTrue(plan["plan_id"])
        self.assertFalse(Path(plan["target"]["path"]).exists())
        self.assertFalse(self.market.ARCHIVE_ROOT.exists())
        with self.assertRaises(self.market.ValidationError):
            ops.execute_operation({"action": "install", "asset_type": "skill"})
        with self.assertRaises(self.market.ValidationError):
            ops.execute_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "source": {"type": "local_path", "path": str(source)},
                    "target": {"layer": "public", "category": "general"},
                    "plan_id": plan["plan_id"],
                    "confirm_token": plan["confirm_token"],
                }
            )
        with self.assertRaises(self.market.ForbiddenError):
            ops.execute_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "source": {"type": "local_path", "path": str(source)},
                    "target": {"layer": "public", "category": "general"},
                    "confirm": True,
                    "plan_id": plan["plan_id"],
                    "confirm_token": "wrong-token",
                }
            )
        self.assertFalse(Path(plan["target"]["path"]).exists())
        self.assertEqual(before, snapshot_tree(self.fixture.home))

    def test_install_from_local_path_git_and_marketplace_fixture(self):
        source = self._local_source("local-one", "# local", {"refs/guide.md": "guide"})
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        result = self._confirm(plan)
        target = Path(result["target"]["path"])
        self.assertTrue(target.is_dir())
        self.assertTrue((target / "SKILL.md").is_file())
        self.assertEqual((target / "refs/guide.md").read_text(encoding="utf-8"), "guide")
        self.assertIn(str(target), self.market.load_index()["skills"])

        repo, skill_dir = self._git_source("git-one")
        gplan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "git", "repo_path": str(repo), "subpath": "skills/git-one", "ref": "HEAD"},
                "target": {"layer": "project", "project": str(self.fixture.project_one)},
            }
        )
        self.assertTrue(gplan["can_execute"])
        self.assertRegex(gplan["source"].get("commit", ""), r"^[0-9a-f]{7,40}$")
        gresult = self._confirm(gplan)
        gtarget = Path(gresult["target"]["path"])
        self.assertTrue((gtarget / "SKILL.md").is_file())
        self.assertTrue((gtarget / "notes.txt").is_file())

        original_resolve = self.market.resolve_skill_source
        original_collect = self.market._collect_prefix_entries
        original_fetch = self.market.fetch_skill_files
        content_bytes = b"---\nname: market-one\ndescription: fixture\n---\n# market\n"
        self.market.resolve_skill_source = lambda payload, refresh=False: {
            "provider": "skills.sh",
            "repo": "acme/skills",
            "skill_id": "market-one",
            "name": "market-one",
            "ref": "main",
            "commit": "abcdef1234567890",
            "source_prefix": "skills/market-one",
            "source_url": "https://github.com/acme/skills/tree/abcdef1234567890/skills/market-one",
            "install_cmd": "npx skills add acme/skills --skill market-one",
            "tree": [],
        }
        self.market._collect_prefix_entries = lambda tree, prefix: [{"rel": "SKILL.md", "size": len(content_bytes), "blob_sha": "x"}]
        self.market.fetch_skill_files = lambda info, refresh=False: {
            "provider": "skills.sh",
            "repo": "acme/skills",
            "skill_id": "market-one",
            "name": "market-one",
            "ref": "main",
            "commit": "abcdef1234567890",
            "source_prefix": "skills/market-one",
            "source_url": "https://github.com/acme/skills/tree/abcdef1234567890/skills/market-one",
            "install_cmd": "npx skills add acme/skills --skill market-one",
            "files": [{"path": "SKILL.md", "data": content_bytes, "size": len(content_bytes), "sha256": "h", "blob_sha": "x"}],
            "file_count": 1,
            "total_size": len(content_bytes),
            "tree_hash": "h",
        }
        try:
            mplan = ops.plan_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "provider": "skills.sh",
                    "repo": "acme/skills",
                    "skill_id": "market-one",
                    "target": {"layer": "public", "category": "scenario"},
                }
            )
            self.assertTrue(mplan["can_execute"])
            mresult = self._confirm(mplan)
            mtarget = Path(mresult["target"]["path"])
            self.assertTrue((mtarget / "SKILL.md").is_file())
            self.assertEqual(mresult["source"]["commit"], "abcdef1234567890")
        finally:
            self.market.resolve_skill_source = original_resolve
            self.market._collect_prefix_entries = original_collect
            self.market.fetch_skill_files = original_fetch

    def test_update_with_backup_rollback_and_local_modified_protection(self):
        source_v1 = self._local_source("up-skill", "# v1", {"notes.txt": "v1"})
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source_v1)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        installed = self._confirm(plan)
        target = Path(installed["target"]["path"])
        v1_hash = self.market.local_tree_info(target)["tree_hash"]

        source_v2 = self._local_source("up-skill", "# v2", {"notes.txt": "v2", "new.txt": "new"})
        update_plan = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "key": str(target),
                "source": {"type": "local_path", "path": str(source_v2)},
            }
        )
        self.assertTrue(update_plan["can_execute"])
        self.assertIn("SKILL.md", update_plan["changes"]["modified"])
        self.assertIn("new.txt", update_plan["changes"]["added"])
        updated = self._confirm(update_plan)
        self.assertTrue((target / "new.txt").is_file())
        self.assertIn("# v2", (target / "SKILL.md").read_text(encoding="utf-8"))
        self.assertTrue(updated["backup_dir"])
        self.assertTrue(Path(updated["backup_dir"]).is_dir())
        self.assertTrue((Path(updated["backup_dir"]) / "SKILL.md").is_file())
        v2_hash = self.market.local_tree_info(target)["tree_hash"]

        rollback_plan = ops.plan_operation({"action": "rollback", "asset_type": "skill", "record_id": updated["record_id"]})
        self.assertTrue(rollback_plan["can_execute"])
        rollback_result = self._confirm(rollback_plan)
        self.assertEqual(rollback_result["status"], "success")
        self.assertEqual(self.market.local_tree_info(target)["tree_hash"], v1_hash)
        self.assertFalse((target / "new.txt").exists())
        self.assertEqual((target / "notes.txt").read_text(encoding="utf-8"), "v1")
        self.assertNotEqual(v1_hash, v2_hash)

        (target / "SKILL.md").write_text("---\nname: up-skill\ndescription: changed locally\n---\n# local edit\n", encoding="utf-8")
        modified_plan = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "key": str(target),
                "source": {"type": "local_path", "path": str(source_v2)},
            }
        )
        self.assertFalse(modified_plan["can_execute"])
        self.assertEqual(modified_plan["blocked_reason"], "local_modified")
        override_plan = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "key": str(target),
                "source": {"type": "local_path", "path": str(source_v2)},
                "allow_local_modified": True,
            }
        )
        self.assertTrue(override_plan["can_execute"])
        overridden = self._confirm(override_plan)
        self.assertTrue((Path(overridden["backup_dir"]) / "SKILL.md").is_file())

    def test_uninstall_and_rollback_restores_exact_tree(self):
        source = self._local_source("un-skill", "# un", {"data/a.txt": "a", "data/b.txt": "b"})
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        installed = self._confirm(plan)
        target = Path(installed["target"]["path"])
        original_hash = self.market.local_tree_info(target)["tree_hash"]
        un_plan = ops.plan_operation({"action": "uninstall", "asset_type": "skill", "key": str(target)})
        self.assertTrue(un_plan["can_execute"])
        self.assertTrue(un_plan["backup"]["backup_path"])
        un_result = self._confirm(un_plan)
        self.assertEqual(un_result["status"], "success")
        self.assertFalse(target.exists())
        self.assertNotIn(str(target), self.market.load_index()["skills"])
        self.assertTrue(Path(un_result["backup_dir"]).is_dir())

        restore_plan = ops.plan_operation({"action": "rollback", "asset_type": "skill", "record_id": un_result["record_id"]})
        self.assertTrue(restore_plan["can_execute"])
        restored = self._confirm(restore_plan)
        self.assertTrue(target.is_dir())
        self.assertEqual(self.market.local_tree_info(target)["tree_hash"], original_hash)
        self.assertEqual((target / "data/a.txt").read_text(encoding="utf-8"), "a")
        self.assertIn(str(target), self.market.load_index()["skills"])
        self.assertEqual(restored["rollback_of"], un_result["record_id"])
        listed = ops.list_records(10)
        self.assertTrue(listed["ok"])
        self.assertTrue(any(item["record_id"] == un_result["record_id"] for item in listed["records"]))

    def test_failure_injection_rolls_back_partial_writes(self):
        source = self._local_source("fail-skill", "# fail", {"x.txt": "x"})
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        target = Path(plan["target"]["path"])
        original_swap = self.market._swap_in

        def broken_swap(target_path, files, name, log):
            target_path.mkdir(parents=True, exist_ok=True)
            (target_path / "partial.txt").write_text("partial", encoding="utf-8")
            raise RuntimeError("injected write failure")

        self.market._swap_in = broken_swap
        try:
            with self.assertRaises(ops.OperationError) as context:
                self._confirm(plan)
            self.assertTrue(context.exception.record.get("rolled_back"))
            self.assertFalse(target.exists())
            self.assertTrue(self.market.ARCHIVE_ROOT.exists())
        finally:
            self.market._swap_in = original_swap

        plan2 = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        self._confirm(plan2)
        with self.assertRaises(self.market.ConflictError):
            self._confirm(plan2)

    def test_dangerous_paths_symlinks_and_sensitive_files_are_rejected(self):
        for name, body in (
            ("traversal", {"../evil.txt": "x"}),
            ("dotenv", {".env": "SECRET=x"}),
            ("key", {"id_rsa": "PRIVATE"}),
        ):
            # The helper writes extra relative paths; traversal would escape, so build manually for traversal.
            if name == "traversal":
                source = self.fixture.home / "sources" / name
                source.mkdir(parents=True, exist_ok=True)
                (source / "SKILL.md").write_text("---\nname: traversal\n---\n", encoding="utf-8")
                (self.fixture.home / "sources" / "evil.txt").write_text("x", encoding="utf-8")
            else:
                source = self._local_source(name, "# bad", body)
            if name != "traversal":
                with self.assertRaises(self.market.ForbiddenError):
                    ops.plan_operation(
                        {
                            "action": "install",
                            "asset_type": "skill",
                            "source": {"type": "local_path", "path": str(source)},
                            "target": {"layer": "public", "category": "general"},
                        }
                    )
        # Direct path traversal in a file list is rejected by the shared validator.
        with self.assertRaises(self.market.ForbiddenError):
            ops._validate_content_files([{"path": "../evil.txt", "data": b"x"}], "bad")
        with self.assertRaises(self.market.ForbiddenError):
            ops._validate_content_files([{"path": ".env", "data": b"x"}], "bad")
        # Symlinked local source is refused.
        source = self._local_source("symsrc", "# sym")
        os.symlink(self.fixture.home / "outside", source / "link.txt")
        with self.assertRaises((self.market.ForbiddenError, self.market.ValidationError)):
            ops.plan_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "source": {"type": "local_path", "path": str(source)},
                    "target": {"layer": "public", "category": "general"},
                }
            )
        # Category traversal is refused.
        source_ok = self._local_source("ok-skill", "# ok")
        with self.assertRaises((self.market.ForbiddenError, self.market.ValidationError)):
            ops.plan_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "source": {"type": "local_path", "path": str(source_ok)},
                    "target": {"layer": "public", "category": "../outside"},
                }
            )
        outside = self.fixture.home / "outside-dir"
        outside.mkdir()
        with self.assertRaises(self.market.ForbiddenError):
            ops.plan_operation({"action": "uninstall", "asset_type": "skill", "key": str(outside)})

    def test_target_drift_after_plan_is_rejected(self):
        source = self._local_source("drift-skill", "# drift")
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        target = Path(plan["target"]["path"])
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("---\nname: drift-skill\n---\n", encoding="utf-8")
        with self.assertRaises(self.market.ConflictError):
            self._confirm(plan)

    def test_archive_contains_redacted_manifest_and_no_secrets(self):
        source = self._local_source("safe-skill", "# safe")
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        result = self._confirm(plan)
        manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["action"], "install")
        self.assertEqual(manifest["status"], "success")
        self.assertEqual(manifest["before"]["exists"], False)
        self.assertTrue(manifest["after"]["exists"])
        self.assertTrue(manifest["rollback_available"])
        self.assertIn("target", manifest)
        # No secret/credential content appears in the archive manifest.
        serialized = json.dumps(manifest, ensure_ascii=False)
        self.assertNotIn("password", serialized.lower())
        self.assertNotIn("token", serialized.lower())

    def test_inventory_uses_market_fixture_paths_instead_of_real_home(self):
        before = snapshot_tree(self.fixture.home)
        data = skill_browser.inventory(force=True)
        self.assertEqual(data["pool_root"], str(self.fixture.pool))
        self.assertTrue(all(str(self.fixture.home) in source["local_path"] for source in data["sources"] if source.get("local_path")))
        self.assertEqual(before, snapshot_tree(self.fixture.home))

    def test_install_overwrite_preview_and_rollback_restore_replaced_tree(self):
        original = self._local_source("replace-me", "# old", {"old.txt": "old"})
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(original)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        installed = self._confirm(plan)
        target = Path(installed["target"]["path"])
        old_hash = self.market.local_tree_info(target)["tree_hash"]

        replacement = self._local_source("replace-me-v2", "# new", {"new.txt": "new"})
        replacement_skill = replacement / "SKILL.md"
        replacement_skill.write_text(
            "---\nname: replace-me\ndescription: fixture\n---\n# new\n", encoding="utf-8"
        )
        with self.assertRaises(self.market.ConflictError):
            ops.plan_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "source": {"type": "local_path", "path": str(replacement)},
                    "target": {"layer": "public", "category": "general"},
                }
            )
        overwrite_plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(replacement)},
                "target": {"layer": "public", "category": "general"},
                "overwrite": True,
            }
        )
        self.assertTrue(overwrite_plan["can_execute"])
        self.assertTrue(overwrite_plan["before"]["exists"])
        self.assertIn("old.txt", overwrite_plan["changes"]["removed"])
        self.assertIn("new.txt", overwrite_plan["changes"]["added"])
        self.assertIn("SKILL.md", overwrite_plan["changes"]["modified"])
        self.assertIn("overwrite_existing_target", overwrite_plan["risks"])
        self.assertNotIn("overwrite_local_changes", overwrite_plan["risks"])
        overwritten = self._confirm(overwrite_plan)
        self.assertEqual(overwritten["status"], "success")
        self.assertTrue((target / "new.txt").is_file())
        self.assertFalse((target / "old.txt").exists())
        self.assertTrue(Path(overwritten["backup_dir"]).is_dir())

        rollback_plan = ops.plan_operation(
            {"action": "rollback", "asset_type": "skill", "record_id": overwritten["record_id"]}
        )
        self.assertTrue(rollback_plan["can_execute"])
        restored = self._confirm(rollback_plan)
        self.assertEqual(restored["status"], "success")
        self.assertEqual(self.market.local_tree_info(target)["tree_hash"], old_hash)
        self.assertTrue((target / "old.txt").is_file())
        self.assertFalse((target / "new.txt").exists())

    def test_project_asset_target_uses_exact_project_root(self):
        data = self.fixture.scan().to_dict()
        asset = next(
            item
            for item in data["assets"]
            if item["type"] == "skill" and item["layer"] == "project" and item["name"] == "project-one-skill"
        )
        self.assertEqual(asset["project_root"], str(self.fixture.project_one.resolve()))
        source = self._local_source("project-one-skill", "# updated")
        plan = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "target": {
                    "layer": "project",
                    "project": asset["project_root"],
                    "name": asset["name"],
                    "path": asset["path"],
                },
                "source": {"type": "local_path", "path": str(source)},
            }
        )
        self.assertFalse(plan["can_execute"])
        self.assertEqual(plan["blocked_reason"], "unknown_local_baseline")
        self.assertEqual(plan["target"]["project"], str(self.fixture.project_one.resolve()))
        self.assertEqual(plan["target"]["path"], str((self.fixture.project_one / ".agents/skills/project-one-skill").resolve()))
        self.assertTrue(plan["warnings"])
        self.assertEqual(plan["blocked_reason"], "unknown_local_baseline")

        # An explicit allow override is required for unindexed local installations.
        override = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "key": asset["path"],
                "source": {"type": "local_path", "path": str(source)},
                "allow_local_modified": True,
            }
        )
        self.assertTrue(override["can_execute"])
        self.assertIn("unknown_local_baseline", override["risks"])

    def test_update_unknown_baseline_is_blocked_until_confirmed(self):
        target = write_skill(self.fixture.pool / "general", "unindexed-skill")
        source = self._local_source("unindexed-skill", "# source v2")
        plan = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "key": str(target),
                "source": {"type": "local_path", "path": str(source)},
            }
        )
        self.assertFalse(plan["can_execute"])
        self.assertEqual(plan["blocked_reason"], "unknown_local_baseline")
        self.assertIn("unknown_local_baseline", plan["risks"])
        confirm_plan = ops.plan_operation(
            {
                "action": "update",
                "asset_type": "skill",
                "key": str(target),
                "source": {"type": "local_path", "path": str(source)},
                "allow_local_modified": True,
            }
        )
        self.assertTrue(confirm_plan["can_execute"])

    def test_preflight_make_archive_failure_does_not_change_target(self):
        source = self._local_source("preflight", "# v1")
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        target = Path(plan["target"]["path"])
        original = self.market._make_archive_dir

        def broken(_name):
            raise OSError("injected archive failure")

        self.market._make_archive_dir = broken
        try:
            with self.assertRaises((OSError, ops.OperationError)):
                self._confirm(plan)
            self.assertFalse(target.exists())
        finally:
            self.market._make_archive_dir = original

    def test_uninstall_partial_failure_restores_tree_and_index(self):
        source = self._local_source("un-fail", "# un-fail", {"x.txt": "x"})
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        installed = self._confirm(plan)
        target = Path(installed["target"]["path"])
        before_hash = self.market.local_tree_info(target)["tree_hash"]
        original = self.market._save_index

        def broken_save(_data):
            raise OSError("injected index save failure")

        un_plan = ops.plan_operation({"action": "uninstall", "asset_type": "skill", "key": str(target)})
        self.market._save_index = broken_save
        try:
            with self.assertRaises(ops.OperationError) as context:
                self._confirm(un_plan)
            self.assertTrue(context.exception.record.get("rolled_back"))
        finally:
            self.market._save_index = original
        self.assertTrue(target.is_dir())
        self.assertEqual(self.market.local_tree_info(target)["tree_hash"], before_hash)
        self.assertIn(str(target), self.market.load_index()["skills"])

    def test_rollback_partial_failure_restores_current_tree(self):
        source_v1 = self._local_source("rb-fail", "# v1")
        installed = self._confirm(
            ops.plan_operation(
                {
                    "action": "install",
                    "asset_type": "skill",
                    "source": {"type": "local_path", "path": str(source_v1)},
                    "target": {"layer": "public", "category": "general"},
                }
            )
        )
        target = Path(installed["target"]["path"])
        source_v2 = self._local_source("rb-fail", "# v2")
        updated = self._confirm(
            ops.plan_operation(
                {
                    "action": "update",
                    "asset_type": "skill",
                    "key": str(target),
                    "source": {"type": "local_path", "path": str(source_v2)},
                }
            )
        )
        current_hash = self.market.local_tree_info(target)["tree_hash"]
        original = self.market._save_index

        def broken_save(_data):
            raise OSError("injected rollback index failure")

        rb_plan = ops.plan_operation({"action": "rollback", "asset_type": "skill", "record_id": updated["record_id"]})
        self.market._save_index = broken_save
        try:
            with self.assertRaises(ops.OperationError) as context:
                self._confirm(rb_plan)
            self.assertTrue(context.exception.record.get("rolled_back"))
        finally:
            self.market._save_index = original
        self.assertEqual(self.market.local_tree_info(target)["tree_hash"], current_hash)

    def test_rollback_rejects_post_operation_drift_and_missing_backup(self):
        source = self._local_source("drift-rb", "# v1")
        plan = ops.plan_operation(
            {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
        )
        installed = self._confirm(plan)
        target = Path(installed["target"]["path"])
        (target / "local-edit.txt").write_text("edited", encoding="utf-8")
        with self.assertRaises(self.market.ConflictError):
            ops.plan_operation({"action": "rollback", "asset_type": "skill", "record_id": installed["record_id"]})

        uninstall_plan = ops.plan_operation(
            {"action": "uninstall", "asset_type": "skill", "key": str(target)}
        )
        uninstalled = self._confirm(uninstall_plan)
        backup = Path(uninstalled["backup_dir"])
        (backup / "SKILL.md").write_text("tampered", encoding="utf-8")
        with self.assertRaises(self.market.ConflictError):
            ops.plan_operation({"action": "rollback", "asset_type": "skill", "record_id": uninstalled["record_id"]})

    def test_ops_http_auth_one_time_confirmation_and_static_export(self):
        source = self._local_source("http-skill", "# http")
        page = skill_browser.render_page("fixture-token")
        self.assertIn("fixture-token", page)
        self.assertIn("/api/ops/plan", page)
        self.assertIn("confirm_token", page)
        self.assertIn("预览安装计划", page)
        self.assertIn("预览回滚此操作", page)
        export = skill_browser.render_export(self.fixture.scan().to_dict())
        self.assertIn("window.__STATIC__ = true", export)
        self.assertIn('window.__SM_TOKEN__ = "";', export)
        self.assertNotIn('window.__SM_TOKEN__ = "fixture-token"', export)

        # Bind loopback on an ephemeral port and exercise the real handler.
        server = skill_browser.Server(("127.0.0.1", 0), skill_browser.Handler, "fixture-token")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            payload = {
                "action": "install",
                "asset_type": "skill",
                "source": {"type": "local_path", "path": str(source)},
                "target": {"layer": "public", "category": "general"},
            }
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                base + "/api/ops/plan",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as missing:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(missing.exception.code, 403)
            missing.exception.close()
            self.assertFalse(Path(self.fixture.pool / "general/http-skill").exists())

            headers = {
                "Content-Type": "application/json",
                "X-SkillManage-Token": "fixture-token",
                "Origin": base,
                "Referer": base + "/",
                "Sec-Fetch-Site": "same-origin",
            }
            req = urllib.request.Request(base + "/api/ops/plan", data=body, method="POST", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as response:
                plan = json.loads(response.read().decode("utf-8"))
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["can_execute"])
            self.assertTrue(plan["plan_id"])
            self.assertTrue(plan["confirm_token"])
            self.assertFalse(Path(self.fixture.pool / "general/http-skill").exists())

            exec_body = dict(payload, confirm=True, plan_id=plan["plan_id"], confirm_token=plan["confirm_token"])
            req = urllib.request.Request(
                base + "/api/ops/execute",
                data=json.dumps(exec_body).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                result = json.loads(response.read().decode("utf-8"))
            self.assertEqual(result["status"], "success")
            self.assertTrue((self.fixture.pool / "general/http-skill/SKILL.md").is_file())

            req = urllib.request.Request(
                base + "/api/ops/execute",
                data=json.dumps(exec_body).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            with self.assertRaises(urllib.error.HTTPError) as reused:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(reused.exception.code, 409)
            reused.exception.close()

            with urllib.request.urlopen(base + "/api/ops/capabilities", timeout=5) as response:
                caps = json.loads(response.read().decode("utf-8"))
            self.assertEqual(caps["supported_asset_types"], ["skill"])
            with urllib.request.urlopen(base + "/api/ops/records", timeout=5) as response:
                records = json.loads(response.read().decode("utf-8"))
            self.assertTrue(any(item["record_id"] == result["record_id"] for item in records["records"]))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

if __name__ == "__main__":
    unittest.main()
