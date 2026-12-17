#!/usr/bin/env python3
"""Host browser lifecycle for CDP control: ensure / status / stop.

Keeps the "start a browsable instance" step out of every task skill. Never
touches the user's daily browser profile: --user-data-dir is mandatory and is
rejected if it points at a standard personal profile path.

--port is a GLOBAL option: it must come BEFORE the subcommand, otherwise
argparse rejects it with "unrecognized arguments: --port".

  chrome_session.py --port 9222 status
  chrome_session.py --port 9222 ensure --user-data-dir <throwaway-profile>
  chrome_session.py --port 9222 ensure --user-data-dir <throwaway-profile> \
      --url https://example.com
  chrome_session.py --port 9222 ensure --user-data-dir <throwaway-profile> \
      --arg '--host-resolver-rules=MAP internal.example 10.0.0.20'
  chrome_session.py --port 9222 stop
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
]

SHARED_BROWSER_PROFILE_DIRS = [
    os.path.expanduser("~/Library/Application Support/Google/Chrome"),
    os.path.expanduser("~/.config/google-chrome"),
    os.path.expanduser("~/Library/Application Support/Chromium"),
    os.path.expanduser("~/.config/chromium"),
]

FORBIDDEN_PROFILE_HINTS = (
    "/Library/Application Support/Google/Chrome",
    "/.config/google-chrome",
    "/Library/Application Support/Chromium",
    "/.config/chromium",
)


def probe(port: int) -> dict:
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port,
                                    timeout=3) as r:
            return {"up": True, "version": json.loads(r.read().decode("utf-8"))}
    except Exception as exc:
        return {"up": False, "error": str(exc)}


def find_browser(explicit: str | None) -> str:
    if explicit:
        if not os.path.exists(explicit):
            raise SystemExit("browser not found: %s" % explicit)
        return explicit
    for c in CANDIDATES:
        if os.path.exists(c):
            return c
    raise SystemExit("no Chrome/Chromium/Edge/Brave found; pass --chrome")


def guard_profile(path: str) -> str:
    real = os.path.realpath(os.path.expanduser(path))
    for bad in FORBIDDEN_PROFILE_HINTS:
        if real.endswith(bad) or real == os.path.expanduser("~" + bad):
            raise SystemExit(
                "refusing to drive your personal browser profile (%s); "
                "use a dedicated --user-data-dir" % real)
    return real


def pids_on_port(port: int) -> list[int]:
    try:
        out = subprocess.run(["lsof", "-ti", "tcp:%d" % port],
                             capture_output=True, text=True, timeout=10).stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception:
        return []


def shared_endpoint() -> tuple[int | None, str | None]:
    """Return (port, profile_dir) of the user's running browser, if shared."""
    for prof in SHARED_BROWSER_PROFILE_DIRS:
        f = os.path.join(prof, "DevToolsActivePort")
        if not os.path.exists(f):
            continue
        try:
            port = int(open(f, encoding="utf-8").read().splitlines()[0].strip())
        except Exception:
            continue
        if probe(port)["up"]:
            return port, prof
    return None, None


def ensure(args) -> dict:
    st = probe(args.port)
    if st["up"]:
        return {"started": False, "reused": True, "port": args.port,
                "version": st["version"]}

    port, prof = shared_endpoint()
    if port and not args.isolated:
        return {"started": False, "reused": True, "shared": True,
                "port": port, "profile": prof, "version": probe(port)["version"]}

    if not args.isolated:
        raise SystemExit(
            "no CDP endpoint found. The correct default is to SHARE the browser "
            "the user already has open, not to launch a private one.\n"
            "Ask the user to enable it once in their daily Chrome:\n"
            "  chrome://inspect/#remote-debugging  ->  switch on, then Allow\n"
            "Then re-run. Only pass --isolated when a throwaway profile is "
            "genuinely intended (it will have NO logins).")
    profile = guard_profile(args.user_data_dir)
    os.makedirs(profile, exist_ok=True)
    browser = find_browser(args.chrome)
    cmd = [browser,
           "--remote-debugging-port=%d" % args.port,
           "--user-data-dir=%s" % profile,
           "--no-first-run", "--no-default-browser-check"]
    if args.headless:
        cmd.append("--headless=new")
    for extra in (args.arg or []):
        cmd.append(extra)
    cmd.append(args.url or "about:blank")
    log = open(args.log, "ab") if args.log else subprocess.DEVNULL
    proc = subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True)
    deadline = time.time() + args.wait
    while time.time() < deadline:
        time.sleep(0.5)
        st = probe(args.port)
        if st["up"]:
            return {"started": True, "reused": False, "pid": proc.pid,
                    "port": args.port, "profile": profile,
                    "browser": browser, "version": st["version"]}
    raise SystemExit("browser did not expose CDP on port %d within %ss"
                     % (args.port, args.wait))


def stop(args) -> dict:
    pids = pids_on_port(args.port)
    if not pids:
        return {"stopped": False, "reason": "nothing listening on %d" % args.port}
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    time.sleep(1.0)
    left = pids_on_port(args.port)
    for pid in left:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return {"stopped": True, "pids": pids, "port": args.port}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=9222)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")

    en = sub.add_parser("ensure")
    en.add_argument("--user-data-dir", required=True)
    en.add_argument("--chrome", default=None)
    en.add_argument("--url", default=None)
    en.add_argument("--headless", action="store_true")
    en.add_argument("--wait", type=float, default=25.0)
    en.add_argument("--log", default=None)
    en.add_argument("--isolated", action="store_true",
                    help="launch a throwaway profile (NO logins) instead of sharing")
    en.add_argument("--arg", action="append", default=None,
                    help="extra browser flag, repeatable "
                         "(e.g. --arg '--host-resolver-rules=MAP host ip')")

    sub.add_parser("stop")

    a = ap.parse_args(argv)
    if a.cmd == "status":
        st = probe(a.port)
        shared_port, shared_prof = shared_endpoint()
        st["shared"] = {"port": shared_port, "profile": shared_prof}
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return 0 if st["up"] or shared_port else 1
    if a.cmd == "ensure":
        print(json.dumps(ensure(a), ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "stop":
        print(json.dumps(stop(a), ensure_ascii=False, indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
