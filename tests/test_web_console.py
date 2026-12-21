"""Exercise the public web entry and HTTP parser without a network or provider."""
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from relay import native_installation, web_console

READ = ['Host: device.test.ts.net', 'Tailscale-User-Login: owner@example.org', 'X-Forwarded-Proto: https']
WRITE = READ + ['Origin: https://device.test.ts.net', 'X-Tare-Token: token', 'Content-Type: application/json']


def request(path, headers, body=None):
    method = 'GET' if body is None else 'POST'
    body = json.dumps(body).encode() if body is not None else b''
    raw = '\r\n'.join([f'{method} {path} HTTP/1.1', *headers, f'Content-Length: {len(body)}', '', ''])
    sent = BytesIO()
    client = SimpleNamespace(makefile=lambda *args: BytesIO(raw.encode()+body),
                             settimeout=lambda n: None, sendall=sent.write)
    console = SimpleNamespace(catalog=lambda: {'models': []}, root=lambda key: {'0': 'fixture'}[key],
                              start=lambda root, data: {'id': 'test'})
    server = SimpleNamespace(console=console, token='token', domain='device.test.ts.net', login='owner@example.org')
    web_console.Handler(client, ('127.0.0.1', 42), server)
    head, content = sent.getvalue().split(b'\r\n\r\n', 1)
    return int(head.split()[1]), head, content


def test_static_and_bootstrap_are_private():
    for path in [*web_console.STATIC, '/bootstrap', '/events?project=0', '/list?project=0', '/web-info', '/nodes']:
        for headers in ([], READ[:-1], READ + [READ[1]], [*READ[:1], 'Tailscale-User-Login: other', READ[2]]):
            assert request(path, headers)[0] == 403
    for path in web_console.STATIC:
        status, head, body = request(path, READ)
        assert status == 200 and b'no-store' in head and b'frame-ancestors' in head and body
    assert json.loads(request('/bootstrap', READ)[2])['token'] == 'token'
    assert json.loads(request('/web-info', READ)[2]) == {'service': 'tare-web', 'version': 1}
    assert request('/../web_console.py', READ)[0] == 404


def test_write_requires_all_headers_and_known_project():
    data = {'action': 'send', 'project': '0'}
    assert request('/action', WRITE, data)[0] == 200
    for header in WRITE:
        assert request('/action', [h for h in WRITE if h != header], data)[0] == 403
        assert request('/action', [*WRITE, header], data)[0] == 403
    assert request('/action', WRITE, dict(data, project='..'))[0] == 400
    assert request('/action', WRITE, dict(data, action='shell'))[0] == 400
    assert request('/action', [*WRITE, 'Content-Length: 0'], data)[0] == 400


def test_web_command_requires_explicit_project_and_running_identity(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        native_installation.main(['web'])
    status = {'BackendState': 'Running', 'Self': {'DNSName': 'device.test.ts.net.', 'UserID': 42},
              'User': {'42': {'LoginName': 'owner@example.org'}}}
    monkeypatch.setattr(web_console.subprocess, 'check_output', lambda *a, **kw: json.dumps(status))
    assert web_console.tailnet() == ('device.test.ts.net', 'owner@example.org')
    status['Self']['Tags'] = ['tag:server']
    with pytest.raises(ValueError, match='untagged'):
        native_installation.main(['web', '--project', str(tmp_path)])
