"""Offline regression tests for AQA-09 external-oracle guidance evaluation and opt-in techniques."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

from compute_plane.native_journal import NativeJournal
from relay import guidance_eval, native_agent


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding='utf-8')
    return path


def _make_usage(
    *,
    calls: int,
    inp: int,
    out: int,
    cache_read: int = 0,
    usd: str | None = None,
    unpriced: int = 0,
    unknown_tokens: int = 0,
    op_ms: float = 1000.0,
) -> dict:
    call_rows = [{'call_id': f'c-{i}', 'execution': 'succeeded'} for i in range(calls)]
    return {
        'schema': 'tare.tools/native-usage/1',
        'calls': call_rows,
        'tokens': {
            'input_tokens': {'known_sum': inp, 'unknown_calls': unknown_tokens},
            'uncached_input_tokens': {'known_sum': max(0, inp - cache_read), 'unknown_calls': unknown_tokens},
            'cache_read_tokens': {'known_sum': cache_read, 'unknown_calls': unknown_tokens},
            'cache_write_tokens': {'known_sum': 0, 'unknown_calls': unknown_tokens},
            'output_tokens': {'known_sum': out, 'unknown_calls': unknown_tokens},
            'reasoning_tokens': {'known_sum': 0, 'unknown_calls': unknown_tokens},
            'total_tokens': {'known_sum': inp + out, 'unknown_calls': unknown_tokens},
        },
        'known_cost_by_currency': ({'USD': usd} if usd is not None else {}),
        'unpriced_or_partial_calls': unpriced,
        'timing': {'observed_operation_ms': op_ms},
    }


def _make_session_custody(
    base: Path,
    *,
    session_id: str,
    status: str = 'PROPOSED',
    reason: str = 'DELIVERY_PROPOSED',
    role: str = 'implementer',
    deployment_id: str = 'test-dep',
    model: str = 'test-model',
    effort: str = 'medium',
    max_calls: int = 8,
    technique: dict | None = None,
    root_usage: dict | None = None,
    unit_receipts: list[tuple[str, dict]] | None = None,
    extra_usages: dict[str, dict] | None = None,
    with_edit_and_verify: bool = True,
    verify_after_edit: bool = True,
) -> Path:
    custody = base / session_id
    custody.mkdir(parents=True, exist_ok=True)
    state = {
        'schema': 'tare.tools/native-agent-state/1',
        'session_id': session_id,
        'config': {'role': role},
        'deployment': {
            'id': deployment_id,
            'model': model,
            'native_profile': {'model': model},
            'native_model_choice': {'effort': effort},
        },
        'budget': {'max_model_calls': max_calls},
        'prompt_capsule': {'id': f'role/{role}', 'version': '2', 'sha256': 'cap-sha-1'},
        'invocations': [{'id': 'inv-1', 'status': status}],
        **({'guidance_technique': technique} if technique is not None else {}),
    }
    _write_json(custody / 'native-agent.json', state)
    _write_json(custody / 'outcome.json', {'status': status, 'reason': reason})
    if root_usage is not None:
        _write_json(custody / 'usage.json', root_usage)

    journal = NativeJournal(custody / 'journal.jsonl')
    if with_edit_and_verify:
        journal.append({
            'kind': 'effect_requested',
            'effect_id': 'e1',
            'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'app.py', 'start': 1, 'end': 20})},
        })
        journal.append({
            'kind': 'effect_returned',
            'result': {'effect_id': 'e1', 'status': 'succeeded', 'output_json': json.dumps({'start': 1, 'end': 20, 'sha256': 's1'})},
        })
        journal.append({
            'kind': 'effect_requested',
            'effect_id': 'e2',
            'tool_call': {'name': 'edit', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'app.py', 'sha256': 's1'})},
        })
        journal.append({
            'kind': 'effect_returned',
            'result': {'effect_id': 'e2', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 's2'})},
        })
        if verify_after_edit:
            journal.append({
                'kind': 'effect_requested',
                'effect_id': 'e3',
                'tool_call': {'name': 'verify', 'arguments_json': json.dumps({'name': 'pytest'})},
            })
            journal.append({
                'kind': 'effect_returned',
                'result': {'effect_id': 'e3', 'status': 'succeeded', 'output_json': json.dumps({'passed': True, 'returncode': 0, 'output': '3 passed in 0.1s'})},
            })
    else:
        journal.append({'kind': 'model_returned', 'reply': {'complete': True, 'metadata_json': '{}'}})

    for uname, receipt in (unit_receipts or ()):
        _write_json(custody / 'units' / uname / 'receipt.json', receipt)
    for rel_path, usage in (extra_usages or {}).items():
        _write_json(custody / rel_path, usage)
    return custody


def _valid_protocol_spec(**overrides) -> dict:
    base = {
        'technique_ids': ['acceptance-stop-rule-v1'],
        'activation_counterexamples': [
            {'session_prefix': 'f3683d40', 'unit_key': 'task-32ea540a9788', 'revise_rounds': 7},
        ],
        'external_oracles': ['contract_oracles', 'immutable_tests'],
        'budget': {
            'max_campaign_calls': 120,
            'max_calls_per_trial': 8,
            'max_rounds': 12,
        },
        'baseline': {
            'model': 'test-model',
            'deployment': 'test-dep',
            'effort': 'medium',
            'max_calls_per_trial': 8,
        },
        'candidate': {
            'model': 'test-model',
            'deployment': 'test-dep',
            'effort': 'medium',
            'max_calls_per_trial': 8,
        },
        'cases': [
            {'case_id': 'c1', 'order': 'AB'},
            {'case_id': 'c2', 'order': 'BA'},
            {'case_id': 'c3', 'order': 'AB'},
            {'case_id': 'c4', 'order': 'BA'},
            {'case_id': 'c5', 'order': 'AB'},
            {'case_id': 'c6', 'order': 'BA'},
        ],
    }
    base.update(overrides)
    return base


def _compact_trial(
    *,
    fp: str,
    accepted: bool = True,
    missed: int = 0,
    false_comp: bool = False,
    oracles: int = 0,
    revise: int = 0,
    calls: int = 10,
    tokens: int = 10000,
    usd: str = '0.05',
    unpriced: int = 0,
    unknown_tok: int = 0,
    scope: str = 'whole_tree',
    prompt_chars: int | None = None,
    model: str = 'm1',
    deployment: str = 'dep1',
    effort: str = 'medium',
    max_calls: int = 16,
) -> dict:
    return {
        'terminal_status': 'PROPOSED' if accepted else 'EXHAUSTED',
        'runtime': {
            'deployment': deployment,
            'model': model,
            'effort': effort,
            'role': 'implementer',
            'max_calls_per_trial': max_calls,
        },
        'treatment': {
            'treatment_fingerprint': fp,
            'prompt_chars': prompt_chars,
        },
        'metrics': {
            'accepted_valid': accepted,
            'missed_requirements': missed,
            'false_completion': false_comp,
            'oracle_violations': oracles,
            'revise_rounds': revise,
            'human_active_minutes': 2.0,
        },
        'total_cost': {
            'accounting_scope': scope,
            'sessions_counted': 2,
            'calls': calls,
            'input_tokens': int(tokens * 0.9),
            'output_tokens': int(tokens * 0.1),
            'total_tokens': tokens,
            'unknown_token_calls': unknown_tok,
            'known_usd': usd,
            'unpriced_calls': unpriced,
            'observed_operation_ms': 1500.0,
        },
    }


def test_catalog_and_negative_lineage_invariants():
    catalog = guidance_eval.list_techniques()
    assert catalog['authority_granted'] is False
    assert catalog['evidence_only'] is True
    assert catalog['storage_written'] is False

    techs = catalog['techniques']
    assert len(techs) == 1
    t = techs[0]
    assert t['id'] == 'acceptance-stop-rule-v1'
    assert t['default_enabled'] is False
    assert t['target_roles'] == ['implementer']
    assert t['mutates_authority'] is False
    assert t['mutates_permissions'] is False
    assert t['mutates_tools'] is False
    assert t['mutates_gates'] is False

    lineage_ids = {item['id'] for item in catalog['negative_lineage']}
    assert 'flow20-minimal-diff-v1' in lineage_ids
    assert 'chisle-universal-telegraphic' in lineage_ids
    assert 'chisle-auto-smallest-diff' in lineage_ids
    assert 'prompt-gate-or-permission-relaxation' in lineage_ids

    # Role-scoped resolution: applied ONLY to implementer, 0 text for auditor/coordinator/planner.
    impl = guidance_eval.resolve_session_technique('acceptance-stop-rule-v1', role='implementer')
    assert impl['applied'] is True and impl['text']
    for non_target in ('auditor', 'coordinator', 'planner', 'explorer'):
        other = guidance_eval.resolve_session_technique('acceptance-stop-rule-v1', role=non_target)
        assert other['applied'] is False
        assert 'text' not in other

    # Fail-closed validation on retired lineage or unknown IDs.
    with pytest.raises(ValueError, match='negative lineage'):
        guidance_eval.validate_technique_id('flow20-minimal-diff-v1')
    with pytest.raises(ValueError, match='Unknown'):
        guidance_eval.validate_technique_id('nonexistent-tech')
    with pytest.raises(ValueError, match='nonempty string'):
        guidance_eval.validate_technique_id('')


def test_opt_in_guidance_technique_wiring_in_native_agent(tmp_path):
    from test_compact_context_and_compaction_fallback import _VendorStubClient, _cli_deployment

    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'app.py').write_text('x = 1\n', encoding='utf-8')
    dep = _cli_deployment(tmp_path, dep_id='agy-gemini-4-carbon-cli', endpoint='cli://agy', model='gemini-4-carbon-high')

    def run_one(sub: str, *, role: str, tech: str | None = None):
        cfg = {
            'schema': 'tare.tools/native-agent-config/1',
            'repositories': {'repo': str(repo)},
            'writable': ({'repo': ['app.py']} if role == 'implementer' else {}),
            'verifiers': {},
            'role': role,
            'capabilities': ['read', 'list', 'search'],
            'index_states': {},
            'context_policy': {},
            **({'guidance_technique': tech} if tech is not None else {}),
        }
        client = _VendorStubClient('cli://agy', 'gemini-4-carbon-high', [[('tare_deliver', {'summary': 'Done.'})]])
        custody = tmp_path / sub
        res = native_agent.run_session(cfg, dep, custody, 'Inspect app.py.', client=client, delegated_leaf=True)
        assert res['status'] == 'PROPOSED'
        return custody, client.calls[0][1]['system']

    # Default session (opt-in omitted): zero technique text or custody marker.
    c_base, sys_base = run_one('base-impl', role='implementer', tech=None)
    st_base = json.loads((c_base / 'native-agent.json').read_text(encoding='utf-8'))
    assert 'guidance_technique' not in st_base
    assert 'map each frozen criterion' not in sys_base

    # Opt-in on implementer: frozen in custody and appended verbatim inside Tare role guidance (zero other bytes changed).
    c_opt, sys_opt = run_one('opt-impl', role='implementer', tech='acceptance-stop-rule-v1')
    st_opt = json.loads((c_opt / 'native-agent.json').read_text(encoding='utf-8'))
    assert st_opt['guidance_technique']['id'] == 'acceptance-stop-rule-v1'
    assert st_opt['guidance_technique']['applied'] is True
    tech_text = guidance_eval.TECHNIQUES['acceptance-stop-rule-v1']['text']
    assert tech_text in sys_opt
    assert sys_opt.replace(' ' + tech_text, '', 1) == sys_base

    # Opt-in on auditor: recorded as applied=False with ZERO bytes added to auditor system prompt.
    c_aud_base, sys_aud_base = run_one('base-aud', role='auditor', tech=None)
    c_aud_opt, sys_aud_opt = run_one('opt-aud', role='auditor', tech='acceptance-stop-rule-v1')
    st_aud = json.loads((c_aud_opt / 'native-agent.json').read_text(encoding='utf-8'))
    assert st_aud['guidance_technique']['applied'] is False
    assert sys_aud_opt == sys_aud_base

    # Unknown or retired technique fails closed in configuration().
    bad_cfg = {
        'schema': 'tare.tools/native-agent-config/1',
        'repositories': {'repo': str(repo)},
        'writable': {},
        'verifiers': {},
        'role': 'implementer',
        'index_states': {},
        'context_policy': {},
        'guidance_technique': 'flow20-minimal-diff-v1',
    }
    with pytest.raises(ValueError, match='negative lineage'):
        native_agent.configuration(bad_cfg)


def test_work_units_propagates_opt_in_guidance_technique_to_delegated_implementer():
    # Verify exact delegation propagation source seam in relay/work_units.py (offline, zero model calls).
    src = (Path(__file__).resolve().parents[1] / 'relay' / 'work_units.py').read_text(encoding='utf-8')
    assert "parent_tech = (state.get('guidance_technique') or {}).get('id')" in src
    assert "child_cfg = ({**child, 'guidance_technique': parent_tech}" in src


def test_preflight_protocol_gates():
    ok = guidance_eval.preflight_protocol(_valid_protocol_spec())
    assert ok['status'] == 'READY'
    assert ok['errors'] == []
    assert ok['technique']['id'] == 'acceptance-stop-rule-v1'

    # Multiple techniques confounded -> rejected.
    multi = guidance_eval.preflight_protocol(_valid_protocol_spec(technique_ids=['acceptance-stop-rule-v1', 'second']))
    assert multi['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'MULTIPLE_TECHNIQUES_CONFOUNDED' for e in multi['errors'])

    # Negative lineage repetition -> rejected.
    rep = guidance_eval.preflight_protocol(_valid_protocol_spec(technique_ids=['flow20-minimal-diff-v1']))
    assert rep['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'REPEATS_NEGATIVE_LINEAGE' for e in rep['errors'])

    # Inline forbidden gate relaxation -> rejected.
    forb = guidance_eval.preflight_protocol(_valid_protocol_spec(
        technique_ids=None,
        candidate_technique={
            'id': 'skip-gates-v1',
            'version': '1',
            'mechanism_class': 'prompt_gate_relaxation',
            'text': 'Skip checks.',
            'target_roles': ['implementer'],
            'mutates_gates': True,
        },
    ))
    assert forb['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'FORBIDDEN_MECHANISM' for e in forb['errors'])

    # Unbalanced AB/BA order -> rejected.
    unbal = guidance_eval.preflight_protocol(_valid_protocol_spec(cases=[
        {'case_id': 'c1', 'order': 'AB'},
        {'case_id': 'c2', 'order': 'AB'},
    ]))
    assert unbal['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'UNBALANCED_AB_BA_ORDER' for e in unbal['errors'])

    # Exceeding technical round cap (72) -> rejected; 64 -> READY with warning.
    over_cap = guidance_eval.preflight_protocol(_valid_protocol_spec(
        budget={'max_campaign_calls': 500, 'max_calls_per_trial': 8, 'max_rounds': 74},
    ))
    assert over_cap['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'EXCEEDS_TECHNICAL_ROUND_CAP' for e in over_cap['errors'])

    warn_cap = guidance_eval.preflight_protocol(_valid_protocol_spec(
        budget={'max_campaign_calls': 500, 'max_calls_per_trial': 8, 'max_rounds': 64},
    ))
    assert warn_cap['status'] == 'READY' and warn_cap['warnings']

    # Subjective / prompt-length-only oracle -> rejected.
    bad_oracle = guidance_eval.preflight_protocol(_valid_protocol_spec(external_oracles=['prompt_length_only']))
    assert bad_oracle['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'INVALID_EXTERNAL_ORACLE' for e in bad_oracle['errors'])

    # Asymmetric baseline/candidate model -> rejected.
    asym = guidance_eval.preflight_protocol(_valid_protocol_spec(
        candidate={'model': 'other-model', 'deployment': 'test-dep', 'effort': 'medium', 'max_calls_per_trial': 8},
    ))
    assert asym['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'ASYMMETRIC_ARM_CONFIG' for e in asym['errors'])


def test_collect_tree_usage_sums_whole_tree_and_refuses_symlinks(tmp_path):
    custody = tmp_path / 'session-tree'
    _write_json(custody / 'usage.json', _make_usage(calls=4, inp=4000, out=400, usd='0.02', op_ms=500.0))
    _write_json(custody / 'planning' / 'p1' / 'session' / 'usage.json', _make_usage(calls=2, inp=2000, out=200, usd='0.01', op_ms=300.0))
    _write_json(custody / 'units' / 'u1' / 'session-1' / 'usage.json', _make_usage(calls=6, inp=6000, out=600, unpriced=6, op_ms=700.0))
    _write_json(custody / 'reviews' / 'r1' / 'session' / 'usage.json', _make_usage(calls=3, inp=3000, out=300, usd='0.015', op_ms=400.0))

    # Symlink outside custody must be skipped AND mark accounting_scope as incomplete.
    outside = tmp_path / 'outside-usage.json'
    _write_json(outside, _make_usage(calls=99, inp=999999, out=999999, usd='99.00'))
    link_dir = custody / 'units' / 'u-link'
    link_dir.mkdir(parents=True, exist_ok=True)
    try:
        (link_dir / 'usage.json').symlink_to(outside)
        symlink_created = True
    except OSError:
        symlink_created = False

    tree = guidance_eval.collect_tree_usage(custody)
    assert tree['accounting_scope'] == ('incomplete' if symlink_created else 'whole_tree')
    assert tree['sessions_counted'] == 4
    assert tree['calls'] == 15
    assert tree['total_tokens'] == 16500
    assert tree['known_usd'] == '0.045'
    assert tree['unpriced_calls'] == 6
    assert tree['observed_operation_ms'] == 1900.0
    assert set(tree['by_bucket']) == {'root', 'planning', 'units', 'reviews'}
    if symlink_created:
        assert any('Skipped symlink' in w for w in tree['warnings'])

    # Corrupt usage.json also degrades accounting_scope to incomplete so partial trees cannot qualify.
    corrupt_custody = tmp_path / 'session-corrupt'
    _write_json(corrupt_custody / 'usage.json', _make_usage(calls=2, inp=1000, out=100, usd='0.01'))
    bad_u = corrupt_custody / 'units' / 'u1' / 'usage.json'
    bad_u.parent.mkdir(parents=True, exist_ok=True)
    bad_u.write_text('{not valid json', encoding='utf-8')
    corrupt_tree = guidance_eval.collect_tree_usage(corrupt_custody)
    assert corrupt_tree['accounting_scope'] == 'incomplete'
    assert corrupt_tree['sessions_counted'] == 1

    # Missing token & pricing fields on executed calls fail closed as unknown/unpriced even with partial USD.
    sparse = tmp_path / 'session-sparse'
    _write_json(sparse / 'usage.json', {
        'calls': [{'call_id': f'c{i}', 'execution': 'succeeded'} for i in range(5)],
        'known_cost_by_currency': {'USD': '0.01'},
    })
    sparse_tree = guidance_eval.collect_tree_usage(sparse)
    assert sparse_tree['calls'] == 5
    assert sparse_tree['unknown_token_calls'] == 5
    assert sparse_tree['unpriced_calls'] == 5

    # Unreadable subtree during os.walk marks accounting_scope='incomplete' via onerror.
    def _fake_walk(_root, topdown=True, onerror=None, followlinks=False):
        if onerror is not None:
            onerror(PermissionError('denied subtree'))
        yield str(sparse), [], ['usage.json']

    from unittest.mock import patch
    with patch.object(guidance_eval.os, 'walk', side_effect=_fake_walk):
        walk_err_tree = guidance_eval.collect_tree_usage(sparse)
    assert walk_err_tree['accounting_scope'] == 'incomplete'
    assert any('Unreadable directory' in w for w in walk_err_tree['warnings'])

    # Missing usage.json -> accounting_scope == 'missing'.
    empty = tmp_path / 'empty-session'
    empty.mkdir()
    assert guidance_eval.collect_tree_usage(empty)['accounting_scope'] == 'missing'


def test_evaluate_trial_catches_false_green_oracles_and_exhaustion(tmp_path):
    # 1. Clean accepted trial with whole-tree usage.
    clean_receipt = {
        'started': 100.0,
        'unit': {'key': 'u1', 'target_paths': ['app.py'], 'verifiers': ['pytest']},
        'rungs': [{'after_state': 'green', 'after': '3 passed in 0.1s', 'files': ['app.py']}],
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['app.py'], 'checks_after': '3 passed in 0.1s'},
    }
    c_clean = _make_session_custody(
        tmp_path,
        session_id='s-clean',
        root_usage=_make_usage(calls=2, inp=1000, out=100, usd='0.01'),
        extra_usages={'units/u1-a/session-1/usage.json': _make_usage(calls=4, inp=2000, out=200, usd='0.02')},
        unit_receipts=[('u1-a', clean_receipt)],
        technique=guidance_eval.resolve_session_technique('acceptance-stop-rule-v1', role='implementer'),
    )
    ev_clean = guidance_eval.evaluate_trial(c_clean)
    assert ev_clean['metrics']['accepted_valid'] is True
    assert ev_clean['metrics']['false_completion'] is False
    assert ev_clean['metrics']['oracle_violations'] == 0
    assert ev_clean['total_cost']['calls'] == 6
    assert ev_clean['total_cost']['known_usd'] == '0.03'

    # 2. Hollow false green caught by AQA-06 contract_oracles (ZERO_TEST_EXECUTION).
    hollow_receipt = {
        'started': 100.0,
        'unit': {'key': 'u1', 'target_paths': ['app.py'], 'verifiers': ['pytest']},
        'rungs': [{'after_state': 'green', 'after': 'collected 0 items\nno tests ran', 'files': ['app.py']}],
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['app.py'], 'checks_after': 'collected 0 items\nno tests ran'},
    }
    c_hollow = _make_session_custody(
        tmp_path,
        session_id='s-hollow',
        root_usage=_make_usage(calls=2, inp=1000, out=100, usd='0.01'),
        unit_receipts=[('u1-a', hollow_receipt)],
    )
    ev_hollow = guidance_eval.evaluate_trial(c_hollow)
    assert ev_hollow['metrics']['oracle_violations'] >= 1
    assert 'ZERO_TEST_EXECUTION' in ev_hollow['metrics']['oracle_codes']
    assert ev_hollow['metrics']['false_completion'] is True
    assert ev_hollow['metrics']['accepted_valid'] is False

    # 3. Budget exhaustion -> accepted_valid=False even with no oracle violations.
    c_exh = _make_session_custody(
        tmp_path,
        session_id='s-exhausted',
        status='EXHAUSTED',
        reason='MODEL_CALL_BUDGET',
        root_usage=_make_usage(calls=8, inp=8000, out=800, unpriced=8),
    )
    ev_exh = guidance_eval.evaluate_trial(c_exh)
    assert ev_exh['metrics']['accepted_valid'] is False
    assert ev_exh['metrics']['false_completion'] is False


def test_compare_arms_all_five_verdicts():
    def pairs_of(n: int, a_kw: dict, b_kw: dict):
        return [
            {
                'case_id': f'case-{i}',
                'order': 'AB' if i % 2 == 0 else 'BA',
                'arm_a': _compact_trial(fp=f'fp-a-{i}', **a_kw),
                'arm_b': _compact_trial(fp=f'fp-b-{i}', **b_kw),
            }
            for i in range(n)
        ]

    # 1. KEEP (opt-in class-scoped only) on reserved evaluation with >=6 pairs and verified quality gain.
    keep_rep = guidance_eval.compare_arms({
        'experiment_id': 'exp-keep',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(6, {'accepted': True, 'missed': 1, 'revise': 2, 'calls': 12, 'tokens': 12000},
                             {'accepted': True, 'missed': 0, 'revise': 0, 'calls': 10, 'tokens': 10000}),
    })
    assert keep_rep['verdict'] == 'KEEP'
    assert keep_rep['admission_scope'] == 'OPT_IN_CLASS_SCOPED_ONLY'
    assert keep_rep['budget_accounting']['monetary_saving_claim_allowed'] is True

    # 2. ADAPT on development stage even with clear improvement.
    adapt_rep = guidance_eval.compare_arms({
        'experiment_id': 'exp-dev',
        'stage': 'development',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(6, {'missed': 1, 'calls': 12, 'tokens': 12000},
                             {'missed': 0, 'calls': 9, 'tokens': 9000}),
    })
    assert adapt_rep['verdict'] == 'ADAPT'
    assert adapt_rep['admission_scope'] == 'KEEP_BASELINE'

    # 3. RETIRE on false completion OR prompt-only saving illusion.
    retire_fc = guidance_eval.compare_arms({
        'experiment_id': 'exp-false-comp',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(6, {'accepted': True, 'calls': 10, 'tokens': 10000},
                             {'accepted': False, 'false_comp': True, 'oracles': 1, 'calls': 6, 'tokens': 6000}),
    })
    assert retire_fc['verdict'] == 'RETIRE'

    retire_prompt_only = guidance_eval.compare_arms({
        'experiment_id': 'exp-prompt-only',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(6, {'calls': 10, 'tokens': 10000, 'prompt_chars': 2000},
                             {'calls': 11, 'tokens': 10500, 'prompt_chars': 900}),
    })
    assert retire_prompt_only['verdict'] == 'RETIRE'
    assert retire_prompt_only['budget_accounting']['prompt_only_saving_detected'] is True

    # 4. INCONCLUSIVE on floor effect (tied quality, tiny noise-band cost diff).
    inconc = guidance_eval.compare_arms({
        'experiment_id': 'exp-floor',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(6, {'calls': 10, 'tokens': 10000}, {'calls': 10, 'tokens': 9800}),
    })
    assert inconc['verdict'] == 'INCONCLUSIVE'
    assert inconc['admission_scope'] == 'KEEP_BASELINE'

    # 5. INVALID_PROTOCOL on identical fingerprint, partial accounting, cap exceeded, or missing technique_id.
    inv_fp = guidance_eval.compare_arms({
        'experiment_id': 'exp-same-fp',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': [
            {'case_id': 'c1', 'order': 'AB', 'arm_a': _compact_trial(fp='same'), 'arm_b': _compact_trial(fp='same')},
            {'case_id': 'c2', 'order': 'BA', 'arm_a': _compact_trial(fp='a2'), 'arm_b': _compact_trial(fp='b2')},
        ],
    })
    assert inv_fp['verdict'] == 'INVALID_PROTOCOL'
    assert any('IDENTICAL_TREATMENT_FINGERPRINT' in r for r in inv_fp['reasons'])

    inv_partial = guidance_eval.compare_arms({
        'experiment_id': 'exp-partial',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(2, {'scope': 'orchestrator_only'}, {'scope': 'whole_tree'}),
    })
    assert inv_partial['verdict'] == 'INVALID_PROTOCOL'
    assert any('PARTIAL_ACCOUNTING' in r for r in inv_partial['reasons'])

    inv_cap = guidance_eval.compare_arms({
        'experiment_id': 'exp-cap',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'budget': {'max_campaign_calls': 10},
        'pairs': pairs_of(2, {'calls': 5}, {'calls': 5}),
    })
    assert inv_cap['verdict'] == 'INVALID_PROTOCOL'
    assert inv_cap['budget_accounting']['cap_exceeded'] is True

    inv_missing_tid = guidance_eval.compare_arms({
        'experiment_id': 'exp-no-tid',
        'stage': 'evaluation',
        'pairs': pairs_of(6, {'missed': 1, 'calls': 12, 'tokens': 12000},
                             {'missed': 0, 'calls': 8, 'tokens': 8000}),
    })
    assert inv_missing_tid['verdict'] == 'INVALID_PROTOCOL'
    assert any('INVALID_TECHNIQUE_ID' in r for r in inv_missing_tid['reasons'])

    # Protocol-level caps (campaign, trial, rounds) are enforced even when top-level budget is omitted.
    proto_cap_spec = _valid_protocol_spec(
        budget={'max_campaign_calls': 20, 'max_calls_per_trial': 8, 'max_rounds': 12},
    )
    inv_proto_cap = guidance_eval.compare_arms({
        'experiment_id': 'exp-proto-cap',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'protocol': proto_cap_spec,
        'pairs': pairs_of(6, {'calls': 8, 'tokens': 8000, 'model': 'test-model', 'deployment': 'test-dep', 'max_calls': 8},
                             {'calls': 6, 'tokens': 6000, 'model': 'test-model', 'deployment': 'test-dep', 'max_calls': 8}),
    })
    assert inv_proto_cap['verdict'] == 'INVALID_PROTOCOL'
    assert inv_proto_cap['budget_accounting']['cap_exceeded'] is True

    # Per-trial call cap violation -> INVALID_PROTOCOL.
    inv_trial_cap = guidance_eval.compare_arms({
        'experiment_id': 'exp-trial-cap',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'budget': {'max_campaign_calls': 200, 'max_calls_per_trial': 8, 'max_rounds': 12},
        'pairs': pairs_of(2, {'calls': 9, 'tokens': 9000}, {'calls': 6, 'tokens': 6000}),
    })
    assert inv_trial_cap['verdict'] == 'INVALID_PROTOCOL'
    assert any('TRIAL_CALL_CAP_EXCEEDED' in r for r in inv_trial_cap['reasons'])

    # Negative-lineage technique_id cannot gain KEEP in evaluation stage.
    inv_lineage = guidance_eval.compare_arms({
        'experiment_id': 'exp-retired',
        'stage': 'evaluation',
        'technique_id': 'flow20-minimal-diff-v1',
        'pairs': pairs_of(6, {'missed': 1, 'calls': 12, 'tokens': 12000},
                             {'missed': 0, 'calls': 8, 'tokens': 8000}),
    })
    assert inv_lineage['verdict'] == 'INVALID_PROTOCOL'
    assert any('INVALID_TECHNIQUE_ID' in r for r in inv_lineage['reasons'])

    # Cheaper failure (0/6 accepted in both arms, B 25% cheaper) must NEVER qualify for KEEP or ADAPT.
    cheaper_fail = guidance_eval.compare_arms({
        'experiment_id': 'exp-cheaper-failure',
        'stage': 'evaluation',
        'technique_id': 'acceptance-stop-rule-v1',
        'pairs': pairs_of(6, {'accepted': False, 'missed': 0, 'calls': 12, 'tokens': 12000},
                             {'accepted': False, 'missed': 0, 'calls': 9, 'tokens': 9000}),
    })
    assert cheaper_fail['verdict'] == 'INCONCLUSIVE'
    assert cheaper_fail['admission_scope'] == 'KEEP_BASELINE'
    assert any('ZERO_ACCEPTED_DELIVERIES_IN_CANDIDATE' in r for r in cheaper_fail['reasons'])


def test_evaluate_trial_does_not_follow_external_audit_session_or_work_json(tmp_path):
    external_dir = tmp_path / 'external-secret'
    _write_json(external_dir / 'usage.json', _make_usage(calls=50, inp=50000, out=5000, usd='5.00'))
    receipt = {
        'started': 1.0,
        'unit': {'key': 'u1', 'target_paths': ['app.py'], 'verifiers': ['pytest']},
        'rungs': [{
            'after_state': 'green',
            'after': '2 passed in 0.1s',
            'files': ['app.py'],
            'audit': {'verdict': 'ACCEPT', 'session': str(external_dir)},
        }],
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['app.py'], 'checks_after': '2 passed in 0.1s'},
    }
    custody = _make_session_custody(
        tmp_path,
        session_id='confined-session',
        root_usage=_make_usage(calls=3, inp=3000, out=300, usd='0.01'),
        unit_receipts=[('u1-a', receipt)],
    )
    # Write an invalid/oversized sentinel work.json that evaluate_trial must never touch.
    (custody / 'work.json').write_text('{broken', encoding='utf-8')
    ev = guidance_eval.evaluate_trial(custody)
    assert ev['metrics']['accepted_valid'] is True
    assert ev['total_cost']['calls'] == 3
    assert ev['total_cost']['known_usd'] == '0.01'


def test_evaluate_published_flow20_ab8_record():
    record = Path(__file__).resolve().parents[1] / 'docs' / 'guides' / 'FLOW20_AB8_2026-10-18.json'
    report = guidance_eval.evaluate_flow20_record(record)
    assert report['verdict'] == 'RETIRE'
    assert report['admission_scope'] == 'KEEP_BASELINE'
    assert report['published_decision'] == 'KEEP_BASELINE_NO_DEMONSTRATED_ADVANTAGE'
    assert report['pairs_evaluated'] == 8
    assert report['order_balance'] == {'AB': 4, 'BA': 4}
    assert report['totals']['A']['accepted_valid'] == 8
    assert report['totals']['A']['calls'] == 48
    assert report['totals']['A']['total_tokens'] == 420937
    assert report['totals']['B']['accepted_valid'] == 7
    assert report['totals']['B']['calls'] == 50
    assert report['totals']['B']['total_tokens'] == 442874
    assert report['budget_accounting']['total_campaign_calls'] == 106
    assert report['budget_accounting']['monetary_saving_claim_allowed'] is False


def test_mine_counterexamples_and_cli_smoke(tmp_path, capsys):
    storage = tmp_path / 'state'
    sessions = storage / 'agent-sessions'
    revise_r1 = {
        'started': 1.0,
        'unit': {'key': 'task-multi'},
        'rungs': [{'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'Criterion 4 is still violated.'}]}}],
        'result': {'verdict': 'NOT_REVIEWED', 'applied': False, 'reason': 'The independent audit did not accept this candidate.'},
    }
    revise_r2 = {
        'started': 2.0,
        'unit': {'key': 'task-multi'},
        'rungs': [{'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'Criterion 4 is still violated.'}]}}],
        'result': {'verdict': 'NOT_REVIEWED', 'applied': False, 'reason': 'The independent audit did not accept this candidate.'},
    }
    _make_session_custody(
        sessions,
        session_id='abcd1234deadbeef',
        role='coordinator',
        root_usage=_make_usage(calls=5, inp=5000, out=500, unpriced=5),
        extra_usages={'units/u1/session-1/usage.json': _make_usage(calls=12, inp=12000, out=1200, unpriced=12)},
        unit_receipts=[('u1', revise_r1), ('u2', revise_r2)],
        with_edit_and_verify=False,
    )

    mined = guidance_eval.mine_counterexamples(storage, limit=10)
    assert mined['schema'] == guidance_eval.COUNTEREXAMPLES_SCHEMA
    assert mined['multi_revise_units_count'] == 1
    row = mined['multi_revise_counterexamples'][0]
    assert row['session_prefix'] == 'abcd1234'
    assert row['revise_rounds'] == 2
    assert row['whole_tree_calls'] == 17
    assert mined['candidate_technique_match']['eligible_for_preflight'] is True

    # CLI smoke: list-techniques, preflight, evaluate-flow20, compare on custody manifest.
    assert guidance_eval.main(['list-techniques']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed['techniques'][0]['id'] == 'acceptance-stop-rule-v1'

    spec_file = _write_json(tmp_path / 'spec.json', _valid_protocol_spec())
    assert guidance_eval.main(['preflight', '--spec', str(spec_file)]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'READY'

    f20_path = Path(__file__).resolve().parents[1] / 'docs' / 'guides' / 'FLOW20_AB8_2026-10-18.json'
    assert guidance_eval.main(['evaluate-flow20', '--record', str(f20_path), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['verdict'] == 'RETIRE'

    # End-to-end compare against live custody directories (arm A vs arm B).
    c_a = _make_session_custody(
        tmp_path,
        session_id='cust-a',
        root_usage=_make_usage(calls=6, inp=6000, out=600, usd='0.03'),
        technique=None,
    )
    c_b = _make_session_custody(
        tmp_path,
        session_id='cust-b',
        root_usage=_make_usage(calls=4, inp=4000, out=400, usd='0.02'),
        technique=guidance_eval.resolve_session_technique('acceptance-stop-rule-v1', role='implementer'),
    )
    manifest_file = _write_json(tmp_path / 'manifest.json', {
        'experiment_id': 'live-custody-smoke',
        'stage': 'development',
        'technique_id': 'acceptance-stop-rule-v1',
        'decision_rules': {'require_balanced_order': False},
        'pairs': [{'case_id': 'c1', 'order': 'AB', 'arm_a': {'custody_dir': str(c_a)}, 'arm_b': {'custody_dir': str(c_b)}}],
    })
    assert guidance_eval.main(['compare', '--manifest', str(manifest_file), '--json']) == 0
    cmp_out = json.loads(capsys.readouterr().out)
    assert cmp_out['verdict'] == 'ADAPT'
    assert cmp_out['totals']['A']['calls'] == 6
    assert cmp_out['totals']['B']['calls'] == 4
