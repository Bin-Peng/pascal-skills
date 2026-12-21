#!/usr/bin/env python3
"""ego-lite-over-VMCI transport for the <site> guest browser.

Why: `ego-browser` has no host->guest transport (its `--ego-server-name` is a
local Mojo named IPC, and neither host nor guest ego listens on TCP), and the
guest's VPN kills every host<->guest network path. VMCI is the only channel
that survives, so this ships a fixed runner script into the guest and streams
one JSON request per VMCI round trip.

Verified contract (do not change casually):

    run_request(request, timeout) -> {"ok": True, "value": <json>}

    requests: {"op":"targets"}
              {"op":"goto","url":...,"want_url":...}
              {"op":"evaluate","expr":<js>,"target_id":...,"want_url":...}
              {"op":"screenshot","path":"C:\\...png","want_url":...}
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
  reused; never create a new browser profile or close user pages.
* ego lite kills ANY page JavaScript at a hard 15000ms (EGO_PAGE_JS_CAP_MS):
  there is no per-call and no env/config override (measured 2026-12-15, see the
  budget block below). Page scripts that need longer are unavailable over this
  transport; shrink the server-side work instead.
* The timeout numbers are derived HERE and nowhere else (budget_ms).
  kibana_query.py imports them instead of keeping a second copy — the old
  duplication is what produced `page abort 32000ms` above ego's 15s cap.
* Every host->guest subprocess (round trip AND diag pull) runs in its own
  process group and is SIGKILLed group-wide on timeout; a bare
  subprocess.run(timeout=) only kills `bash vm.sh` and leaves vmrun/vm.sh
  grandchildren as ppid=1 orphans that hold VMCI sessions and slow down every
  later call (measured leak: 10 vmrun + 6 vm.sh run).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

VM = Path(os.environ.get("VM_SH") or
          Path.home() / ".agents/skills/<vm-bridge-skill>/scripts/vm.sh")
EGO_EXE = os.environ.get(
    "EGO_GUEST_EXE",
    r"C:\Program Files\<vendor>\ego lite\Application\Current\ego-browser.exe")
ALLOWED_HOSTS = ["<kibana-host>", "<kibana-host-2>"]
DEFAULT_SPACE = "<site>-kibana"
# One VMCI round trip costs ~6-7s of host wall time (transport + ego-browser
# process start) while the guest-side script is ~0.1-0.5s. A hard host bound is
# therefore mandatory: without it a stuck guest hangs the caller forever.
# Every bound below is >= MIN_HOST_TIMEOUT_S: a smaller one cannot keep the
# budget order (see check_budget) and would let the host die before the guest,
# which is the inversion that hid every real error in earlier runs.
DEFAULT_OP_TIMEOUT = 30.0
OP_TIMEOUTS = {"targets": 15.0, "goto": 45.0, "screenshot": 30.0, "finish": 20.0,
               "evaluate": DEFAULT_OP_TIMEOUT}
# Entry page used to recover a space whose tab was closed or never navigated.
# Point EGO_ENTRY_URL elsewhere to target another environment's Kibana.
ENTRY_URL = os.environ.get(
    "EGO_ENTRY_URL",
    "https://<kibana-host>/s/<space>/app/home")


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
#   raise. Evidence (measured twice on 2026-12-15, task/ego-fix-202612152137):
#     - over-length page JS returns verbatim:
#       "page.evaluate timed out after 15000ms while waiting for page
#        JavaScript. The Page is responsive, but the evaluation is still
#        pending ..."          (err-dv-list.txt, RC=1)
#     - the options form is rejected outright:
#       page.evaluate(expr, {timeout: 30000}) ->
#       "page.evaluate string expression does not accept an argument"
#       (err-t12-sleep20-eval30.txt, RC=1)
#     - the bundled ego skill docs (~/.local/share/ego/ego-skills, bundle
#       0.6.5.32) expose no knob for it either.
#   => 15s is NOT adjustable from this transport. Page JS that needs more than
#      ~12s is unavailable over ego-lite-vm; make the server-side work smaller.
# * page_abort (the AbortController timer inside OUR page script) must fire
#   strictly before 15000ms, otherwise ego's opaque message is all the caller
#   ever sees (that was defect #2: the derived 32000ms abort could never run).
# * guest_wait = timeout+2s (child kill) < host_bound = timeout+5s (watchdog
#   killpg) — unchanged from the on-disk behavior; the printed budget line just
#   tells the truth now (the old print swapped the two labels at a glance:
#   "guest_wait=timeout+2 < host_bound=timeout+5" but err-dv-list ran under an
#   intermediate commit that printed host 40 < guest 45).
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
// REQ 由传输层提供：fast 路径在前缀里写 globalThis.__EGO_REQ；
// 旧 PowerShell 路径把整份 base64 内联替换 __REQ_B64__。两条路共用这一份源码。
const REQ = globalThis.__EGO_REQ ||
  JSON.parse(Buffer.from('__REQ_B64__', 'base64').toString('utf8'));
const NAME = REQ.space || '<site>-kibana';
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

// Read-only: list what exists without creating a new space. Probing must never
// leave an empty space behind.
async function peek() {
  const entries = await listTaskSpaces();
  const mine = entries.filter((s) => s.name === NAME);
  if (!mine.length) throw new Error('no task space named ' + NAME + '; create one with goto');
  const entry = mine[0];
  if (entry.ownership === 'user') return await claimTaskSpace(NAME);
  if (entry.ownership === 'agentDelegatedToUser') return await takeOverTaskSpace(NAME);
  return await useTaskSpace(NAME);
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
  const task = (REQ.op === 'targets') ? await peek() : await claim();
  let out;
  if (REQ.op === 'targets') {
    const tabs = await task.tabs();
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
      const host = new URL(REQ.ensure_url).hostname;
      const allowed = REQ.allowed_hosts || [];
      if (allowed.length && !allowed.includes(host))
        throw new Error('ensure_url host not allowed: ' + host);
      const tabs0 = await task.tabs();
      page = tabs0.length ? tabs0[0].page : task.page('p1');
      await page.goto(REQ.ensure_url);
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
        appChrome: !!document.querySelector('[data-test-subj="kibanaChrome"]'),
        hasKbnConfig: !!window.kbnConfig,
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

    subprocess.run(timeout=) only kills the direct child (`bash vm.sh`),
    leaving vmrun/vm.sh grandchildren alive as ppid=1 orphans. Measured leak
    (2026-12-15): 10 vmrun + 6 vm.sh run after a handful of aborted calls; each
    orphan holds a VMCI session and slows every later round trip — including
    other agents' harnesses on the same VM. start_new_session=True plus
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
            "(已 kill 进程组，无 vmrun/vm.sh 孤儿残留)"
            % (what, timeout, proc.pid, killed["pgid"]))
    return out, err, proc.returncode


def _pull_guest_diag(nonce: str) -> str:
    """Fetch the guest stage-trace for a failed call (best effort, one extra trip).

    Bounded via _run_bounded (process-group kill): this was the last remaining
    bare subprocess.run(timeout=) call site — the exact source of the orphan
    vmrun processes, because the round-trip path was already fixed but the diag
    path was not.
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



# ---------------------------------------------------------------------------
# Fast transport（候选 v2）：把「脚本传输 + guest 外壳 + 回传」压到最小，
# 并保证**请求内容永不进入任何进程命令行或日志**（只走 guest 文件）。
#
# 一次批次的 VMCI 调用（每次调用 = 一次 vmrun）：
#   暖：push(本批 js) + run(cmd bat) + pull(原始 out)          -> 3 次
#   冷：+ mkdir + push(常量 bat)                              -> 5 次
# 对照（原 PowerShell 路径）：put(wrapper.ps1) + runProgramInGuest(powershell) + get
#   —— 外壳脚本里内联了整份请求，且 PS 的 ReadToEndAsync 要等 ego 的管道句柄关闭。
#
# 语义保留：
#   * 预算表仍是 budget_ms() 那四个数字；page_abort < ego_eval < guest_wait < host_bound。
#   * 结果整段回传（ego 的 stdout+stderr 落同一个 out 文件），宿主解析最后一条
#     EGO_RESULT= 行；失败时这段 stderr 就是诊断证据。
#   * 目标保护、动作语义由调用方传进来的 runner_js 决定（ego_web 与单动作共用）。
#   * **重试只在「确定未开始执行」时发生**：bat 在启动 ego 之前写 started 标记；
#     标记不存在 => 一定没跑过（可以重推重跑一次）；标记存在但没有可解析结果
#     => 结果不确定，一律不重放，直接报错并回传证据。
#   * 超时回收：宿主 watchdog 仍按 timeout+HOST_PAD 对**整个进程组** SIGKILL；
#     guest 侧期限由 runner 自己的批级 deadline + process.exit 保证（见 ego_web
#     的 runner：到点把剩余动作标 skipped 并立即打印退出），因此 ego 的
#     process 不会在宿主放弃后长期驻留。
#   * 缓存有效性：guest 里的常量 bat 按内容哈希命名/校验；本批 js 每批重推，
#     永不缓存；runner 在结果里回传 build=sha256(runner 源) 前 16 位，宿主比对，
#     证明「跑的就是我发的那一份」，陈旧 runner 不会被当成本批结果。
# ---------------------------------------------------------------------------
FAST_GUEST_SUBDIR = "ego5s-v4"
# 单变量开关：1 = 结果与控制记录用「分帧单文件」（少一次回传/删除）；0 = 旧的两文件
FAST_FRAME = os.environ.get("EGO_LITE_FRAME", "1") == "1"
FAST_STATE_PATH = os.environ.get(
    "EGO_FAST_STATE", str(Path.home() / ".cache/ego-lite-fast/guest-state.json"))
# 启动方式只有一种：guest 侧 fail-closed 外壳（bat）。
# 内联 cmd 管道实测与 bat 同价（run 1.41-1.55s vs 1.41-1.53s），只省一次性 0.6s 冷部署，
# 却需要 guest 侧解析 8.3 短路径（多两次 VMCI 调用）或带引号的命令行（v1 已证明易碎），
# 按「无实质收益即弃用」不采用。

# bat 只接收**路径**（js / out / started 标记），不含任何请求数据。
FAST_BAT = r"""@echo off
setlocal
set "O=%~2"
set "M=%~3"
set "C=%~4"
del /f /q "%O%" 2>nul
del /f /q "%M%" 2>nul
del /f /q "%C%" 2>nul
> "%M%" echo EGO5S_START 2>nul
rem --- fail-closed gate: verify by CONTENT (if exist is true for dirs; echo keeps errorlevel). ---
rem --- exit 91 means no action could have run. ASCII only: cmd reads the OEM codepage. ---
type "%M%" 2>nul | find "EGO5S_START" >nul 2>nul
if errorlevel 1 ( del /f /q "%O%" 2>nul & exit /b 91 )
type "%~1" | "__EGO_EXE__" nodejs > "%O%" 2>&1
rem --- per-request reclaim: delete ONLY this call's own files, by name. ---
del /f /q "%~1" 2>nul
del /f /q "%M%" 2>nul
rem --- control record: written ONLY after confirming both files are really gone. ---
rem --- the result body is never used as the criterion (a page may print the same text). ---
set "JSG=1"
set "MKG=1"
if exist "%~1" set "JSG=0"
if exist "%M%" set "MKG=0"
if "%JSG%%MKG%"=="11" ( > "%C%" echo EGO5S_CTL ok=1 js_gone=1 marker_gone=1 ) else ( > "%C%" echo EGO5S_CTL ok=0 js_gone=%JSG% marker_gone=%MKG% )
rem --- framed trailer (single-file variant): nonce + exact body length + ctl flags. ---
rem --- written by this shell AFTER ego exited; the host binds it by offset+nonce, ---
rem --- so a page cannot forge it (its text lands inside the declared body). ---
for %%A in ("%O%") do set "BODYLEN=%%~zA"
>> "%O%" echo EGO5S_FRAME %~n1 %BODYLEN% %JSG% %MKG%
exit /b 0""".replace("__EGO_EXE__", EGO_EXE)

_FAST = {"guest_dir": None, "dir_ok": False, "bat_sha": None, "loaded": False}


def _fast_state_load() -> None:
    """从状态文件恢复「guest 传输事实」（目录/哈希/可用性），省掉每次调用的 2 次探测。

    这里只有路径与哈希：不含请求内容、不含凭据。状态是**提示**而非结果缓存，
    正确性由两处兜底：started 标记不存在的重推重试、以及 runner 回传的 build 比对。
    """
    if _FAST["loaded"]:
        return
    _FAST["loaded"] = True
    try:
        st = json.loads(Path(FAST_STATE_PATH).read_text(encoding="utf-8"))
    except Exception:
        return
    if isinstance(st, dict):
        cached = st.get("guest_dir") or None
        # 缓存有效性：只接受**属于当前子目录**的缓存。旧版本子目录（ego5s-v2/v3）留下的
        # 路径必须丢弃，否则会一直用旧目录（本轮实测到这个真实缺陷）。
        if cached and cached.rstrip("\\").endswith(FAST_GUEST_SUBDIR):
            _FAST["guest_dir"] = cached
            _FAST["dir_ok"] = bool(st.get("dir_ok"))
            _FAST["bat_sha"] = st.get("bat_sha") or None


def _fast_state_save() -> None:
    try:
        p = Path(FAST_STATE_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"guest_dir": _FAST["guest_dir"],
                                   "dir_ok": _FAST["dir_ok"],
                                   "bat_sha": _FAST["bat_sha"]}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def _fast_state_reset() -> None:
    _FAST.update({"dir_ok": False, "bat_sha": None})
    _fast_state_save()
_VM_SH_S = str(VM).replace('"', '\\"')


def _fast_boot() -> str:
    """复用 <vm-bridge-skill> 的配置加载与 vr()/put_f()/get_f()，不改 vm.sh。

    显式的前置断言：vm.sh 不可读、或载入后 vr 不是函数 -> 直接以 BOOT_FAIL 退出，
    这样「启动失败」是 shell 层的可判读错误，不会被误当成「guest 侧没有残留」。
    """
    return ('set -uo pipefail\n'
            'if [ ! -r "%s" ]; then echo "BOOT_FAIL: vm.sh not readable" >&2; exit 97; fi\n'
            'source <(sed \'/^load_cfg$/,$d\' "%s") || { echo "BOOT_FAIL: source" >&2; exit 97; }\n'
            'SD="$(cd "$(dirname "%s")" && pwd -P)"\n'
            'load_cfg >/dev/null 2>&1 || { echo "BOOT_FAIL: load_cfg" >&2; exit 98; }\n'
            'type -t vr >/dev/null || { echo "BOOT_FAIL: vr undefined" >&2; exit 98; }\n'
            % (_VM_SH_S, _VM_SH_S, _VM_SH_S))


def _fast_sh(script: str, timeout: float):
    """跑一段带 load_cfg/vr()/put_f()/get_f() 的 bash；上界与进程组回收同 _run_bounded。

    _run_bounded 返回 (stdout, stderr, rc)，这里包成 CompletedProcess 便于阅读。
    """
    out, err, rc = _run_bounded(["bash", "-c", _fast_boot() + script],
                                timeout, "fast_vmci")
    return subprocess.CompletedProcess(["bash"], rc, out, err)


def _fast_q(s: str) -> str:
    return "'" + str(s).replace("'", "'\\''") + "'"


def _fast_ms(t0: float) -> int:
    return int(round((time.monotonic() - t0) * 1000))


def _fast_resolve_dir(timeout: float) -> str:
    _fast_state_load()
    if _FAST["guest_dir"]:
        return _FAST["guest_dir"]
    r = _fast_sh('echo "$GTMP"\n', timeout)
    gtmp = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else ""
    if not gtmp:
        raise EgoLiteGuestError("cannot resolve guest TEMP: %s" % (r.stderr or "")[-300:])
    _FAST["guest_dir"] = gtmp.rstrip("\\") + "\\" + FAST_GUEST_SUBDIR
    _fast_state_save()
    return _FAST["guest_dir"]


def _fast_ensure_dir(gdir: str, timeout: float) -> None:
    if _FAST["dir_ok"]:
        return
    r = _fast_sh('D=%s\n'
                 'vr directoryExistsInGuest "$VMX" "$D" 2>&1 | grep -q "The directory exists" '
                 '&& { echo DIR_OK; exit 0; }\n'
                 'vr createDirectoryInGuest "$VMX" "$D" >/dev/null 2>&1\n'
                 'vr directoryExistsInGuest "$VMX" "$D" 2>&1 | grep -q "The directory exists" '
                 '&& echo DIR_OK || echo DIR_FAIL\n' % _fast_q(gdir), timeout)
    if "DIR_OK" not in (r.stdout or ""):
        raise EgoLiteGuestError("guest dir create failed: %s | %s"
                                % ((r.stdout or "").strip()[-160:], (r.stderr or "")[-200:]))
    _FAST["dir_ok"] = True
    _fast_state_save()


def _fast_push_text(text: str, guest_name: str, gdir: str, timeout: float) -> None:
    with tempfile.TemporaryDirectory(prefix="ego-fast-") as tmp:
        lp = Path(tmp) / guest_name
        lp.write_bytes(text.encode("utf-8"))
        r = _fast_sh("put_f %s %s >/dev/null 2>&1 && echo OK || echo FAIL\n"
                     % (_fast_q(str(lp)), _fast_q("%s\\%s" % (gdir, guest_name))), timeout)
    if "OK" not in (r.stdout or ""):
        raise EgoLiteGuestError("push failed: %s (%s)"
                                % (guest_name, (r.stderr or "")[-200:]))


def _fast_ensure_bat(gdir: str, timeout: float) -> None:
    sha = hashlib.sha256(FAST_BAT.encode("utf-8")).hexdigest()[:16]
    if _FAST["bat_sha"] == sha:
        return
    _fast_push_text(FAST_BAT, "fast.bat", gdir, timeout)
    _FAST["bat_sha"] = sha
    _fast_state_save()


def _fast_pull(guest_path: str, timeout: float):
    with tempfile.TemporaryDirectory(prefix="ego-fast-") as tmp:
        lp = Path(tmp) / "out.txt"
        r = _fast_sh("get_f %s %s >/dev/null 2>&1 && echo OK || echo FAIL\n"
                     % (_fast_q(guest_path), _fast_q(str(lp))), timeout)
        if "OK" not in (r.stdout or ""):
            return None, (r.stderr or "").strip()[-300:]
        return lp.read_bytes(), None


def _fast_exists(guest_path: str, timeout: float) -> bool:
    r = _fast_sh('vr fileExistsInGuest "$VMX" %s 2>&1\n' % _fast_q(guest_path),
                 max(5.0, timeout / 3.0))
    return "The file exists." in (r.stdout or "")


def _fast_parse(raw: bytes):
    """从合并输出里取最后一条 EGO_RESULT= 行（宿主侧取代 ConvertFrom-Json）。"""
    if not raw:
        return None, "empty out file"
    text = raw.decode("utf-8", "replace").lstrip("\ufeff")
    lines = [l for l in text.splitlines() if l.startswith("EGO_RESULT=")]
    if not lines:
        tail = " | ".join(text.strip().splitlines()[-4:])[:400]
        return None, "no EGO_RESULT line; tail=%s" % tail
    try:
        payload = json.loads(lines[-1][len("EGO_RESULT="):])
    except ValueError as exc:
        return None, "json parse error: %s :: %s" % (exc, lines[-1][:300])
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return None, "invalid envelope: %s" % lines[-1][:300]
    return payload, None


# ===========================================================================
# v4：B1/B2/B3 修复
#  B1 每次调用（成功或异常、含最后一次）都**限时回收本次**的 js/out/marker；
#     正常路径由 guest 外壳自删 js+marker、宿主在回传后立刻删 out（都在同一次调用内），
#     异常路径由 `_fast_reclaim` 按名回收（同名三个文件，外加有界超时）。
#  B2 只删**本批 nonce** 对应的文件名，不做任何通配删除；别的批次的哨兵不会被碰。
#  B3 诊断只输出白名单元数据（字节数/布尔/枚举/白名单前缀的短片段），正文一律 <redacted>；
#     覆盖异常链、guest stderr 与批处理错误三处。
# ===========================================================================
CLEAN_SENTINEL = "EGO5S_CLEANED"   # v41：仅作历史常量保留，**不再作为清理判据**
# 诊断允许保留前缀的白名单（其余一律 <redacted>）。注意 "JavaScript evaluation failed"
# 后面会跟 `; expression: <整条表达式>`，必须在该分隔符处截断。
DIAG_PREFIX_WHITELIST = (
    "fast path", "batch_deadline", "host not allowed", "target_not_found",
    "target_url_not_found", "target_url_ambiguous", "no_page", "unknown op",
    "JavaScript evaluation failed", "net::", "ERR_", "EGO5S_", "invalid or missing",
    "vmci_round_trip_timeout", "page.",
)
DIAG_CUT_MARKERS = ("; expression:", "; page:", "; last URL", "; available=")


def _fast_sanitize(text, limit: int = 160) -> str:
    """诊断文本白名单化：只留首行、只留白名单前缀、截断可疑的附带正文。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = s.splitlines()[0]
    for mark in DIAG_CUT_MARKERS:
        if mark in s:
            s = s.split(mark)[0]
    s = re.sub(r"[^\x20-\x7e]", "?", s)
    if not s.startswith(DIAG_PREFIX_WHITELIST):
        return "<redacted>"
    # 白名单只保护**前缀本身**：`JavaScript evaluation failed at line 0, column 6: Error: <正文>`
    # 这类消息的尾巴可能带页面/数据，必须在第一个冒号或 " at line " 处截断。
    if s.startswith("JavaScript evaluation failed"):
        return "JavaScript evaluation failed"
    if s.startswith("net::"):
        m = re.match(r"net::([A-Z_]{3,40})", s)
        return "net::" + m.group(1) if m else "net::<redacted>"
    for cut in (":", " at line ", " at ", " -> "):
        if cut in s:
            s = s.split(cut)[0]
    return s[:limit]


def _fast_parse_kind(err) -> str:
    """把解析失败原因压成枚举（不含任何正文）。"""
    e = str(err or "")
    for kind, needle in (("no_result_line", "no EGO_RESULT line"),
                         ("bad_json", "json parse error"),
                         ("bad_envelope", "invalid envelope"),
                         ("nonce_mismatch", "nonce mismatch"),
                         ("build_mismatch", "build mismatch"),
                         ("empty_out", "empty out file")):
        if needle in e:
            return kind
    return "other"


def _fast_diag_meta(gdir: str, out_name: str, names, timeout: float, rc="?",
                    raw=None, begin_seen=None, stderr_text=None,
                    extra_err=None) -> dict:
    """**只**返回白名单元数据：字节数/布尔/枚举/短片段。绝不返回页面或 ES 正文。"""
    meta = {"rc": str(rc)}
    if raw is not None:
        text = raw.decode("utf-8", "replace")
        meta.update({"out_bytes": len(raw), "out_lines": len(text.splitlines()),
                     "has_result_line": any(l.startswith("EGO_RESULT=")
                                            for l in text.splitlines()),
                     "has_begin_line": begin_seen,
                     "has_clean_sentinel": CLEAN_SENTINEL in text})
    if stderr_text:
        meta["stderr_bytes"] = len(str(stderr_text))
        meta["stderr_kind"] = _fast_sanitize(stderr_text, 80)
    if extra_err:
        meta["error_kind"] = _fast_parse_kind(extra_err)
        meta["error_head"] = _fast_sanitize(extra_err)
    probes = []
    for n in names:
        try:
            probes.append([n.rsplit(".", 1)[-1], bool(_fast_exists("%s\\%s" % (gdir, n), timeout))])
        except Exception:  # noqa: BLE001 - 探测失败不掩盖原错
            probes.append([n.rsplit(".", 1)[-1], None])
    meta["present"] = dict(probes)
    return meta


def _fast_reclaim(gdir: str, names, timeout: float, nonce: str = "",
                  execution_ended: bool = True, attempts: int = 3) -> dict:
    """回收**本批**文件：只删 nonce 前缀的自己的名字，删完用目录清单核验。

    * 只在「执行已确认结束」且「残留归属可证（文件名以本批 nonce 开头）」时才限时重试；
      超时/执行状态未知时只做**一次**尽力删除，并明确标 unverified，绝不谎称已清理。
    * 从不扫/清共享目录：只按名删，核验只统计本批 nonce 前缀。
    """
    t0 = time.monotonic()
    bound = max(6.0, min(float(timeout) / 2.0, 12.0))
    pref = nonce or (names[0].rsplit(".", 1)[0] if names else "")
    hist = []
    max_try = attempts if execution_ended else 1
    leftover, probe_err = [], None
    for i in range(max_try):
        script = "".join('vr deleteFileInGuest "$VMX" %s >/dev/null 2>&1\n'
                         % _fast_q("%s\\%s" % (gdir, n)) for n in names)
        script += 'vr listDirectoryInGuest "$VMX" %s 2>&1\n' % _fast_q(gdir)
        try:
            r = _fast_sh(script, bound)
        except EgoLiteGuestError as exc:
            hist.append({"try": i + 1, "probe": "sh_failed", "error": str(exc)[:120]})
            probe_err = str(exc)[:160]
            break
        txt = (r.stdout or "").replace("\r", "")
        if r.returncode != 0 or "Directory list:" not in txt:
            # 探测本身失败：绝不当成「无残留」
            hist.append({"try": i + 1, "probe": "failed", "rc": r.returncode,
                         "stderr": (r.stderr or "").strip()[-120:]})
            probe_err = (r.stderr or "").strip()[-160:] or "no directory listing"
            leftover = []
            break
        listing = [ln.strip() for ln in txt.splitlines()
                   if ln.strip() and not ln.startswith(("Directory list", "The ", "Error"))]
        leftover = sorted({n for n in listing if pref and n.startswith(pref)})
        hist.append({"try": i + 1, "leftover": leftover})
        if not leftover:
            break
        if i + 1 < max_try:
            time.sleep(0.4)          # 限时重试：文件可能刚被 guest 释放
    if probe_err:
        state = "unverified"
    elif not leftover:
        state = "cleaned"
    else:
        state = "not_cleaned" if execution_ended else "unverified"
    return {"ok": state == "cleaned", "state": state, "ms": _fast_ms(t0),
            "bounded_s": bound, "attempted": list(names), "leftover": leftover,
            "tries": hist, "execution_ended": bool(execution_ended),
            "probe_error": probe_err, "not_cleaned": bool(leftover) or bool(probe_err),
            "errors": (["probe:%s" % probe_err] if probe_err else
                       ([] if not leftover else ["leftover:%s" % ",".join(leftover)])),
            # 执行状态未知时，即使此刻看空了也可能迟到写盘
            "may_reappear": not execution_ended}


def _fast_finish(gdir: str, out_name: str, names, nonce: str, timeout: float):
    """回传 + 删除本批 out/ctl + 用**目录清单**核验本批文件全都不在。

    判据只用「guest 目录里是否还存在本批 nonce 前缀的文件」+「控制记录是否由 guest
    在确认两文件消失后写出」。结果正文一律不参与清理判定（页面可以打印同样的字符串）。
    """
    t0 = time.monotonic()
    out_path = "%s\\%s" % (gdir, out_name)
    ctl_name = "%s.ctl" % nonce
    ctl_path = "%s\\%s" % (gdir, ctl_name)
    with tempfile.TemporaryDirectory(prefix="ego-fast-") as tmp:
        lp = Path(tmp) / "out.txt"
        lc = Path(tmp) / "ctl.txt"
        script = (
            "get_f %s %s >/dev/null 2>&1 && echo GET_OUT || echo MISS_OUT\n"
            "get_f %s %s >/dev/null 2>&1 && echo GET_CTL || echo MISS_CTL\n"
            'vr deleteFileInGuest "$VMX" %s >/dev/null 2>&1; echo DEL_OUT_RC=$?\n'
            'vr deleteFileInGuest "$VMX" %s >/dev/null 2>&1; echo DEL_CTL_RC=$?\n'
            'vr listDirectoryInGuest "$VMX" %s 2>&1\n'
            % (_fast_q(out_path), _fast_q(str(lp)), _fast_q(ctl_path), _fast_q(str(lc)),
               _fast_q(out_path), _fast_q(ctl_path), _fast_q(gdir)))
        r = _fast_sh(script, timeout)
        raw = lp.read_bytes() if lp.exists() else None
        ctl = lc.read_text(encoding="utf-8", errors="replace") if lc.exists() else None
    out = r.stdout or ""
    listing = [ln.strip() for ln in out.replace("\r", "").splitlines()
               if ln.strip() and not ln.startswith(("Directory list", "GET_", "MISS_", "DEL_",
                                                    "The ", "Error"))]
    leftover = sorted({n for n in listing if n.startswith(nonce)})
    ctl_txt = (ctl or "").strip()
    ctl_present = ctl is not None
    ctl_ok = ctl_present and "ok=1" in ctl_txt
    rec = {"ctl_present": ctl_present, "ctl_ok": ctl_ok,
           "ctl_text": ctl_txt[:80], "leftover": leftover,
           "out_pulled": raw is not None,
           "list_entries": len(listing), "ms": _fast_ms(t0)}
    rec["ok"] = bool(ctl_ok and not leftover)
    if not rec["ok"] and leftover:
        # 兜底：只删本批 nonce 前缀的文件，然后重新列目录核验（失败/迟写才走这里）
        fix = "".join('vr deleteFileInGuest "$VMX" %s >/dev/null 2>&1\n'
                      % _fast_q("%s\\%s" % (gdir, n)) for n in leftover)
        fix += 'vr listDirectoryInGuest "$VMX" %s 2>&1\n' % _fast_q(gdir)
        r2 = _fast_sh(fix, timeout)
        l2 = [ln.strip() for ln in (r2.stdout or "").replace("\r", "").splitlines()
              if ln.strip() and not ln.startswith(("Directory list", "The ", "Error"))]
        rec["fallback_left"] = sorted({n for n in l2 if n.startswith(nonce)})
        rec["fallback_ok"] = not rec["fallback_left"]
        rec["ok"] = bool(ctl_ok and rec["fallback_ok"])
        rec["ms"] = _fast_ms(t0)
    if not ctl_present:
        rec["reason"] = "ctl_missing"
    elif not ctl_ok:
        rec["reason"] = "ctl_reports_not_gone"
    elif rec.get("leftover") and not rec.get("fallback_ok", False):
        rec["reason"] = "leftover_present"
    return raw, (None if raw is not None else "pull_failed"), rec


FRAME_TAG = b"EGO5S_FRAME "


def _fast_parse_frame(raw: bytes, nonce: str):
    """校验分帧尾：必须**最后一条**、nonce 一致、且声明长度等于尾行起始偏移。"""
    if not raw:
        return None, "empty"
    off = raw.rfind(FRAME_TAG)
    if off < 0:
        return None, "frame_missing"
    line = raw[off:].split(b"\n")[0].strip()
    parts = line.split()
    if len(parts) != 5 or parts[0] != b"EGO5S_FRAME":
        return None, "frame_malformed"
    try:
        declared = int(parts[2])
    except ValueError:
        return None, "frame_malformed"
    if parts[1].decode("utf-8", "replace") != nonce:
        return None, "frame_nonce_mismatch"
    if off != declared:
        return None, "frame_offset_mismatch"
    return {"nonce": nonce, "body_len": declared,
            "js_gone": parts[3] == b"1", "marker_gone": parts[4] == b"1"}, None


def _fast_finish_framed(gdir: str, out_name: str, nonce: str, timeout: float):
    """分帧单文件：回传一次 -> 校验尾 -> 删该文件 -> 列目录核验。"""
    t0 = time.monotonic()
    out_path = "%s\\%s" % (gdir, out_name)
    with tempfile.TemporaryDirectory(prefix="ego-fast-") as tmp:
        lp = Path(tmp) / "out.txt"
        script = ("get_f %s %s >/dev/null 2>&1 && echo GET_OUT || echo MISS_OUT\n"
                  'vr deleteFileInGuest "$VMX" %s >/dev/null 2>&1; echo DEL_OUT_RC=$?\n'
                  'vr deleteFileInGuest "$VMX" %s >/dev/null 2>&1; echo DEL_CTL_RC=$?\n'
                  'vr listDirectoryInGuest "$VMX" %s 2>&1\n'
                  % (_fast_q(out_path), _fast_q(str(lp)), _fast_q(out_path),
                     _fast_q("%s\\%s.ctl" % (gdir, nonce)), _fast_q(gdir)))
        r = _fast_sh(script, timeout)
        raw = lp.read_bytes() if lp.exists() else None
    txt = (r.stdout or "").replace("\r", "")
    if r.returncode != 0 or "Directory list:" not in txt:
        return raw, "probe_failed", {"ok": False, "state": "unverified",
                                     "probe_error": (r.stderr or "").strip()[-160:]}
    listing = [ln.strip() for ln in txt.splitlines()
               if ln.strip() and not ln.startswith(("Directory list", "The ", "Error",
                                                    "GET_", "MISS_", "DEL_"))]
    leftover = sorted({n for n in listing if n.startswith(nonce)})
    frame, ferr = _fast_parse_frame(raw, nonce)
    ctl_ok = bool(frame and frame["js_gone"] and frame["marker_gone"])
    rec = {"ok": bool(ctl_ok and not leftover), "mode": "framed",
           "frame": frame, "frame_error": ferr, "leftover": leftover,
           "out_pulled": raw is not None, "ms": _fast_ms(t0),
           "ctl_ok": ctl_ok, "ctl_present": frame is not None}
    if not rec["ok"]:
        rec["reason"] = ferr or ("leftover_present" if leftover else "ctl_reports_not_gone")
        rec["state"] = "not_cleaned"
    else:
        rec["state"] = "cleaned"
    return raw, (None if raw is not None else "pull_failed"), rec


def run_request_fast(request: dict, timeout: float = DEFAULT_OP_TIMEOUT,
                     runner_js: str = None, expect_build: str = None) -> dict:
    """v4：与 v3 同语义，但每次调用都限时回收自己的文件（成功/异常/最后一次）。"""
    ctx = _fast_prepare(request, timeout, runner_js, expect_build)
    try:
        ret = _fast_execute(ctx)
    except EgoLiteGuestError as exc:
        cl = _fast_reclaim(ctx["gdir"], ctx["names"], ctx["timeout"], ctx["nonce"])
        if not cl["ok"]:
            _progress("WARN guest cleanup incomplete after failure: %s"
                      % json.dumps(cl, ensure_ascii=False))
        raise EgoLiteGuestError("%s | cleanup=%s"
                                % (str(exc), json.dumps(cl, ensure_ascii=False))) from exc
    if not ret["used"]["cleanup"]["ok"]:
        _progress("WARN guest cleanup incomplete: %s"
                  % json.dumps(ret["used"]["cleanup"], ensure_ascii=False))
    return ret


def _fast_prepare(request, timeout, runner_js, expect_build) -> dict:
    budget = check_budget(timeout)
    t0 = time.monotonic()
    nonce = "ego-fast-" + uuid.uuid4().hex
    req = dict(request, allowed_hosts=ALLOWED_HOSTS, nonce=nonce)
    body = runner_js if runner_js is not None else RUNNER_JS
    sent_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    script = ("console.log('EGO_BEGIN=%s');\n" % nonce
              + "globalThis.__EGO_REQ=" + json.dumps(req, ensure_ascii=False) + ";\n" + body)
    stages = []
    clock = {"t": time.monotonic()}

    def _mark(name):
        """阶段性耗时：每次记录「距上一次标记」的时长（mutable holder，避免闭包丢更新）。"""
        now = time.monotonic()
        stages.append({"stage": name, "ms": _fast_ms(clock["t"])})
        clock["t"] = now
        return now

    gdir = _fast_resolve_dir(timeout)
    _mark("resolve_dir")
    names = ["%s.js" % nonce, "%s.out" % nonce, "%s.started" % nonce,
             "%s.ctl" % nonce]
    ctx = {"budget": budget, "t0": t0, "nonce": nonce, "req": req, "body": body,
           "sent_sha": sent_sha, "script": script, "stages": stages,
           "gdir": gdir, "names": names, "timeout": timeout,
           "expect_build": expect_build, "mark": _mark, "attempts": []}
    try:
        _fast_ensure_dir(gdir, timeout)
        _mark("ensure_dir")
        _fast_ensure_bat(gdir, timeout)
        # 阶段 1：提交前（可安全重试一次）。失败也要回收本次可能的半成品。
        staged = False
        for attempt in (1, 2):
            try:
                if attempt > 1:
                    _fast_state_reset()
                    _fast_ensure_dir(gdir, timeout)
                _fast_ensure_bat(gdir, timeout)
                _fast_push_text(script, names[0], gdir, timeout)
                staged = True
                if attempt == 1:
                    _mark("push_script")
                break
            except EgoLiteGuestError as exc:
                ctx["attempts"].append({"attempt": attempt, "phase": "stage",
                                        "error": _fast_sanitize(exc, 120)})
                if attempt == 2:
                    raise EgoLiteGuestError(
                        "fast path could not stage the batch script (execution never "
                        "started; safe to retry by the caller); nonce=%s attempts=%s"
                        % (nonce, json.dumps(ctx["attempts"]))) from exc
                _progress("retry staging: execution had NOT been submitted")
        if not staged:
            raise EgoLiteGuestError("fast path staging failed; nonce=%s" % nonce)
    except EgoLiteGuestError as exc:
        cl = _fast_reclaim(gdir, names, timeout, nonce)
        raise EgoLiteGuestError("%s | cleanup=%s"
                                % (str(exc), json.dumps(cl, ensure_ascii=False))) from exc
    return ctx


def _fast_execute(ctx) -> dict:
    """提交 -> 回传(+删 out) -> 解析 -> 校验。任何异常都已是「提交后」，绝不重放。"""
    gdir, names, timeout = ctx["gdir"], ctx["names"], ctx["timeout"]
    nonce, req, stages, mark = ctx["nonce"], ctx["req"], ctx["stages"], ctx["mark"]
    js_path = "%s\\%s" % (gdir, names[0])
    out_path = "%s\\%s" % (gdir, names[1])
    mark_path = "%s\\%s" % (gdir, names[2])
    ctl_path = "%s\\%s" % (gdir, names[3])
    cmdline = ('vr runProgramInGuest "$VMX" -interactive '
               '\'C:\\Windows\\System32\\cmd.exe\' /c "%s\\fast.bat" "%s" "%s" "%s" "%s" '
               '>/dev/null 2>&1; echo "RUNRC=$?"\n'
               % (gdir, js_path, out_path, mark_path, ctl_path))
    ctx["attempts"].append({"attempt": 1, "phase": "submit", "launcher": "bat",
                            "cmd_has_request": False})  # 命令行里只有路径
    stage_t = time.monotonic()
    try:
        run = _fast_sh(cmdline, timeout + HOST_PAD_MS / 1000.0)
    except EgoLiteGuestError as exc:
        cl = _fast_reclaim(gdir, names, timeout, nonce, execution_ended=False)
        meta = _fast_diag_meta(gdir, names[1], names, timeout, rc="watchdog",
                               stderr_text=str(exc), extra_err=exc)
        raise EgoLiteGuestError(
            "fast path submit failed/unknown after submission; NOT replayed; "
            "late_write_possible=true; execution_state=unknown; nonce=%s diag=%s cleanup=%s"
            % (nonce, json.dumps(meta, ensure_ascii=False),
               json.dumps(cl, ensure_ascii=False))) from exc
    rc = [l for l in (run.stdout or "").splitlines() if l.startswith("RUNRC=")]
    rc = rc[-1][6:] if rc else "unknown"
    run_ms = _fast_ms(stage_t)
    mark("run")
    if FAST_FRAME:
        raw, pull_err, cl_out = _fast_finish_framed(gdir, names[1], nonce, timeout)
    else:
        raw, pull_err, cl_out = _fast_finish(gdir, names[1], names, nonce, timeout)
    mark("pull+out_delete")
    begin_seen = bool(raw) and ("EGO_BEGIN=" + nonce).encode() in (raw or b"")
    payload = None
    perr = None
    if raw is not None:
        payload, perr = _fast_parse(raw)
    ctx["attempts"][-1].update({"rc": rc, "run_ms": run_ms,
                                "out_bytes": len(raw or b""),
                                "pull": pull_err,
                                "begin_line_seen": begin_seen,
                                "stderr_bytes": len(run.stderr or ""),
                                "stderr_kind": _fast_sanitize(run.stderr, 80)})
    if payload is None:
        _FAST["bat_sha"] = None
        _FAST["dir_ok"] = False
        _fast_state_save()
        meta = _fast_diag_meta(gdir, names[1], names, timeout, rc=rc, raw=raw,
                               begin_seen=begin_seen, stderr_text=run.stderr,
                               extra_err=perr)
        meta["cleanup"] = cl_out
        if rc == "91" and not begin_seen:
            raise EgoLiteGuestError(
                "fast path pre-execution gate failed (marker could not be written; rc=91); "
                "no action was executed; NOT replayed; nonce=%s diag=%s"
                % (nonce, json.dumps(meta, ensure_ascii=False)))
        raise EgoLiteGuestError(
            "fast path produced no parsable result (%s); NOT replayed (submitted); "
            "nonce=%s diag=%s" % (_fast_parse_kind(perr), nonce,
                                  json.dumps(meta, ensure_ascii=False)))
    used = payload.get("used") if isinstance(payload.get("used"), dict) else {}
    value = payload.get("value")
    if isinstance(value, dict):
        got = value.get("nonce")
        if got is not None and got != nonce:
            raise EgoLiteGuestError("nonce mismatch: want %s got %s (陈旧/串批结果)"
                                    % (nonce, got))
        gotb = value.get("build")
        if ctx["expect_build"] and gotb != ctx["expect_build"]:
            raise EgoLiteGuestError(
                "runner build mismatch: want %s got %s (guest 执行的不是本批脚本)"
                % (ctx["expect_build"], gotb))
    wall = (time.monotonic() - ctx["t0"]) * 1000.0
    _progress("op=%s space=%s done hostWall=%.1fs [authoritative] %s transport=cmd-bat"
              % (req.get("op"), req.get("space"), wall / 1000.0,
                 _fmt_timing(payload.get("timing"), wall / 1000.0)))
    if not payload["ok"]:
        head = _fast_sanitize(payload.get("error"))
        meta = _fast_diag_meta(gdir, names[1], names, timeout, rc=rc, raw=raw,
                               begin_seen=begin_seen, stderr_text=run.stderr,
                               extra_err=payload.get("error"))
        meta["cleanup"] = cl_out
        raise EgoLiteGuestError("guest operation failed [%s]; diag=%s"
                                % (head, json.dumps(meta, ensure_ascii=False)))
    # 清理判定只用两件事：①guest 在确认两文件消失后写的控制记录；②目录清单里没有本批残留。
    # 结果正文一律不参与（页面可以打印同样的字符串）。合并顺序：初始值在前，最终 ok 在最后。
    cleanup = {"nonce": nonce, **cl_out}
    cleanup["ok"] = bool(cl_out.get("ctl_ok") and not cl_out.get("leftover")
                         and cl_out.get("ctl_present"))
    cleanup["accepted_by"] = ("ctl+listing" if cleanup["ok"] else "rejected")
    return {"ok": True, "value": value, "timing": payload.get("timing"),
            "used": dict(used, transport="cmd-bat", nonce=nonce,
                         build=ctx["expect_build"], sent_sha=ctx["sent_sha"],
                         stages=stages, script_bytes=len(ctx["script"].encode("utf-8")),
                         attempts=ctx["attempts"], host_wall_ms=round(wall),
                         cleanup=cleanup)}


def fast_cleanup(timeout: float = 25.0) -> dict:
    """删除 guest 侧本传输自建的目录（收尾用），并按**复核结果**报告终态。

    不再用 deleteDirectoryInGuest 的返回码当结论：删完必须重新探测目录是否还在。
    三种终态：DELETED（复核确认不存在）/ STILL_PRESENT（复核仍在）/ UNKNOWN（探测失败）。
    """
    gdir = _fast_resolve_dir(timeout)
    script = (
        'D=%s\n'
        'if vr directoryExistsInGuest "$VMX" "$D" 2>&1 | grep -q "The directory exists"; then\n'
        '  vr deleteDirectoryInGuest "$VMX" "$D" recursive >/dev/null 2>&1; echo "DEL_RC=$?"\n'
        'else echo DIR_ABSENT; fi\n'
        'vr directoryExistsInGuest "$VMX" "$D" 2>&1\n'
        % _fast_q(gdir))
    try:
        r = _fast_sh(script, timeout)
    except EgoLiteGuestError as exc:
        return {"guest_dir": gdir, "result": "UNKNOWN", "verified": False,
                "probe_error": str(exc)[:200], "may_reappear": True}
    out = (r.stdout or "").replace("\r", "")
    if "The directory does not exist" in out:
        state = "DELETED"
    elif "The directory exists" in out:
        state = "STILL_PRESENT"
    elif "DIR_ABSENT" in out:
        state = "DELETED"          # 复核确认不存在（本来就没有）
    else:
        state = "UNKNOWN"          # 探测没给出可判读的答案
    ret = {"guest_dir": gdir, "result": state, "verified": state == "DELETED",
           "dir_absent_after": state == "DELETED",
           "delete_rc": (re.search(r"DEL_RC=(\d+)", out).group(1)
                         if re.search(r"DEL_RC=(\d+)", out) else None),
           "probe_error": None if state != "UNKNOWN" else out.strip()[-200:]}
    if state == "DELETED":
        _FAST.update({"guest_dir": None, "dir_ok": False, "bat_sha": None, "loaded": True})
        _fast_state_save()
    else:
        _fast_state_save()
    return ret


def run_request(request: dict, timeout: float = DEFAULT_OP_TIMEOUT,
                runner_js: str = None, transport: str = None,
                expect_build: str = None) -> dict:
    """一次 VMCI 往返。transport="fast"（默认）走 cmd-bat 快路径，
    "ps" 走原来的 PowerShell 外壳路径（保留作为回退与对照）。

    runner_js: guest 侧执行的 JS（默认 RUNNER_JS）。请求由本函数负责打包，
    调用方不需要（也不应该）把请求拼进命令行或日志。
    """
    transport = transport or os.environ.get("EGO_LITE_TRANSPORT", "fast")
    if transport == "fast":
        return run_request_fast(request, timeout, runner_js, expect_build)
    if not VM.exists():
        raise EgoLiteGuestError("<vm-bridge-skill> vm.sh not found: %s" % VM)
    # Per-call assert of the startup invariant:
    # page_abort < ego_eval < guest_wait < host_bound.
    budget = check_budget(timeout)
    nonce = "ego-site-" + uuid.uuid4().hex
    req = dict(request, allowed_hosts=ALLOWED_HOSTS)
    if request.get("op") in ("evaluate", "screenshot", "goto") and "ensure_url" not in req:
        req["ensure_url"] = ENTRY_URL
    req_b64 = base64.b64encode(
        json.dumps(req, ensure_ascii=False).encode("utf-8")).decode("ascii")
    # The request rides inside the runner source: environment variables set in
    # the PowerShell wrapper are NOT inherited by the ego node runtime here.
    runner_src = (runner_js if runner_js is not None else RUNNER_JS).replace(
        "__REQ_B64__", req_b64)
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
        # a bare subprocess.run(timeout) only kills `bash vm.sh`, leaving vmrun
        # and the guest PowerShell alive as orphans that hold VMCI sessions and
        # slow down every later call (measured: 10 vmrun + 6 vm.sh orphans).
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
                "+%.0fs; watchdog SIGKILLed process group pid=%s pgid=%s — 已 kill "
                "进程组, no vmrun/vm.sh orphan): op=%s space=%s target=%s; the guest "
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
             timeout=DEFAULT_OP_TIMEOUT, transport=None) -> dict:
    """Evaluate JS in the guest page and return the parsed value.

    The guest returns a JS value; JSON round-trips through the file channel, so
    the expression must produce something JSON-serialisable. The JS itself is
    capped at ego's fixed 15000ms — budget["page_abort"] must be inside that.
    """
    req = {"op": "evaluate", "expr": expr,
           "target_id": target_id, "want_url": want_url, "space": space or DEFAULT_SPACE}
    return run_request(req, timeout, transport=transport)["value"]


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="ego-lite over VMCI (<site> guest)")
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
                    help="also report the target's url/readyState/appChrome on stderr")
    ap.add_argument("--timeout", type=float, default=None,
                    help="base bound for one VMCI round trip in seconds "
                         "(default: per op, targets=15 evaluate=30; minimum 14). "
                         "Pads are unchanged from the proven on-disk chain and now "
                         "derive from ONE table (budget_ms): the guest child is "
                         "killed at timeout+2s, the host watchdog SIGKILLs the whole "
                         "process group (vmrun/vm.sh included) at timeout+5s. The "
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
