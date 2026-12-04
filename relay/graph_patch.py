"""Bounded, reviewable GraphPatch (`create`, `reorder`, `group`, and explicit inverse rollback).

Backlog owns WorkGraph schema validation, node construction, and atomic CAS transactions.
OS previews the bounded patch, renders a plain-text review diff, acquires Work locks over the
affected cone, verifies `base_revision` CAS, writes an out-of-project receipt, and supports
explicit forward inverse rollback against the new revision without rewriting history (FLOW-15).
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any

from compute_plane.native_journal import regular, save_json
from graph_backlog.algorithms import readiness
from graph_backlog.core import WorkGraph
from graph_backlog.jsonutil import compute_revision_hash, sha256_canonical
from graph_backlog.mutations import add_node_to_graph, execute_graph_transaction
from graph_backlog.validation import validate_work_graph

from . import relay_mesh, work_change, work_order, work_run
from .native_agent import read_json
from .native_installation import storage_root


SCHEMA = 'tare.tools/graph-patch/1'

MAX_CREATES = 16
MAX_WORKS = 64
MAX_TEXT = 240
MAX_SUMMARY = 1000
MAX_REASON = 500
MAX_REFS = 32
MAX_LIST_ITEMS = 32

PRIORITIES = ('P0', 'P1', 'P2', 'P3')
HORIZONS = ('H0', 'H1', 'H2', 'H3', 'H4')
CRITICALITIES = ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')
NODE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
REPO_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?$')

_PATCH_KEYS = frozenset({'create', 'reorder', 'group'})
_CREATE_KEYS = frozenset({
    'id', 'title', 'cluster', 'priority', 'horizon', 'criticality',
    'summary', 'depends_on', 'tags', 'exit_criteria', 'spec_ref',
    'repository', 'target_paths',
})
_REORDER_KEYS = frozenset({'priority', 'prerequisites'})
_GROUP_KEYS = frozenset({'cluster', 'horizon'})


def _clean_text(value: Any, *, field: str, max_len: int, required: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{field} must be a string.')
    cleaned = ' '.join(value.strip().split())
    if required and not cleaned:
        raise ValueError(f'{field} must not be empty.')
    if len(cleaned) > max_len:
        raise ValueError(f'{field} exceeds {max_len} characters.')
    return cleaned


def _clean_str_list(value: Any, *, field: str, max_items: int = MAX_LIST_ITEMS, max_len: int = MAX_TEXT) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise ValueError(f'{field} must be a list of at most {max_items} strings.')
    out: list[str] = []
    seen: set[str] = set()
    for raw in value:
        item = _clean_text(raw, field=field, max_len=max_len)
        if item in seen:
            raise ValueError(f'{field} contains duplicate entry: {item}')
        seen.add(item)
        out.append(item)
    return out


def _check_unstarted(wg: WorkGraph, work_id: str, *, action: str) -> None:
    node = wg.by_id[work_id]
    if wg.status_of(node) != 'NOT_DONE':
        raise ValueError(f'{action} affects completed/superseded Work {work_id}; use explicit Work revision.')
    state = work_run.status(work_id)
    if state['train'] or state['last_run'] or state['receipt_errors']:
        raise ValueError(f'Reconcile or revise the existing execution of {work_id} before {action}.')


def current(work_id: str) -> dict[str, Any]:
    """Return current editable scheduling/grouping fields for an existing Work."""
    wg = work_order.graph()
    if work_id not in wg.by_id:
        raise ValueError('Unknown Work: ' + str(work_id))
    node = wg.by_id[work_id]
    return {
        'priority': node['priority'],
        'prerequisites': sorted({pre for _, pre in wg.block_in[work_id]}),
        'cluster': node['cluster'],
        'horizon': node['horizon'],
    }


def _ready_summary(wg: WorkGraph, key: str) -> dict[str, Any]:
    val = readiness(wg, wg.by_id[key], 'operational')
    return {
        'ready': val['ready'],
        'reasons': val['reasons'],
        'prerequisites': val['unresolved_prerequisites'],
    }


def _normalize_patch(patch: Any) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    if not isinstance(patch, dict) or not patch:
        raise ValueError('GraphPatch must be a non-empty object with create, reorder, and/or group.')
    unknown = sorted(set(patch) - _PATCH_KEYS)
    if unknown:
        raise ValueError(f'Unsupported GraphPatch operation(s): {", ".join(unknown)}')

    raw_creates = patch.get('create', [])
    raw_reorders = patch.get('reorder', {})
    raw_groups = patch.get('group', {})

    if not isinstance(raw_creates, list):
        raise ValueError('GraphPatch.create must be a list.')
    if not isinstance(raw_reorders, dict):
        raise ValueError('GraphPatch.reorder must be an object keyed by Work ID.')
    if not isinstance(raw_groups, dict):
        raise ValueError('GraphPatch.group must be an object keyed by Work ID.')
    if len(raw_creates) > MAX_CREATES:
        raise ValueError(f'GraphPatch may create at most {MAX_CREATES} Works per patch.')

    creates: list[dict[str, Any]] = []
    seen_create_ids: set[str] = set()
    for idx, item in enumerate(raw_creates):
        if not isinstance(item, dict):
            raise ValueError(f'create[{idx}] must be an object.')
        extra = sorted(set(item) - _CREATE_KEYS)
        if extra:
            raise ValueError(f'create[{idx}] has unsupported field(s): {", ".join(extra)}')
        nid = _clean_text(item.get('id'), field=f'create[{idx}].id', max_len=128)
        if not NODE_ID_RE.fullmatch(nid):
            raise ValueError(f'create[{idx}].id {nid!r} must match {NODE_ID_RE.pattern}')
        if nid in seen_create_ids:
            raise ValueError(f'Duplicate created Work ID in patch: {nid}')
        seen_create_ids.add(nid)
        title = _clean_text(item.get('title'), field=f'create[{idx}].title', max_len=MAX_TEXT)
        cluster = _clean_text(item.get('cluster', 'general'), field=f'create[{idx}].cluster', max_len=120)
        priority = item.get('priority', 'P1')
        if priority not in PRIORITIES:
            raise ValueError(f'create[{idx}].priority must be one of {PRIORITIES}.')
        horizon = item.get('horizon', 'H1')
        if horizon not in HORIZONS:
            raise ValueError(f'create[{idx}].horizon must be one of {HORIZONS}.')
        criticality = str(item.get('criticality', 'MEDIUM')).upper()
        if criticality not in CRITICALITIES:
            raise ValueError(f'create[{idx}].criticality must be one of {CRITICALITIES}.')
        summary = (
            _clean_text(item['summary'], field=f'create[{idx}].summary', max_len=MAX_SUMMARY)
            if item.get('summary') is not None else title
        )
        depends_on = _clean_str_list(item.get('depends_on'), field=f'create[{idx}].depends_on')
        if nid in depends_on:
            raise ValueError(f'create[{idx}].depends_on cannot include self ({nid}).')
        tags = _clean_str_list(item.get('tags'), field=f'create[{idx}].tags')
        exit_criteria = (
            _clean_str_list(item['exit_criteria'], field=f'create[{idx}].exit_criteria')
            if item.get('exit_criteria') is not None else [f'Complete {title}']
        )
        spec_ref = (
            _clean_text(item['spec_ref'], field=f'create[{idx}].spec_ref', max_len=MAX_TEXT)
            if item.get('spec_ref') is not None else None
        )
        repository = (
            _clean_text(item['repository'], field=f'create[{idx}].repository', max_len=128)
            if item.get('repository') is not None else None
        )
        if repository is not None and not REPO_ID_RE.fullmatch(repository):
            raise ValueError(f'create[{idx}].repository {repository!r} has invalid repository identity.')
        target_paths = _clean_str_list(item.get('target_paths'), field=f'create[{idx}].target_paths')
        entry: dict[str, Any] = {
            'id': nid,
            'title': title,
            'cluster': cluster,
            'priority': priority,
            'horizon': horizon,
            'criticality': criticality,
            'summary': summary,
            'depends_on': depends_on,
            'tags': tags,
            'exit_criteria': exit_criteria,
        }
        if spec_ref is not None:
            entry['spec_ref'] = spec_ref
        if repository is not None:
            entry['repository'] = repository
        if target_paths:
            entry['target_paths'] = target_paths
        creates.append(entry)

    reorders: dict[str, dict[str, Any]] = {}
    for key, edit in raw_reorders.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(edit, dict) or not edit:
            raise ValueError('Each GraphPatch.reorder entry must map an existing Work ID to priority and/or prerequisites.')
        extra = sorted(set(edit) - _REORDER_KEYS)
        if extra:
            raise ValueError(f'reorder[{key!r}] has unsupported field(s): {", ".join(extra)}')
        clean_edit: dict[str, Any] = {}
        if 'priority' in edit:
            if edit['priority'] not in PRIORITIES:
                raise ValueError(f'reorder[{key!r}].priority must be one of {PRIORITIES}.')
            clean_edit['priority'] = edit['priority']
        if 'prerequisites' in edit:
            deps = edit['prerequisites']
            if not isinstance(deps, list) or any(not isinstance(d, str) or not d.strip() for d in deps):
                raise ValueError(f'reorder[{key!r}].prerequisites must be a list of Work IDs.')
            if len(set(deps)) != len(deps) or key in deps:
                raise ValueError(f'reorder[{key!r}].prerequisites must contain distinct Work IDs other than {key!r}.')
            clean_edit['prerequisites'] = list(deps)
        reorders[key] = clean_edit

    groups: dict[str, dict[str, Any]] = {}
    for key, grp in raw_groups.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(grp, dict) or not grp:
            raise ValueError('Each GraphPatch.group entry must map an existing Work ID to cluster and/or horizon.')
        extra = sorted(set(grp) - _GROUP_KEYS)
        if extra:
            raise ValueError(f'group[{key!r}] has unsupported field(s): {", ".join(extra)}')
        clean_grp: dict[str, Any] = {}
        if 'cluster' in grp:
            clean_grp['cluster'] = _clean_text(grp['cluster'], field=f'group[{key!r}].cluster', max_len=120)
        if 'horizon' in grp:
            if grp['horizon'] not in HORIZONS:
                raise ValueError(f'group[{key!r}].horizon must be one of {HORIZONS}.')
            clean_grp['horizon'] = grp['horizon']
        groups[key] = clean_grp

    touched_total = len(seen_create_ids | set(reorders) | set(groups))
    if touched_total == 0 or touched_total > MAX_WORKS:
        raise ValueError(f'GraphPatch must touch between 1 and {MAX_WORKS} Works (got {touched_total}).')
    return creates, reorders, groups


def preview(
    root: str | Path,
    patch: dict[str, Any],
    reason: str,
    *,
    refs: list[str] | None = None,
    raw: dict[str, Any] | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Validate and preview a bounded GraphPatch (`create`, `reorder`, `group`) without mutating disk."""
    root_path = Path(root).resolve()
    control = Path(relay_mesh.RELAY_ROOT).resolve()
    clean_reason = _clean_text(reason, field='reason', max_len=MAX_REASON)
    clean_refs = _clean_str_list(refs, field='refs', max_items=MAX_REFS)
    creates, reorders, groups = _normalize_patch(patch)

    wg = work_order.graph() if raw is None else WorkGraph(raw)
    before = wg.to_dict()
    updated = copy.deepcopy(before)
    obs = observed_at or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')

    locked: set[str] = set()
    created_nodes: list[dict[str, Any]] = []
    created_ids: list[str] = []
    added_edges: list[dict[str, Any]] = []
    removed_edges: list[dict[str, Any]] = []

    # 1. Create new Work nodes through Backlog's add_node_to_graph() contract.
    cur_raw = copy.deepcopy(updated)
    for spec in creates:
        nid = spec['id']
        if nid in wg.by_id:
            raise ValueError(f'Work {nid!r} already exists in graph.')
        cur_wg = WorkGraph(cur_raw)
        for dep in spec['depends_on']:
            if dep not in cur_wg.by_id:
                raise ValueError(f'Created Work {nid!r} references unknown prerequisite {dep!r}.')
        edges_before_count = len(cur_raw['edges'])
        cur_raw = add_node_to_graph(
            cur_wg,
            nid,
            spec['title'],
            cluster=spec['cluster'],
            priority=spec['priority'],
            horizon=spec['horizon'],
            criticality=spec['criticality'],
            summary=spec['summary'],
            depends_on=spec['depends_on'],
            tags=spec['tags'],
            exit_criteria=spec['exit_criteria'],
            spec_ref=spec.get('spec_ref'),
        )
        # Reuse Backlog node defaults without its implicit ADMITTED state; bind one explicit repository scope
        # so created Works enter the existing intake/preparation lifecycle cleanly (matching relay/native_plan.py).
        repo_name = spec.get('repository') or root_path.name
        if not REPO_ID_RE.fullmatch(repo_name):
            raise ValueError(f'Created Work {nid!r} requires a valid repository identity (got {repo_name!r}).')
        node = next(n for n in cur_raw['nodes'] if n['id'] == nid)
        node['admission_state'] = 'PROPOSED_FROM_PLAN_NOT_ADMITTED'
        node['observed_at'] = obs
        node['projection_run_id'] = 'graph-patch/1'
        node['repository_scopes'] = [{
            'repository': repo_name,
            'grounding_refs': [],
            'target_paths': list(spec.get('target_paths') or []),
            'target_symbols': [],
        }]
        note_line = 'Operator GraphPatch create (unadmitted proposal): ' + clean_reason
        if clean_refs:
            note_line += ' [' + ', '.join(clean_refs) + ']'
        node['notes'] = [*node.get('notes', []), note_line]
        for ref in clean_refs:
            if ref in before.get('sources', {}) and ref not in node['source_refs']:
                node['source_refs'].append(ref)
        for edge in cur_raw['edges'][edges_before_count:]:
            edge['notes'] = ['Operator GraphPatch create: ' + clean_reason]
            added_edges.append(copy.deepcopy(edge))
        created_nodes.append(copy.deepcopy(node))
        created_ids.append(nid)
        locked.add(nid)

    updated = cur_raw
    valid_dep_ids = set(wg.by_id) | set(created_ids)

    # 2. Compose reorder and group mutations over existing unstarted Works.
    edit_ids = sorted(set(reorders) | set(groups))
    changes: list[dict[str, Any]] = []
    for key in edit_ids:
        if key not in wg.by_id:
            raise ValueError(f'GraphPatch target Work does not exist: {key}')
        orig_node = wg.by_id[key]
        old_deps = sorted({pre for _, pre in wg.block_in[key]})
        r_spec = reorders.get(key, {})
        g_spec = groups.get(key, {})

        new_priority = r_spec.get('priority', orig_node['priority'])
        new_deps = sorted(r_spec['prerequisites']) if 'prerequisites' in r_spec else old_deps
        if 'prerequisites' in r_spec:
            for dep in new_deps:
                if dep not in valid_dep_ids:
                    raise ValueError(f'reorder[{key!r}] references unknown prerequisite {dep!r}.')

        new_cluster = g_spec.get('cluster', orig_node['cluster'])
        new_horizon = g_spec.get('horizon', orig_node['horizon'])

        deps_changed = new_deps != old_deps
        node_changed = (
            new_priority != orig_node['priority']
            or new_cluster != orig_node['cluster']
            or new_horizon != orig_node['horizon']
        )
        if not deps_changed and not node_changed:
            continue

        cone = work_change.affected(wg, key) if deps_changed else [key]
        locked.update(cone)
        for affected_id in cone:
            _check_unstarted(wg, affected_id, action='GraphPatch')

        replacement = copy.deepcopy(orig_node)
        replacement['priority'] = new_priority
        replacement['cluster'] = new_cluster
        replacement['horizon'] = new_horizon
        if new_cluster != orig_node['cluster'] and replacement.get('bounded_contexts') == [orig_node['cluster']]:
            replacement['bounded_contexts'] = [new_cluster]
        replacement['canonical_revision'] = 'patch-' + sha256_canonical([
            orig_node, {'reorder': r_spec, 'group': g_spec, 'refs': clean_refs},
        ])[:24]
        if clean_refs:
            for ref in clean_refs:
                if ref in before.get('sources', {}) and ref not in replacement['source_refs']:
                    replacement['source_refs'].append(ref)

        updated['nodes'] = [replacement if n['id'] == key else n for n in updated['nodes']]

        if deps_changed:
            # Retain original relation type, evidence, and notes for every unchanged prerequisite.
            removed_edges.extend(copy.deepcopy(e) for e, pre in wg.block_in[key] if pre not in new_deps)
            known_refs = [ref for ref in clean_refs if ref in before.get('sources', {})]
            for pre in sorted(set(new_deps) - set(old_deps)):
                edge = {
                    'from': pre,
                    'to': key,
                    'type': 'UNLOCKS',
                    'semantic': True,
                    'source_refs': list(known_refs),
                    'source_details': [],
                    'confidence': {'score': 1},
                    'notes': ['Operator GraphPatch: ' + clean_reason],
                    'requirements': {},
                }
                added_edges.append(edge)

        changes.append({
            'work_id': key,
            'before': copy.deepcopy(orig_node),
            'after': copy.deepcopy(replacement),
            'priority_before': orig_node['priority'],
            'priority_after': new_priority,
            'prerequisites_before': old_deps,
            'prerequisites_after': new_deps,
            'cluster_before': orig_node['cluster'],
            'cluster_after': new_cluster,
            'horizon_before': orig_node['horizon'],
            'horizon_after': new_horizon,
        })

    if not created_nodes and not changes:
        raise ValueError('No GraphPatch changes to apply.')

    # Rebuild edges preserving exact original unchanged edges + new edges.
    kept_edges = [e for e in before['edges'] if e not in removed_edges]
    updated['edges'] = kept_edges + added_edges
    updated['revision'] = compute_revision_hash(updated)

    validation = validate_work_graph(updated)
    if validation['status'] != 'PASS':
        raise ValueError('GraphPatch violates graph constraints: ' + str(validation['errors']))

    after_wg = WorkGraph(updated)
    impact: dict[str, Any] = {}
    for key in sorted(locked):
        impact[key] = {
            'before': _ready_summary(wg, key) if key in wg.by_id else None,
            'after': _ready_summary(after_wg, key),
        }

    normalized_input: dict[str, Any] = {}
    if creates:
        normalized_input['create'] = creates
    if reorders:
        normalized_input['reorder'] = reorders
    if groups:
        normalized_input['group'] = groups

    value = {
        'schema': SCHEMA,
        'mode': 'forward',
        'rollback_of': None,
        'root': str(root_path),
        'control_root': str(control),
        'graph_path': str(Path(relay_mesh.WORK_GRAPH_FILE).resolve()),
        'reason': clean_reason,
        'refs': clean_refs,
        'observed_at': obs,
        'operations': normalized_input,
        'base_revision': compute_revision_hash(before),
        'result_revision': updated['revision'],
        'created_nodes': created_nodes,
        'removed_node_ids': [],
        'changes': changes,
        'removed_edges': removed_edges,
        'added_edges': added_edges,
        'locked_works': sorted(locked),
        'impact': impact,
    }
    return {'status': 'PREVIEW', 'sha256': sha256_canonical(value), 'patch': value}


def _load_patch_view(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    view = read_json(Path(source), 4 * 1024 * 1024) if isinstance(source, (str, Path)) else source
    if not isinstance(view, dict) or not isinstance(view.get('patch'), dict):
        raise ValueError('Invalid GraphPatch receipt/view.')
    patch = view['patch']
    if patch.get('schema') != SCHEMA or view.get('sha256') != sha256_canonical(patch):
        raise ValueError('GraphPatch receipt schema or SHA-256 verification failed.')
    return view


def preview_rollback(
    source: str | Path | dict[str, Any],
    reason: str,
    *,
    raw: dict[str, Any] | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Compute an explicit forward inverse GraphPatch against the live revision without rewriting history."""
    orig_view = _load_patch_view(source)
    orig = orig_view['patch']
    if orig.get('mode') != 'forward':
        raise ValueError('Rollback requires a forward GraphPatch receipt.')
    clean_reason = _clean_text(reason, field='reason', max_len=MAX_REASON)

    control = Path(relay_mesh.RELAY_ROOT).resolve()
    graph_path = Path(relay_mesh.WORK_GRAPH_FILE).resolve()
    if orig['control_root'] != str(control) or orig['graph_path'] != str(graph_path):
        raise ValueError('GraphPatch receipt control root or graph path does not match active workspace.')

    wg = work_order.graph() if raw is None else WorkGraph(raw)
    before = wg.to_dict()
    current_rev = compute_revision_hash(before)
    if current_rev != orig['result_revision']:
        raise ValueError('Graph diverged after applied GraphPatch; explicit inverse rollback refused.')

    created_ids = [n['id'] for n in orig.get('created_nodes', [])]
    created_set = set(created_ids)
    modified_ids = [c['work_id'] for c in orig.get('changes', [])]
    locked = sorted(set(orig.get('locked_works', [])) | created_set | set(modified_ids))

    # Every created or modified Work must still be unstarted and unmodified since the applied patch.
    for nid in created_ids:
        if nid not in wg.by_id:
            raise ValueError(f'Created Work {nid!r} is missing from graph; cannot roll back.')
        _check_unstarted(wg, nid, action='GraphPatch rollback')
        orig_node = next(n for n in orig['created_nodes'] if n['id'] == nid)
        if wg.by_id[nid] != orig_node:
            raise ValueError(f'Created Work {nid!r} changed after patch; explicit inverse rollback refused.')

    # Refuse removing a created node if any external edge outside the patch's added_edges depends on it.
    orig_added_edges = orig.get('added_edges', [])
    for edge in before['edges']:
        if (edge['from'] in created_set or edge['to'] in created_set) and edge not in orig_added_edges:
            raise ValueError(
                f"Created Work referenced by subsequent edge {edge['from']} -> {edge['to']}; rollback refused."
            )

    reverse_changes: list[dict[str, Any]] = []
    for ch in orig.get('changes', []):
        nid = ch['work_id']
        if nid not in wg.by_id:
            raise ValueError(f'Modified Work {nid!r} is missing from graph; cannot roll back.')
        _check_unstarted(wg, nid, action='GraphPatch rollback')
        if wg.by_id[nid] != ch['after']:
            raise ValueError(f'Modified Work {nid!r} changed after patch; explicit inverse rollback refused.')
        reverse_changes.append({
            'work_id': nid,
            'before': copy.deepcopy(ch['after']),
            'after': copy.deepcopy(ch['before']),
            'priority_before': ch['priority_after'],
            'priority_after': ch['priority_before'],
            'prerequisites_before': list(ch['prerequisites_after']),
            'prerequisites_after': list(ch['prerequisites_before']),
            'cluster_before': ch['cluster_after'],
            'cluster_after': ch['cluster_before'],
            'horizon_before': ch['horizon_after'],
            'horizon_after': ch['horizon_before'],
        })

    restored_by_id = {ch['work_id']: ch['after'] for ch in reverse_changes}
    updated = copy.deepcopy(before)
    updated['nodes'] = [
        restored_by_id.get(n['id'], n)
        for n in before['nodes']
        if n['id'] not in created_set
    ]
    inv_removed_edges = copy.deepcopy(orig_added_edges)
    inv_added_edges = copy.deepcopy(orig.get('removed_edges', []))
    updated['edges'] = [e for e in before['edges'] if e not in inv_removed_edges] + inv_added_edges
    updated['revision'] = compute_revision_hash(updated)

    validation = validate_work_graph(updated)
    if validation['status'] != 'PASS':
        raise ValueError('Inverse GraphPatch violates graph constraints: ' + str(validation['errors']))

    after_wg = WorkGraph(updated)
    impact: dict[str, Any] = {}
    for key in locked:
        impact[key] = {
            'before': _ready_summary(wg, key) if key in wg.by_id else None,
            'after': _ready_summary(after_wg, key) if key in after_wg.by_id else None,
        }

    obs = observed_at or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    value = {
        'schema': SCHEMA,
        'mode': 'rollback',
        'rollback_of': orig_view['sha256'],
        'root': orig['root'],
        'control_root': str(control),
        'graph_path': str(graph_path),
        'reason': clean_reason,
        'refs': [f"rollback:{orig_view['sha256'][:16]}"],
        'observed_at': obs,
        'operations': {'rollback_of': orig_view['sha256']},
        'base_revision': current_rev,
        'result_revision': updated['revision'],
        'created_nodes': [],
        'removed_node_ids': created_ids,
        'changes': reverse_changes,
        'removed_edges': inv_removed_edges,
        'added_edges': inv_added_edges,
        'locked_works': locked,
        'impact': impact,
    }
    return {'status': 'PREVIEW', 'sha256': sha256_canonical(value), 'patch': value}


def apply(view: dict[str, Any]) -> dict[str, Any]:
    """Apply a verified GraphPatch preview (forward or explicit rollback) with CAS, locks, and receipt."""
    checked = _load_patch_view(view)
    value = checked['patch']
    digest = checked['sha256']
    if (value['control_root'] != str(Path(relay_mesh.RELAY_ROOT).resolve())
            or value['graph_path'] != str(Path(relay_mesh.WORK_GRAPH_FILE).resolve())):
        raise ValueError('GraphPatch review or control root changed.')

    directory = regular(storage_root() / 'graph-patch' / digest)
    if directory.resolve().is_relative_to(Path(value['root'])):
        raise ValueError('GraphPatch receipts must remain outside the project.')
    receipt_file = directory / 'review.json'

    with work_change.work_locks(value['locked_works']):
        def mutate(wg: WorkGraph) -> dict[str, Any]:
            raw = wg.to_dict()
            revision = compute_revision_hash(raw)
            if revision == value['result_revision']:
                if not receipt_file.exists() or read_json(receipt_file, 4 * 1024 * 1024) != checked:
                    raise ValueError('Previous GraphPatch receipt is unavailable.')
                return raw
            if revision != value['base_revision']:
                raise ValueError('Graph changed; preview GraphPatch again.')
            if value['mode'] == 'forward':
                fresh = preview(
                    value['root'],
                    value['operations'],
                    value['reason'],
                    refs=value['refs'],
                    raw=raw,
                    observed_at=value['observed_at'],
                )
            elif value['mode'] == 'rollback':
                orig_receipt = regular(storage_root() / 'graph-patch' / value['rollback_of'] / 'review.json')
                if not orig_receipt.exists():
                    raise ValueError('Original GraphPatch receipt required for rollback verification is unavailable.')
                fresh = preview_rollback(
                    orig_receipt,
                    value['reason'],
                    raw=raw,
                    observed_at=value['observed_at'],
                )
            else:
                raise ValueError(f"Unsupported GraphPatch mode: {value['mode']!r}")
            if fresh != checked:
                raise ValueError('GraphPatch state or execution changed; preview again.')

            directory.mkdir(parents=True, exist_ok=True)
            save_json(receipt_file, checked)

            out = copy.deepcopy(raw)
            removed_ids = set(value.get('removed_node_ids', []))
            replacements = {row['work_id']: row['after'] for row in value.get('changes', [])}
            out['nodes'] = [
                replacements.get(n['id'], n)
                for n in out['nodes']
                if n['id'] not in removed_ids
            ]
            out['nodes'].extend(copy.deepcopy(value.get('created_nodes', [])))
            out['edges'] = [
                e for e in out['edges'] if e not in value.get('removed_edges', [])
            ] + copy.deepcopy(value.get('added_edges', []))
            return out

        result = execute_graph_transaction(value['graph_path'], mutate)

    work_ids = [n['id'] for n in value.get('created_nodes', [])] + [
        r['work_id'] for r in value.get('changes', [])
    ] + list(value.get('removed_node_ids', []))
    return {
        'status': 'GRAPH_PATCH_ROLLED_BACK' if value['mode'] == 'rollback' else 'GRAPH_PATCH_APPLIED',
        'mode': value['mode'],
        'sha256': digest,
        'work_ids': list(dict.fromkeys(work_ids)),
        'created_ids': [n['id'] for n in value.get('created_nodes', [])],
        'removed_ids': list(value.get('removed_node_ids', [])),
        'revision': result['revision'],
        'receipt': str(receipt_file),
        'generation_calls': 0,
    }


def render(view: dict[str, Any]) -> str:
    """Render a plain-text, selectable GraphPatch review diff for CLI and TUI."""
    value = view['patch']
    heading = (
        f"GraphPatch rollback of {value['rollback_of'][:16]}: {value['reason']}"
        if value['mode'] == 'rollback'
        else f"GraphPatch review: {value['reason']}"
    )
    lines = [
        heading,
        f"Graph: {value['graph_path']}",
        f"Base revision: {value['base_revision']}",
        f"Result revision: {value['result_revision']}",
        f"Proposal: {view['sha256']}",
    ]
    if value.get('refs'):
        lines.append('Refs: ' + ', '.join(value['refs']))

    for node in value.get('created_nodes', []):
        deps = [e['from'] for e in value.get('added_edges', []) if e['to'] == node['id']]
        lines.append(
            f"+ Create {node['id']}: {node['title']} "
            f"[{node['cluster']} · {node['horizon']} · {node['priority']} · {node['criticality']}]"
        )
        lines.append('  Prerequisites: ' + (', '.join(sorted(deps)) or 'none'))
        imp = value['impact'][node['id']]['after']
        lines.append('  Readiness: ' + ('Ready' if imp['ready'] else 'Blocked'))

    for nid in value.get('removed_node_ids', []):
        lines.append(f'- Remove created Work {nid} (unstarted)')

    for ch in value.get('changes', []):
        wid = ch['work_id']
        diffs = []
        if ch['priority_before'] != ch['priority_after']:
            diffs.append(f"priority {ch['priority_before']} → {ch['priority_after']}")
        if ch['cluster_before'] != ch['cluster_after']:
            diffs.append(f"cluster {ch['cluster_before']} → {ch['cluster_after']}")
        if ch['horizon_before'] != ch['horizon_after']:
            diffs.append(f"horizon {ch['horizon_before']} → {ch['horizon_after']}")
        header_diff = '; '.join(diffs) if diffs else 'prerequisites updated'
        lines.append(f'{wid}: {header_diff}')
        if ch['prerequisites_before'] != ch['prerequisites_after']:
            lines.append(
                '  Prerequisites: '
                + (', '.join(ch['prerequisites_before']) or 'none')
                + ' → '
                + (', '.join(ch['prerequisites_after']) or 'none')
            )
        imp = value['impact'].get(wid)
        if imp and imp.get('before') and imp.get('after'):
            b_state = 'Ready' if imp['before']['ready'] else 'Blocked'
            a_state = 'Ready' if imp['after']['ready'] else 'Blocked'
            lines.append(f'  {wid} readiness: {b_state} → {a_state}')
            if imp['after']['prerequisites']:
                waiting = [
                    p['id'] for p in imp['after']['prerequisites']
                    if isinstance(p, dict) and p.get('id') and not p.get('satisfied')
                ]
                if waiting:
                    lines.append('  Waiting for: ' + ', '.join(waiting))

    lines.append('Completed Works and unchanged prerequisite evidence remain preserved. No work has started.')
    return '\n'.join(lines)


def _patch_from_cli_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.patch:
        loaded = read_json(Path(args.patch), 4 * 1024 * 1024)
        if not isinstance(loaded, dict):
            raise ValueError('Patch JSON file must contain an object.')
        return loaded
    patch: dict[str, Any] = {}
    if args.create_id:
        deps = [d.strip() for d in (args.depends_on or '').split(',') if d.strip()]
        entry: dict[str, Any] = {
            'id': args.create_id,
            'title': args.title or args.create_id,
            'cluster': args.cluster or 'general',
            'priority': args.priority or 'P1',
            'horizon': args.horizon or 'H1',
            'depends_on': deps,
        }
        if args.summary:
            entry['summary'] = args.summary
        patch['create'] = [entry]
    if args.group_id:
        grp: dict[str, Any] = {}
        if args.group_cluster:
            grp['cluster'] = args.group_cluster
        if args.group_horizon:
            grp['horizon'] = args.group_horizon
        patch['group'] = {args.group_id: grp}
    if not patch:
        raise ValueError('Provide --patch <json>, --create-id, or --group-id.')
    return patch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare graph-patch',
        description='Preview, apply, or roll back a bounded reviewable WorkGraph GraphPatch (FLOW-15).',
    )
    sub = parser.add_subparsers(dest='action', required=True)

    p_prev = sub.add_parser('preview', help='Validate and preview a bounded GraphPatch without mutating work-graph.json')
    p_prev.add_argument('--root', type=Path, default=Path.cwd(), help='Project workspace root')
    p_prev.add_argument('--patch', type=Path, help='JSON file with create/reorder/group operations')
    p_prev.add_argument('--create-id', help='Inline create: new Work ID')
    p_prev.add_argument('--title', help='Inline create: Work title')
    p_prev.add_argument('--cluster', help='Inline create: Work cluster')
    p_prev.add_argument('--priority', choices=PRIORITIES, help='Inline create: priority (P0..P3)')
    p_prev.add_argument('--horizon', choices=HORIZONS, help='Inline create: horizon (H0..H4)')
    p_prev.add_argument('--summary', help='Inline create: summary')
    p_prev.add_argument('--depends-on', help='Inline create: comma-separated prerequisite Work IDs')
    p_prev.add_argument('--group-id', help='Inline group: existing unstarted Work ID')
    p_prev.add_argument('--group-cluster', help='Inline group: new cluster name')
    p_prev.add_argument('--group-horizon', choices=HORIZONS, help='Inline group: new horizon (H0..H4)')
    p_prev.add_argument('--reason', required=True, help='Explicit reason for this GraphPatch')
    p_prev.add_argument('--ref', action='append', default=[], help='Optional provenance ref (repeatable)')
    p_prev.add_argument('--out', type=Path, help='Write frozen preview JSON to this path for later apply')
    p_prev.add_argument('--json', action='store_true', dest='as_json')

    p_app = sub.add_parser('apply', help='Apply a frozen GraphPatch preview JSON with CAS and locks')
    p_app.add_argument('--preview', required=True, type=Path, help='Frozen preview JSON written by preview')
    p_app.add_argument('--json', action='store_true', dest='as_json')

    p_rb = sub.add_parser('rollback', help='Preview (or --apply) an explicit forward inverse GraphPatch from a receipt')
    p_rb.add_argument('--receipt', required=True, type=Path, help='Applied GraphPatch review.json receipt path')
    p_rb.add_argument('--reason', required=True, help='Explicit reason for rolling back')
    p_rb.add_argument('--out', type=Path, help='Write frozen inverse preview JSON to this path')
    p_rb.add_argument('--apply', action='store_true', help='Apply the inverse patch immediately after preview validation')
    p_rb.add_argument('--json', action='store_true', dest='as_json')

    args = parser.parse_args(argv)
    try:
        if args.action == 'preview':
            spec = _patch_from_cli_args(args)
            view = preview(args.root, spec, args.reason, refs=args.ref or None)
            if args.out:
                out_path = regular(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                save_json(out_path, view)
            print(json.dumps(view, indent=2, ensure_ascii=False) if args.as_json else render(view))
            return 0
        if args.action == 'apply':
            loaded = read_json(args.preview, 4 * 1024 * 1024)
            res = apply(loaded)
            print(json.dumps(res, indent=2, ensure_ascii=False) if args.as_json else (
                f"{res['status']} · rev={res['revision']} · works={', '.join(res['work_ids'])} · receipt={res['receipt']}"
            ))
            return 0
        if args.action == 'rollback':
            rb_view = preview_rollback(args.receipt, args.reason)
            if args.out:
                out_path = regular(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                save_json(out_path, rb_view)
            if args.apply:
                res = apply(rb_view)
                print(json.dumps(res, indent=2, ensure_ascii=False) if args.as_json else (
                    f"{res['status']} · rev={res['revision']} · works={', '.join(res['work_ids'])} · receipt={res['receipt']}"
                ))
            else:
                print(json.dumps(rb_view, indent=2, ensure_ascii=False) if args.as_json else render(rb_view))
            return 0
    except (OSError, ValueError) as exc:
        print(f'graph-patch: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
