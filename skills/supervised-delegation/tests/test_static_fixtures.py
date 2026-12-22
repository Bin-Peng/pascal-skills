#!/usr/bin/env python3
"""Static, offline tests for the supervised-delegation archive."""
import sys
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
FIXTURES = TESTS_DIR / "fixtures"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from fixture_validate import (  # noqa: E402
    FixtureError,
    load_yaml_file,
    validate_archive,
    validate_builtin_templates,
    validate_evidence_packet,
    validate_investigation_state,
    validate_worker_spec,
)


class ArchiveContractTests(unittest.TestCase):
    def test_archive_layout_and_frontmatter(self):
        self.assertEqual(validate_archive(SKILL_DIR), [])
        self.assertFalse((SKILL_DIR.parent / "supervised-investigation").exists())

    def test_builtin_templates_validate_offline(self):
        self.assertEqual(validate_builtin_templates(SKILL_DIR), [])

    def test_simple_task_boundary_is_explicit(self):
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("简单任务例外（硬边界）", text)
        self.assertIn("确定性", text)
        self.assertIn("单步", text)
        self.assertIn("无需根据中间证据改变方向", text)
        self.assertIn("不创建 Investigation State", text)
        self.assertIn("不用本 Skill", text)

    def test_challenge_is_not_every_round_and_has_three_outcomes(self):
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("不是固定每轮必做", text)
        for status in ("supports", "contradicts", "insufficient"):
            self.assertIn(status, text)
        coordinator = (SKILL_DIR / "references" / "coordinator-protocol.md").read_text(encoding="utf-8")
        for status in ("supports", "contradicts", "insufficient"):
            self.assertIn(status, coordinator)
        self.assertIn("唯一写入者", coordinator)
        worker = (SKILL_DIR / "references" / "worker-contract.md").read_text(encoding="utf-8")
        self.assertIn("只写自己的切片目录", worker)
        self.assertIn("不写 `state.yaml`", worker)

    def test_orca_integration_keeps_versioned_boundaries(self):
        text = (SKILL_DIR / "references" / "orca-integration.md").read_text(encoding="utf-8")
        self.assertIn("${ORCA_CLI_COMMAND:-orca}", text)
        self.assertIn("存储回执只证明消息被接收/存储，不等于 Worker 已读", text)
        self.assertIn("`worker-read`", text)
        self.assertIn("`worker-stop`", text)
        self.assertIn("`worker-release`", text)
        self.assertIn("`worker-start --retry-of`", text)
        self.assertIn("follow-up 不假设恢复原会话", text)
        for receipt in ("follow_up", "reopened", "started_fresh"):
            self.assertIn(receipt, text)
        self.assertIn("worker_done", text)
        self.assertIn("不代表用户目标完成", text)
        self.assertIn("Bot 家目录", text)
        self.assertIn("项目工作区 selector", text)
        self.assertIn("禁止", text)
        self.assertIn("凭据", text)


class WorkerSpecFixtureTests(unittest.TestCase):
    def test_valid_worker_spec(self):
        document = load_yaml_file(FIXTURES / "worker-spec.valid.yaml")
        self.assertEqual(validate_worker_spec(document), [])

    def test_worker_spec_rejects_overlapping_allowed_and_prohibited(self):
        document = load_yaml_file(FIXTURES / "worker-spec.valid.yaml")
        document["scope"]["prohibited"].append("read_logs")
        errors = validate_worker_spec(document)
        self.assertTrue(any("conflicting actions" in item for item in errors), errors)

    def test_worker_spec_requires_explicit_timezone(self):
        document = load_yaml_file(FIXTURES / "worker-spec.valid.yaml")
        document["scope"]["time_window"]["timezone"] = "UTC"
        errors = validate_worker_spec(document)
        self.assertTrue(any("explicit offset" in item for item in errors), errors)


class EvidencePacketFixtureTests(unittest.TestCase):
    def test_valid_supports_packet(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        self.assertEqual(validate_evidence_packet(document), [])
        self.assertEqual(document["finding"]["status"], "supports")
        self.assertIn("sha256", document["evidence"][0])
        self.assertIn("sample_size", document["evidence"][0])

    def test_valid_contradicts_and_insufficient_packets(self):
        for name, status in (
            ("evidence-packet.contradicts.yaml", "contradicts"),
            ("evidence-packet.insufficient.yaml", "insufficient"),
        ):
            with self.subTest(name=name):
                document = load_yaml_file(FIXTURES / name)
                self.assertEqual(validate_evidence_packet(document), [])
                self.assertEqual(document["finding"]["status"], status)

    def test_required_fields_are_enforced(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        del document["finding"]
        errors = validate_evidence_packet(document)
        self.assertTrue(any("missing required keys" in item for item in errors), errors)

    def test_invalid_finding_status_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.invalid-status.yaml")
        errors = validate_evidence_packet(document)
        self.assertTrue(any("packet.finding.status" in item for item in errors), errors)

    def test_missing_finding_fixture_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.missing-finding.yaml")
        errors = validate_evidence_packet(document)
        self.assertTrue(any("missing required keys" in item for item in errors), errors)

    def test_cross_slice_evidence_path_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.invalid-path.yaml")
        errors = validate_evidence_packet(document)
        self.assertTrue(any("must live under evidence/S02/" in item for item in errors), errors)

    def test_public_skill_or_parent_escape_evidence_root_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["scope"]["evidence_root"] = "/tmp/../.agents/skills/general/supervised-delegation"
        errors = validate_evidence_packet(document)
        self.assertTrue(any("evidence_root" in item for item in errors), errors)

    def test_stop_or_wait_reason_required(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["stop_reason"] = None
        document["wait_reason"] = None
        errors = validate_evidence_packet(document)
        self.assertTrue(any("at least one must be set" in item for item in errors), errors)

    def test_empty_or_not_queried_sample_size_must_be_zero(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["evidence"][1]["sample_size"] = 3
        errors = validate_evidence_packet(document)
        self.assertTrue(any("must be 0 when status is not_queried" in item for item in errors), errors)


class InvestigationStateFixtureTests(unittest.TestCase):
    def test_valid_state_has_required_structure(self):
        document = load_yaml_file(FIXTURES / "investigation-state.valid.yaml")
        self.assertEqual(validate_investigation_state(document), [])
        for key in (
            "goal",
            "confirmed_facts",
            "hypotheses",
            "evidence_gaps",
            "workers",
            "next_action",
            "revision",
            "processed_events",
        ):
            self.assertIn(key, document)
        worker = document["workers"][0]
        for key in ("task_id", "dispatch_id", "instruction_version", "acked_version", "phase"):
            self.assertIn(key, worker)

    def test_acked_version_cannot_exceed_instruction_version(self):
        document = load_yaml_file(FIXTURES / "investigation-state.invalid-acked.yaml")
        errors = validate_investigation_state(document)
        self.assertTrue(any("acked_version: cannot exceed" in item for item in errors), errors)

    def test_closed_state_requires_outcome_and_stop_reason(self):
        document = load_yaml_file(FIXTURES / "investigation-state.valid.yaml")
        document["status"] = "closed"
        document["wait_reason"] = "waiting_ack"
        errors = validate_investigation_state(document)
        self.assertTrue(any("closed state requires one of" in item for item in errors), errors)
        self.assertTrue(any("closed state requires an explicit stop_reason" in item for item in errors), errors)
        self.assertTrue(any("wait_reason: must be null" in item for item in errors), errors)

    def test_waiting_ack_requires_a_waiting_ack_worker(self):
        document = load_yaml_file(FIXTURES / "investigation-state.valid.yaml")
        document["status"] = "waiting_ack"
        document["workers"][0]["phase"] = "completed"
        document["workers"][0]["acked_version"] = 1
        errors = validate_investigation_state(document)
        self.assertTrue(any("waiting_ack requires at least one worker" in item for item in errors), errors)

    def test_duplicate_processed_events_are_rejected(self):
        document = load_yaml_file(FIXTURES / "investigation-state.valid.yaml")
        document["processed_events"] = ["evt-1", "evt-1"]
        errors = validate_investigation_state(document)
        self.assertTrue(any("event ids must be unique" in item for item in errors), errors)

    def test_same_packet_cannot_both_support_and_contradict(self):
        document = load_yaml_file(FIXTURES / "investigation-state.valid.yaml")
        document["hypotheses"][0]["supports_refs"] = ["EP-001"]
        document["hypotheses"][0]["contradicts_refs"] = ["EP-001"]
        errors = validate_investigation_state(document)
        self.assertTrue(any("same packet cannot both support and contradict" in item for item in errors), errors)

    def test_unknown_yaml_construct_is_rejected(self):
        with self.assertRaises(FixtureError):
            from fixture_validate import _YamlSubsetParser
            _YamlSubsetParser("a:\n\tb: 1\n").parse()


if __name__ == "__main__":
    unittest.main()
