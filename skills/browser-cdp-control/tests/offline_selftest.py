#!/usr/bin/env python3
"""Offline self-test for the ARCHIVED copy of browser-cdp-control.

Loads THE FILES IN THIS DIRECTORY ONLY (never ~/.agents/skills/...): every module
is imported by explicit path under tests/../scripts, so a passing run is proof
about the archive, not about whatever is installed on the machine.

Covers (all offline; zero network, zero VM, zero browser):
  A. ego_lite_vm imports, budget chain invariants, config-error exit
  B. _run_bounded kills the whole process group (no orphan grandchild)
  C. RUNNER_JS properties (monotonic clock, no options-form evaluate)
  D. ego_web batch-request construction + adapter compatibility (stubbed transport)
  E. ego_web restores the adapter's RUNNER_JS even on failure
  F. CLI: --help exits 0; --timeout 13 exits 3 with all four budget values
  G. cdp.py make_transport('ego-lite-vm') wires the archived adapter
  H. zero site tokens in every archived file
Exit 0 only if everything passes.
"""
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
fails = []


RUN_COUNT = [0]


def check(name, cond, detail=""):
    RUN_COUNT[0] += 1
    print("%-62s %s %s" % (name, "PASS" if cond else "FAIL", detail))
    if not cond:
        fails.append(name)


def load(path, name):
    assert str(path).startswith(str(SCRIPTS)), "refusing to load outside archive: %s" % path
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


RUNTIME_MARK = str(pathlib.Path.home() / ".agents" / "skills")

ego = load(SCRIPTS / "ego_lite_vm.py", "pascal_ego_lite_vm")
os.environ["EGO_ADAPTER_DIR"] = str(SCRIPTS)          # pin: adapter = archived copy
ew = load(SCRIPTS / "ego_web.py", "pascal_ego_web")
cdp = load(SCRIPTS / "cdp.py", "pascal_cdp")

# --- A0. prove: every module under test comes from THIS ARCHIVE -------------
mods = {n: getattr(m, "__file__", "") for n, m in
        (("ego_lite_vm", ego), ("ego_web", ew), ("cdp", cdp))}
check("A0 every module loaded from the ARCHIVE, never the runtime lib",
      all(f and f.startswith(str(SCRIPTS)) and RUNTIME_MARK not in f for f in mods.values()),
      json.dumps({k: v.replace(str(SCRIPTS), "<archive>/scripts") for k, v in mods.items()}))

# --- A. budget chain -------------------------------------------------------
ok, bad = True, None
for t in (14.0, 21, 22.0, 25.0, 30.0, 40.0, 45.0, 60.0, 300.0):
    b = ego.budget_ms(t)
    if not (b["page_abort"] < b["ego_eval"] < b["guest_wait"] < b["host_bound"]):
        ok, bad = False, (t, b)
check("A1 budget order strict for every plausible --timeout", ok, str(bad or ""))
b40 = ego.budget_ms(40)
check("A2 t=40 -> page_abort 12000 (never the old 32000)",
      b40["page_abort"] == 12000 and b40["guest_wait"] == 42000 and b40["host_bound"] == 45000,
      json.dumps(b40))
try:
    ego.check_budget(13.0)
    check("A3 t=13 rejected", False, "no exception")
except ego.EgoLiteBudgetError as exc:
    m = str(exc)
    named = all(re.search(r"%s=\d+" % k, m) for k in
                ("page_abort", "ego_eval", "guest_wait", "host_bound"))
    check("A3 t=13 rejected naming all four values", named, "" if named else m[:160])
check("A4 import-time assert present",
      "check_budget(DEFAULT_OP_TIMEOUT)" in (SCRIPTS / "ego_lite_vm.py").read_text(encoding="utf-8"))
check("A5 archive defaults are generic (no site hosts baked in)",
      ego.ALLOWED_HOSTS == [] and ego.DEFAULT_SPACE == "generic-egoweb"
      and ego.ENTRY_URL == "",
      "ALLOWED_HOSTS=%r DEFAULT_SPACE=%r ENTRY_URL=%r" % (ego.ALLOWED_HOSTS, ego.DEFAULT_SPACE, ego.ENTRY_URL))

# --- B. process-group kill -------------------------------------------------
probe = HERE / "_grp_probe.sh"
child_file = HERE / "_grp_child.txt"
probe.write_text("#!/bin/bash\nsleep 60 &\nchild=$!\necho $child > '%s'\nwait\n" % child_file)
os.chmod(probe, 0o755)
try:
    ego._run_bounded(["bash", str(probe)], 1.0, "probe")
    check("B1 bounded run timed out", False, "did not raise")
except ego.EgoLiteGuestError as exc:
    msg = str(exc)
    check("B1 timeout names pid+pgid+group kill",
          "pid=" in msg and "pgid=" in msg and "process group" in msg, msg[:140])
time.sleep(0.5)
child_pid = None
try:
    child_pid = int(child_file.read_text().strip())
except OSError:
    pass
alive = False
if child_pid:
    try:
        os.kill(child_pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    except PermissionError:
        alive = True
check("B2 grandchild NOT orphaned (killpg works)", child_pid is not None and not alive,
      "child=%s alive=%s" % (child_pid, alive))
probe.unlink(missing_ok=True)
child_file.unlink(missing_ok=True)

# --- C. RUNNER_JS properties -----------------------------------------------
src = (SCRIPTS / "ego_lite_vm.py").read_text(encoding="utf-8")
m = re.search(r'RUNNER_JS = r"""(.*?)"""', src, re.S)
check("C1 RUNNER_JS present", bool(m))
rjs = m.group(1) if m else ""
check("C2 no options-form page.evaluate", "REQ.eval_timeout_ms" not in rjs
      and "page.evaluate(REQ.expr, {" not in rjs)
check("C3 monotonic clock", "performance.now" in rjs and "clock: CLOCK" in rjs)
check("C4 dual-stream guest pipe drain", "ReadToEndAsync" in src)
# targets now claims/auto-creates a missing space (no read-only peek path) and
# only navigates the opt-in entry URL when the space has no http tab.
check("C5 targets uses claim() and old read-only peek is gone",
      "const task = await claim();" in rjs and "function peek" not in rjs
      and "never creates" not in src.lower())
targets_block = rjs.split("if (REQ.op === 'targets')", 1)[1].split(
    "} else if (REQ.op === 'goto')", 1)[0]
check("C6 targets empty-space auto-create + ensure_url navigation path",
      "let tabs = await task.tabs()" in targets_block
      and "!tabs.some((t) => (t.url || '').startsWith('http'))" in targets_block
      and "REQ.ensure_url" in targets_block
      and "ensureUrlAllowed(REQ.ensure_url)" in targets_block
      and "await page.goto(url)" in targets_block
      and "waitForLoadState(20000)" in targets_block
      and "tabs = await task.tabs()" in targets_block
      and "no task space named" not in rjs,
      "targets block present=%s" % ("REQ.op === 'targets'" in rjs))
check("C7 ensure_url auto-navigation is allowlist fail-closed",
      "if (!allowed.length || !allowed.includes(host))" in rjs
      and "ensure_url host not allowed" in rjs)
rr_block = re.search(r"def run_request\(.*?\n    req_b64", src, re.S)
check("C8 run_request injects ensure_url for targets too",
      bool(rr_block) and '("targets", "evaluate", "screenshot", "goto")' in rr_block.group(0))

# --- D. batch request construction (stubbed transport; NO VM) ---------------
captured = {}


def fake_run_request(request, timeout):
    captured["request"] = request
    captured["timeout"] = timeout
    return {"ok": True, "value": {"results": [{"index": 0, "op": "eval", "ok": True,
                                              "result": "T", "guest_ms": 2}],
                                  "remaining_skipped": [], "shared_page": None,
                                  "budget_used_ms": 5, "budget_ms": 12000,
                                  "n_actions": 1, "n_ok": 1},
            "timing": {}, "used": {}}


orig_rr, orig_js = ego.run_request, ew._adapter.RUNNER_JS
ew._adapter.run_request = fake_run_request
try:
    val = ew.run_batch([{"op": "eval", "expr": "document.title"}], space="unit-test",
                       budget_ms=11000, host_timeout=30.0)
    req = captured["request"]
    check("D1 batch request fields",
          req["op"] == "batch" and req["space"] == "unit-test" and req["budget_ms"] == 11000
          and isinstance(req["actions"], list) and req["actions"][0]["op"] == "eval",
          json.dumps({k: req[k] for k in ("op", "space", "budget_ms")}))
    check("D2 batch request carries allowlist + caps",
          isinstance(req["batch_allowed_hosts"], list) and req["per_eval_cap_ms"] == 12000)
    _h = val["_host"]
    check("D3 host wall authoritative + skew flag agrees with numbers",
          "wall_ms" in _h and _h["guest_total_ms"] == 5
          and _h["clock_skew_suspect"] == (_h["guest_total_ms"] > _h["wall_ms"]))
    check("D4 batch value passthrough", val["n_ok"] == 1 and val["results"][0]["result"] == "T")
    # ambiguity guard + action ops live in the batch JS
    bjs = ew.BATCH_RUNNER_JS
    check("D5 batch JS has unique-want_url guard", "target_url_ambiguous" in bjs)
    check("D6 batch JS op coverage",
          all(("a.op === '%s'" % op) in bjs for op in
              ("goto", "eval", "shot", "fill", "click", "waitfor", "newpage", "closepage", "tabs", "wait")))
    check("D7 budget exhaustion marks remaining_skipped", "remaining_skipped" in bjs)
    check("D8 no silent navigation fallback in batch JS",
          "ensure_url" not in bjs and "target_not_found" in bjs)
finally:
    ew._adapter.run_request = orig_rr

# --- E. RUNNER_JS restored --------------------------------------------------
check("E1 adapter RUNNER_JS restored after run_batch", ew._adapter.RUNNER_JS == orig_js)
# and restored on transport failure too
def boom(request, timeout):
    raise ego.EgoLiteGuestError("stub boom")
ew._adapter.run_request = boom
try:
    try:
        ew.run_batch([{"op": "tabs"}], space="unit-test")
        raised = False
    except ego.EgoLiteGuestError:
        raised = True
    check("E2 transport error propagates", raised)
finally:
    ew._adapter.run_request = orig_rr
check("E3 RUNNER_JS restored even on failure", ew._adapter.RUNNER_JS == orig_js)

# --- F. CLI -----------------------------------------------------------------
h1 = subprocess.run([sys.executable, str(SCRIPTS / "ego_web.py"), "--help"],
                    capture_output=True, text=True)
check("F1 ego_web.py --help exits 0", h1.returncode == 0 and "batch" in h1.stdout)
h2 = subprocess.run([sys.executable, str(SCRIPTS / "ego_lite_vm.py"), "--help"],
                    capture_output=True, text=True)
check("F2 ego_lite_vm.py --help exits 0", h2.returncode == 0 and "--timeout" in h2.stdout)
c3 = subprocess.run([sys.executable, str(SCRIPTS / "ego_lite_vm.py"),
                     "targets", "--timeout", "13", "--space", "unit-test"],
                    capture_output=True, text=True)
check("F3 --timeout 13 -> exit 3 CONFIG ERROR naming four values",
      c3.returncode == 3 and "CONFIG ERROR" in c3.stderr
      and all(k in c3.stderr for k in ("page_abort", "ego_eval", "guest_wait", "host_bound")),
      c3.stderr[:160])

# --- G. cdp.py adapter wiring ----------------------------------------------
tp = cdp.make_transport("ego-lite-vm", None, None, 30.0)
check("G1 make_transport ego-lite-vm wires THE ARCHIVED adapter",
      isinstance(tp, cdp.EgoLiteVmTransport)
      and str(pathlib.Path(tp._ego.__file__).resolve()) == str(SCRIPTS / "ego_lite_vm.py")
      and tp.space == "generic-egoweb",
      "module=%s space=%s" % (getattr(tp._ego, "__file__", "?"), tp.space))
check("G2 vm transport has no hardcoded default driver", cdp.DEFAULT_VM_DRIVER == "")

# --- I. every documented example command must actually parse -----------------
# Regression guard: the doc used `chrome_session.py status --port 9222`, but
# --port is a GLOBAL flag that argparse requires BEFORE the subcommand.
DOC = (HERE.parent / "SKILL.md").read_text(encoding="utf-8")
doc_lines = [l.strip() for blk in re.findall(r"```bash\n(.*?)```", DOC, re.S)
             for l in blk.splitlines() if l.strip() and not l.strip().startswith("#")]
bad_order = [l for l in doc_lines
             if re.search(r"chrome_session\.py\s+(status|stop|ensure)\b[^|]*--port", l)]
check("I1 no documented chrome_session call puts --port after the subcommand",
      not bad_order, "; ".join(bad_order)[:160])

doc_parse = [
    ("chrome_session --port status", ["chrome_session.py", "--port", "9222", "status"]),
    ("chrome_session --port stop", ["chrome_session.py", "--port", "9222", "stop", "--help"]),
    ("chrome_session --port ensure", ["chrome_session.py", "--port", "9223", "ensure",
                                      "--isolated", "--user-data-dir", "/abs/tp", "--help"]),
    ("cdp targets --transport", ["cdp.py", "targets", "--transport", "browser-use"]),
    ("cdp info target-id", ["cdp.py", "info", "--transport", "browser-use-vm",
                            "--target-id", "T1", "--help"]),
    ("cdp eval js-file", ["cdp.py", "eval", "--js-file", "/abs/probe.js",
                          "--target-id", "T1", "--help"]),
    ("ego_web batch", ["ego_web.py", "batch", "--actions-file", "/abs/actions.json",
                       "--space", "my-bench", "--budget-ms", "12000", "--indent", "0", "--help"]),
    ("ego_web targets", ["ego_web.py", "targets", "--space", "my-bench", "--help"]),
    ("ego_lite_vm targets", ["ego_lite_vm.py", "targets", "--space", "my-bench", "--help"]),
    ("ego_lite_vm evaluate", ["ego_lite_vm.py", "evaluate", "--space", "my-bench",
                              "--target-id", "p1", "--js-file", "/abs/probe.js", "--help"]),
]
broken = []
for name, argv in doc_parse:
    p = subprocess.run([sys.executable, str(SCRIPTS / argv[0])] + argv[1:],
                       capture_output=True, text=True, timeout=60)
    # argparse exits 2 on bad argv. Runtime failures (no browser, no bridge) are
    # expected offline and prove the argv itself was accepted.
    err = (p.stderr or "") + (p.stdout or "")
    argc_fail = (p.returncode == 2 or "unrecognized arguments" in err
                 or "invalid choice" in err or "the following arguments are required" in err)
    if argc_fail:
        broken.append("%s(rc=%s)" % (name, p.returncode))
check("I2 all 10 documented CLI forms are accepted by argparse", not broken, ", ".join(broken))

# ego_web targets wraps its tab list in the batch envelope -> the doc must say so
check("I3 doc states ego_web targets output is the batch envelope",
      'results[0]["result"]' in DOC and "批处理信封" in DOC)
check("I3b doc warns to check results[0].ok / top-level ok before taking the value",
      'results[0]["ok"]' in DOC and 'env["ok"]' in DOC)


# --- J. both `targets` CLIs: run the real __main__ with the transport stubbed,
#        and assert the envelope shape the doc promises (ok first, then value).
HARNESS = HERE.parent / "tests" / "_cli_stub_run.py"
HARNESS.write_text(r'''
import importlib.util, json, pathlib, sys
P = pathlib.Path(sys.argv[1]); STUB = sys.argv[2]
# importlib (not runpy.run_path): runpy hands back a COPY of the globals dict, so
# patching it would not affect functions defined inside the module.
spec = importlib.util.spec_from_file_location("stubbed_cli_" + P.stem, str(P))
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
TABS = [{"label": "p1", "targetId": "T1", "url": "https://e/", "title": "t", "active": True}]
if hasattr(m, "run_request"):                         # single-op CLI (ego_lite_vm.py)
    if STUB == "ok":
        m.run_request = lambda req, timeout: {"ok": True, "value": TABS,
                                              "timing": {"total_ms": 5}, "used": {}}
    else:
        m.run_request = lambda req, timeout: {"ok": False, "error": "target_not_found: T9",
                                              "timing": {}, "used": {}}
else:                                                 # batch CLI (ego_web.py)
    if STUB == "ok":
        def _ok(actions, **kw):
            return {"results": [{"index": 0, "op": "tabs", "ok": True, "result": TABS,
                                 "guest_ms": 3}],
                    "remaining_skipped": [], "shared_page": None, "budget_used_ms": 4,
                    "budget_ms": 12000, "n_actions": 1, "n_ok": 1,
                    "_host": {"wall_ms": 10, "guest_total_ms": 4, "clock_skew_suspect": False}}
        m.run_batch = _ok
    else:
        def _bad(actions, **kw):
            return {"results": [{"index": 0, "op": "tabs", "ok": False,
                                 "error": "target_not_found: T9", "guest_ms": 2}],
                    "remaining_skipped": [], "shared_page": None, "budget_used_ms": 3,
                    "budget_ms": 12000, "n_actions": 1, "n_ok": 0,
                    "_host": {"wall_ms": 9, "guest_total_ms": 3, "clock_skew_suspect": False}}
        m.run_batch = _bad
src = P.read_text(encoding="utf-8")
i = src.find('if __name__ == "__main__":')
if i >= 0:                                            # ego_lite_vm.py: CLI lives in the block
    m.__dict__["__name__"] = "__main__"
    sys.argv = [str(P)] + sys.argv[3:]
    exec(compile(src[i:], str(P), "exec"), m.__dict__)
else:                                                 # ego_web.py: CLI is main()
    sys.argv = [str(P)] + sys.argv[3:]
    raise SystemExit(m.main())
''', encoding="utf-8")


def run_stubbed(script, stub, extra):
    p = subprocess.run([sys.executable, str(HARNESS), str(SCRIPTS / script), stub] + extra,
                       capture_output=True, text=True, timeout=120)
    try:
        return p.returncode, json.loads(p.stdout), (p.stderr or "")
    except ValueError:
        return p.returncode, None, (p.stderr or p.stdout or "")


# J1/J2 ego_lite_vm.py targets -> transport envelope {ok, value, timing, used}
rc, env, err = run_stubbed("ego_lite_vm.py", "ok", ["targets", "--space", "unit-test"])
check("J1 single-op ego_lite_vm.py targets prints the transport envelope",
      rc == 0 and isinstance(env, dict) and env.get("ok") is True
      and isinstance(env.get("value"), list) and env["value"][0]["targetId"] == "T1"
      and not isinstance(env, list),
      "rc=%s keys=%s" % (rc, sorted(env) if isinstance(env, dict) else env))
check("J2 single-op envelope keys are exactly ok/value/timing/used",
      isinstance(env, dict) and set(env) == {"ok", "value", "timing", "used"},
      str(sorted(env) if isinstance(env, dict) else env))

# J3 failure envelope: no `value` key at all -> naive env["value"] raises KeyError
rc, env, _ = run_stubbed("ego_lite_vm.py", "fail", ["targets", "--space", "unit-test"])
guarded = None
if isinstance(env, dict):
    try:
        _ = env["value"]
        guarded = "no-error"
    except KeyError:
        guarded = "KeyError"
check("J3 single-op failure envelope has NO value key (ok gate is mandatory)",
      rc == 0 and isinstance(env, dict) and env.get("ok") is False
      and "value" not in env and guarded == "KeyError",
      "rc=%s ok=%s keys=%s" % (rc, env.get("ok") if isinstance(env, dict) else None,
                               sorted(env) if isinstance(env, dict) else env))

# J4/J5 ego_web.py targets -> batch envelope, tabs under results[0].result
rc, env, _ = run_stubbed("ego_web.py", "ok", ["targets", "--space", "unit-test"])
check("J4 batch ego_web.py targets prints the batch envelope",
      rc == 0 and isinstance(env, dict) and "results" in env and "shared_page" in env
      and isinstance(env["results"][0].get("result"), list)
      and env["results"][0]["result"][0]["targetId"] == "T1",
      "rc=%s keys=%s" % (rc, sorted(env) if isinstance(env, dict) else env))

rc, env, _ = run_stubbed("ego_web.py", "fail", ["targets", "--space", "unit-test"])
guarded2 = None
if isinstance(env, dict):
    try:
        _ = env["results"][0]["result"]
        guarded2 = "no-error"
    except KeyError:
        guarded2 = "KeyError"
check("J5 batch failure: results[0] has ok=false and NO result key (ok gate mandatory)",
      rc == 0 and isinstance(env, dict) and env["results"][0]["ok"] is False
      and "result" not in env["results"][0] and guarded2 == "KeyError",
      "rc=%s rec=%s" % (rc, sorted(env["results"][0]) if isinstance(env, dict) else env))

# J6 the two shapes must NOT be interchangeable (this is the whole point)
check("J6 the two targets CLIs return different envelope levels",
      set(run_stubbed("ego_lite_vm.py", "ok", ["targets", "--space", "u"])[1]) ==
      {"ok", "value", "timing", "used"}
      and "results" in run_stubbed("ego_web.py", "ok", ["targets", "--space", "u"])[1])
HARNESS.unlink(missing_ok=True)


# --- H. zero site tokens ----------------------------------------------------
# Kibana/Grafana are public product names and allowed as examples (README:
# 「平台、工具可以写」). What must NOT appear: customer codes, internal hosts,
# personal paths, environment-specific bridge names.
_FORBIDDEN = [  # fragments, so this test file itself passes the scan
    "sc" + "b", "sun" + "line", "cb" + "s dps".replace(" ", ""),
    "sun" + "cbs", "win-vm" + "-toolkit", "china_" + "cdp",
    "peng" + "bin", "/Users" + "/", "C:\\User" + "s", "Cit" + "ro",
    "kbn" + "Chrome",
]
TOKENS = re.compile("|".join(re.escape(x) for x in _FORBIDDEN), re.I)
leftovers = {}
for f in sorted(HERE.parent.rglob("*")):
    if f.is_file() and f.suffix in (".py", ".md") and "__pycache__" not in str(f):
        hits = sorted(set(x.group(0).lower() for x in TOKENS.finditer(f.read_text(encoding="utf-8", errors="replace"))))
        if hits:
            leftovers[str(f.relative_to(HERE.parent))] = hits
check("H1 no project/site/personal tokens anywhere in the archive", not leftovers, json.dumps(leftovers))

print()
print("RESULT: %d checks run, %d failed: %s" % (RUN_COUNT[0], len(fails), fails or "none"))
sys.exit(1 if fails else 0)
