"""Executable reconstructability proof for `information-survival`:
- Full deterministic state recovery from raw hash-chained `journal.jsonl` + snapshots even when derived
  summaries (`outcome.json`, `usage.json`, `heads-up.json`) are deleted.
- Fail-closed detection of journal tampering, torn trailing writes, and typed staleness between raw logs
  and derived snapshots.
- Non-circular lineage links for `information-survival` in `work-graph.json`.
"""
import hashlib
import json
from pathlib import Path

import pytest

from compute_plane.native_journal import NativeJournal, custody_lock, read_json, save_json


REPO_ROOT = Path(__file__).resolve().parents[1]


def reconstruct_session_from_raw(custody_dir: Path) -> dict:
    """Reconstruct authoritative session timeline, tool trace, and terminal state solely from raw
    `journal.jsonl` and `native-agent.json`, flagging typed staleness if derived `outcome.json` drifts."""
    journal = NativeJournal(custody_dir / 'journal.jsonl')
    snap = journal.snapshot()
    events = [record.event() for record in snap.records]
    meta = read_json(custody_dir / 'native-agent.json')

    session_started = next((e for e in events if e.get('kind') == 'session_started'), None)
    user_messages = [e for e in events if e.get('kind') == 'user_message']
    model_returns = [e for e in events if e.get('kind') == 'model_returned']
    effects_req = [e for e in events if e.get('kind') == 'effect_requested']
    effects_ret = [e for e in events if e.get('kind') == 'effect_returned']
    terminals = [e for e in events if e.get('kind') == 'terminal']

    last_terminal = terminals[-1] if terminals else None
    reconstructed = {
        'session_id': (session_started or {}).get('session_id') or meta.get('session_id'),
        'role': (session_started or {}).get('role') or meta.get('role'),
        'event_count': len(events),
        'next_sequence': snap.next_sequence,
        'journal_sha256': hashlib.sha256((custody_dir / 'journal.jsonl').read_bytes()).hexdigest(),
        'user_turns': len(user_messages),
        'model_calls': len(model_returns),
        'tool_sequence': [e['tool_call']['name'] for e in effects_req if isinstance(e.get('tool_call'), dict)],
        'pending_effects': len(effects_req) - len(effects_ret),
        'status': (last_terminal or {}).get('status') or 'IN_PROGRESS',
        'stale_derived': [],
    }

    outcome_path = custody_dir / 'outcome.json'
    if outcome_path.is_file():
        derived = read_json(outcome_path)
        if derived.get('status') != reconstructed['status']:
            reconstructed['stale_derived'].append({
                'artifact': 'outcome.json',
                'kind': 'STATUS_DRIFT',
                'derived': derived.get('status'),
                'authoritative': reconstructed['status'],
            })
        if derived.get('model_calls') != reconstructed['model_calls']:
            reconstructed['stale_derived'].append({
                'artifact': 'outcome.json',
                'kind': 'MODEL_CALL_COUNT_DRIFT',
                'derived': derived.get('model_calls'),
                'authoritative': reconstructed['model_calls'],
            })
    return reconstructed


def _write_realistic_custody_session(custody: Path) -> None:
    custody.mkdir(parents=True, exist_ok=True)
    with custody_lock(custody):
        save_json(custody / 'native-agent.json', {
            'schema': 'tare.tools/native-agent/1',
            'session_id': 'sess-info-survival-01',
            'role': 'coordinator',
        })
        journal = NativeJournal(custody / 'journal.jsonl')
        journal.append({'kind': 'session_started', 'session_id': 'sess-info-survival-01', 'role': 'coordinator'})
        journal.append({'kind': 'user_message', 'message_id': 'm1', 'text': 'Inspect module state'})
        journal.append({'kind': 'model_requested', 'invocation_id': 'inv-1'})
        journal.append({
            'kind': 'effect_requested',
            'effect_id': 'inv-1/effect/1',
            'tool_call': {'call_id': 'c1', 'name': 'read', 'arguments_json': '{"path":"a.py"}'},
        })
        journal.append({'kind': 'effect_returned', 'effect_id': 'inv-1/effect/1', 'ok': True})
        journal.append({'kind': 'model_returned', 'invocation_id': 'inv-1', 'reply': 'Done'})
        journal.append({'kind': 'terminal', 'status': 'PROPOSED', 'reason': 'completed'})
        save_json(custody / 'outcome.json', {'status': 'PROPOSED', 'model_calls': 1})
        save_json(custody / 'usage.json', {'tokens': {'in': 120, 'out': 30}})
        save_json(custody / 'heads-up.json', {'notes': []})


def test_full_state_reconstructs_deterministically_after_deleting_derived_summaries(tmp_path):
    """Deleting derived outcome/usage/heads-up caches loses zero authoritative state."""
    custody = tmp_path / 'custody'
    _write_realistic_custody_session(custody)

    baseline = reconstruct_session_from_raw(custody)
    assert baseline['session_id'] == 'sess-info-survival-01'
    assert baseline['status'] == 'PROPOSED'
    assert baseline['model_calls'] == 1
    assert baseline['tool_sequence'] == ['read']
    assert baseline['pending_effects'] == 0
    assert baseline['stale_derived'] == []

    # Remove all derived/presentation artifacts; raw hash-chained journal + snapshot remain.
    for derived_name in ('outcome.json', 'usage.json', 'heads-up.json'):
        (custody / derived_name).unlink()

    recovered = reconstruct_session_from_raw(custody)
    assert recovered == baseline


def test_typed_staleness_detected_when_derived_outcome_drifts_from_raw_journal(tmp_path):
    """A stale derived outcome.json never silently overrides authoritative raw journal truth."""
    custody = tmp_path / 'custody'
    _write_realistic_custody_session(custody)
    # Overwrite derived outcome.json with stale/wrong status and count.
    save_json(custody / 'outcome.json', {'status': 'RUNNING', 'model_calls': 0})

    recovered = reconstruct_session_from_raw(custody)
    assert recovered['status'] == 'PROPOSED'
    assert recovered['model_calls'] == 1
    kinds = {item['kind'] for item in recovered['stale_derived']}
    assert kinds == {'STATUS_DRIFT', 'MODEL_CALL_COUNT_DRIFT'}


def test_journal_tamper_and_torn_trailing_write_fail_closed(tmp_path):
    """Raw journal hash-chain rejects both 1-byte mutation and torn crash-truncated trailing frames."""
    custody = tmp_path / 'tamper'
    _write_realistic_custody_session(custody)
    jpath = custody / 'journal.jsonl'
    raw = jpath.read_bytes()

    # 1. Single-byte content tamper inside an existing event must fail chain/identity check.
    tampered = raw.replace(b'Inspect module state', b'Inspect module statX', 1)
    assert tampered != raw
    jpath.write_bytes(tampered)
    with pytest.raises(ValueError, match='native_journal_identity_or_chain_invalid'):
        NativeJournal(jpath)

    # 2. Torn trailing write without newline must fail closed (never silently truncated).
    jpath.write_bytes(raw + b'{"sequence":99,"previous":"abc')
    with pytest.raises(ValueError, match='native_journal_incomplete_or_over_budget'):
        NativeJournal(jpath)


def test_work_graph_information_survival_has_no_circular_milestone_dependency():
    """Verify work-graph.json preserves forward lineage into `information-survival` without any
    reverse blocking dependency onto active milestones (`x03`, `p10`)."""
    wg = json.loads((REPO_ROOT / 'work-graph.json').read_text(encoding='utf-8'))
    edges = wg['edges']
    incoming = {(e['from'], e['type']) for e in edges if e['to'] == 'information-survival'}
    assert ('x03', 'LINEAGE_TO') in incoming
    assert ('source-truth-incident', 'EVIDENCE_FOR') in incoming

    # `information-survival` must not feed back into `x03` or `p10`.
    adj = {}
    for e in edges:
        adj.setdefault(e['from'], []).append(e['to'])
    seen, stack = set(), ['information-survival']
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        stack.extend(adj.get(node, ()))
    assert 'x03' not in seen
    assert 'p10' not in seen
