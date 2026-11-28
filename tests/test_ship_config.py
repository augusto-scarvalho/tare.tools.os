"""Offline tests for optional `.tare/ship.toml` configuration (SPEC-OS-SHIP-001 AC-10)."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from relay import ci_watch, push_preflight, ship_config


def test_absent_ship_toml_returns_empty_dict(tmp_path):
    assert ship_config.load(tmp_path) == {}
    (tmp_path / '.tare').mkdir()
    assert ship_config.load(tmp_path) == {}


def test_valid_full_ship_toml_parses_all_five_optional_sections(tmp_path):
    (tmp_path / '.tare').mkdir()
    (tmp_path / '.tare' / 'ship.toml').write_text(
        '[verify]\n'
        'command = ["npm", "test", "--"]\n\n'
        '[rerun]\n'
        'default = "merge_then_fix"\n\n'
        '[merge]\n'
        'method = "squash"\n\n'
        '[identity]\n'
        'allow = ["release-bot@example.org"]\n\n'
        '[after_merge]\n'
        'watch = ["release.yml"]\n',
        encoding='utf-8',
    )
    assert ship_config.load(tmp_path) == {
        'verify': {'command': ['npm', 'test', '--']},
        'rerun': {'default': 'merge_then_fix'},
        'merge': {'method': 'squash'},
        'identity': {'allow': ['release-bot@example.org']},
        'after_merge': {'watch': ['release.yml']},
    }


@pytest.mark.parametrize('toml_text,match', [
    ('[unknown]\nfoo = 1\n', 'unknown section'),
    ('[verify]\ncommand = ["pytest"]\nextra = true\n', 'unknown key'),
    ('[verify]\ncommand = []\n', 'must not be empty'),
    ('[verify]\ncommand = "pytest"\n', 'list of strings'),
    ('[rerun]\ndefault = "always"\n', 'strict'),
    ('[merge]\nmethod = "rebase"\n', 'rebase is never used'),
    ('[merge]\nmethod = "fast-forward"\n', 'merge.*squash'),
    ('[identity]\nallow = ["not-an-email"]\n', 'valid email'),
    ('[after_merge]\nwatch = ["../escape.yml"]\n', 'valid workflow name'),
    ('not = [valid toml', 'malformed TOML'),
])
def test_invalid_ship_toml_fails_closed(tmp_path, toml_text, match):
    (tmp_path / '.tare').mkdir()
    (tmp_path / '.tare' / 'ship.toml').write_text(toml_text, encoding='utf-8')
    with pytest.raises(ValueError, match=match):
        ship_config.load(tmp_path)


def test_symlink_ship_toml_is_rejected(tmp_path):
    outside = tmp_path / 'outside.toml'
    outside.write_text('[merge]\nmethod = "merge"\n', encoding='utf-8')
    repo = tmp_path / 'repo'
    (repo / '.tare').mkdir(parents=True)
    link = repo / '.tare' / 'ship.toml'
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip('symlinks require elevated privileges on this Windows host')
    with pytest.raises(ValueError, match='symlink'):
        ship_config.load(repo)


def test_merge_plan_honors_preferred_method_and_fails_closed_when_disallowed():
    settings = {'allow_merge_commit': True, 'allow_squash_merge': True}
    assert ci_watch.merge_plan(settings, {}, {}, {}, preferred_method='squash')['method'] == 'squash'
    assert ci_watch.merge_plan(settings, {}, {}, {}, preferred_method='merge')['method'] == 'merge'
    with pytest.raises(ValueError, match='rebase is never used'):
        ci_watch.merge_plan(settings, {}, {}, {}, preferred_method='rebase')
    no_squash = {'allow_merge_commit': True, 'allow_squash_merge': False}
    with pytest.raises(ValueError, match=r"\[merge\]\.method = 'squash' is not allowed"):
        ci_watch.merge_plan(no_squash, {}, {}, {}, preferred_method='squash')


def test_record_failure_receipt_uses_verify_command_from_ship_toml(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_CI_ALERTS', str(tmp_path / 'ci'))
    repo = tmp_path / 'repo'
    (repo / '.tare').mkdir(parents=True)
    (repo / '.tare' / 'ship.toml').write_text('[verify]\ncommand = ["npm", "test", "--"]\n', encoding='utf-8')
    log = (
        'ci\tTest\t2026-11-28T01:00:00Z FAIL src/app.test.js\n'
        'ci\tTest\t2026-11-28T01:00:01Z Tests: 1 failed, 1 total\n'
    )
    run = {'databaseId': 501, 'attempt': 1, 'conclusion': 'failure', 'workflowName': 'CI', 'headBranch': 'feat/x'}
    _, receipt = ci_watch.record_failure_receipt('acme/app', repo, run, pr=7, head_sha='abc123', log=log)
    saved = json.loads(receipt.read_text(encoding='utf-8'))
    assert saved['class'] == 'regression'
    assert saved['verification_checks'] == [['npm', 'test', '--', 'src/app.test.js']]


def test_push_preflight_cli_honors_ship_toml_identity_allow_and_rejects_bad_toml(tmp_path, capsys):
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args, email='release-bot@example.org'):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 'Bot', 'GIT_COMMITTER_NAME': 'Bot',
               'GIT_AUTHOR_EMAIL': email, 'GIT_COMMITTER_EMAIL': email}
        subprocess.run(['git', '-C', str(repo), *args], check=True, env=env, capture_output=True)

    git('init', '-q')
    (repo / 'README.md').write_text('hi\n', encoding='utf-8')
    git('add', 'README.md')
    git('commit', '-qm', 'init')

    # Without .tare/ship.toml, non-noreply email is refused.
    assert push_preflight.main(['origin', 'HEAD', '--repo', str(repo)]) == 1
    assert 'release-bot@example.org' in capsys.readouterr().err

    # Declaring the address in .tare/ship.toml [identity].allow admits it.
    (repo / '.tare').mkdir()
    (repo / '.tare' / 'ship.toml').write_text('[identity]\nallow = ["release-bot@example.org"]\n', encoding='utf-8')
    assert push_preflight.main(['origin', 'HEAD', '--repo', str(repo)]) == 0
    assert capsys.readouterr().err == ''

    # Unknown key in .tare/ship.toml fails closed.
    (repo / '.tare' / 'ship.toml').write_text('[identity]\nextra = true\n', encoding='utf-8')
    assert push_preflight.main(['origin', 'HEAD', '--repo', str(repo)]) == 1
    assert 'unknown key' in capsys.readouterr().err


def test_pull_request_applies_ship_toml_identity_allow_and_merge_method_and_rejects_unknown_key(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_CI_ALERTS', str(tmp_path / 'ci'))
    remote = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'clone', '-q', str(remote), str(repo)], check=True)

    def git(*args, email='21094776+me@users.noreply.github.com'):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 'Me', 'GIT_COMMITTER_NAME': 'Me',
               'GIT_AUTHOR_EMAIL': email, 'GIT_COMMITTER_EMAIL': email}
        subprocess.run(['git', '-C', str(repo), *args], check=True, env=env, capture_output=True)

    git('checkout', '-qb', 'main')
    (repo / 'a.txt').write_text('1\n', encoding='utf-8')
    git('add', 'a.txt')
    git('commit', '-qm', 'init')
    git('push', '-q', '-u', 'origin', 'main')
    git('checkout', '-qb', 'feat/ship')
    (repo / '.tare').mkdir()
    (repo / '.tare' / 'ship.toml').write_text(
        '[merge]\nmethod = "squash"\n[identity]\nallow = ["release-bot@example.org"]\n',
        encoding='utf-8',
    )
    git('add', '.tare/ship.toml')
    git('commit', '-qm', 'add ship config', email='release-bot@example.org')

    merge_calls = []

    def fake_gh(args, cwd):
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'acme/app'})
        if args[:1] == ['api']:
            endpoint = args[1]
            if endpoint.endswith('/branches/main'):
                return json.dumps({'protected': True})
            if endpoint.endswith('/protection'):
                return json.dumps({})
            if '/rules/branches/' in endpoint:
                return json.dumps([])
            return json.dumps({'full_name': 'acme/app', 'default_branch': 'main', 'private': False,
                               'visibility': 'public', 'allow_merge_commit': True, 'allow_squash_merge': True,
                               'allow_auto_merge': True})
        if args[:2] == ['pr', 'list']:
            return json.dumps([{'number': 12, 'url': 'https://github.com/acme/app/pull/12'}])
        if args[:2] == ['pr', 'merge']:
            merge_calls.append(args)
            return ''
        if args[:2] == ['pr', 'view']:
            return json.dumps({'mergeStateStatus': 'CLEAN'})
        raise AssertionError(args)

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)
    monkeypatch.setattr(ci_watch, 'detached', lambda *a, **kw: None)
    monkeypatch.setattr(ci_watch, 'sandbox_probe', lambda *a, **kw: 'not needed')

    outcome = ci_watch.pull_request(repo)
    assert outcome['preflight']['method'] == 'squash'
    assert any('--squash' in call for call in merge_calls)

    # An unknown key in .tare/ship.toml blocks pull_request before any push call.
    (repo / '.tare' / 'ship.toml').write_text('[merge]\nmethod = "squash"\nunknown = 1\n', encoding='utf-8')
    git('add', '.tare/ship.toml')
    git('commit', '-qm', 'invalid ship config')
    with pytest.raises(ValueError, match='Preflight refused: Invalid .tare/ship.toml: unknown key'):
        ci_watch.pull_request(repo)
