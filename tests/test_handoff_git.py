import base64
import os
import subprocess

import pytest

from relay import handoff_git as git
from relay.web_projects import Projects


def run(root, *args):
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=fixture', '-c', 'user.email=test@example.org',
                    '-c', 'core.hooksPath=', '-c', 'commit.gpgsign=false', *args],
                   check=True, capture_output=True)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path/'state'))
    projects = tmp_path/'projects'
    source, target = projects/'dashboard', projects/'clone'
    source.mkdir(parents=True)
    run(source, 'init', '-q')
    (source/'src').mkdir()
    (source/'src/index.html').write_bytes(b'Stock')
    (source/'old.txt').write_bytes(b'old')
    run(source, 'add', '.')
    run(source, 'commit', '-qm', 'Initial dashboard')
    run(projects, 'clone', '--no-local', str(source), str(target))
    run(target, 'remote', 'remove', 'origin')
    return source, target, Projects([target], [projects])


def test_delta_detached_clean_base_and_checked_files_only(pair):
    source, target, picker = pair
    (source/'src/index.html').write_bytes(b'New dashboard')
    (source/'old.txt').unlink()
    (source/'src/icon.png').write_bytes(bytes(range(256)))
    (source/'private.txt').write_bytes(b'unselected')
    (source/'.env').write_bytes(b'stay local')
    packet, choices, skipped = git.collect(source, ['src/icon.png'])
    assert {c['name'] for c in choices} == {'src/icon.png', 'private.txt'} and skipped == 1
    dest = git.worktree(picker, target, 'a'*32, packet)
    assert picker.allowed(dest) == dest
    assert (dest/'src/icon.png').read_bytes() == bytes(range(256))
    assert (dest/'src/index.html').read_bytes() == b'New dashboard'
    assert not any((dest/name).exists() for name in ['old.txt', '.env', 'private.txt'])
    assert (target/'src/index.html').read_bytes() == b'Stock' and git.changes(target) == {}
    assert git.git(dest, 'branch', '--show-current').strip() == ''
    (dest/'extra.txt').write_bytes(b'local')
    with pytest.raises(ValueError):
        git.verify(dest, packet)
    with pytest.raises(ValueError):
        git.worktree(picker, target, 'a'*32, packet)
    assert (dest/'extra.txt').read_bytes() == b'local'


@pytest.mark.parametrize('name', ['../other', 'src/../../file', '.git/config', 'x/.env.local', 'SRC/new',
                                   'old.TXT', 'old.txt/child', 'CON', 'a:b', r'..\file', 'GIT~1/config'])
def test_unsafe_and_colliding_delta_refused_before_checkout(pair, name):
    source, target, picker = pair
    packet, *_ = git.collect(source, [])
    packet['files'].append(dict(name=name, kind='new', data='', executable=False))
    with pytest.raises(ValueError):
        git.worktree(picker, target, 'c'*32, packet)
    assert not (target.parent/'_worktrees').exists()


def test_dirty_receiver_and_wrong_base_or_origin_are_never_overwritten(pair):
    source, target, picker = pair
    packet, *_ = git.collect(source, [])
    (target/'old.txt').write_text('owner')
    with pytest.raises(ValueError, match='clean'):
        git.worktree(picker, target, 'c'*32, packet)
    assert (target/'old.txt').read_text() == 'owner'
    run(target, 'commit', '-am', 'Local work')
    with pytest.raises(ValueError, match='HEAD'):
        git.worktree(picker, target, 'c'*32, packet)
    run(source, 'remote', 'add', 'origin', 'https://any:private@example.org/repo.git')
    changed = git.repository(source)
    assert changed['origin'] != packet['repo']['origin'] and 'private' not in str(changed)


def test_no_private_payload_or_linked_asset(pair):
    source, target, picker = pair
    (source/'src/index.html').write_text('api_key=private-placeholder')
    with pytest.raises(ValueError, match='credential'):
        git.collect(source, [])
    (source/'src/index.html').write_bytes(b'Stock')
    os.link(source/'old.txt', source/'new.txt')
    with pytest.raises(ValueError, match='protected'):
        git.collect(source, ['new.txt'])
    packet, *_ = git.collect(source, [])
    packet['files'].append(dict(name='leak', kind='new', executable=False,
                                data=base64.b64encode(b'password=secret-value').decode()))
    with pytest.raises(ValueError, match='credential'):
        git.worktree(picker, target, 'a'*32, packet)


def test_script_edits_keep_the_unix_executable_bit(pair):
    source, _, _ = pair
    script = source/'build.sh'
    script.write_bytes(b'echo hello\n')
    script.chmod(0o755)
    run(source, 'add', '--chmod=+x', 'build.sh')
    run(source, 'commit', '-qm', 'Executable script')
    script.write_bytes(b'echo ready\n')
    packet, *_ = git.collect(source, [])
    assert packet['files'][0]['executable'] is True


def test_crlf_checkout_uses_git_line_endings_without_importing_filters(pair, tmp_path, monkeypatch):
    source, _, picker = pair
    home = tmp_path/'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    (home/'.gitconfig').write_text('[core]\n\tautocrlf = true\n[filter "fixture"]\n\tclean = false\n')
    (source/'script.sh').write_bytes(b'echo first\n')
    run(source, 'add', 'script.sh')
    run(source, 'commit', '-qm', 'Script')
    target = source.parent/'windows'
    run(source.parent, 'clone', '--no-local', str(source), str(target))
    run(target, 'remote', 'remove', 'origin')
    script = target/'script.sh'
    assert script.read_bytes() == b'echo first\r\n'
    os.utime(script, (1722300000, 1722300000))  # Force Git to compare contents.
    assert git.changes(target) == {}
    packet, *_ = git.collect(source, [])
    dest = git.worktree(picker, target, 'd'*32, packet)
    assert (dest/'script.sh').read_bytes() == script.read_bytes()
    script.write_bytes(b'echo local\r\n')
    with pytest.raises(ValueError, match='clean'):
        git.validate(target, packet)
