#!/usr/bin/env python3
"""ego-lite-over-VMCI transport for a Windows guest browser (generic).

Why: `ego-browser` has no host->guest transport (its `--ego-server-name` is a
local Mojo named IPC, and neither host nor guest ego listens on TCP), and a
guest-side VPN commonly kills every host<->guest network path. VMCI is the only
channel that survives those conditions, so this ships a fixed runner script
into the guest and streams one JSON request per VMCI round trip.

Generic deployment: everything site-specific is environment-driven —
VM_SH (guest bridge script with `run`/`cmd`), EGO_GUEST_EXE (guest ego-browser
path), EGO_ALLOWED_HOSTS (comma-separated navigation allowlist; empty = allow
any for normal navigation), EGO_SPACE (default ego task-space name),
EGO_ENTRY_URL (recovery/entry landing page; empty = never auto-navigate; when
set, its host must be in a non-empty EGO_ALLOWED_HOSTS or navigation fails
closed).

Verified contract (do not change casually):

    run_request(request, timeout) -> {"ok": True, "value": <json>}

    requests: {"op":"targets"}
              {"op":"goto","url":...,"want_url":...}
              {"op":"evaluate","expr":<js>,"target_id":...,"want_url":...}
              {"op":"screenshot","path":"<guest-abs-path>\\shot.png","want_url":...}
              {"op":"finish","space":...}

Hard-won rules:
* The runner must be piped into `ego-browser nodejs` from a FILE. Passing JS as
  an argument dies on quoting ("Invalid or unexpected token"); PowerShell has
  no `<` redirection, and a multi-line argument is parsed as a path.
* Use unique nonces: the guest `.ps1`/result filenames must never collide, and
  `vm.sh cmd`'s shared `.vm-cmd.ps1` corrupts concurrent calls.
* The guest writes the result to the `-Out` path that `vm.sh run` pulls back.
  Do not parse stdout: PowerShell wraps native stderr as NativeCommandError and
  pollutes it with unrelated prior-run text.
* Reuse an existing task space by name so the guest's logged-in session is
  reused; a missing space is created on demand (including by `targets`).
  Never create a new browser profile or close user pages.
* `targets` lists tabs in the claimed space. If the space has no http tab and
  EGO_ENTRY_URL is configured, the allowlisted entry page is opened once
  before listing (existing http tabs are never navigated); without it an
  empty space simply returns its tab list. First use may pay the navigation
  cost, later calls reuse the page.
* ego lite kills ANY page JavaScript at a hard 15000ms (EGO_PAGE_JS_CAP_MS):
  there is no per-call and no env/config override (measured on the deployed
  ego lite build, 2026-12; see the budget block below). Page scripts that need
  longer are unavailable over this transport; shrink the server-side work.
* The timeout numbers are derived HERE and nowhere else (budget_ms).
  callers import them instead of keeping a second copy — duplicated budget
  tables are what produced `page abort 32000ms` above ego's 15s cap, an abort
  that could never fire. (Review note preserved: the +2s/+5s pads themselves
  were deliberately NOT changed; a host-budget change needs its own case.)
* Every host->guest subprocess (round trip AND diag pull) runs in its own
  process group and is SIGKILLed group-wide on timeout; a bare
  subprocess.run(timeout=) only kills the direct child and leaves the
  bridge's grandchildren as ppid=1 orphans that hold VMCI sessions and slow
  down every later call (measured leak: a dozen hypervisor-CLI/wrapper orphans
  after a handful of aborted calls).
"""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

# The guest bridge script is environment-specific: set VM_SH to a script
# exposing `vm.sh run <ps1> <in-name> <out-name>` / `vm.sh cmd <powershell>`.
VM = Path(os.environ.get("VM_SH") or
          Path.home() / ".agents/skills/<vm-guest-bridge>/scripts/vm.sh")
EGO_EXE = os.environ.get(
    "EGO_GUEST_EXE",
    r"C:\Program Files\<vendor>\ego lite\Application\Current\ego-browser.exe")
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("EGO_ALLOWED_HOSTS", "").split(",")
               if h.strip()]
DEFAULT_SPACE = os.environ.get("EGO_SPACE", "generic-egoweb")
# One VMCI round trip costs ~6-7s of host wall time (transport + ego-browser
# process start) while the guest-side script is ~0.1-0.5s. A hard host bound is
# therefore mandatory: without it a stuck guest hangs the caller forever.
# Every bound below is >= MIN_HOST_TIMEOUT_S: a smaller one cannot keep the
# budget order (see check_budget) and would let the host die before the guest,
# which is the inversion that hid every real error in earlier runs.
DEFAULT_OP_TIMEOUT = 30.0
OP_TIMEOUTS = {"targets": 15.0, "goto": 45.0, "screenshot": 30.0, "finish": 20.0,
               "evaluate": DEFAULT_OP_TIMEOUT}
# Entry page used to recover a space whose tab was closed or never navigated,
# and to seed a new/empty space on `targets`. Empty default ON PURPOSE: a
# generic caller must never have a real page navigated by surprise; set
# EGO_ENTRY_URL explicitly to opt in (and list its host in a non-empty
# EGO_ALLOWED_HOSTS; auto-navigation fails closed otherwise).
ENTRY_URL = os.environ.get("EGO_ENTRY_URL", "")


class EgoLiteGuestError(RuntimeError):
    pass


class EgoLiteBudgetError(EgoLiteGuestError):
    """Configuration error: the derived timeout budget is inconsistent."""


# ---------------------------------------------------------------------------
# Timeout budget — the ONE source of truth for all four numbers.
#
# This table MIRRORS the pads that were already in this file (guest child
# `wait_ms = timeout*1000+2000`, host watchdog `Timer(timeout+5)` — verified on
# disk 2026-12-16) and just collects them in one place so an invariant can be
# asserted. The pads themselves are deliberately NOT changed: per the reviewer,
# a host-budget change needs its own justification; what the change fixes is
# (a) the table being duplicated/divergent elsewhere, (b) page_abort values
# above ego's 15s cap that can never fire.
#
# Required order:
#
#     page_abort  <  ego_eval  <  guest_wait  <  host_bound
#
# * ego_eval is ego lite's own hard cap on page JavaScript and is NOT ours to
#   raise. Evidence (measured twice, verbatim guest-side errors):
#     - over-length page JS returns verbatim:
#       "page.evaluate timed out after 15000ms while waiting for page
#        JavaScript. The Page is responsive, but the evaluation is still
#        pending ..."
#     - the options form is rejected outright:
#       page.evaluate(expr, {timeout: 30000}) ->
#       "page.evaluate string expression does not accept an argument"
#     - the bundled ego skill docs of the deployed build expose no knob.
#   => 15s is NOT adjustable from this transport. Page JS that needs more than
#      ~12s is unavailable over ego-lite-vm; make the server-side work smaller.
# * page_abort (the AbortController timer inside OUR page script) must fire
#   strictly before 15000ms, otherwise ego's opaque message is all the caller
#   ever sees (that was defect #2: the derived 32000ms abort could never run).
# * guest_wait = timeout+2s (child kill) < host_bound = timeout+5s (watchdog
#   killpg) — unchanged from the on-disk behavior; the printed budget line just
#   tells the truth now (an intermediate commit once printed them swapped as
#   host 40 < guest 45; check_budget makes that impossible now).
# ---------------------------------------------------------------------------
EGO_PAGE_JS_CAP_MS = 15000          # hard cap inside ego, measured not assumed
PAGE_ABORT_RATIO = 0.8              # start from 0.8x the host bound ...
PAGE_ABORT_MAX_MS = 12000           # ... capped here so it stays under ego_eval
PAGE_ABORT_MIN_MS = 3000            # floor: shorter aborts are noise, not timeouts
GUEST_PAD_MS = 2000                 # unchanged on-disk: wait_ms = timeout+2s
HOST_PAD_MS = 5000                  # unchanged on-disk: watchdog = timeout+5s
# guest_wait must stay strictly above the ego cap (timeout+2s > 15s) or the
# guest child is killed before ego's own 15s report can be produced; +1s margin.
MIN_HOST_TIMEOUT_S = (EGO_PAGE_JS_CAP_MS - GUEST_PAD_MS) / 1000.0 + 1.0  # 14.0
# The guest stage trace is a separate best-effort VMCI trip; it is bounded here
# so that a failed call cannot spend a second unbounded wait.
DIAG_TIMEOUT_S = 30.0


def budget_ms(host_timeout_s) -> dict:
    """Derive all four budget numbers (milliseconds) from `--timeout` alone."""
    base_ms = int(round(float(host_timeout_s) * 1000.0))
    host_bound_ms = base_ms + HOST_PAD_MS
    guest_wait_ms = base_ms + GUEST_PAD_MS
    page_abort_ms = int(min(max(float(host_bound_ms) * PAGE_ABORT_RATIO,
                                float(PAGE_ABORT_MIN_MS)),
                            float(PAGE_ABORT_MAX_MS)))
    return {"page_abort": page_abort_ms, "ego_eval": EGO_PAGE_JS_CAP_MS,
            "guest_wait": guest_wait_ms, "host_bound": host_bound_ms}


def budget_line(budget: dict, host_timeout_s=None) -> str:
    return ("page_abort=%dms < ego_eval=%dms < guest_wait=%dms < host_bound=%dms"
            % (budget["page_abort"], budget["ego_eval"],
               budget["guest_wait"], budget["host_bound"])
            + (" (timeout=%ss)" % host_timeout_s if host_timeout_s is not None else ""))


def check_budget(host_timeout_s) -> dict:
    """Return the derived budget; raise EgoLiteBudgetError naming all four values."""
    budget = budget_ms(host_timeout_s)
    values = [budget["page_abort"], budget["ego_eval"],
              budget["guest_wait"], budget["host_bound"]]
    names = ("page_abort", "ego_eval", "guest_wait", "host_bound")
    broken = [names[i] + ">=" + names[i + 1] + "(%d>=%d)" % (values[i], values[i + 1])
              for i in range(3) if values[i] >= values[i + 1]]
    if float(host_timeout_s) < MIN_HOST_TIMEOUT_S or broken:
        raise EgoLiteBudgetError(
            "invalid timeout budget: %s; violated: %s. Order must be "
            "page_abort < ego_eval < guest_wait < host_bound; --timeout must be "
            ">= %ss (transport guest child = timeout+%.0fs must stay above ego's "
            "hard %dms page-JS cap); actual values: page_abort=%d ego_eval=%d "
            "guest_wait=%d host_bound=%d"
            % (budget_line(budget, host_timeout_s),
               ", ".join(broken) or ("--timeout %ss < MIN_HOST_TIMEOUT_S"
                                     % host_timeout_s),
               MIN_HOST_TIMEOUT_S, GUEST_PAD_MS / 1000.0, EGO_PAGE_JS_CAP_MS,
               values[0], values[1], values[2], values[3]))
    return budget


# Startup assert: the budget for the default bound must be self-consistent, or
# importing this module at all is a configuration error.
check_budget(DEFAULT_OP_TIMEOUT)


RUNNER_JS = r"""
const REQ = JSON.parse(Buffer.from('__REQ_B64__', 'base64').toString('utf8'));
const NAME = REQ.space || 'generic-egoweb';
// Monotonic clock: the guest VM suspends and its wall clock jumps (measured:
// guestTotal=912169 against hostWall=18.2s). performance.now() cannot go
// backwards; the fallback is only for runtimes without it, and the choice is
// reported so a consumer can discount the numbers.
const MONO = (typeof performance !== 'undefined' && performance.now)
  ? function () { return performance.now(); } : null;
const now = MONO ? MONO : function () { return Date.now(); };
const CLOCK = MONO ? 'monotonic' : 'wall';
const T_START = now();
// Stage timings, reported back in the result envelope and printed on stderr by
// the host. THEY ARE RELATIVE REFERENCES WITHIN THIS RUN ONLY: host wall clock
// is the authoritative duration (the host compares hostWall vs guestTotal and
// warns on skew).
const timing = { clock: CLOCK, spaces_listed: null, claim_branch: null,
                 claim_op_ms: 0, list_spaces_ms: 0, tabs_ms: 0, ready_ms: 0,
                 evaluate_ms: 0 };
const USED = { target_id: null, url: null, substituted: false };

async function claim() {
  const tSpaces = now();
  const entries = await listTaskSpaces();
  timing.list_spaces_ms = Math.round(now() - tSpaces);
  timing.spaces_listed = entries.length;
  const entry = entries.find((s) => s.name === NAME);
  const tOp = now();
  let out;
  if (!entry) {
    timing.claim_branch = 'createTaskSpace';
    out = await createTaskSpace(NAME);
  } else if (entry.ownership === 'user') {
    timing.claim_branch = 'claimTaskSpace';
    out = await claimTaskSpace(NAME);
  } else if (entry.ownership === 'agentDelegatedToUser') {
    timing.claim_branch = 'takeOverTaskSpace';
    out = await takeOverTaskSpace(NAME);
  } else {
    timing.claim_branch = 'useTaskSpace:' + String(entry.ownership);
    out = await useTaskSpace(NAME);
  }
  timing.claim_op_ms = Math.round(now() - tOp);
  return out;
}

// EGO_ENTRY_URL auto-navigation is opt-in and fail-closed: the host must be
// present in a non-empty allowlist, otherwise refuse instead of navigating.
function ensureUrlAllowed(rawUrl) {
  const host = new URL(rawUrl).hostname;
  const allowed = REQ.allowed_hosts || [];
  if (!allowed.length || !allowed.includes(host))
    throw new Error('ensure_url host not allowed: ' + host +
                    ' (set EGO_ALLOWED_HOSTS to a non-empty allowlist including it)');
  return rawUrl;
}

async function pick(task, targetId, wantUrl) {
  const tTabs = now();
  const tabs = await task.tabs();
  timing.tabs_ms = Math.round(now() - tTabs);
  const avail = tabs.map((t) => t.targetId + ' ' + (t.url || '')).join(' | ') || '(none)';
  let hit = null, why = null;
  if (targetId) {
    hit = tabs.find((t) => t.targetId === targetId);
    if (!hit) why = 'target_not_found: ' + targetId + '; space=' + NAME + '; available=[' + avail + ']';
  }
  if (!hit && wantUrl) {
    hit = tabs.find((t) => (t.url || '').includes(wantUrl));
    if (!hit) why = 'target_url_not_found: ' + wantUrl + '; space=' + NAME + '; available=[' + avail + ']';
  }
  if (!hit && why) {
    // A stale/explicit target must never silently land on another page: in
    // evidence work a quiet query against the wrong page is worse than an error.
    if (!REQ.allow_substitute) throw new Error(why);
    hit = tabs.find((t) => (t.url || '').startsWith('http'));
    if (!hit) throw new Error(why + '; no http page to substitute');
    USED.substituted = true;
    USED.substitute_reason = why;
  }
  if (!hit) {
    hit = tabs.find((t) => (t.url || '').startsWith('http'));
    if (!hit) throw new Error('no_target: no http page open in space ' + NAME + '; available=[' + avail + ']');
    USED.auto_picked = true;
  }
  USED.target_id = hit.targetId;
  USED.url = hit.url;
  return hit.page;
}

(async () => {
  const task = await claim();
  let out;
  if (REQ.op === 'targets') {
    let tabs = await task.tabs();
    // A brand-new/empty task space has no http page yet. When an entry URL is
    // explicitly configured, open it once (allowlist-checked, fail closed) and
    // list again; NEVER navigate an existing http tab. Without ensure_url the
    // claimed/created space simply returns its current (possibly empty) list.
    if (!tabs.some((t) => (t.url || '').startsWith('http')) && REQ.ensure_url) {
      const url = ensureUrlAllowed(REQ.ensure_url);
      const page = tabs.length ? tabs[0].page : task.page('p1');
      const tReady = now();
      await page.goto(url);
      await page.waitForLoadState(20000).catch(() => {});
      timing.ready_ms = Math.round(now() - tReady);
      tabs = await task.tabs();
    }
    out = tabs.map((t) => ({ label: t.label, targetId: t.targetId, url: t.url,
                             title: t.title, active: t.active }));
  } else if (REQ.op === 'goto') {
    const host = new URL(REQ.url).hostname;
    const allowed = REQ.allowed_hosts || [];
    if (allowed.length && !allowed.includes(host))
      throw new Error('host not allowed: ' + host);
    const tabs = await task.tabs();
    const page = tabs.length ? tabs[0].page : task.page('p1');
    await page.goto(REQ.url);
    await page.waitForLoadState(20000).catch(() => {});
    out = { url: await page.url(), title: await page.title() };
  } else if (REQ.op === 'evaluate') {
    let page;
    try {
      page = await pick(task, REQ.target_id, REQ.want_url);
    } catch (e) {
      // Only a space with no usable page at all recovers by navigating to the
      // configured entry URL. A stale target_id must NOT trigger a reload: that
      // silently replaced the requested page and cost 15-20s per call.
      const msg = String((e && e.message) || e);
      if (!REQ.ensure_url || msg.indexOf('no_target') !== 0)
        throw e;
      const url = ensureUrlAllowed(REQ.ensure_url);
      const tabs0 = await task.tabs();
      page = tabs0.length ? tabs0[0].page : task.page('p1');
      await page.goto(url);
      await page.waitForLoadState(30000).catch(() => {});
    }
    // A freshly navigated page answers nothing until its main-frame navigation
    // commits; wait for a real document instead of failing the whole call.
    // The wait shares ego's 15s cap with the evaluate below, so its default is
    // kept under PAGE_ABORT_MAX_MS instead of the old 30s it could never use.
    const tReady = now();
    await page.waitForFunction(() => document.readyState === 'complete',
                               undefined,
                               { timeout: REQ.ready_timeout_ms || 10000 }).catch(() => {});
    timing.ready_ms = Math.round(now() - tReady);
    if (REQ.probe_page) {
      const tProbe = now();
      const probe = await page.evaluate(() => JSON.stringify({
        href: location.href, ready: document.readyState,
        appChrome: !!document.querySelector('[data-test-subj="appChrome"]'),
        body: document.body ? document.body.innerText.slice(0, 60) : ''
      })).catch((e) => JSON.stringify({ probeError: String(e) }));
      USED.page = probe;
      timing.probe_ms = Math.round(now() - tProbe);
    }
    const tEval = now();
    // NO timeout option here on purpose: page.evaluate(expr, {timeout}) is
    // rejected by ego lite ("page.evaluate string expression does not accept an
    // argument") and the built-in cap is a fixed 15000ms. Page JS that needs
    // more than 15s is unavailable over this transport — the caller's abort_ms
    // (<= 12000ms) must therefore fire first so the error we can read wins.
    out = await page.evaluate(REQ.expr);
    timing.evaluate_ms = Math.round(now() - tEval);
  } else if (REQ.op === 'screenshot') {
    const page = await pick(task, REQ.target_id, REQ.want_url);
    out = await page.screenshot({ path: REQ.path });
  } else if (REQ.op === 'finish') {
    await task.finish({ keep: REQ.keep || [] });
    out = { finished: true };
  } else {
    throw new Error('unknown op: ' + REQ.op);
  }
  timing.total_ms = Math.round(now() - T_START);
  console.log('EGO_RESULT=' + JSON.stringify({ ok: true, value: out === undefined ? null : out,
                                               timing: timing, used: USED }));
})().catch((e) => {
  timing.total_ms = Math.round(now() - T_START);
  console.log('EGO_RESULT=' + JSON.stringify({ ok: false, error: String((e && e.message) || e),
                                               timing: timing, used: USED }));
});
"""


def _run_bounded(cmd, timeout, what):
    """Run cmd in its own process group; SIGKILL the GROUP on timeout.

    subprocess.run(timeout=) only kills the direct child (the bridge
    wrapper), leaving its grandchildren alive as ppid=1 orphans. Measured
    leak: a dozen bridge/hypervisor orphans after a handful of aborted calls;
    each orphan holds a VMCI session and slows every later round trip —
    including other agents' harnesses on the same guest. start_new_session
    plus
    os.killpg is the only bounded-recycling pattern that survives a stuck VMCI.
    Raises EgoLiteGuestError naming pid/pgid when it had to kill the group.
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    killed = {"pgid": None, "done": False}

    def _kill():
        killed["done"] = True
        try:
            killed["pgid"] = os.getpgid(proc.pid)
            os.killpg(killed["pgid"], signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except OSError:
                pass

    timer = threading.Timer(max(0.5, float(timeout)), _kill)
    timer.daemon = True
    timer.start()
    try:
        out, err = proc.communicate()
    finally:
        timer.cancel()
    if killed["done"]:
        raise EgoLiteGuestError(
            "%s: timed out after %.1fs; killed process group pid=%s pgid=%s "
            "(group SIGKILLed; no bridge orphans left)"
            % (what, timeout, proc.pid, killed["pgid"]))
    return out, err, proc.returncode


def _pull_guest_diag(nonce: str) -> str:
    """Fetch the guest stage-trace for a failed call (best effort, one extra trip).

    Bounded via _run_bounded (process-group kill): this was the last remaining
    bare subprocess.run(timeout=) call site — the exact source of leaked
    bridge orphans: the round-trip path had already been fixed, the diag path
    had not.
    """
    try:
        out, _err, _rc = _run_bounded(
            ["bash", str(VM), "cmd",
             "$p = Join-Path $env:TEMP '%s.diag.txt'; "
             "if (Test-Path -LiteralPath $p) { Get-Content -LiteralPath $p -Raw } else { 'no diag file' }"
             % nonce],
            DIAG_TIMEOUT_S, "diag_pull")
    except Exception as exc:  # noqa: BLE001 - diagnostics must never mask the real error
        return "(diag pull failed: %s)" % exc
    out = (out or "").strip().replace("\r", "")
    return out[-1200:] if out else "(empty diag)"


def _progress(msg: str) -> None:
    """Operational progress goes to stderr; stdout stays machine-readable."""
    print("[ego-lite-vm] %s" % msg, file=sys.stderr, flush=True)


def _fmt_timing(timing, wall=None) -> str:
    """Format guest stage timings, explicitly subordinated to host wall.

    host wall (measured here on the caller's clock) is the ONLY authoritative
    duration. Guest `*_ms` values are relative references within one run: the
    VM suspends and its clock jumps, so an absolute guest number is not
    trustworthy (measured: guestTotal=912s against hostWall=18.2s). If the two
    disagree by more than 5x, say so loudly.
    """
    if not isinstance(timing, dict):
        return "hostWall=n/a guest_ms=n/a(relative-only)"
    order = [("list_spaces_ms", "listSpaces"), ("claim_op_ms", "claimOp"),
             ("tabs_ms", "tabs"), ("probe_ms", "probe"),
             ("ready_ms", "readyWait"), ("evaluate_ms", "evaluate"),
             ("total_ms", "guestTotal")]
    parts = ["%s=%dms" % (label, timing[key]) for key, label in order
             if isinstance(timing.get(key), int)]
    if timing.get("clock"):
        parts.insert(0, "clock=%s" % timing["clock"])
    if timing.get("claim_branch"):
        parts.insert(0, "branch=%s" % timing["claim_branch"])
    if timing.get("spaces_listed") is not None:
        parts.insert(0, "spaces=%s" % timing["spaces_listed"])
    parts.append("guest_ms=relative-only")
    gt = timing.get("total_ms")
    if wall is not None and isinstance(gt, int) and float(wall) > 0:
        gt_s = gt / 1000.0
        parts.append("hostWall=%.1fs vs guestTotal=%.1fs" % (wall, gt_s))
        # Skew direction matters. The guest timer starts inside ego AFTER the
        # VMCI trip + process launch (~6.4s of every call, measured), so
        # hostWall >> guestTotal is the NORMAL healthy shape (7.5s vs 0.35s).
        # Only guestTotal > hostWall is physically impossible — the guest ran
        # inside the host window — and it can only mean the guest clock jumped
        # (VM suspend). Warning in the other direction would fire on every
        # healthy noop and train everyone to ignore it.
        if gt_s > 5.0 * float(wall):
            parts.append("WARN guest clock skew")
    return " ".join(parts)


def run_request(request: dict, timeout: float = DEFAULT_OP_TIMEOUT) -> dict:
    if not VM.exists():
        raise EgoLiteGuestError(
            "VM guest bridge not found: %s (set VM_SH)" % VM)
    # Per-call assert of the startup invariant:
    # page_abort < ego_eval < guest_wait < host_bound.
    budget = check_budget(timeout)
    nonce = "ego-guest-" + uuid.uuid4().hex
    req = dict(request, allowed_hosts=ALLOWED_HOSTS)
    if request.get("op") in ("targets", "evaluate", "screenshot", "goto") and "ensure_url" not in req:
        req["ensure_url"] = ENTRY_URL
    req_b64 = base64.b64encode(
        json.dumps(req, ensure_ascii=False).encode("utf-8")).decode("ascii")
    # The request rides inside the runner source: environment variables set in
    # the PowerShell wrapper are NOT inherited by the ego node runtime here.
    runner_src = RUNNER_JS.replace("__REQ_B64__", req_b64)
    runner_b64 = base64.b64encode(runner_src.encode("utf-8")).decode("ascii")

    script = r'''param([string]$Out)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:TEMP '%(nonce)s'
try {
    $exe = '%(exe)s'
    if (!(Test-Path -LiteralPath $exe)) { throw ('ego-browser not found: ' + $exe) }
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $runner = Join-Path $root 'runner.js'
    $stdout = Join-Path $root 'stdout.txt'
    $stderr = Join-Path $root 'stderr.txt'
    [IO.File]::WriteAllBytes($runner, [Convert]::FromBase64String('%(runner_b64)s'))
    # ego-browser writes its result to STDERR, and PowerShell 5.1 turns native
    # stderr into a terminating error under ErrorActionPreference=Stop. Drive it
    # through .NET Process so both streams and stdin are read as plain text.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.Arguments = 'nodejs'
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
    $psi.WorkingDirectory = $env:USERPROFILE
    $proc = [System.Diagnostics.Process]::Start($psi)
    $diag = Join-Path $env:TEMP '%(nonce)s.diag.txt'
    function Diag([string]$m) {
        try { Add-Content -LiteralPath $diag -Encoding UTF8 -Value ('[' + [DateTime]::Now.ToString('HH:mm:ss.fff') + '] ' + $m) } catch {}
    }
    Diag '[0] start'
    $proc.StandardInput.Write([IO.File]::ReadAllText($runner, [Text.Encoding]::UTF8))
    $proc.StandardInput.Close()
    # ego-browser writes EGO_RESULT= on stdout/stderr; reading the two pipes one
    # after the other deadlocks once the child passes the ~4KB pipe buffer
    # (child blocks writing, we block waiting for stdout EOF). Duplicate that
    # and every >4KB result became a silent 240s hang; drain both concurrently
    # and never wait for the child itself longer than $WaitMs. $WaitMs is
    # guest_wait = host_bound - 5s: the guest MUST die before the host watchdog
    # does, so the result/diag file gets written and pulled back.
    $pOut = $proc.StandardOutput.ReadToEndAsync()
    $pErr = $proc.StandardError.ReadToEndAsync()
    $waitMs = %(wait_ms)d
    if (!$proc.WaitForExit($waitMs)) {
        Diag ('[!] ego-browser did not exit within ' + $waitMs + 'ms; killing')
        try { $proc.Kill() } catch {}
        throw ('ego-browser did not exit within ' + $waitMs + 'ms')
    }
    $null = $pOut.Wait(2000)
    $null = $pErr.Wait(2000)
    $text = ''
    $errText = ''
    if ($pOut.IsCompleted) { $text = $pOut.Result }
    if ($pErr.IsCompleted) { $errText = $pErr.Result }
    $code = $proc.ExitCode
    Diag ('[1] stdout bytes=' + $text.Length)
    Diag ('[2] stderr bytes=' + $errText.Length)
    if (!$text) { $text = '' }
    if (!$errText) { $errText = '' }
    $combined = ($text + "`n" + $errText)
    $line = ($combined -split "`r?`n" | Where-Object { $_ -like 'EGO_RESULT=*' } | Select-Object -Last 1)
    $lineLen = 0
    if ($line) { $lineLen = $line.Length }
    Diag ('[3] EGO_RESULT line length=' + $lineLen)
    if (!$line) {
        $detail = ($errText + ' ' + $text).Trim() -replace '\s+', ' '
        if ($detail.Length -gt 600) { $detail = $detail.Substring(0, 600) }
        throw ('ego-browser produced no result (exit ' + $code + '): ' + $detail)
    }
    $payload = $line.Substring('EGO_RESULT='.Length) | ConvertFrom-Json
    Diag ('[4] ConvertFrom-Json ok')
    @{ok=$payload.ok; value=$payload.value; error=$payload.error;
      timing=$payload.timing; used=$payload.used} |
        ConvertTo-Json -Depth 40 -Compress | Set-Content -LiteralPath $Out -Encoding UTF8
    Diag '[6] result written'
} catch {
    $msg = '{0}: {1}' -f $_.Exception.GetType().Name, $_.Exception.Message
    $dbg = 'stdout=' + (($text -replace '\s+', ' ')) + ' | stderr=' + (($errText -replace '\s+', ' '))
    if ($dbg.Length -gt 800) { $dbg = $dbg.Substring(0, 800) }
    @{ok=$false; error=($msg + ' || ' + $dbg + ' || diag=' + $diag)} |
        ConvertTo-Json -Depth 10 -Compress | Set-Content -LiteralPath $Out -Encoding UTF8
} finally {
    if (Test-Path -LiteralPath $root) {
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}
''' % {"exe": EGO_EXE, "nonce": nonce, "runner_b64": runner_b64,
       "req_b64": req_b64, "wait_ms": budget["guest_wait"]}

    with tempfile.TemporaryDirectory(prefix=nonce) as tmp:
        ps = Path(tmp) / (nonce + ".ps1")
        ps.write_text(script, encoding="utf-8-sig")
        _progress("op=%s space=%s -> vmci round trip (%s, nonce=%s)"
                  % (req.get("op"), req.get("space"), budget_line(budget, timeout), nonce))
        t_wall = time.time()
        # start_new_session so the watchdog can SIGKILL the whole process group:
        # a bare subprocess.run(timeout) only kills the bridge wrapper,
        # leaving the hypervisor CLI and guest PowerShell alive as orphans that
        # hold VMCI sessions and slow down every later call (measured leak: a
        # dozen such processes after a handful of aborted calls).
        proc = subprocess.Popen(
            ["bash", str(VM), "run", str(ps), nonce + ".json", nonce + ".json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True)
        # Watchdog: communicate(timeout=...) alone has proven insufficient (one
        # call returned after 147s with a 45s bound), so kill the group from a
        # timer thread as the authoritative deadline. host_bound == timeout:
        # no padding any more, otherwise the guest outruns the host again.
        deadline_hit = []
        pgid_seen = []

        def _kill_group():
            deadline_hit.append(True)
            try:
                pgid_seen.append(os.getpgid(proc.pid))
                os.killpg(pgid_seen[-1], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pgid_seen.append(None)

        watchdog = threading.Timer(timeout + HOST_PAD_MS / 1000.0, _kill_group)
        watchdog.daemon = True
        watchdog.start()
        try:
            out, err = proc.communicate()
            result = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        finally:
            watchdog.cancel()
        wall = time.time() - t_wall
        if deadline_hit:
            diag = _pull_guest_diag(nonce)
            raise EgoLiteGuestError(
                "vmci_round_trip_timeout after %.1fs (host bound %ss = --timeout "
                "+%.0fs; watchdog SIGKILLed process group pid=%s pgid=%s — group "
                "killed, no bridge orphans): op=%s space=%s target=%s; the guest "
                "action may have run. budget: %s; diag=%s"
                % (wall, timeout + HOST_PAD_MS / 1000.0, HOST_PAD_MS / 1000.0,
                   proc.pid,
                   pgid_seen[-1] if pgid_seen else None, req.get("op"),
                   req.get("space"), req.get("target_id") or "(auto)",
                   budget_line(budget, timeout), diag))
        raw = (result.stdout or "").lstrip("\ufeff").strip()
        try:
            response = json.loads(raw)
        except ValueError as exc:
            detail = ((result.stderr or "") + " " + raw)[:400].replace("\n", " ")
            raise EgoLiteGuestError(
                "invalid or missing VMCI response (%s); guest action may have run"
                % detail.strip()) from exc
        if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
            raise EgoLiteGuestError("invalid VMCI ego response envelope")
        used = response.get("used") if isinstance(response.get("used"), dict) else {}
        where = ""
        if used.get("target_id"):
            where = " target=%s" % used["target_id"]
        _progress("op=%s space=%s done hostWall=%.1fs [authoritative] %s%s"
                  % (req.get("op"), req.get("space"), wall,
                     _fmt_timing(response.get("timing"), wall), where))
        if used.get("page"):
            _progress("page: %s" % used["page"])
        if used.get("substituted"):
            _progress("WARNING target substituted: requested=%s used=%s url=%s (%s)"
                      % (req.get("target_id") or req.get("want_url"), used.get("target_id"),
                         used.get("url"), used.get("substitute_reason")))
        if used.get("auto_picked"):
            _progress("WARNING target auto-picked: %s url=%s (no target_id/want_url given)"
                      % (used.get("target_id"), used.get("url")))
        if not response["ok"]:
            err = str(response.get("error") or "guest ego operation failed")
            # target contract errors are self-explanatory; do not pay another
            # VMCI trip just to fetch a stage trace that says the same thing.
            contract = err.startswith(("target_not_found", "target_url_not_found",
                                       "no_target"))
            diag = "(skipped)" if contract else _pull_guest_diag(nonce)
            raise EgoLiteGuestError("%s [diag=%s]" % (err, diag))
        return {"ok": True, "value": response.get("value"),
                "timing": response.get("timing"), "used": used}


def evaluate(expr: str, target_id=None, want_url=None, space=None,
             timeout=DEFAULT_OP_TIMEOUT) -> dict:
    """Evaluate JS in the guest page and return the parsed value.

    The guest returns a JS value; JSON round-trips through the file channel, so
    the expression must produce something JSON-serialisable. The JS itself is
    capped at ego's fixed 15000ms — budget["page_abort"] must be inside that.
    """
    req = {"op": "evaluate", "expr": expr,
           "target_id": target_id, "want_url": want_url, "space": space or DEFAULT_SPACE}
    return run_request(req, timeout)["value"]


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="ego-lite over VMCI (Windows guest browser)",
        epilog="targets auto-creates a missing task space; when EGO_ENTRY_URL is set "
               "and the space has no http tab, targets navigates that allowlisted "
               "(fail-closed) entry page once before listing tabs.")
    ap.add_argument("op", choices=["targets", "goto", "evaluate", "screenshot", "finish"])
    ap.add_argument("--url")
    ap.add_argument("--js-file")
    ap.add_argument("--target-id")
    ap.add_argument("--want-url")
    ap.add_argument("--path")
    ap.add_argument("--space", default=DEFAULT_SPACE)
    ap.add_argument("--ready-timeout", type=float, default=None,
                    help="ms cap for the document ready-state wait (guest side); "
                         "best-effort, never raises (default 10000)")
    ap.add_argument("--probe-page", action="store_true",
                    help="also report the target's url/readyState/app-chrome probe on stderr")
    ap.add_argument("--timeout", type=float, default=None,
                    help="base bound for one VMCI round trip in seconds "
                         "(default: per op, targets=15 evaluate=30; minimum 14). "
                         "Pads are unchanged from the proven on-disk chain and now "
                         "derive from ONE table (budget_ms): the guest child is "
                         "killed at timeout+2s, the host watchdog SIGKILLs the whole "
                         "process group (bridge + hypervisor CLI included) at "
                         "timeout+5s. The "
                         "page-side fetch must abort at <=12s because ego lite kills "
                         "any page JavaScript at a hard, non-configurable 15s "
                         "(page.evaluate's second argument is rejected: 'string "
                         "expression does not accept an argument'); page JS longer "
                         "than 15s is unavailable on this transport.")
    ap.add_argument("--allow-substitute", action="store_true",
                    help="when an explicit --target-id/--want-url no longer exists, "
                         "fall back to another tab in the space (prints a WARNING)")
    a = ap.parse_args()
    req = {"op": a.op, "space": a.space, "target_id": a.target_id,
           "want_url": a.want_url, "url": a.url, "path": a.path}
    if a.ready_timeout:
        req["ready_timeout_ms"] = a.ready_timeout
    if a.probe_page:
        req["probe_page"] = True
    if a.allow_substitute:
        req["allow_substitute"] = True
    if a.js_file:
        req["expr"] = Path(a.js_file).read_text(encoding="utf-8")
    req = {k: v for k, v in req.items() if v is not None}
    timeout = a.timeout if a.timeout else OP_TIMEOUTS.get(a.op, DEFAULT_OP_TIMEOUT)
    # Startup assertion, printed so every manual run leaves evidence.
    try:
        _startup = check_budget(timeout)
    except EgoLiteBudgetError as exc:
        print("[ego-lite-vm] CONFIG ERROR: %s" % exc, file=sys.stderr)
        sys.exit(3)
    print("[ego-lite-vm] startup budget assert OK: %s"
          % budget_line(_startup, timeout), file=sys.stderr)
    print(json.dumps(run_request(req, timeout), ensure_ascii=False, indent=1))
