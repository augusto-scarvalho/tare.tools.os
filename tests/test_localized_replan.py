"""Offline unit tests for FLOW-12 localized replan preserving settled durable workflow prefix nodes."""
import pytest

from relay import localized_replan as lr
from relay.workflow_ir import OPERATOR_REF, compile_workflow


def _sample_6_node_plan():
    return compile_workflow([
        {'id': 'extract_schema', 'operator_ref': OPERATOR_REF, 'depends_on': []},
        {'id': 'build_core', 'operator_ref': OPERATOR_REF, 'depends_on': ['extract_schema']},
        {'id': 'build_docs', 'operator_ref': OPERATOR_REF, 'depends_on': ['extract_schema']},
        {'id': 'build_adapter', 'operator_ref': OPERATOR_REF, 'depends_on': ['build_core']},
        {'id': 'integration_test', 'operator_ref': OPERATOR_REF, 'depends_on': ['build_adapter', 'build_docs']},
        {'id': 'package_release', 'operator_ref': OPERATOR_REF, 'depends_on': ['integration_test']},
    ], revision=1)


def test_localized_replan_preserves_settled_prefix_and_computes_savings():
    plan = _sample_6_node_plan()
    obs = {
        'extract_schema': {'state': 'SUCCEEDED'},
        'build_core': {'state': 'SUCCEEDED'},
        'build_docs': {'state': 'SUCCEEDED'},
        'build_adapter': {'state': 'FAILED', 'reason': 'API mismatch on v2'},
        'integration_test': {'state': 'PENDING', 'ready': True},
        'package_release': {'state': 'PENDING', 'ready': True},
    }
    receipts = {
        nid: {'input_sha256': '1' * 64, 'output_sha256': '2' * 64}
        for nid in ('extract_schema', 'build_core', 'build_docs')
    }
    costs = {
        'extract_schema': 0.12, 'build_core': 0.45, 'build_docs': 0.18,
        'build_adapter_v2': 0.30, 'integration_test_v2': 0.20, 'package_release_v2': 0.05,
    }
    repl = [
        {'id': 'build_adapter_v2', 'operator_ref': OPERATOR_REF, 'depends_on': ['build_core']},
        {'id': 'integration_test_v2', 'operator_ref': OPERATOR_REF, 'depends_on': ['build_adapter_v2', 'build_docs']},
        {'id': 'package_release_v2', 'operator_ref': OPERATOR_REF, 'depends_on': ['integration_test_v2']},
    ]
    rec = lr.localized_replan(
        plan, obs, failed_node='build_adapter', replacement_nodes=repl,
        settled_receipts=receipts, node_costs=costs,
    )
    assert rec['schema'] == lr.SCHEMA
    assert rec['authority_granted'] is False
    assert rec['execution_performed'] is False
    assert rec['previous_revision'] == 1 and rec['new_revision'] == 2
    assert rec['reused_settled_nodes'] == ['extract_schema', 'build_core', 'build_docs']
    assert rec['dropped_affected_nodes'] == ['build_adapter', 'integration_test', 'package_release']
    assert rec['replacement_nodes'] == ['build_adapter_v2', 'integration_test_v2', 'package_release_v2']
    assert rec['next_decision']['status'] == 'READY'
    assert rec['next_decision']['next_node'] == 'build_adapter_v2'
    assert rec['next_decision']['completed'] == ['extract_schema', 'build_core', 'build_docs']

    sav = rec['savings_vs_full_restart']
    assert sav['steps_saved'] == 3 and sav['full_restart_steps'] == 6 and sav['step_savings_pct'] == 50.0
    assert sav['cost_saved_usd'] == 0.75 and sav['full_restart_cost_usd'] == 1.3
    assert 'FLOW-12 Localized Replan Receipt' in lr.render_markdown(rec)


def test_localized_replan_fail_closed_vetoes():
    plan = _sample_6_node_plan()
    base_obs = {
        'extract_schema': {'state': 'SUCCEEDED'},
        'build_core': {'state': 'SUCCEEDED'},
        'build_docs': {'state': 'SUCCEEDED'},
        'build_adapter': {'state': 'FAILED'},
        'integration_test': {'state': 'PENDING', 'ready': True},
        'package_release': {'state': 'PENDING', 'ready': True},
    }
    repl = [{'id': 'build_adapter_v2', 'operator_ref': OPERATOR_REF, 'depends_on': ['build_core']}]

    # 1. UNKNOWN observation globally vetoes replanning.
    unk_obs = {**base_obs, 'build_docs': {'state': 'UNKNOWN', 'reason': 'crash mid-write'}}
    with pytest.raises(ValueError, match='WORKFLOW_REPLAN_NEEDS_RECONCILIATION'):
        lr.localized_replan(plan, unk_obs, failed_node='build_adapter', replacement_nodes=repl)

    # 2. Cannot replan a SUCCEEDED node.
    with pytest.raises(ValueError, match='WORKFLOW_REPLAN_TARGET_NOT_FAILED'):
        lr.localized_replan(plan, base_obs, failed_node='build_core', replacement_nodes=repl)

    # 3. Replacement cannot overwrite a preserved settled node ID.
    with pytest.raises(ValueError, match='WORKFLOW_REPLAN_MUTATES_PRESERVED_NODE'):
        lr.localized_replan(plan, base_obs, failed_node='build_adapter', replacement_nodes=[
            {'id': 'build_core', 'operator_ref': OPERATOR_REF, 'depends_on': ['extract_schema']},
        ])

    # 4. Missing/invalid settled receipt fails closed.
    with pytest.raises(ValueError, match='WORKFLOW_REPLAN_SETTLED_RECEIPT_MISSING'):
        lr.localized_replan(plan, base_obs, failed_node='build_adapter', replacement_nodes=repl,
                            settled_receipts={'extract_schema': {'input_sha256': '1' * 64, 'output_sha256': '2' * 64}})

    # 5. Replacement introducing dangling dep or cycle fails closed via workflow_ir.
    with pytest.raises(ValueError, match='WORKFLOW_DEPENDENCY_ABSENT'):
        lr.localized_replan(plan, base_obs, failed_node='build_adapter', replacement_nodes=[
            {'id': 'bad_node', 'operator_ref': OPERATOR_REF, 'depends_on': ['build_adapter']},
        ])
    with pytest.raises(ValueError, match='WORKFLOW_DEPENDENCY_CYCLE'):
        lr.localized_replan(plan, base_obs, failed_node='build_adapter', replacement_nodes=[
            {'id': 'c1', 'operator_ref': OPERATOR_REF, 'depends_on': ['c2']},
            {'id': 'c2', 'operator_ref': OPERATOR_REF, 'depends_on': ['c1']},
        ])

    # 6. RECOVERABLE / WAITING descendants in affected subgraph cannot be silently discarded.
    rec_obs = {**base_obs, 'integration_test': {'state': 'RECOVERABLE'}}
    with pytest.raises(ValueError, match='WORKFLOW_REPLAN_UNSAFE_NODE_IN_AFFECTED_SUBGRAPH'):
        lr.localized_replan(plan, rec_obs, failed_node='build_adapter', replacement_nodes=repl)

    # 7. Non-finite costs fail closed; incomplete replacement costs stay partial (never fake 100% savings).
    with pytest.raises(ValueError, match='WORKFLOW_REPLAN_COST_INVALID'):
        lr.localized_replan(plan, base_obs, failed_node='build_adapter', replacement_nodes=repl,
                            node_costs={'extract_schema': float('inf')})
    partial_rec = lr.localized_replan(plan, base_obs, failed_node='build_adapter', replacement_nodes=repl,
                                      node_costs={'extract_schema': 1.0, 'build_core': 1.0, 'build_docs': 1.0})
    assert partial_rec['savings_vs_full_restart']['cost_coverage'] == 'partial'
    assert partial_rec['savings_vs_full_restart']['cost_savings_pct'] is None
    partial_md = lr.render_markdown(partial_rec)
    assert 'FLOW-12 Localized Replan Receipt' in partial_md
    assert 'Estimated cost preserved: `$3.0000`' in partial_md
    assert 'partial' in partial_md and 'unavailable' in partial_md
    cost_line = [ln for ln in partial_md.splitlines() if 'Estimated cost preserved' in ln][0]
    assert '%' not in cost_line and '/' not in cost_line and 'None' not in cost_line
