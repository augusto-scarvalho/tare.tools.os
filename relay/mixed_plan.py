"""Deterministic mixed-plan unit splitting (Step 4 of mixed-type routing).

Follows the ratified 4-part strategy without adding any model call:
1. Weakest link: a route covers a plan when it reaches each task's requested class on that task's type.
2. Single model when sufficient: if any eligible route covers every non-critical task and is tied-best
   for every critical task, keep one single unit (cheapest sufficient first, identical to Step 2).
3. Uncovered non-critical tasks: when no single route covers everything, extract only the uncovered
   tasks that another eligible route strictly improves into their own specialist unit(s).
4. Critical tasks: extract any critical task whose optimal route for its type differs from the rest's
   route into its own unit so it runs on the best model for its type; run the final unit with the
   combined integration checks after all earlier split units have landed.

Pins, coordinator-chosen routes, single-task plans, overlapping target paths, and cyclic dependencies
fail closed to fewer/single units rather than breaking work_forms.lint() or overriding user choice.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any


MAX_KEY_LEN = 48


def _safe_unit_key(task_id: str, index: int) -> str:
    """Return a work_forms.lint-compliant split unit key (`[a-z0-9][a-z0-9-]{0,47}`)."""
    suffix = f'-u{index}'
    cleaned = re.sub(r'[^a-z0-9-]+', '-', str(task_id or 'unit').lower()).strip('-')
    if not cleaned or not cleaned[0].isalnum():
        cleaned = 'u-' + cleaned
    prefix = cleaned[: max(1, MAX_KEY_LEN - len(suffix))].rstrip('-') or 'u'
    return f'{prefix}{suffix}'


def eligible_routes(parent: dict[str, Any] | None = None, *, chosen: str | None = None) -> tuple[bool, list[tuple[str, dict[str, Any]]]]:
    """Return `(fixed, candidates)` of eligible implementer `(route_name, deployment)` in ladder order.

    `fixed` is True when an implementer pin or an explicit coordinator-chosen route fixes one route
    (in which case a plan must never be split). Runs strictly offline (`probe=False`, zero network/LLM calls).
    """
    from .execution_scope import current, execution_tiers, is_pro, kind as scope_kind, refusal
    from .native_catalog import select
    from .turn_engine import available, implementer_tiers, surplus_first
    from .work_units import lapsing_outside

    temporary = current()
    if temporary.pin('implementer') or chosen:
        return True, []

    ladder = list(dict.fromkeys(name for tier in execution_tiers(implementer_tiers()) for name in tier))
    allowed = surplus_first(ladder + lapsing_outside(ladder))
    if temporary.prefer:
        def _other(name: str) -> bool:
            try:
                return scope_kind(select(name)) != temporary.prefer
            except (ValueError, OSError, KeyError, TypeError):
                return True
        allowed.sort(key=_other)

    candidates: list[tuple[str, dict[str, Any]]] = []
    for name in allowed:
        try:
            deployment, _why = available(name, probe=False)
        except (ValueError, OSError, KeyError, TypeError):
            continue
        if deployment is None:
            continue
        if refusal('implementer', deployment, name):
            continue
        candidates.append((name, deployment))
    if (
        not candidates
        and parent
        and parent.get('native_profile')
        and isinstance(parent.get('id'), str)
        and not is_pro(parent)
        and temporary.allows(parent, 'implementer')[0]
        and not refusal('implementer', parent, parent['id'])
    ):
        candidates.append((parent['id'], parent))
    return False, candidates


def _task_paths(task: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys([*(task.get('target_paths') or []), *(task.get('delete_paths') or [])]))


def _group_overlapping_tasks(tasks: list[dict[str, Any]]) -> list[list[int]]:
    """Group task indices whose target/delete paths overlap (work_forms.lint requires disjoint unit paths)."""
    from .work_parallel import overlap

    n = len(tasks)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    paths_by_idx = [_task_paths(t) for t in tasks]
    for i in range(n):
        for j in range(i + 1, n):
            if overlap(paths_by_idx[i], paths_by_idx[j]):
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return [groups[root] for root in sorted(groups)]


def _group_shortfall(deployment: dict[str, Any], group_tasks: list[dict[str, Any]], kept: dict[str, Any] | None) -> int:
    from .model_signals import ORDER, short

    return max(
        (short(deployment, t['needs'], t.get('kind'), kept) for t in group_tasks if t.get('needs') in ORDER),
        default=0,
    )


def _group_crit_rank(deployment: dict[str, Any], group_tasks: list[dict[str, Any]], kept: dict[str, Any] | None) -> tuple[Any, ...]:
    from .model_signals import best_first

    crit_tasks = [t for t in group_tasks if t.get('critical')]
    return max(best_first(deployment, t.get('kind'), kept) for t in crit_tasks)


def _group_has_critical(group_tasks: list[dict[str, Any]]) -> bool:
    return any(t.get('critical') for t in group_tasks)


def _group_has_hints(group_tasks: list[dict[str, Any]]) -> bool:
    from .model_signals import ORDER

    return any(t.get('needs') in ORDER or t.get('critical') for t in group_tasks)


def _condense_cycles(bucket_order: list[str], bucket_tasks: dict[str, list[int]], tasks: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[int]]]:
    """Ensure the bucket dependency graph is acyclic by merging any cycle (SCC) into one bucket."""
    task_key_to_bucket: dict[str, str] = {}
    for bkey, idxs in bucket_tasks.items():
        for i in idxs:
            if tk := tasks[i].get('key'):
                task_key_to_bucket[str(tk)] = bkey

    adj: dict[str, set[str]] = {b: set() for b in bucket_order}
    for bkey, idxs in bucket_tasks.items():
        for i in idxs:
            for dep in tasks[i].get('depends_on') or []:
                dep_b = task_key_to_bucket.get(str(dep))
                if dep_b and dep_b != bkey:
                    adj[dep_b].add(bkey)

    # Tarjan's strongly connected components.
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in sorted(adj.get(node, ())):
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])
        if lowlink[node] == indices[node]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == node:
                    break
            sccs.append(comp)

    for b in bucket_order:
        if b not in indices:
            strongconnect(b)

    if all(len(c) == 1 for c in sccs):
        return bucket_order, bucket_tasks

    order_pos = {b: i for i, b in enumerate(bucket_order)}
    merged_tasks: dict[str, list[int]] = {}
    merged_order: list[str] = []
    for comp in sorted(sccs, key=lambda c: min(order_pos[b] for b in c)):
        rep = min(comp, key=lambda b: order_pos[b])
        merged_order.append(rep)
        merged_tasks[rep] = sorted({i for b in comp for i in bucket_tasks[b]})
    return merged_order, merged_tasks


def _topo_sort_buckets(bucket_order: list[str], bucket_tasks: dict[str, list[int]], tasks: list[dict[str, Any]]) -> list[str]:
    """Topological order over acyclic buckets, breaking ties by earliest planner task index."""
    task_key_to_bucket: dict[str, str] = {}
    for bkey, idxs in bucket_tasks.items():
        for i in idxs:
            if tk := tasks[i].get('key'):
                task_key_to_bucket[str(tk)] = bkey

    deps: dict[str, set[str]] = {b: set() for b in bucket_order}
    for bkey, idxs in bucket_tasks.items():
        for i in idxs:
            for dep in tasks[i].get('depends_on') or []:
                dep_b = task_key_to_bucket.get(str(dep))
                if dep_b and dep_b != bkey:
                    deps[bkey].add(dep_b)

    earliest = {b: min(bucket_tasks[b]) for b in bucket_order}
    remaining = set(bucket_order)
    ordered: list[str] = []
    while remaining:
        ready = sorted((b for b in remaining if deps[b] <= set(ordered)), key=lambda b: earliest[b])
        if not ready:  # defensive fallback (cycles already condensed)
            ready = [min(remaining, key=lambda b: earliest[b])]
        chosen_b = ready[0]
        ordered.append(chosen_b)
        remaining.remove(chosen_b)
    return ordered


def _build_unit_from_tasks(
    subset: list[dict[str, Any]],
    *,
    key: str,
    repository: str,
    extra_criteria: list[str] = (),
    extra_verifiers: list[str] = (),
    depends_on: list[str] = (),
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Build one executable unit dict from a subset of planner tasks (same hint rules as task_plan)."""
    from .model_choices import EFFORTS
    from .model_signals import ORDER
    from .work_units import test_file

    target_paths = list(dict.fromkeys(p for t in subset for p in (t.get('target_paths') or [])))
    delete_paths = list(dict.fromkeys(p for t in subset for p in (t.get('delete_paths') or [])))
    criteria = list(dict.fromkeys([*extra_criteria, *(c for t in subset for c in (t.get('criteria') or []))]))
    raw_tests = list(dict.fromkeys(p for t in subset for p in (t.get('test_paths') or [])))
    verifiers = list(dict.fromkeys([*extra_verifiers, *(v for t in subset for v in (t.get('verifiers') or []))]))

    # Keep only test_paths that exist on disk or are created by THIS unit's target_paths
    # (tests created by another split unit run on that unit and on the final integration unit).
    test_paths: list[str] = []
    for tp in raw_tests:
        tf = test_file(tp)
        if tf in target_paths or project_root is None or (project_root / tf).is_file():
            test_paths.append(tp)

    for path in target_paths:
        name = Path(path).name
        if (
            path.startswith('tests/')
            and name.endswith('.py')
            and (name.startswith('test_') or name.endswith('_test.py'))
            and not any(test_file(t) == path for t in test_paths)
        ):
            test_paths.append(path)

    unit: dict[str, Any] = {
        'key': key,
        'title': '; '.join(t['title'] for t in subset),
        'repository': repository,
        'target_paths': target_paths,
        **({'delete_paths': delete_paths} if delete_paths else {}),
        'criteria': criteria,
        'depends_on': list(depends_on),
        'test_paths': test_paths,
        'verifiers': verifiers,
    }
    needy = [t for t in subset if t.get('needs') in ORDER]
    if needy:
        hardest = max(needy, key=lambda t: ORDER.index(t['needs']))
        unit['needs'] = hardest['needs']
        if hardest.get('kind'):
            unit['kind'] = hardest['kind']
    if stated := [t['effort'] for t in subset if t.get('effort') in EFFORTS]:
        unit['effort'] = max(stated, key=EFFORTS.index)
    if any(t.get('critical') for t in subset):
        unit['critical'] = True
        if kind := next((t['kind'] for t in subset if t.get('critical') and t.get('kind')), None):
            unit.setdefault('kind', kind)
    if named := list(dict.fromkeys(t['kind'] for t in subset if t.get('kind'))):
        unit['kinds'] = named
    hints = [{k: t[k] for k in ('needs', 'kind', 'critical') if t.get(k)} for t in subset]
    if len(parts := [h for i, h in enumerate(hints) if h and h not in hints[:i]]) > 1:
        unit['parts'] = parts
    return unit


def plan_units(
    tasks: list[dict[str, Any]],
    *,
    task_id: str,
    repository: str,
    base_criteria: list[str],
    all_verifiers: list[str] = (),
    parent: dict[str, Any] | None = None,
    chosen: str | None = None,
    candidates: list[tuple[str, dict[str, Any]]] | None = None,
    kept: dict[str, Any] | None = None,
    project_root: Path | None = None,
    max_units: int = 8,
) -> dict[str, Any]:
    """Decide whether a multi-task plan stays 1 unit or splits across specialist implementer units.

    Returns:
      {
        'split': bool,
        'reason': str,
        'units': list[dict],          # empty when split is False (caller keeps its single aggregate unit)
        'split_summary': list[dict],  # human/UI-readable summary per split unit
      }
    """
    from .model_signals import boards

    if len(tasks) <= 1:
        return {'split': False, 'reason': 'single_task', 'units': [], 'split_summary': []}

    hints = [{k: t[k] for k in ('needs', 'kind', 'critical') if t.get(k)} for t in tasks]
    distinct_hints = [h for i, h in enumerate(hints) if h and h not in hints[:i]]
    if len(distinct_hints) <= 1:
        return {'split': False, 'reason': 'uniform_hints', 'units': [], 'split_summary': []}

    if candidates is None:
        fixed, candidates = eligible_routes(parent=parent, chosen=chosen)
        if fixed:
            return {'split': False, 'reason': 'fixed_route_or_pin', 'units': [], 'split_summary': []}
    elif chosen:
        return {'split': False, 'reason': 'fixed_route_or_pin', 'units': [], 'split_summary': []}

    if len(candidates) < 2:
        return {'split': False, 'reason': 'fewer_than_two_eligible_routes', 'units': [], 'split_summary': []}

    groups = _group_overlapping_tasks(tasks)
    if len(groups) <= 1:
        return {'split': False, 'reason': 'overlapping_target_paths', 'units': [], 'split_summary': []}

    if kept is None:
        kept = boards()

    group_task_lists = [[tasks[i] for i in g] for g in groups]
    crit_group_ids = [gi for gi, gt in enumerate(group_task_lists) if _group_has_critical(gt)]
    non_crit_group_ids = [gi for gi, gt in enumerate(group_task_lists) if not _group_has_critical(gt)]

    # Best achievable critical rank per critical group across all eligible candidates.
    best_crit_rank: dict[int, tuple[Any, ...]] = {}
    best_crit_route: dict[int, str] = {}
    for gi in crit_group_ids:
        ranked = [(_group_crit_rank(dep, group_task_lists[gi], kept), idx, rname)
                  for idx, (rname, dep) in enumerate(candidates)]
        best_r = min(ranked, key=lambda item: (item[0], item[1]))
        best_crit_rank[gi] = best_r[0]
        best_crit_route[gi] = best_r[2]

    # Choose base route for non-critical work (Rule 1 & 2: cheapest route covering all/most non-critical groups).
    base_idx = 0
    if non_crit_group_ids:
        base_scored = []
        for idx, (rname, dep) in enumerate(candidates):
            shortfalls = [_group_shortfall(dep, group_task_lists[gi], kept) for gi in non_crit_group_ids]
            uncovered_cnt = sum(1 for s in shortfalls if s > 0)
            worst_short = max(shortfalls, default=0)
            base_scored.append((uncovered_cnt, worst_short, idx, rname))
        base_scored.sort()
        base_idx = base_scored[0][2]
    base_name, base_dep = candidates[base_idx]

    # Rule 2 & Rule 4 exception:
    # - With non-critical tasks: keep 1 unit iff the rest's base route covers every non-critical group AND
    #   is already tied-best for every critical group ("salvo se o modelo do resto já for esse").
    # - With ONLY critical tasks: keep 1 unit iff one candidate is tied-best for every critical group.
    if non_crit_group_ids:
        base_covers_all = all(_group_shortfall(base_dep, group_task_lists[gi], kept) == 0 for gi in non_crit_group_ids)
        base_optimal_crit = all(_group_crit_rank(base_dep, group_task_lists[gi], kept) == best_crit_rank[gi] for gi in crit_group_ids)
        if base_covers_all and base_optimal_crit:
            return {'split': False, 'reason': f'single_route_covers_all:{base_name}', 'units': [], 'split_summary': []}
    else:
        for rname, dep in candidates:
            if all(_group_crit_rank(dep, group_task_lists[gi], kept) == best_crit_rank[gi] for gi in crit_group_ids):
                return {'split': False, 'reason': f'single_route_covers_all:{rname}', 'units': [], 'split_summary': []}

    # Assign each atomic path group into a bucket:
    # - 'base': covered by base_route (or un-improvable by any other candidate)
    # - 'crit:<route>': critical group whose optimal route is not achieved by base_route (Rule 4)
    # - 'spec:<route>': uncovered non-critical group strictly improved by another route (Rule 3)
    bucket_tasks: dict[str, list[int]] = {}
    bucket_meta: dict[str, dict[str, Any]] = {}

    def _add_to_bucket(bkey: str, gi: int, reason: str, target_route: str) -> None:
        bucket_tasks.setdefault(bkey, []).extend(groups[gi])
        if bkey not in bucket_meta:
            bucket_meta[bkey] = {'reason': reason, 'target_route': target_route}

    for gi in non_crit_group_ids:
        base_short = _group_shortfall(base_dep, group_task_lists[gi], kept)
        if base_short == 0 or not _group_has_hints(group_task_lists[gi]):
            _add_to_bucket('base', gi, 'base', base_name)
            continue
        # Rule 3: only extract if another eligible route strictly reduces shortfall.
        alt_scored = [(_group_shortfall(dep, group_task_lists[gi], kept), idx, rname)
                      for idx, (rname, dep) in enumerate(candidates)]
        alt_short, _alt_idx, alt_name = min(alt_scored)
        if alt_short < base_short:
            _add_to_bucket(f'spec:{alt_name}', gi, 'uncovered_task_type', alt_name)
        else:
            _add_to_bucket('base', gi, 'base', base_name)

    for gi in crit_group_ids:
        # Rule 4: critical task goes alone to the best route for its type unless base_route already equals best_crit_rank.
        if non_crit_group_ids and _group_crit_rank(base_dep, group_task_lists[gi], kept) == best_crit_rank[gi]:
            _add_to_bucket('base', gi, 'base', base_name)
        else:
            opt = best_crit_route[gi]
            _add_to_bucket(f'crit:{opt}', gi, 'critical_specialist', opt)

    bucket_order = list(bucket_tasks.keys())
    bucket_order, bucket_tasks = _condense_cycles(bucket_order, bucket_tasks, tasks)
    bucket_order = _topo_sort_buckets(bucket_order, bucket_tasks, tasks)

    # Cap at max_units (work_forms.MAX_UNITS = 8) by merging tail buckets if needed.
    while len(bucket_order) > max_units:
        tail = bucket_order.pop()
        bucket_tasks[bucket_order[-1]] = sorted(set(bucket_tasks[bucket_order[-1]]) | set(bucket_tasks.pop(tail)))

    if len(bucket_order) <= 1:
        return {'split': False, 'reason': 'collapsed_to_single_unit', 'units': [], 'split_summary': []}

    # Build ordered sequential units; the final unit carries all demand criteria and combined verifiers
    # for the integration check after earlier split units land.
    units: list[dict[str, Any]] = []
    split_summary: list[dict[str, Any]] = []
    for pos, bkey in enumerate(bucket_order, start=1):
        idxs = sorted(bucket_tasks[bkey])
        subset = [tasks[i] for i in idxs]
        is_final = (pos == len(bucket_order))
        ukey = _safe_unit_key(task_id, pos)
        prev_deps = [units[-1]['key']] if units else []
        u = _build_unit_from_tasks(
            subset,
            key=ukey,
            repository=repository,
            extra_criteria=base_criteria if is_final else (),
            extra_verifiers=all_verifiers if is_final else (),
            depends_on=prev_deps,
            project_root=project_root,
        )
        meta = bucket_meta.get(bkey, {'reason': 'base', 'target_route': base_name})
        units.append(u)
        split_summary.append({
            'key': ukey,
            'index': pos,
            'title': u['title'],
            'reason': meta['reason'],
            'expected_route': meta['target_route'],
            'needs': u.get('needs'),
            'kind': u.get('kind'),
            'kinds': u.get('kinds') or [],
            'critical': bool(u.get('critical')),
            'target_paths': list(u['target_paths']),
            'task_keys': [str(t.get('key') or f't{i}') for i, t in zip(idxs, subset)],
            'integration_final': is_final,
        })

    reasons = sorted({s['reason'] for s in split_summary if s['reason'] != 'base'})
    return {
        'split': True,
        'reason': '+'.join(reasons) or 'mixed_plan_split',
        'units': units,
        'split_summary': split_summary,
    }


def format_split_lines(split_summary: list[dict[str, Any]] | None) -> list[str]:
    """Render concise human-readable split lines for the 'Implement this plan?' dialog."""
    if not split_summary or len(split_summary) <= 1:
        return []
    from .model_signals import shown

    lines = ['', f'Automatic split ({len(split_summary)} sequential units — no single model covers every task without falling short):']
    for item in split_summary:
        tags = []
        if item.get('critical'):
            tags.append('critical specialist')
        elif item.get('reason') == 'uncovered_task_type':
            tags.append('uncovered type specialist')
        else:
            tags.append('base unit')
        if item.get('needs'):
            tags.append('needs ' + shown(item['needs']))
        if item.get('kinds'):
            tags.append(', '.join(item['kinds']))
        if item.get('integration_final'):
            tags.append('final integration check')
        lines.append(f"- Unit {item['index']} ({item['key']} · {'; '.join(tags)}): {item['title']}")
        lines.append(f"  Files: {', '.join(item.get('target_paths') or [])}")
    return lines
