#!/usr/bin/env python3
"""Connect Browser Use to the existing macOS Chrome, without CLI fallback.

Run once after Chrome starts and remote debugging is enabled. This does not
create a Chrome profile, launch Chromium, approve dialogs or start cloud use.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys


def main():
    uv = shutil.which('uv')
    if not uv:
        raise RuntimeError('uv is required to locate the installed browser-use tool')
    probe = subprocess.run([uv, 'tool', 'dir'], capture_output=True, text=True, timeout=10, check=True)
    python = Path(probe.stdout.strip()) / 'browser-use/bin/python'
    if not python.is_file():
        raise RuntimeError('Install browser-use==1.0.9 as a uv tool first')
    profile = Path.home() / 'Library/Application Support/Google/Chrome'
    portfile = profile / 'DevToolsActivePort'
    if not portfile.is_file():
        raise RuntimeError('Enable remote debugging in the existing Chrome; no new browser will be launched')
    lines = portfile.read_text().splitlines()
    if len(lines) < 2 or not lines[0].isdigit():
        raise RuntimeError('Invalid Chrome DevToolsActivePort')
    # A TCP probe cannot trigger a Chrome debugging approval. It rejects stale
    # discovery files before the harness is allowed to perform its handshake.
    with socket.create_connection(('127.0.0.1', int(lines[0])), timeout=3):
        pass
    env = dict(os.environ, ANONYMIZED_TELEMETRY='false', BU_AUTOSPAWN='',
               BROWSER_USE_AUTO_LOGIN='false', BROWSER_USE_NO_UPDATE_CHECK='1',
               BH_TAB_MARKER='0', BU_CDP_URL='', BU_CDP_WS='')
    code = '''import json
from browser_harness.admin import ensure_daemon, daemon_browser_kind
# Direct harness bootstrap deliberately bypasses browser-use CLI's optional
# fresh-Chromium fallback. A missing/shared-Chrome setup fails closed.
ensure_daemon()
kind = daemon_browser_kind()
if kind != 'local':
    raise RuntimeError('Existing daemon is not attached in local Chrome mode')
print(json.dumps({'connected': True, 'browser_kind': kind}))
'''
    p = subprocess.run([str(python), '-c', code], env=env, timeout=120)
    return p.returncode


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print('Browser Use connection failed: '+str(exc), file=sys.stderr)
        sys.exit(1)
