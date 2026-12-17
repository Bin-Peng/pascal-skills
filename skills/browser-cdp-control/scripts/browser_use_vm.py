"""Execute Browser Use inside a Windows guest over VMware Tools/VMCI.

Requires a pinned runtime deployed at %LOCALAPPDATA%\\<BU_GUEST_DIR>
(default "browser-use-local"; override with the BU_GUEST_DIR environment
variable at call time).
No host-to-guest network, SSH, copied Chrome profile, cookies or cloud browser.
"""
from __future__ import annotations
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

VM = Path(os.environ.get('VM_SH') or
         Path.home() / '.agents/skills/<vm-guest-bridge>/scripts/vm.sh')
ALLOWED_HOSTS = [h.strip() for h in os.environ.get('BU_ALLOWED_HOSTS', '').split(',')
               if h.strip()]


def run_request(request, timeout, bu_dir=None):
    bu_dir = bu_dir or os.environ.get('BU_GUEST_DIR', 'browser-use-local')
    spec = importlib.util.spec_from_file_location('bu_request', Path(__file__).with_name('browser_use_transport.py'))
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    nonce = 'bu-guest-' + uuid.uuid4().hex
    request = dict(request, allowed_hosts=ALLOWED_HOSTS)
    code = adapter.request_code(request, None)
    encoded = base64.b64encode(code.encode('utf-8')).decode('ascii')
    script = '''param([string]$Out)
$ErrorActionPreference = 'Stop'
try {
    $root = Join-Path $env:LOCALAPPDATA '%(bu_dir)s'
    $python = Join-Path $root 'python.exe'
    if (!(Test-Path $python)) { throw 'Browser Use guest runtime missing; deploy pinned runtime first' }
    if (!(Get-Process -Name chrome -ErrorAction SilentlyContinue)) { throw 'Existing guest Chrome is not running; refusing to launch a new instance' }
    $portFile = Join-Path $env:LOCALAPPDATA 'Google\\Chrome\\User Data\\DevToolsActivePort'
    if (!(Test-Path $portFile)) { throw 'Existing guest Chrome is not sharing remote debugging' }
    $portLines = Get-Content -LiteralPath $portFile
    if ($portLines.Count -lt 2) { throw 'Invalid DevToolsActivePort' }
    # This is local Chrome *inside* the guest. Let Browser Use use its patient
    # local permission handshake rather than treating loopback as a remote WS.
    $env:BU_CDP_WS = ''
    $env:BU_CDP_URL = ''
    $env:BU_AUTOSPAWN = ''
    $env:BU_NAME = 'local'
    $env:ANONYMIZED_TELEMETRY = 'false'
    $env:BROWSER_USE_AUTO_LOGIN = 'false'
    $env:BROWSER_USE_NO_UPDATE_CHECK = '1'
    $env:BH_TAB_MARKER = '0'
    $env:BH_OPEN_LIVE_URL = '0'
    $env:BH_REQUIRE_EXISTING_DAEMON = '1'
    $env:BU_REQUEST_OUT = $Out
    $codePath = Join-Path $env:TEMP '%(nonce)s.py'
    [IO.File]::WriteAllBytes($codePath, [Convert]::FromBase64String('%(encoded)s'))
    $stdout = Join-Path $env:TEMP '%(nonce)s.stdout'
    $stderr = Join-Path $env:TEMP '%(nonce)s.stderr'
    $entryPath = $codePath + '.entry.py'
    # Bootstrap the local harness directly: the Browser Use CLI fallback to a
    # fresh Chromium must not replace the guest's logged-in Chrome.
    $entry = 'import sys; from browser_harness.admin import ensure_daemon; ensure_daemon(); from browser_use.cli import main; sys.exit(main() or 0)'
    [IO.File]::WriteAllText($entryPath, $entry, (New-Object Text.UTF8Encoding($false)))
    $supervisor = $codePath + '.supervisor.py'
    $run = 'import subprocess,sys; entry,src,out,err=sys.argv[1:]; p=subprocess.run([sys.executable,entry],stdin=open(src,"rb"),stdout=open(out,"wb"),stderr=open(err,"wb"),timeout=%(sup_timeout)d); sys.exit(p.returncode)'
    [IO.File]::WriteAllText($supervisor, $run, (New-Object Text.UTF8Encoding($false)))
    & $python $supervisor $entryPath $codePath $stdout $stderr
    if ($LASTEXITCODE -ne 0) {
        $detail = Get-Content -LiteralPath $stderr -Raw -ErrorAction SilentlyContinue
        throw ('Browser Use guest process failed: ' + $detail)
    }
    if (!(Test-Path -LiteralPath $Out)) {
        $detail = Get-Content -LiteralPath $stderr -Raw -ErrorAction SilentlyContinue
        throw ('Browser Use returned no result: ' + $detail)
    }
} catch {
    @{ok=$false; error=$_.Exception.Message} | ConvertTo-Json -Compress | Set-Content -LiteralPath $Out -Encoding UTF8
} finally {
    foreach ($file in @($codePath, $entryPath, $supervisor, $stdout, $stderr)) {
        if ($file -and (Test-Path -LiteralPath $file)) {
            Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
        }
    }
}
''' % {'nonce': nonce, 'encoded': encoded, 'bu_dir': bu_dir,
     'sup_timeout': max(1, int(timeout-10))}
    with tempfile.TemporaryDirectory(prefix=nonce) as tmp:
        ps = Path(tmp) / (nonce + '.ps1')
        ps.write_text(script, encoding='utf-8-sig')
        try:
            env = dict(os.environ, VM_CLEAN_REQUEST='1')
            result = subprocess.run(['bash', str(VM), 'run', str(ps), nonce+'.json', nonce+'.json'],
                                    capture_output=True, text=True, timeout=timeout+30, env=env)
        except subprocess.TimeoutExpired as exc:
            raise adapter.BrowserUseTransportError('VMCI Browser Use timeout') from exc
        try:
            response = json.loads(result.stdout.lstrip('\ufeff').strip())
        except ValueError as exc:
            raise adapter.BrowserUseTransportError(
                'Invalid or missing VMCI response; page action may have executed; '
                'inspect the page before retrying') from exc
        if not isinstance(response, dict) or not isinstance(response.get('ok'), bool):
            raise adapter.BrowserUseTransportError('Invalid VMCI Browser Use response envelope')
        if not response['ok']:
            raise adapter.BrowserUseTransportError(str(response.get('error') or 'VMCI guest operation failed'))
        if result.returncode:
            raise adapter.BrowserUseTransportError(
                'VMCI request may have executed, but guest temporary-file cleanup failed; '
                'inspect the page before retrying')
        if 'value' not in response:
            raise adapter.BrowserUseTransportError('VMCI Browser Use response is missing its value')
        return response['value']
