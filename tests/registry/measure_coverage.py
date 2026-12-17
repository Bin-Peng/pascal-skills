#!/usr/bin/env python3
"""Measure executable-line coverage of registry/audit.py without installing anything.

Unit, integration, and CLI-main entry points run in this process. CLI subprocess
tests are intentionally excluded from hit collection: their writes are not visible
to this in-process tracer, so they can only make the reported coverage conservative.
"""
import ast
import contextlib
import io
import json
import runpy
import sys
import tempfile
import trace
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parents[2]
TARGET = ROOT / "registry" / "audit.py"


def executable_lines(path):
    """Return non-docstring statement start lines, a deliberately conservative denominator."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt) and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            lines.add(node.lineno)
    return lines


def exercise_main(module):
    observations = Path(tempfile.mkdtemp()) / "observations.json"
    observations.write_text(json.dumps({"observations": [
        {"name": "exa", "client": "fixture-client", "profile": "fixture-profile", "source": "fixture", "state": "registered", "scope": "shared"},
    ]}), encoding="utf-8")
    module.main(["--registry", str(ROOT / "registry" / "agent-capabilities.yaml"), "--observations", str(observations)])
    module.main(["--registry", str(ROOT / "registry" / "agent-capabilities.yaml"), "--observations", str(observations) + ".missing"])
    try:
        module.main(["--bogus"])
    except SystemExit:
        pass
    with mock.patch("registry.audit.__name__", "__main__"):
        with mock.patch.object(sys, "argv", ["registry/audit.py"]):
            runpy.run_path(str(TARGET), run_name="__main__")


def main():
    sys.path.insert(0, str(ROOT))
    from registry import audit as module
    from tests.registry import test_audit

    denominator = executable_lines(TARGET)
    tracer = trace.Trace(count=True, trace=False, ignoredirs=[sys.prefix, sys.exec_prefix])
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_audit.RegistryAuditTests)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        test_result = tracer.runfunc(unittest.TextTestRunner(stream=io.StringIO()).run, suite)
        try:
            tracer.runfunc(exercise_main, module)
        except SystemExit:
            pass
    result = tracer.results()
    hit = {line for (filename, line), count in result.counts.items() if Path(filename).resolve() == TARGET.resolve() and count > 0 and line in denominator}
    missing = sorted(denominator - hit)
    total, covered = len(denominator), len(hit)
    print(f"interpreter={sys.executable}")
    print(f"version={sys.version.split()[0]}")
    print(f"target={TARGET}")
    print(f"covered={covered} total={total} percent={100.0 * covered / total:.2f}")
    print(f"missing={missing}")
    if not test_result.wasSuccessful():
        print("tests_failed=true")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
