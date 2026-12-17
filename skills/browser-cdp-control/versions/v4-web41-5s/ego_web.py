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

Intended final home: ~/.agents/skills/general/browser-cdp-control/scripts/ego_web.py
(that skill is curator-locked, so it lives here until the owner unlocks it.)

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
navigates a foreign/user tab to "recover" -- provenance事故 already happened once
with the single-op path, so there is no auto-fallback here at all.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

# Import the adapter for its transport layer. 合入后两者同在 scripts/ 下，
# 因此优先用同目录的 ego_lite_vm.py（自洽、可整目录搬走）；否则回落到已安装路径。
_HERE = Path(__file__).resolve().parent
ADAPTER_DIR = Path(os.environ.get(
    "EGO_ADAPTER_DIR",
    _HERE if (_HERE / "ego_lite_vm.py").exists()
    else Path.home() / ".agents/skills/general/browser-cdp-control/scripts"))
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))
import ego_lite_vm as _adapter  # noqa: E402

EgoLiteGuestError = _adapter.EgoLiteGuestError

DEFAULT_BATCH_SPACE = "ego-web-bench"
# Budget kept under ego's measured 15s page.evaluate hard cap, with headroom, so
# the batch returns PARTIAL results instead of losing everything to one timeout.
DEFAULT_BUDGET_MS = 12000
DEFAULT_PER_EVAL_CAP_MS = 12000
# Host bound: VMCI fixed cost + guest budget + margin.
DEFAULT_HOST_TIMEOUT = 45.0

# Public hosts the benchmark is allowed to navigate. Kept explicit so a typo in a
# URL fails loudly instead of silently navigating something else.
BENCH_EXTRA_HOSTS = ["example.com", "www.example.com", "www.bing.com", "bing.com"]

BATCH_RUNNER_JS = r"""/* ego_web batch runner（候选 v2）
 *
 * REQ 由传输层提供：fast 传输在前缀里写 globalThis.__EGO_REQ；
 * 旧 PowerShell 传输把整份 base64 内联替换 __REQ_B64__。两者共用这一份源码。
 *
 * 与运行版逐条一致的地方：动作语义、单动作失败不影响整批、软预算、目标保护
 * （want_url 必须唯一命中 / target_* 带可用标签 / 无兜底导航）、goto 只碰本批自建页。
 * 本版减少的只是重复往返与重复传输：
 *   - 批内标签表缓存（遇到 newpage/closepage/未命中即失效重列）
 *   - goto 用一次页面求值拿 href/title/readyState（原版 url()+title() 两次往返）
 * 新增的执行期保障：
 *   - BUILD：本 runner 的构建标识（宿主按「去掉占位符后的源码」算出并比对，
 *     陈旧/外来脚本因此不会被当成本批结果）
 *   - 批级 deadline：动作到点未返回就标记该动作失败、剩余动作标 skipped、
 *     打印结果后退出（ego 进程不在宿主放弃后长期驻留）
 */
const REQ = globalThis.__EGO_REQ ||
  JSON.parse(Buffer.from('__REQ_B64__', 'base64').toString('utf8'));
const NAME = REQ.space || 'ego-web-bench';
const ACTIONS = REQ.actions || [];
const BUDGET_MS = REQ.budget_ms || 12000;
const BUILD = '__BUILD_ID__';
const MONO = (typeof performance !== 'undefined' && performance.now)
  ? function () { return performance.now(); } : function () { return Date.now(); };
const T0 = MONO();
const elapsed = () => MONO() - T0;
// 动作上限：ego 的页面 JS 硬顶 15s，这里留一点余量，到点由 runner 自己收口。
const ACTION_CAP_MS = REQ.action_cap_ms || 15000;
const HARD_DEADLINE = T0 + BUDGET_MS + ACTION_CAP_MS;

const allowed = new Set([].concat(REQ.allowed_hosts || [], REQ.batch_allowed_hosts || []));
function checkHost(u) {
  if (!u || !u.startsWith('http')) return;   // file: 是本批自己的本地页
  const h = new URL(u).hostname;
  if (!allowed.size) return;
  if (!allowed.has(h)) throw new Error('host not allowed: ' + h);
}

let shared = null;
let tabsCache = null;
let deadlineHit = false;
async function tabs(task, force) {
  if (!tabsCache || force) tabsCache = await task.tabs();
  return tabsCache;
}
function invalidate() { tabsCache = null; }

function withDeadline(p, label) {
  const left = Math.max(1000, HARD_DEADLINE - MONO());
  let h = null;
  const t = new Promise((_, rej) => {
    h = setTimeout(() => { deadlineHit = true; rej(new Error('batch_deadline: ' + label)); },
                   left);
  });
  // 关键：竞速结束后必须清掉定时器，否则未清理的 timer 会把 ego 的 node 事件循环
  // 拖住 —— 实测漏掉这一步会让 cmd 在 ego 干完活后再等 24s 才返回。
  return Promise.race([p, t]).finally(() => { if (h) clearTimeout(h); });
}

function tabInfo(t) {
  return { label: t.label || null, targetId: t.targetId, url: t.url,
           title: t.title, active: t.active, openedBy: t.openedBy || null };
}

async function resolvePage(task, a) {
  if (a.target_id || REQ.target_id) {
    const id = a.target_id || REQ.target_id;
    let hit = (await tabs(task)).find((t) => t.targetId === id);
    if (!hit) { invalidate(); hit = (await tabs(task, true)).find((t) => t.targetId === id); }
    if (!hit) throw new Error('target_not_found: ' + id + '; available=' +
                              JSON.stringify((await tabs(task, true)).map(tabInfo)));
    return { page: hit.page, label: hit.label || null };
  }
  if (a.want_url || REQ.want_url) {
    const w = a.want_url || REQ.want_url;
    const pick = (ts) => ts.filter((t) => (t.url || '').includes(w));
    let hits = pick(await tabs(task));
    if (!hits.length) { invalidate(); hits = pick(await tabs(task, true)); }
    if (!hits.length)
      throw new Error('target_url_not_found: ' + w + '; available=' +
                      JSON.stringify((await tabs(task, true)).map(tabInfo)));
    if (hits.length > 1)
      throw new Error('target_url_ambiguous: ' + w + ' matches ' + hits.length +
                      ' tabs; use target_id; matched=' +
                      JSON.stringify(hits.map(tabInfo)) + '; available=' +
                      JSON.stringify((await tabs(task, true)).map(tabInfo)));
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
    const tA = MONO();
    const rec = { index: i, op: a.op };
    try {
      if (a.op === 'goto') {
        checkHost(a.url);
        if (!shared) {
          const tabs0 = await tabs(task, true);
          const own = tabs0.find((t) => t.openedBy && t.openedBy !== 'unknown' &&
                                        /^https?:|^file:/.test(t.url || ''));
          if (own) {
            shared = { page: own.page, label: own.label || null, reused: true };
          } else {
            const p = await task.newPage();
            const tabs1 = await task.tabs();
            const hit = tabs1.find((t) => t.page === p);
            shared = { page: p, label: hit ? (hit.label || null) : null };
          }
          invalidate();
        }
        await withDeadline(shared.page.goto(a.url), 'goto');
        const snap = await withDeadline(shared.page.evaluate(() => ({
          href: location.href, title: document.title, ready: document.readyState })), 'snapshot');
        rec.result = { url: snap.href, title: snap.title, ready: snap.ready,
                       label: shared.label, reused: !!shared.reused };
      } else if (a.op === 'eval') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no goto performed yet and no target_id/want_url given');
        rec.result = await withDeadline(pg.page.evaluate(a.expr), 'eval');
      } else if (a.op === 'shot') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to screenshot');
        rec.result = await withDeadline(pg.page.screenshot({ path: a.path }), 'shot');
      } else if (a.op === 'fill') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to fill');
        await withDeadline(pg.page.fill(a.selector, a.text), 'fill');
        rec.result = { filled: a.selector, len: (a.text || '').length };
      } else if (a.op === 'click') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to click');
        await withDeadline(pg.page.click(a.selector), 'click');
        rec.result = { clicked: a.selector };
      } else if (a.op === 'waitfor') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: no page to wait on');
        const fn = eval('(' + a.fn + ')');
        const t = MONO();
        await withDeadline(pg.page.waitForFunction(fn, undefined,
                                                   { timeout: a.timeout_ms || 5000 }), 'waitfor');
        rec.result = { condition: 'met', guest_wait_ms: Math.round(MONO() - t) };
      } else if (a.op === 'newpage') {
        const p = await task.newPage();
        invalidate();
        if (a.url) { checkHost(a.url); await p.goto(a.url); }
        const tabs2 = await task.tabs();
        const hit = tabs2.find((t) => t.page === p);
        rec.result = { label: hit ? (hit.label || null) : null,
                       url: await p.url(), title: await p.title() };
      } else if (a.op === 'closepage') {
        const pg = await resolvePage(task, a);
        if (!pg) throw new Error('no_page: nothing to close');
        await withDeadline(pg.page.close(), 'closepage');
        invalidate();
        if (shared && pg.page === shared.page) shared = null;
        rec.result = { closed: pg.label || a.target_id || a.want_url };
      } else if (a.op === 'tabs') {
        rec.result = (await tabs(task, true)).map(tabInfo);
      } else if (a.op === 'wait') {
        await withDeadline(new Promise((r) => setTimeout(r, a.ms || 0)), 'wait');
        rec.result = { waited_ms: a.ms || 0 };
      } else {
        throw new Error('unknown op: ' + a.op);
      }
      rec.ok = true;
    } catch (e) {
      rec.ok = false;
      rec.error = String((e && e.message) || e);
      if (deadlineHit) {
        for (let j = i + 1; j < ACTIONS.length; j++) remaining_skipped.push(j);
        rec.guest_ms = Math.round(MONO() - tA);
        results.push(rec);
        break;
      }
    }
    rec.guest_ms = Math.round(MONO() - tA);
    results.push(rec);
  }

  let shared_page = null;
  if (shared) {
    try {
      const snap = await shared.page.evaluate(() => ({
        href: location.href, title: document.title }));
      shared_page = { label: shared.label, url: snap.href, title: snap.title };
    } catch (e) { shared_page = { label: shared.label, error: String(e) }; }
  }
  const total = Math.round(MONO() - T0);
  console.log('EGO_RESULT=' + JSON.stringify({
    ok: true,
    value: { results, remaining_skipped, shared_page,
             budget_used_ms: total, budget_ms: BUDGET_MS,
             n_actions: ACTIONS.length,
             n_ok: results.filter((r) => r.ok).length,
             build: BUILD, nonce: REQ.nonce, deadline_hit: deadlineHit },
    timing: { clock: 'monotonic', total_ms: total },
    used: { space: NAME, target_id: shared ? (shared.label || 'newPage') : null }
  }));
  // 只在中止（deadline）时主动退出：正常结束由 ego CLI 自己收尾。
  // stdout 在 fast 路径是文件（同步），200ms 足够写完；legacy 管道路径也留了余量。
  if (deadlineHit) setTimeout(function () { process.exit(0); }, 200).unref();
})().catch((e) => {
  console.log('EGO_RESULT=' + JSON.stringify({
    ok: false, error: String((e && e.message) || e), build: BUILD, nonce: REQ.nonce,
    timing: { clock: 'monotonic', total_ms: Math.round(MONO() - T0) },
    used: { space: NAME } }));
});
"""

# 本 runner 的构建标识：按「去掉 __BUILD_ID__ 占位符后的源码」算，注入回字面量。
# guest 回传的 build 必须等于它，才能证明执行的是这一份源码（陈旧缓存会被拒）。
BATCH_BUILD_ID = hashlib.sha256(
    BATCH_RUNNER_JS.replace("__BUILD_ID__", "").encode("utf-8")).hexdigest()[:16]
BATCH_RUNNER_SRC = BATCH_RUNNER_JS.replace("__BUILD_ID__", BATCH_BUILD_ID)


def _now_ms() -> int:
    return int(round(time.time() * 1000))


def run_batch(actions, space=DEFAULT_BATCH_SPACE, budget_ms=DEFAULT_BUDGET_MS,
              per_eval_cap_ms=DEFAULT_PER_EVAL_CAP_MS, extra_hosts=None,
              target_id=None, want_url=None, host_timeout=DEFAULT_HOST_TIMEOUT,
              transport=None):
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
        "action_cap_ms": int(per_eval_cap_ms),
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

    t_wall0 = _now_ms()
    # 请求内容只交给适配层打包（fast 路径走 guest 文件，旧路径走 base64 内联）；
    # 这里不拼命令行、也不打印请求，避免敏感参数出现在进程命令行或日志里。
    resp = _adapter.run_request(request, host_timeout,
                                runner_js=BATCH_RUNNER_SRC,
                                transport=transport,
                                expect_build=BATCH_BUILD_ID)
    wall_ms = _now_ms() - t_wall0

    value = resp.get("value") if isinstance(resp, dict) else None
    if not isinstance(value, dict):
        raise EgoLiteGuestError("batch returned no value envelope: %r" % (resp,))

    guest_total = value.get("budget_used_ms") or 0
    value["_host"] = {
        "wall_ms": wall_ms,
        "guest_total_ms": guest_total,
        "clock_skew_suspect": bool(guest_total > wall_ms),
        "transport": (resp.get("used") or {}).get("transport"),
        "build": (resp.get("used") or {}).get("build"),
        "attempts": (resp.get("used") or {}).get("attempts"),
        "stages": (resp.get("used") or {}).get("stages"),
        "script_bytes": (resp.get("used") or {}).get("script_bytes"),
        # B1/B3：本次调用的回收报告必须能被调用方看到（失败也要看得见）
        "cleanup": (resp.get("used") or {}).get("cleanup"),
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
    bp.add_argument("--transport", choices=["fast", "ps"], default=None,
                    help="fast（默认）= cmd-bat 快路径；ps = 原 PowerShell 外壳路径")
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
                               target_id=a.target_id, want_url=a.want_url,
                               transport=a.transport),
                     ensure_ascii=False, indent=a.indent))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
