import os
from pathlib import Path
import shutil
import subprocess

import pytest

from relay.console_projects import recent_projects, remember_projects
from relay.web_projects import Projects, key
from relay.web_turns import Conversations


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path/'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    (tmp_path/'state').mkdir()
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path/'state'))
    project = tmp_path/'fixed'
    project.mkdir()
    base = tmp_path/'projects'
    base.mkdir()
    for name in ('Alpha', 'Beta', '.ssh', 'temporary-evidence', '.git'):
        (base/name).mkdir()
    (base/'Alpha'/'pyproject.toml').touch()
    return Conversations([project], [base]), base


def test_filter_create_open_share_recent_and_favorite(host, tmp_path):
    server, base = host
    picker = server.picker
    browse = dict(action='folders', base=key(base), parts=[])
    rows = picker.action(browse)
    assert [r['name'] for r in rows['entries']] == ['Alpha', 'Beta']
    assert not rows['selectable']
    assert picker.action(dict(browse, query='LPH'))['entries'][0]['tags'] == ['Python']
    picker.action(dict(browse, action='mkdir', name='New folder'))
    with pytest.raises(ValueError, match='already'):
        picker.action(dict(browse, action='mkdir', name='New folder'))
    selected = picker.action(dict(browse, action='open-project', parts=['New folder']))['selected']
    assert server.root(selected) == base/'New folder'
    assert recent_projects(picker.directory)[0] == str(base/'New folder')
    picker.action(dict(action='favorite', target=selected, enabled=True))
    remember_projects(picker.directory, [tmp_path/'private', base/'Beta'])
    again = Projects([tmp_path/'fixed'], [base])
    index = again.index()
    assert index['favorites'] == [selected] and index['recent'][0] == key(base/'Beta')
    assert 'private' not in str(index)
    assert not again.action(dict(action='favorite', target=selected, enabled=False))['favorites']
    restricted = Projects([tmp_path/'fixed'])
    assert not restricted.index()['recent']
    with pytest.raises(KeyError):
        restricted.root(selected)


def test_inaccessible_project_markers_do_not_break_a_disk_listing(host, monkeypatch):
    server, base = host
    original = Path.stat

    def restricted(path, *args, **kwargs):
        if path.parent == base/'Beta' or path == base/'Alpha'/'.git':
            raise PermissionError('Restricted folder or marker')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', restricted)
    listing = server.picker.action(dict(action='folders', base=key(base), parts=[]))
    assert {row['name']: row['tags'] for row in listing['entries']} == {'Alpha': ['Python'], 'Beta': []}


def test_broad_navigation_does_not_make_a_drive_home_or_history_selectable(host, tmp_path):
    server, base = host
    picker = Projects([tmp_path/'fixed'], [tmp_path])
    for parts in ([], ['home'], ['state'], ['projects', '.ssh'], ['projects', 'temporary-evidence']):
        with pytest.raises(ValueError):
            picker.action(dict(action='open-project', base=key(tmp_path), parts=parts))
    with pytest.raises(KeyError):
        server.root(str(tmp_path))
    with pytest.raises(KeyError):
        picker.action(dict(action='folders', base=str(tmp_path), parts=[]))


@pytest.mark.parametrize('name', ['..', '.', 'two/parts', 'C:\\Windows', '/etc', '.GIT', 'x:y', 'con', 'a.', '.env.local'])
def test_no_remote_path_or_credential_access(host, name):
    server, base = host
    for action in ('mkdir', 'folders', 'open-project'):
        with pytest.raises(ValueError):
            server.picker.action(dict(action=action, base=key(base), name=name,
                                      parts=[] if action == 'mkdir' else [name]))


def test_link_swap_cannot_turn_a_recent_project_into_an_escape(host, tmp_path):
    server, base = host
    selected = server.picker.action(dict(action='open-project', base=key(base), parts=['Beta']))['selected']
    (base/'Beta').rename(base/'Old')
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(tmp_path), str(base/'Beta'))
    else:
        (base/'Beta').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        server.root(selected)
    with pytest.raises(ValueError):
        server.picker.action(dict(action='mkdir', base=key(base), parts=['Beta'], name='outside'))
    assert not (tmp_path/'outside').exists()


def test_mkdir_reply_belongs_to_the_original_picker_view():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed to run the browser callbacks')
    script = Path(__file__).resolve().parents[1]/'relay'/'web'/'projects.js'
    subprocess.run([node, '-e', """
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const ui = {picker: {open: true}, folderHint: {}};
        const context = vm.createContext({$: id => ui[id] ??= {}});
        vm.runInContext(require('node:fs').readFileSync(process.argv[1], 'utf8'), context);
        async function create(move, fail) {
            let finish;
            context.api = () => new Promise((resolve, reject) => {
                finish = () => fail ? reject(Error('Already exists')) : resolve({});
            });
            const visits = [];
            context.browse = (root, path) => visits.push([root, ...path]);
            ui.folderHint.textContent = '';
            const pending = vm.runInContext(
                "base = 'one'; parts = ['A']; choose('mkdir', {base, parts, name: 'New'})", context);
            if (move) vm.runInContext("base = 'two'; parts = ['B']; ++folderTicket", context);
            finish();
            await pending;
            assert.deepEqual(visits, move || fail ? [] : [['one', 'A', 'New']]);
            assert.equal(ui.folderHint.textContent, fail && !move ? 'Already exists' : '');
        }
        (async () => {
            for (const move of [false, true])
                for (const fail of [false, true]) await create(move, fail);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """, str(script)], check=True, timeout=15)
