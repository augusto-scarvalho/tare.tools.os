"""Offline regression tests for AQA-02 deterministic efficiency (#5) and compact local plan revision (#7)."""
import json

import pytest

from relay import heads_up, planning_tools
from relay.native_agent import COMPACT_CONTEXT_TRIGGER_LIMIT, COMPACT_READ_MAX_BYTES, COMPACT_READ_MAX_LINES


def test_heads_up_skips_writer_on_zero_evidence_turns_even_at_cadence(monkeypatch):
    monkeypatch.setattr(heads_up, 'enabled', lambda: True)
    called = []
    monkeypatch.setattr(heads_up, 'write', lambda *a, **kw: (called.append((a, kw)), ([], []))[1])
    logged = []
    monkeypatch.setattr('relay.turn_engine.judge_log', lambda kind, row: logged.append((kind, row)))

    pace = {'since': heads_up.EVERY + 5, 'held': []}
    turn = {'request': 'thanks, sounds good', 'reply': 'Happy to help!', 'steps': []}
    result = heads_up.notes(turn, pace=pace)
    assert result == []
    assert called == []
    assert pace['since'] == heads_up.EVERY + 5
    assert pace['held'] == []
    assert logged and logged[-1][1]['forwarded'] is None

    # Once a turn has actual tool steps, cadence/score forwarding resumes normally.
    step_turn = {
        'request': 'run tests',
        'reply': 'Done.',
        'steps': [{'tool': 'read', 'subject': 'app.py', 'status': 'succeeded'}],
    }
    heads_up.notes(step_turn, pace=pace)
    assert len(called) == 1
    assert pace['since'] == 0


def test_heads_up_said_already_short_circuits_on_literal_substring_without_jev(monkeypatch):
    jev_calls = []
    monkeypatch.setattr(
        'relay.turn_engine.judge_many',
        lambda *a, **kw: (jev_calls.append(a), {'yes': {'already_said': 0.2}})[1],
    )
    turn = {'reply': 'All 12 unit tests passed,  and   the lockfile remained untouched.'}
    # Same text with different casing/whitespace -> 1.0 deterministically, zero Jev calls.
    assert heads_up.said_already(turn, 'all 12 unit tests passed, and the lockfile remained untouched.') == 1.0
    assert jev_calls == []

    # Paraphrased / non-matching note still delegates to Jev.
    assert heads_up.said_already(turn, 'Consider updating the lockfile after the dependency bump.') == 0.2
    assert len(jev_calls) == 1

    # Negated / embedded clause must NOT be suppressed without Jev.
    negated_turn = {'reply': 'It is not true that the migration deletes all existing records.'}
    assert heads_up.said_already(negated_turn, 'The migration deletes all existing records.') == 0.2
    assert len(jev_calls) == 2

    # Short token (< 16 chars) never triggers false literal suppression.
    assert heads_up.said_already({'reply': 'Tests passed.'}, 'passed') == 0.2
    assert len(jev_calls) == 3


def test_critic_revision_prompt_explicitly_requires_compact_plan_under_32kib():
    assert '32 KiB' in planning_tools.CRITIC_REVISION
    assert 'omit long code or prose quotes' in planning_tools.CRITIC_REVISION


@pytest.mark.parametrize('role', ['auditor', 'plan-auditor'])
@pytest.mark.parametrize('delegated_leaf', [False, True])
def test_agy_projection_extends_duplicate_read_elision_and_compact_bounds_to_auditors(
        tmp_path, role, delegated_leaf):
    from relay import native_agent
    from test_compact_context_and_compaction_fallback import _VendorStubClient, _cli_deployment

    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'big.py').write_text(''.join(f'line_{i} = {i}\n' for i in range(1, 161)), encoding='utf-8')
    custody = tmp_path / 'custody'

    config = {
        'schema': 'tare.tools/native-agent-config/1',
        'repositories': {'repo': str(repo)},
        'writable': {},
        'verifiers': {},
        'role': role,
        'capabilities': ['read', 'list', 'search'],
        'index_states': {},
        'context_policy': {},
    }
    dep = _cli_deployment(tmp_path, dep_id='agy-gemini-4-carbon-cli', endpoint='cli://agy', model='gemini-4-carbon-high')
    client = _VendorStubClient('cli://agy', 'gemini-4-carbon-high', [
        [('read', {'repository': 'repo', 'path': 'big.py', 'start': 1, 'end': 160})],
        [('read', {'repository': 'repo', 'path': 'big.py', 'start': 1, 'end': 160})],
        [('tare_deliver', {'summary': 'Reviewed big.py.'})],
    ])
    result = native_agent.run_session(
        config, dep, custody, 'Audit big.py.', client=client, delegated_leaf=delegated_leaf,
    )
    assert result['status'] == 'PROPOSED' and len(client.calls) == 3
    saved = json.loads((custody / 'native-agent.json').read_text(encoding='utf-8'))
    assert saved.get('elide_duplicate_reads') is True
    assert saved.get('elide_edited_reads') is None
    assert 'Covered verbatim by a later read' in client.calls[2][1]['prompt']
    if not delegated_leaf:
        assert native_agent.COMPACT_AUDITOR_GUIDANCE in client.calls[0][1]['system']
        assert native_agent.COMPACT_CONTEXT_GUIDANCE not in client.calls[0][1]['system']
        assert saved.get('compact_context_guidance') is True
        assert saved.get('read_max_lines') == COMPACT_READ_MAX_LINES
        assert saved.get('read_max_bytes') == COMPACT_READ_MAX_BYTES
    else:
        assert 'read_max_lines' not in saved
