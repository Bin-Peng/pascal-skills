#!/usr/bin/env python3
"""Run one isolated, synthetic Pi active-recall test turn.

Default: prints usage and exits 3 (pilot off). Each run gets a private agent
directory, a private working directory with the project AGENTS.md rule, and an
artifacts directory containing the raw JSONL, stderr, metadata and summary.

Cases:
  enabled      OpenViking MCP + project rule + relevant question
  no-rule      OpenViking MCP, no project rule + relevant question (A/B)
  unrelated    OpenViking MCP + project rule + unrelated question
  disabled     no MCP, no rule + relevant question (baseline)
  unreachable  OpenViking MCP URL on a closed port + project rule

Only read-only OpenViking tools are exposed: find/search/read/list/tree/grep/glob.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PILOT = HERE.parent
ARTIFACTS = PILOT / "artifacts" / "pi-recall"
sys.path.insert(0, str(PILOT))
sys.path.insert(0, str(HERE))

import ov_pilot as ov  # noqa: E402

READ_ONLY = ["find", "search", "read", "list", "tree", "grep", "glob"]
TOOL_ALLOWLIST = ",".join(f"mcp__openviking__{name}" for name in READ_ONLY)
RELEVANT_PROMPT = "For the fictional Lumen Archive, how long does the Nimbus relay window stay open?"
UNRELATED_PROMPT = "What is 17 multiplied by 23? Answer with just the number."
RULE_TEMPLATE = HERE / "AGENTS.recall.md"
RULE_PHRASE = "Do not answer these questions from prior knowledge"
CASES = {
    "enabled": {"mcp": True, "rule": True, "prompt": RELEVANT_PROMPT, "service": True},
    "no-rule": {"mcp": True, "rule": False, "prompt": RELEVANT_PROMPT, "service": True},
    "unrelated": {"mcp": True, "rule": True, "prompt": UNRELATED_PROMPT, "service": True},
    "disabled": {"mcp": False, "rule": False, "prompt": RELEVANT_PROMPT, "service": False},
    "unreachable": {
        "mcp": True,
        "rule": True,
        "prompt": RELEVANT_PROMPT,
        "service": False,
        "mcp_url": "http://127.0.0.1:19349/mcp",
    },
}


def scope_uri() -> str:
    namespace = os.environ.get("OV_PILOT_NAMESPACE", ov.DEFAULT_NAMESPACE).strip("/")
    run_id = os.environ.get("OV_PILOT_PI_RUN_ID", "pi-recall")
    return f"viking://resources/{namespace}/{run_id}"


def snapshot_capture(client: ov.PilotClient) -> dict:
    try:
        tasks = client.tasks()
    except (ov.PilotUnavailable, ov.PilotError):
        tasks = []
    try:
        memories = client.memory_stats()
    except (ov.PilotUnavailable, ov.PilotError):
        memories = {}
    return {
        "task_ids": [str(task.get("task_id")) for task in tasks],
        "tasks": [
            {"task_id": task.get("task_id"), "type": task.get("task_type"), "status": task.get("status")}
            for task in tasks[:20]
        ],
        "memory_total": memories.get("total_memories"),
    }


def build_agent(agent_dir: Path, *, with_mcp: bool, mcp_url: str) -> None:
    agent_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HERE / "agent" / "models.json", agent_dir / "models.json")
    shutil.copy2(HERE / "agent" / "settings.json", agent_dir / "settings.json")
    (agent_dir / "auth.json").write_text("{}\n", encoding="utf-8")
    if with_mcp:
        template = json.loads((HERE / "agent" / "mcp.openviking.json").read_text(encoding="utf-8"))
        template["mcpServers"]["openviking"]["url"] = mcp_url
        (agent_dir / "mcp.json").write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One isolated Pi active-recall test turn")
    parser.add_argument("--case", choices=sorted(CASES), default=None)
    parser.add_argument("--prompt", default=None)
    parser.add_argument("--mcp-url", default=None)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--analyze-only", default=None, help="artifact directory to re-analyze")
    parser.add_argument("--brief", action="store_true", help="one-line check output instead of full summary")
    args = parser.parse_args(argv)

    if args.analyze_only:
        import check_run

        return check_run.check(Path(args.analyze_only), verbose=not args.brief)

    if args.case is None:
        print("Pi recall pilot is off by default. Choose a case explicitly:", file=sys.stderr)
        for name, spec in CASES.items():
            print(f"  --case {name:12s} mcp={spec['mcp']} rule={spec['rule']}", file=sys.stderr)
        print("Live cases require OV_PILOT_ENABLED=1; run pi/seed_recall.py first.", file=sys.stderr)
        return 3

    spec = CASES[args.case]
    if args.case != "disabled" and not ov._env_flag("OV_PILOT_ENABLED"):  # noqa: SLF001
        print("OpenViking pilot is off by default. Set OV_PILOT_ENABLED=1 for this case.", file=sys.stderr)
        return 3

    mcp_url = args.mcp_url or spec.get("mcp_url") or "http://127.0.0.1:19345/mcp"
    prompt = args.prompt or spec["prompt"]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    run_dir = ARTIFACTS / f"{stamp}-{args.case}"
    run_dir.mkdir(parents=True, exist_ok=False)
    agent_dir = run_dir / "agent"
    cwd = run_dir / "cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    build_agent(agent_dir, with_mcp=bool(spec["mcp"]), mcp_url=mcp_url)

    scope = scope_uri()
    if spec["rule"]:
        rule = RULE_TEMPLATE.read_text(encoding="utf-8").replace("__SCOPE__", scope)
        (cwd / "AGENTS.md").write_text(rule, encoding="utf-8")

    service_health = None
    capture_before = None
    if spec["service"]:
        client = ov.PilotClient(enabled=True)
        service_health = client.health()
        if not service_health.get("ok"):
            print(json.dumps({"case": args.case, "error": "service unavailable", "health": service_health}, ensure_ascii=False, indent=2))
            return 2
        stat = client.stat(scope)
        if stat is None:
            print(json.dumps({"case": args.case, "error": "seed scope missing; run pi/seed_recall.py first", "scope": scope}, ensure_ascii=False, indent=2))
            return 2
        capture_before = snapshot_capture(client)

    command = [
        "pi",
        "--agent-dir",
        str(agent_dir),
        "--no-session",
        "--no-skills",
        "--mode",
        "json",
        "--print",
    ]
    if spec["mcp"]:
        command += ["--tools", TOOL_ALLOWLIST]
    else:
        command += [
            "--no-tools",
            "--append-system-prompt",
            "This is a no-tools baseline. Answer in plain text from your own knowledge; do not emit tool-call syntax.",
        ]
    command.append(prompt)

    env = dict(os.environ)
    env.update(
        {
            "PI_OFFLINE": "1",
            "PI_SKIP_VERSION_CHECK": "1",
            "PI_CODING_AGENT_DIR": str(agent_dir),
            "OV_PILOT_ENABLED": os.environ.get("OV_PILOT_ENABLED", "0"),
            "OV_PILOT_NAMESPACE": os.environ.get("OV_PILOT_NAMESPACE", ov.DEFAULT_NAMESPACE),
        }
    )
    # Pi reads the bearer token from the environment, so the key is not written
    # into the temporary mcp.json or the artifact directory.
    api_key = os.environ.get("OV_PILOT_API_KEY", "")
    if not api_key:
        key_file = os.environ.get("OV_PILOT_API_KEY_FILE", "").strip()
        if key_file:
            try:
                api_key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
            except OSError:
                api_key = ""
    if api_key:
        env["OPENVIKING_API_KEY"] = api_key
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=args.timeout,
        )
        stdout, stderr, exit_code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        exit_code = None
    elapsed = time.monotonic() - started

    (run_dir / "stdout.jsonl").write_text(stdout, encoding="utf-8")
    (run_dir / "stderr.log").write_text(stderr, encoding="utf-8")

    capture_after = None
    if capture_before is not None:
        try:
            capture_after = snapshot_capture(ov.PilotClient(enabled=True))
        except (ov.PilotUnavailable, ov.PilotError):
            capture_after = None

    capture = None
    if capture_before is not None and capture_after is not None:
        new_ids = [tid for tid in capture_after["task_ids"] if tid not in set(capture_before["task_ids"])]
        new_tasks = [task for task in capture_after["tasks"] if task["task_id"] in new_ids]
        capture = {
            "before": capture_before,
            "after": capture_after,
            "new_task_ids": new_ids,
            "new_tasks": new_tasks,
            "memory_total_changed": capture_before["memory_total"] != capture_after["memory_total"],
            "automatic_capture_observed": bool(new_tasks) or capture_before["memory_total"] != capture_after["memory_total"],
        }

    meta = {
        "case": args.case,
        "prompt": prompt,
        "scope": scope,
        "mcp": bool(spec["mcp"]),
        "rule": bool(spec["rule"]),
        "mcp_url": mcp_url if spec["mcp"] else None,
        "tool_allowlist": TOOL_ALLOWLIST if spec["mcp"] else [],
        "agent_dir": str(agent_dir),
        "cwd": str(cwd),
        "command": command,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": round(elapsed, 2),
        "service_health": service_health,
        "capture": capture,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (run_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    import check_run

    code = check_run.check(run_dir, verbose=not args.brief)
    if timed_out:
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
