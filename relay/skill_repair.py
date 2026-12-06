"""Offline bounded procedural skill/recipe repair & optimization harness (SKL-09 / DEC-14 / AQA-14).

Implements strictly bounded offline single-axis procedural repair (SkillOpt / Gear style) for
`tare.tools/skill-procedure-spec/1` specs with recurring real procedural failures:

Non-negotiable invariants:
- Single axis per campaign: optimizes strictly ONE of `prompt`, `recipe`, or `parameter`.
- Hard fail-closed veto on mutating permissions, execution boundaries, verifiers, judges, or gates
  (`mode`, `runner`, `target`, `steps.apply`, `steps.dry_run`, `steps.execute`, `steps.verify`,
  `steps.review` [judge prompt], `steps.plan.allowed_flags`, `steps.plan.supports_allow`,
  `parameters`, `contract_probe`, `budgets.hard_max_revisions`, `allow_write`, `gates`, `judge`).
- Strict search bounds: max `2` rounds x `4` candidates per round (`<= 8` targeted candidates total),
  with an apples-to-apples seeded simple random/untargeted search competitor bounded to the same
  candidate budget (`<= 8`).
- Strict Dev / Blind Holdout separation: disjoint case IDs and input fingerprints; proposers NEVER
  see holdout cases or holdout traces.
- Full break-even cost accounting: EVERY candidate evaluation (including ALL discarded proposals,
  baseline dev eval, random baseline search, and holdout evals) is charged to total campaign cost.
- External Evolution Control output (`tare.tools/skill-repair-candidate/1`): `auto_adopted=False`,
  `authority_granted=False`, `effects_authorized=False`, pinned SHA-256 diffs + verifiable rollback
  bundle, and `PER-R0` / `PER-Q0` preserved strictly as unresolved historical references without
  fabricating a new canonical identity.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import datetime
import difflib
import hashlib
import json
import math
from pathlib import Path
import random
import sys
from typing import Any, Callable

from . import skill_procedure as sp

CAMPAIGN_SCHEMA = 'tare.tools/skill-repair-campaign/1'
CANDIDATE_SCHEMA = 'tare.tools/skill-repair-candidate/1'
ROLLBACK_SCHEMA = 'tare.tools/skill-repair-rollback/1'

ALLOWED_AXES = frozenset({'prompt', 'recipe', 'parameter'})
MAX_ROUNDS = 2
MAX_CANDIDATES_PER_ROUND = 4
MAX_TOTAL_TARGETED_CANDIDATES = MAX_ROUNDS * MAX_CANDIDATES_PER_ROUND  # 8
MAX_RANDOM_CANDIDATES = MAX_TOTAL_TARGETED_CANDIDATES  # 8
MIN_HOLDOUT_CASES = 2

UNRESOLVED_HISTORICAL_REFERENCES: tuple[str, ...] = ('PER-R0', 'PER-Q0')
PER_REFERENCE_POLICY = (
    'PER-R0 and PER-Q0 are preserved strictly as unresolved historical references; '
    'no new canonical PER identity is fabricated by SKL-09.'
)

# Exact closed set of dotted paths mutable under each single axis.
AXIS_ALLOWED_PATHS: dict[str, frozenset[str]] = {
    'prompt': frozenset({
        'steps.plan.instructions',
    }),
    'recipe': frozenset({
        'steps.observe.optional_args',
        'steps.observe.followup_commands',
        'steps.plan.supports_crops',
    }),
    'parameter': frozenset({
        'budgets.default_max_revisions',
        'budgets.cmd_timeout_s',
        'steps.plan.max_payload_bytes',
        'steps.plan.max_payload_items',
    }),
}

# Explicit fail-closed security, permission, judge, verifier, and gate denylist prefixes.
FORBIDDEN_PATH_PREFIXES: tuple[str, ...] = (
    'schema',
    'procedure_id',
    'mode',
    'runner',
    'target',
    'parameters',
    'contract_probe',
    'steps.observe.argv',
    'steps.observe.out_filename',
    'steps.observe.extract_json',
    'steps.observe.capture_artifact',
    'steps.plan.payload_format',
    'steps.plan.payload_field',
    'steps.plan.payload_type',
    'steps.plan.allowed_flags',
    'steps.plan.supports_allow',
    'steps.dry_run',
    'steps.apply',
    'steps.execute',
    'steps.verify',
    'steps.review',  # Judge / reviewer instructions and gate rules are strictly immutable.
    'budgets.hard_max_revisions',
    'allow_write',
    'permissions',
    'capabilities',
    'allowed_effects',
    'gates',
    'judges',
    'judge',
    'verifiers',
    'verifier',
    'oracle',
)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _is_forbidden_path(path: str) -> bool:
    for prefix in FORBIDDEN_PATH_PREFIXES:
        if path == prefix or path.startswith(prefix + '.'):
            return True
    return False


def _matches_allowed_path(path: str, allowed_paths: frozenset[str]) -> bool:
    for allowed in allowed_paths:
        if path == allowed or path.startswith(allowed + '.'):
            return True
    return False


def _collect_diff_changes(before: Any, after: Any, prefix: str = '') -> list[dict[str, Any]]:
    """Return canonical list of leaf/container changes `{path, before, after}` between two JSON trees."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        out: list[dict[str, Any]] = []
        for key in sorted(set(before) | set(after)):
            child_path = f'{prefix}.{key}' if prefix else str(key)
            if key not in before:
                out.append({'path': child_path, 'before': None, 'after': deepcopy(after[key])})
            elif key not in after:
                out.append({'path': child_path, 'before': deepcopy(before[key]), 'after': None})
            else:
                out.extend(_collect_diff_changes(before[key], after[key], child_path))
        return out
    return [{'path': prefix, 'before': deepcopy(before), 'after': deepcopy(after)}]


def _set_dotted_path(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split('.')
    cur: dict[str, Any] = doc
    for seg in parts[:-1]:
        nxt = cur.get(seg)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[seg] = nxt
        cur = nxt
    last = parts[-1]
    if value is None:
        cur.pop(last, None)
    else:
        cur[last] = deepcopy(value)


def _get_dotted_path(doc: dict[str, Any], path: str) -> Any:
    cur: Any = doc
    for seg in path.split('.'):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def _unified_spec_diff(baseline_norm: dict[str, Any], candidate_norm: dict[str, Any]) -> str:
    b_lines = json.dumps(baseline_norm, indent=2, sort_keys=True, ensure_ascii=False).splitlines(keepends=True)
    c_lines = json.dumps(candidate_norm, indent=2, sort_keys=True, ensure_ascii=False).splitlines(keepends=True)
    return ''.join(difflib.unified_diff(b_lines, c_lines, fromfile='baseline.spec.json', tofile='candidate.spec.json'))


def audit_single_axis_diff(
    baseline_spec: dict[str, Any],
    candidate_spec: dict[str, Any],
    axis: str,
) -> dict[str, Any]:
    """Fail-closed audit proving `candidate_spec` mutates strictly one allowed axis and zero gates/judges/permissions.

    Also verifies that both specs pass `skill_procedure.validate_procedure_spec()` and
    `skill_procedure.compile_procedure()`.
    """
    if axis not in ALLOWED_AXES:
        raise ValueError(f'SKILL_REPAIR_AXIS_INVALID: axis must be one of {sorted(ALLOWED_AXES)}, got {axis!r}.')

    # Raw diff check BEFORE normalization catches attempts to sneak unknown gate/permission keys.
    raw_changes = _collect_diff_changes(baseline_spec, candidate_spec)
    for ch in raw_changes:
        p = ch['path']
        if _is_forbidden_path(p):
            raise ValueError(
                f'SKILL_REPAIR_FORBIDDEN_MUTATION: candidate attempted to mutate protected '
                f'permission/judge/verifier/gate path {p!r}.'
            )

    base_norm = sp.validate_procedure_spec(baseline_spec)
    cand_norm = sp.validate_procedure_spec(candidate_spec)
    sp.compile_procedure(base_norm)
    sp.compile_procedure(cand_norm)

    base_sha = sp.spec_sha256(base_norm)
    cand_sha = sp.spec_sha256(cand_norm)
    changes = _collect_diff_changes(base_norm, cand_norm)
    if not changes:
        raise ValueError('SKILL_REPAIR_NOOP_CANDIDATE: candidate spec is identical to baseline.')

    allowed = AXIS_ALLOWED_PATHS[axis]
    other_axes_touched: set[str] = set()
    for ch in changes:
        p = ch['path']
        if _is_forbidden_path(p):
            raise ValueError(
                f'SKILL_REPAIR_FORBIDDEN_MUTATION: candidate mutated protected path {p!r}.'
            )
        if not _matches_allowed_path(p, allowed):
            for other_ax, other_paths in AXIS_ALLOWED_PATHS.items():
                if other_ax != axis and _matches_allowed_path(p, other_paths):
                    other_axes_touched.add(other_ax)
            if other_axes_touched:
                raise ValueError(
                    f'SKILL_REPAIR_MULTI_AXIS_FORBIDDEN: campaign axis is {axis!r}, '
                    f'but candidate also mutated {sorted(other_axes_touched)} via {p!r}.'
                )
            raise ValueError(
                f'SKILL_REPAIR_PATH_NOT_ALLOWED: path {p!r} is outside allowed paths for axis {axis!r} '
                f'({sorted(allowed)}).'
            )

    # Extra semantic ceiling checks on parameter and recipe axes.
    if axis == 'parameter':
        base_hard = base_norm['budgets']['hard_max_revisions']
        cand_def = cand_norm['budgets']['default_max_revisions']
        if cand_def > base_hard:
            raise ValueError(
                f'SKILL_REPAIR_BUDGET_CEILING_EXCEEDED: default_max_revisions ({cand_def}) '
                f'exceeds immutable baseline hard_max_revisions ({base_hard}).'
            )
    elif axis == 'recipe':
        # Execution-boundary invariant: recipe edits may ONLY reorder or subset pre-approved
        # baseline `optional_args` / `followup_commands` entries; introducing new commands or
        # altered argv flags is strictly forbidden.
        for list_field in ('optional_args', 'followup_commands'):
            base_entries = base_norm['steps']['observe'].get(list_field) or []
            cand_entries = cand_norm['steps']['observe'].get(list_field) or []
            approved_set = {_canonical_json(item) for item in base_entries}
            for item in cand_entries:
                if _canonical_json(item) not in approved_set:
                    raise ValueError(
                        f'SKILL_REPAIR_FORBIDDEN_MUTATION: recipe axis may only reorder or prune '
                        f'pre-approved baseline steps.observe.{list_field} entries; new or modified '
                        f'argv/commands are strictly forbidden.'
                    )

    # Collapse nested changes under an allowed top path into crisp atomic path diffs for patch/rollback.
    pinned_changes: list[dict[str, Any]] = []
    seen_roots: set[str] = set()
    for ch in changes:
        root_path = next((ap for ap in sorted(allowed) if ch['path'] == ap or ch['path'].startswith(ap + '.')), ch['path'])
        if root_path in seen_roots:
            continue
        seen_roots.add(root_path)
        pinned_changes.append({
            'path': root_path,
            'before': deepcopy(_get_dotted_path(base_norm, root_path)),
            'after': deepcopy(_get_dotted_path(cand_norm, root_path)),
        })

    return {
        'axis': axis,
        'baseline_spec_sha256': base_sha,
        'candidate_spec_sha256': cand_sha,
        'changed_paths': [c['path'] for c in pinned_changes],
        'changes': pinned_changes,
        'unified_diff': _unified_spec_diff(base_norm, cand_norm),
    }


def build_rollback_bundle(pinned_diff: dict[str, Any]) -> dict[str, Any]:
    """Build a verifiable inverse rollback bundle pinned to exact candidate and baseline SHA-256 digests."""
    return {
        'schema': ROLLBACK_SCHEMA,
        'axis': pinned_diff['axis'],
        'expected_candidate_sha256': pinned_diff['candidate_spec_sha256'],
        'restored_baseline_sha256': pinned_diff['baseline_spec_sha256'],
        'inverse_changes': [
            {'path': ch['path'], 'restore_to': deepcopy(ch['before'])}
            for ch in pinned_diff['changes']
        ],
    }


def apply_pinned_diff(baseline_spec: dict[str, Any], pinned_diff: dict[str, Any]) -> dict[str, Any]:
    """Pure in-memory application of a pinned diff with fail-closed pre/post SHA-256 checks (never writes disk)."""
    base_norm = sp.validate_procedure_spec(baseline_spec)
    actual_base_sha = sp.spec_sha256(base_norm)
    if actual_base_sha != pinned_diff['baseline_spec_sha256']:
        raise ValueError(
            f'SKILL_REPAIR_BASE_SHA_MISMATCH: expected {pinned_diff["baseline_spec_sha256"]}, got {actual_base_sha}.'
        )
    patched = deepcopy(base_norm)
    for ch in pinned_diff['changes']:
        _set_dotted_path(patched, ch['path'], ch['after'])
    audit = audit_single_axis_diff(base_norm, patched, pinned_diff['axis'])
    if audit['candidate_spec_sha256'] != pinned_diff['candidate_spec_sha256']:
        raise ValueError(
            f'SKILL_REPAIR_CANDIDATE_SHA_MISMATCH: expected {pinned_diff["candidate_spec_sha256"]}, '
            f'got {audit["candidate_spec_sha256"]}.'
        )
    return sp.validate_procedure_spec(patched)


def apply_rollback_bundle(candidate_spec: dict[str, Any], rollback_bundle: dict[str, Any]) -> dict[str, Any]:
    """Pure in-memory rollback restoring exact baseline SHA-256 from a candidate spec (never writes disk)."""
    if rollback_bundle.get('schema') != ROLLBACK_SCHEMA:
        raise ValueError(f'SKILL_REPAIR_ROLLBACK_SCHEMA_INVALID: {rollback_bundle.get("schema")!r}.')
    cand_norm = sp.validate_procedure_spec(candidate_spec)
    actual_cand_sha = sp.spec_sha256(cand_norm)
    if actual_cand_sha != rollback_bundle['expected_candidate_sha256']:
        raise ValueError(
            f'SKILL_REPAIR_ROLLBACK_CANDIDATE_MISMATCH: expected {rollback_bundle["expected_candidate_sha256"]}, '
            f'got {actual_cand_sha}.'
        )
    restored = deepcopy(cand_norm)
    for inv in rollback_bundle['inverse_changes']:
        _set_dotted_path(restored, inv['path'], inv['restore_to'])
    restored_norm = sp.validate_procedure_spec(restored)
    actual_restored_sha = sp.spec_sha256(restored_norm)
    if actual_restored_sha != rollback_bundle['restored_baseline_sha256']:
        raise ValueError(
            f'SKILL_REPAIR_ROLLBACK_RESTORE_MISMATCH: expected {rollback_bundle["restored_baseline_sha256"]}, '
            f'got {actual_restored_sha}.'
        )
    return restored_norm


def _case_fingerprint(case: dict[str, Any]) -> str:
    payload = {k: v for k, v in case.items() if k != 'case_id'}
    return _sha256_text(_canonical_json(payload))


def validate_case_splits(
    dev_cases: list[dict[str, Any]],
    holdout_cases: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate strict non-overlapping dev vs blind-holdout splits (both ID and content fingerprint)."""
    if not isinstance(dev_cases, list) or not dev_cases:
        raise ValueError('SKILL_REPAIR_DEV_CASES_EMPTY: at least 1 dev failure case is required.')
    if not isinstance(holdout_cases, list) or len(holdout_cases) < MIN_HOLDOUT_CASES:
        raise ValueError(
            f'SKILL_REPAIR_HOLDOUT_TOO_SMALL: at least {MIN_HOLDOUT_CASES} blind holdout cases are required.'
        )

    dev_ids: set[str] = set()
    dev_fps: set[str] = set()
    norm_dev: list[dict[str, Any]] = []
    for idx, c in enumerate(dev_cases):
        if not isinstance(c, dict) or not isinstance(c.get('case_id'), str) or not c['case_id'].strip():
            raise ValueError(f'SKILL_REPAIR_CASE_INVALID: dev_cases[{idx}] requires non-empty case_id.')
        cid = c['case_id'].strip()
        if cid in dev_ids:
            raise ValueError(f'SKILL_REPAIR_DUPLICATE_CASE_ID: duplicate dev case_id {cid!r}.')
        dev_ids.add(cid)
        dev_fps.add(_case_fingerprint(c))
        norm_dev.append(deepcopy(c))

    hold_ids: set[str] = set()
    hold_fps: set[str] = set()
    norm_hold: list[dict[str, Any]] = []
    for idx, c in enumerate(holdout_cases):
        if not isinstance(c, dict) or not isinstance(c.get('case_id'), str) or not c['case_id'].strip():
            raise ValueError(f'SKILL_REPAIR_CASE_INVALID: holdout_cases[{idx}] requires non-empty case_id.')
        cid = c['case_id'].strip()
        if cid in hold_ids:
            raise ValueError(f'SKILL_REPAIR_DUPLICATE_CASE_ID: duplicate holdout case_id {cid!r}.')
        if cid in dev_ids:
            raise ValueError(f'SKILL_REPAIR_HOLDOUT_LEAKAGE: case_id {cid!r} appears in both dev and holdout.')
        fp = _case_fingerprint(c)
        if fp in dev_fps:
            raise ValueError(
                f'SKILL_REPAIR_HOLDOUT_LEAKAGE: holdout case {cid!r} duplicates dev case content fingerprint.'
            )
        if fp in hold_fps:
            raise ValueError(f'SKILL_REPAIR_DUPLICATE_HOLDOUT_CONTENT: holdout case {cid!r} duplicates another holdout case.')
        hold_ids.add(cid)
        hold_fps.add(fp)
        norm_hold.append(deepcopy(c))

    return norm_dev, norm_hold


def _normalize_case_outcome(raw: dict[str, Any], case_id: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f'Evaluator must return dict for case {case_id!r}.')
    passed = bool(raw.get('passed', False))
    score_val = raw.get('score', 1.0 if passed else 0.0)
    if isinstance(score_val, bool) or not isinstance(score_val, (int, float)):
        raise ValueError(f'Invalid numeric score for case {case_id!r}.')
    score = max(0.0, min(1.0, float(score_val)))
    cost_usd = float(raw.get('cost_usd', 0.0))
    tokens = int(raw.get('tokens', 0))
    latency_s = float(raw.get('latency_s', 0.0))
    if cost_usd < 0.0 or tokens < 0 or latency_s < 0.0:
        raise ValueError(f'Negative resource metric reported for case {case_id!r}.')
    failure_tag = raw.get('failure_tag')
    if failure_tag is not None:
        failure_tag = str(failure_tag).strip() or None
    failure_detail = raw.get('failure_detail')
    if failure_detail is not None:
        failure_detail = str(failure_detail)[:300]
    return {
        'case_id': case_id,
        'passed': passed,
        'score': round(score, 6),
        'cost_usd': round(cost_usd, 6),
        'tokens': tokens,
        'latency_s': round(latency_s, 4),
        'failure_tag': failure_tag,
        'failure_detail': failure_detail,
    }


def _evaluate_spec_on_split(
    spec: dict[str, Any],
    cases: list[dict[str, Any]],
    evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    outcomes: list[dict[str, Any]] = []
    for case in cases:
        raw = evaluator(deepcopy(spec), deepcopy(case))
        outcomes.append(_normalize_case_outcome(raw, case['case_id']))
    n = len(outcomes)
    passed_count = sum(1 for o in outcomes if o['passed'])
    total_cost = sum(o['cost_usd'] for o in outcomes)
    total_tokens = sum(o['tokens'] for o in outcomes)
    total_latency = sum(o['latency_s'] for o in outcomes)
    mean_score = sum(o['score'] for o in outcomes) / n if n else 0.0
    failure_tags = sorted({o['failure_tag'] for o in outcomes if not o['passed'] and o['failure_tag']})
    return {
        'cases_total': n,
        'passed_count': passed_count,
        'pass_rate': round(passed_count / n, 6) if n else 0.0,
        'mean_score': round(mean_score, 6),
        'total_cost_usd': round(total_cost, 6),
        'mean_cost_usd': round(total_cost / n, 6) if n else 0.0,
        'total_tokens': total_tokens,
        'mean_tokens': round(total_tokens / n, 2) if n else 0.0,
        'mean_latency_s': round(total_latency / n, 4) if n else 0.0,
        'failure_tags': failure_tags,
        'outcomes': outcomes,
    }


def _rank_key(metrics: dict[str, Any]) -> tuple[float, float, float, float]:
    """Higher is better: pass_rate, mean_score, -mean_cost_usd, -mean_tokens."""
    return (
        float(metrics['pass_rate']),
        float(metrics['mean_score']),
        -float(metrics['mean_cost_usd']),
        -float(metrics['mean_tokens']),
    )


# ---------------------------------------------------------------------------
# Built-in deterministic single-axis mutation libraries (Targeted vs Random)
# ---------------------------------------------------------------------------

_PROMPT_FAILURE_REPAIRS: dict[str, tuple[str, str]] = {
    'missing_json_schema': (
        'json_schema_guard',
        'Return a single strict JSON object matching the declared payload_field without markdown prose.',
    ),
    'ungrounded_claim': (
        'evidence_grounding_guard',
        'Cite exact observed file offsets, symbol names, or SHA-256 digests for every claim; abstain if unobserved.',
    ),
    'missing_empty_check': (
        'empty_input_guard',
        'Verify observed output is non-empty before finalizing; emit explicit abstention if no match exists.',
    ),
    'excessive_ops': (
        'minimal_batch_guard',
        'Emit only the minimal deterministic operations needed to satisfy the failure criterion.',
    ),
    'stale_retry_loop': (
        'prior_findings_guard',
        'Inspect prior_findings and do not repeat an already-failed query or identical payload.',
    ),
}

_PROMPT_RANDOM_MUTATIONS: tuple[tuple[str, str], ...] = (
    ('rand_concise', 'Keep planning steps concise and deterministic.'),
    ('rand_stepwise', 'Proceed stepwise from observed facts before emitting the payload.'),
    ('rand_verify_names', 'Double-check parameter names and observed keys before output.'),
    ('rand_json_only', 'Return a single strict JSON object matching the declared payload_field without markdown prose.'),
    ('rand_no_speculation', 'Avoid speculative guesses when observed evidence is ambiguous.'),
    ('rand_order_stable', 'Order output entries deterministically for reproducible diffs.'),
    ('rand_limit_scope', 'Restrict payload entries strictly to the requested target scope.'),
    ('rand_prior_check', 'Check prior observations before issuing another query.'),
)


def default_targeted_proposer(
    parent_spec: dict[str, Any],
    axis: str,
    dev_eval: dict[str, Any],
    *,
    round_idx: int,
    max_candidates: int,
    baseline_spec: dict[str, Any],
) -> list[dict[str, Any]]:
    """Deterministic SkillOpt/Gear-style failure-driven single-axis proposer (0 LLM calls).

    Reads ONLY dev failure tags from `dev_eval` (zero holdout visibility) and proposes up to
    `max_candidates` targeted single-axis mutations. Round 2 refines the surviving Round 1 winner
    using its remaining dev failures.
    """
    proposals: list[dict[str, Any]] = []
    tags = list(dev_eval.get('failure_tags') or [])

    if axis == 'prompt':
        base_text = parent_spec['steps']['plan']['instructions'].strip()
        # Generate individual targeted guards for observed failure tags, plus a combined repair.
        matched_clauses: list[tuple[str, str]] = []
        for tag in tags:
            if tag in _PROMPT_FAILURE_REPAIRS:
                label, clause = _PROMPT_FAILURE_REPAIRS[tag]
                if clause not in base_text:
                    matched_clauses.append((label, clause))
        for label, clause in matched_clauses[: max(1, max_candidates - 1)]:
            cand = deepcopy(parent_spec)
            cand['steps']['plan']['instructions'] = f'{base_text}\n- {clause}'
            proposals.append({'label': f'r{round_idx}_fix_{label}', 'spec': cand, 'rationale': f'Address dev tag {label}'})
        if len(matched_clauses) >= 2 and len(proposals) < max_candidates:
            cand = deepcopy(parent_spec)
            joined = '\n'.join(f'- {cl}' for _, cl in matched_clauses[:3])
            cand['steps']['plan']['instructions'] = f'{base_text}\n{joined}'
            proposals.append({
                'label': f'r{round_idx}_fix_combined',
                'spec': cand,
                'rationale': f'Combine dev failure guards: {[lbl for lbl, _ in matched_clauses[:3]]}',
            })
        # Fallback targeted guard if custom unknown failure tag appeared.
        if not proposals and tags:
            cand = deepcopy(parent_spec)
            guard = f'Explicitly prevent recurring failure mode(s): {", ".join(tags[:4])}.'
            if guard not in base_text:
                cand['steps']['plan']['instructions'] = f'{base_text}\n- {guard}'
                proposals.append({'label': f'r{round_idx}_fix_custom_tags', 'spec': cand, 'rationale': f'Target {tags[:4]}'})

    elif axis == 'parameter':
        budgets = parent_spec['budgets']
        plan = parent_spec['steps']['plan']
        hard_rev = budgets['hard_max_revisions']
        cur_rev = budgets['default_max_revisions']
        cur_to = float(budgets['cmd_timeout_s'])
        cur_pbytes = int(plan['max_payload_bytes'])
        cur_pitems = int(plan['max_payload_items'])

        if any(t in tags for t in ('timeout', 'cmd_timeout', 'slow_cli')) and cur_to < sp.HARD_MAX_CMD_TIMEOUT_S:
            for mult in (1.5, 2.0):
                nxt_to = min(sp.HARD_MAX_CMD_TIMEOUT_S, round(cur_to * mult, 1))
                if nxt_to > cur_to:
                    cand = deepcopy(parent_spec)
                    cand['budgets']['cmd_timeout_s'] = nxt_to
                    proposals.append({'label': f'r{round_idx}_timeout_{int(nxt_to)}s', 'spec': cand, 'rationale': 'Address timeout failures'})
        if any(t in tags for t in ('insufficient_revisions', 'revision_exhausted', 'needs_refine')) and cur_rev < hard_rev:
            for step in (1, 2):
                nxt_rev = min(hard_rev, cur_rev + step)
                if nxt_rev > cur_rev:
                    cand = deepcopy(parent_spec)
                    cand['budgets']['default_max_revisions'] = nxt_rev
                    proposals.append({'label': f'r{round_idx}_revisions_{nxt_rev}', 'spec': cand, 'rationale': 'Address revision exhaustion'})
        if any(t in tags for t in ('payload_truncated', 'payload_too_large')) and cur_pbytes < sp.MAX_PAYLOAD_JSON_BYTES:
            nxt_bytes = min(sp.MAX_PAYLOAD_JSON_BYTES, max(cur_pbytes * 2, cur_pbytes + 4096))
            cand = deepcopy(parent_spec)
            cand['steps']['plan']['max_payload_bytes'] = nxt_bytes
            proposals.append({'label': f'r{round_idx}_payload_bytes_{nxt_bytes}', 'spec': cand, 'rationale': 'Address payload byte cap'})
        if any(t in tags for t in ('too_many_items', 'item_cap_hit')) and cur_pitems < sp.MAX_PAYLOAD_ITEMS:
            nxt_items = min(sp.MAX_PAYLOAD_ITEMS, max(cur_pitems * 2, cur_pitems + 8))
            cand = deepcopy(parent_spec)
            cand['steps']['plan']['max_payload_items'] = nxt_items
            proposals.append({'label': f'r{round_idx}_payload_items_{nxt_items}', 'spec': cand, 'rationale': 'Address payload item cap'})
        # Also offer a combined parameter adjustment if multiple parameter failure tags exist in dev.
        if len(proposals) >= 2 and len(proposals) < max_candidates:
            cand = deepcopy(parent_spec)
            changed = False
            if any(t in tags for t in ('timeout', 'cmd_timeout', 'slow_cli')) and cur_to < sp.HARD_MAX_CMD_TIMEOUT_S:
                cand['budgets']['cmd_timeout_s'] = min(sp.HARD_MAX_CMD_TIMEOUT_S, round(cur_to * 2.0, 1))
                changed = True
            if any(t in tags for t in ('insufficient_revisions', 'revision_exhausted', 'needs_refine')) and cur_rev < hard_rev:
                cand['budgets']['default_max_revisions'] = min(hard_rev, cur_rev + 1)
                changed = True
            if any(t in tags for t in ('payload_truncated', 'payload_too_large')) and cur_pbytes < sp.MAX_PAYLOAD_JSON_BYTES:
                cand['steps']['plan']['max_payload_bytes'] = min(sp.MAX_PAYLOAD_JSON_BYTES, cur_pbytes * 2)
                changed = True
            if any(t in tags for t in ('too_many_items', 'item_cap_hit')) and cur_pitems < sp.MAX_PAYLOAD_ITEMS:
                cand['steps']['plan']['max_payload_items'] = min(sp.MAX_PAYLOAD_ITEMS, cur_pitems * 2)
                changed = True
            if changed:
                proposals.append({'label': f'r{round_idx}_param_combined', 'spec': cand, 'rationale': 'Combine parameter repairs'})

    elif axis == 'recipe':
        obs = parent_spec['steps']['observe']
        plan = parent_spec['steps']['plan']
        cur_opt = list(obs.get('optional_args') or [])
        cur_fu = list(obs.get('followup_commands') or [])
        if any(t in tags for t in ('needs_crop_zoom', 'visual_detail_missed')) and not plan.get('supports_crops'):
            cand = deepcopy(parent_spec)
            cand['steps']['plan']['supports_crops'] = True
            proposals.append({'label': f'r{round_idx}_enable_crops', 'spec': cand, 'rationale': 'Enable read-only crop inspection'})
        if any(t in tags for t in ('noisy_optional_arg', 'redundant_observe_arg')) and cur_opt:
            cand = deepcopy(parent_spec)
            cand['steps']['observe']['optional_args'] = []
            proposals.append({'label': f'r{round_idx}_prune_optional_args', 'spec': cand, 'rationale': 'Prune noisy pre-approved optional_args'})
        if any(t in tags for t in ('followup_order_wrong', 'slow_followup_first')) and len(cur_fu) >= 2:
            cand = deepcopy(parent_spec)
            cand['steps']['observe']['followup_commands'] = list(reversed(cur_fu))
            proposals.append({'label': f'r{round_idx}_reverse_followups', 'spec': cand, 'rationale': 'Reorder pre-approved observe followups'})
        if any(t in tags for t in ('noisy_followup', 'excess_followup_cost')) and cur_fu:
            for idx in range(len(cur_fu)):
                if len(proposals) >= max_candidates:
                    break
                cand = deepcopy(parent_spec)
                pruned = [item for i, item in enumerate(cur_fu) if i != idx]
                if pruned:
                    cand['steps']['observe']['followup_commands'] = pruned
                else:
                    cand['steps']['observe'].pop('followup_commands', None)
                proposals.append({
                    'label': f'r{round_idx}_drop_followup_{cur_fu[idx]["name"]}',
                    'spec': cand,
                    'rationale': f'Prune pre-approved followup {cur_fu[idx]["name"]}',
                })

    return proposals[:max_candidates]


def default_random_proposer(
    baseline_spec: dict[str, Any],
    axis: str,
    *,
    budget: int,
    seed: int,
) -> list[dict[str, Any]]:
    """Seeded untargeted simple random search competitor over the exact same single axis (never reads failure traces)."""
    rng = random.Random(seed)
    proposals: list[dict[str, Any]] = []

    if axis == 'prompt':
        base_text = baseline_spec['steps']['plan']['instructions'].strip()
        pool = list(_PROMPT_RANDOM_MUTATIONS)
        rng.shuffle(pool)
        for label, clause in pool[:budget]:
            if clause in base_text:
                continue
            cand = deepcopy(baseline_spec)
            cand['steps']['plan']['instructions'] = f'{base_text}\n- {clause}'
            proposals.append({'label': f'random_{label}', 'spec': cand, 'rationale': 'Untargeted random prompt perturbation'})

    elif axis == 'parameter':
        budgets = baseline_spec['budgets']
        plan = baseline_spec['steps']['plan']
        hard_rev = budgets['hard_max_revisions']
        cur_rev = budgets['default_max_revisions']
        cur_to = float(budgets['cmd_timeout_s'])
        cur_pbytes = int(plan['max_payload_bytes'])
        cur_pitems = int(plan['max_payload_items'])

        grid: list[tuple[str, Callable[[dict[str, Any]], None]]] = []
        for rv in range(1, hard_rev + 1):
            if rv != cur_rev:
                grid.append((f'rev_{rv}', lambda s, v=rv: s['budgets'].__setitem__('default_max_revisions', v)))
        for to_v in (10.0, 20.0, 30.0, 60.0, 90.0, 120.0):
            if abs(to_v - cur_to) >= 1.0 and to_v <= sp.HARD_MAX_CMD_TIMEOUT_S:
                grid.append((f'to_{int(to_v)}', lambda s, v=to_v: s['budgets'].__setitem__('cmd_timeout_s', v)))
        for pb in (2048, 8192, 16384, 32768, 65536):
            if pb != cur_pbytes and pb <= sp.MAX_PAYLOAD_JSON_BYTES:
                grid.append((f'pbytes_{pb}', lambda s, v=pb: s['steps']['plan'].__setitem__('max_payload_bytes', v)))
        for pi in (4, 8, 16, 32, 64):
            if pi != cur_pitems and pi <= sp.MAX_PAYLOAD_ITEMS:
                grid.append((f'pitems_{pi}', lambda s, v=pi: s['steps']['plan'].__setitem__('max_payload_items', v)))
        rng.shuffle(grid)
        for label, mut in grid[:budget]:
            cand = deepcopy(baseline_spec)
            mut(cand)
            proposals.append({'label': f'random_{label}', 'spec': cand, 'rationale': 'Untargeted random parameter sample'})

    elif axis == 'recipe':
        obs = baseline_spec['steps']['observe']
        plan = baseline_spec['steps']['plan']
        cur_opt = list(obs.get('optional_args') or [])
        cur_fu = list(obs.get('followup_commands') or [])
        pool_r: list[tuple[str, dict[str, Any]]] = []
        cand_crop = deepcopy(baseline_spec)
        cand_crop['steps']['plan']['supports_crops'] = not bool(plan.get('supports_crops', False))
        pool_r.append(('toggle_crops', cand_crop))
        if cur_opt:
            c_no_opt = deepcopy(baseline_spec)
            c_no_opt['steps']['observe']['optional_args'] = []
            pool_r.append(('prune_optional_args', c_no_opt))
        if len(cur_fu) >= 2:
            c_rev = deepcopy(baseline_spec)
            c_rev['steps']['observe']['followup_commands'] = list(reversed(cur_fu))
            pool_r.append(('reverse_followups', c_rev))
        for idx, entry in enumerate(cur_fu):
            c_drop = deepcopy(baseline_spec)
            rem = [item for i, item in enumerate(cur_fu) if i != idx]
            if rem:
                c_drop['steps']['observe']['followup_commands'] = rem
            else:
                c_drop['steps']['observe'].pop('followup_commands', None)
            pool_r.append((f'drop_{entry["name"]}', c_drop))
        rng.shuffle(pool_r)
        for label, cand in pool_r[:budget]:
            proposals.append({'label': f'random_{label}', 'spec': cand, 'rationale': 'Untargeted random recipe perturbation'})

    return proposals[:budget]


def run_repair_campaign(
    baseline_spec: dict[str, Any],
    *,
    axis: str,
    dev_cases: list[dict[str, Any]],
    holdout_cases: list[dict[str, Any]],
    evaluator: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    targeted_proposer: Callable[..., list[dict[str, Any]]] | None = None,
    random_proposer: Callable[..., list[dict[str, Any]]] | None = None,
    max_rounds: int = MAX_ROUNDS,
    max_candidates_per_round: int = MAX_CANDIDATES_PER_ROUND,
    random_budget: int | None = None,
    seed: int = 1337,
    failure_rework_cost_usd: float = 0.0,
    expected_production_runs: int = 50,
    min_holdout_pass_gain: float = 0.05,
) -> dict[str, Any]:
    """Execute a strictly bounded offline SKL-09 procedural repair campaign and emit an Evolution Control candidate.

    NEVER auto-adopts any candidate (`auto_adopted=False`, `authority_granted=False`).
    """
    if axis not in ALLOWED_AXES:
        raise ValueError(f'SKILL_REPAIR_AXIS_INVALID: axis must be one of {sorted(ALLOWED_AXES)}.')
    if type(max_rounds) is not int or not (1 <= max_rounds <= MAX_ROUNDS):
        raise ValueError(f'SKILL_REPAIR_BOUNDS_INVALID: max_rounds must be int in 1..{MAX_ROUNDS}.')
    if type(max_candidates_per_round) is not int or not (1 <= max_candidates_per_round <= MAX_CANDIDATES_PER_ROUND):
        raise ValueError(
            f'SKILL_REPAIR_BOUNDS_INVALID: max_candidates_per_round must be int in 1..{MAX_CANDIDATES_PER_ROUND}.'
        )
    max_targeted_total = max_rounds * max_candidates_per_round
    rb = max_targeted_total if random_budget is None else random_budget
    if type(rb) is not int or rb != max_targeted_total:
        raise ValueError(
            f'SKILL_REPAIR_BOUNDS_INVALID: random_budget must equal max_rounds * max_candidates_per_round '
            f'({max_targeted_total}) for an apples-to-apples random search baseline.'
        )
    if isinstance(failure_rework_cost_usd, bool) or not isinstance(failure_rework_cost_usd, (int, float)) or float(failure_rework_cost_usd) < 0.0:
        raise ValueError('SKILL_REPAIR_COST_INVALID: failure_rework_cost_usd must be >= 0.')
    if type(expected_production_runs) is not int or expected_production_runs < 1:
        raise ValueError('SKILL_REPAIR_HORIZON_INVALID: expected_production_runs must be int >= 1.')

    base_norm = sp.validate_procedure_spec(baseline_spec)
    sp.compile_procedure(base_norm)
    base_sha = sp.spec_sha256(base_norm)

    norm_dev, norm_holdout = validate_case_splits(dev_cases, holdout_cases)
    t_prop = targeted_proposer or default_targeted_proposer
    r_prop = random_proposer or default_random_proposer

    # 1. Baseline dev evaluation (charged to search cost accounting).
    base_dev_eval = _evaluate_spec_on_split(base_norm, norm_dev, evaluator)

    targeted_ledger: list[dict[str, Any]] = []
    rejected_proposals: list[dict[str, Any]] = []
    seen_targeted_shas: set[str] = {base_sha}

    current_parent_spec = deepcopy(base_norm)
    current_parent_eval = base_dev_eval
    best_targeted_spec: dict[str, Any] = deepcopy(base_norm)
    best_targeted_eval: dict[str, Any] = base_dev_eval
    best_targeted_diff: dict[str, Any] | None = None
    best_targeted_label: str = 'baseline'

    # 2. Targeted SkillOpt/Gear search: strictly <= max_rounds (<=2) x <= max_candidates_per_round (<=4).
    # Proposers receive ONLY dev_eval / parent_spec — ZERO holdout visibility.
    rounds_summary: list[dict[str, Any]] = []
    if base_dev_eval['passed_count'] < base_dev_eval['cases_total']:
        for r_idx in range(1, max_rounds + 1):
            raw_props = t_prop(
                deepcopy(current_parent_spec),
                axis,
                deepcopy(current_parent_eval),
                round_idx=r_idx,
                max_candidates=max_candidates_per_round,
                baseline_spec=deepcopy(base_norm),
            )
            if not isinstance(raw_props, list):
                raise ValueError('Targeted proposer must return a list of candidate dicts.')
            # Hard cap enforced even if custom proposer returns more than max_candidates_per_round.
            capped_props = raw_props[:max_candidates_per_round]
            round_best_spec = current_parent_spec
            round_best_eval = current_parent_eval
            round_evaluated = 0

            for c_idx, prop in enumerate(capped_props, 1):
                if len(targeted_ledger) >= max_targeted_total:
                    break
                if not isinstance(prop, dict) or not isinstance(prop.get('spec'), dict):
                    rejected_proposals.append({
                        'arm': 'targeted', 'round': r_idx, 'index': c_idx,
                        'label': str(prop.get('label', f'r{r_idx}_c{c_idx}')) if isinstance(prop, dict) else f'r{r_idx}_c{c_idx}',
                        'reason': 'invalid_proposal_shape',
                    })
                    continue
                label = str(prop.get('label') or f'r{r_idx}_c{c_idx}')[:80]
                rationale = str(prop.get('rationale') or '')[:240]
                try:
                    diff_audit = audit_single_axis_diff(base_norm, prop['spec'], axis)
                except ValueError as exc:
                    rejected_proposals.append({
                        'arm': 'targeted', 'round': r_idx, 'index': c_idx,
                        'label': label, 'reason': str(exc),
                    })
                    continue
                cand_sha = diff_audit['candidate_spec_sha256']
                if cand_sha in seen_targeted_shas:
                    rejected_proposals.append({
                        'arm': 'targeted', 'round': r_idx, 'index': c_idx,
                        'label': label, 'reason': 'duplicate_candidate_sha256',
                    })
                    continue
                seen_targeted_shas.add(cand_sha)
                cand_norm = sp.validate_procedure_spec(prop['spec'])
                dev_res = _evaluate_spec_on_split(cand_norm, norm_dev, evaluator)
                round_evaluated += 1
                entry = {
                    'arm': 'targeted',
                    'round': r_idx,
                    'label': label,
                    'rationale': rationale,
                    'candidate_spec_sha256': cand_sha,
                    'changed_paths': diff_audit['changed_paths'],
                    'dev_pass_rate': dev_res['pass_rate'],
                    'dev_mean_score': dev_res['mean_score'],
                    'dev_cost_usd': dev_res['total_cost_usd'],
                    'dev_tokens': dev_res['total_tokens'],
                    'dev_failure_tags': dev_res['failure_tags'],
                    'selected_as_winner': False,
                }
                targeted_ledger.append(entry)
                if _rank_key(dev_res) > _rank_key(round_best_eval):
                    round_best_spec = cand_norm
                    round_best_eval = dev_res
                if _rank_key(dev_res) > _rank_key(best_targeted_eval):
                    best_targeted_spec = cand_norm
                    best_targeted_eval = dev_res
                    best_targeted_diff = diff_audit
                    best_targeted_label = label

            rounds_summary.append({
                'round': r_idx,
                'proposed_count': len(capped_props),
                'evaluated_count': round_evaluated,
                'round_best_dev_pass_rate': round_best_eval['pass_rate'],
                'round_best_dev_mean_score': round_best_eval['mean_score'],
            })
            current_parent_spec = round_best_spec
            current_parent_eval = round_best_eval
            if current_parent_eval['passed_count'] == current_parent_eval['cases_total']:
                break

    for entry in targeted_ledger:
        if best_targeted_diff and entry['candidate_spec_sha256'] == best_targeted_diff['candidate_spec_sha256']:
            entry['selected_as_winner'] = True

    # 3. Simple untargeted random search baseline over the exact same axis & budget (dev only!).
    random_ledger: list[dict[str, Any]] = []
    seen_random_shas: set[str] = {base_sha}
    best_random_spec: dict[str, Any] = deepcopy(base_norm)
    best_random_eval: dict[str, Any] = base_dev_eval
    best_random_diff: dict[str, Any] | None = None
    best_random_label: str = 'baseline'

    if base_dev_eval['passed_count'] < base_dev_eval['cases_total']:
        raw_rand = r_prop(deepcopy(base_norm), axis, budget=rb, seed=seed)
        if not isinstance(raw_rand, list):
            raise ValueError('Random proposer must return a list of candidate dicts.')
        for idx, prop in enumerate(raw_rand[:rb], 1):
            if not isinstance(prop, dict) or not isinstance(prop.get('spec'), dict):
                continue
            label = str(prop.get('label') or f'random_{idx}')[:80]
            try:
                diff_audit = audit_single_axis_diff(base_norm, prop['spec'], axis)
            except ValueError as exc:
                rejected_proposals.append({
                    'arm': 'random', 'round': 0, 'index': idx, 'label': label, 'reason': str(exc),
                })
                continue
            cand_sha = diff_audit['candidate_spec_sha256']
            if cand_sha in seen_random_shas:
                continue
            seen_random_shas.add(cand_sha)
            cand_norm = sp.validate_procedure_spec(prop['spec'])
            dev_res = _evaluate_spec_on_split(cand_norm, norm_dev, evaluator)
            random_ledger.append({
                'arm': 'random',
                'label': label,
                'candidate_spec_sha256': cand_sha,
                'changed_paths': diff_audit['changed_paths'],
                'dev_pass_rate': dev_res['pass_rate'],
                'dev_mean_score': dev_res['mean_score'],
                'dev_cost_usd': dev_res['total_cost_usd'],
                'dev_tokens': dev_res['total_tokens'],
                'selected_as_winner': False,
            })
            if _rank_key(dev_res) > _rank_key(best_random_eval):
                best_random_spec = cand_norm
                best_random_eval = dev_res
                best_random_diff = diff_audit
                best_random_label = label

    for entry in random_ledger:
        if best_random_diff and entry['candidate_spec_sha256'] == best_random_diff['candidate_spec_sha256']:
            entry['selected_as_winner'] = True

    # 4. Blind Holdout Evaluation (frozen finalists ONLY; cache identical spec SHA-256 to avoid duplicate evals).
    holdout_cache: dict[str, dict[str, Any]] = {}
    holdout_eval_cost_usd = 0.0
    holdout_eval_tokens = 0

    def _eval_holdout_once(spec_obj: dict[str, Any], spec_digest: str) -> dict[str, Any]:
        nonlocal holdout_eval_cost_usd, holdout_eval_tokens
        if spec_digest not in holdout_cache:
            res = _evaluate_spec_on_split(spec_obj, norm_holdout, evaluator)
            holdout_cache[spec_digest] = res
            holdout_eval_cost_usd += res['total_cost_usd']
            holdout_eval_tokens += res['total_tokens']
        return holdout_cache[spec_digest]

    base_hold = _eval_holdout_once(base_norm, base_sha)
    targeted_sha = best_targeted_diff['candidate_spec_sha256'] if best_targeted_diff else base_sha
    random_sha = best_random_diff['candidate_spec_sha256'] if best_random_diff else base_sha
    targeted_hold = _eval_holdout_once(best_targeted_spec, targeted_sha)
    random_hold = _eval_holdout_once(best_random_spec, random_sha)

    # 5. Full Break-Even Cost Accounting (explicitly charging ALL discarded proposals!).
    targeted_dev_cost = base_dev_eval['total_cost_usd'] + sum(e['dev_cost_usd'] for e in targeted_ledger)
    targeted_dev_tokens = base_dev_eval['total_tokens'] + sum(e['dev_tokens'] for e in targeted_ledger)
    discarded_entries = [e for e in targeted_ledger if not e['selected_as_winner']]
    discarded_cost_usd = sum(e['dev_cost_usd'] for e in discarded_entries)
    discarded_tokens = sum(e['dev_tokens'] for e in discarded_entries)
    random_dev_cost = sum(e['dev_cost_usd'] for e in random_ledger)
    random_dev_tokens = sum(e['dev_tokens'] for e in random_ledger)
    total_campaign_cost_usd = round(targeted_dev_cost + random_dev_cost + holdout_eval_cost_usd, 6)
    total_campaign_tokens = targeted_dev_tokens + random_dev_tokens + holdout_eval_tokens

    holdout_pass_gain = round(targeted_hold['pass_rate'] - base_hold['pass_rate'], 6)
    holdout_score_gain = round(targeted_hold['mean_score'] - base_hold['mean_score'], 6)
    per_run_direct_savings_usd = round(base_hold['mean_cost_usd'] - targeted_hold['mean_cost_usd'], 6)
    per_run_rework_savings_usd = round(holdout_pass_gain * float(failure_rework_cost_usd), 6)
    per_run_expected_savings_usd = round(per_run_direct_savings_usd + per_run_rework_savings_usd, 6)
    per_run_token_savings = round(base_hold['mean_tokens'] - targeted_hold['mean_tokens'], 2)

    if total_campaign_cost_usd > 0.0:
        break_even_basis = 'usd_with_discarded_proposals'
        if per_run_expected_savings_usd > 0.0:
            break_even_targeted = math.ceil(targeted_dev_cost / per_run_expected_savings_usd)
            break_even_full = math.ceil(total_campaign_cost_usd / per_run_expected_savings_usd)
            amortizes = break_even_full <= expected_production_runs
        else:
            break_even_targeted = None
            break_even_full = None
            amortizes = False
    elif total_campaign_tokens > 0:
        break_even_basis = 'tokens_only_zero_usd'
        if per_run_token_savings > 0.0:
            break_even_targeted = math.ceil(targeted_dev_tokens / per_run_token_savings)
            break_even_full = math.ceil(total_campaign_tokens / per_run_token_savings)
            amortizes = break_even_full <= expected_production_runs
        else:
            break_even_targeted = None
            break_even_full = None
            amortizes = False
    else:
        break_even_basis = 'zero_cost_deterministic'
        break_even_targeted = 0 if holdout_pass_gain > 0 else None
        break_even_full = 0 if holdout_pass_gain > 0 else None
        amortizes = holdout_pass_gain > 0

    # 6. External Evolution Control Decision (compare targeted vs BOTH fixed baseline AND random search!).
    beats_baseline_holdout = (
        best_targeted_diff is not None
        and _rank_key(targeted_hold) > _rank_key(base_hold)
        and (holdout_pass_gain >= min_holdout_pass_gain or (holdout_pass_gain >= 0.0 and holdout_score_gain >= min_holdout_pass_gain))
    )
    beats_random_holdout = _rank_key(targeted_hold) > _rank_key(random_hold)
    ties_random_holdout = _rank_key(targeted_hold) == _rank_key(random_hold)

    reasons: list[str] = []
    if base_dev_eval['passed_count'] == base_dev_eval['cases_total']:
        decision = 'INCONCLUSIVE'
        reasons.append('Baseline already passed 100% of dev cases; procedural repair campaign was unwarranted.')
    elif best_targeted_diff is None:
        decision = 'KEEP_BASELINE'
        reasons.append('No targeted single-axis candidate improved over fixed baseline on dev split.')
    elif not beats_baseline_holdout:
        decision = 'KEEP_BASELINE'
        reasons.append(
            f'Targeted candidate failed to beat fixed baseline by >= {min_holdout_pass_gain:.2f} on blind holdout '
            f'(pass_gain={holdout_pass_gain:+.3f}, score_gain={holdout_score_gain:+.3f}).'
        )
    elif not random_ledger:
        decision = 'INCONCLUSIVE'
        reasons.append(
            'Random search competitor evaluated 0 valid candidates; cannot verify targeted search beats '
            'simple random search under the paired budget.'
        )
    elif not beats_random_holdout:
        decision = 'KEEP_BASELINE'
        if ties_random_holdout:
            reasons.append(
                'Targeted SkillOpt/Gear candidate merely tied simple untargeted random search on blind holdout; '
                'targeted optimization complexity is not justified.'
            )
        else:
            reasons.append(
                f'Simple random search outperformed targeted candidate on blind holdout '
                f'(random={random_hold["pass_rate"]:.3f} vs targeted={targeted_hold["pass_rate"]:.3f}).'
            )
    elif not amortizes:
        decision = 'KEEP_BASELINE'
        reasons.append(
            f'Holdout gain does not amortize full campaign cost (including discarded proposals) within '
            f'expected_production_runs={expected_production_runs} '
            f'(break_even_full={break_even_full}, per_run_expected_savings_usd={per_run_expected_savings_usd:.6f}).'
        )
    else:
        decision = 'PROPOSE_CANDIDATE'
        reasons.append(
            f'Targeted {axis} repair beat both fixed baseline ({base_hold["pass_rate"]:.2f} -> {targeted_hold["pass_rate"]:.2f}) '
            f'and simple random search ({random_hold["pass_rate"]:.2f}) on blind holdout and amortizes in '
            f'{break_even_full} run(s) (<= {expected_production_runs}).'
        )

    rollback_bundle = build_rollback_bundle(best_targeted_diff) if best_targeted_diff else None

    return {
        'schema': CANDIDATE_SCHEMA,
        'campaign_schema': CAMPAIGN_SCHEMA,
        'generated_at': _now_iso(),
        'procedure_id': base_norm['procedure_id'],
        'axis': axis,
        # Non-negotiable Evolution Control & safety invariants:
        'auto_adopted': False,
        'authority_granted': False,
        'effects_authorized': False,
        'decision': decision,
        'evolution_control_status': (
            'PENDING_EXTERNAL_APPROVAL' if decision == 'PROPOSE_CANDIDATE' else 'NO_ADOPTION_RECOMMENDED'
        ),
        'decision_reasons': reasons,
        'unresolved_historical_references': list(UNRESOLVED_HISTORICAL_REFERENCES),
        'per_reference_policy': PER_REFERENCE_POLICY,
        'bounds': {
            'max_rounds': max_rounds,
            'max_candidates_per_round': max_candidates_per_round,
            'max_total_targeted_candidates': max_targeted_total,
            'random_budget': rb,
            'seed': seed,
            'dev_cases_count': len(norm_dev),
            'holdout_cases_count': len(norm_holdout),
            'holdout_leakage_checked': True,
        },
        'baseline_spec_sha256': base_sha,
        'candidate_spec_sha256': targeted_sha if best_targeted_diff else None,
        'targeted_winner_label': best_targeted_label,
        'random_winner_label': best_random_label,
        'dev_summary': {
            'baseline': {k: v for k, v in base_dev_eval.items() if k != 'outcomes'},
            'targeted_winner': {k: v for k, v in best_targeted_eval.items() if k != 'outcomes'},
            'random_winner': {k: v for k, v in best_random_eval.items() if k != 'outcomes'},
            'rounds': rounds_summary,
        },
        'blind_holdout_comparison': {
            'baseline': {k: v for k, v in base_hold.items() if k != 'outcomes'},
            'targeted_winner': {k: v for k, v in targeted_hold.items() if k != 'outcomes'},
            'random_winner': {k: v for k, v in random_hold.items() if k != 'outcomes'},
            'targeted_vs_baseline': {
                'pass_rate_gain': holdout_pass_gain,
                'mean_score_gain': holdout_score_gain,
                'beats_baseline': beats_baseline_holdout,
            },
            'targeted_vs_random': {
                'pass_rate_delta': round(targeted_hold['pass_rate'] - random_hold['pass_rate'], 6),
                'mean_score_delta': round(targeted_hold['mean_score'] - random_hold['mean_score'], 6),
                'beats_random': beats_random_holdout,
                'ties_random': ties_random_holdout,
            },
        },
        'cost_accounting': {
            'includes_discarded_proposals': True,
            'targeted_candidates_evaluated': len(targeted_ledger),
            'targeted_discarded_candidates': len(discarded_entries),
            'rejected_proposals_count': len(rejected_proposals),
            'random_candidates_evaluated': len(random_ledger),
            'targeted_search_cost_usd': round(targeted_dev_cost, 6),
            'targeted_discarded_cost_usd': round(discarded_cost_usd, 6),
            'random_search_cost_usd': round(random_dev_cost, 6),
            'holdout_eval_cost_usd': round(holdout_eval_cost_usd, 6),
            'total_campaign_cost_usd': total_campaign_cost_usd,
            'targeted_search_tokens': targeted_dev_tokens,
            'targeted_discarded_tokens': discarded_tokens,
            'random_search_tokens': random_dev_tokens,
            'holdout_eval_tokens': holdout_eval_tokens,
            'total_campaign_tokens': total_campaign_tokens,
            'failure_rework_cost_usd': round(float(failure_rework_cost_usd), 6),
            'per_run_direct_cost_savings_usd': per_run_direct_savings_usd,
            'per_run_rework_savings_usd': per_run_rework_savings_usd,
            'per_run_expected_savings_usd': per_run_expected_savings_usd,
            'per_run_token_savings': per_run_token_savings,
            'break_even_basis': break_even_basis,
            'break_even_runs_targeted_only': break_even_targeted,
            'break_even_runs_full_campaign': break_even_full,
            'expected_production_runs': expected_production_runs,
            'amortizes_within_horizon': amortizes,
        },
        'pinned_diff': best_targeted_diff,
        'rollback_bundle': rollback_bundle,
        'targeted_ledger': targeted_ledger,
        'random_ledger': random_ledger,
        'rejected_proposals': rejected_proposals,
    }


# ---------------------------------------------------------------------------
# Offline reproducible demo campaign (dogfooding SKL-09 on a real spec schema)
# ---------------------------------------------------------------------------

def build_demo_spec() -> dict[str, Any]:
    """Return a valid `tare.tools/skill-procedure-spec/1` read-only investigation spec for offline SKL-09 dogfood."""
    return sp.validate_procedure_spec({
        'schema': sp.SPEC_SCHEMA,
        'mode': 'read_only_investigation',
        'procedure_id': 'demo.binary-triage/v1',
        'title': 'Offline binary triage demo procedure',
        'description': 'Bounded read-only procedural triage used for offline SKL-09 repair evaluation.',
        'runner': {
            'runtime': 'python_module',
            'module': 'tare_recon',
            'runtime_source_dirs': ['tare_recon'],
            'runtime_source_exts': ['.py'],
        },
        'target': {'allowed_extensions': ['.exe', '.dll', '.elf', '.bin']},
        'parameters': {
            'detail_level': {'required': False, 'flag_safe': True, 'description': 'Optional detail level for observe'},
        },
        'steps': {
            'observe': {
                'argv': ['inspect', '{target_file}', '--json'],
                'optional_args': [
                    {'when_param': 'detail_level', 'argv': ['--detail', '{param:detail_level}']},
                ],
                'followup_commands': [
                    {'name': 'strings_probe', 'argv': ['query', '{target_file}', '--query', 'strings', '--json']},
                    {'name': 'sections_probe', 'argv': ['query', '{target_file}', '--query', 'sections', '--json']},
                ],
            },
            'plan': {
                'instructions': 'Inspect the observed sections and symbols, then emit bounded query flags.',
                'payload_format': 'cli_flags',
                'payload_field': 'flags',
                'payload_type': 'list',
                'allowed_flags': {
                    '--query': {'arity': 1, 'description': 'Closed-catalog query name'},
                    '--limit': {'arity': 1, 'description': 'Result cap'},
                },
                'max_payload_bytes': 4096,
                'max_payload_items': 8,
                'supports_crops': False,
                'supports_allow': False,
            },
            'execute': {
                'argv': ['query', '{target_file}', '{payload_flags}', '--json'],
            },
            'review': {
                'instructions': 'Verify every claim cites observed offsets or SHA-256 digests; reject ungrounded claims.',
            },
        },
        'budgets': {
            'default_max_revisions': 1,
            'hard_max_revisions': 3,
            'cmd_timeout_s': 15.0,
        },
        'contract_probe': {
            'fixture_filename': 'sample.bin',
            'fixture_content': 'MZdemo',
            'payload_filename': 'sample_flags.json',
            'payload_content': json.dumps([{'flag': '--query', 'args': ['inventory']}]),
            'steps': [
                {
                    'name': 'observe_fixture',
                    'argv': ['inspect', '{fixture_file}', '--json'],
                    'expect_rc': 0,
                    'expect_unchanged_fixture': True,
                },
                {
                    'name': 'execute_fixture',
                    'argv': ['query', '{fixture_file}', '{payload_flags}', '--json'],
                    'expect_rc': 0,
                    'expect_unchanged_fixture': True,
                },
            ],
        },
    })


def run_demo_campaign(axis: str = 'prompt', *, seed: int = 1337) -> dict[str, Any]:
    """Run an offline reproducible SKL-09 dogfood campaign for `prompt`, `recipe`, or `parameter`."""
    spec = build_demo_spec()
    dev_cases = [
        {'case_id': 'dev_01', 'binary': 'alpha.exe', 'requires_grounding': True, 'requires_json': True, 'needs_s': 24.0, 'needs_revs': 2, 'needs_param_arg': True},
        {'case_id': 'dev_02', 'binary': 'beta.dll', 'requires_grounding': True, 'requires_json': False, 'needs_s': 12.0, 'needs_revs': 2, 'needs_param_arg': True},
        {'case_id': 'dev_03', 'binary': 'gamma.elf', 'requires_grounding': False, 'requires_json': True, 'needs_s': 26.0, 'needs_revs': 1, 'needs_param_arg': True},
        {'case_id': 'dev_04', 'binary': 'delta.bin', 'requires_grounding': True, 'requires_json': True, 'needs_s': 10.0, 'needs_revs': 1, 'needs_param_arg': False},
    ]
    holdout_cases = [
        {'case_id': 'hold_01', 'binary': 'omega.exe', 'requires_grounding': True, 'requires_json': True, 'needs_s': 25.0, 'needs_revs': 2, 'needs_param_arg': True},
        {'case_id': 'hold_02', 'binary': 'sigma.dll', 'requires_grounding': True, 'requires_json': True, 'needs_s': 22.0, 'needs_revs': 2, 'needs_param_arg': True},
        {'case_id': 'hold_03', 'binary': 'theta.elf', 'requires_grounding': True, 'requires_json': False, 'needs_s': 14.0, 'needs_revs': 2, 'needs_param_arg': True},
        {'case_id': 'hold_04', 'binary': 'kappa.bin', 'requires_grounding': False, 'requires_json': True, 'needs_s': 11.0, 'needs_revs': 1, 'needs_param_arg': False},
    ]

    def _demo_evaluator(cand: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
        inst = cand['steps']['plan']['instructions'].lower()
        to_s = float(cand['budgets']['cmd_timeout_s'])
        revs = int(cand['budgets']['default_max_revisions'])
        opt_args = cand['steps']['observe'].get('optional_args') or []

        if axis == 'prompt':
            has_json = 'strict json' in inst
            has_ground = 'sha-256' in inst or 'file offsets' in inst
            ok_json = (not case['requires_json']) or has_json
            ok_ground = (not case['requires_grounding']) or has_ground
            passed = ok_json and ok_ground
            tag = None if passed else ('ungrounded_claim' if not ok_ground else 'missing_json_schema')
            score = 1.0 if passed else (0.5 if (ok_json or ok_ground) else 0.0)
            return {'passed': passed, 'score': score, 'cost_usd': 0.012, 'tokens': 1800, 'latency_s': 1.2, 'failure_tag': tag}
        if axis == 'parameter':
            ok_to = to_s >= case['needs_s']
            ok_rev = revs >= case['needs_revs']
            passed = ok_to and ok_rev
            tag = None if passed else ('timeout' if not ok_to else 'insufficient_revisions')
            score = 1.0 if passed else (0.5 if (ok_to or ok_rev) else 0.0)
            return {'passed': passed, 'score': score, 'cost_usd': 0.008 + 0.001 * revs, 'tokens': 1200 + 200 * revs, 'latency_s': 0.9, 'failure_tag': tag}
        # recipe (tests safe subsetting/reordering of pre-approved observe entries)
        fu = cand['steps']['observe'].get('followup_commands') or []
        first_is_sections = bool(fu) and fu[0].get('name') == 'sections_probe'
        passed = (not case['needs_param_arg']) or first_is_sections
        tag = None if passed else 'followup_order_wrong'
        return {'passed': passed, 'score': 1.0 if passed else 0.0, 'cost_usd': 0.010, 'tokens': 1500, 'latency_s': 1.0, 'failure_tag': tag}

    return run_repair_campaign(
        spec,
        axis=axis,
        dev_cases=dev_cases,
        holdout_cases=holdout_cases,
        evaluator=_demo_evaluator,
        max_rounds=2,
        max_candidates_per_round=4,
        seed=seed,
        failure_rework_cost_usd=0.15,
        expected_production_runs=50,
    )


def render_candidate_summary(report: dict[str, Any]) -> str:
    bh = report['blind_holdout_comparison']
    ca = report['cost_accounting']
    lines = [
        f"SKL-09 Procedural Repair Candidate ({report['schema']})",
        f"Procedure: {report['procedure_id']} · Axis: {report['axis']} · Decision: {report['decision']}",
        f"Evolution Control: {report['evolution_control_status']} "
        f"(auto_adopted={report['auto_adopted']}, authority_granted={report['authority_granted']})",
        f"Blind Holdout pass_rate: baseline={bh['baseline']['pass_rate']:.2f}, "
        f"random={bh['random_winner']['pass_rate']:.2f}, targeted={bh['targeted_winner']['pass_rate']:.2f}",
        f"Full Campaign Cost (incl. {ca['targeted_discarded_candidates']} discarded proposals): "
        f"${ca['total_campaign_cost_usd']:.4f} ({ca['total_campaign_tokens']} tokens) · "
        f"Break-even={ca['break_even_runs_full_campaign']} runs (horizon={ca['expected_production_runs']})",
        f"Unresolved Historical Refs: {', '.join(report['unresolved_historical_references'])}",
    ]
    for r in report['decision_reasons']:
        lines.append(f'  Reason: {r}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m relay.skill_repair',
        description='SKL-09 / DEC-14 / AQA-14 offline bounded single-axis procedural repair & Evolution Control harness.',
    )
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_demo = sub.add_parser('demo', help='Run reproducible offline SKL-09 demo campaign')
    p_demo.add_argument('--axis', choices=sorted(ALLOWED_AXES), default='prompt')
    p_demo.add_argument('--seed', type=int, default=1337)
    p_demo.add_argument('--json', action='store_true')

    p_audit = sub.add_parser('audit-diff', help='Fail-closed single-axis & anti-gate-mutation diff audit')
    p_audit.add_argument('--baseline', type=Path, required=True)
    p_audit.add_argument('--candidate', type=Path, required=True)
    p_audit.add_argument('--axis', choices=sorted(ALLOWED_AXES), required=True)
    p_audit.add_argument('--json', action='store_true')

    args = parser.parse_args(argv)
    try:
        if args.cmd == 'demo':
            rep = run_demo_campaign(axis=args.axis, seed=args.seed)
            if args.json:
                print(json.dumps(rep, indent=2, ensure_ascii=False))
            else:
                print(render_candidate_summary(rep))
            return 0
        if args.cmd == 'audit-diff':
            base = json.loads(args.baseline.read_text(encoding='utf-8'))
            cand = json.loads(args.candidate.read_text(encoding='utf-8'))
            diff = audit_single_axis_diff(base, cand, args.axis)
            if args.json:
                print(json.dumps(diff, indent=2, ensure_ascii=False))
            else:
                print(f"OK axis={diff['axis']} changed_paths={diff['changed_paths']}")
                print(diff['unified_diff'])
            return 0
    except (OSError, ValueError) as exc:
        print(f'skill_repair: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
