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
    validate_coordinator_receipt,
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
        packet_text = (SKILL_DIR / "templates" / "evidence-packet.yaml").read_text(encoding="utf-8")
        self.assertIn("slices/S02/evidence/", packet_text)
        self.assertNotIn("evidence/S02/", packet_text)
        spec_text = (SKILL_DIR / "templates" / "worker-spec.yaml").read_text(encoding="utf-8")
        self.assertIn("shared task_root", spec_text)
        self.assertNotIn("shared evidence root", spec_text)
        for checkpoint_id in ("worker_started", "evidence_packet_ready", "deadline_or_stall"):
            self.assertIn(checkpoint_id, spec_text)
        for checkpoint_kind in (
            "startup_confirmation",
            "stage_artifact",
            "risk_budget",
            "closure_acceptance",
        ):
            self.assertIn(checkpoint_kind, spec_text)

    def test_simple_task_boundary_is_explicit(self):
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("简单任务例外（硬边界）", text)
        self.assertIn("确定性", text)
        self.assertIn("单步", text)
        self.assertIn("无需根据中间证据改变方向", text)
        self.assertIn("不创建 Investigation State", text)
        self.assertIn("不用本 Skill", text)

    def test_checkpoint_contract_and_decision_table_are_documented(self):
        skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        coordinator = (SKILL_DIR / "references" / "coordinator-protocol.md").read_text(encoding="utf-8")
        worker = (SKILL_DIR / "references" / "worker-contract.md").read_text(encoding="utf-8")
        for field in ("id", "when", "inspect", "pass_condition", "on_miss", "next_action"):
            self.assertIn(field, skill)
            self.assertIn(field, coordinator)
            self.assertIn(field, worker)
        for result in ("pass", "partial", "missed", "blocked", "contradicted"):
            self.assertIn(f"`{result}`", coordinator)
        for phrase in (
            "不能只等 `worker_done`",
            "stale",
            "stalled",
            "coordinator receipt",
            "固定“每 N 分钟检查”",
            "简单任务例外",
            "task_mode: simple",
        ):
            self.assertIn(phrase, coordinator + "\n" + skill)
        for phrase in ("ACK", "checkpoint plan", "结构化状态", "产物路径", "样本数", "预算消耗"):
            self.assertIn(phrase, worker)

    def test_task_root_layout_is_explicit(self):
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("tasks/<project>/<task>/", text)
        self.assertIn("task/<", text)
        self.assertIn("_stable", text)
        self.assertIn("slices/<slice-id>/evidence/", text)
        self.assertIn("workers/<worker-id>/", text)
        self.assertIn("investigation_id", text)
        self.assertIn("逻辑任务 ID", text)
        self.assertIn("项目源码/repos 默认只读", text)
        self.assertIn("可回读", text)
        self.assertIn("任务实例", text)
        coordinator = (SKILL_DIR / "references" / "coordinator-protocol.md").read_text(encoding="utf-8")
        self.assertIn("任务目录不是公共 Skill 目录", coordinator)
        self.assertIn("不要求所有任务创建全部空文件/目录", coordinator)
        for name in ("index.md", "status.md", "summary.md", "handoff.md", "evidence.json", "queries/", "results/", "reports/", "evidence/"):
            self.assertIn(name, coordinator)
        self.assertIn("workers/<worker-id>/receipts/", coordinator)
        self.assertIn("dispatch/w*_spec.md", coordinator)
        self.assertIn("dispatch/launch.sh", coordinator)
        self.assertIn("dispatch/receipts/", coordinator)
        self.assertIn("scope.task_root", coordinator)
        self.assertIn("evidence_root", coordinator)
        worker = (SKILL_DIR / "references" / "worker-contract.md").read_text(encoding="utf-8")
        self.assertIn("slices/<slice-id>/evidence/", worker)
        self.assertIn("历史兼容", worker)
        self.assertIn("项目源码/repos 默认只读", worker)
        orca = (SKILL_DIR / "references" / "orca-integration.md").read_text(encoding="utf-8")
        self.assertIn("slices/<slice-id>/", orca)
        self.assertIn("workers/<worker-id>/", orca)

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

    def test_worker_spec_rejects_invalid_task_root(self):
        document = load_yaml_file(FIXTURES / "worker-spec.valid.yaml")
        for root, message in (
            ("/absolute/workspace/task/example-task", "legacy task/<task>"),
            ("/absolute/.agents/skills/general/tasks/example-project/example-task", "skills directory"),
            ("/absolute/workspace/tasks/example-project/../other-task", "must not contain '..'"),
        ):
            with self.subTest(root=root):
                document["scope"]["task_root"] = root
                errors = validate_worker_spec(document)
                self.assertTrue(any(message in item for item in errors), errors)

    def test_supervised_worker_spec_requires_checkpoints(self):
        document = load_yaml_file(FIXTURES / "worker-spec.valid.yaml")
        document.pop("checkpoints")
        errors = validate_worker_spec(document)
        self.assertTrue(any("require at least one checkpoint" in item for item in errors), errors)

    def test_three_required_checkpoint_kinds_pass(self):
        document = load_yaml_file(FIXTURES / "worker-spec.three-checkpoints.yaml")
        self.assertEqual(validate_worker_spec(document), [])
        ids = [item["id"] for item in document["checkpoints"]]
        self.assertEqual(ids, ["worker_started", "evidence_packet_ready", "deadline_or_stall"])

    def test_simple_task_exception_does_not_require_checkpoints(self):
        document = load_yaml_file(FIXTURES / "worker-spec.simple.yaml")
        self.assertEqual(document["task_mode"], "simple")
        self.assertEqual(validate_worker_spec(document), [])
        document["checkpoints"] = []
        self.assertEqual(validate_worker_spec(document), [])

    def test_checkpoint_requires_all_contract_fields(self):
        document = load_yaml_file(FIXTURES / "worker-spec.three-checkpoints.yaml")
        for key in ("id", "when", "inspect", "pass_condition", "on_miss", "next_action"):
            with self.subTest(key=key):
                candidate = load_yaml_file(FIXTURES / "worker-spec.three-checkpoints.yaml")
                del candidate["checkpoints"][0][key]
                errors = validate_worker_spec(candidate)
                self.assertTrue(any("missing required keys" in item for item in errors), errors)

    def test_checkpoint_when_requires_event_artifact_or_time(self):
        document = load_yaml_file(FIXTURES / "worker-spec.three-checkpoints.yaml")
        document["checkpoints"][0]["when"] = {}
        errors = validate_worker_spec(document)
        self.assertTrue(any("event, artifact, time" in item for item in errors), errors)

    def test_coordinator_receipt_fixture_validates(self):
        document = load_yaml_file(FIXTURES / "coordinator-receipt.valid.yaml")
        self.assertEqual(validate_coordinator_receipt(document), [])

    def test_coordinator_receipt_requires_known_result(self):
        document = load_yaml_file(FIXTURES / "coordinator-receipt.valid.yaml")
        document["result"] = "unknown"
        errors = validate_coordinator_receipt(document)
        self.assertTrue(any("receipt.result" in item for item in errors), errors)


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
        self.assertTrue(any("slices/S02/evidence/" in item for item in errors), errors)

    def test_public_skill_or_parent_escape_task_root_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["scope"]["task_root"] = "/tmp/../.agents/skills/general/supervised-delegation"
        errors = validate_evidence_packet(document)
        self.assertTrue(any("task_root" in item for item in errors), errors)

    def test_task_root_accepts_project_and_stable_fallback(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        for root in (
            "/absolute/workspace/tasks/example-project/example-task",
            "/absolute/workspace/tasks/_stable/example-task",
        ):
            with self.subTest(root=root):
                document["scope"]["task_root"] = root
                self.assertEqual(validate_evidence_packet(document), [])

    def test_task_root_rejects_legacy_task_and_missing_project(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        for root, message in (
            ("/absolute/workspace/task/example-task", "legacy task/<task>"),
            ("/absolute/workspace/tasks/example-task", "include both project and task"),
        ):
            with self.subTest(root=root):
                document["scope"]["task_root"] = root
                errors = validate_evidence_packet(document)
                self.assertTrue(any(message in item for item in errors), errors)

    def test_task_root_rejects_private_or_public_skill_directories(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        for root in (
            "/Users/example/.orca/bots/ai/skills/supervised-delegation/tasks/_stable/example-task",
            "/absolute/.agents/skills/general/tasks/example-project/example-task",
        ):
            with self.subTest(root=root):
                document["scope"]["task_root"] = root
                errors = validate_evidence_packet(document)
                self.assertTrue(any("skills directory" in item for item in errors), errors)

    def test_task_root_rejects_parent_escape(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["scope"]["task_root"] = "/absolute/workspace/tasks/../escape/example-task"
        errors = validate_evidence_packet(document)
        self.assertTrue(any("must not contain '..'" in item for item in errors), errors)

    def test_legacy_evidence_root_alias_still_validates(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["scope"]["evidence_root"] = document["scope"].pop("task_root")
        self.assertEqual(validate_evidence_packet(document), [])

    def test_evidence_path_parent_escape_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["evidence"][0]["path"] = "slices/S02/evidence/../../evil.md"
        errors = validate_evidence_packet(document)
        self.assertTrue(any("must not escape the task root" in item for item in errors), errors)

    def test_evidence_path_directory_prefix_is_rejected(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["evidence"][0]["path"] = "slices/S02/evidence/"
        errors = validate_evidence_packet(document)
        self.assertTrue(any("must name a file under" in item for item in errors), errors)

    def test_task_root_and_evidence_root_must_not_disagree(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["scope"]["evidence_root"] = "/absolute/workspace/tasks/example-project/other-task"
        errors = validate_evidence_packet(document)
        self.assertTrue(any("must not disagree" in item for item in errors), errors)

    def test_legacy_evidence_slice_path_is_still_accepted(self):
        document = load_yaml_file(FIXTURES / "evidence-packet.valid.yaml")
        document["evidence"][0]["path"] = "evidence/S02/gateway-timeout-summary.md"
        self.assertEqual(validate_evidence_packet(document), [])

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

    def test_state_task_root_supports_stable_and_rejects_escape(self):
        document = load_yaml_file(FIXTURES / "investigation-state.valid.yaml")
        document["scope"]["task_root"] = "/absolute/workspace/tasks/_stable/example-task"
        self.assertEqual(validate_investigation_state(document), [])
        document["scope"]["task_root"] = "/absolute/workspace/tasks/../escape/example-task"
        errors = validate_investigation_state(document)
        self.assertTrue(any("must not contain '..'" in item for item in errors), errors)


if __name__ == "__main__":
    unittest.main()
