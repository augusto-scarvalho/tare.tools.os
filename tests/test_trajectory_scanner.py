"""Tests for read-only AQA-08 trajectory pattern scanner (relay.trajectory_scanner)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from compute_plane.native_journal import NativeJournal
from relay import trajectory_scanner as ts


def _write_session(
    custody: Path,
    events: list[dict],
    *,
    session_id: str = 'sess-001',
    extra_files: dict[str, str | dict] | None = None,
) -> Path:
    custody.mkdir(parents=True, exist_ok=True)
    state = {
        'schema': 'tare.tools/native-agent/1',
        'session_id': session_id,
        'config': {'writable': {'project': ['src/app.py']}},
    }
    (custody / 'native-agent.json').write_text(json.dumps(state), encoding='utf-8')
    journal_path = custody / 'journal.jsonl'
    journal_path.touch()
    journal = NativeJournal(journal_path)
    for ev in events:
        journal.append(ev)
    for rel, content in (extra_files or {}).items():
        target = custody / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, dict):
            target.write_text(json.dumps(content), encoding='utf-8')
        else:
            target.write_text(content, encoding='utf-8')
    return custody


def _effect_pair(
    eid: str,
    name: str,
    args: dict,
    *,
    status: str = 'succeeded',
    output: dict | None = None,
    error: str | None = None,
) -> list[dict]:
    req = {
        'kind': 'effect_requested',
        'effect_id': eid,
        'tool_call': {'call_id': f'call-{eid}', 'name': name, 'arguments_json': json.dumps(args)},
    }
    res_obj: dict = {
        'effect_id': eid,
        'status': status,
        'output_json': json.dumps(output if output is not None else ({'error': error} if error else {})),
    }
    if error:
        res_obj['error'] = error
    ret = {'kind': 'effect_returned', 'result': res_obj}
    return [req, ret]


def test_clean_read_edit_verify_trajectory_has_zero_findings(tmp_path):
    sha = 'a' * 64
    events = [
        *_effect_pair('e1', 'read', {'repository': 'project', 'path': './src/app.py'},
                      output={'path': 'src/app.py', 'start': 1, 'end': 20, 'sha256': sha}),
        *_effect_pair('e2', 'edit', {'repository': 'project', 'path': 'src/app.py', 'sha256': sha},
                      output={'path': 'src/app.py', 'sha256': 'b' * 64}),
        # Creating a brand-new file with sha256=None is NOT a blind edit.
        *_effect_pair('e3', 'edit', {'repository': 'project', 'path': 'src/new.py', 'sha256': None},
                      output={'path': 'src/new.py', 'sha256': 'c' * 64}),
        *_effect_pair('e4', 'verify', {'names': ['pytest']}, output={'passed': True}),
    ]
    custody = _write_session(tmp_path / 'clean', events, session_id='clean-1')
    before_files = sorted(p.relative_to(custody).as_posix() for p in custody.rglob('*'))

    report = ts.scan_session(custody)
    after_files = sorted(p.relative_to(custody).as_posix() for p in custody.rglob('*'))

    assert before_files == after_files  # strictly read-only, zero telemetry written
    assert report['schema'] == ts.SCHEMA
    assert report['authority_granted'] is False
    assert report['evidence_only'] is True
    assert report['storage_written'] is False
    assert report['status'] == 'CLEAN'
    assert report['findings'] == []
    assert report['metrics']['mutations_succeeded'] == 2


def test_detects_blind_edit_repeat_loop_scope_refusal_and_unverified_mutation(tmp_path):
    sha = 'd' * 64
    events = [
        # Blind edit on existing file without prior read
        *_effect_pair('e1', 'edit', {'repository': 'project', 'path': 'src/app.py', 'sha256': sha},
                      status='succeeded', output={'sha256': 'e' * 64}),
        # Repeated failing identical tool call (>=3) + scope refusal (>=2)
        *_effect_pair('e2', 'edit', {'repository': 'project', 'path': '../secret.txt', 'sha256': None},
                      status='failed', error='path_not_allowed: escapes project root'),
        *_effect_pair('e3', 'edit', {'repository': 'project', 'path': '../secret.txt', 'sha256': None},
                      status='failed', error='path_not_allowed: escapes project root'),
        *_effect_pair('e4', 'edit', {'repository': 'project', 'path': '../secret.txt', 'sha256': None},
                      status='failed', error='path_not_allowed: escapes project root'),
    ]
    custody = _write_session(tmp_path / 'bad', events, session_id='bad-1')
    report = ts.scan_session(custody)
    codes = {f['code'] for f in report['findings']}
    assert report['status'] == 'FINDINGS_DETECTED'
    assert 'BLIND_EDIT_WITHOUT_READ' in codes
    assert 'REPEAT_FAILED_TOOL_LOOP' in codes
    assert 'SCOPE_REFUSAL_LOOP' in codes
    assert 'UNVERIFIED_MUTATION_TRAJECTORY' in codes


def test_detects_compaction_thrash_reread_churn_and_partial_reply_streak(tmp_path):
    sha = 'f' * 64
    events = [
        # 1 initial read + 3 covered duplicate reads -> REDUNDANT_REREAD_CHURN
        *_effect_pair('r0', 'read', {'repository': 'project', 'path': 'a.py', 'start': 1, 'end': 100},
                      output={'path': 'a.py', 'start': 1, 'end': 100, 'sha256': sha}),
        *_effect_pair('r1', 'read', {'repository': 'project', 'path': 'a.py', 'start': 1, 'end': 50},
                      output={'path': 'a.py', 'start': 1, 'end': 50, 'sha256': sha}),
        *_effect_pair('r2', 'read', {'repository': 'project', 'path': 'a.py', 'start': 10, 'end': 60},
                      output={'path': 'a.py', 'start': 10, 'end': 60, 'sha256': sha}),
        *_effect_pair('r3', 'read', {'repository': 'project', 'path': 'a.py', 'start': 20, 'end': 40},
                      output={'path': 'a.py', 'start': 20, 'end': 40, 'sha256': sha}),
        {'kind': 'context_summary_requested', 'call_id': 'cs1'},
        {'kind': 'context_summary_failed', 'call_id': 'cs1', 'reason': 'timeout'},
        {'kind': 'model_returned', 'call_id': 'm1',
         'reply': {'complete': False, 'metadata_json': json.dumps({'provider_stop_reason': 'max_tokens'})}},
        {'kind': 'model_returned', 'call_id': 'm2',
         'reply': {'complete': False, 'metadata_json': json.dumps({'provider_stop_reason': 'length'})}},
    ]
    custody = _write_session(tmp_path / 'churn', events, session_id='churn-1')
    report = ts.scan_session(custody)
    codes = {f['code'] for f in report['findings']}
    assert 'COMPACTION_THRASH' in codes
    assert 'REDUNDANT_REREAD_CHURN' in codes
    assert 'PARTIAL_REPLY_OR_MODEL_FAILURE_STREAK' in codes
    assert report['metrics']['covered_duplicate_reads'] == 3
    assert report['metrics']['max_partial_streak'] == 2


def test_composes_frugal_assurance_stalled_revisions_and_contract_oracles(tmp_path):
    finding = {'claim': 'missing edge guard', 'location': 'src/app.py:10', 'severity': 'blocking'}
    receipt_1 = {
        'started': '2026-11-30T10:00:00Z',
        'unit': {'key': 'u1', 'target_paths': ['src/app.py'], 'verifiers': ['pytest']},
        'result': {'verdict': 'NOT_REVIEWED', 'reason': 'AUDIT_REFUSED', 'applied': False,
                   'audit': {'verdict': 'REVISE', 'findings': [finding]}},
        'rungs': [{'audit': {'verdict': 'REVISE', 'findings': [finding]}}],
    }
    receipt_2 = {
        'started': '2026-11-30T10:02:00Z',
        'unit': {'key': 'u1', 'target_paths': ['src/app.py'], 'verifiers': ['pytest']},
        'result': {'verdict': 'NOT_REVIEWED', 'reason': 'AUDIT_REFUSED', 'applied': False,
                   'audit': {'verdict': 'REVISE', 'findings': [finding]}},
        'rungs': [{'audit': {'verdict': 'REVISE', 'findings': [finding]}}],
    }
    receipt_3 = {
        'started': '2026-11-30T10:05:00Z',
        'unit': {'key': 'u1', 'target_paths': ['src/app.py'], 'verifiers': ['pytest']},
        'result': {'verdict': 'APPLIED', 'applied': True, 'patch': 'patch-empty.diff',
                   'audit': {'verdict': 'ACCEPT', 'findings': []}},
        'rungs': [{'audit': {'verdict': 'ACCEPT', 'findings': []}}],
    }
    custody = _write_session(
        tmp_path / 'units-sess',
        [],
        session_id='units-1',
        extra_files={
            'units/01/receipt.json': receipt_1,
            'units/02/receipt.json': receipt_2,
            'units/03/receipt.json': receipt_3,
            'units/03/patch-empty.diff': '',
        },
    )
    report = ts.scan_session(custody)
    by_code = {f['code']: f for f in report['findings']}
    assert 'STALLED_AUDIT_REVISIONS' in by_code
    assert 'CONTRACT_ORACLE_VIOLATION' in by_code
    assert by_code['STALLED_AUDIT_REVISIONS']['evidence']['repeated_revisions'] == 1
    assert by_code['STALLED_AUDIT_REVISIONS']['evidence']['repeated_halts'] == 0


def test_cohort_scan_usage_rows_and_cli(tmp_path, capsys):
    sessions_root = tmp_path / 'storage' / 'agent-sessions'
    sha = '1' * 64
    _write_session(
        sessions_root / 's-clean',
        [
            *_effect_pair('r1', 'read', {'repository': 'project', 'path': 'a.py'},
                          output={'path': 'a.py', 'start': 1, 'end': 5, 'sha256': sha}),
            *_effect_pair('e1', 'edit', {'repository': 'project', 'path': 'a.py', 'sha256': sha},
                          output={'sha256': '2' * 64}),
            *_effect_pair('v1', 'verify', {'names': ['pytest']}, output={'passed': True}),
        ],
        session_id='s-clean',
    )
    _write_session(
        sessions_root / 's-blind',
        [
            *_effect_pair('e1', 'edit', {'repository': 'project', 'path': 'b.py', 'sha256': sha},
                          output={'sha256': '3' * 64}),
        ],
        session_id='s-blind',
    )

    cohort = ts.scan_cohort(tmp_path / 'storage')
    assert cohort['schema'] == ts.COHORT_SCHEMA
    assert cohort['authority_granted'] is False
    assert cohort['storage_written'] is False
    assert cohort['sessions_scanned'] == 2
    assert cohort['clean_sessions'] == 1
    assert cohort['flagged_sessions'] == 1
    assert cohort['pattern_counts']['BLIND_EDIT_WITHOUT_READ'] == 1
    assert cohort['pattern_counts']['UNVERIFIED_MUTATION_TRAJECTORY'] == 1

    # /usage rows for both clean and flagged sessions
    clean_rows = ts.usage_rows(sessions_root / 's-clean')
    assert len(clean_rows) == 1
    assert 'clean' in clean_rows[0]['label']

    flagged_rows = ts.usage_rows(sessions_root / 's-blind')
    assert len(flagged_rows) == 1
    assert '2 findings' in flagged_rows[0]['label']
    assert 'BLIND_EDIT_WITHOUT_READ' in flagged_rows[0]['body']

    # CLI smoke (--session --json and --cohort)
    assert ts.main(['--session', str(sessions_root / 's-blind'), '--json']) == 0
    cli_single = json.loads(capsys.readouterr().out)
    assert cli_single['session_id'] == 's-blind'

    assert ts.main(['--cohort', str(tmp_path / 'storage')]) == 0
    cli_text = capsys.readouterr().out
    assert 'BLIND_EDIT_WITHOUT_READ' in cli_text


def test_ordinary_command_does_not_satisfy_verification_while_terminal_pytest_does(tmp_path):
    sha = '7' * 64
    # read -> edit -> git status must STILL flag UNVERIFIED_MUTATION_TRAJECTORY
    events_git_status = [
        *_effect_pair('r1', 'read', {'repository': 'project', 'path': 'app.py'},
                      output={'path': 'app.py', 'start': 1, 'end': 10, 'sha256': sha}),
        *_effect_pair('e1', 'edit', {'repository': 'project', 'path': 'app.py', 'sha256': sha},
                      output={'sha256': '8' * 64}),
        *_effect_pair('c1', 'command', {'command': 'git status'}, output={'returncode': 0}),
    ]
    rep_status = ts.scan_session(_write_session(tmp_path / 'git-status', events_git_status, session_id='s-gs'))
    assert 'UNVERIFIED_MUTATION_TRAJECTORY' in {f['code'] for f in rep_status['findings']}

    # read -> edit -> terminal_start(pytest, running=True) -> terminal_read(exit_code=0) is verified!
    events_term = [
        *_effect_pair('r1', 'read', {'repository': 'project', 'path': 'app.py'},
                      output={'path': 'app.py', 'start': 1, 'end': 10, 'sha256': sha}),
        *_effect_pair('e1', 'edit', {'repository': 'project', 'path': 'app.py', 'sha256': sha},
                      output={'sha256': '9' * 64}),
        *_effect_pair('t1', 'terminal_start', {'command': 'pytest tests/test_app.py'},
                      output={'session_id': 'term-1', 'running': True}),
        *_effect_pair('t2', 'terminal_read', {'session_id': 'term-1'},
                      output={'session_id': 'term-1', 'running': False, 'exit_code': 0}),
    ]
    rep_term = ts.scan_session(_write_session(tmp_path / 'term-ok', events_term, session_id='s-term'))
    assert rep_term['status'] == 'CLEAN'
    assert rep_term['findings'] == []


def test_long_line_partial_reads_do_not_trigger_redundant_reread_churn(tmp_path):
    sha = '5' * 64
    events = [
        *_effect_pair('r1', 'read', {'repository': 'project', 'path': 'min.js', 'start': 1, 'end': 1, 'column': 1},
                      output={'path': 'min.js', 'start': 1, 'end': 1, 'sha256': sha, 'partial_line': True, 'next_column': 201}),
        *_effect_pair('r2', 'read', {'repository': 'project', 'path': 'min.js', 'start': 1, 'end': 1, 'column': 201},
                      output={'path': 'min.js', 'start': 1, 'end': 1, 'sha256': sha, 'partial_line': True, 'next_column': 401}),
        *_effect_pair('r3', 'read', {'repository': 'project', 'path': 'min.js', 'start': 1, 'end': 1, 'column': 401},
                      output={'path': 'min.js', 'start': 1, 'end': 1, 'sha256': sha, 'partial_line': True, 'next_column': 601}),
        *_effect_pair('r4', 'read', {'repository': 'project', 'path': 'min.js', 'start': 1, 'end': 1, 'column': 601},
                      output={'path': 'min.js', 'start': 1, 'end': 1, 'sha256': sha, 'partial_line': False}),
    ]
    rep = ts.scan_session(_write_session(tmp_path / 'longline', events, session_id='s-long'))
    assert 'REDUNDANT_REREAD_CHURN' not in {f['code'] for f in rep['findings']}
    assert rep['metrics']['covered_duplicate_reads'] == 0


def test_symlink_session_fails_closed(tmp_path):
    real_dir = _write_session(tmp_path / 'real', [], session_id='real-1')
    link_dir = tmp_path / 'link'
    try:
        os.symlink(real_dir, link_dir, target_is_directory=True)
    except OSError:
        pytest.skip('OS does not permit symlink creation without elevated privileges')
    with pytest.raises(ValueError, match='symlink|reparse'):
        ts.scan_session(link_dir)
