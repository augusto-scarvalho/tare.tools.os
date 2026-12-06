"""FLOW-12 Subhypothesis B: Localized workflow replan preserving settled durable prefix progress.

Pure, fail-closed planner transition over `relay.workflow_ir` (`tare.tools/workflow-ir/1`) and
`relay.workflow_reducer` (`reduce_workflow`). Replaces only a failed/cancelled node and its transitive
downstream subgraph while preserving every settled (`SUCCEEDED`) upstream/sibling node untouched,
verifying optional SHA-256 input/output receipts and computing exact step/cost savings vs full restart.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

from .workflow_ir import compile_workflow, validate_workflow
from .workflow_reducer import reduce_workflow

SCHEMA = 'tare.tools/localized-replan/1'
_HEX64 = re.compile(r'^[0-9a-f]{64}$')


def _sha256(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _transitive_dependents(nodes: list[dict], root_id: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for node in nodes:
        for dep in node['depends_on']:
            children.setdefault(dep, []).append(node['id'])
    affected = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for nxt in children.get(cur, ()):
            if nxt not in affected:
                affected.add(nxt)
                stack.append(nxt)
    return affected


def _validate_settled_receipts(settled_ids: list[str], settled_receipts: dict | None) -> dict[str, dict]:
    if settled_receipts is None:
        return {}
    if not isinstance(settled_receipts, dict):
        raise ValueError('WORKFLOW_REPLAN_RECEIPTS_INVALID')
    verified: dict[str, dict] = {}
    for nid in settled_ids:
        rec = settled_receipts.get(nid)
        if not isinstance(rec, dict):
            raise ValueError(f'WORKFLOW_REPLAN_SETTLED_RECEIPT_MISSING: {nid}')
        in_sha = rec.get('input_sha256')
        out_sha = rec.get('output_sha256')
        if not (isinstance(in_sha, str) and _HEX64.match(in_sha)):
            raise ValueError(f'WORKFLOW_REPLAN_SETTLED_INPUT_SHA_INVALID: {nid}')
        if not (isinstance(out_sha, str) and _HEX64.match(out_sha)):
            raise ValueError(f'WORKFLOW_REPLAN_SETTLED_OUTPUT_SHA_INVALID: {nid}')
        verified[nid] = {'input_sha256': in_sha, 'output_sha256': out_sha}
    return verified


def localized_replan(
    plan: dict,
    observations: dict,
    *,
    failed_node: str,
    replacement_nodes: list[dict],
    settled_receipts: dict | None = None,
    node_costs: dict[str, float] | None = None,
) -> dict:
    """Compile a localized `revision + 1` workflow plan replacing only `failed_node` and its transitive dependents.

    Invariants (all fail-closed):
    - Any `UNKNOWN` observation globally vetoes replanning (`WORKFLOW_REPLAN_NEEDS_RECONCILIATION`).
    - `failed_node` must exist and be observed as `FAILED` or `CANCELLED`.
    - Every `SUCCEEDED` node outside the affected subgraph is preserved verbatim and never re-executed.
    - `replacement_nodes` cannot overwrite or mutate any preserved node, nor introduce cycles or dangling deps.
    - Optional `settled_receipts` require valid 64-hex `input_sha256` + `output_sha256` per preserved settled node.
    """
    validate_workflow(plan)
    prior_decision = reduce_workflow(plan, observations)
    if prior_decision['status'] == 'NEEDS_RECONCILIATION':
        raise ValueError('WORKFLOW_REPLAN_NEEDS_RECONCILIATION')

    nodes = plan['nodes']
    node_by_id = {n['id']: n for n in nodes}
    if not isinstance(failed_node, str) or failed_node not in node_by_id:
        raise ValueError(f'WORKFLOW_REPLAN_TARGET_ABSENT: {failed_node!r}')
    if observations[failed_node]['state'] not in {'FAILED', 'CANCELLED'}:
        raise ValueError(f'WORKFLOW_REPLAN_TARGET_NOT_FAILED: {failed_node} ({observations[failed_node]["state"]})')

    if not isinstance(replacement_nodes, list) or not replacement_nodes:
        raise ValueError('WORKFLOW_REPLAN_REPLACEMENT_NODES_REQUIRED')

    affected_ids = _transitive_dependents(nodes, failed_node)
    # Refuse fail-closed if any node in the affected subgraph has SUCCEEDED, RECOVERABLE, or WAITING custody:
    # dropping active/recoverable/waiting executions would lose custody and risk duplicating external effects.
    unsafe_in_affected = [
        f"{n['id']}({observations[n['id']]['state']})"
        for n in nodes
        if n['id'] in affected_ids and observations[n['id']]['state'] in {'SUCCEEDED', 'RECOVERABLE', 'WAITING'}
    ]
    if unsafe_in_affected:
        raise ValueError('WORKFLOW_REPLAN_UNSAFE_NODE_IN_AFFECTED_SUBGRAPH: ' + ', '.join(unsafe_in_affected))

    preserved_nodes = [n for n in nodes if n['id'] not in affected_ids]
    preserved_ids = {n['id'] for n in preserved_nodes}
    reused_settled_ids = [n['id'] for n in preserved_nodes if observations[n['id']]['state'] == 'SUCCEEDED']
    untouched_other_ids = [n['id'] for n in preserved_nodes if observations[n['id']]['state'] != 'SUCCEEDED']
    dropped_affected_ids = [n['id'] for n in nodes if n['id'] in affected_ids]

    # Defense-in-depth: confirm no preserved node depends on any affected node.
    for n in preserved_nodes:
        bad_deps = [d for d in n['depends_on'] if d in affected_ids]
        if bad_deps:
            raise ValueError(f'WORKFLOW_REPLAN_PRESERVED_DEPENDS_ON_AFFECTED: {n["id"]} -> {bad_deps}')

    verified_receipts = _validate_settled_receipts(reused_settled_ids, settled_receipts)

    replacement_ids = []
    for rn in replacement_nodes:
        if not isinstance(rn, dict) or not isinstance(rn.get('id'), str):
            raise ValueError('WORKFLOW_NODE_FIELDS_INVALID')
        rid = rn['id']
        if rid in preserved_ids:
            raise ValueError(f'WORKFLOW_REPLAN_MUTATES_PRESERVED_NODE: {rid}')
        replacement_ids.append(rid)

    merged_nodes = preserved_nodes + replacement_nodes
    new_plan = compile_workflow(merged_nodes, revision=plan['revision'] + 1)

    next_observations = {}
    for n in preserved_nodes:
        next_observations[n['id']] = dict(observations[n['id']])
    for rn in replacement_nodes:
        next_observations[rn['id']] = {'state': 'PENDING', 'ready': True}

    next_decision = reduce_workflow(new_plan, next_observations)

    full_restart_steps = len(new_plan['nodes'])
    steps_saved = len(reused_settled_ids)
    localized_steps_remaining = full_restart_steps - steps_saved
    step_savings_pct = round(100.0 * steps_saved / max(1, full_restart_steps), 2)

    cost_saved_usd = None
    full_restart_cost_usd = None
    cost_savings_pct = None
    cost_coverage = 'unavailable'
    if node_costs is not None:
        if not isinstance(node_costs, dict):
            raise ValueError('WORKFLOW_REPLAN_COSTS_INVALID')
        for k, v in node_costs.items():
            if type(v) not in (int, float) or not math.isfinite(float(v)) or float(v) < 0.0:
                raise ValueError(f'WORKFLOW_REPLAN_COST_INVALID: {k}')
        if all(nid in node_costs for nid in reused_settled_ids):
            saved_c = sum(float(node_costs[nid]) for nid in reused_settled_ids)
            if math.isfinite(saved_c):
                cost_saved_usd = round(saved_c, 6)
        if all(n['id'] in node_costs for n in new_plan['nodes']):
            total_c = sum(float(node_costs[n['id']]) for n in new_plan['nodes'])
            if not math.isfinite(total_c):
                raise ValueError('WORKFLOW_REPLAN_COST_OVERFLOW')
            full_restart_cost_usd = round(total_c, 6)
            cost_savings_pct = round(100.0 * (cost_saved_usd or 0.0) / total_c, 2) if total_c > 0.0 else 0.0
            cost_coverage = 'complete'
        else:
            cost_coverage = 'partial'

    receipt = {
        'schema': SCHEMA,
        'authority_granted': False,
        'execution_performed': False,
        'previous_revision': plan['revision'],
        'new_revision': new_plan['revision'],
        'previous_plan_sha256': _sha256(plan),
        'new_plan_sha256': _sha256(new_plan),
        'failed_node': failed_node,
        'reused_settled_nodes': reused_settled_ids,
        'untouched_other_nodes': untouched_other_ids,
        'dropped_affected_nodes': dropped_affected_ids,
        'replacement_nodes': replacement_ids,
        'verified_settled_receipts': verified_receipts,
        'new_plan': new_plan,
        'next_observations': next_observations,
        'next_decision': next_decision,
        'savings_vs_full_restart': {
            'full_restart_steps': full_restart_steps,
            'localized_steps_remaining': localized_steps_remaining,
            'steps_saved': steps_saved,
            'step_savings_pct': step_savings_pct,
            'cost_coverage': cost_coverage,
            'full_restart_cost_usd': full_restart_cost_usd,
            'cost_saved_usd': cost_saved_usd,
            'cost_savings_pct': cost_savings_pct,
        },
    }
    receipt['replan_sha256'] = _sha256({k: v for k, v in receipt.items() if k != 'replan_sha256'})
    return receipt


def render_markdown(receipt: dict) -> str:
    s = receipt['savings_vs_full_restart']
    lines = [
        '# FLOW-12 Localized Replan Receipt',
        '',
        f"- Revision: `{receipt['previous_revision']} -> {receipt['new_revision']}` · Failed node: `{receipt['failed_node']}`",
        f"- Preserved settled prefix (`{len(receipt['reused_settled_nodes'])}`): `{', '.join(receipt['reused_settled_nodes']) or 'none'}`",
        f"- Dropped affected subgraph (`{len(receipt['dropped_affected_nodes'])}`): `{', '.join(receipt['dropped_affected_nodes'])}`",
        f"- Replacement subgraph (`{len(receipt['replacement_nodes'])}`): `{', '.join(receipt['replacement_nodes'])}`",
        f"- Next reducer decision: `{receipt['next_decision']['status']}` (next_node=`{receipt['next_decision']['next_node']}`)",
        f"- Progress preserved vs full restart: `{s['steps_saved']}/{s['full_restart_steps']}` steps saved (`{s['step_savings_pct']}%`)",
    ]
    if s['cost_saved_usd'] is not None:
        if s['full_restart_cost_usd'] is not None and s['cost_savings_pct'] is not None:
            lines.append(
                f"- Estimated cost preserved: `${s['cost_saved_usd']:.4f}` / `${s['full_restart_cost_usd']:.4f}` "
                f"(`{s['cost_savings_pct']}%`)"
            )
        else:
            lines.append(
                f"- Estimated cost preserved: `${s['cost_saved_usd']:.4f}` "
                f"(cost coverage: `{s['cost_coverage']}`; full restart total and percentage unavailable)"
            )
    lines.append(f"- Replan SHA-256: `{receipt['replan_sha256'][:16]}` (`authority_granted={receipt['authority_granted']}`)")
    return '\n'.join(lines)
