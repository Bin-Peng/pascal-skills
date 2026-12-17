"""Browser Use transport for local Chrome; guest execution can supply a runner.

All browser operations execute through the installed Browser Use CLI. No direct
WebSocket or Browse relay is used. Payloads travel as JSON, never shell code.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


class BrowserUseTransportError(RuntimeError):
    pass


class BrowserUseTransport:
    def __init__(self, timeout=120.0, runner=None):
        if timeout < 45:
            raise BrowserUseTransportError('Browser Use requires --timeout >= 45 seconds for page and cleanup budgets')
        self.timeout = timeout
        self.runner = runner
        self._bound_origins = {}
        self.executable = os.environ.get('BROWSER_USE_BIN') or shutil.which('browser-use')
        if not runner and not self.executable:
            raise BrowserUseTransportError('browser-use missing; install browser-use==1.0.9')

    def _request(self, operation, **payload):
        request = {'operation': operation, 'expected_browser_kind': 'local',
                   'response_timeout': max(5, min(75, self.timeout - 30)),
                   'operation_timeout': max(5, self.timeout - 20), **payload}
        if self.runner:
            try:
                return self.runner(request, self.timeout)
            except RuntimeError as exc:
                raise BrowserUseTransportError(str(exc)) from exc
        # A unique result file avoids CLI banners, output limits and long stack
        # traces corrupting the data channel. Never parse human-facing stdout.
        with tempfile.TemporaryDirectory(prefix='browser-use-query-') as tmp:
            result = Path(tmp) / 'response.json'
            code = request_code(request, str(result))
            env = dict(os.environ)
            env.update(ANONYMIZED_TELEMETRY='false', BROWSER_USE_AUTO_LOGIN='false',
                       BH_TAB_MARKER='0', BROWSER_USE_NO_UPDATE_CHECK='1', BU_AUTOSPAWN='',
                       BH_REQUIRE_EXISTING_DAEMON='1', BU_CDP_URL='', BU_CDP_WS='')
            try:
                p = subprocess.run([self.executable], input=code, text=True,
                                   capture_output=True, timeout=self.timeout, env=env)
            except subprocess.TimeoutExpired as exc:
                raise BrowserUseTransportError('Browser Use request timed out') from exc
            except OSError as exc:
                raise BrowserUseTransportError('Cannot execute Browser Use: '+str(exc)) from exc
            if not result.is_file():
                raise BrowserUseTransportError('Browser Use returned no response (exit %s): %s' %
                                               (p.returncode, p.stderr[-1200:]))
            try:
                response = json.loads(result.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise BrowserUseTransportError('Browser Use response is unreadable or invalid JSON') from exc
            if not isinstance(response, dict) or not isinstance(response.get('ok'), bool):
                raise BrowserUseTransportError('Invalid Browser Use response envelope')
            if p.returncode or not response['ok']:
                raise BrowserUseTransportError(str(response.get('error') or 'Browser Use process failed'))
            if 'value' not in response:
                raise BrowserUseTransportError('Browser Use response is missing its value')
            return response['value']

    def targets(self):
        return self._request('targets')

    def create_target(self, url):
        return self._request('create', url=url)

    def close_target(self, target_id):
        # The daemon-side ownership marker survives this CLI process. It is
        # checked again before Chrome receives Target.closeTarget.
        result = self._request('close', target_id=target_id)
        self._bound_origins.pop(target_id, None)
        return result

    def bind_target(self, target_id=None, want_url=None):
        from urllib.parse import urlsplit
        if not target_id and not want_url:
            raise BrowserUseTransportError('Specify --target-id or a unique --url-match')
        if target_id and target_id in self._bound_origins:
            return target_id
        candidates = [t for t in self.targets() if
                      (t['targetId'] == target_id if target_id else want_url in t.get('url', ''))]
        if len(candidates) != 1:
            raise BrowserUseTransportError('Target selection must match exactly one page')
        target = candidates[0]
        url = urlsplit(target.get('url', ''))
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
            raise BrowserUseTransportError('A plain HTTP(S) work page is required')
        self._bound_origins.setdefault(target['targetId'], url.scheme+'://'+url.netloc)
        return target['targetId']

    def evaluate(self, expression, target_id=None, want_url=None, await_promise=True):
        target_id = self.bind_target(target_id, want_url)
        return self._request('evaluate', expression=expression, target_id=target_id,
                             expected_origin=self._bound_origins[target_id], await_promise=await_promise)

    def screenshot(self, out_path, target_id=None, want_url=None, full_page=False):
        import base64
        target_id = self.bind_target(target_id, want_url)
        data = self._request('screenshot', target_id=target_id,
                             expected_origin=self._bound_origins[target_id], full_page=full_page)
        Path(out_path).write_bytes(base64.b64decode(data))
        return out_path

    def download(self, expression, download_path, prior_files=None, wait_seconds=60,
                 target_id=None, want_url=None):
        """Click in-page to trigger a real browser download into a guest/disk path.

        The daemon-side process waits for the completed file in download_path, so
        success means bytes reached the disk, not merely that a click returned.
        """
        target_id = self.bind_target(target_id, want_url)
        return self._request('download', expression=expression, download_path=download_path,
                             prior_files=prior_files or [], wait_seconds=wait_seconds,
                             target_id=target_id, expected_origin=self._bound_origins[target_id])


def request_code(request, output_path):
    """Generate the same Browser Use code for host and guest runtimes."""
    output_expression = repr(output_path) if output_path is not None else "os.environ['BU_REQUEST_OUT']"
    return '''import json, os, re, time
from pathlib import Path
_req = json.loads(%r)
_out = Path(%s)
_end = time.monotonic() + _req.get('operation_timeout', 100)
def _budget(limit, reserve=10):
    # Harness IPC can spend up to five seconds connecting before its response timer starts.
    remaining = min(limit, _end - time.monotonic() - reserve - 5)
    if remaining < 1:
        raise RuntimeError('Browser Use request deadline exhausted; page action may have executed')
    return remaining
try:
    from browser_harness import admin, _ipc
    if admin.daemon_browser_kind() != _req.get('expected_browser_kind', 'local'):
        raise RuntimeError('Refusing a cloud, unknown or temporary CDP daemon; connect the existing local Chrome first')
    _daemon_name = admin.NAME
    _daemon_pid = _ipc.identify(_daemon_name, timeout=5)
    if not _daemon_pid or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', _daemon_name):
        raise RuntimeError('Browser Use daemon identity is unavailable')
    _state_root = Path.home() / '.local' / 'state' / 'browser-use-owned-tabs'
    _state = _state_root / _daemon_name
    if _state_root.is_symlink() or _state.is_symlink():
        raise RuntimeError('Browser Use ownership directory must not be a symbolic link')
    _state.mkdir(mode=0o700, parents=True, exist_ok=True)
    _all_tabs = []
    for _tab in cdp('Target.getTargets', _response_timeout=_budget(30))['targetInfos']:
        if _tab.get('type') != 'page':
            continue
        if _tab.get('title', '').startswith('Starting agent ') and _tab.get('url', '') in ('', 'about:blank'):
            continue
        _all_tabs.append({'targetId': _tab['targetId'], 'target_id': _tab['targetId'],
                          'title': _tab.get('title', ''), 'url': _tab.get('url', '')})
    _tabs = _all_tabs
    if _req.get('allowed_hosts'):
        from urllib.parse import urlsplit
        _tabs = [t for t in _tabs if urlsplit(t.get('url', '')).hostname in _req['allowed_hosts']]
    if _req['operation'] == 'targets':
        _value = _tabs
    elif _req['operation'] == 'create':
        from urllib.parse import urlsplit
        _url = urlsplit(_req['url'])
        if _url.scheme not in ('http', 'https') or not _url.hostname or _url.username or _url.password:
            raise RuntimeError('A plain HTTP(S) work URL is required')
        if _req.get('allowed_hosts') and _url.hostname not in _req['allowed_hosts']:
            raise RuntimeError('Work URL is outside the domain allowlist')
        if _req.get('allowed_hosts') and ('/app/' not in _url.path or any(x in _url.path.lower() for x in ('/login', '/auth', '/logout', '/saml', '/oauth'))):
            raise RuntimeError('Only application pages under /app/ may be opened')
        import time
        _nav_deadline = min(time.monotonic() + 45, _end - 10)
        _value = cdp('Target.createTarget', url=_req['url'],
                     _response_timeout=_budget(min(30, _nav_deadline - time.monotonic())))
        _created = _value['targetId']
        _created_sid = None
        _owned_marker = None
        _marker_registered = False
        try:
            if not re.fullmatch(r'[A-Fa-f0-9]{32}', _created):
                raise RuntimeError('Chrome returned an invalid target id')
            _owned_marker = _state / (_created + '.json')
            with os.fdopen(os.open(_owned_marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           'w', encoding='utf-8') as _fh:
                json.dump({'targetId': _created, 'daemon_pid': _daemon_pid,
                           'created_url': _req['url'], 'created_at': time.time()}, _fh)
            _marker_registered = True
            _created_sid = cdp('Target.attachToTarget', targetId=_created, flatten=True,
                               _response_timeout=_budget(min(30, _nav_deadline - time.monotonic())))['sessionId']
            while True:
                _check = cdp('Runtime.evaluate', session_id=_created_sid,
                             expression='({url:location.href,ready:document.readyState})',
                             returnByValue=True,
                             _response_timeout=_budget(min(30, _nav_deadline - time.monotonic())))
                _observed = _check.get('result', {}).get('value') or {}
                _loaded = urlsplit(_observed.get('url', ''))
                if _loaded.scheme in ('http', 'https') and _observed.get('ready') in ('interactive', 'complete'):
                    if _req.get('allowed_hosts') and (_loaded.hostname not in _req['allowed_hosts'] or any(x in _loaded.path.lower() for x in ('/login', '/auth', '/logout', '/saml', '/oauth'))):
                        raise RuntimeError('Created page redirected outside the application session')
                    _value.update(_observed)
                    break
                if time.monotonic() >= _nav_deadline:
                    raise RuntimeError('Created page did not complete navigation within its request deadline')
                time.sleep(0.1)
        except Exception:
            # This exact target was created by this request; close on failed
            # navigation so an exception cannot orphan an unregistered tab.
            _closed = False
            try:
                _closed = cdp('Target.closeTarget', targetId=_created,
                              _response_timeout=_budget(8, reserve=0)).get('success', False)
                if _closed:
                    _closed = not any(t.get('targetId') == _created for t in cdp('Target.getTargets',
                        _response_timeout=_budget(8, reserve=0)).get('targetInfos', []))
            except Exception:
                pass
            if _closed and _marker_registered and _owned_marker.is_file() and not _owned_marker.is_symlink():
                if _owned_marker.resolve().parent != _state.resolve():
                    raise RuntimeError('Ownership marker path escaped its state directory')
                _owned_marker.unlink()
            raise
        finally:
            if _created_sid:
                try:
                    cdp('Target.detachFromTarget', sessionId=_created_sid,
                        _response_timeout=_budget(8, reserve=0))
                except Exception:
                    pass
    elif _req['operation'] == 'close':
        _tid = _req.get('target_id')
        if not isinstance(_tid, str) or not re.fullmatch(r'[A-Fa-f0-9]{32}', _tid):
            raise RuntimeError('Invalid owned target id')
        _marker = _state / (_tid + '.json')
        if not _marker.is_file() or _marker.is_symlink():
            raise RuntimeError('Refusing to close a target without an ownership marker')
        _ownership = json.loads(_marker.read_text(encoding='utf-8'))
        if _ownership.get('targetId') != _tid or _ownership.get('daemon_pid') != _daemon_pid:
            raise RuntimeError('Browser daemon changed; cannot verify target ownership')
        _all_targets = cdp('Target.getTargets', _response_timeout=_budget(30)).get('targetInfos', [])
        _matches = [t for t in _all_targets if t.get('targetId') == _tid and t.get('type') == 'page']
        if _matches:
            _value = cdp('Target.closeTarget', targetId=_tid,
                         _response_timeout=_budget(30))
            if not _value.get('success'):
                raise RuntimeError('Chrome refused to close the owned target')
            import time
            _close_deadline = time.monotonic() + 15
            while any(t.get('targetId') == _tid for t in cdp('Target.getTargets',
                      _response_timeout=_budget(min(10, _close_deadline - time.monotonic() - 5),
                                                reserve=0)).get('targetInfos', [])):
                if time.monotonic() >= _close_deadline:
                    raise RuntimeError('Owned target is still present after close')
                time.sleep(0.1)
        else:
            _value = {'success': True, 'already_closed': True}
        if _marker.resolve().parent != _state.resolve():
            raise RuntimeError('Ownership marker path escaped its state directory')
        _marker.unlink()
    else:
        _tid, _match = _req.get('target_id'), _req.get('want_url')
        if not _tid and not _match:
            raise RuntimeError('Specify --target-id or --url-match; refusing implicit first tab')
        _candidates = [t for t in _tabs if (t['targetId'] == _tid if _tid else _match in t.get('url', ''))]
        if len(_candidates) != 1:
            raise RuntimeError('Target selection must match exactly one page; got %%d' %% len(_candidates))
        _target = _candidates[0]
        if not _target.get('url', '').startswith(('https://', 'http://')):
            raise RuntimeError('Only HTTP(S) work pages are supported')
        _sid = cdp('Target.attachToTarget', targetId=_target['targetId'], flatten=True,
                   _response_timeout=_budget(30))['sessionId']
        try:
            if _req['operation'] == 'evaluate':
                _expected = _req.get('expected_origin')
                if not _expected:
                    raise RuntimeError('Missing bound origin')
                _guarded = '(() => { if(location.origin !== ' + json.dumps(_expected) + ') throw new Error("Bound page changed origin"); return (' + _req['expression'] + '); })()'
                _res = cdp('Runtime.evaluate', session_id=_sid,
                           expression=_guarded, returnByValue=True,
                           awaitPromise=_req.get('await_promise', True),
                           _response_timeout=_budget(_req['response_timeout']))
                if _res.get('exceptionDetails'):
                    raise RuntimeError(json.dumps(_res['exceptionDetails'], ensure_ascii=False))
                _remote = _res.get('result', {})
                if _remote.get('subtype') == 'error':
                    raise RuntimeError(_remote.get('description', 'JavaScript error'))
                _value = _remote.get('value')
            elif _req['operation'] == 'screenshot':
                _expected = _req.get('expected_origin')
                _before = cdp('Runtime.evaluate', session_id=_sid, expression='location.origin', returnByValue=True,
                              _response_timeout=_budget(30)).get('result', {}).get('value')
                if not _expected or _before != _expected:
                    raise RuntimeError('Bound page changed origin before screenshot')
                _value = cdp('Page.captureScreenshot', session_id=_sid, format='png',
                             captureBeyondViewport=_req.get('full_page', False),
                              _response_timeout=_budget(30))['data']
                _after = cdp('Runtime.evaluate', session_id=_sid, expression='location.origin', returnByValue=True,
                             _response_timeout=_budget(30)).get('result', {}).get('value')
                if _after != _expected:
                    raise RuntimeError('Bound page changed origin during screenshot')
            elif _req['operation'] == 'download':
                _expected = _req.get('expected_origin')
                _before = cdp('Runtime.evaluate', session_id=_sid, expression='location.origin',
                              returnByValue=True, _response_timeout=_budget(30)).get('result', {}).get('value')
                if not _expected or _before != _expected:
                    raise RuntimeError('Bound page changed origin before download')
                _dl = _req['download_path']
                if not isinstance(_dl, str) or not _dl:
                    raise RuntimeError('Missing download directory')
                os.makedirs(_dl, exist_ok=True)
                try:
                    cdp('Page.setDownloadBehavior', session_id=_sid, behavior='allow',
                        downloadPath=_dl, _response_timeout=_budget(30))
                except Exception:
                    cdp('Browser.setDownloadBehavior', behavior='allow', downloadPath=_dl,
                        eventsEnabled=True, _response_timeout=_budget(30))
                _prior = set(_req.get('prior_files') or [])
                _click = _req['expression']
                _guarded_click = ('(() => { if(location.origin !== ' + json.dumps(_expected) +
                                  ') throw new Error("Bound page changed origin"); return (' + _click + '); })()')
                _click_res = cdp('Runtime.evaluate', session_id=_sid, expression=_guarded_click,
                                 returnByValue=True, awaitPromise=True,
                                 _response_timeout=_budget(_req['response_timeout']))
                if _click_res.get('exceptionDetails'):
                    raise RuntimeError(json.dumps(_click_res['exceptionDetails'], ensure_ascii=False))
                _click_value = _click_res.get('result', {}).get('value')
                if isinstance(_click_value, dict) and _click_value.get('error'):
                    raise RuntimeError('Download click failed: ' + str(_click_value['error']))
                _wait_deadline = time.monotonic() + _req.get('wait_seconds', 60)
                _found = None
                while time.monotonic() < _wait_deadline:
                    try:
                        _names = [n for n in os.listdir(_dl)
                                  if not n.endswith('.crdownload') and not n.endswith('.tmp')]
                    except FileNotFoundError:
                        _names = []
                    _new = [n for n in _names if n not in _prior]
                    if _new:
                        _new.sort(key=lambda n: os.path.getmtime(os.path.join(_dl, n)))
                        _cand = _new[-1]
                        _full = os.path.join(_dl, _cand)
                        _s1 = os.path.getsize(_full)
                        time.sleep(1.0)
                        _s2 = os.path.getsize(_full)
                        if _s2 > 0 and _s1 == _s2:
                            _found = {'file': _cand, 'bytes': _s2}
                            break
                    time.sleep(0.5)
                if not _found:
                    raise RuntimeError('No completed native download appeared in the configured '
                                       'download directory within the wait window')
                _value = {'clicked': True, 'click_result': _click_value, 'download': _found}
            else:
                raise RuntimeError('Unsupported Browser Use operation')
        finally:
            import sys
            _operation_error = sys.exception()
            try:
                cdp('Target.detachFromTarget', sessionId=_sid,
                    _response_timeout=_budget(8, reserve=0))
            except Exception as _detach_error:
                if _operation_error:
                    raise RuntimeError('Page action failed and session cleanup also failed: ' +
                                       str(_operation_error)) from _detach_error
                raise RuntimeError('Page action may have executed; session cleanup failed') from _detach_error
    _response = {'ok': True, 'value': _value}
except Exception as _exc:
    _response = {'ok': False, 'error': str(_exc)}
_out.parent.mkdir(parents=True, exist_ok=True)
_out.write_text(json.dumps(_response, ensure_ascii=False), encoding='utf-8')
''' % (json.dumps(request, ensure_ascii=False), output_expression)
