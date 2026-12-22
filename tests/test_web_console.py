"""Exercise the public web entry and HTTP parser without a network or provider."""
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from relay import console_demand, native_installation, relay_mesh, web_console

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
                              start=lambda root, data: {'id': 'test'}, live=lambda root: {})
    server = SimpleNamespace(console=console, token='token', domain='device.test.ts.net', login='owner@example.org',
                             nodes=[], origins=['https://backup.test.ts.net:8443'],
                             streams=threading.BoundedSemaphore(1))
    web_console.Handler(client, ('127.0.0.1', 42), server)
    head, content = sent.getvalue().split(b'\r\n\r\n', 1)
    return int(head.split()[1]), head, content


def test_web_listener_can_queue_a_cold_page_load():
    # Serve may forward all uncached assets before the listener accepts the first one.
    assert web_console.Server.request_queue_size >= len(web_console.STATIC)


def test_only_an_authenticated_health_probe_is_readable_from_the_configured_peer():
    origin = 'Origin: https://backup.test.ts.net:8443'
    header = b'Access-Control-Allow-Origin: https://backup.test.ts.net:8443'
    assert header in request('/web-info', READ+[origin])[1]
    assert b'https://backup.test.ts.net:8443/web-info' in request('/sw.js', READ)[1]
    for headers in (READ, READ+[origin, origin], READ+[origin+'.other'], READ[:-1]+[origin]):
        assert b'Access-Control-Allow-Origin' not in request('/web-info', headers)[1]
    for path in ['/bootstrap', '/nodes', '/']:
        assert b'Access-Control-Allow-Origin' not in request(path, READ+[origin])[1]


def test_service_worker_redirects_only_failed_home_navigations_to_verified_peers():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the Web service worker')
    module = Path(web_console.__file__).parent/'web'/'sw.js'
    setup = r"""
        const assert = require('node:assert/strict'), handlers = {}, probes = [];
        global.self = {location:new URL('https://primary.test.ts.net/sw.js'),
            addEventListener: (name, cb) => handlers[name] = cb};
        const backup = 'https://backup.test.ts.net:8443';
        global.caches = {open: async () => ({match: async () => ({json: async () =>
            ['https://other.test2.ts.net', 'http://plain.test.ts.net', 'https://wrong.test.ts.net', backup]})})};
        let status = 403;
        global.fetch = async request => {
            if (typeof request !== 'string') return {status};
            probes.push(request);
            return {ok:true, json:async () => ({service:request.startsWith(backup) ? 'tare-web' : 'unknown', version:1})};
        };
        global.Response = {redirect: (url, status) => ({url, status})};
    """
    checks = r"""
        function navigate(path, method='GET') {
            let result;
            handlers.fetch({request:{mode:'navigate',method,url:self.location.origin+path},
                respondWith: task => result = task});
            return result;
        }
        (async () => {
            assert.equal((await navigate('/')).status, 403);
            status = 502;
            assert.equal(navigate('/action','POST'), undefined);
            assert.equal(navigate('/?alternate=1'), undefined);
            assert.equal(navigate('/bootstrap'), undefined);
            assert.deepEqual(probes, []);
            assert.deepEqual(await navigate('/'), {url:backup+'/?alternate=1', status:302});
            assert.deepEqual(probes, ['https://wrong.test.ts.net/web-info',backup+'/web-info']);
        })().catch(error => {console.error(error); process.exitCode = 1;});
    """
    subprocess.run([node, '-'], input=(setup+module.read_text('utf-8')+checks).encode(), check=True, timeout=25)


def test_late_standby_is_discovered_in_the_open_tab_even_after_a_slow_offline_reply():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the Web conversation controls')
    web = Path(web_console.__file__).parent/'web'
    setup = r"""
        const assert = require('node:assert/strict');
        global.window = {};
        global.self = {location:new URL('https://primary.test.ts.net/sw.js'), addEventListener() {}};
        global.document = {getElementById: () => ({})};
        global.fetch = () => new Promise(() => {}); // Leave the initial bootstrap pending.
        const backup = 'https://backup.test.ts.net:8443';
        let saved;
        global.Response = class {constructor(raw) {this.raw = raw;} json() {return JSON.parse(this.raw);}};
        global.caches = {open: async () => ({
            match: async key => key === '/alternate-origins' ? saved : undefined,
            put: async (key,value) => {assert.equal(key, '/alternate-origins'); saved = value;}
        })};
    """
    checks = r"""
        (async () => {
            const offline = {ok:true, json:async () => [{status:'offline'}]};
            global.fetch = async () => offline;
            await api('nodes');
            assert.equal(await alternate(), undefined);
            let release;
            global.fetch = () => new Promise(resolve => release = resolve);
            const slow = api('nodes');
            const ready = [{status:'ready', url:backup+'/', os:'Linux'}, {status:'offline', url:'https://old.test.ts.net/'}];
            global.fetch = async () => ({ok:true, json:async () => ready});
            assert.deepEqual(await api('nodes'), ready);
            release(offline);
            await slow;
            assert.deepEqual(saved.json(), [backup]);
            global.fetch = async url => {
                assert.equal(url, backup+'/web-info');
                return {ok:true,json:async () => ({service:'tare-web', version:1})};
            };
            assert.equal(await alternate(new URL(backup).host), backup);
            global.caches.open = async () => {throw Error('storage disabled');};
            global.fetch = async () => offline;
            assert.deepEqual(await api('nodes'), await offline.json());
        })().catch(error => {console.error(error); process.exitCode = 1;});
    """
    code = setup + (web/'app.js').read_text('utf-8') + (web/'sw.js').read_text('utf-8') + checks
    subprocess.run([node, '-'], input=code.encode(), check=True, timeout=25)


def test_idle_stream_reports_only_selected_chat_saves(tmp_path, monkeypatch):
    root = tmp_path/'project'
    root.mkdir()
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path/'storage'))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', tmp_path/'control')

    def save(identity=None, revision=0, prompt=''):
        snapshot = dict(interface_mode='assistant', assistant_history=[],
                        selection=dict(root=str(root), prompt=prompt))
        return console_demand.save(identity, revision, root, relay_mesh.RELAY_ROOT, 'draft_saved', snapshot)['id']

    selected = save()
    other = save()
    steps = iter([lambda: None, lambda: save(other, 1), lambda: save(selected, 1, 'private draft'),
                  lambda: None, lambda: save(selected, 2)])

    def advance(_):
        step = next(steps, None)
        if step is None:
            raise ConnectionResetError()
        step()

    monkeypatch.setattr(web_console, 'time', SimpleNamespace(sleep=advance))
    url = '/events?project=0&id='+selected
    assert request(url, READ, project=tmp_path)[0] == 409
    status, _, body = request(url, READ, project=root)
    assert status == 200
    assert body == b'data: {}\n\n'+2*b'event: checkpoint\ndata: {}\n\n'


def test_idle_web_follows_terminal_checkpoints_without_sending_or_losing_drafts():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the Web conversation controls')
    module = Path(web_console.__file__).parent/'web'/'app.js'
    setup = r"""
        const assert = require('node:assert/strict');
        const elements = {};
        global.window = global.sessionStorage = {setItem() {}};
        global.document = {getElementById: name => elements[name] ??= {close() {}, files: [], value: ''}};
        global.fetch = () => new Promise(() => {}); // Leave the initial bootstrap pending.
        global.EventSource = class {
            constructor(url) { this.url = url; }
            close() { this.closed = true; }
            addEventListener(name, cb) { this[name] = cb; }
        };
    """
    checks = r"""
        (async () => {
            const settle = () => new Promise(resolve => setImmediate(resolve));
            const first = 'a'.repeat(32), second = 'b'.repeat(32);
            config = {projects: {p:'Demo'}, locations: {p:'/demo'}};
            drawer = drawList = showFiles = () => {};
            render = () => controls();
            let saved = {revision: 1}, actions = 0, reads = 0;
            api = async path => {
                if (path.startsWith('chat?')) { reads++; return saved; }
                if (!path.startsWith('list?')) actions++;
                return {rows:[]};
            };
            openChat(first, 'p');
            const old = events;
            openChat(second);
            assert.ok(old.closed);
            assert.equal(events.url, '/events?project=p&id=' + second);
            events.onmessage({data:'{}'});
            await settle();
            $('prompt').value = 'Local follow-up';
            const initial = reads;
            old.checkpoint();
            await settle();
            assert.equal(reads, initial);
            for (const update of [{pending:true, continuity:'BUSY'}, {messages:['answer']},
                                  {terminalDraft:true}, {terminalDraft:false}]) {
                saved = {revision: saved.revision + 1, ...update};
                events.checkpoint();
                await settle();
                assert.deepEqual(chat, saved);
                assert.equal($('send').disabled, !!(update.pending || update.terminalDraft));
                assert.equal($('prompt').value, 'Local follow-up');
            }
            assert.equal(actions, 0);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    subprocess.run([node, '-'], input=(setup+module.read_text('utf-8')+checks).encode(), check=True, timeout=20)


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
