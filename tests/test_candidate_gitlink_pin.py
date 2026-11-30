"""Real-Git tests for moving an existing submodule gitlink (mode 160000) through a Tare candidate (#20)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from relay import challenger_workspace as cw
from relay import conversation_review, conversation_tasks, work_units


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        [
            'git',
            '-c', 'user.name=Test User',
            '-c', 'user.email=test@example.invalid',
            '-c', 'protocol.file.allow=always',
            '-c', 'core.hooksPath=',
            '-c', 'commit.gpgsign=false',
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_repo_with_submodule(tmp_path: Path):
    sub_origin = tmp_path / 'sub_origin'
    sub_origin.mkdir()
    _git(sub_origin, 'init')
    (sub_origin / 'lib.py').write_text('VERSION = 1\n', encoding='utf-8')
    _git(sub_origin, 'add', '.')
    _git(sub_origin, 'commit', '-m', 'sub v1')
    sha1 = _git(sub_origin, 'rev-parse', 'HEAD')

    (sub_origin / 'lib.py').write_text('VERSION = 2\n', encoding='utf-8')
    _git(sub_origin, 'add', '.')
    _git(sub_origin, 'commit', '-m', 'sub v2')
    sha2 = _git(sub_origin, 'rev-parse', 'HEAD')

    (sub_origin / 'lib.py').write_text('VERSION = 3\n', encoding='utf-8')
    _git(sub_origin, 'add', '.')
    _git(sub_origin, 'commit', '-m', 'sub v3')
    sha3 = _git(sub_origin, 'rev-parse', 'HEAD')

    parent = tmp_path / 'parent'
    parent.mkdir()
    _git(parent, 'init')
    (parent / 'README.md').write_text(f'pin={sha1[:7]}\n', encoding='utf-8')
    (parent / 'src').mkdir()
    (parent / 'src' / 'app.py').write_text('x = 1\n', encoding='utf-8')
    _git(parent, 'submodule', 'add', str(sub_origin), 'satellites/sub')
    _git(parent / 'satellites/sub', 'checkout', '--detach', sha1)
    _git(parent, 'add', '.')
    _git(parent, 'commit', '-m', 'initial parent at sha1')
    base = _git(parent, 'rev-parse', 'HEAD')
    return parent, sub_origin, base, sha1, sha2, sha3


def test_gitlink_pin_strict_equality():
    sha = 'a' * 40
    pin = cw.GitlinkPin(sha)
    assert isinstance(pin, bytes)
    assert pin.commit == sha
    assert pin == cw.GitlinkPin(sha)
    assert pin != f'gitlink {sha}\n'.encode('ascii')
    with pytest.raises(ValueError, match='Invalid gitlink commit OID'):
        cw.GitlinkPin('not-a-sha')


def test_admit_plan_and_source_state_accept_gitlink_and_still_reject_plain_dirs(tmp_path):
    parent, _sub, _base, sha1, _sha2, _sha3 = _make_repo_with_submodule(tmp_path)
    config = {'repositories': {'project': str(parent)}, 'verifiers': {}}

    # source_state accepts a tracked gitlink pin and hashes it explicitly as gitlink:<sha>
    state = conversation_tasks.source_state(config, {'project': ['satellites/sub', 'README.md']})
    assert state['project:satellites/sub'] == f'gitlink:{sha1}'
    assert isinstance(state['project:README.md'], str) and len(state['project:README.md']) == 64

    # Ordinary directory is still refused by source_state
    with pytest.raises(ValueError, match='Plan literal files, not entire directories'):
        conversation_tasks.source_state(config, {'project': ['src']})

    # task_plan accepts a submodule gitlink target_path alongside regular files
    custody = tmp_path / 'custody'
    planning_dir = custody / 'planning'
    planning_dir.mkdir(parents=True)
    artifact = planning_dir / 'plan.json'
    plan = {
        'criteria': ['bump'],
        'tasks': [{
            'key': 'bump-sub',
            'title': 'Bump satellite pin',
            'repository': 'project',
            'target_paths': ['satellites/sub', 'README.md'],
            'criteria': ['bump'],
        }],
    }
    artifact.write_text(json.dumps({'payload': plan}), encoding='utf-8')
    task = {'id': 't1', 'intent': 'deliver', 'objective': 'Bump satellite', 'stage': 'PENDING', 'criteria': ['bump']}
    conversation_tasks.task_plan(custody, config, task, {'artifact': str(artifact)})
    assert task['stage'] == 'PLANNED'
    assert task['plan']['unit']['target_paths'] == ['satellites/sub', 'README.md']

    # Ordinary directory is STILL refused by task_plan
    bad_artifact = planning_dir / 'bad_plan.json'
    bad_plan = {
        'criteria': ['bump'],
        'tasks': [{
            'key': 'bad-dir',
            'title': 'Edit whole dir',
            'repository': 'project',
            'target_paths': ['src'],
            'criteria': ['bump'],
        }],
    }
    bad_artifact.write_text(json.dumps({'payload': bad_plan}), encoding='utf-8')
    bad_task = dict(task, stage='PENDING')
    with pytest.raises(ValueError, match='Name literal target files, not entire directories: src'):
        conversation_tasks.task_plan(custody, config, bad_task, {'artifact': str(bad_artifact)})


def test_candidate_moves_initialized_gitlink_pin_reviews_and_applies_cleanly(tmp_path):
    parent, _sub, _base, sha1, sha2, _sha3 = _make_repo_with_submodule(tmp_path)
    wt = tmp_path / 'candidate_wt'
    snap_base = cw.snapshot(parent, wt)

    # Implementer bumps submodule pin inside candidate worktree + updates README.md
    _git(wt / 'satellites/sub', 'checkout', '--detach', sha2)
    (wt / 'README.md').write_text(f'pin={sha2[:7]}\n', encoding='utf-8')

    changed = work_units.changed_files(wt, snap_base)
    assert set(changed) == {'satellites/sub', 'README.md'}
    assert isinstance(changed['satellites/sub'], cw.GitlinkPin)
    assert changed['satellites/sub'].commit == sha2

    # Review satellite_context recognizes the candidate's intentional pin move without downgrading ACCEPT.
    config = {'repositories': {'project': str(parent)}}
    unit = {'repository': 'project', 'target_paths': ['satellites/sub', 'README.md']}
    sat_ctx = conversation_review.satellite_context(config, unit, wt, changed=changed)
    assert sat_ctx['remaining'] == []
    assert sat_ctx['sources'][0]['commit'] == sha2
    assert sat_ctx['sources'][0]['previous_commit'] == sha1

    # Out-of-scope refusal if gitlink is not writable
    status_out, names_out = work_units.apply(parent, wt, snap_base, changed, ['README.md'])
    assert status_out == 'OUTSIDE' and names_out == ['satellites/sub']

    # In-scope apply moves BOTH parent index gitlink AND checked-out submodule HEAD + README.md
    status, applied = work_units.apply(parent, wt, snap_base, changed, ['satellites/sub', 'README.md'])
    assert status == 'APPLIED'
    assert applied == ['README.md', 'satellites/sub']
    assert cw.index_gitlink_commit(parent, 'satellites/sub') == sha2
    assert _git(parent / 'satellites/sub', 'rev-parse', 'HEAD') == sha2
    assert (parent / 'README.md').read_text(encoding='utf-8') == f'pin={sha2[:7]}\n'


def test_candidate_moves_uninitialized_gitlink_via_cacheinfo(tmp_path):
    parent, _sub, base, _sha1, sha2, _sha3 = _make_repo_with_submodule(tmp_path)
    # Create a separate uninitialized parent worktree (empty satellites/sub dir)
    uninit_parent = tmp_path / 'uninit_parent'
    _git(parent, 'worktree', 'add', '--detach', str(uninit_parent), base)
    assert (uninit_parent / 'satellites/sub').is_dir()
    assert list((uninit_parent / 'satellites/sub').iterdir()) == []

    wt = tmp_path / 'candidate_uninit'
    snap_base = cw.snapshot(uninit_parent, wt)
    _git(wt, 'update-index', '--cacheinfo', f'160000,{sha2},satellites/sub')

    changed = work_units.changed_files(wt, snap_base)
    assert set(changed) == {'satellites/sub'}
    assert isinstance(changed['satellites/sub'], cw.GitlinkPin)
    assert changed['satellites/sub'].commit == sha2

    status, applied = work_units.apply(uninit_parent, wt, snap_base, changed, ['satellites/sub'])
    assert status == 'APPLIED' and applied == ['satellites/sub']
    assert cw.index_gitlink_commit(uninit_parent, 'satellites/sub') == sha2
    # Empty uninitialized dir stays empty (no network fetch or corruption)
    assert list((uninit_parent / 'satellites/sub').iterdir()) == []


def test_dirty_submodule_and_conflicts_and_gitlink_removal_fail_closed(tmp_path):
    parent, _sub, _base, sha1, sha2, sha3 = _make_repo_with_submodule(tmp_path)
    wt = tmp_path / 'candidate_wt'
    snap_base = cw.snapshot(parent, wt)

    # 1. Dirty edit inside the submodule is still refused as its own project experiment.
    (wt / 'satellites/sub' / 'lib.py').write_text('DIRTY = True\n', encoding='utf-8')
    with pytest.raises(ValueError, match='A changed submodule needs its own project experiment'):
        work_units.changed_files(wt, snap_base)

    # Restore clean submodule and move pin cleanly to sha2
    _git(wt / 'satellites/sub', 'checkout', '--', 'lib.py')
    _git(wt / 'satellites/sub', 'checkout', '--detach', sha2)
    (wt / 'README.md').write_text(f'pin={sha2[:7]}\n', encoding='utf-8')
    changed = work_units.changed_files(wt, snap_base)

    # 2. If parent moved submodule pin to sha3 concurrently, apply refuses with CONFLICT atomically.
    _git(parent / 'satellites/sub', 'checkout', '--detach', sha3)
    status, conflicts = work_units.apply(parent, wt, snap_base, changed, ['satellites/sub', 'README.md'])
    assert status == 'CONFLICT'
    assert conflicts == ['satellites/sub']
    # README.md was NOT partially written on conflict!
    assert (parent / 'README.md').read_text(encoding='utf-8') == f'pin={sha1[:7]}\n'

    # 3. Replacing a gitlink with a regular file fails closed.
    _git(wt, 'rm', '-f', 'satellites/sub')
    (wt / 'satellites/sub').write_text('not a submodule\n', encoding='utf-8')
    with pytest.raises(ValueError, match='Replacing a submodule gitlink with a file is not supported'):
        work_units.changed_files(wt, snap_base)


def test_snapshot_preserves_uncommitted_pin_and_staged_deletion_triggers_conflict(tmp_path):
    parent, _sub, _base, sha1, sha2, sha3 = _make_repo_with_submodule(tmp_path)

    # 1. Uncommitted A->B pin move in parent is preserved cleanly in snapshot worktree (no rollback to A).
    _git(parent / 'satellites/sub', 'checkout', '--detach', sha2)
    wt = tmp_path / 'wt_from_dirty_pin'
    snap_base = cw.snapshot(parent, wt)
    assert _git(wt / 'satellites/sub', 'rev-parse', 'HEAD') == sha2
    assert work_units.changed_files(wt, snap_base) == {}

    # Move candidate further to sha3 + edit README.md
    _git(wt / 'satellites/sub', 'checkout', '--detach', sha3)
    (wt / 'README.md').write_text(f'pin={sha3[:7]}\n', encoding='utf-8')
    changed = work_units.changed_files(wt, snap_base)
    assert changed['satellites/sub'] == cw.GitlinkPin(sha3)

    # 2. If operator ran `git rm --cached satellites/sub` in parent, conflict check MUST refuse BEFORE writing README.md.
    _git(parent, 'rm', '--cached', 'satellites/sub')
    assert cw.current_gitlink_pin(parent, 'satellites/sub') == (False, None)
    status, conflicts = work_units.apply(parent, wt, snap_base, changed, ['satellites/sub', 'README.md'])
    assert status == 'CONFLICT'
    assert conflicts == ['satellites/sub']
    assert (parent / 'README.md').read_text(encoding='utf-8') == f'pin={sha1[:7]}\n'

    # And staged deletion inside candidate worktree fails closed in changed_files().
    _git(wt, 'rm', '--cached', 'satellites/sub')
    with pytest.raises(ValueError, match='Removing a submodule gitlink is not supported'):
        work_units.changed_files(wt, snap_base)


def test_review_edit_snapshot_records_gitlink_transition_without_opening_dir(tmp_path):
    parent, _sub, _base, sha1, sha2, _sha3 = _make_repo_with_submodule(tmp_path)
    custody = tmp_path / 'custody'
    custody.mkdir()
    changed = {
        'satellites/sub': cw.GitlinkPin(sha2),
        'README.md': f'pin={sha2[:7]}\n'.encode('utf-8'),
    }
    edits = work_units._record_review_edits(custody, parent, 'project', 'eff-1', changed)
    assert len(edits) == 2
    pin_edit = next(e for e in edits if e['path'] == 'satellites/sub')
    assert pin_edit['gitlink_commit'] == sha2
    assert pin_edit['deleted'] is False
    assert (custody / 'review').is_dir()
