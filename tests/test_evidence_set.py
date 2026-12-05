"""Tests for relay/evidence_set.py (MEM-03 / DEC-06 deterministic complementary sufficient evidence-set selection)."""
import json
from pathlib import Path

from compute_plane.native_journal import NativeJournal
from relay import evidence_set as es


def test_complementary_selection_beats_isolated_relevance_under_same_budget():
    query = 'Verify graph_patch base_revision CAS lock and preview_rollback refusal on diverged nodes.'
    candidates = [
        {'id': 'a1', 'source_key': 'graph_patch.py', 'kind': 'source', 'bytes': 155,
         'text': 'graph_patch checks base_revision CAS under work_locks before applying mutations.'},
        {'id': 'a2', 'source_key': 'graph_patch.py', 'kind': 'source', 'bytes': 155,
         'text': 'graph_patch base_revision CAS lock note repeating base_revision CAS lock helper.'},
        {'id': 'b1', 'source_key': 'test_graph_patch.py', 'kind': 'test', 'bytes': 145,
         'text': 'preview_rollback refuses diverged or depended-upon nodes without rewriting history.'},
    ]
    arm_a = es.select_evidence_set(query, candidates, budget_bytes=320, mode='baseline')
    arm_b = es.select_evidence_set(query, candidates, budget_bytes=320, mode='complementary')

    # Arm A wastes budget on two redundant chunks from graph_patch.py, starving test_graph_patch.py.
    assert set(arm_a['selected_ids']) == {'a1', 'a2'}
    # Arm B packs complementary evidence across both files under the exact same 320 B budget.
    assert 'b1' in arm_b['selected_ids'] and ('a1' in arm_b['selected_ids'] or 'a2' in arm_b['selected_ids'])
    assert arm_b['bytes_used'] <= 320
    assert arm_b['authority_granted'] is False and arm_b['learned_ranker'] is False and arm_b['model_calls'] == 0
    assert arm_b['specgraph_x1_utility_v1_retired'] is True
    assert arm_b['cross_batch_probabilities_mixed'] is False


def test_supersession_guard_prevents_wrong_version_and_contradiction_pairs_counter_evidence():
    # 1. Supersession: older v1 has higher keyword density than v2, yet Arm B must exclude stale v1.
    q1 = 'Qual o limite atual de max_compactions em native_work_host e o que a auditoria achou?'
    cands1 = [
        {'id': 'old', 'source_key': 'native_work_host.py', 'kind': 'source', 'version': 1, 'sha256': '1' * 64, 'bytes': 155,
         'text': 'Versao v1 antiga: max_compactions em native_work_host era 8 sem checagem de auditoria.'},
        {'id': 'new', 'source_key': 'native_work_host.py', 'kind': 'superseding_revision', 'version': 2, 'sha256': '2' * 64,
         'supersedes': ['old'], 'bytes': 140,
         'text': 'Versao v2 atual: max_compactions em native_work_host e 1 por padrao.'},
        {'id': 'rev', 'source_key': 'audit_nwh.json', 'kind': 'review', 'reviews': ['new'], 'bytes': 155,
         'text': 'Auditoria achou que max_compactions negativo precisa levantar erro.'},
    ]
    sel1 = es.select_evidence_set(q1, cands1, budget_bytes=320, mode='complementary')
    assert set(sel1['selected_ids']) == {'new', 'rev'}
    assert 'old' not in sel1['selected_ids']
    assert 'old' in sel1['superseded_excluded_ids']

    # Explicit expansion must NEVER re-admit superseded `old` alongside active `new` even with extra budget.
    exp_sup = es.expand_evidence_set(sel1, cands1, ['old'], extra_budget_bytes=155)
    assert set(exp_sup['selected_ids']) == {'new', 'rev'}
    assert 'old' not in exp_sup['selected_ids']
    assert exp_sup['expansion_refused']['old'] == 'superseded_by:new'
    # Even if `candidates` omits `new`, selection's active `selected`/`superseded_excluded_ids` still blocks `old`.
    exp_trimmed = es.expand_evidence_set(sel1, [cands1[0]], ['old'], extra_budget_bytes=155)
    assert 'old' not in exp_trimmed['selected_ids']
    assert exp_trimmed['expansion_refused']['old'] == 'superseded_by:new'

    # 2. Contradiction bundling: claim + counter_evidence pair together instead of redundant claim fluff.
    q2 = 'Did the implementer claim tests passed on ci_watch.py, or did the audit contradict it?'
    cands2 = [
        {'id': 'claim', 'source_key': 'impl.json', 'kind': 'source', 'bytes': 150, 'contradicts': ['audit'],
         'text': 'Implementer claimed all ci_watch.py tests passed cleanly.'},
        {'id': 'fluff', 'source_key': 'impl.json', 'kind': 'source', 'bytes': 155,
         'text': 'Implementer prose repeating ci_watch.py tests passed ci_watch.py tests passed.'},
        {'id': 'audit', 'source_key': 'audit.json', 'kind': 'counter_evidence', 'bytes': 150, 'contradicts': ['claim'],
         'text': 'Independent audit contradicted the claim: test_ci_watch failed on GONE transition.'},
    ]
    sel2 = es.select_evidence_set(q2, cands2, budget_bytes=320, mode='complementary')
    assert set(sel2['selected_ids']) == {'claim', 'audit'}

    # 3. Mandatory stale revision (including chained v1 -> v2 -> v3) promotes terminal eligible successor.
    cands3 = [
        {'id': 'm-old', 'source_key': 'spec.md', 'kind': 'constraint', 'version': 1, 'sha256': 'a' * 64,
         'mandatory': True, 'bytes': 100, 'text': 'old spec v1'},
        {'id': 'm-mid', 'source_key': 'spec.md', 'kind': 'superseding_revision', 'version': 2, 'sha256': 'b' * 64,
         'supersedes': ['m-old'], 'bytes': 100, 'text': 'mid spec v2'},
        {'id': 'm-new', 'source_key': 'spec.md', 'kind': 'superseding_revision', 'version': 3, 'sha256': 'c' * 64,
         'supersedes': ['m-mid'], 'bytes': 100, 'text': 'new spec v3'},
    ]
    sel3 = es.select_evidence_set('Check spec', cands3, budget_bytes=100, mode='complementary')
    assert sel3['selected_ids'] == ['m-new'] and 'm-old' not in sel3['selected_ids'] and 'm-mid' not in sel3['selected_ids']


def test_mandatory_fail_closed_abstention_and_recoverable_shortlist_expansion():
    # 1. Mandatory items exceeding budget fail closed without dropping mandatory obligations.
    over = es.select_evidence_set(
        'Check policy',
        [{'id': 'm1', 'source_key': 'a.md', 'kind': 'constraint', 'mandatory': True, 'bytes': 200, 'text': 'policy rule'}],
        budget_bytes=100, mode='complementary',
    )
    assert over['status'] == 'MANDATORY_OVER_BUDGET' and over['selected_ids'] == []

    # 2. Unanswerable query abstains explicitly (`SPECGRAPH-X2`) while preserving expandable_refs.
    unans = es.select_evidence_set(
        'Where does kubernetes_helm_autoscaler.yaml configure pod_disruption_budget?',
        [{'id': 'x1', 'source_key': 'native_agent.py', 'kind': 'source', 'bytes': 120,
          'text': 'NativeBudget limits local session calls and budget.'}],
        budget_bytes=300, mode='complementary',
    )
    assert unans['status'] == 'ABSTAIN_INSUFFICIENT_EVIDENCE'
    assert unans['selected_ids'] == [] and len(unans['expandable_refs']) == 1

    # 3. Recoverable shortlist expansion (`DEC-06`) expands omitted refs deterministically without re-retrieval.
    cands = [
        {'id': 'c1', 'source_key': 'a.py', 'kind': 'source', 'bytes': 120, 'text': 'parser_timeout sets 30s limit'},
        {'id': 'c2', 'source_key': 'b.py', 'kind': 'source', 'bytes': 120, 'text': 'extra context for parser_timeout'},
    ]
    sel = es.select_evidence_set('What is parser_timeout?', cands, budget_bytes=140, mode='complementary')
    assert sel['selected_ids'] == ['c1'] and [r['id'] for r in sel['expandable_refs']] == ['c2']
    exp_refused = es.expand_evidence_set(sel, cands, ['c2'], extra_budget_bytes=0)
    assert exp_refused['expansion_refused']['c2'] == 'exceeds_expanded_budget'
    exp_ok = es.expand_evidence_set(sel, cands, ['c2'], extra_budget_bytes=120)
    assert exp_ok['selected_ids'] == ['c1', 'c2'] and exp_ok['expandable_refs'] == []


def test_mem03_denominator_policy_and_frozen_held_out_benchmark():
    # Empty gold NEVER counts as recall-all = 1.0 -> INVALID_PROTOCOL when 0 answerable queries exist.
    only_unans = [c for c in es.built_in_mem03_benchmark() if c['split'] == 'held_out' and not c['answerable']]
    invalid = es.evaluate_evidence_sets(only_unans)
    assert invalid['verdict'] == 'INVALID_PROTOCOL'
    assert invalid['arm_a_baseline']['recall_all'] is None
    assert invalid['arm_b_complementary']['abstention_accuracy'] == 1.0

    # Frozen 24-query held-out MEM-03 suite: 18 answerable + 6 unanswerable, 12-query reader subset (9 + 3).
    rep = es.evaluate_evidence_sets(include_dev=False)
    assert rep['total_queries'] == 24
    assert rep['arm_a_baseline']['answerable_count'] == 18
    assert rep['arm_a_baseline']['unanswerable_count'] == 6
    assert rep['reader_subset']['answerable'] == 9 and rep['reader_subset']['unanswerable'] == 3
    assert rep['arm_b_complementary']['wrong_version_count'] == 0
    assert rep['arm_b_complementary']['mandatory_dropped_count'] == 0
    assert rep['arm_b_complementary']['complete_hits'] >= rep['arm_a_baseline']['complete_hits'] + 3
    assert rep['arm_b_complementary']['abstention_accuracy'] == 1.0
    assert rep['verdict'] == 'PROMOTE_OPT_IN_B'


def test_mine_session_evidence_cases_and_cli(tmp_path, capsys):
    sdir = tmp_path / 'agent-sessions' / 'sess-real'
    sdir.mkdir(parents=True)
    journal = NativeJournal(sdir / 'journal.jsonl')
    journal.append({'kind': 'session_started', 'instruction': 'Fix parser.py and verify'})
    # Add 14 earlier unrelated reads so the final edit + verify occur past index 12 (tests no gold truncation!).
    for idx in range(14):
        journal.append({'kind': 'effect_requested', 'effect_id': f'pad-{idx}',
                        'tool_call': {'name': 'read', 'arguments_json': json.dumps({'path': f'src/pad_{idx}.py'})}})
        journal.append({'kind': 'effect_returned', 'result': {
            'effect_id': f'pad-{idx}', 'status': 'succeeded',
            'output_json': json.dumps({'sha256': f'{idx:064x}', 'text': f'unrelated module {idx}'}),
        }})
    # Read v1, then edit -> v2 supersedes v1, plus verify result.
    journal.append({'kind': 'effect_requested', 'effect_id': 'e1',
                    'tool_call': {'name': 'read', 'arguments_json': json.dumps({'path': 'src/parser.py'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e1', 'status': 'succeeded',
        'output_json': json.dumps({'sha256': '1' * 64, 'text': 'old parser.py code v1'}),
    }})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e2',
                    'tool_call': {'name': 'edit', 'arguments_json': json.dumps({'path': 'src/parser.py'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e2', 'status': 'succeeded',
        'output_json': json.dumps({'sha256': '2' * 64}),
    }})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e3',
                    'tool_call': {'name': 'verify', 'arguments_json': json.dumps({'name': 'pytest'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e3', 'status': 'succeeded',
        'output_json': json.dumps({'output': '12 passed'}),
    }})

    mined = es.mine_session_evidence_cases([tmp_path])
    assert len(mined) == 1
    assert set(mined[0]['required_ids']) <= {c['id'] for c in mined[0]['candidates']}
    rep = es.evaluate_evidence_sets(mined)
    assert rep['arm_b_complementary']['wrong_version_count'] == 0
    assert rep['arm_b_complementary']['complete_hits'] == 1

    assert es.main(['eval', '--json']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['frozen_mem03']['verdict'] == 'PROMOTE_OPT_IN_B'
