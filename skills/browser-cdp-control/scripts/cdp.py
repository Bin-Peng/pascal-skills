#!/usr/bin/env python3
"""Browser CDP control: transport-agnostic connection + page evaluation.

Five transports, one primitive set:

  browser-use    : local Browser Use CLI/daemon driving an existing Chrome
  browser-use-vm : Browser Use inside a Windows guest, driven over VMCI
  http : Chrome/Chromium/Brave/Edge started with --remote-debugging-port
  vm   : a guest browser reached through a bridge driver module that exposes
         call(method, params, label, target_id) -> {"ok", "result", "error"}
  ego-lite-vm : ego lite inside a Windows guest, driven over VMCI
         (scripts/ego_lite_vm.py); no host->guest network needed

Every page-level task (log platforms, dashboards, admin consoles, any web UI)
module; page-specific selectors belong in the task's own skill.

CLI:
  cdp.py targets
  cdp.py info --url-match grafana.example.com
  cdp.py eval --url-match grafana.example.com --js "document.title"
  cdp.py eval --js-file /abs/script.js --target-id <ID>
  cdp.py shot --out /abs/page.png
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.request

DEFAULT_HTTP_CDP = "http://127.0.0.1:9222"

# Profiles to auto-probe for a shared (already running) browser instance.
SHARED_BROWSER_PROFILE_DIRS = [
    os.path.expanduser("~/Library/Application Support/Google/Chrome"),
    os.path.expanduser("~/.config/google-chrome"),
    os.path.expanduser("~/Library/Application Support/Chromium"),
    os.path.expanduser("~/.config/chromium"),
]


def detect_cdp() -> str:
    """Find a Chrome-family CDP endpoint, preferring the user's running browser.

    Order: explicit env override -> DevToolsActivePort of a real (daily) profile
    -> the conventional 9222 debug instance.
    """
    env = os.environ.get("BROWSER_CDP_URL")
    if env:
        return env.rstrip("/")
    for prof in SHARED_BROWSER_PROFILE_DIRS:
        f = os.path.join(prof, "DevToolsActivePort")
        if not os.path.exists(f):
            continue
        try:
            port = open(f, encoding="utf-8").read().splitlines()[0].strip()
        except Exception:
            continue
        if port.isdigit():
            return "http://127.0.0.1:%s" % port
    return DEFAULT_HTTP_CDP
# The bridge driver is environment-specific: set BROWSER_VM_DRIVER or pass
# --driver <path to a module exposing call(method, params, label, target_id)>.
DEFAULT_VM_DRIVER = os.environ.get("BROWSER_VM_DRIVER", "")


class TransportError(RuntimeError):
    pass


# ---------------------------------------------------------------- transports
class HttpTransport:
    """Local browser CDP.

    Two modes, chosen automatically:
      http   : classic --remote-debugging-port instance, /json/* works
      shared : the user's daily browser with remote debugging switched on in
               chrome://inspect/#remote-debugging. There /json/version and
               /json/list return 404 by design, so we must go through the
               browser-level WebSocket path recorded in DevToolsActivePort and
               attach to page targets with Target.attachToTarget(flatten).
    """

    def __init__(self, cdp: str = DEFAULT_HTTP_CDP, timeout: float = 120.0):
        self.cdp = cdp.rstrip("/")
        self.port = int(self.cdp.rsplit(":", 1)[-1].strip("/")) if ":" in self.cdp else 9222
        self.timeout = timeout
        self.mode = None
        self._ws = None
        self._sessions = {}
        self._msg_id = 0

    # -- low level -----------------------------------------------------
    def _http_json(self, path):
        with urllib.request.urlopen(self.cdp + path, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    def _shared_ws_path(self):
        for prof in SHARED_BROWSER_PROFILE_DIRS:
            f = os.path.join(prof, "DevToolsActivePort")
            if not os.path.exists(f):
                continue
            try:
                lines = open(f, encoding="utf-8").read().splitlines()
                port, wpath = int(lines[0].strip()), lines[1].strip()
            except Exception:
                continue
            if port == self.port:
                return "ws://127.0.0.1:%d%s" % (port, wpath)
        return None

    def _ensure_ws(self):
        if self._ws is not None:
            return
        try:
            import websocket
        except ImportError as exc:
            raise TransportError(
                "websocket-client missing: python3 -m pip install websocket-client"
            ) from exc
        ws_path = self._shared_ws_path()
        if not ws_path:
            raise TransportError(
                "no CDP on %s. The correct default is to SHARE the browser the user "
                "already has open: ask them to switch on "
                "chrome://inspect/#remote-debugging (it resets on every Chrome "
                "restart). Only use --isolated when a throwaway profile is truly "
                "wanted." % self.cdp)
        self._ws = websocket.create_connection(ws_path, timeout=self.timeout,
                                               suppress_origin=True)
        self.mode = "shared"

    def _send(self, method, params=None, session_id=None):
        self._ensure_ws()
        self._msg_id += 1
        mid = self._msg_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._ws.send(json.dumps(msg))
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            got = json.loads(self._ws.recv())
            if got.get("id") != mid:
                continue
            if "error" in got:
                raise TransportError("%s: %s" % (method, got["error"]))
            return got.get("result", {})
        raise TransportError("%s timed out after %ss" % (method, self.timeout))

    def _session_for(self, target_id):
        if target_id in self._sessions:
            return self._sessions[target_id]
        res = self._send("Target.attachToTarget",
                         {"targetId": target_id, "flatten": True})
        sid = res.get("sessionId")
        if not sid:
            raise TransportError("attach failed for %s" % target_id)
        self._sessions[target_id] = sid
        return sid

    # -- public --------------------------------------------------------
    def targets(self):
        try:
            raw = self._http_json("/json/list")
        except Exception:
            raw = None
            self._ensure_ws()
            infos = self._send("Target.getTargets").get("targetInfos") or []
            return [{"targetId": i.get("targetId"), "url": i.get("url"),
                     "title": i.get("title"), "type": i.get("type")}
                    for i in infos if i.get("type") == "page"]
        else:
            self.mode = "http"
        return [{"targetId": t.get("id"), "url": t.get("url"),
                 "title": t.get("title")} for t in raw if t.get("type") == "page"]

    def _pick(self, target_id=None, want_url=None):
        tabs = self.targets()
        if target_id:
            for t in tabs:
                if t["targetId"] == target_id:
                    return t
            raise TransportError("target %s not found" % target_id)
        if want_url:
            for t in tabs:
                if want_url in (t["url"] or ""):
                    return t
            raise TransportError("no tab whose url contains %r" % want_url)
        if not tabs:
            raise TransportError("no page targets")
        return tabs[0]

    def evaluate(self, expression: str, target_id=None, want_url=None,
                 await_promise: bool = True):
        t = self._pick(target_id, want_url)
        params = {"expression": expression, "returnByValue": True,
                  "awaitPromise": await_promise}
        res = self._send("Runtime.evaluate", params, self._session_for(t["targetId"]))
        if res.get("exceptionDetails"):
            raise TransportError(
                json.dumps(res["exceptionDetails"], ensure_ascii=False)[:1000])
        return (res.get("result") or {}).get("value")

    def screenshot(self, out_path: str, target_id=None, want_url=None,
                   full_page: bool = False):
        t = self._pick(target_id, want_url)
        params = {"format": "png"}
        if full_page:
            params["captureBeyondViewport"] = True
        res = self._send("Page.captureScreenshot", params,
                         self._session_for(t["targetId"]))
        data = res.get("data") or ""
        if not data:
            raise TransportError("empty screenshot payload")
        with open(out_path, "wb") as fh:
            fh.write(base64.b64decode(data))
        return out_path

    def create_target(self, url: str):
        try:
            info = open_tab(self.cdp, url)
            return {"id": info.get("id"), "url": info.get("url"), "mode": "http"}
        except Exception:
            self._ensure_ws()
            res = self._send("Target.createTarget", {"url": url})
            return {"id": res.get("targetId"), "url": url, "mode": "shared"}

    def close(self):
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None


class VmTransport:
    """Delegates to a bridge driver module supplied by the target environment."""

    def __init__(self, driver: str | None = None, timeout: float = 120.0):
        self.driver = driver or os.environ.get("BROWSER_VM_DRIVER") or DEFAULT_VM_DRIVER
        self.timeout = timeout
        if not os.path.exists(self.driver):
            raise TransportError("VM bridge driver not found: %s" % self.driver)
        import importlib.util
        sys.path.insert(0, os.path.dirname(self.driver))
        spec = importlib.util.spec_from_file_location("browser_vm_driver", self.driver)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        self._driver = mod

    def targets(self):
        r = self._driver.call("Target.getTargets", {}, "targets")
        if not r.get("ok"):
            raise TransportError(str(r.get("error"))[:400])
        infos = (r.get("result") or {}).get("targetInfos") or []
        return [{"targetId": i.get("targetId"), "url": i.get("url"),
                 "title": i.get("title")}
                for i in infos if i.get("type", "page") == "page"]

    def _tid(self, target_id=None, want_url=None):
        if target_id:
            return target_id
        tabs = self.targets()
        if want_url:
            for t in tabs:
                if want_url in (t["url"] or ""):
                    return t["targetId"]
            raise TransportError("no tab whose url contains %r" % want_url)
        if not tabs:
            raise TransportError("no page targets in guest browser")
        return tabs[0]["targetId"]

    def evaluate(self, expression: str, target_id=None, want_url=None,
                 await_promise: bool = True):
        tid = self._tid(target_id, want_url)
        r = self._driver.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        }, "evaluate", target_id=tid)
        if not r.get("ok"):
            raise TransportError(str(r.get("error"))[:1000])
        result = r.get("result") or {}
        if result.get("exceptionDetails"):
            raise TransportError(
                json.dumps(result["exceptionDetails"], ensure_ascii=False)[:1000])
        return (result.get("result") or {}).get("value")

    def screenshot(self, out_path: str, target_id=None, want_url=None,
                   full_page: bool = False):
        tid = self._tid(target_id, want_url)
        params = {"format": "png"}
        if full_page:
            params["captureBeyondViewport"] = True
        r = self._driver.call("Page.captureScreenshot", params, "shot", target_id=tid)
        if not r.get("ok"):
            raise TransportError(str(r.get("error"))[:600])
        data = ((r.get("result") or {}).get("data")) or ""
        if not data:
            raise TransportError("empty screenshot payload")
        with open(out_path, "wb") as fh:
            fh.write(base64.b64decode(data))
        return out_path


class EgoLiteVmTransport:
    """ego lite in a Windows guest browser, driven over VMCI.

    One round trip costs ~6-7s (transport + guest process start), so every call
    carries a hard host bound. `space` is the *ego task space* name (not the
    app workspace name): it decides which guest page/browser context answers.
    """

    def __init__(self, ego_module, timeout: float = 30.0, space: str | None = None):
        self._ego = ego_module
        self.timeout = timeout
        self.space = space or getattr(ego_module, "DEFAULT_SPACE", None)
        self.allow_substitute = False

    def _req(self, req: dict) -> dict:
        if self.space:
            req["space"] = self.space
        if self.allow_substitute:
            req["allow_substitute"] = True
        return req

    def targets(self):
        return self._ego.run_request(self._req({"op": "targets"}),
                                     min(self.timeout, 20.0))["value"]

    def evaluate(self, expression: str, target_id=None, want_url=None,
                 await_promise: bool = True):
        if not await_promise:
            # The guest path is synchronous by construction; the flag only
            # exists to satisfy callers written for the CDP transports.
            pass
        req = self._req({"op": "evaluate", "expr": expression,
                         "target_id": target_id, "want_url": want_url})
        req = {k: v for k, v in req.items() if v is not None}
        return self._ego.run_request(req, self.timeout)["value"]

    def screenshot(self, out_path: str, target_id=None, want_url=None,
                   full_page: bool = False):
        req = self._req({"op": "screenshot", "path": out_path,
                         "target_id": target_id, "want_url": want_url})
        req = {k: v for k, v in req.items() if v is not None}
        return self._ego.run_request(req, self.timeout)["value"]


def make_transport(kind: str = "http", cdp_url: str | None = None,
                   driver: str | None = None, timeout: float = 120.0):
    """Return a transport.

    For the local browser we default to the persistent bridge: Chrome's shared
    debugging mode asks the user to Allow on every NEW connection, so a daemon
    that keeps one connection alive avoids a prompt per command.
    """
    if kind in ("browser-use", "browser-use-vm"):
        import importlib.util
        adapter_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "browser_use_transport.py")
        spec = importlib.util.spec_from_file_location("browser_use_transport", adapter_path)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        runner = None
        if kind == "browser-use-vm":
            guest_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "browser_use_vm.py")
            guest_spec = importlib.util.spec_from_file_location("browser_use_vm", guest_path)
            guest = importlib.util.module_from_spec(guest_spec)
            guest_spec.loader.exec_module(guest)
            runner = guest.run_request
        class CheckedTransport(adapter.BrowserUseTransport):
            def bind_target(self, target_id=None, want_url=None):
                try:
                    return super().bind_target(target_id, want_url)
                except adapter.BrowserUseTransportError as exc:
                    raise TransportError(str(exc)) from exc

            def close_target(self, target_id):
                try:
                    return super().close_target(target_id)
                except adapter.BrowserUseTransportError as exc:
                    raise TransportError(str(exc)) from exc

            def _request(self, operation, **payload):
                try:
                    return super()._request(operation, **payload)
                except adapter.BrowserUseTransportError as exc:
                    raise TransportError(str(exc)) from exc
        try:
            return CheckedTransport(timeout=timeout, runner=runner)
        except adapter.BrowserUseTransportError as exc:
            raise TransportError(str(exc)) from exc
    if kind == "vm":
        return VmTransport(driver, timeout)
    if kind in ("ego-lite-vm", "ego-vm"):
        import importlib.util
        ego_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "ego_lite_vm.py")
        ego_spec = importlib.util.spec_from_file_location("ego_lite_vm", ego_path)
        ego = importlib.util.module_from_spec(ego_spec)
        ego_spec.loader.exec_module(ego)  # type: ignore[union-attr]
        return EgoLiteVmTransport(ego, timeout)
    url = cdp_url or detect_cdp()
    if os.environ.get("BROWSER_CDP_BRIDGE", "1") != "0":
        import importlib.util
        bridge_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "cdp_bridge.py")
        try:
            spec = importlib.util.spec_from_file_location("browser_cdp_bridge", bridge_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            return mod.BridgeTransport(cdp_url=url, timeout=max(timeout, 300.0))
        except TransportError:
            raise
        except Exception:
            pass  # fall back to a direct connection
    return HttpTransport(url, timeout)


# ------------------------------------------------------------- page helpers
PAGE_INFO_JS = r"""
(() => {
  const q = (s) => document.querySelector(s);
  return JSON.stringify({
    url: location.href,
    title: document.title,
    visibility: document.visibilityState,
    readyState: document.readyState,
    bodyText: (document.body && document.body.innerText || '').slice(0, 600)
  });
})()
"""


def page_info(tp, target_id=None, want_url=None):
    return json.loads(tp.evaluate(PAGE_INFO_JS, target_id=target_id,
                                  want_url=want_url, await_promise=False))


def click(tp, selector: str, target_id=None, want_url=None):
    js = "(() => {const e=document.querySelector(%s); if(!e) return 'NOT_FOUND'; e.click(); return 'CLICKED';})()" % json.dumps(selector)
    return tp.evaluate(js, target_id=target_id, want_url=want_url, await_promise=False)


def fill(tp, selector: str, text: str, target_id=None, want_url=None):
    js = r"""
    (() => {
      const e = document.querySelector(%(sel)s);
      if (!e) return 'NOT_FOUND';
      const proto = e instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(e, %(val)s);
      e.dispatchEvent(new Event('input', {bubbles: true}));
      e.dispatchEvent(new Event('change', {bubbles: true}));
      return 'FILLED';
    })()
    """ % {"sel": json.dumps(selector), "val": json.dumps(text)}
    return tp.evaluate(js, target_id=target_id, want_url=want_url,
                       await_promise=False)


# ---------------------------------------------------------------------- CLI
def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--transport", choices=["browser-use", "browser-use-vm", "http", "vm", "ego-lite-vm"], default="http")
    common.add_argument("--cdp", default=None,
                        help="CDP endpoint; auto-detects the shared browser when omitted")
    common.add_argument("--driver", default=None)
    common.add_argument("--timeout", type=float, default=120.0)
    common.add_argument("--target-id", default=None)
    common.add_argument("--url-match", default=None)

    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("targets", parents=[common])

    op = sub.add_parser("open", parents=[common])
    op.add_argument("--url", required=True)
    sub.add_parser("close", parents=[common], help="close only a Browser Use-owned target by id")
    sub.add_parser("info", parents=[common])

    ev = sub.add_parser("eval", parents=[common])
    ev.add_argument("--js", default=None)
    ev.add_argument("--js-file", default=None)

    sh = sub.add_parser("shot", parents=[common])
    sh.add_argument("--out", required=True)
    sh.add_argument("--full-page", action="store_true")

    cl = sub.add_parser("click", parents=[common])
    cl.add_argument("--selector", required=True)

    fl = sub.add_parser("fill", parents=[common])
    fl.add_argument("--selector", required=True)
    fl.add_argument("--text", required=True)

    a = ap.parse_args(argv)
    tp = make_transport(a.transport, a.cdp or detect_cdp(), a.driver, a.timeout)
    kw = {"target_id": a.target_id, "want_url": a.url_match}

    if a.cmd == "targets":
        print(json.dumps(tp.targets(), ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "open":
        if hasattr(tp, "create_target"):
            info = tp.create_target(a.url)
        elif a.transport == "http":
            info = open_tab(a.cdp, a.url)
        else:
            raise TransportError("open is not supported for this transport")
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "close":
        if not hasattr(tp, "close_target") or not a.target_id:
            raise TransportError("close requires a Browser Use transport and --target-id")
        print(json.dumps(tp.close_target(a.target_id), ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "info":
        print(json.dumps(page_info(tp, **kw), ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "eval":
        js = a.js
        if a.js_file:
            with open(a.js_file, encoding="utf-8") as fh:
                js = fh.read()
        if not js:
            print("need --js or --js-file", file=sys.stderr)
            return 2
        out = tp.evaluate(js, **kw)
        print(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "shot":
        print(tp.screenshot(a.out, full_page=a.full_page, **kw))
        return 0
    if a.cmd == "click":
        print(click(tp, a.selector, **kw))
        return 0
    if a.cmd == "fill":
        print(fill(tp, a.selector, a.text, **kw))
        return 0
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except TransportError as exc:
        print("transport error: %s" % exc, file=sys.stderr)
        sys.exit(1)
