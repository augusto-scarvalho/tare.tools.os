"""Offline regression tests for #3 (AQA-03 Frugal Assurance) and #4 (audit-stop-considers-progress)."""
import json
from pathlib import Path

import pytest

from relay import frugal_assurance, trajectory_scanner, work_units


def _revise(claims, *, route='cheap-model', repeated_flags=None):
    findings = []
    for i, c in enumerate(claims):
        item = {'claim': c}
        if repeated_flags and i < len(repeated_flags) and repeated_flags[i]:
            item['repeated'] = True
        findings.append(item)
    return {
        'verdict': 'NOT_REVIEWED',
        'reason': work_units.AUDIT_REFUSED,
        'route': route,
        'audit': {'verdict': 'REVISE', 'findings': findings},
    }


def _write_receipt(root, name, started, result):
    path = root / 'units' / name / 'receipt.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'unit': {'key': 'u'}, 'started': started,
                                'result': result, 'rungs': [{'audit': result['audit']}]}), encoding='utf-8')


@pytest.mark.parametrize('first,second', [
    (9, 10),
    ('2026-10-25T10:00:00+00:00', '2026-10-25T07:00:01-03:00'),
    (9, '1970-01-01T00:00:10Z'),
])
def test_revision_order_uses_time_not_directory_or_lexical_order(tmp_path, first, second):
    _write_receipt(tmp_path, 'z', first, _revise(['first', 'second']))
    _write_receipt(tmp_path, 'a', second, _revise(['second']))
    summary = frugal_assurance.summarize_custody(tmp_path)
    scan, warnings = trajectory_scanner._scan_unit_audit_friction(tmp_path)
    assert not warnings and summary['progressed_revisions'] == 1
    for key in ('stalled_revisions', 'repeated_revisions', 'repeated_halts'):
        assert summary[key] == scan[key] == 0


def test_bad_or_equal_receipt_times_have_deterministic_path_order(tmp_path):
    for name, stamp in [('a', 'invalid'), ('b', None), ('c', False), ('d', float('nan'))]:
        _write_receipt(tmp_path, name, stamp, _revise([name]))
    assert [r['result']['audit']['findings'][0]['claim']
            for r in frugal_assurance._receipt_rows(tmp_path)] == list('abcd')


def test_shared_review_usage_is_counted_once_within_and_across_custodies(tmp_path):
    root = tmp_path / 'agent-sessions'
    session = tmp_path / 'audit'
    session.mkdir()
    (session / 'usage.json').write_text(json.dumps({
        'calls': [{'call_id': 'a'}, {'call_id': 'b'}, {'execution': 'not_started'}],
        'timing': {'observed_operation_ms': 17.25},
        'known_cost_by_currency': {'USD': '0.12'}, 'unpriced_or_partial_calls': 1,
    }), encoding='utf-8')
    result = _revise(['first'])
    result['audit']['session'] = str(session)
    for custody, name in [('a', '1'), ('a', '2'), ('b', '3')]:
        _write_receipt(root / custody, name, 1, result)
    result['audit']['session'] = str(tmp_path / 'missing')
    _write_receipt(root / 'b', '4', 2, result)
    single = frugal_assurance.summarize_custody(root / 'a')
    combined = frugal_assurance.summarize_storage(tmp_path)
    assert single['audits_total'] == 2 and single['audit_reused_references'] == 1
    assert combined['audits_total'] == 4 and combined['audit_reused_references'] == 2
    assert combined['audit_sessions_distinct'] == 2 and combined['audit_missing_usage_sessions'] == 1
    for summary in (single, combined):
        assert summary['audit_usage_sessions_observed'] == 1
        assert summary['audit_calls'] == 2 and summary['audit_unpriced_calls'] == 1
        assert summary['audit_operation_ms'] == 17.25 and summary['audit_usd'] == '0.12'


def test_legacy_incomplete_and_replayed_refusal_do_not_invent_a_stall(tmp_path):
    refusal = _revise(['bug'])
    refusal['candidate'] = {'sha256': 'a'*64}
    refusal['audit']['session'] = 'review-1'
    _write_receipt(tmp_path, 'a', 1, refusal)
    _write_receipt(tmp_path, 'b', 2, refusal)
    incomplete = _revise([])
    incomplete['audit']['verdict'] = 'INCONCLUSIVE'
    _write_receipt(tmp_path, 'c', 3, incomplete)
    _write_receipt(tmp_path, 'd', 4, refusal)
    summary = frugal_assurance.summarize_custody(tmp_path)
    scan, _ = trajectory_scanner._scan_unit_audit_friction(tmp_path)
    assert summary['audits_total'] == 4 and summary['replayed_revisions'] == 1
    assert summary['max_consecutive_refusals'] == 1
    assert summary['stalled_revisions'] == scan['stalled_revisions'] == 0
    refusal['candidate']['sha256'] = 'b'*64
    _write_receipt(tmp_path, 'e', 5, refusal)
    assert frugal_assurance.summarize_custody(tmp_path)['repeated_halts'] == 1


def test_audit_stop_allows_partial_fix_that_strictly_reduces_findings_and_halts_on_stall(tmp_path):
    unit = {'key': 'u-prog', 'target_paths': ['a.py']}
    # Round 1: 3 findings.
    work_units.record(tmp_path, unit, _revise(['bug 1', 'bug 2', 'bug 3']))
    work_units.check_failures(tmp_path, unit, conversation=True)

    # Round 2: 2 of 3 fixed -> only 'bug 1' remains (repeated=True, but finding_count shrank 3 -> 1).
    work_units.record(tmp_path, unit, _revise(['bug 1'], repeated_flags=[True]))
    latest = work_units.read_ledger(tmp_path)['units']['u-prog']['history'][-1]
    assert latest['repeated'] is True
    assert latest['progressed'] is True
    assert latest['finding_count'] == 1
    assert latest['previous_finding_count'] == 3
    assert latest['stalled_revisions'] == 0
    # Must NOT halt prematurely since finding count strictly shrank.
    work_units.check_failures(tmp_path, unit, conversation=True)

    # Round 3: 'bug 1' still remains (finding_count 1 -> 1, NOT reduced) -> must halt!
    work_units.record(tmp_path, unit, _revise(['bug 1'], repeated_flags=[True]))
    latest3 = work_units.read_ledger(tmp_path)['units']['u-prog']['history'][-1]
    assert latest3['repeated'] is True
    assert not latest3.get('progressed')
    assert latest3['stalled_revisions'] == 1
    with pytest.raises(ValueError, match='same defect again'):
        work_units.check_failures(tmp_path, unit, conversation=True)


def test_audit_escalation_hint_triggers_after_two_stalled_revisions_and_resets_on_progress(tmp_path):
    unit = {'key': 'u-esc', 'target_paths': ['b.py']}
    # Round 1 on cheap-route: 2 findings -> stalled_revisions = 1 (no escalation yet).
    work_units.record(tmp_path, unit, _revise(['issue A', 'issue B'], route='cheap-route'))
    assert work_units.audit_escalation_hint(tmp_path, unit) is None

    # Round 2 on cheap-route: 2 different findings (non-decreasing count 2 -> 2) -> stalled_revisions = 2!
    work_units.record(tmp_path, unit, _revise(['issue C', 'issue D'], route='cheap-route'))
    hint = work_units.audit_escalation_hint(tmp_path, unit)
    assert hint is not None
    assert hint['stalled_revisions'] == 2
    assert hint['skipped_routes'] == ['cheap-route']

    # Round 3 reduces findings 2 -> 1 -> stalled_revisions resets to 0, escalation hint clears.
    work_units.record(tmp_path, unit, _revise(['issue E'], route='mid-route'))
    assert work_units.audit_escalation_hint(tmp_path, unit) is None


def test_next_model_class_and_frugal_assurance_custody_and_storage_summary(tmp_path):
    assert work_units._next_model_class(None) == 'middling'
    assert work_units._next_model_class('cheap') == 'middling'
    assert work_units._next_model_class('middling') == 'frontier'
    assert work_units._next_model_class('frontier') == 'frontier'

    # Build a synthetic custody directory with 2 unit receipts, 1 audit usage.json, and work.json.
    custody = tmp_path / 'agent-sessions' / 'sess-1'
    audit_sess = custody / 'audits' / 'a1'
    audit_sess.mkdir(parents=True)
    (audit_sess / 'usage.json').write_text(json.dumps({
        'calls': [
            {'execution': 'possibly_executed'},
            {'execution': 'not_started'},
        ],
        'timing': {'observed_operation_ms': 4200.5},
        'known_cost_by_currency': {'USD': '0.12'},
        'unpriced_or_partial_calls': 0,
    }), encoding='utf-8')

    u1 = custody / 'units' / 'u1-aaa111'
    u1.mkdir(parents=True)
    (u1 / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u1'},
        'rungs': [
            {'route': 'cheap-1', 'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'x'}, {'claim': 'y'}], 'session': str(audit_sess)}},
            {'route': 'cheap-1', 'audit': {'verdict': 'INCONCLUSIVE', 'findings': []}},
        ],
        'result': {'applied': False, 'verdict': 'NOT_REVIEWED'},
    }), encoding='utf-8')

    u2 = custody / 'units' / 'u2-bbb222'
    u2.mkdir(parents=True)
    (u2 / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u2'},
        'audit_escalated': {'from_needs': 'cheap', 'to_needs': 'middling', 'stalled_revisions': 2, 'skipped_routes': ['cheap-1']},
        'rungs': [
            {'route': 'mid-1', 'audit': {'verdict': 'ACCEPT', 'findings': []}},
        ],
        'result': {'applied': True, 'verdict': 'VERIFIED'},
    }), encoding='utf-8')

    work_units.record(custody, {'key': 'u-ledger-only', 'target_paths': ['x.py']}, _revise(['a', 'b'], route='cheap-1'))
    work_units.record(custody, {'key': 'u-ledger-only', 'target_paths': ['x.py']}, _revise(['a'], route='cheap-1', repeated_flags=[True]))

    summary = frugal_assurance.summarize_custody(custody)
    assert summary['schema'] == frugal_assurance.SCHEMA
    assert summary['units_executed'] == 2
    assert summary['units_applied'] == 1
    assert summary['yield_rate'] == 0.5
    assert summary['audits_total'] == 3
    assert summary['accepted'] == 1
    assert summary['revised'] == 1
    assert summary['inconclusive'] == 1
    assert summary['inconclusive_zero_findings'] == 1
    assert summary['confirmed_defects_total'] == 2
    assert summary['escalations_triggered'] == 1
    assert summary['progressed_revisions'] == 1
    assert summary['finite_closure_ok'] is True
    assert summary['audit_calls'] == 1
    assert summary['audit_operation_ms'] == 4200.5
    assert summary['audit_usd'] == '0.12'
    assert summary['gates_skipped'] == 0

    agg = frugal_assurance.summarize_storage(tmp_path)
    assert agg['sessions_examined'] == 1
    assert agg['units_applied'] == 1
    assert agg['escalations_triggered'] == 1
    assert agg['finite_closure_ok'] is True


def test_run_unit_escalates_needs_and_defers_stalled_route_with_single_route_fallback(tmp_path, monkeypatch):
    # Initialize a minimal git repo for run_unit snapshot.
    import subprocess
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-b', 'main', str(repo)], check=True, capture_output=True)
    (repo / 'a.py').write_text('x = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=T', '-c', 'user.email=t@users.noreply.github.com',
                    'add', 'a.py'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=T', '-c', 'user.email=t@users.noreply.github.com',
                    'commit', '-m', 'init'], check=True, capture_output=True)

    custody = tmp_path / 'custody'
    custody.mkdir()
    unit = {'key': 'u-live', 'title': 'fix a', 'target_paths': ['a.py'], 'needs': 'cheap',
            'criteria': ['x == 2'], 'verifiers': []}
    # Seed 2 stalled REVISE runs on cheap-route (2 -> 2 findings).
    work_units.record(custody, unit, _revise(['f1', 'f2'], route='cheap-route'))
    work_units.record(custody, unit, _revise(['f3', 'f4'], route='cheap-route'))

    seen_needs = []
    seen_order = []

    def fake_routes(*a, needs=None, **kw):
        seen_needs.append(needs)
        yield 'cheap-route', {'id': 'cheap-route', 'native_profile': {'model': 'cheap-m', 'endpoint': 'http://x'}}
        yield 'mid-route', {'id': 'mid-route', 'native_profile': {'model': 'mid-m', 'endpoint': 'http://x'}}

    class FakeReview:
        def preflight(self, deployment):
            seen_order.append(deployment['id'])
            return False  # stop cleanly right after route selection order is observed

    monkeypatch.setattr(work_units, 'routes', fake_routes)
    monkeypatch.setattr(work_units, 'resolve_unit', lambda *a, **kw: unit)
    monkeypatch.setattr(work_units, 'check_failures', lambda *a, **kw: None)
    state = {'config': {'repositories': {'r': str(repo)}, 'writable': {'r': ['a.py']}}, 'deployment': {}}
    res = work_units.run_unit(custody, state, {'unit': 'u-live'}, stop=lambda: False, review=FakeReview())
    assert seen_needs == ['middling']
    # mid-route must be tried BEFORE stalled cheap-route!
    assert seen_order[0] == 'mid-route'
    assert res['verdict'] == 'NOT_REVIEWED'
    receipt_files = list((custody / 'units').glob('*/receipt.json'))
    assert len(receipt_files) == 1
    receipt = json.loads(receipt_files[0].read_text(encoding='utf-8'))
    assert receipt['audit_escalated'] == {
        'from_needs': 'cheap', 'to_needs': 'middling',
        'stalled_revisions': 2, 'skipped_routes': ['cheap-route'],
    }

    # Single-route fallback: if cheap-route is the ONLY route, it still runs rather than failing empty.
    seen_order.clear()
    monkeypatch.setattr(work_units, 'routes', lambda *a, **kw: iter([
        ('cheap-route', {'id': 'cheap-route', 'native_profile': {'model': 'cheap-m', 'endpoint': 'http://x'}})
    ]))
    work_units.run_unit(custody, state, {'unit': 'u-live'}, stop=lambda: False, review=FakeReview())
    assert seen_order == ['cheap-route']


def test_repeated_stall_auto_escalates_cheap_to_middling_to_frontier_then_halts(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-b', 'main', str(repo)], check=True, capture_output=True)
    (repo / 'a.py').write_text('x = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=T', '-c', 'user.email=t@users.noreply.github.com',
                    'add', 'a.py'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=T', '-c', 'user.email=t@users.noreply.github.com',
                    'commit', '-m', 'init'], check=True, capture_output=True)

    custody = tmp_path / 'custody'
    custody.mkdir()
    unit = {'key': 'u-chain', 'title': 'fix a', 'target_paths': ['a.py'], 'needs': 'cheap',
            'criteria': ['x == 2'], 'verifiers': []}
    state = {'config': {'repositories': {'r': str(repo)}, 'writable': {'r': ['a.py']}, 'conversation_flow': True},
             'deployment': {}}

    # Two repeated stalls on cheap -> run_unit MUST NOT be blocked by check_failures; it escalates to middling!
    work_units.record(custody, unit, {**_revise(['same bug'], route='cheap-r'), 'effective_needs': 'cheap'})
    work_units.record(custody, unit, {**_revise(['same bug'], route='cheap-r', repeated_flags=[True]), 'effective_needs': 'cheap'})

    seen_needs = []
    class FakeReview:
        def preflight(self, deployment):
            return False

    monkeypatch.setattr(work_units, 'resolve_unit', lambda *a, **kw: unit)
    monkeypatch.setattr(work_units, 'routes', lambda *a, needs=None, **kw: (
        seen_needs.append(needs) or iter([('mid-r', {'id': 'mid-r', 'native_profile': {'model': 'm', 'endpoint': 'http://x'}})])
    ))
    work_units.run_unit(custody, state, {'unit': 'u-chain'}, stop=lambda: False, review=FakeReview())
    assert seen_needs == ['middling']

    # Now two stalled REVISE runs at middling -> escalates further to frontier!
    work_units.record(custody, unit, {**_revise(['mid bug 1'], route='mid-r'), 'effective_needs': 'middling'})
    work_units.record(custody, unit, {**_revise(['mid bug 1'], route='mid-r', repeated_flags=[True]), 'effective_needs': 'middling'})
    seen_needs.clear()
    work_units.run_unit(custody, state, {'unit': 'u-chain'}, stop=lambda: False, review=FakeReview())
    assert seen_needs == ['frontier']

    # Once at frontier, a repeated stall cannot upgrade further -> check_failures halts cleanly!
    work_units.record(custody, unit, {**_revise(['hard bug'], route='front-r'), 'effective_needs': 'frontier'})
    work_units.record(custody, unit, {**_revise(['hard bug'], route='front-r', repeated_flags=[True]), 'effective_needs': 'frontier'})
    with pytest.raises(work_units.GuardRefusal, match='same defect again'):
        work_units.run_unit(custody, state, {'unit': 'u-chain'}, stop=lambda: False, review=FakeReview())


def test_frugal_assurance_counts_untruncated_multi_run_receipt_progress(tmp_path):
    custody = tmp_path / 'sess-long'
    counts = [5, 4, 3, 2]
    for idx, n in enumerate(counts):
        d = custody / 'units' / f'u-long-{idx:02d}'
        d.mkdir(parents=True)
        findings = [{'claim': f'bug-{k}'} for k in range(n)]
        (d / 'receipt.json').write_text(json.dumps({
            'unit': {'key': 'u-long'},
            'started': 1000 + idx * 10,
            'rungs': [{'route': 'r1', 'audit': {'verdict': 'REVISE', 'findings': findings}}],
            'result': {'applied': False, 'verdict': 'NOT_REVIEWED', 'reason': work_units.AUDIT_REFUSED},
        }), encoding='utf-8')
    final = custody / 'units' / 'u-long-04'
    final.mkdir(parents=True)
    (final / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u-long'},
        'started': 1050,
        'rungs': [{'route': 'r1', 'audit': {'verdict': 'ACCEPT', 'findings': []}}],
        'result': {'applied': True, 'verdict': 'VERIFIED'},
    }), encoding='utf-8')

    summary = frugal_assurance.summarize_custody(custody)
    # 5 -> 4 -> 3 -> 2 -> ACCEPT = 3 strictly progressing revisions and max streak 4 (not truncated to 3!).
    assert summary['progressed_revisions'] == 3
    assert summary['max_consecutive_refusals'] == 4
    assert summary['units_executed'] == 5
    assert summary['units_applied'] == 1
    assert summary['finite_closure_ok'] is True


def test_frugal_assurance_separates_repeated_revisions_from_effective_halts(tmp_path):
    """Regression (#345): an escalated unit that applies on attempt 3 counts repeated_revisions=1, repeated_halts=0,
    while a genuinely blocked unit (control) counts repeated_revisions=1, repeated_halts=1."""
    sessions_root = tmp_path / 'agent-sessions'

    # 1. Escalated-and-applied case: two repeated REVISE runs on cheap, guard permits escalation, 3rd run applies.
    s_esc = sessions_root / 'sess-escalated'
    s_esc.mkdir(parents=True)
    unit_esc = {'key': 'u-esc-apply', 'target_paths': ['app.py'], 'needs': 'cheap'}
    r1 = {**_revise(['missing edge guard'], route='cheap-r'), 'effective_needs': 'cheap'}
    r2 = {**_revise(['missing edge guard'], route='cheap-r', repeated_flags=[True]), 'effective_needs': 'cheap'}
    work_units.record(s_esc, unit_esc, r1)
    work_units.record(s_esc, unit_esc, r2)
    hint_esc = work_units.audit_escalation_hint(s_esc, unit_esc)
    assert hint_esc is not None and hint_esc['can_upgrade_class'] is True and hint_esc['to_needs'] == 'middling'
    work_units.check_failures(s_esc, unit_esc, conversation=True, allow_escalation=True)
    work_units.record(s_esc, unit_esc, {'verdict': 'VERIFIED', 'applied': True, 'route': 'mid-r', 'effective_needs': 'middling'})

    for idx, payload in enumerate((
        {
            'unit': {'key': 'u-esc-apply'}, 'started': 1000,
            'rungs': [{'route': 'cheap-r', 'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'missing edge guard'}]}}],
            'result': {'applied': False, 'verdict': 'NOT_REVIEWED', 'reason': work_units.AUDIT_REFUSED},
        },
        {
            'unit': {'key': 'u-esc-apply'}, 'started': 1010,
            'rungs': [{'route': 'cheap-r', 'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'missing edge guard', 'repeated': True}]}}],
            'result': {'applied': False, 'verdict': 'NOT_REVIEWED', 'reason': work_units.AUDIT_REFUSED},
        },
        {
            'unit': {'key': 'u-esc-apply'}, 'started': 1020,
            'audit_escalated': {'from_needs': 'cheap', 'to_needs': 'middling', 'stalled_revisions': 2, 'skipped_routes': ['cheap-r']},
            'rungs': [{'route': 'mid-r', 'audit': {'verdict': 'ACCEPT', 'findings': []}}],
            'result': {'applied': True, 'verdict': 'VERIFIED'},
        },
    ), start=1):
        d = s_esc / 'units' / f'u-esc-{idx:02d}'
        d.mkdir(parents=True)
        (d / 'receipt.json').write_text(json.dumps(payload), encoding='utf-8')

    esc_summary = frugal_assurance.summarize_custody(s_esc)
    assert esc_summary['repeated_revisions'] == 1
    assert esc_summary['repeated_halts'] == 0
    assert esc_summary['escalations_triggered'] == 1
    assert esc_summary['units_applied'] == 1

    # 2. Control (real block): two repeated REVISE runs at frontier -> cannot upgrade -> guard raises GuardRefusal.
    s_halt = sessions_root / 'sess-halted'
    s_halt.mkdir(parents=True)
    unit_halt = {'key': 'u-real-halt', 'target_paths': ['core.py'], 'needs': 'frontier'}
    work_units.record(s_halt, unit_halt, {**_revise(['unfixed invariant'], route='front-r'), 'effective_needs': 'frontier'})
    work_units.record(s_halt, unit_halt, {**_revise(['unfixed invariant'], route='front-r', repeated_flags=[True]), 'effective_needs': 'frontier'})
    hint_halt = work_units.audit_escalation_hint(s_halt, unit_halt)
    assert hint_halt is not None and hint_halt['can_upgrade_class'] is False
    with pytest.raises(work_units.GuardRefusal, match='same defect again'):
        work_units.check_failures(s_halt, unit_halt, conversation=True, allow_escalation=False)

    for idx, payload in enumerate((
        {
            'unit': {'key': 'u-real-halt'}, 'started': 2000,
            'rungs': [{'route': 'front-r', 'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'unfixed invariant'}]}}],
            'result': {'applied': False, 'verdict': 'NOT_REVIEWED', 'reason': work_units.AUDIT_REFUSED},
        },
        {
            'unit': {'key': 'u-real-halt'}, 'started': 2010,
            'rungs': [{'route': 'front-r', 'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'unfixed invariant', 'repeated': True}]}}],
            'result': {'applied': False, 'verdict': 'NOT_REVIEWED', 'reason': work_units.AUDIT_REFUSED},
        },
    ), start=1):
        d = s_halt / 'units' / f'u-halt-{idx:02d}'
        d.mkdir(parents=True)
        (d / 'receipt.json').write_text(json.dumps(payload), encoding='utf-8')

    halt_summary = frugal_assurance.summarize_custody(s_halt)
    assert halt_summary['repeated_revisions'] == 1
    assert halt_summary['repeated_halts'] == 1
    assert halt_summary['units_applied'] == 0

    agg = frugal_assurance.summarize_storage(tmp_path)
    assert agg['sessions_examined'] == 2
    assert agg['repeated_revisions'] == 2
    assert agg['repeated_halts'] == 1
    assert agg['units_applied'] == 1
