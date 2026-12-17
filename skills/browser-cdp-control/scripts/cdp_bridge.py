#!/usr/bin/env python3
"""Persistent CDP bridge so the shared browser prompts for permission once.

Why this exists
---------------
Chrome's shared-instance remote debugging (chrome://inspect/#remote-debugging)
asks the user to Allow **every new CDP connection**. Opening a WebSocket per CLI
command therefore pops a dialog per command. This daemon holds ONE browser-level
WebSocket and serves all commands over a local unix socket, so the prompt
appears once per daemon lifetime.

Usage (normally automatic; cdp.py starts it on demand):
  cdp_bridge.py serve [--sock PATH] [--cdp URL]
  cdp_bridge.py status
  cdp_bridge.py stop
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import cdp  # noqa: E402

DEFAULT_CACHE_DIR = os.environ.get(
    "BROWSER_CDP_CACHE",
    os.path.join(
        os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
        "browser-cdp-control",
    ),
)
DEFAULT_SOCK = os.environ.get(
    "BROWSER_CDP_SOCK", os.path.join(DEFAULT_CACHE_DIR, "cdp-bridge.sock")
)
PIDFILE = DEFAULT_SOCK + ".pid"


def _send_line(fh, obj):
    fh.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    fh.flush()


class Bridge:
    def __init__(self, cdp_url: str | None, timeout: float = 300.0):
        self.cdp_url = cdp_url or cdp.detect_cdp()
        self.tp = cdp.HttpTransport(self.cdp_url, timeout)
        self.lock = threading.Lock()

    def handle(self, req: dict):
        op = req.get("op")
        with self.lock:
            try:
                if op == "ping":
                    return {"ok": True, "cdp": self.cdp_url, "mode": self.tp.mode,
                            "pid": os.getpid()}
                if op == "targets":
                    return {"ok": True, "result": self.tp.targets()}
                if op == "evaluate":
                    return {"ok": True, "result": self.tp.evaluate(
                        req["expression"],
                        target_id=req.get("target_id"),
                        want_url=req.get("want_url"),
                        await_promise=req.get("await_promise", True))}
                if op == "screenshot":
                    return {"ok": True, "result": self.tp.screenshot(
                        req["out"],
                        target_id=req.get("target_id"),
                        want_url=req.get("want_url"),
                        full_page=req.get("full_page", False))}
                if op == "create_target":
                    return {"ok": True, "result": self.tp.create_target(req["url"])}
                return {"ok": False, "error": "unknown op %r" % op}
            except Exception as exc:
                return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def serve(args):
    log_path = os.environ.get(
        "BROWSER_CDP_BRIDGE_LOG", os.path.join(DEFAULT_CACHE_DIR, "cdp-bridge.log"))
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        logfh = open(log_path, "a", buffering=1, encoding="utf-8")
    except Exception:
        logfh = sys.stderr

    def log(msg):
        try:
            logfh.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    log("serve start sock=%s cdp=%s" % (args.sock, args.cdp))
    sock_path = args.sock
    os.makedirs(os.path.dirname(sock_path), exist_ok=True)
    if os.path.exists(sock_path):
        try:
            os.unlink(sock_path)
        except OSError:
            pass
    bridge = Bridge(args.cdp)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(16)
    with open(PIDFILE, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))

    def client_loop(conn):
        with conn:
            fh = conn.makefile("rwb")
            for line in fh:
                try:
                    req = json.loads(line.decode("utf-8"))
                except Exception as exc:
                    _send_line(fh, {"ok": False, "error": "bad request: %s" % exc})
                    continue
                log("op=%s" % req.get("op"))
                if req.get("op") == "stop":
                    _send_line(fh, {"ok": True})
                    os._exit(0)
                _send_line(fh, bridge.handle(req))

    log("listening pid=%d" % os.getpid())
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=client_loop, args=(conn,), daemon=True).start()


def _rpc(sock_path: str, req: dict, timeout: float = 300.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    with s, s.makefile("rwb") as fh:
        _send_line(fh, req)
        line = fh.readline()
        if not line:
            raise RuntimeError("bridge closed the connection")
        return json.loads(line.decode("utf-8"))


def running(sock_path: str):
    if not os.path.exists(sock_path):
        return None
    try:
        return _rpc(sock_path, {"op": "ping"}, timeout=5)
    except Exception:
        return None


def ensure_daemon(sock_path: str = DEFAULT_SOCK, cdp_url: str | None = None,
                  wait: float = 90.0):
    st = running(sock_path)
    if st:
        return st
    env = dict(os.environ)
    # The daemon needs websocket-client; the interpreter that launched us may
    # not have it, so probe candidates and pick one that can import it.
    candidates = [sys.executable, "/usr/bin/python3", "/opt/homebrew/bin/python3",
                  shutil.which("python3") or ""]
    py = None
    for cand in candidates:
        if not cand or not os.path.exists(cand):
            continue
        try:
            ok = subprocess.run([cand, "-c", "import websocket"],
                                capture_output=True, timeout=20).returncode == 0
        except Exception:
            ok = False
        if ok:
            py = cand
            break
    if py is None:
        raise cdp.TransportError(
            "no python interpreter with websocket-client; install it: "
            "python3 -m pip install --user websocket-client")
    cmd = [py, os.path.abspath(__file__), "--sock", sock_path]
    if cdp_url:
        cmd += ["--cdp", cdp_url]
    cmd.append("serve")
    logf = open(os.environ.get(
                "BROWSER_CDP_BRIDGE_LOG", os.path.join(DEFAULT_CACHE_DIR, "cdp-bridge.log")),
                "a", buffering=1, encoding="utf-8")
    subprocess.Popen(cmd, stdout=logf, stderr=logf,
                     stdin=subprocess.DEVNULL, start_new_session=True, env=env)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.4)
        st = running(sock_path)
        if st:
            return st
    raise cdp.TransportError(
        "CDP bridge did not come up. If Chrome asked for permission, click Allow "
        "once and retry.")


class BridgeTransport:
    """Same primitive set as HttpTransport, but over the local bridge."""

    def __init__(self, sock_path: str = DEFAULT_SOCK, cdp_url: str | None = None,
                 timeout: float = 300.0):
        self.sock = sock_path
        self.cdp_url = cdp_url
        self.timeout = timeout
        ensure_daemon(sock_path, cdp_url)

    def _call(self, req):
        out = _rpc(self.sock, req, timeout=self.timeout)
        if not out.get("ok"):
            raise cdp.TransportError(out.get("error") or "bridge error")
        return out.get("result")

    def targets(self):
        return self._call({"op": "targets"})

    def evaluate(self, expression, target_id=None, want_url=None, await_promise=True):
        return self._call({"op": "evaluate", "expression": expression,
                           "target_id": target_id, "want_url": want_url,
                           "await_promise": await_promise})

    def screenshot(self, out_path, target_id=None, want_url=None, full_page=False):
        return self._call({"op": "screenshot", "out": out_path,
                           "target_id": target_id, "want_url": want_url,
                           "full_page": full_page})

    def create_target(self, url):
        return self._call({"op": "create_target", "url": url})


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sock", default=DEFAULT_SOCK)
    ap.add_argument("--cdp", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("status")
    sub.add_parser("stop")
    a = ap.parse_args(argv)

    if a.cmd == "serve":
        serve(a)
        return 0
    if a.cmd == "status":
        st = running(a.sock)
        print(json.dumps(st or {"running": False, "sock": a.sock},
                         ensure_ascii=False, indent=1))
        return 0 if st else 1
    if a.cmd == "stop":
        try:
            _rpc(a.sock, {"op": "stop"}, timeout=5)
        except Exception:
            pass
        for p in (a.sock, PIDFILE):
            try:
                os.unlink(p)
            except OSError:
                pass
        print(json.dumps({"stopped": True}, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
