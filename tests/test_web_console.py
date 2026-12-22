"""Exercise the public web entry and HTTP parser without a network or provider."""
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from relay import native_installation, web_console

READ = ['Host: device.test.ts.net', 'Tailscale-User-Login: owner@example.org', 'X-Forwarded-Proto: https']
WRITE = READ + ['Origin: https://device.test.ts.net', 'X-Tare-Token: token', 'Content-Type: application/json']


def request(path, headers, body=None, *, project='fixture'):
    method = 'GET' if body is None else 'POST'
    body = json.dumps(body).encode() if body is not None else b''
    raw = '\r\n'.join([f'{method} {path} HTTP/1.1', *headers, f'Content-Length: {len(body)}', '', ''])
    sent = BytesIO()
    client = SimpleNamespace(makefile=lambda *args: BytesIO(raw.encode()+body),
                             settimeout=lambda n: None, sendall=sent.write)
    console = SimpleNamespace(catalog=lambda: {'models': []}, root=lambda key: {'0': project}[key],
                              start=lambda root, data: {'id': 'test'})
    server = SimpleNamespace(console=console, token='token', domain='device.test.ts.net', login='owner@example.org')
    web_console.Handler(client, ('127.0.0.1', 42), server)
    head, content = sent.getvalue().split(b'\r\n\r\n', 1)
    return int(head.split()[1]), head, content


def test_web_listener_can_queue_a_cold_page_load():
    # Serve may forward all uncached assets before the listener accepts the first one.
    assert web_console.Server.request_queue_size >= len(web_console.STATIC)


def test_static_and_bootstrap_are_private():
    for path in [*web_console.STATIC, '/bootstrap', '/events?project=0', '/list?project=0', '/web-info', '/nodes',
                 '/media?project=0&path=demo.mp4']:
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


def test_reply_media_paths_are_local_and_relative_on_both_hosts():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the web parser')
    module = Path(web_console.__file__).parent/'web'/'media.js'
    checks = r"""
        const assert = require('node:assert/strict');
        assert.deepEqual(projectMediaPath('C:\\Demo\\Final A.JPG', 'c:\\demo'), {path:'Final A.JPG', type:'image'});
        assert.deepEqual(projectMediaPath('/home/app/a b.mp4', '/home/app'), {path:'a b.mp4', type:'video'});
        assert.deepEqual(projectMediaPath('./music/file.wav', '/demo'), {path:'music/file.wav', type:'audio'});
        for (const path of ['../a.png','c:/else/a.jpg','//server/a.gif','/demo2/a.gif','/Demo/a.gif',
                            '/demo/sub/../a.gif','https://cdn.example.org/a.png','data:image/svg+xml,x','a.svg'])
            assert.equal(projectMediaPath(path, '/demo'), null);
        const shown = [];
        global.document = {createTextNode: s => s};
        global.element = (tag, value) => ({tag, value});
        mediaCard = file => ({card:shown.push(file.path)});
        renderReply({append() {}}, 'Image `a b.png`, ![same](a%20b.png) "clip.mp4" and sub/one.mp3. ' +
            'https://example.org/a.png [outside](../x.jpg)', '/demo', 'project');
        assert.deepEqual(shown, ['a b.png', 'clip.mp4', 'sub/one.mp3']);
    """
    subprocess.run([node, '-'], input=(module.read_text('utf-8') + checks).encode(), check=True, timeout=25)


def test_reply_media_retries_only_the_failed_file_and_keeps_its_links():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the web media controls')
    module = Path(web_console.__file__).parent/'web'/'media.js'
    checks = r"""
        const assert = require('node:assert/strict');
        const created = [], requests = [];
        global.document = {createTextNode: text => text};
        global.element = (tag, text, style) => {
            const item = {
                tag, text, style, hidden:false, children:[],
                append(...children) { this.children.push(...children); },
                get firstElementChild() { return this.children[0]; },
                remove() { this.removed = true; },
                replaceWith() { this.remove(); },
                setAttribute() {}, focus() { document.activeElement = this; },
                set src(value) { requests.push(value); }
            };
            created.push(item);
            return item;
        };
        for (const [file, tag] of [['a.png','img'], ['track.wav','audio'], ['late.mp4','video']]) {
            created.length = requests.length = 0;
            const block = element('div');
            renderReply(block, file+' and [again]('+file+') clip.webm', '/demo', 'project');
            const [failed, sibling] = created.filter(e => ['img','audio','video'].includes(e.tag));
            const links = created.filter(e => e.style === 'media-path');
            const [card, clip] = created.filter(e => e.tag === 'figure');
            assert.equal(failed.tag, tag);
            assert.equal(requests.length, 2);
            card.firstElementChild.focus();
            failed.onerror();
            assert.ok(!card.removed && links.length === 3 && links.every(link => !link.removed));
            const retry = card.children.find(e => e.style === 'media-retry');
            assert.equal(document.activeElement, retry);
            assert.equal(retry.hidden, false);
            assert.equal(requests.length, 2);
            retry.onclick();
            assert.equal(document.activeElement, card.firstElementChild);
            assert.equal(retry.hidden, true);
            for (const link of links.slice(0, 2)) {
                failed.onerror();
                link.onclick();
                assert.equal(retry.hidden, true);
            }
            assert.deepEqual(requests.slice(2), [requests[0],requests[0],requests[0]]);
            assert.equal(card.firstElementChild.hidden, false);
            assert.equal(clip.firstElementChild, sibling);
            assert.equal(sibling.hidden, false);
        }
    """
    subprocess.run([node, '-'], input=(module.read_text('utf-8') + checks).encode(), check=True, timeout=25)


def test_private_chat_media_and_player_seeking(tmp_path):
    raw = b'\x00\x00\x00\x18ftypmp42' + b'v' * 250000
    (tmp_path/'demo video.mp4').write_bytes(raw)
    url = '/media?project=0&path=demo+video.mp4'
    status, head, data = request(url, READ, project=tmp_path)
    assert status == 200 and data == raw
    assert b'video/mp4' in head and b'Accept-Ranges: bytes' in head and b'no-store' in head
    assert b'nosniff' in head and b'Cross-Origin-Resource-Policy: same-origin' in head
    for spec, first, last in [('0-1', 0, 1), ('5-999999', 5, len(raw)-1),
                              ('-8', len(raw)-8, len(raw)-1), ('17-', 17, len(raw)-1)]:
        status, head, data = request(url, [*READ, 'Range: bytes='+spec], project=tmp_path)
        assert status == 206 and data == raw[first:last+1]
        assert f'Content-Range: bytes {first}-{last}/{len(raw)}'.encode() in head
        assert f'Content-Length: {len(data)}'.encode() in head
    for spec in ('-0', '4-3', '0-1,3-4', '900000-', '-', 'invalid'):
        status, head, data = request(url, [*READ, 'Range: bytes='+spec], project=tmp_path)
        assert status == 416 and not data and f'bytes */{len(raw)}'.encode() in head


def test_chat_media_never_serves_arbitrary_or_linked_documents(tmp_path):
    root = tmp_path/'project'
    root.mkdir()
    data = b'RIFF1234WAVE' + b'\0'*24
    (tmp_path/'outside.wav').write_bytes(data)
    (root/'sound.wav').write_bytes(data)
    (root/'fake.png').write_text('<html>fake</html>')
    (root/'active.svg').write_text('<svg/>')
    (root/'.ssh').mkdir()
    (root/'.ssh'/'private.wav').write_bytes(data)
    (root/'link.wav').hardlink_to(tmp_path/'outside.wav')
    url = '/media?project=0&path='
    assert request(url+'sound.wav', READ, project=root)[2] == data
    for name in ('%2e%2e%2foutside.wav', '%2Fetc%2Fa.wav', 'C%3A%5Coutside.wav', '.ssh/private.wav',
                 'fake.png', 'active.svg', 'link.wav', 'gone.mp3'):
        assert request(url+name, READ, project=root)[0] == 404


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
