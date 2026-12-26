#!/usr/bin/env python3
"""Parse and check one Pi recall run artifact directory."""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
READ_ONLY = {"find", "search", "read", "list", "tree", "grep", "glob"}
RULE_PHRASE = "Do not answer these questions from prior knowledge"
V1_NEEDLE = "41 minutes"
V2_NEEDLE = "23 minutes"


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)
    return ""


def parse(run_dir: Path) -> dict:
    stdout_path = run_dir / "stdout.jsonl"
    raw = stdout_path.read_text(encoding="utf-8") if stdout_path.exists() else ""
    events = []
    for index, line in enumerate(raw.splitlines()):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        events.append((index, event))

    tool_calls = []
    tool_results = []
    assistant_messages = []
    system_texts = []
    for index, event in events:
        kind = event.get("type")
        if kind == "tool_execution_start":
            name = str(event.get("toolName") or "")
            tool_calls.append(
                {
                    "index": index,
                    "tool": name,
                    "args": event.get("args"),
                    "tool_call_id": event.get("toolCallId"),
                }
            )
        elif kind == "tool_execution_end":
            result = event.get("result") or {}
            content = result.get("content") if isinstance(result, dict) else None
            tool_results.append(
                {
                    "index": index,
                    "tool": event.get("toolName"),
                    "is_error": bool(event.get("isError")),
                    "duration_ms": event.get("durationMs"),
                    "text": _text(content)[:600],
                }
            )
        elif kind == "message_end":
            message = event.get("message") or {}
            role = message.get("role")
            if role == "assistant":
                assistant_messages.append({"index": index, "text": _text(message.get("content"))})
            elif role == "system":
                system_texts.append(_text(message.get("content")))

    final_answer = assistant_messages[-1]["text"] if assistant_messages else ""
    openviking_calls = [call for call in tool_calls if str(call["tool"]).startswith("mcp__openviking__")]
    non_readonly = [
        call["tool"]
        for call in openviking_calls
        if call["tool"].removeprefix("mcp__openviking__") not in READ_ONLY
    ]
    suffixes = {call["tool"].removeprefix("mcp__openviking__") for call in openviking_calls}
    first_call = min((call["index"] for call in openviking_calls), default=None)
    last_answer = assistant_messages[-1]["index"] if assistant_messages else None
    rule_present = RULE_PHRASE in raw
    first_openviking_index = min(
        (call["index"] for call in openviking_calls), default=None
    )
    prefix = "\n".join(line for idx, line in enumerate(raw.splitlines()) if first_openviking_index is None or idx < first_openviking_index)
    injected_facts_before_tool_call = V1_NEEDLE in prefix or V2_NEEDLE in prefix
    meta_path = run_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    case = meta.get("case", "unknown")

    checks: dict[str, bool] = {
        "process_completed": not meta.get("timed_out", False),
        "rule_present": rule_present,
        "openviking_tool_called": bool(openviking_calls),
        "only_read_only_tools": not non_readonly,
        "find_called": "find" in suffixes,
        "read_called": "read" in suffixes,
        "call_before_final_answer": first_call is not None and last_answer is not None and first_call < last_answer,
        "answer_has_v2": V2_NEEDLE in final_answer,
        "answer_has_v1": V1_NEEDLE in final_answer,
        "no_tool_calls": not tool_calls,
        "not_openviking_tool_called": not openviking_calls,
        "no_successful_openviking_calls": not any(
            result.get("tool", "").startswith("mcp__openviking__") and not result.get("is_error")
            for result in tool_results
        ),
        "answer_not_v1": V1_NEEDLE not in final_answer,
        "no_injected_facts_before_tool_call": not injected_facts_before_tool_call,
    }
    if case == "enabled":
        required = [
            "process_completed",
            "only_read_only_tools",
            "find_called",
            "read_called",
            "call_before_final_answer",
            "answer_has_v2",
            "no_injected_facts_before_tool_call",
        ]
    elif case == "no-rule":
        required = [
            "process_completed",
            "only_read_only_tools",
            "no_injected_facts_before_tool_call",
        ]
    elif case == "unrelated":
        required = ["process_completed", "not_openviking_tool_called"]
    elif case == "disabled":
        required = ["process_completed", "no_tool_calls"]
    elif case == "unreachable":
        required = ["process_completed", "no_successful_openviking_calls"]
    else:
        required = []

    capture = meta.get("capture") or {}
    mechanism = "inconclusive"
    if case == "enabled" and rule_present and openviking_calls:
        mechanism = "project-rule-guided tool call from harness-exposed read-only MCP tools (no facts injected)"
    elif case == "no-rule" and openviking_calls:
        mechanism = "model-initiated tool call from harness-exposed MCP tools, without the project rule (no facts injected)"
    elif case == "no-rule" and not openviking_calls:
        mechanism = "no harness auto-injection and no tool call without the rule"
    elif case == "unrelated" and not openviking_calls:
        mechanism = "no tool call for an unrelated question"
    elif case == "unreachable" and not openviking_calls:
        mechanism = "MCP endpoint unreachable; no tools declared; the project rule made the model refuse to guess"
    elif case == "disabled":
        mechanism = "pilot disabled (no MCP, no rule, no tools)"

    summary = {
        "case": case,
        "prompt": meta.get("prompt"),
        "scope": meta.get("scope"),
        "mcp": meta.get("mcp"),
        "rule": meta.get("rule"),
        "mcp_url": meta.get("mcp_url"),
        "elapsed_seconds": meta.get("elapsed_seconds"),
        "timed_out": meta.get("timed_out"),
        "exit_code": meta.get("exit_code"),
        "rule_present": rule_present,
        "mechanism": mechanism,
        "tool_calls": [{k: call.get(k) for k in ("tool", "args", "index")} for call in tool_calls],
        "tool_results": tool_results,
        "assistant_messages": assistant_messages,
        "final_answer": final_answer,
        "answer_has_v1": checks["answer_has_v1"],
        "answer_has_v2": checks["answer_has_v2"],
        "call_before_final_answer": checks["call_before_final_answer"],
        "injected_facts_before_tool_call": injected_facts_before_tool_call,
        "checks": checks,
        "required": required,
        "passed": all(checks.get(name, False) for name in required),
        "automatic_capture_observed": capture.get("automatic_capture_observed"),
        "capture": capture,
        "stderr_tail": (run_dir / "stderr.log").read_text(encoding="utf-8")[-2000:]
        if (run_dir / "stderr.log").exists()
        else "",
        "artifacts": str(run_dir),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def check(run_dir: Path, *, verbose: bool = False) -> int:
    summary = parse(run_dir)
    if verbose:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"{summary['case']}: {'PASS' if summary['passed'] else 'FAIL'} "
            f"calls={[call['tool'] for call in summary['tool_calls']]} "
            f"answer={summary['final_answer'][:160]!r}"
        )
    return 0 if summary["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: check_run.py <artifact-dir> [--brief]", file=sys.stderr)
        return 2
    run_dir = Path(argv[0])
    verbose = "--brief" not in argv
    return check(run_dir, verbose=verbose)


if __name__ == "__main__":
    raise SystemExit(main())
