#!/usr/bin/env python3
"""Batch web actions against the ego-lite guest browser in ONE VMCI round trip.

Why this exists (measured, not inferred):
  * one VMCI round trip (transport + ego-browser process start) costs ~3.5-8s of
    HOST WALL time and is largely independent of what the action does;
  * a guest-side page action (eval/shot) costs 120-540ms of GUEST time;
  * so the fixed cost is the ROUND TRIP, not the action. The only lever that
    matters is "do many actions per round trip", not "make one action faster".

This module reuses ego_lite_vm.run_request() for the entire hard-won transport
(nonce isolation, .NET Process pipe draining, watchdog kill group, result pull)
but swaps in a BATCH runner JS that loops over actions INSIDE the guest, so a
list of N actions pays the VMCI round trip exactly once.

ego_lite_vm.py is owned by another work line and is imported READ-ONLY. The
batch runner is injected by temporarily overriding the module-global RUNNER_JS
inside THIS process only (restored in a finally block); no file on disk changes.

Home: scripts/ego_web.py of this skill. The adapter is imported read-only
from ADAPTER_DIR (EGO_ADAPTER_DIR override, default: this file's own directory),
so copying the whole scripts/ folder anywhere is enough.

Guest-side batch contract:

  REQ   = { op:"batch", space, actions:[...], budget_ms, per_eval_cap_ms,
            batch_allowed_hosts, target_id?, want_url? }
  value = { results:[{index, op, ok, result|error, guest_ms}, ...],
            remaining_skipped:[index,...], shared_page, budget_used_ms,
            budget_ms, n_actions, n_ok }

Supported actions (each independent; one failure never voids the batch):
  goto  {url}              navigate the SHARED page (created by task.newPage() on
                           the first goto; NEVER an existing user tab)
  eval  {expr, target_id?, want_url?}
  shot  {path}             page.screenshot({path}) -> path written in the guest
  tabs                     list task.tabs() metadata (read-only)
  wait  {ms}               guest-side settle sleep

Target protection (hard rule): an explicit target_id/want_url that no longer
resolves returns a NAMED error carrying the available tab list. The batch never
navigates a foreign/user tab to "recover" -- provenance incident already happened once
with the single-op path, so there is no auto-fallback here at all.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

# Import the (read-only) adapter for its transport layer. The archive keeps
# both files in the same scripts/ directory, so the default is THIS file's own
# directory; point EGO_ADAPTER_DIR elsewhere (e.g. an installed runtime copy)
# only when the adapter lives somewhere else.
ADAPTER_DIR = Path(os.environ.get("EGO_ADAPTER_DIR") or Path(__file__).resolve().parent)
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))
import ego_lite_vm as _adapter  # noqa: E402

EgoLiteGuestError = _adapter.EgoLiteGuestError

DEFAULT_BATCH_SPACE = "ego-web"
# Budget kept under ego's measured 15s page.evaluate hard cap, with headroom, so
# the batch returns PARTIAL results instead of losing everything to one timeout.
DEFAULT_BUDGET_MS = 12000
DEFAULT_PER_EVAL_CAP_MS = 12000
# Host bound: VMCI fixed cost + guest budget + margin.
DEFAULT_HOST_TIMEOUT = 45.0

# Extra hosts beyond the adapter's EGO_ALLOWED_HOSTS. Public demo hosts only;
# kept explicit so a typo in a URL fails loudly instead of silently navigating
# something else. Override/extend with EGO_WEB_EXTRA_HOSTS (comma-separated).
BENCH_EXTRA_HOSTS = [h.strip() for h in os.environ.get(
    "EGO_WEB_EXTRA_HOSTS", "example.com,www.example.com").split(",") if h.strip()]

BATCH_RUNNER_JS = r"""
const REQ = JSON.parse(Buffer.from('__REQ_B64__', 'base64').toString('utf8'));
const NAME = REQ.space || 'ego-web';
const ACTIONS = REQ.actions || [];
const BUDGET_MS = REQ.budget_ms || 12000;
const PER_EVAL_CAP = REQ.per_eval_cap_ms || 12000;
const T0 = Date.now();
const elapsed = () => Date.now() - T0;

const allowed = new Set([].concat(REQ.allowed_hosts || [], REQ.batch_allowed_hosts || []));
function checkHost(u) {
  if (!u || !u.startsWith('http')) return;   // file: is this batch's own local page
  const h = new URL(u).hostname;
  if (!allowed.size) return;
  if (!allowed.has(h)) throw new Error('host not allowed: ' + h);
}

// Shared page: created lazily by the first goto, reused by every later action.
// Only ever a page THIS batch created; never a user tab.
let shared = null;

function tabInfo(t) {
  return { label: t.label || null, targetId: t.targetId, url: t.url,
           title: t.title, active: t.active, openedBy: t.openedBy || null };
}

async function resolvePage(task, a) {
  // Exact-target forms first.
  if (a.target_id || REQ.target_id) {
    const id = a.target_id || REQ.target_id;
    const tabs = await task.tabs();
    const hit = tabs.find((t) => t.targetId === id);
    if (!hit) throw new Error('target_not_found: ' + id + '; available=' +
                              JSON.stringify(tabs.map(tabInfo)));
    return { page: hit.page, label: hit.label || null };
  }
  if (a.want_url || REQ.want_url) {
    const w = a.want_url || REQ.want_url;
    const tabs = await task.tabs();
    // v2: want_url must resolve UNIQUELY. `find` silently picked the first match,
    // which on a space with several same-site tabs reads/writes the WRONG page --
    // the same class of accident as a silent substitute. Ambiguity is now an error.
    const hits = tabs.filter((t) => (t.url || '').includes(w));
    if (!hits.length)
      throw new Error('target_url_not_found: ' + w + '; available=' +
                      JSON.stringify(tabs.map(tabInfo)));
    if (hits.length > 1)
      throw new Error('target_url_ambiguous: ' + w + ' matches ' + hits.length +
                      ' tabs; use target_id; matched=' +
                      JSON.stringify(hits.map(tabInfo)) + '; available=' +
                      JSON.stringify(tabs.map(tabInfo)));
    return { page: hits[0].page, label: hits[0].label || null };
  }
  if (shared) return shared;
  return null;
}

(async () => {
  const entries = await listTaskSpaces();
  const mine = entries.filter((s) => s.name === NAME);
  let task;
  if (!mine.length) {
    task = await createTaskSpace(NAME);
  } else {
    const e = mine[0];
    task = e.ownership === 'user' ? await claimTaskSpace(NAME)
         : e.ownership === 'agentDelegatedToUser' ? await takeOverTaskSpace(NAME)
         : await useTaskSpace(NAME);
  }

  const results = [];
  let remaining_skipped = [];
  for (let i = 0; i < ACTIONS.length; i++) {
    const a = ACTIONS[i];
    if (elapsed() >= BUDGET_MS) {
      remaining_skipped = [];
      for (let j = i; j < ACTIONS.length; j++) remaining_skipped.push(j);
      break;
    }
    const tA = Date.now();
    const rec = { index: i, op: a.op };
    try {
      if (a.op === 'goto') {
        checkHost(a.url);
        if (!shared) {
          // Reuse a page THIS agent created inside our own space before opening a
          // new one: repeated goto batches otherwise accumulate tabs (observed
          // p1/p2/p3 churn). openedBy === 'unknown' marks a USER page and is
          // never a navigation candidate.
          const tabs0 = await task.tabs();
          const own = tabs0.find((t) => t.openedBy && t.openedBy !== 'unknown' &&
                                        /^https?:|^file:/.test(t.url || ''));
          if (own) {
            shared = { page: own.page, label: own.label || null, reused: true };
          } else {
            const p = await task.newPage();
            const tabs = await task.tabs();
            const hit = tabs.find((t) => t.page === p);
            shared = { page: p, label: hit ? (hit.label || null) : null };
          }
        }
        await shared.page.goto(a.url);
        rec.result = { url: await shared.page.url(), title: await shared.page.title(),
                       label: shared.label, reused: !!shared.reused };
      } else if (a.op === 'eval') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no goto performed yet and no target_id/want_url given');
        // ego lite's evaluate has NO timeout option: its second parameter is the
        // argument handed to the page (a string expression takes none), and the
        // 15s cap is fixed inside ego. Budget is therefore enforced BEFORE the
        // action starts; an over-running action fails as its own per-action error.
        rec.result = await pg.page.evaluate(a.expr);
      } else if (a.op === 'shot') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to screenshot');
        rec.result = await pg.page.screenshot({ path: a.path });
      } else if (a.op === 'fill') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to fill');
        await pg.page.fill(a.selector, a.text);
        rec.result = { filled: a.selector, len: (a.text || '').length };
      } else if (a.op === 'click') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to click');
        await pg.page.click(a.selector);
        rec.result = { clicked: a.selector };
      } else if (a.op === 'waitfor') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to wait on');
        // a.fn is a JS function SOURCE evaluated in the runner (node), then handed
        // to ego, which runs it in the page. waitForFunction returns true only.
        const fn = eval('(' + a.fn + ')');
        const t = Date.now();
        await pg.page.waitForFunction(fn, undefined,
                                      { timeout: a.timeout_ms || 5000 });
        rec.result = { condition: 'met', guest_wait_ms: Date.now() - t };
      } else if (a.op === 'newpage') {
        // Extra page for parallel/multi-tab work. Used by the v2 ambiguity test to
        // create two same-URL tabs on purpose. Never touches user pages.
        const p = await task.newPage();
        if (a.url) { checkHost(a.url); await p.goto(a.url); }
        const tabs = await task.tabs();
        const hit = tabs.find((t) => t.page === p);
        rec.result = { label: hit ? (hit.label || null) : null,
                       url: await p.url(), title: await p.title() };
      } else if (a.op === 'closepage') {
        // Close a resolved page (cleanup of pages this bench created; user pages
        // are never selected because want_url/target_id must resolve explicitly).
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: nothing to close');
        await pg.page.close();
        if (shared && pg.page === shared.page) shared = null;
        rec.result = { closed: pg.label || a.target_id || a.want_url };
      } else if (a.op === 'tabs') {
        rec.result = (await task.tabs()).map(tabInfo);
      } else if (a.op === 'wait') {
        await new Promise((r) => setTimeout(r, a.ms || 0));
        rec.result = { waited_ms: a.ms || 0 };
      } else {
        throw new Error('unknown op: ' + a.op);
      }
      rec.ok = true;
    } catch (e) {
      rec.ok = false;
      rec.error = String((e && e.message) || e);
    }
    rec.guest_ms = Date.now() - tA;
    results.push(rec);
  }

  let shared_page = null;
  if (shared) {
    try {
      shared_page = { label: shared.label, url: await shared.page.url(),
                      title: await shared.page.title() };
    } catch (e) { shared_page = { label: shared.label, error: String(e) }; }
  }
  const total = Date.now() - T0;
  console.log('EGO_RESULT=' + JSON.stringify({
    ok: true,
    value: { results, remaining_skipped, shared_page,
             budget_used_ms: total, budget_ms: BUDGET_MS,
             n_actions: ACTIONS.length,
             n_ok: results.filter((r) => r.ok).length },
    timing: { total_ms: total },
    used: { space: NAME, target_id: shared ? (shared.label || 'newPage') : null }
  }));
})().catch((e) => {
  console.log('EGO_RESULT=' + JSON.stringify({
    ok: false, error: String((e && e.message) || e),
    timing: { total_ms: Date.now() - T0 }, used: { space: NAME }
  }));
});
"""


def _now_ms() -> int:
    return int(round(time.time() * 1000))


def run_batch(actions, space=DEFAULT_BATCH_SPACE, budget_ms=DEFAULT_BUDGET_MS,
              per_eval_cap_ms=DEFAULT_PER_EVAL_CAP_MS, extra_hosts=None,
              target_id=None, want_url=None, host_timeout=DEFAULT_HOST_TIMEOUT):
    """Run a list of actions in ONE VMCI round trip. Returns the batch value dict.

    EgoLiteGuestError is raised only when the round trip itself (or the task-space
    claim) fails. Individual action failures stay inside results[], never voiding
    the batch.
    """
    if not actions:
        return {"results": [], "remaining_skipped": [], "shared_page": None,
                "budget_used_ms": 0, "budget_ms": budget_ms, "n_actions": 0,
                "n_ok": 0, "_host": {"wall_ms": 0, "guest_total_ms": 0,
                                     "clock_skew_suspect": False}}

    request = {
        "op": "batch",
        "space": space,
        "actions": actions,
        "budget_ms": int(budget_ms),
        "per_eval_cap_ms": int(per_eval_cap_ms),
        "batch_allowed_hosts": list(BENCH_EXTRA_HOSTS) + list(extra_hosts or []),
    }
    if target_id:
        request["target_id"] = target_id
    if want_url:
        request["want_url"] = want_url

    orig = _adapter.RUNNER_JS
    _adapter.RUNNER_JS = BATCH_RUNNER_JS
    t_wall0 = _now_ms()
    try:
        resp = _adapter.run_request(request, host_timeout)
    finally:
        _adapter.RUNNER_JS = orig
    wall_ms = _now_ms() - t_wall0

    value = resp.get("value") if isinstance(resp, dict) else None
    if not isinstance(value, dict):
        raise EgoLiteGuestError("batch returned no value envelope: %r" % (resp,))

    guest_total = value.get("budget_used_ms") or 0
    value["_host"] = {
        "wall_ms": wall_ms,
        "guest_total_ms": guest_total,
        "clock_skew_suspect": bool(guest_total > wall_ms),
    }
    if guest_total > wall_ms:
        print("[ego-web] WARN guest clock skew: guest_total=%sms > host_wall=%sms "
              "(guest Date.now() jumps after VM suspend; host wall is authoritative)"
              % (guest_total, wall_ms), file=sys.stderr, flush=True)
    print("[ego-web] batch n=%d ok=%d skipped=%d guest_total=%sms host_wall=%sms"
          % (value.get("n_actions", 0), value.get("n_ok", 0),
             len(value.get("remaining_skipped", [])), guest_total, wall_ms),
          file=sys.stderr, flush=True)
    return value


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(
        description="batch ego-lite web actions over one VMCI round trip")
    sub = ap.add_subparsers(dest="cmd", required=True)

    bp = sub.add_parser("batch", help="run a list of actions in one round trip")
    bp.add_argument("--actions-file", required=True,
                    help="JSON file: [{op, url|expr|path|target_id|want_url|ms}, ...]")
    bp.add_argument("--space", default=DEFAULT_BATCH_SPACE)
    bp.add_argument("--budget-ms", type=int, default=DEFAULT_BUDGET_MS)
    bp.add_argument("--per-eval-cap-ms", type=int, default=DEFAULT_PER_EVAL_CAP_MS)
    bp.add_argument("--host-timeout", type=float, default=DEFAULT_HOST_TIMEOUT)
    bp.add_argument("--target-id")
    bp.add_argument("--want-url")
    bp.add_argument("--indent", type=int, default=1)

    tp = sub.add_parser("targets", help="list tabs in a space (one cheap round trip)")
    tp.add_argument("--space", default=DEFAULT_BATCH_SPACE)

    a = ap.parse_args(argv)

    if a.cmd == "targets":
        print(json.dumps(run_batch([{"op": "tabs"}], space=a.space,
                                   host_timeout=25.0), ensure_ascii=False, indent=1))
        return 0

    actions = json.loads(Path(a.actions_file).read_text(encoding="utf-8"))
    print(json.dumps(run_batch(actions, space=a.space, budget_ms=a.budget_ms,
                               per_eval_cap_ms=a.per_eval_cap_ms,
                               host_timeout=a.host_timeout,
                               target_id=a.target_id, want_url=a.want_url),
                     ensure_ascii=False, indent=a.indent))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
