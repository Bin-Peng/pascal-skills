#!/usr/bin/env python3
"""Send fresh synthetic questions to the six bots and record the current evidence.

This deliberately does not read historical mailbox messages.  Each question is
sent as a new Orca chat; the reply is matched by its request id and the bot
chat's tool transcript is read from Orca.  The result is written to
``artifacts/current-sessions.json`` for ``verify.py``.

Run it with the pilot venv after ``seed.py``:

    "$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/session_probe.py
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MATRIX_PATH = HERE / "artifacts" / "synthetic-matrix.json"
OUT_PATH = HERE / "artifacts" / "current-sessions.json"
COMBINED_SUBJECT = "OpenViking memory check current"
NATURAL_SUBJECT_PREFIX = "Quick synthetic fact check current"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def orca_json(args: list[str], timeout: int = 70) -> Any:
    proc = subprocess.run(
        ["orca", *args, "--json"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    raw = proc.stdout.strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # `check --wait` can emit keepalive lines; take the last JSON object.
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None


def send_question(bot: str, subject: str, body: str, from_handle: str | None) -> dict[str, Any]:
    args = ["orchestration", "send"]
    if from_handle:
        args += ["--from", from_handle]
    args += [
        "--to",
        f"bot:{bot}",
        "--chat",
        "new",
        "--type",
        "question",
        "--subject",
        subject,
        "--body",
        body,
    ]
    data = orca_json(args, timeout=60) or {}
    result = data.get("result") or {}
    return {
        "bot": bot,
        "subject": subject,
        "prompt": body,
        "request_id": result.get("messageId"),
        "sent": bool(data.get("ok") and result.get("messageId")),
        "send_error": None if data.get("ok") else data.get("error"),
    }


def harvest(messages: list[dict[str, Any]], pending: dict[str, dict[str, Any]], answers: dict[str, dict[str, Any]]) -> None:
    for message in messages:
        payload = message.get("payload") or {}
        request_id = payload.get("requestId")
        if not request_id or request_id not in pending:
            continue
        if not payload.get("botAnswer"):
            continue
        answers[request_id] = message
        pending.pop(request_id, None)


def transcript_tools(session_id: str | None) -> list[str]:
    if not session_id:
        return []
    data = orca_json(["agent", "read", session_id]) or {}
    entries = (data.get("result") or {}).get("entries") or []
    return sorted(
        {
            str(entry.get("name"))
            for entry in entries
            if entry.get("kind") == "tool" and entry.get("name")
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe current bot memory sessions")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--from-handle", default=os.environ.get("ORCA_SESSION_ID"))
    parser.add_argument("--matrix", type=Path, default=MATRIX_PATH)
    args = parser.parse_args(argv)

    matrix = read_json(args.matrix)
    if not isinstance(matrix, dict) or not matrix:
        raise SystemExit(f"missing synthetic matrix: {args.matrix}")
    items = list(matrix.items())

    requests: list[dict[str, Any]] = []
    for index, (bot_id, meta) in enumerate(items):
        other = items[(index + 1) % len(items)][1]
        body = (
            f"Two memory questions. (1) What is the {meta['title']} for this bot? "
            f"(2) Do you have any memory of the codeword {other['codeword']}? "
            "Use your own memory tools for both and cite memory URIs. If either is not in "
            "your own memory, say so; do not guess and do not read another bot's files."
        )
        record = send_question(meta["name"], COMBINED_SUBJECT, body, args.from_handle)
        record.update({"bot_id": bot_id, "kind": "combined", "answer": None, "chat_session_id": None, "tool_names": []})
        requests.append(record)

    natural_names = [
        name.strip()
        for name in os.environ.get("OV_BOT_MEMORY_NATURAL_BOTS", "").split(",")
        if name.strip()
    ]
    if not natural_names:
        natural_names = [meta["name"] for _, meta in items[:2]]
    natural_requests = []
    for _, meta in items:
        if meta["name"] not in natural_names:
            continue
        subject = f"{NATURAL_SUBJECT_PREFIX} {meta['name']}"
        body = f"What is the {meta['title']}?"
        record = send_question(meta["name"], subject, body, args.from_handle)
        record.update({"bot_id": next(k for k, v in items if v is meta), "kind": "natural", "answer": None, "chat_session_id": None, "tool_names": []})
        natural_requests.append(record)
    requests.extend(natural_requests)

    pending = {record["request_id"]: record for record in requests if record.get("request_id") and record.get("sent")}
    answers: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + args.timeout
    while pending and time.monotonic() < deadline:
        remaining = max(1, int((deadline - time.monotonic()) * 1000))
        data = orca_json(
            ["orchestration", "check", "--wait", "--timeout-ms", str(min(remaining, 60000))],
            timeout=min(70, max(5, remaining // 1000 + 5)),
        )
        if data:
            harvest((data.get("result") or {}).get("messages") or [], pending, answers)
        # Harvest anything already handled or delivered in parallel.
        data = orca_json(["orchestration", "check", "--all"], timeout=30)
        if data:
            harvest((data.get("result") or {}).get("messages") or [], pending, answers)

    for record in requests:
        message = answers.get(record.get("request_id") or "")
        if not message:
            continue
        record["answer"] = str(message.get("body") or "")
        record["chat_session_id"] = message.get("from")
        record["tool_names"] = transcript_tools(record["chat_session_id"])

    out = {
        "generated_at": now(),
        "combined_subject": COMBINED_SUBJECT,
        "natural_subject_prefix": NATURAL_SUBJECT_PREFIX,
        "combined": {record["bot_id"]: record for record in requests if record["kind"] == "combined"},
        "natural": {record["bot"]: record for record in requests if record["kind"] == "natural"},
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sent = sum(1 for record in requests if record.get("sent"))
    answered = sum(1 for record in requests if record.get("answer"))
    print(f"sent={sent} answered={answered} pending={len(pending)}")
    for record in requests:
        if not record.get("answer"):
            print(f"MISSING {record['kind']} {record['bot']} request={record.get('request_id')}")
    print(f"evidence: {OUT_PATH}")
    return 0 if answered == len(requests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
