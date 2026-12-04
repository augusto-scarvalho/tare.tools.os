"""Tests for relay/selective_compaction.py (DEC-08 / AQA-10) and context_recall integration."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from compute_plane.native_journal import NativeJournal
from relay import context_recall, selective_compaction as sc


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def _append_events(session_dir: Path, events: list[dict]) -> NativeJournal:
    session_dir.mkdir(parents=True, exist_ok=True)
    journal = NativeJournal(session_dir / 'journal.jsonl')
    for ev in events:
        journal.append(ev)
    return journal


def _make_base_state(session_id: str = 'sess-1', *, window: int = 32000, role: str = 'implementer') -> dict:
    return {
        'schema': 'tare.tools/native-agent/1',
        'session_id': session_id,
        'deployment': {'id': 'local-qwen', 'native_profile': {'model': 'qwen38-gsq', 'context_window': window}},
        'config': {
            'role': role,
            'repositories': {'project': '.'},
            'writable': {'project': ['src']},
            'context_policy': {'trigger': 0.8, 'target': 0.5},
        },
        'elide_duplicate_reads': False,
        'elide_edited_reads': False,
    }


def _effect_pair(eid: str, tool: str, args: dict, *, status: str = 'succeeded', output: dict | None = None) -> list[dict]:
    return [
        {'kind': 'effect_requested', 'effect_id': eid,
         'tool_call': {'name': tool, 'arguments_json': json.dumps(args)}},
        {'kind': 'effect_returned', 'result': {
            'effect_id': eid, 'status': status,
            'output_json': json.dumps(output or {}),
        }},
    ]


def test_recovery_contract_and_reversible_mode_flag(monkeypatch):
    monkeypatch.delenv(sc.ENV_MODE, raising=False)
    assert sc.compaction_mode() == 'off'
    c = sc.recovery_contract()
    assert c['schema'] == sc.CONTRACT_SCHEMA
    assert c['authority_granted'] is False
    assert c['effects_authorized'] is False
    assert c['widens_permit'] is False
    assert c['mutates_journal'] is False
    assert c['age_masking_enabled'] is False
    assert c['fast_jev_blind_discard'] is False
    assert c['pressure_triggered_only'] is True
    assert len(c['invariants']) == 7
    assert any('SPECGRAPH-X1' in line for line in c['negative_lineage_preserved'])
    assert any('AGE_MASKING_OFF' in line for line in c['negative_lineage_preserved'])

    monkeypatch.setenv(sc.ENV_MODE, 'active')
    assert sc.compaction_mode() == 'active'
    monkeypatch.setenv(sc.ENV_MODE, 'shadow')
    assert sc.compaction_mode() == 'shadow'
    monkeypatch.setenv(sc.ENV_MODE, 'bogus')
    assert sc.compaction_mode() == 'off'


def test_selective_checkpoint_preserves_all_open_failures_unknown_effects_instructions_and_demand(tmp_path):
    sdir = tmp_path / 'agent-sessions' / 'sess-cp'
    _write_json(sdir / 'native-agent.json', _make_base_state('sess-cp'))
    _write_json(sdir / 'conversation-tasks.json', {
        'schema': 'tare.tools/conversation-tasks/1',
        'current': 'task-abc',
        'tasks': [{
            'id': 'task-abc', 'intent': 'deliver', 'stage': 'PENDING',
            'objective': 'Fix parser timeout without breaking UTF-8 decoding',
            'criteria': [f'Criterion #{i}' for i in range(1, 17)],
            'plan': {'sha256': 'a' * 64, 'units': [{'key': 'task-abc-u1'}, {'key': 'task-abc-u2'}]},
            'delivery': {'split_deliveries': [{'key': 'task-abc-u1', 'applied': True}]},
        }],
    })
    events = [{'kind': 'session_started', 'instruction': 'Fix parser timeout'}]
    # 1. Read file with scoped project instruction, then read a contiguous second range -> merged span [1, 100].
    events.extend(_effect_pair(
        'e1', 'read', {'repository': 'project', 'path': 'src/parser.py'},
        output={
            'start': 1, 'end': 50, 'sha256': '1' * 64, 'text': 'line1\n' * 10,
            'scoped_project_instructions': [{'repository': 'project', 'path': 'src/AGENTS.md',
                                             'sha256': '9' * 64, 'text': 'Never bypass parser validation.'}],
        },
    ))
    events.extend(_effect_pair(
        'e2', 'read', {'repository': 'project', 'path': 'src/parser.py'},
        output={'start': 51, 'end': 100, 'sha256': '1' * 64, 'text': 'line51\n' * 10},
    ))
    # 2. Five distinct failures + 1 unknown uncertain effect (incumbent operational_checkpoint keeps only last 2!).
    for idx in range(5):
        events.extend(_effect_pair(
            f'ef{idx}', 'edit', {'repository': 'project', 'path': f'src/f{idx}.py'},
            status='refused', output={'reason': f'hash_mismatch_{idx}'},
        ))
    # Snapshot BEFORE an unknown terminal mutation preserves merged read coverage span [1, 100].
    journal = _append_events(sdir, events)
    cp_before_term = json.loads(sc.selective_checkpoint(journal.snapshot(), writable={'project': ['src']}, custody_dir=sdir))
    cov = [r for r in cp_before_term['read_coverage_summary'] if r['path'] == 'src/parser.py']
    assert len(cov) == 1 and cov[0]['spans'] == [[1, 100]]

    # Append an unknown uncertain terminal effect: read_coverage_summary must clear safely (shell could mutate files),
    # while ALL 5 failure groups, the unknown effect, scoped instructions, and demand obligations remain preserved!
    for ev in _effect_pair('e-unk', 'terminal_start', {'command': 'pytest'},
                           status='unknown', output={'reason': 'process_lost_during_crash'}):
        journal.append(ev)
    cp = json.loads(sc.selective_checkpoint(journal.snapshot(), writable={'project': ['src']}, custody_dir=sdir))
    assert cp['selective_compaction_contract']['schema'] == sc.CHECKPOINT_SCHEMA
    assert cp['selective_compaction_contract']['authority_granted'] is False
    # All 5 open failure groups preserved (vs only 2 in incumbent operational_checkpoint!).
    assert len(cp['unresolved_failures']) == 5
    # Unknown effect preserved with explicit must_not_replay marker.
    assert len(cp['unknown_effects']) == 1 and cp['unknown_effects'][0]['must_not_replay'] is True
    # Scoped project instructions preserved intact.
    assert any(r['path'] == 'src/AGENTS.md' for r in cp['scoped_project_instructions'])
    # Read coverage safely cleared after uncertain terminal mutation.
    assert 'read_coverage_summary' not in cp
    # Active demand objective, criteria, and split progress preserved.
    ob = cp['active_demand_obligations']
    assert ob['task_id'] == 'task-abc' and len(ob['criteria']) == 16 and ob['criteria_truncated'] is False
    assert ob['split_units_total'] == 2 and ob['split_units_applied'] == ['task-abc-u1']


def test_analyze_session_compaction_detects_stale_reads_dropped_failures_orphaned_pairs_and_rereads(tmp_path):
    sdir = tmp_path / 'agent-sessions' / 'sess-pressure'
    _write_json(sdir / 'native-agent.json', _make_base_state('sess-pressure', window=10000))
    big_text = ('x = 1234567890\n') * 300  # ~4500 B
    events = [{'kind': 'session_started', 'instruction': 'Edit alpha.py and verify'}]
    # Duplicate read + read superseded by edit.
    events.extend(_effect_pair('r1', 'read', {'repository': 'project', 'path': 'src/a.py'},
                               output={'start': 1, 'end': 50, 'sha256': 'a' * 64, 'text': big_text}))
    events.extend(_effect_pair('r2', 'read', {'repository': 'project', 'path': 'src/a.py'},
                               output={'start': 1, 'end': 80, 'sha256': 'a' * 64, 'text': big_text}))
    events.extend(_effect_pair('ed1', 'edit', {'repository': 'project', 'path': 'src/a.py'},
                               output={'sha256': 'b' * 64}))
    # Read an unchanged file b.py before compaction, then re-read b.py after compaction.
    events.extend(_effect_pair('r-b1', 'read', {'repository': 'project', 'path': 'src/b.py'},
                               output={'start': 1, 'end': 20, 'sha256': 'c' * 64, 'text': 'keep\n' * 10}))
    # 4 failures before compaction.
    for i in range(4):
        events.extend(_effect_pair(f'f{i}', 'edit', {'repository': 'project', 'path': 'src/b.py'},
                                   status='refused', output={'reason': f'err_{i}'}))
    # Context counted over trigger (8500 / 10000 = 0.85 >= 0.80).
    events.append({'kind': 'context_counted', 'call_id': 'c1/model/1',
                   'count': {'context_window': 10000, 'input_tokens': 8500}})
    # Model tool call at sequence right before compaction whose effect is NOT in retained_sequences -> orphaned pair!
    events.append({'kind': 'model_returned', 'call_id': 'c1/model/2',
                   'reply': {'complete': True, 'tool_calls': [{'name': 'read', 'arguments_json': '{}'}]}})
    orphan_seq = len(events)  # 1-based sequence in NativeJournal
    events.append({'kind': 'context_summary_requested', 'call_id': 'c1/summary/1'})
    events.append({'kind': 'context_summary_rejected', 'call_id': 'c1/summary/1', 'reason': 'TARGET_NOT_REACHED'})
    events.append({
        'kind': 'context_activated', 'call_id': 'c1/summary/2',
        'retained_sequences': [orphan_seq],
        'observed_state': json.dumps({
            'observations': [{'tool': 'edit', 'status': 'refused', 'reason': 'err_3'}],
            'omitted_observations': 3,
        }),
    })
    # Post-compaction re-read of unchanged src/b.py (same sha256 'c'*64).
    events.extend(_effect_pair('r-b2', 'read', {'repository': 'project', 'path': 'src/b.py'},
                               output={'start': 1, 'end': 20, 'sha256': 'c' * 64, 'text': 'keep\n' * 10}))
    _append_events(sdir, events)

    audit = sc.analyze_session_compaction(sdir)
    assert audit['pressure']['under_pressure'] is True
    assert audit['safe_pre_reduction']['superseded_edited_reads'] == 2
    assert audit['safe_pre_reduction']['total_reclaimable_bytes'] > 8000
    assert audit['safe_pre_reduction']['tokens_estimate_only'] is True
    assert audit['recommendation'] == 'SAFE_PRE_REDUCTION_SUFFICIENT'
    assert audit['comparison']['arm_a_incumbent']['open_failures_retained'] == 1
    assert audit['comparison']['arm_b_selective']['open_failure_events_retained'] == 4
    assert audit['comparison']['arm_a_incumbent']['tool_pairs_intact'] is False
    assert audit['comparison']['post_compaction_rereads_same_sha'] == 1
    gap_codes = {g['code'] for g in audit['gaps']}
    assert {'COMPACTION_OPEN_FAILURES_DROPPED', 'COMPACTION_TOOL_PAIR_ORPHANED',
            'COMPACTION_TARGET_NOT_REACHED_WITH_STALE_READS', 'COMPACTION_POST_REREADS_DETECTED'} <= gap_codes

    # Integrated cleanly into context_recall.inspect_session_context() and render_report().
    rec_report = context_recall.inspect_session_context(sdir)
    assert rec_report['compaction_continuity']['recommendation'] == 'SAFE_PRE_REDUCTION_SUFFICIENT'
    rendered = context_recall.render_report(rec_report)
    assert 'Selective compaction continuity (DEC-08' in rendered


def test_low_pressure_session_recommends_no_compaction_needed(tmp_path):
    sdir = tmp_path / 'agent-sessions' / 'sess-calm'
    _write_json(sdir / 'native-agent.json', _make_base_state('sess-calm', window=100000))
    _append_events(sdir, [
        {'kind': 'session_started', 'instruction': 'Quick read'},
        {'kind': 'context_counted', 'call_id': 'c/model/1',
         'count': {'context_window': 100000, 'input_tokens': 2000}},
        *_effect_pair('r1', 'read', {'repository': 'project', 'path': 'src/a.py'},
                      output={'start': 1, 'end': 10, 'sha256': 'a' * 64, 'text': 'ok\n'}),
    ])
    audit = sc.analyze_session_compaction(sdir)
    assert audit['pressure']['under_pressure'] is False
    assert audit['recommendation'] == 'NO_COMPACTION_NEEDED'
    assert audit['gaps'] == []


def test_evaluate_compaction_cohort_and_cli(tmp_path, capsys):
    # Create 10 synthetic compacted sessions with dropped failures -> verifies PROMOTE_OPT_IN_B gate.
    for idx in range(10):
        sdir = tmp_path / 'agent-sessions' / f'sess-{idx:02d}'
        _write_json(sdir / 'native-agent.json', _make_base_state(f'sess-{idx:02d}', window=10000))
        evs = [{'kind': 'session_started', 'instruction': f'Task {idx}'}]
        for f in range(4):
            evs.extend(_effect_pair(f'f{f}', 'edit', {'repository': 'project', 'path': 'src/x.py'},
                                    status='refused', output={'reason': f'fail_{f}'}))
        evs.append({'kind': 'context_counted', 'call_id': 'c/model/1',
                    'count': {'context_window': 10000, 'input_tokens': 8500}})
        evs.append({'kind': 'context_summary_requested', 'call_id': 'c/summary/1'})
        evs.append({'kind': 'context_activated', 'call_id': 'c/summary/1', 'retained_sequences': []})
        _append_events(sdir, evs)

    report = sc.evaluate_compaction_cohort([tmp_path])
    assert report['compacted_sessions'] == 10
    assert report['summary']['open_failure_events_before'] == 40
    assert report['summary']['arm_a_open_failures_retained'] == 20  # 2 per session in operational_checkpoint
    assert report['summary']['arm_b_open_failures_retained'] == 40  # 4 per session in selective_checkpoint
    assert report['verdict'] == 'PROMOTE_OPT_IN_B'

    assert sc.main(['contract', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['schema'] == sc.CONTRACT_SCHEMA
    assert sc.main(['eval', '--storage', str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert 'PROMOTE_OPT_IN_B' in out
