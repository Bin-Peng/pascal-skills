#!/usr/bin/env python3
"""Offline, standard-library validation for supervised-delegation fixtures.

This module implements only the small YAML subset used by this skill's templates
and static fixtures: nested mappings, sequences, inline simple lists, and
scalars. It is deliberately not a general YAML parser and performs no I/O
outside the explicitly supplied paths. It never invokes Orca, the network, a
database, or any real environment. The lite helpers are optional static
assistance only: a passing result does not prove runtime wake-up, Bot
judgement, or runtime enforcement.

`investigation_id` remains the protocol's task logical identifier for
compatibility with existing Evidence Packets. `scope.task_root` is the
canonical directory field; legacy `scope.evidence_root` is accepted as an
alias during migration.
"""
from __future__ import annotations

import re
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class FixtureError(ValueError):
    """Malformed fixture input or unsupported static subset."""


INVESTIGATION_ID = re.compile(r"^inv-[a-z0-9][a-z0-9-]{0,63}$")
SLICE_ID = re.compile(r"^S[0-9]{2,}$")
PACKET_ID = re.compile(r"^ep-[a-z0-9-]+-S[0-9]{2,}-[0-9]+$")
HYPOTHESIS_ID = re.compile(r"^H[0-9]+$")
GAP_ID = re.compile(r"^G[0-9]+$")
TIMEZONE = re.compile(r"^(Z|[+-][0-9]{2}:[0-9]{2})$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")

EVIDENCE_STATUSES = {"collected", "empty", "failed", "not_queried"}
FINDING_STATUSES = {"supports", "contradicts", "insufficient"}
CONFIDENCE_LEVELS = {"low", "medium", "high"}
SENSITIVITY_LEVELS = {"low", "medium", "high"}
STOP_REASONS = {
    "stage_complete",
    "budget_exhausted",
    "blocked",
    "cancelled",
    "key_finding_reported",
    "needs_decision",
}
WAIT_REASONS = {
    "waiting_ack",
    "waiting_owner",
    "waiting_deadline",
    "blocked",
    "needs_decision",
}
STATE_STATUSES = {"active", "waiting_owner", "waiting_ack", "blocked", "closing", "closed"}
OUTCOMES = {"success", "partial", "blocked", "cancelled"}
HYPOTHESIS_STATUSES = {"open", "supported", "supported_pending_challenge", "contradicted", "insufficient"}
GAP_STATUSES = {"open", "resolved", "degraded", "blocking"}
WORKER_PHASES = {
    "dispatched",
    "running",
    "waiting_ack",
    "waiting_owner",
    "blocked",
    "completed",
    "failed",
    "stopped",
    "released",
}
NEXT_ACTIONS = {
    "verify_ack",
    "dispatch_slice",
    "verify_evidence",
    "challenge",
    "wait_event",
    "ask_owner",
    "close",
    "send_correction",
    "stop_or_retry",
    "partial_close",
}
PERMISSIONS = {"read_only", "authorized_change"}
TASK_MODES = {"simple", "supervised", "supervised-lite"}
LITE_WAKE_METHODS = {"ask", "short_task"}
LITE_DECISIONS = {"go", "redirect", "challenge", "stop", "accept", "partial", "reject", "insufficient"}
CHECKPOINT_KINDS = {
    "startup_confirmation",
    "stage_artifact",
    "risk_budget",
    "closure_acceptance",
}
CHECKPOINT_RESULTS = {"pass", "partial", "missed", "blocked", "contradicted"}


class _YamlSubsetParser:
    def __init__(self, text: str) -> None:
        self.tokens: list[tuple[int, str, int]] = []
        for lineno, raw in enumerate(text.splitlines(), 1):
            if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
                raise FixtureError(f"line {lineno}: tabs are not supported in indentation")
            line = _strip_comment(raw).rstrip()
            if not line.strip():
                continue
            indent = len(line) - len(line.lstrip(" "))
            self.tokens.append((indent, line.strip(), lineno))
        self.index = 0

    def parse(self) -> Any:
        if not self.tokens:
            raise FixtureError("empty document")
        value = self._parse_block(self.tokens[0][0])
        if self.index != len(self.tokens):
            _, _, lineno = self.tokens[self.index]
            raise FixtureError(f"line {lineno}: unexpected trailing content")
        return value

    def _parse_block(self, indent: int) -> Any:
        token_indent, text, _ = self.tokens[self.index]
        if token_indent != indent:
            raise FixtureError("invalid indentation")
        if text.startswith("- "):
            return self._parse_sequence(indent)
        return self._parse_mapping(indent)

    def _parse_mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while self.index < len(self.tokens):
            token_indent, text, lineno = self.tokens[self.index]
            if token_indent < indent:
                break
            if token_indent > indent:
                raise FixtureError(f"line {lineno}: unexpected indentation")
            if text.startswith("- "):
                break
            key, value = self._parse_pair(text, lineno)
            if key in result:
                raise FixtureError(f"line {lineno}: duplicate key {key!r}")
            self.index += 1
            if value == "":
                if self.index < len(self.tokens) and self.tokens[self.index][0] > indent:
                    result[key] = self._parse_block(self.tokens[self.index][0])
                else:
                    result[key] = None
            else:
                result[key] = _parse_scalar(value, lineno)
        return result

    def _parse_sequence(self, indent: int) -> list[Any]:
        result: list[Any] = []
        while self.index < len(self.tokens):
            token_indent, text, lineno = self.tokens[self.index]
            if token_indent < indent:
                break
            if token_indent > indent:
                raise FixtureError(f"line {lineno}: unexpected indentation")
            if not text.startswith("- "):
                break
            rest = text[2:].strip()
            self.index += 1
            if not rest:
                if self.index < len(self.tokens) and self.tokens[self.index][0] > indent:
                    result.append(self._parse_block(self.tokens[self.index][0]))
                else:
                    result.append(None)
                continue
            if _looks_like_mapping_entry(rest):
                map_indent = indent + 2
                key, value = self._parse_pair(rest, lineno)
                item: dict[str, Any] = {}
                if value == "":
                    if self.index < len(self.tokens) and self.tokens[self.index][0] > map_indent:
                        item[key] = self._parse_block(self.tokens[self.index][0])
                    else:
                        item[key] = None
                else:
                    item[key] = _parse_scalar(value, lineno)
                if self.index < len(self.tokens) and self.tokens[self.index][0] > indent:
                    if self.tokens[self.index][0] != map_indent:
                        raise FixtureError(
                            f"line {self.tokens[self.index][2]}: sequence mapping indentation must be {map_indent}"
                        )
                    continuation = self._parse_mapping(map_indent)
                    for extra_key, extra_value in continuation.items():
                        if extra_key in item:
                            raise FixtureError(f"duplicate key {extra_key!r} in sequence mapping")
                        item[extra_key] = extra_value
                result.append(item)
            else:
                result.append(_parse_scalar(rest, lineno))
                if self.index < len(self.tokens) and self.tokens[self.index][0] > indent:
                    raise FixtureError(f"line {self.tokens[self.index][2]}: scalar sequence item cannot have a nested block")
        return result

    def _parse_pair(self, text: str, lineno: int) -> tuple[str, str]:
        key, separator, value = text.partition(":")
        if not separator:
            raise FixtureError(f"line {lineno}: expected key: value")
        key = key.strip()
        if not key:
            raise FixtureError(f"line {lineno}: empty key")
        return key, value.strip()


def _strip_comment(line: str) -> str:
    quote: str | None = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            continue
        if char == "#" and quote is None and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _looks_like_mapping_entry(text: str) -> bool:
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            continue
        if char == ":" and quote is None:
            return True
    return False


def _parse_inline_list(body: str, lineno: int) -> list[Any]:
    items: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escaped = False
    for char in body:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if quote == '"' and char == "\\":
            current.append(char)
            escaped = True
            continue
        if char in {"'", '"'}:
            current.append(char)
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            continue
        if char == "," and quote is None:
            items.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    if quote is not None:
        raise FixtureError(f"line {lineno}: unterminated quote in inline list")
    items.append("".join(current).strip())
    if len(items) == 1 and items[0] == "":
        return []
    return [_parse_scalar(item, lineno) for item in items]


def _parse_scalar(value: str, lineno: int) -> Any:
    if value == "[]":
        return []
    if value == "{}":
        return {}
    if value.startswith("[") and value.endswith("]"):
        return _parse_inline_list(value[1:-1], lineno)
    if value.startswith("[") or value.endswith("]"):
        raise FixtureError(f"line {lineno}: malformed inline list")
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise FixtureError(f"line {lineno}: invalid double-quoted scalar") from exc
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if value in {"null", "~"}:
        return None
    if value in {"true", "false"}:
        return value == "true"
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", value):
        return float(value)
    return value


def load_yaml_file(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise FixtureError(f"cannot read {path}: {exc}") from exc
    return _YamlSubsetParser(text).parse()


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _required_mapping(value: Any, where: str, keys: set[str], errors: list[str]) -> bool:
    if not isinstance(value, dict):
        errors.append(f"{where}: must be a mapping")
        return False
    missing = sorted(keys - set(value))
    if missing:
        errors.append(f"{where}: missing required keys {missing}")
        return False
    return True


def _timezone_from_label(label: str) -> timezone | None:
    if label == "Z":
        return timezone.utc
    if not TIMEZONE.fullmatch(label):
        return None
    sign = 1 if label[0] == "+" else -1
    hours = int(label[1:3])
    minutes = int(label[4:6])
    if hours > 23 or minutes > 59:
        return None
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def _check_time_window(value: Any, where: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{where}: must be a mapping")
        return
    for key in ("start", "end", "timezone"):
        if key not in value:
            errors.append(f"{where}: missing required key {key!r}")
    if errors and any(item.startswith(where + ":") for item in errors):
        return
    label = value.get("timezone")
    if not isinstance(label, str) or _timezone_from_label(label) is None:
        errors.append(f"{where}.timezone: must be an explicit offset such as +07:00 or Z")
        return
    parsed: dict[str, datetime] = {}
    for key in ("start", "end"):
        raw = value.get(key)
        if not _is_nonempty_string(raw):
            errors.append(f"{where}.{key}: must be a non-empty ISO8601 timestamp")
            continue
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            errors.append(f"{where}.{key}: invalid ISO8601 timestamp")
            continue
        if moment.tzinfo is None or moment.utcoffset() is None:
            errors.append(f"{where}.{key}: must include an explicit timezone")
            continue
        parsed[key] = moment
    if len(parsed) != 2:
        return
    expected_tz = _timezone_from_label(label)
    if parsed["start"].utcoffset() != expected_tz.utcoffset(None):
        errors.append(f"{where}.start: timezone does not match {label}")
    if parsed["end"].utcoffset() != expected_tz.utcoffset(None):
        errors.append(f"{where}.end: timezone does not match {label}")
    if parsed["start"] >= parsed["end"]:
        errors.append(f"{where}: start must be before end")


def _is_safe_task_segment(segment: Any) -> bool:
    return (
        isinstance(segment, str)
        and bool(segment)
        and segment not in {".", ".."}
        and segment.strip() == segment
    )


def _check_task_root(root: Any, where: str, errors: list[str]) -> None:
    if not _is_nonempty_string(root) or not root.startswith("/"):
        errors.append(f"{where}: task_root must be an absolute task directory")
        return
    if root != root.strip():
        errors.append(f"{where}: task_root must not have leading or trailing whitespace")
        return
    if "\\" in root:
        errors.append(f"{where}: task_root must use POSIX path separators")
        return
    parts = Path(root).parts
    if ".." in parts:
        errors.append(f"{where}: task_root must not contain '..'")
        return
    if len(parts) >= 2 and parts[-2] == "task":
        errors.append(
            f"{where}: legacy task/<task> is historical/temporary; "
            "use tasks/<project>/<task> (or tasks/_stable/<task>)"
        )
        return
    if len(parts) >= 2 and parts[-2] == "tasks":
        errors.append(
            f"{where}: task_root must include both project and task; "
            "use tasks/<project>/<task> (or tasks/_stable/<task>)"
        )
        return
    if len(parts) < 4 or parts[-3] != "tasks":
        errors.append(
            f"{where}: task_root must end with tasks/<project>/<task> "
            "(use _stable as project when there is no project)"
        )
        return
    task_index = len(parts) - 3
    if any(part.lower() == "skills" for part in parts[:task_index]):
        errors.append(f"{where}: task_root must not live under a public or private skills directory")
        return
    project, task = parts[-2], parts[-1]
    if not _is_safe_task_segment(project) or not _is_safe_task_segment(task):
        errors.append(f"{where}: task_root project and task segments must be non-empty path segments")


def _check_scope_task_root(scope: dict[str, Any], where: str, errors: list[str]) -> None:
    keys = [key for key in ("task_root", "evidence_root") if key in scope]
    if not keys:
        errors.append(f"{where}: missing required key 'task_root'")
        return
    for key in keys:
        label = f"{where}.{key}" + (" (legacy alias of task_root)" if key == "evidence_root" else "")
        _check_task_root(scope[key], label, errors)
    if "task_root" in scope and "evidence_root" in scope and scope["task_root"] != scope["evidence_root"]:
        errors.append(f"{where}: task_root and legacy evidence_root must not disagree")


def _check_evidence_path(value: Any, slice_id: Any, where: str, errors: list[str]) -> None:
    if not _is_nonempty_string(value):
        errors.append(f"{where}: path must be a non-empty relative path")
        return
    if value.startswith("/") or "\\" in value or ".." in Path(value).parts:
        errors.append(f"{where}: path must be relative and must not escape the task root")
        return
    if not isinstance(slice_id, str) or not SLICE_ID.fullmatch(slice_id):
        errors.append(f"{where}: expected a valid slice_id before checking the evidence path")
        return
    recommended = f"slices/{slice_id}/evidence/"
    legacy = f"evidence/{slice_id}/"
    for prefix in (recommended, legacy):
        if value.startswith(prefix) and len(value) > len(prefix):
            return
    errors.append(
        f"{where}: path must name a file under {recommended} "
        f"(or legacy {legacy}) for slice {slice_id}"
    )


def _check_iso_timestamp(value: Any, where: str, errors: list[str], allow_null: bool = False) -> None:
    if value is None and allow_null:
        return
    if not _is_nonempty_string(value):
        errors.append(f"{where}: must be an ISO8601 timestamp")
        return
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        errors.append(f"{where}: invalid ISO8601 timestamp")
        return
    if moment.tzinfo is None or moment.utcoffset() is None:
        errors.append(f"{where}: timestamp must include an explicit timezone")


def _check_id_list(value: Any, where: str, errors: list[str], pattern: re.Pattern[str] | None = None) -> None:
    if not isinstance(value, list):
        errors.append(f"{where}: must be a list")
        return
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not _is_nonempty_string(item):
            errors.append(f"{where}[{index}]: must be a non-empty identifier")
            continue
        if pattern is not None and not pattern.fullmatch(item):
            errors.append(f"{where}[{index}]: identifier {item!r} has the wrong format")
        if item in seen:
            errors.append(f"{where}[{index}]: duplicate identifier {item!r}")
        seen.add(item)


def _check_nonempty_string_list(value: Any, where: str, errors: list[str]) -> None:
    if not isinstance(value, list) or not value or not all(_is_nonempty_string(item) for item in value):
        errors.append(f"{where}: must be a non-empty list of non-empty strings")


def _check_relative_path(value: Any, where: str, errors: list[str]) -> None:
    if not _is_nonempty_string(value):
        errors.append(f"{where}: must be a non-empty relative path")
        return
    if value.startswith("/") or "\\" in value or ".." in Path(value).parts:
        errors.append(f"{where}: path must be relative and must not escape the task root")


def _check_inspect(value: Any, where: str, errors: list[str]) -> None:
    if _is_nonempty_string(value):
        return
    if not isinstance(value, list) or not value or not all(_is_nonempty_string(item) for item in value):
        errors.append(f"{where}: must be a non-empty string or a non-empty list of non-empty strings")


def _check_checkpoint_when(value: Any, where: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{where}: must be a mapping with at least one of event, artifact, time")
        return
    unknown = sorted(set(value) - {"event", "artifact", "time"})
    if unknown:
        errors.append(f"{where}: unknown trigger keys {unknown}")
    if not any(key in value for key in ("event", "artifact", "time")):
        errors.append(f"{where}: must define at least one of event, artifact, time")
    for key in ("event", "artifact"):
        if key in value and not _is_nonempty_string(value[key]):
            errors.append(f"{where}.{key}: must be a non-empty string")
    if "time" in value:
        _check_iso_timestamp(value["time"], f"{where}.time", errors)


def _check_checkpoints(value: Any, where: str, errors: list[str]) -> None:
    if not isinstance(value, list) or not value:
        errors.append(f"{where}: must be a non-empty list of checkpoint mappings")
        return
    seen_ids: set[str] = set()
    for index, checkpoint in enumerate(value):
        checkpoint_where = f"{where}[{index}]"
        required = {
            "id",
            "when",
            "inspect",
            "pass_condition",
            "on_miss",
            "next_action",
        }
        if not _required_mapping(checkpoint, checkpoint_where, required, errors):
            continue
        checkpoint_id = checkpoint["id"]
        if not _is_nonempty_string(checkpoint_id):
            errors.append(f"{checkpoint_where}.id: must be a non-empty string")
        elif checkpoint_id in seen_ids:
            errors.append(f"{checkpoint_where}.id: duplicate checkpoint id {checkpoint_id!r}")
        else:
            seen_ids.add(checkpoint_id)
        if "kind" in checkpoint and checkpoint["kind"] not in CHECKPOINT_KINDS:
            errors.append(f"{checkpoint_where}.kind: must be one of {sorted(CHECKPOINT_KINDS)}")
        _check_checkpoint_when(checkpoint["when"], f"{checkpoint_where}.when", errors)
        _check_inspect(checkpoint["inspect"], f"{checkpoint_where}.inspect", errors)
        for key in ("pass_condition", "on_miss", "next_action"):
            if not _is_nonempty_string(checkpoint[key]):
                errors.append(f"{checkpoint_where}.{key}: must be a non-empty string")


def validate_coordinator_receipt(document: Any) -> list[str]:
    errors: list[str] = []
    required = {
        "schema_version",
        "receipt_id",
        "investigation_id",
        "slice_id",
        "checked_at",
        "checkpoint_id",
        "result",
        "observed",
        "evidence_paths",
        "next_action",
        "state_revision",
    }
    if not _required_mapping(document, "receipt", required, errors):
        return errors
    if document["schema_version"] != 1:
        errors.append("receipt.schema_version: must be 1")
    if not _is_nonempty_string(document["receipt_id"]):
        errors.append("receipt.receipt_id: must be a non-empty string")
    if not _is_nonempty_string(document["investigation_id"]) or not INVESTIGATION_ID.fullmatch(document["investigation_id"]):
        errors.append("receipt.investigation_id: must match inv-<slug>")
    if not _is_nonempty_string(document["slice_id"]) or not SLICE_ID.fullmatch(document["slice_id"]):
        errors.append("receipt.slice_id: must match S<digits>")
    _check_iso_timestamp(document["checked_at"], "receipt.checked_at", errors)
    if not _is_nonempty_string(document["checkpoint_id"]):
        errors.append("receipt.checkpoint_id: must be a non-empty string")
    if "checkpoint_kind" in document and document["checkpoint_kind"] not in CHECKPOINT_KINDS:
        errors.append(f"receipt.checkpoint_kind: must be one of {sorted(CHECKPOINT_KINDS)}")
    if document["result"] not in CHECKPOINT_RESULTS:
        errors.append(f"receipt.result: must be one of {sorted(CHECKPOINT_RESULTS)}")
    if not _is_nonempty_string(document["observed"]):
        errors.append("receipt.observed: must be a non-empty string")
    paths = document["evidence_paths"]
    if not isinstance(paths, list) or not paths:
        errors.append("receipt.evidence_paths: must be a non-empty list of relative paths")
    else:
        for index, path in enumerate(paths):
            _check_relative_path(path, f"receipt.evidence_paths[{index}]", errors)
    next_action = document["next_action"]
    if _required_mapping(next_action, "receipt.next_action", {"type", "summary"}, errors):
        if next_action["type"] not in NEXT_ACTIONS:
            errors.append(f"receipt.next_action.type: must be one of {sorted(NEXT_ACTIONS)}")
        if not _is_nonempty_string(next_action["summary"]):
            errors.append("receipt.next_action.summary: must be a non-empty string")
    if not _is_integer(document["state_revision"]) or document["state_revision"] < 1:
        errors.append("receipt.state_revision: must be a positive integer")
    return errors


def validate_evidence_packet(document: Any) -> list[str]:
    errors: list[str] = []
    required = {
        "schema_version",
        "packet_id",
        "investigation_id",
        "slice_id",
        "instruction_version",
        "task",
        "question",
        "scope",
        "evidence",
        "finding",
        "uncertainty",
        "next_step",
        "stop_reason",
        "wait_reason",
    }
    if not _required_mapping(document, "packet", required, errors):
        return errors
    if document["schema_version"] != 1:
        errors.append("packet.schema_version: must be 1")
    if not _is_nonempty_string(document["packet_id"]) or not PACKET_ID.fullmatch(document["packet_id"]):
        errors.append("packet.packet_id: must match ep-<investigation>-<slice>-<number>")
    if not _is_nonempty_string(document["investigation_id"]) or not INVESTIGATION_ID.fullmatch(document["investigation_id"]):
        errors.append("packet.investigation_id: must match inv-<slug>")
    slice_id = document["slice_id"]
    if not _is_nonempty_string(slice_id) or not SLICE_ID.fullmatch(slice_id):
        errors.append("packet.slice_id: must match S<digits>")
        slice_id = None
    if not _is_integer(document["instruction_version"]) or document["instruction_version"] < 1:
        errors.append("packet.instruction_version: must be a positive integer")
    if not _is_nonempty_string(document["question"]):
        errors.append("packet.question: must be a non-empty string")

    task = document["task"]
    task_required = {"task_id", "dispatch_id", "round", "follow_up_receipt"}
    if _required_mapping(task, "packet.task", task_required, errors):
        for key in ("task_id", "dispatch_id", "round"):
            if not _is_nonempty_string(task[key]):
                errors.append(f"packet.task.{key}: must be a non-empty string")
        if task["follow_up_receipt"] is not None and not _is_nonempty_string(task["follow_up_receipt"]):
            errors.append("packet.task.follow_up_receipt: must be null or a non-empty receipt string")

    scope = document["scope"]
    scope_required = {"environment", "time_window", "filters", "exclusions", "sampling"}
    if _required_mapping(scope, "packet.scope", scope_required, errors):
        if not _is_nonempty_string(scope["environment"]):
            errors.append("packet.scope.environment: must be a non-empty string")
        _check_scope_task_root(scope, "packet.scope", errors)
        _check_time_window(scope["time_window"], "packet.scope.time_window", errors)
        for key in ("filters", "exclusions"):
            if not isinstance(scope[key], list) or not all(_is_nonempty_string(item) for item in scope[key]):
                errors.append(f"packet.scope.{key}: must be a list of non-empty strings")
        if not _is_nonempty_string(scope["sampling"]):
            errors.append("packet.scope.sampling: must be a non-empty string")

    evidence = document["evidence"]
    if not isinstance(evidence, list) or not evidence:
        errors.append("packet.evidence: must be a non-empty list")
    else:
        seen_ids: set[str] = set()
        for index, item in enumerate(evidence):
            where = f"packet.evidence[{index}]"
            item_required = {
                "id",
                "type",
                "source",
                "path",
                "status",
                "sample_size",
                "collected_at",
                "reproducible",
                "sha256",
                "sensitivity",
            }
            if not _required_mapping(item, where, item_required, errors):
                continue
            if not _is_nonempty_string(item["id"]) or item["id"] in seen_ids:
                errors.append(f"{where}.id: must be a unique non-empty identifier")
            else:
                seen_ids.add(item["id"])
            for key in ("type", "source"):
                if not _is_nonempty_string(item[key]):
                    errors.append(f"{where}.{key}: must be a non-empty string")
            _check_evidence_path(item["path"], slice_id, f"{where}.path", errors)
            status = item["status"]
            if status not in EVIDENCE_STATUSES:
                errors.append(f"{where}.status: must be one of {sorted(EVIDENCE_STATUSES)}")
            if not _is_integer(item["sample_size"]) or item["sample_size"] < 0:
                errors.append(f"{where}.sample_size: must be a non-negative integer")
            elif status in {"empty", "not_queried"} and item["sample_size"] != 0:
                errors.append(f"{where}.sample_size: must be 0 when status is {status}")
            _check_iso_timestamp(
                item["collected_at"], f"{where}.collected_at", errors, allow_null=status in {"not_queried", "failed"}
            )
            if not isinstance(item["reproducible"], bool):
                errors.append(f"{where}.reproducible: must be a boolean")
            if item["sha256"] is not None and (
                not isinstance(item["sha256"], str) or not SHA256.fullmatch(item["sha256"])
            ):
                errors.append(f"{where}.sha256: must be null or a 64-character lowercase SHA-256")
            if item["sensitivity"] not in SENSITIVITY_LEVELS:
                errors.append(f"{where}.sensitivity: must be one of {sorted(SENSITIVITY_LEVELS)}")

    finding = document["finding"]
    finding_required = {"status", "hypotheses", "observation", "interpretation"}
    if _required_mapping(finding, "packet.finding", finding_required, errors):
        if finding["status"] not in FINDING_STATUSES:
            errors.append(f"packet.finding.status: must be one of {sorted(FINDING_STATUSES)}")
        _check_id_list(finding["hypotheses"], "packet.finding.hypotheses", errors, HYPOTHESIS_ID)
        if not isinstance(finding["hypotheses"], list) or not finding["hypotheses"]:
            errors.append("packet.finding.hypotheses: must contain at least one hypothesis id")
        for key in ("observation", "interpretation"):
            if not _is_nonempty_string(finding[key]):
                errors.append(f"packet.finding.{key}: must be a non-empty string")

    uncertainty = document["uncertainty"]
    uncertainty_required = {"confidence", "gaps", "biases", "uncovered"}
    if _required_mapping(uncertainty, "packet.uncertainty", uncertainty_required, errors):
        if uncertainty["confidence"] not in CONFIDENCE_LEVELS:
            errors.append(f"packet.uncertainty.confidence: must be one of {sorted(CONFIDENCE_LEVELS)}")
        for key in ("gaps", "biases", "uncovered"):
            value = uncertainty[key]
            if not isinstance(value, list) or not all(_is_nonempty_string(item) for item in value):
                errors.append(f"packet.uncertainty.{key}: must be a list of non-empty strings")

    if not _is_nonempty_string(document["next_step"]):
        errors.append("packet.next_step: must be a non-empty string")
    stop_reason = document["stop_reason"]
    wait_reason = document["wait_reason"]
    if stop_reason is not None and stop_reason not in STOP_REASONS:
        errors.append(f"packet.stop_reason: must be null or one of {sorted(STOP_REASONS)}")
    if wait_reason is not None and wait_reason not in WAIT_REASONS:
        errors.append(f"packet.wait_reason: must be null or one of {sorted(WAIT_REASONS)}")
    if stop_reason is None and wait_reason is None:
        errors.append("packet.stop_reason/packet.wait_reason: at least one must be set")
    return errors


def _validate_reason_fields(document: dict[str, Any], where: str, errors: list[str], require_one: bool) -> None:
    stop_reason = document.get("stop_reason")
    wait_reason = document.get("wait_reason")
    if stop_reason is not None and stop_reason not in STOP_REASONS:
        errors.append(f"{where}.stop_reason: must be null or one of {sorted(STOP_REASONS)}")
    if wait_reason is not None and wait_reason not in WAIT_REASONS:
        errors.append(f"{where}.wait_reason: must be null or one of {sorted(WAIT_REASONS)}")
    if require_one and stop_reason is None and wait_reason is None:
        errors.append(f"{where}: stop_reason or wait_reason must be set")


def validate_lite_worker_spec(document: Any) -> list[str]:
    """Optional offline helper for supervised-lite dispatch notes.

    The protocol intentionally allows natural-language lite dispatches. This
    validator only checks optionally structured notes; a pass is never proof
    of runtime wake-up or effective coordinator judgement.
    """
    errors: list[str] = []
    required = {
        "question",
        "slice_id",
        "instruction_version",
        "scope",
        "b1",
        "deadline",
    }
    if not _required_mapping(document, "lite_spec", required, errors):
        return errors
    if document.get("task_mode", "supervised-lite") != "supervised-lite":
        errors.append("lite_spec.task_mode: must be supervised-lite")
    if not _is_nonempty_string(document["slice_id"]) or not SLICE_ID.fullmatch(document["slice_id"]):
        errors.append("lite_spec.slice_id: must match S<digits>")
    if not _is_integer(document["instruction_version"]) or document["instruction_version"] < 1:
        errors.append("lite_spec.instruction_version: must be a positive integer")
    if not _is_nonempty_string(document["question"]):
        errors.append("lite_spec.question: must be a non-empty string")

    scope = document["scope"]
    scope_required = {"environment", "time_window", "allowed", "prohibited"}
    if _required_mapping(scope, "lite_spec.scope", scope_required, errors):
        budget = scope.get("budget", scope.get("query_budget"))
        if not _is_nonempty_string(budget):
            errors.append("lite_spec.scope.budget: must be a non-empty string")
        for key in ("environment",):
            if not _is_nonempty_string(scope[key]):
                errors.append(f"lite_spec.scope.{key}: must be a non-empty string")
        _check_time_window(scope["time_window"], "lite_spec.scope.time_window", errors)
        for key in ("allowed", "prohibited"):
            values = scope[key]
            if not isinstance(values, list) or not values or not all(_is_nonempty_string(item) for item in values):
                errors.append(f"lite_spec.scope.{key}: must be a non-empty list of non-empty strings")
        if isinstance(scope["allowed"], list) and isinstance(scope["prohibited"], list):
            overlap = set(scope["allowed"]) & set(scope["prohibited"])
            if overlap:
                errors.append(f"lite_spec.scope.allowed/prohibited: conflicting actions {sorted(overlap)}")
            high_risk = {
                "write_database",
                "update_database",
                "delete_data",
                "delete",
                "restart_service",
                "restart",
                "external_send",
                "production_change",
            }
            if any(item in high_risk for item in scope["allowed"] if isinstance(item, str)):
                errors.append("lite_spec.scope.allowed: high-risk actions require supervised full, not supervised-lite")

    b1 = document["b1"]
    b1_required = {"criterion", "artifact", "wake_method"}
    if _required_mapping(b1, "lite_spec.b1", b1_required, errors):
        for key in ("criterion", "artifact"):
            if not _is_nonempty_string(b1[key]):
                errors.append(f"lite_spec.b1.{key}: must be a non-empty string")
        if b1["wake_method"] not in LITE_WAKE_METHODS:
            errors.append(f"lite_spec.b1.wake_method: must be one of {sorted(LITE_WAKE_METHODS)}")
        if "event_id" in b1 and not _is_nonempty_string(b1["event_id"]):
            errors.append("lite_spec.b1.event_id: must be a non-empty string")
    _check_iso_timestamp(document["deadline"], "lite_spec.deadline", errors)
    return errors


def validate_lite_decision(document: Any, batch: bool = False) -> list[str]:
    """Validate a Bot-authored supervised-lite decision record (static only)."""
    errors: list[str] = []
    required = {
        "time",
        "slice_id",
        "instruction_version",
        "event_id",
        "checkpoint",
        "evidence_paths",
        "decision",
        "reason",
        "excluded",
        "remaining_gaps",
        "next_boundary",
    }
    if not _required_mapping(document, "lite_decision", required, errors):
        return errors
    _check_iso_timestamp(document["time"], "lite_decision.time", errors)
    if not _is_nonempty_string(document["slice_id"]) or not SLICE_ID.fullmatch(document["slice_id"]):
        errors.append("lite_decision.slice_id: must match S<digits>")
    if not _is_integer(document["instruction_version"]) or document["instruction_version"] < 1:
        errors.append("lite_decision.instruction_version: must be a positive integer")
    if not _is_nonempty_string(document["event_id"]):
        errors.append("lite_decision.event_id: must be a non-empty string")
    if not _is_nonempty_string(document["checkpoint"]):
        errors.append("lite_decision.checkpoint: must be a non-empty string")
    paths = document["evidence_paths"]
    if not isinstance(paths, list) or not paths:
        errors.append("lite_decision.evidence_paths: must be a non-empty list of relative paths")
    else:
        for index, path in enumerate(paths):
            _check_relative_path(path, f"lite_decision.evidence_paths[{index}]", errors)
    if document["decision"] not in LITE_DECISIONS:
        errors.append(f"lite_decision.decision: must be one of {sorted(LITE_DECISIONS)}")
    for key in ("reason", "next_boundary"):
        if not _is_nonempty_string(document[key]):
            errors.append(f"lite_decision.{key}: must be a non-empty string")
    for key in ("excluded", "remaining_gaps"):
        values = document[key]
        if not isinstance(values, list) or not all(_is_nonempty_string(item) for item in values):
            errors.append(f"lite_decision.{key}: must be a list of non-empty strings")
    if "evidence_read" in document and not isinstance(document["evidence_read"], bool):
        errors.append("lite_decision.evidence_read: must be a boolean")
    if "review_note" in document and not _is_nonempty_string(document["review_note"]):
        errors.append("lite_decision.review_note: must be a non-empty string")
    if document["decision"] == "go":
        # Static hints only: these are structural contradiction checks, not a
        # semantic judgement that the evidence actually supports the reason.
        if document.get("evidence_read") is False:
            errors.append("lite_decision.evidence_read: contradictory with decision go (false); do not claim evidence was read")
        if isinstance(document["excluded"], list) and not document["excluded"]:
            errors.append("lite_decision.excluded: go requires at least one exclusion item (static review hint; not a semantic proof)")
        if isinstance(document["remaining_gaps"], list) and not document["remaining_gaps"]:
            errors.append("lite_decision.remaining_gaps: go requires at least one remaining gap (static review hint; not a semantic proof)")
    if batch or "decision_batch" in document:
        group = document.get("decision_batch")
        if not _required_mapping(group, "lite_decision.decision_batch", {"batch_id", "join_key", "time_window"}, errors):
            return errors
        for key in ("batch_id", "join_key"):
            if not _is_nonempty_string(group[key]):
                errors.append(f"lite_decision.decision_batch.{key}: must be a non-empty string")
        _check_time_window(group["time_window"], "lite_decision.decision_batch.time_window", errors)
        if "isolation" in group and group["isolation"] not in {"independent", "shared_conflict"}:
            errors.append("lite_decision.decision_batch.isolation: must be independent or shared_conflict")
        if group.get("isolation") == "shared_conflict" and document["decision"] == "go":
            errors.append("lite_decision.decision_batch: shared_conflict must pause affected branch, not go")
        if "slice_ids" in group:
            slices = group["slice_ids"]
            if not isinstance(slices, list) or len(slices) < 2 or not all(_is_nonempty_string(item) for item in slices):
                errors.append("lite_decision.decision_batch.slice_ids: must list at least two slice ids")
            elif document.get("slice_id") not in slices:
                errors.append("lite_decision.decision_batch.slice_ids: must include this record's slice_id")
    return errors


def validate_lite_decision_log(records: Any) -> list[str]:
    """Validate append-only lite decisions and de-duplicate event keys."""
    errors: list[str] = []
    if not isinstance(records, list) or not records:
        return ["lite_decisions: must be a non-empty list of decision mappings"]
    seen: set[tuple[Any, Any, Any]] = set()
    batch_shapes: dict[str, tuple[Any, Any]] = {}
    for index, record in enumerate(records):
        prefix_errors: list[str] = []
        local = validate_lite_decision(record)
        prefix_errors.extend(f"lite_decisions[{index}]: {item}" for item in local)
        if isinstance(record, dict) and not local:
            key = (record.get("slice_id"), record.get("instruction_version"), record.get("event_id"))
            if key in seen:
                errors.append(f"lite_decisions[{index}]: duplicate event key {key!r}")
            seen.add(key)
            batch = record.get("decision_batch")
            if isinstance(batch, dict):
                batch_id = batch.get("batch_id")
                shape = (batch.get("join_key"), batch.get("time_window"))
                if batch_id in batch_shapes and batch_shapes[batch_id] != shape:
                    errors.append(
                        f"lite_decisions[{index}]: batch {batch_id!r} must share join_key and time_window"
                    )
                batch_shapes[batch_id] = shape
        errors.extend(prefix_errors)
    return errors


def validate_worker_spec(document: Any) -> list[str]:
    errors: list[str] = []
    required = {
        "schema_version",
        "investigation_id",
        "slice_id",
        "instruction_version",
        "question",
        "hypotheses",
        "scope",
        "input_evidence",
        "deliverable",
        "report_events",
        "deadline",
        "stop_conditions",
    }
    if not _required_mapping(document, "spec", required, errors):
        return errors
    if document["schema_version"] != 1:
        errors.append("spec.schema_version: must be 1")
    task_mode = document.get("task_mode", "supervised")
    if task_mode not in TASK_MODES:
        errors.append(f"spec.task_mode: must be one of {sorted(TASK_MODES)}")
    if not _is_nonempty_string(document["investigation_id"]) or not INVESTIGATION_ID.fullmatch(document["investigation_id"]):
        errors.append("spec.investigation_id: must match inv-<slug>")
    if not _is_nonempty_string(document["slice_id"]) or not SLICE_ID.fullmatch(document["slice_id"]):
        errors.append("spec.slice_id: must match S<digits>")
    if not _is_integer(document["instruction_version"]) or document["instruction_version"] < 1:
        errors.append("spec.instruction_version: must be a positive integer")
    if not _is_nonempty_string(document["question"]):
        errors.append("spec.question: must be a non-empty string")
    _check_id_list(document["hypotheses"], "spec.hypotheses", errors, HYPOTHESIS_ID)
    if not isinstance(document["hypotheses"], list) or not document["hypotheses"]:
        errors.append("spec.hypotheses: must contain at least one hypothesis id")

    scope = document["scope"]
    scope_required = {
        "environment",
        "workspace",
        "time_window",
        "allowed",
        "prohibited",
        "query_budget",
    }
    if _required_mapping(scope, "spec.scope", scope_required, errors):
        for key in ("environment", "workspace", "query_budget"):
            if not _is_nonempty_string(scope[key]):
                errors.append(f"spec.scope.{key}: must be a non-empty string")
        _check_scope_task_root(scope, "spec.scope", errors)
        _check_time_window(scope["time_window"], "spec.scope.time_window", errors)
        for key in ("allowed", "prohibited"):
            if not isinstance(scope[key], list) or not all(_is_nonempty_string(item) for item in scope[key]):
                errors.append(f"spec.scope.{key}: must be a list of non-empty strings")
        if isinstance(scope["allowed"], list) and isinstance(scope["prohibited"], list):
            overlap = set(scope["allowed"]) & set(scope["prohibited"])
            if overlap:
                errors.append(f"spec.scope.allowed/prohibited: conflicting actions {sorted(overlap)}")
        if not isinstance(scope["allowed"], list) or not scope["allowed"]:
            errors.append("spec.scope.allowed: must contain at least one action")

    _check_id_list(document["input_evidence"], "spec.input_evidence", errors)
    if not _is_nonempty_string(document["deliverable"]):
        errors.append("spec.deliverable: must be a non-empty string")
    checkpoints = document.get("checkpoints")
    if task_mode == "supervised":
        if not checkpoints:
            errors.append("spec.checkpoints: supervised specs require at least one checkpoint")
        else:
            _check_checkpoints(checkpoints, "spec.checkpoints", errors)
    elif task_mode == "supervised-lite":
        # Full YAML/checkpoints are optional for lite; only validate them if supplied.
        if checkpoints is not None and checkpoints != []:
            _check_checkpoints(checkpoints, "spec.checkpoints", errors)
    elif checkpoints is not None and checkpoints != []:
        _check_checkpoints(checkpoints, "spec.checkpoints", errors)
    for key in ("report_events", "stop_conditions"):
        _check_nonempty_string_list(document[key], f"spec.{key}", errors)
    _check_iso_timestamp(document["deadline"], "spec.deadline", errors)
    return errors


def validate_investigation_state(document: Any) -> list[str]:
    errors: list[str] = []
    required = {
        "schema_version",
        "investigation_id",
        "orca_run_id",
        "coordinator",
        "revision",
        "status",
        "goal",
        "acceptance",
        "scope",
        "budget",
        "confirmed_facts",
        "hypotheses",
        "evidence_gaps",
        "workers",
        "next_action",
        "processed_events",
        "pending_operations",
        "stop_reason",
        "wait_reason",
        "outcome",
    }
    if not _required_mapping(document, "state", required, errors):
        return errors
    if document["schema_version"] != 2:
        errors.append("state.schema_version: must be 2")
    if not _is_nonempty_string(document["investigation_id"]) or not INVESTIGATION_ID.fullmatch(document["investigation_id"]):
        errors.append("state.investigation_id: must match inv-<slug>")
    for key in ("orca_run_id", "coordinator", "goal"):
        if not _is_nonempty_string(document[key]):
            errors.append(f"state.{key}: must be a non-empty string")
    if not _is_integer(document["revision"]) or document["revision"] < 1:
        errors.append("state.revision: must be a positive integer")
    status = document["status"]
    if status not in STATE_STATUSES:
        errors.append(f"state.status: must be one of {sorted(STATE_STATUSES)}")
    acceptance = document["acceptance"]
    if (
        not isinstance(acceptance, list)
        or not acceptance
        or not all(_is_nonempty_string(item) for item in acceptance)
    ):
        errors.append("state.acceptance: must be a non-empty list of strings")

    scope = document["scope"]
    scope_required = {"environment", "workspace", "permissions", "out_of_scope"}
    if _required_mapping(scope, "state.scope", scope_required, errors):
        for key in ("environment", "workspace"):
            if not _is_nonempty_string(scope[key]):
                errors.append(f"state.scope.{key}: must be a non-empty string")
        _check_scope_task_root(scope, "state.scope", errors)
        if scope["permissions"] not in PERMISSIONS:
            errors.append(f"state.scope.permissions: must be one of {sorted(PERMISSIONS)}")
        if not isinstance(scope["out_of_scope"], list) or not all(
            _is_nonempty_string(item) for item in scope["out_of_scope"]
        ):
            errors.append("state.scope.out_of_scope: must be a list of non-empty strings")

    budget = document["budget"]
    budget_required = {"max_parallel", "max_slices", "no_progress_limit", "deadline", "used_slices"}
    if _required_mapping(budget, "state.budget", budget_required, errors):
        for key in ("max_parallel", "max_slices", "no_progress_limit"):
            if not _is_integer(budget[key]) or budget[key] < 1:
                errors.append(f"state.budget.{key}: must be a positive integer")
        if not _is_integer(budget["used_slices"]) or budget["used_slices"] < 0:
            errors.append("state.budget.used_slices: must be a non-negative integer")
        elif _is_integer(budget["max_slices"]) and budget["used_slices"] > budget["max_slices"]:
            errors.append("state.budget.used_slices: cannot exceed max_slices")
        _check_iso_timestamp(budget["deadline"], "state.budget.deadline", errors)

    facts = document["confirmed_facts"]
    if not isinstance(facts, list):
        errors.append("state.confirmed_facts: must be a list")
    else:
        fact_ids: set[str] = set()
        for index, fact in enumerate(facts):
            where = f"state.confirmed_facts[{index}]"
            if not _required_mapping(fact, where, {"id", "statement", "packet_refs"}, errors):
                continue
            if not _is_nonempty_string(fact["id"]) or fact["id"] in fact_ids:
                errors.append(f"{where}.id: must be a unique non-empty identifier")
            else:
                fact_ids.add(fact["id"])
            if not _is_nonempty_string(fact["statement"]):
                errors.append(f"{where}.statement: must be a non-empty string")
            _check_id_list(fact["packet_refs"], f"{where}.packet_refs", errors)
            if not isinstance(fact["packet_refs"], list) or not fact["packet_refs"]:
                errors.append(f"{where}.packet_refs: confirmed facts require at least one packet reference")

    hypotheses = document["hypotheses"]
    if not isinstance(hypotheses, list):
        errors.append("state.hypotheses: must be a list")
    else:
        hypothesis_ids: set[str] = set()
        for index, hypothesis in enumerate(hypotheses):
            where = f"state.hypotheses[{index}]"
            needed = {"id", "statement", "status", "supports_refs", "contradicts_refs"}
            if not _required_mapping(hypothesis, where, needed, errors):
                continue
            if not _is_nonempty_string(hypothesis["id"]) or not HYPOTHESIS_ID.fullmatch(hypothesis["id"]):
                errors.append(f"{where}.id: must match H<digits>")
            elif hypothesis["id"] in hypothesis_ids:
                errors.append(f"{where}.id: duplicate hypothesis id {hypothesis['id']!r}")
            else:
                hypothesis_ids.add(hypothesis["id"])
            if not _is_nonempty_string(hypothesis["statement"]):
                errors.append(f"{where}.statement: must be a non-empty string")
            if hypothesis["status"] not in HYPOTHESIS_STATUSES:
                errors.append(f"{where}.status: must be one of {sorted(HYPOTHESIS_STATUSES)}")
            _check_id_list(hypothesis["supports_refs"], f"{where}.supports_refs", errors)
            _check_id_list(hypothesis["contradicts_refs"], f"{where}.contradicts_refs", errors)
            if isinstance(hypothesis["supports_refs"], list) and isinstance(hypothesis["contradicts_refs"], list):
                overlap = set(hypothesis["supports_refs"]) & set(hypothesis["contradicts_refs"])
                if overlap:
                    errors.append(f"{where}: same packet cannot both support and contradict")

    gaps = document["evidence_gaps"]
    if not isinstance(gaps, list):
        errors.append("state.evidence_gaps: must be a list")
    else:
        gap_ids: set[str] = set()
        for index, gap in enumerate(gaps):
            where = f"state.evidence_gaps[{index}]"
            needed = {"id", "question", "critical", "status"}
            if not _required_mapping(gap, where, needed, errors):
                continue
            if not _is_nonempty_string(gap["id"]) or not GAP_ID.fullmatch(gap["id"]):
                errors.append(f"{where}.id: must match G<digits>")
            elif gap["id"] in gap_ids:
                errors.append(f"{where}.id: duplicate gap id {gap['id']!r}")
            else:
                gap_ids.add(gap["id"])
            if not _is_nonempty_string(gap["question"]):
                errors.append(f"{where}.question: must be a non-empty string")
            if not isinstance(gap["critical"], bool):
                errors.append(f"{where}.critical: must be a boolean")
            if gap["status"] not in GAP_STATUSES:
                errors.append(f"{where}.status: must be one of {sorted(GAP_STATUSES)}")

    workers = document["workers"]
    if not isinstance(workers, list):
        errors.append("state.workers: must be a list")
    else:
        slice_ids: set[str] = set()
        for index, worker in enumerate(workers):
            where = f"state.workers[{index}]"
            needed = {
                "slice_id",
                "task_id",
                "dispatch_id",
                "instruction_version",
                "acked_version",
                "phase",
                "next_checkpoint_due",
                "packet_refs",
                "receipt_ref",
            }
            if not _required_mapping(worker, where, needed, errors):
                continue
            if not _is_nonempty_string(worker["slice_id"]) or not SLICE_ID.fullmatch(worker["slice_id"]):
                errors.append(f"{where}.slice_id: must match S<digits>")
            elif worker["slice_id"] in slice_ids:
                errors.append(f"{where}.slice_id: duplicate worker slice {worker['slice_id']!r}")
            else:
                slice_ids.add(worker["slice_id"])
            for key in ("task_id", "dispatch_id", "receipt_ref"):
                if not _is_nonempty_string(worker[key]):
                    errors.append(f"{where}.{key}: must be a non-empty string")
            if not _is_integer(worker["instruction_version"]) or worker["instruction_version"] < 1:
                errors.append(f"{where}.instruction_version: must be a positive integer")
            if not _is_integer(worker["acked_version"]) or worker["acked_version"] < 0:
                errors.append(f"{where}.acked_version: must be a non-negative integer")
            elif _is_integer(worker["instruction_version"]) and worker["acked_version"] > worker["instruction_version"]:
                errors.append(f"{where}.acked_version: cannot exceed instruction_version")
            if worker["phase"] not in WORKER_PHASES:
                errors.append(f"{where}.phase: must be one of {sorted(WORKER_PHASES)}")
            if worker["phase"] == "waiting_ack" and worker["acked_version"] >= worker["instruction_version"]:
                errors.append(f"{where}: waiting_ack requires acked_version < instruction_version")
            _check_iso_timestamp(worker["next_checkpoint_due"], f"{where}.next_checkpoint_due", errors)
            if "current_checkpoint_id" in worker and not _is_nonempty_string(worker["current_checkpoint_id"]):
                errors.append(f"{where}.current_checkpoint_id: must be a non-empty string")
            if "last_checkpoint_receipt_ref" in worker:
                receipt = worker["last_checkpoint_receipt_ref"]
                if receipt is not None:
                    _check_relative_path(receipt, f"{where}.last_checkpoint_receipt_ref", errors)
            _check_id_list(worker["packet_refs"], f"{where}.packet_refs", errors)
            if isinstance(worker["receipt_ref"], str):
                if worker["receipt_ref"].startswith("/") or ".." in Path(worker["receipt_ref"]).parts:
                    errors.append(f"{where}.receipt_ref: must be relative and stay inside the task root")

    next_action = document["next_action"]
    if _required_mapping(next_action, "state.next_action", {"type", "reason"}, errors):
        if next_action["type"] not in NEXT_ACTIONS:
            errors.append(f"state.next_action.type: must be one of {sorted(NEXT_ACTIONS)}")
        if not _is_nonempty_string(next_action["reason"]):
            errors.append("state.next_action.reason: must be a non-empty string")

    processed = document["processed_events"]
    if not isinstance(processed, list) or not all(_is_nonempty_string(item) for item in processed):
        errors.append("state.processed_events: must be a list of non-empty event ids")
    elif len(processed) != len(set(processed)):
        errors.append("state.processed_events: event ids must be unique")

    pending = document["pending_operations"]
    if not isinstance(pending, list):
        errors.append("state.pending_operations: must be a list")
    else:
        operation_ids: set[str] = set()
        for index, item in enumerate(pending):
            where = f"state.pending_operations[{index}]"
            if isinstance(item, str):
                operation_id = item
            elif isinstance(item, dict):
                if not _required_mapping(item, where, {"operation_id", "expected_revision"}, errors):
                    continue
                operation_id = item["operation_id"]
                if not _is_integer(item["expected_revision"]) or item["expected_revision"] < 1:
                    errors.append(f"{where}.expected_revision: must be a positive integer")
            else:
                errors.append(f"{where}: must be an operation id string or mapping")
                continue
            if not _is_nonempty_string(operation_id):
                errors.append(f"{where}.operation_id: must be a non-empty string")
            elif operation_id in operation_ids:
                errors.append(f"{where}: duplicate operation id {operation_id!r}")
            else:
                operation_ids.add(operation_id)

    _validate_reason_fields(document, "state", errors, require_one=False)
    outcome = document["outcome"]
    if status == "waiting_ack":
        if not isinstance(workers, list) or not any(
            isinstance(worker, dict) and worker.get("phase") == "waiting_ack" for worker in workers
        ):
            errors.append("state.status: waiting_ack requires at least one worker in waiting_ack phase")
    if status == "closed":
        if outcome not in OUTCOMES:
            errors.append(f"state.outcome: closed state requires one of {sorted(OUTCOMES)}")
        if document["stop_reason"] is None:
            errors.append("state.stop_reason: closed state requires an explicit stop_reason")
    elif outcome is not None:
        errors.append("state.outcome: must be null unless status is closed")
    if status == "closed" and document["wait_reason"] is not None:
        errors.append("state.wait_reason: must be null when status is closed")
    return errors


def parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        raise FixtureError("SKILL.md must start with YAML front matter")
    end = text.find("\n---", 4)
    if end == -1:
        raise FixtureError("SKILL.md front matter is not closed")
    block = text[4:end]
    result: dict[str, str] = {}
    for lineno, line in enumerate(block.splitlines(), 2):
        if not line.strip() or line.startswith(" "):
            continue
        key, separator, value = line.partition(":")
        if not separator or not key.strip():
            raise FixtureError(f"front matter line {lineno}: expected key: value")
        result[key.strip()] = value.strip()
    return result


def validate_archive(skill_dir: Path) -> list[str]:
    errors: list[str] = []
    skill_file = skill_dir / "SKILL.md"
    try:
        text = skill_file.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"SKILL.md unreadable: {exc}"]
    try:
        frontmatter = parse_frontmatter(text)
    except FixtureError as exc:
        return [str(exc)]
    if frontmatter.get("name") != skill_dir.name:
        errors.append(f"front matter name {frontmatter.get('name')!r} must equal directory {skill_dir.name!r}")
    description = frontmatter.get("description", "")
    if not description:
        errors.append("front matter description must be non-empty")
    if "不用" not in description and "不使用" not in description:
        errors.append("front matter description must state when not to use the skill")
    expected_files = [
        "references/worker-contract.md",
        "references/coordinator-protocol.md",
        "references/orca-integration.md",
        "references/lite-examples.md",
        "templates/lite-worker-spec.md",
        "templates/lite-decision.jsonl.example",
        "templates/lite-decision.schema.json",
        "templates/worker-spec.yaml",
        "templates/coordinator-receipt.yaml",
        "templates/evidence-packet.yaml",
        "templates/investigation-state.yaml",
    ]
    for relative in expected_files:
        if not (skill_dir / relative).is_file():
            errors.append(f"missing archive file: {relative}")
    if (skill_dir.parent / "supervised-investigation").exists():
        errors.append("must not create a supervised-investigation fork")
    for name, pattern in (("lite-worker-spec.md", "自然语言"), ("lite-decision.schema.json", "runtime")):
        path = skill_dir / "templates" / name
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"{name} unreadable: {exc}")
                continue
            if pattern not in content:
                errors.append(f"{name}: must include the documented boundary phrase {pattern!r}")
    return errors


def validate_builtin_templates(skill_dir: Path) -> list[str]:
    errors: list[str] = []
    checks = [
        ("templates/worker-spec.yaml", validate_worker_spec),
        ("templates/coordinator-receipt.yaml", validate_coordinator_receipt),
        ("templates/evidence-packet.yaml", validate_evidence_packet),
        ("templates/investigation-state.yaml", validate_investigation_state),
    ]
    for relative, validator in checks:
        path = skill_dir / relative
        try:
            document = load_yaml_file(path)
        except FixtureError as exc:
            errors.append(f"{relative}: {exc}")
            continue
        errors.extend(f"{relative}: {item}" for item in validator(document))
    for relative in ("templates/lite-decision.jsonl.example", "templates/lite-decision.schema.json"):
        path = skill_dir / relative
        try:
            text = path.read_text(encoding="utf-8")
            if ".jsonl" in relative:
                records = [json.loads(line) for line in text.splitlines() if line.strip()]
                if not records:
                    errors.append(f"{relative}: must contain at least one JSON record")
            else:
                json.loads(text)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            errors.append(f"{relative}: invalid JSON/JSONL: {exc}")
    return errors
