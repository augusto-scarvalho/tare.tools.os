"""Offline tests for AQA-05 / DEC-03 / MEM-02 review boundary receipts and compact verifiable handoff indexes."""
import hashlib
import json
from pathlib import Path

from compute_plane.native_journal import NativeJournal, save_json
from relay import conversation_review, native_agent, review_handoff, trajectory_scanner, turn_engine


def test_excerpt_head_tail_preserves_opening_and_closing_caveats_within_limit():
    short = 'All checks passed.'
    ex_short = review_handoff.excerpt_head_tail(short, limit=2000)
    assert ex_short == {'text': short, 'truncated': False, 'full_chars': len(short), 'omitted_chars': 0}

    opening = 'OPENING CONSTRAINT: keep API stable.\n'
    closing = '\nLIMITATION: skipped slow test in relay/app.py:42 due to sandbox.'
    full = opening + ('filler line\n' * 300) + closing
    assert len(full) > 2000
    ex = review_handoff.excerpt_head_tail(full, limit=2000)
    assert ex['truncated'] is True
    assert ex['full_chars'] == len(full)
    assert ex['omitted_chars'] > 0
    assert len(ex['text']) <= 2000
    assert 'OPENING CONSTRAINT: keep API stable.' in ex['text']
    assert 'LIMITATION: skipped slow test in relay/app.py:42' in ex['text']
    assert 'chars omitted' in ex['text']

    # Tiny limits stay bounded without raising.
    assert review_handoff.excerpt_head_tail(full, limit=0)['text'] == ''
    assert len(review_handoff.excerpt_head_tail(full, limit=32)['text']) == 32


def test_implementer_report_handoff_and_unit_handoff_index_separate_host_facts_from_claims(tmp_path):
    custody = tmp_path / 'custody'
    job = custody / 'units' / 'u1'
    sess = job / 'session-1'
    sess.mkdir(parents=True)

    full_report = (
        'Summary: updated handler.\n'
        + ('detail line\n' * 250)
        + '\nCAVEAT: not verified on Linux; see relay/handler.py:88.'
    )
    outcome_path = sess / 'outcome.json'
    save_json(outcome_path, {'status': 'PROPOSED', 'output': full_report})
    patch_path = job / 'patch-1.diff'
    patch_path.write_bytes(b'diff --git a/relay/handler.py b/relay/handler.py\n')

    handoff = review_handoff.implementer_report_handoff(
        full_report, session_path=sess, custody_root=custody, limit=2000,
    )
    assert handoff['truncated'] is True
    assert len(handoff['text']) <= 2000
    assert 'Summary: updated handler.' in handoff['text']
    assert 'CAVEAT: not verified on Linux; see relay/handler.py:88.' in handoff['text']
    assert handoff['full_chars'] == len(full_report)
    assert handoff['omitted_chars'] > 0
    assert handoff['full_report_sha256'] == hashlib.sha256(full_report.encode('utf-8')).hexdigest()
    assert handoff['full_report_ref'] == {
        'path': 'units/u1/session-1/outcome.json',
        'field': 'output',
        'sha256': hashlib.sha256(outcome_path.read_bytes()).hexdigest(),
    }

    unit_result = {
        'verdict': 'VERIFIED',
        'reason': None,
        'route': 'mid-route',
        'files': ['relay/handler.py'],
        'checks_before': {'pytest': {'passed': True, 'output': 'x' * 5000}},
        'checks_after': {'pytest': {'passed': True, 'returncode': 0, 'output': 'y' * 5000}},
        'candidate': {'patch': str(patch_path), 'sha256': hashlib.sha256(patch_path.read_bytes()).hexdigest()},
        'implementer_report': handoff,
        'agent_signals': [{'kind': 'note'}],
    }
    idx = review_handoff.unit_handoff_index(unit_result, job=job, custody_root=custody)
    assert idx['schema'] == review_handoff.UNIT_HANDOFF_SCHEMA
    assert idx['authority'] == 'host_facts_only'
    assert idx['claims_are_not_approval'] is True
    assert idx['host_facts']['verdict'] == 'VERIFIED'
    assert idx['host_facts']['changed_files'] == ['relay/handler.py']
    assert idx['host_facts']['patch_path'] == 'units/u1/patch-1.diff'
    assert 'output' not in idx['host_facts']['checks_after']['pytest']
    assert idx['unverified_claims']['has_implementer_report'] is True
    assert idx['unverified_claims']['report_truncated'] is True
    assert idx['unverified_claims']['full_report_ref'] == handoff['full_report_ref']
    assert idx['unverified_claims']['agent_signals_count'] == 1


def test_build_compact_review_request_deduplicates_criteria_and_externalizes_oversized_sections(tmp_path):
    # 1. Small inline control case: no external attachments, all small sections preserved inline.
    small_dir = tmp_path / 'small'
    small_dir.mkdir()
    small_req = {
        'objective': 'Fix bug',
        'criteria': ['Keep behavior'],
        'unit': {'title': 'u', 'criteria': ['Keep behavior'], 'target_paths': ['a.py']},
        'changed_files': ['a.py'],
        'source_references_to_read': [{'repository': 'candidate', 'path': 'a.py', 'sha256': 'a' * 64}],
        'host_verification': {
            'before': {'pytest': 'ok'},
            'after': {'pytest': 'ok'},
            'observed_named_checks': [{'name': 'pytest', 'status': 'succeeded', 'output': '1 passed'}],
        },
        'operator_execution_controls': {
            'call_override': None,
            'metered_worker_history': [],
            'explicit_host_recoveries': [],
            'cumulative_accounting': {'journals': []},
        },
    }
    compacted_small, ext_small = review_handoff.build_compact_review_request(
        small_dir,
        small_req,
        raw_user_messages=[{'message_id': 'm1', 'text': 'Fix bug cleanly.', 'record_sha256': 'b' * 64}],
    )
    assert ext_small == []
    assert 'criteria' not in compacted_small['unit']
    assert compacted_small['criteria'] == ['Keep behavior']
    assert isinstance(compacted_small['host_verification']['observed_named_checks'], list)
    assert isinstance(compacted_small['operator_execution_controls']['metered_worker_history'], list)
    assert compacted_small['handoff_index']['isolation'] == {
        'implementer_transcript_included': False,
        'implementer_report_included': False,
    }

    # 2. Oversized real-world packet: heavy sections externalized into review:*, gui_checks stays inline.
    big_dir = tmp_path / 'big'
    big_dir.mkdir()
    criteria = [f'Criterion {i}: preserve invariant {i} across all paths.' for i in range(40)]
    long_msg = (
        'OPENING REQUIREMENT: never break backwards compatibility.\n'
        + ('background sentence\n' * 250)
        + '\nFINAL REQUIREMENT: verify CLI exit code 0.'
    )
    big_req = {
        'objective': 'Ship compaction',
        'criteria': criteria,
        'latest_user_instruction': long_msg[-4000:],
        'recent_user_instructions': [{'message_id': 'm-long', 'text': long_msg[-2000:], 'text_truncated': True, 'record_sha256': 'e' * 64}],
        'unit': {
            'title': 'big-unit',
            'criteria': list(criteria),
            'target_paths': ['a.py'],
            'review_feedback': [{'round': i, 'summary': 'feedback ' * 40} for i in range(10)],
        },
        'changed_files': ['a.py'],
        'source_references_to_read': [{'repository': 'candidate', 'path': 'a.py', 'sha256': 'a' * 64}],
        'host_verification': {
            'before': {'pytest': 'before log ' * 250},
            'after': {'pytest': 'after log ' * 250},
            'observed_named_checks': [
                {'name': 'pytest', 'status': 'succeeded', 'output': f'run {i}: ' + ('x' * 300)}
                for i in range(12)
            ],
            'gui_checks': {'visual-review': {'artifacts': [{'repository': 'review', 'path': 'gui-artifacts/a.png'}]}},
        },
        'operator_execution_controls': {
            'call_override': {'total_calls': 120},
            'configured_role_routes': {'implementer': ['r1', 'r2'], 'auditor': ['r3']},
            'metered_worker_history': [
                {'session': f'units/u{i}/session-1', 'model_calls': i + 1, 'journal_file_sha256': 'c' * 64}
                for i in range(20)
            ],
            'explicit_host_recoveries': [{'id': f'inv-{i}', 'host_action': 'retry'} for i in range(8)],
            'cumulative_accounting': {
                'unknown_journals': 0,
                'journals': [{'session': f's-{i}', 'last_record_sha256': 'd' * 64} for i in range(25)],
            },
        },
    }
    raw_bytes = len(json.dumps(big_req, ensure_ascii=False, indent=2).encode('utf-8'))
    compacted_big, ext_big = review_handoff.build_compact_review_request(
        big_dir,
        big_req,
        raw_user_messages=[{'message_id': 'm-long', 'text': long_msg, 'record_sha256': 'e' * 64}],
    )
    after_bytes = len(json.dumps(compacted_big, ensure_ascii=False, indent=2).encode('utf-8'))
    assert after_bytes < raw_bytes * 0.5
    assert 'criteria' not in compacted_big['unit']
    assert compacted_big['host_verification']['gui_checks']['visual-review']['artifacts'][0]['path'] == 'gui-artifacts/a.png'

    ext_names = {a['path'] for a in ext_big}
    assert ext_names == {
        'verification_checks.json',
        'verification_io.json',
        'execution_controls.json',
        'unit_feedback.json',
        'user_instructions.json',
    }
    for att in ext_big:
        p = big_dir / att['path']
        assert p.is_file()
        assert hashlib.sha256(p.read_bytes()).hexdigest() == att['sha256']
        assert p.stat().st_size == att['bytes']

    recent_row = compacted_big['recent_user_instructions'][0]
    assert recent_row['text_truncated'] is True
    assert 'OPENING REQUIREMENT: never break backwards compatibility.' in recent_row['text']
    assert 'FINAL REQUIREMENT: verify CLI exit code 0.' in recent_row['text']
    assert recent_row['full_ref']['path'] == 'user_instructions.json'
    assert compacted_big['latest_user_instruction_truncated'] is True
    assert compacted_big['latest_user_instruction_ref']['path'] == 'user_instructions.json'


def _append_read(journal: NativeJournal, eid: str, repository: str, path: str, *, status: str = 'succeeded'):
    journal.append({
        'kind': 'effect_requested',
        'effect_id': eid,
        'tool_call': {
            'name': 'read',
            'call_id': f'call-{eid}',
            'arguments_json': json.dumps({'repository': repository, 'path': path}),
        },
    })
    journal.append({
        'kind': 'effect_returned',
        'result': {
            'effect_id': eid,
            'status': status,
            'output_json': json.dumps({'path': path, 'sha256': '1' * 64}),
        },
    })


def test_build_review_boundary_receipt_measures_isolation_and_exact_coverage_by_class(tmp_path):
    job = tmp_path / 'reviews' / 'rev-1'
    inputs = job / 'input'
    sess = job / 'session'
    inputs.mkdir(parents=True)
    sess.mkdir(parents=True)

    (inputs / 'diff.patch').write_bytes(b'diff --git a/relay/core.py b/relay/core.py\n')
    save_json(inputs / 'verification_checks.json', [{'name': 'pytest', 'status': 'succeeded'}])
    save_json(inputs / 'request.json', {
        'changed_files': [
            'relay/core.py',
            'tests/test_core.py',
            'contracts/v1/harness_disposition_manifest.json',
            'relay/deleted.py',  # deletion-only: not present in candidate references
        ],
        'source_references_to_read': [
            {'repository': 'candidate', 'path': 'relay/core.py', 'sha256': 'a' * 64},
            {'repository': 'candidate', 'path': 'tests/test_core.py', 'sha256': 'b' * 64},
            {'repository': 'candidate', 'path': 'contracts/v1/harness_disposition_manifest.json', 'sha256': 'c' * 64},
            {'repository': 'review', 'path': 'diff.patch', 'sha256': 'd' * 64},
        ],
        'handoff_index': {
            'schema': review_handoff.HANDOFF_INDEX_SCHEMA,
            'externalized_attachments': [
                {'section': 'host_verification.observed_named_checks', 'path': 'verification_checks.json', 'bytes': 3000},
            ],
        },
    })
    j = NativeJournal(sess / 'journal.jsonl')
    j.append({'kind': 'session_started', 'session_id': 'aud-1'})
    _append_read(j, 'e1', 'review', 'request.json')
    _append_read(j, 'e2', 'review', 'diff.patch')
    _append_read(j, 'e3', 'candidate', r'relay\core.py')
    _append_read(j, 'e4', 'review', 'verification_checks.json')

    boundary = review_handoff.build_review_boundary_receipt(job, result={'verdict': 'ACCEPT', 'remaining': []})
    assert boundary is not None
    assert boundary['schema'] == review_handoff.BOUNDARY_RECEIPT_SCHEMA
    assert boundary['authority_granted'] is False
    assert boundary['evidence_only'] is True
    assert boundary['isolation']['implementer_report_excluded'] is True
    assert boundary['isolation']['implementer_transcript_excluded'] is True

    cov = boundary['coverage']
    assert cov['changed_files_total'] == 4
    assert cov['changed_files_existing'] == 3
    assert cov['changed_files_read'] == ['relay/core.py']
    assert cov['changed_files_unread'] == ['contracts/v1/harness_disposition_manifest.json', 'tests/test_core.py']
    assert cov['changed_files_unread_by_class'] == {
        'code': [],
        'test': ['tests/test_core.py'],
        'generated_or_doc': ['contracts/v1/harness_disposition_manifest.json'],
    }
    assert cov['coverage_ratio'] == round(1 / 3, 4)
    assert cov['diff_read'] is True
    assert cov['request_read_calls'] == 1
    assert cov['attachments_read'] == ['verification_checks.json']
    assert cov['undeclared_unread_changed'] is True

    # Missing/unreadable attachment fails closed: isolation stays unknown (None), never certified True.
    (inputs / 'verification_checks.json').unlink()
    unverified = review_handoff.build_review_boundary_receipt(job, result={'verdict': 'ACCEPT', 'remaining': []})
    assert unverified['isolation']['implementer_report_excluded'] is None
    assert unverified['isolation']['implementer_transcript_excluded'] is None
    assert unverified['isolation']['unverified_attachments'] == ['verification_checks.json']


def _make_custody_with_review(base: Path, *, changed_files, read_files, extra_req=None):
    base.mkdir(parents=True)
    save_json(base / 'native-agent.json', {'session_id': base.name, 'config': {'role': 'coordinator'}})
    j_parent = NativeJournal(base / 'journal.jsonl')
    j_parent.append({'kind': 'session_started', 'session_id': base.name})

    rev = base / 'reviews' / 'r1'
    inputs = rev / 'input'
    sess = rev / 'session'
    inputs.mkdir(parents=True)
    sess.mkdir(parents=True)
    (inputs / 'diff.patch').write_bytes(b'diff\n')
    req_doc = {
        'changed_files': list(changed_files),
        'source_references_to_read': [
            {'repository': 'candidate', 'path': p, 'sha256': 'a' * 64} for p in changed_files
        ] + [{'repository': 'review', 'path': 'diff.patch', 'sha256': 'd' * 64}],
        **(extra_req or {}),
    }
    save_json(inputs / 'request.json', req_doc)
    j = NativeJournal(sess / 'journal.jsonl')
    j.append({'kind': 'session_started', 'session_id': 'aud'})
    _append_read(j, 'e-req', 'review', 'request.json')
    _append_read(j, 'e-diff', 'review', 'diff.patch')
    for idx, rel in enumerate(read_files):
        _append_read(j, f'e-{idx}', 'candidate', rel)
    save_json(rev / 'receipt.json', {'status': 'FINISHED', 'result': {'verdict': 'ACCEPT', 'remaining': []}})
    return base


def test_trajectory_scanner_surfaces_review_coverage_gap_and_isolation_violation_read_only(tmp_path):
    # A. Complete coverage -> clean (no REVIEW_COVERAGE_GAP).
    clean = _make_custody_with_review(tmp_path / 's-clean', changed_files=['relay/a.py'], read_files=['relay/a.py'])
    rep_clean = trajectory_scanner.scan_session(clean)
    assert rep_clean['metrics']['reviews_scanned'] == 1
    assert rep_clean['metrics']['accept_with_unread_changed'] == 0
    assert rep_clean['findings'] == []

    # B. Unread test file only -> low severity REVIEW_COVERAGE_GAP.
    test_gap = _make_custody_with_review(
        tmp_path / 's-test-gap',
        changed_files=['relay/a.py', 'tests/test_a.py'],
        read_files=['relay/a.py'],
    )
    rep_test = trajectory_scanner.scan_session(test_gap)
    by_code_test = {f['code']: f for f in rep_test['findings']}
    assert 'REVIEW_COVERAGE_GAP' in by_code_test
    assert by_code_test['REVIEW_COVERAGE_GAP']['severity'] == 'low'
    assert rep_test['metrics']['accept_with_unread_changed'] == 1

    # C. Unread production code file -> medium severity REVIEW_COVERAGE_GAP + visible in /usage rows.
    code_gap = _make_custody_with_review(
        tmp_path / 's-code-gap',
        changed_files=['relay/a.py', 'relay/b.py'],
        read_files=['relay/a.py'],
    )
    rep_code = trajectory_scanner.scan_session(code_gap)
    by_code_prod = {f['code']: f for f in rep_code['findings']}
    assert by_code_prod['REVIEW_COVERAGE_GAP']['severity'] == 'medium'
    rows = trajectory_scanner.usage_rows(code_gap)
    assert len(rows) == 1 and 'REVIEW_COVERAGE_GAP' in rows[0]['body']

    # D. Isolation violation (nested unit.implementation_feedback.model_report) -> high severity REVIEW_ISOLATION_VIOLATION.
    leaked = _make_custody_with_review(
        tmp_path / 's-leaked',
        changed_files=['relay/a.py'],
        read_files=['relay/a.py'],
        extra_req={'unit': {'implementation_feedback': {'child_status': 'PROPOSED', 'model_report': {'text': 'leaked'}}}},
    )
    rep_leaked = trajectory_scanner.scan_session(leaked)
    by_code_leak = {f['code']: f for f in rep_leaked['findings']}
    assert 'REVIEW_ISOLATION_VIOLATION' in by_code_leak
    assert by_code_leak['REVIEW_ISOLATION_VIOLATION']['severity'] == 'high'

    # E. build_compact_review_request strips prior model_report from retry implementation_feedback (including externalized unit_feedback.json).
    retry_dir = tmp_path / 'retry-compact'
    retry_dir.mkdir()
    retry_req = {
        'criteria': ['c1'],
        'changed_files': ['relay/a.py'],
        'source_references_to_read': [{'repository': 'candidate', 'path': 'relay/a.py', 'sha256': 'a' * 64}],
        'unit': {
            'criteria': ['c1'],
            'implementation_feedback': {
                'child_status': 'PROPOSED',
                'reason': 'REVISE',
                'model_report': {'text': 'prior implementer prose ' * 120},
                'last_tool_failure': {'detail': 'err ' * 500},
            },
        },
    }
    compacted_retry, _ = review_handoff.build_compact_review_request(retry_dir, retry_req)
    assert 'model_report' not in json.dumps(compacted_retry)
    fb_file = retry_dir / 'unit_feedback.json'
    assert fb_file.is_file()
    assert 'model_report' not in fb_file.read_text(encoding='utf-8')


def test_unit_handoff_index_reflects_final_post_audit_and_gui_verdict(tmp_path):
    final_result = {
        'verdict': 'NOT_REVIEWED',
        'applied': False,
        'reason': 'AUDIT_REFUSED',
        'route': 'cheap-r',
        'files': ['relay/a.py'],
        'checks_before': {'pytest': {'passed': True}},
        'checks_after': {'pytest': {'passed': True}},
        'gui_checks': {'ui-smoke': {'passed': True, 'output': 'long ' * 200}},
        'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'missing guard'}]},
    }
    idx = review_handoff.unit_handoff_index(final_result)
    assert idx['host_facts']['verdict'] == 'NOT_REVIEWED'
    assert idx['host_facts']['applied'] is False
    assert idx['host_facts']['audit_verdict'] == 'REVISE'
    assert idx['host_facts']['gui_checks']['ui-smoke']['passed'] is True
    assert 'output' not in idx['host_facts']['gui_checks']['ui-smoke']


def test_conversation_review_records_boundary_receipt_and_compacts_oversized_packet(tmp_path, monkeypatch):
    import subprocess
    from test_conversation_tasks import Client, deployment
    from types import SimpleNamespace

    root = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'Tester'], check=True)
    subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'tester@users.noreply.github.com'], check=True)
    (root / 'a.py').write_text('value = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(root), 'add', 'a.py'], check=True)
    subprocess.run(['git', '-C', str(root), 'commit', '-q', '-m', 'init'], check=True)
    custody = tmp_path / 'custody'
    custody.mkdir()

    # Minimal host fixture matching conversation_review.review() contract.
    long_prompt = 'OPENING RULE: keep schema.\n' + ('detail ' * 700) + '\nCLOSING RULE: update a.py.'
    journal = NativeJournal(custody / 'journal.jsonl')
    journal.append({'kind': 'session_started', 'session_id': 'parent'})
    journal.append({'kind': 'user_message', 'message_id': 'u-1', 'text': long_prompt})
    save_json(custody / 'native-agent.json', {
        'session_id': 'parent',
        'config': {'role': 'coordinator', 'repositories': {'project': str(root)}},
        'deployment': deployment(),
        'limits': {'max_model_calls': 30, 'max_seconds': 1200},
        'invocations': [{'id': 'turn-1', 'started_at': 1}],
    })
    tools = SimpleNamespace(
        root=custody,
        invocation_id='turn-1',
        parent_model=None,
        state={
            'config': {'repositories': {'project': str(root)}},
            'deployment': deployment(),
            'limits': {'max_model_calls': 30, 'max_seconds': 1200},
            'invocations': [{'id': 'turn-1', 'started_at': 1}],
        },
        input_id=lambda: 'in-1',
    )
    changed_bytes = b'value = 2\n'
    (root / 'a.py').write_bytes(changed_bytes)
    task = {
        'id': 't-1',
        'objective': 'Update value to 2',
        'intent': 'Implement change in a.py',
        'criteria': ['value equals 2'],
        'plan': {
            'sha256': '1' * 64,
            'artifact': {'sha256': '1' * 64},
            'sources': [],
            'unit': {
                'key': 't-1',
                'repository': 'project',
                'title': 'Update a.py',
                'target_paths': ['a.py'],
                'criteria': ['value equals 2'],
                'verifiers': ['unit'],
            },
        },
    }
    checks = {
        'after': 'passed',
        'observed_named_checks': [
            {'name': 'unit', 'status': 'succeeded', 'output': f'obs-{i} ' + ('z' * 300)}
            for i in range(10)
        ],
    }
    control = SimpleNamespace(
        should_stop=lambda: False,
        remaining_seconds=lambda: 600.0,
        cancellation=SimpleNamespace(is_cancelled=lambda: False),
    )

    monkeypatch.setattr(turn_engine, 'pick_auditors', lambda *a, **kw: [('independent', deployment())])
    seen_instructions = []
    real_run = native_agent.run_session

    def fake_run(config, dep, child_custody, instruction, **kwargs):
        seen_instructions.append(instruction)
        client = Client(steps=[
            ('read', {'repository': 'review', 'path': 'request.json'}),
            ('read', {'repository': 'review', 'path': 'diff.patch'}),
            ('read', {'repository': 'candidate', 'path': 'a.py'}),
            ('tare_deliver', {
                'summary': 'Verified a.py.',
                'verdict': 'ACCEPT',
                'findings': [],
                'remaining': [],
                'sources': [{'repository': 'candidate', 'path': 'a.py',
                             'sha256': hashlib.sha256(changed_bytes).hexdigest()}],
            }),
        ])
        return real_run(config, dep, child_custody, instruction, client=client, local_counter=client, **kwargs)

    monkeypatch.setattr(native_agent, 'run_session', fake_run)
    res = conversation_review.review(
        tools, task, root, deployment(), task['plan']['unit'], {'a.py': changed_bytes}, checks, control,
    )
    assert res['verdict'] == 'ACCEPT'
    assert seen_instructions and 'handoff_index.externalized_attachments' in seen_instructions[0]

    rev_dir = next((custody / 'reviews').iterdir())
    req = json.loads((rev_dir / 'input' / 'request.json').read_text(encoding='utf-8'))
    assert 'criteria' not in req['unit']
    assert req['criteria'] == ['value equals 2']
    assert req['host_verification']['observed_named_checks']['indexed'] is True
    assert (rev_dir / 'input' / 'verification_checks.json').is_file()
    assert (rev_dir / 'input' / 'user_instructions.json').is_file()
    assert req['latest_user_instruction_truncated'] is True
    assert 'OPENING RULE: keep schema.' in req['latest_user_instruction']
    assert 'CLOSING RULE: update a.py.' in req['latest_user_instruction']

    receipt = json.loads((rev_dir / 'receipt.json').read_text(encoding='utf-8'))
    boundary = receipt['boundary_receipt']
    assert boundary['schema'] == review_handoff.BOUNDARY_RECEIPT_SCHEMA
    assert boundary['isolation']['implementer_report_excluded'] is True
    assert boundary['isolation']['implementer_transcript_excluded'] is True
    assert boundary['coverage']['changed_files_read'] == ['a.py']
    assert boundary['coverage']['changed_files_unread'] == []
    assert boundary['coverage']['diff_read'] is True
    assert boundary['coverage']['request_read_calls'] == 1
    assert boundary['coverage']['undeclared_unread_changed'] is False
