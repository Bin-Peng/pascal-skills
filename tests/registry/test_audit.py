import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from registry.audit import AuditInputError, audit, load_document

ROOT = Path(__file__).parents[2]
REGISTRY = ROOT / "registry" / "agent-capabilities.yaml"
CLI = ROOT / "registry" / "audit.py"


def observation(name, *, client="fixture-client", profile="fixture-profile", state="registered", scope="shared"):
    return {"name": name, "client": client, "profile": profile, "source": "fixture", "state": state, "scope": scope}


def complete_observations(*items):
    return {"observations": list(items)}


class RegistryAuditTests(unittest.TestCase):
    def assert_rejected(self, registry=None, observations=None):
        with self.assertRaises(AuditInputError):
            audit(registry if registry is not None else load_document(REGISTRY), observations if observations is not None else complete_observations())

    def test_invalid_scalar_and_collection_forms_are_rejected(self):
        registry = load_document(REGISTRY)
        for alias in ("UPPER", "ok", 7, None):
            candidate = json.loads(json.dumps(registry))
            candidate["components"][0]["aliases"] = alias
            self.assert_rejected(candidate)
        candidate = json.loads(json.dumps(registry))
        candidate["components"][0]["aliases"] = [f"alias-{index}" for index in range(33)]
        self.assert_rejected(candidate)
        candidate["components"][0]["aliases"] = ["dup", "dup"]
        self.assert_rejected(candidate)
        for key in ("status", "default_exposure", "adapter_status", "scope"):
            candidate = json.loads(json.dumps(registry))
            candidate["components"][0][key] = "unknown"
            self.assert_rejected(candidate)

    def test_registry_structural_edges_are_rejected(self):
        registry = load_document(REGISTRY)
        duplicate = json.loads(json.dumps(registry))
        duplicate["components"].append(json.loads(json.dumps(duplicate["components"][0])))
        self.assert_rejected(duplicate)
        for mutation in (
            lambda document: document.update(components=[]),
            lambda document: document.update(components={}),
            lambda document: document.pop("components"),
            lambda document: document["components"][0].update(depends_on=["absent"]),
            lambda document: document["components"][0].update(scope="project"),
            lambda document: document["components"][0].update(status="disabled"),
            lambda document: document["components"][0].update(scope="none"),
        ):
            candidate = json.loads(json.dumps(registry))
            mutation(candidate)
            self.assert_rejected(candidate)

    def test_alias_colliding_with_component_id_is_rejected(self):
        registry = load_document(REGISTRY)
        candidate = json.loads(json.dumps(registry))
        candidate["components"][0]["aliases"] = ["dbx"]
        self.assert_rejected(candidate)

    def test_alias_and_canonical_in_same_profile_share_one_identity(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("exa", state="called"),
            observation("chatgpt-exa", state="connected"),
            observation("magpie-settings"), observation("magpie-memory"),
            observation("browse", client="fixture-client", profile="fixture-profile"),
            observation("dbx"), observation("dbx_http"), observation("dbx-vm", scope="project"),
        ))

        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["identity_count"], 7)  # canonical and alias are one identity
        self.assertEqual(report["called_identity_count"], 1)
        self.assertEqual(report["resolved_counts"]["exa"], 2)

    def test_dependency_at_equal_state_satisfies(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("exa", state="called"), observation("browse", state="called"),
            observation("magpie-settings"), observation("magpie-memory"),
            observation("dbx"), observation("dbx_http"), observation("dbx-vm", scope="project"),
        ))

        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["dependency_unmet_count"], 0)

    def test_registry_dependency_edges_are_rejected(self):
        registry = load_document(REGISTRY)
        self_dependency = json.loads(json.dumps(registry))
        self_dependency["components"][4]["depends_on"] = ["dbx"]
        self.assert_rejected(self_dependency)
        disabled_dependency = json.loads(json.dumps(registry))
        disabled_dependency["components"][3]["depends_on"] = ["startlux"]
        self.assert_rejected(disabled_dependency)

    def test_frozen_disabled_entry_cannot_be_activated(self):
        registry = load_document(REGISTRY)
        activated = json.loads(json.dumps(registry))
        startlux = next(component for component in activated["components"] if component["id"] == "startlux")
        startlux.update(status="active", default_exposure="opt_in", adapter_status="declared_only", scope="shared")
        self.assert_rejected(activated)
        exposed = json.loads(json.dumps(registry))
        exposed_startlux = next(component for component in exposed["components"] if component["id"] == "startlux")
        exposed_startlux.update(default_exposure="opt_in")
        self.assert_rejected(exposed)
        removed = json.loads(json.dumps(registry))
        removed["components"] = [component for component in removed["components"] if component["id"] != "startlux"]
        self.assert_rejected(removed)

    def test_duplicate_yaml_component_key_is_rejected(self):
        from registry.audit import _load_yaml

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.yaml"
            path.write_text("components:\n  - id: exa\n    id: other\n    aliases: []\n", encoding="utf-8")
            with self.assertRaises(AuditInputError):
                _load_yaml(path)

    def test_observation_edges_are_rejected(self):
        registry = load_document(REGISTRY)
        for payload in (
            {},
            {"observations": {}},
            {"observations": [], "extra": True},
            {"observations": [{"name": "UPPER", "client": "c", "profile": "p", "source": "s", "state": "called", "scope": "shared"}]},
            {"observations": [{**observation("exa"), "scope": "global"}]},
            {"observations": [{**observation("exa"), "state": "closed"}]},
            {"observations": [{**observation("exa"), "client": "x" * 129}]},
            {"observations": [{k: v for k, v in observation("exa").items() if k != "source"}]},
            {"observations": [observation("exa")] * 257},
        ):
            self.assert_rejected(registry, payload)

    def test_document_loading_edges_are_rejected(self):
        import registry.audit as module

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = {
                "array.json": "[]",
                "broken.json": "{",
                "large.json": "{" + " " * module.MAX_DOCUMENT_BYTES + "}",
                "large.yaml": "components:\n" + "#" * module.MAX_DOCUMENT_BYTES + "\n",
                "blank.yaml": "\n\n# comment only\ncomponents:\n  - id: exa\n    stray line\n",
                "trailing.yaml": "components:\n  - id: exa\n    aliases: []\ntrailing: ignored\n",
                "empty.yaml": "",
                "plain.yaml": "components:\n",
                "badline.yaml": "components:\n  - id: exa\n    badline\n",
                "scalar.yaml": "components:\n  - id: exa\n    aliases: [one, \"two\"]\n    status: true\n",
                "incomplete.yaml": "components:\n  - id: exa\n",
            }
            for name, body in cases.items():
                (root / name).write_text(body, encoding="utf-8")
                document = load_document(root / name) if name in {"scalar.yaml", "incomplete.yaml", "trailing.yaml"} else None
                if document is not None:
                    with self.assertRaises(AuditInputError):
                        audit(document, complete_observations())
                else:
                    with self.assertRaises(AuditInputError):
                        load_document(root / name)
            (root / "bytes.yaml").write_bytes(b"\xff\xfe")
            with self.assertRaises(AuditInputError):
                load_document(root / "bytes.yaml")
            with self.assertRaises(AuditInputError):
                load_document(root / "absent.yaml")

    def test_scalar_boolean_and_quoted_values_parse(self):
        from registry.audit import _scalar

        self.assertEqual(_scalar("true"), True)
        self.assertEqual(_scalar("'quoted'"), "quoted")
        self.assertEqual(_scalar('"quoted"'), "quoted")
        self.assertEqual(_scalar("[one, 'two']"), ["one", "two"])
    def test_public_registry_is_valid_and_has_required_gate_examples(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations())

        self.assertTrue(report["registry_valid"])
        self.assertEqual(report["exit_code"], 1)  # no evidence is unknown, not connected
        self.assertIn("exa", report["known_items"])
        self.assertIn("chatgpt-exa", report["known_aliases"])
        self.assertIn("dbx-vm", report["known_items"])
        self.assertIn("startlux", report["disabled_items"])

    def test_healthy_synthetic_observations_keep_profiles_separate(self):
        registry = load_document(REGISTRY)
        observations = complete_observations(
            observation("exa", client="fixture-client", profile="one", state="connected"),
            observation("exa", client="fixture-client", profile="two", state="called"),
            observation("dbx-vm", client="client-b", profile="project", state="discovered", scope="project"),
            observation("magpie-settings"),
            observation("magpie-memory"),
            observation("browse", client="fixture-client", profile="one"),
            observation("dbx"),
            observation("dbx_http"),
        )

        report = audit(registry, observations)

        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["identity_count"], 8)
        self.assertEqual(report["state_counts"], {"registered": 5, "discovered": 1, "connected": 1, "called": 1})
        self.assertEqual(report["called_identity_count"], 1)
        self.assertEqual(report["unknown_item_count"], 0)
        self.assertEqual(report["scope_violation_count"], 0)
        self.assertEqual(report["dependency_unmet_count"], 0)
        self.assertEqual(report["missing_item_count"], 0)

    def test_profiles_and_states_are_not_promoted_or_flattened(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("exa", client="client-a", profile="profile-a", state="called"),
            observation("exa", client="client-a", profile="profile-b", state="connected"),
            observation("magpie-settings"), observation("magpie-memory"),
            observation("browse", client="client-a", profile="profile-a"),
            observation("dbx"), observation("dbx_http"), observation("dbx-vm", scope="project"),
        ))

        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["identity_count"], 8)
        self.assertEqual(report["called_identity_count"], 1)
        self.assertEqual(report["state_counts"]["connected"], 1)

    def test_alias_is_resolved_without_merging_profiles(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("chatgpt-exa", state="registered"),
            observation("magpie-settings"), observation("magpie-memory"), observation("browse"),
            observation("dbx"), observation("dbx_http"), observation("dbx-vm", scope="project"),
        ))

        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["resolved_counts"], {"browse": 1, "dbx-vm": 1, "dbx": 1, "dbx_http": 1, "exa": 1, "magpie-memory": 1, "magpie-settings": 1})

    def test_unknown_and_disabled_observations_are_findings(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("not-declared", state="connected"), observation("startlux", state="connected"),
        ))

        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["unknown_item_count"], 1)
        self.assertEqual(report["disabled_observation_count"], 1)

    def test_project_capability_cross_scope_is_a_finding(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("dbx-vm", scope="shared"),
        ))

        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["scope_violation_count"], 1)

    def test_dependency_must_be_observed_for_same_identity(self):
        registry = load_document(REGISTRY)
        report = audit(registry, complete_observations(
            observation("browse", client="client-a", profile="profile-a"),
            observation("exa", client="client-b", profile="profile-b"),
        ))

        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["dependency_unmet_count"], 1)

    def test_invalid_input_is_rejected_without_echoing_values(self):
        registry = load_document(REGISTRY)
        secret_like = "secret-should-not-appear-123"
        with self.assertRaises(AuditInputError) as context:
            audit(registry, {"observations": [
                {**observation("exa", client=secret_like, state="called"), "extra": True},
            ]})

        self.assertNotIn(secret_like, str(context.exception))

    def test_registry_unknown_component_field_is_rejected(self):
        registry = load_document(REGISTRY)
        registry["components"][0]["unexpected"] = "fixture"
        with self.assertRaises(AuditInputError):
            audit(registry, complete_observations())

    def test_registry_duplicate_alias_is_rejected(self):
        registry = load_document(REGISTRY)
        registry["components"] = list(registry["components"]) + [{
            "id": "other", "kind": "provider", "description": "fixture component", "aliases": ["chatgpt-exa"],
            "status": "active", "backend": "fixture", "transport": "stdio", "scope": "shared",
            "default_exposure": "opt_in", "depends_on": [], "risk": "fixture", "adapter_status": "declared_only",
        }]
        with self.assertRaises(AuditInputError):
            audit(registry, complete_observations())

    def test_cli_success_and_failure_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            observations = Path(directory) / "observations.json"
            observations.write_text(json.dumps(complete_observations(
                observation("exa", state="connected"), observation("magpie-settings"), observation("magpie-memory"),
                observation("browse"), observation("dbx"), observation("dbx_http"), observation("dbx-vm", scope="project"),
            )), encoding="utf-8")
            success = subprocess.run(
                [sys.executable, str(CLI), "--registry", str(REGISTRY), "--observations", str(observations)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(success.returncode, 0)
            self.assertIn('"registry_valid": true', success.stdout)

            observations.write_text(json.dumps(complete_observations(observation("unknown", state="called"))), encoding="utf-8")
            failure = subprocess.run(
                [sys.executable, str(CLI), "--registry", str(REGISTRY), "--observations", str(observations)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(failure.returncode, 1)
            self.assertNotIn("unknown", failure.stderr)

    def test_cli_argument_errors_do_not_echo_tokens(self):
        sentinel = "SENTINEL-ARG-TOKEN"
        result = subprocess.run(
            [sys.executable, str(CLI), "--registry", str(REGISTRY), "--observations", "x", "--bogus", sentinel],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(sentinel, result.stderr)
        self.assertIn("invalid arguments", result.stderr.lower())

    def test_cli_rejects_malformed_document_with_generic_error(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory) / "bad.json"
            bad.write_text('{"observations": [', encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(CLI), "--registry", str(REGISTRY), "--observations", str(bad)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("invalid input", result.stderr.lower())
            self.assertNotIn(str(bad), result.stderr)


if __name__ == "__main__":
    unittest.main()
