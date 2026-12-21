"""Project views use the same text and Git receipts as the console."""
import os

import pytest

from relay import web_files
from test_files_pane import repo  # noqa: F401


def test_tree_text_binary_and_context(repo):
    (repo/'src'/'secret.pem').write_text('secret')
    (repo/'src'/'image.bin').write_bytes(b'\0\0')
    entries = web_files.view(repo, dict(action='tree', parts=['src']))['entries']
    assert [r['name'] for r in entries] == ['a.py', 'image.bin']
    assert web_files.view(repo, dict(action='preview', parts=['src', 'a.py']))['text'] == 'a = 1\n'
    assert 'Binary file' in web_files.view(repo, dict(action='preview', parts=['src', 'image.bin']))['text']
    assert web_files.references(repo, [['src', 'a.py']]*2) == ['src/a.py']
    with pytest.raises(ValueError, match='16'):
        web_files.references(repo, [['src', 'a.py']]*17)


def test_changes_include_staged_untracked_and_deleted_and_filter_hidden(repo):
    from test_files_pane import git
    (repo/'src'/'a.py').write_text('a = 2\n')
    git(repo, 'add', 'src/a.py')
    (repo/'b.py').unlink()
    (repo/'new.txt').write_text('Hello')
    (repo/'.env').write_text('private')
    status = web_files.view(repo, dict(action='changes'))
    assert {r['name']: r['mark'] for r in status['entries']} == {'b.py': 'D', 'src/a.py': 'M', 'new.txt': 'U'}
    for name, expected in [('b.py', '-b = 1'), ('src/a.py', '+a = 2'), ('new.txt', 'Hello')]:
        assert expected in web_files.view(repo, dict(action='diff', parts=name.split('/')))['text']


def test_outside_names_and_links_denied_at_read_and_again_at_send(repo, tmp_path):
    outside = tmp_path/'outside'
    outside.mkdir()
    (outside/'outside.txt').write_text('private')
    link = repo/'via'
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    for parts in (['..', 'outside.txt'], ['.git', 'config'], ['via', 'outside.txt'], ['.env'], ['b.py:stream']):
        for action in ('tree', 'preview', 'diff'):
            with pytest.raises(ValueError):
                web_files.view(repo, dict(action=action, parts=parts))
        with pytest.raises(ValueError):
            web_files.references(repo, [parts])
    assert 'via' not in [r['name'] for r in web_files.view(repo, dict(action='tree', parts=[]))['entries']]
