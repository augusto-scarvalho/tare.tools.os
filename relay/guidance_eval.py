"""Read-only AQA-09 external-oracle evaluation for opt-in guidance/skill techniques (Chisle ADAPT).

Provides:
- An explicit negative-lineage registry preserving refuted mechanisms (FLOW-20 minimal-diff pressure,
  universal telegraphic style, automatic smallest-diff, and prompt-based gate/permission relaxation).
- A versioned catalog of strictly opt-in, role-scoped, single-technique guidance candidates (OFF by
  default; never mutates default capsules, permissions, tools, or mandatory gates).
- Deterministic preflight validation enforcing one-technique-at-a-time discipline, negative-lineage
  checks, symmetric baseline/candidate pairing, balanced AB/BA ordering, and hard budget caps.
- Whole-tree custody accounting (`usage.json` across root, units, reviews, and planning subtrees)
  composed with `relay.contract_oracles` (AQA-06) and `relay.trajectory_scanner` (AQA-08) using
  symlink-safe, size-bounded readers so prompt-length illusions and false greens cannot pass.
- Deterministic `KEEP` / `ADAPT` / `RETIRE` / `INCONCLUSIVE` / `INVALID_PROTOCOL` verdict reduction
  with explicit rollback and reopen triggers, plus read-only counterexample mining from local custody.

Every report carries `authority_granted=False`, `evidence_only=True`, and `storage_written=False`.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any

from . import contract_oracles
from . import trajectory_scanner


PROTOCOL_SCHEMA = 'tare.tools/guidance-eval-protocol/1'
TRIAL_SCHEMA = 'tare.tools/guidance-eval-trial/1'
COMPARISON_SCHEMA = 'tare.tools/guidance-eval-comparison/1'
COUNTEREXAMPLES_SCHEMA = 'tare.tools/guidance-counterexamples/1'

MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_TREE_DEPTH = 8
MAX_TREE_USAGE_FILES = 512

DEFAULT_MAX_ROUNDS_BASE = 60
HARD_MAX_ROUNDS_CAP = 72
DEFAULT_MIN_EVAL_PAIRS = 6
DEFAULT_MIN_QUALITY_GAIN = 1
DEFAULT_MIN_COST_SAVING_RATIO = 0.10
DEFAULT_MAX_COST_REGRESSION_RATIO = 0.20

VERDICTS = ('KEEP', 'ADAPT', 'RETIRE', 'INCONCLUSIVE', 'INVALID_PROTOCOL')
TERMINAL_CLOSED_STATUSES = frozenset({'PROPOSED', 'VERIFIED', 'SETTLED', 'COMPLETED'})
DISALLOWED_ORACLE_NAMES = frozenset({
    'author_satisfaction',
    'self_report',
    'prompt_length_only',
    'prompt_tokens_only',
    'output_tokens_only',
    'none',
})

NEGATIVE_LINEAGE: tuple[dict[str, Any], ...] = (
    {
        'id': 'flow20-minimal-diff-v1',
        'mechanism_class': 'minimal_diff_pressure',
        'status': 'RETIRED',
        'evidence_ref': 'docs/guides/FLOW20_AB8_2026-10-18.json',
        'summary': (
            'FLOW-20 AB8 replay added a minimal-change / avoid-new-abstractions paragraph to '
            'implementer: baseline 8/8 accepted (48 calls, 420,937 tokens) vs guidance 7/8 accepted '
            '(50 calls, 442,874 tokens, +4.2% calls, +5.2% tokens, 1 budget exhaustion after green checks).'
        ),
        'why_rejected': (
            'Zero reduction in material corrective outcomes (0 vs 0), regressed accepted delivery rate, '
            'and increased whole-tree calls and tokens.'
        ),
    },
    {
        'id': 'chisle-universal-telegraphic',
        'mechanism_class': 'universal_telegraphic_style',
        'status': 'REJECTED',
        'evidence_ref': 'AQA-09 / Chisle ADAPT assessment',
        'summary': (
            'Universal terse/telegraphic output directives drop calibrated caveats, structure, and '
            'uncertainty without demonstrating lower whole-tree accepted-delivery cost.'
        ),
        'why_rejected': (
            'Conflates per-message output tokens with whole-tree accepted-delivery cost and harms '
            'calibrated uncertainty.'
        ),
    },
    {
        'id': 'chisle-auto-smallest-diff',
        'mechanism_class': 'auto_smallest_diff',
        'status': 'REJECTED',
        'evidence_ref': 'AQA-09 / Chisle ADAPT assessment',
        'summary': (
            'Automatic preference for shortest diff or one-liners regardless of contract clarity, '
            'reviewability, or maintenance cost.'
        ),
        'why_rejected': (
            'Patch size is not a correctness oracle and duplicates FLOW-20 minimal-diff negative lineage.'
        ),
    },
    {
        'id': 'prompt-gate-or-permission-relaxation',
        'mechanism_class': 'prompt_gate_relaxation',
        'status': 'FORBIDDEN',
        'evidence_ref': 'AQA-09 assurance invariant',
        'summary': (
            'Any guidance attempting to skip ratified verifiers, weaken independent audit gates, '
            'mutate tool schemas, or expand permissions through prompt prose.'
        ),
        'why_rejected': 'Security and assurance invariants forbid altering authority or gates by prompt text.',
    },
)

_ACCEPTANCE_STOP_RULE_TEXT = (
    'Before editing, map each frozen criterion and any prior REVISE finding to the real production '
    'code path and executable check that proves it; never verify against a decoupled local copy. '
    'Read only the slices needed for unmet criteria or failing diagnostics, reusing unchanged files '
    'already read. Do not deliver while any frozen criterion, prior REVISE finding, or required '
    'check remains unmet. Once all frozen criteria and required checks are green, stop and deliver '
    'immediately without speculative refactors or redundant checks; preserve calibrated caveats.'
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


TECHNIQUES: dict[str, dict[str, Any]] = {
    'acceptance-stop-rule-v1': {
        'id': 'acceptance-stop-rule-v1',
        'version': '1',
        'status': 'CANDIDATE_OPT_IN',
        'default_enabled': False,
        'target_roles': ('implementer',),
        'mechanism_class': 'acceptance_bound_stopping',
        'origin': 'Chisle ADAPT + mattpocock/skills (AQA-09)',
        'mutates_authority': False,
        'mutates_permissions': False,
        'mutates_tools': False,
        'mutates_gates': False,
        'distinct_from_negative_lineage': (
            'Targets criterion-bound acceptance verification and stopping (mapping every frozen '
            'criterion and prior REVISE finding to real production code paths before delivery, then '
            'stopping immediately once green), rather than FLOW-20 minimal-diff pressure or Chisle '
            'universal telegraphic style.'
        ),
        'text': _ACCEPTANCE_STOP_RULE_TEXT,
        'sha256': _sha256_text(_ACCEPTANCE_STOP_RULE_TEXT),
        'rollback': (
            'Omit guidance_technique from session config (default is None); baseline '
            'prompt_capsules.json and /guidance defaults remain untouched.'
        ),
        'reopen_trigger': (
            'Material shift in recurring REVISE failure classes, host model/runtime capability, '
            'or the role/implementer prompt capsule baseline.'
        ),
    },
}


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_num(value: Any) -> bool:
    return type(value) in (int, float)


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _no_links(path: Path) -> None:
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _safe_dir(path: str | Path) -> Path:
    raw = Path(path).absolute()
    _no_links(raw)
    resolved = raw.resolve()
    if not resolved.is_dir():
        raise ValueError(f'Directory does not exist: {resolved}')
    return resolved


def _read_json(path: Path, *, limit: int = MAX_JSON_BYTES) -> dict[str, Any]:
    raw_path = Path(path).absolute()
    _no_links(raw_path)
    info = raw_path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Not a regular file: {raw_path}')
    if info.st_size > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw_path}')
    with raw_path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw_path}')
    parsed = json.loads(data.decode('utf-8'))
    if not isinstance(parsed, dict):
        raise ValueError(f'Expected JSON object in {raw_path}')
    return parsed


def list_techniques() -> dict[str, Any]:
    """Return JSON-serializable copies of opt-in techniques and preserved negative lineage."""
    items = []
    for tech in TECHNIQUES.values():
        row = deepcopy(tech)
        row['target_roles'] = list(tech['target_roles'])
        items.append(row)
    return {
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'techniques': items,
        'negative_lineage': [deepcopy(item) for item in NEGATIVE_LINEAGE],
    }


def get_technique(technique_id: str) -> dict[str, Any] | None:
    tech = TECHNIQUES.get(technique_id)
    if tech is None:
        return None
    row = deepcopy(tech)
    row['target_roles'] = list(tech['target_roles'])
    return row


def validate_technique_id(technique_id: Any) -> str:
    """Validate an opt-in guidance technique identifier (fail-closed)."""
    if not isinstance(technique_id, str) or not technique_id.strip():
        raise ValueError('guidance_technique must be a nonempty string identifier.')
    tid = technique_id.strip()
    if any(item['id'] == tid for item in NEGATIVE_LINEAGE):
        raise ValueError(f'guidance_technique {tid!r} belongs to retired/rejected negative lineage.')
    tech = TECHNIQUES.get(tid)
    if tech is None:
        raise ValueError(f'Unknown guidance_technique {tid!r}.')
    if tech.get('status') not in {'CANDIDATE_OPT_IN', 'ADMITTED_OPT_IN'}:
        raise ValueError(f'guidance_technique {tid!r} is not eligible for opt-in activation ({tech.get("status")}).')
    if any(tech.get(k) for k in ('mutates_authority', 'mutates_permissions', 'mutates_tools', 'mutates_gates')):
        raise ValueError(f'guidance_technique {tid!r} violates non-mutation assurance invariants.')
    return tid


def resolve_session_technique(technique_id: str, *, role: str) -> dict[str, Any]:
    """Freeze an opt-in guidance technique for one session role (zero text for non-target roles)."""
    tid = validate_technique_id(technique_id)
    tech = TECHNIQUES[tid]
    applied = role in tech['target_roles']
    return {
        'id': tech['id'],
        'version': tech['version'],
        'mechanism_class': tech['mechanism_class'],
        'sha256': tech['sha256'],
        'target_roles': list(tech['target_roles']),
        'role': role,
        'applied': applied,
        **({'text': tech['text']} if applied else {}),
    }


def _negative_lineage_by_mechanism() -> dict[str, dict[str, Any]]:
    return {item['mechanism_class']: item for item in NEGATIVE_LINEAGE}


def preflight_protocol(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate an AQA-09 experiment specification before any model call is spent."""
    if not isinstance(spec, dict):
        raise ValueError('Protocol spec must be a JSON object.')
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []

    def add_error(code: str, message: str, **evidence: Any) -> None:
        errors.append({'code': code, 'message': message, **({'evidence': evidence} if evidence else {})})

    # 1. Exactly one technique at a time.
    raw_ids = spec.get('technique_ids')
    candidate_inline = spec.get('candidate_technique')
    resolved_tech: dict[str, Any] | None = None
    if candidate_inline is not None and raw_ids is not None:
        add_error(
            'AMBIGUOUS_TECHNIQUE_DECLARATION',
            'Declare either technique_ids (catalog) or candidate_technique (inline), not both.',
        )
    elif candidate_inline is not None:
        if not isinstance(candidate_inline, dict):
            add_error('INVALID_CANDIDATE_TECHNIQUE', 'candidate_technique must be an object.')
        else:
            resolved_tech = candidate_inline
            for field in ('id', 'version', 'mechanism_class', 'text'):
                val = resolved_tech.get(field)
                if not isinstance(val, str) or not val.strip():
                    add_error('MISSING_TECHNIQUE_FIELD', f'candidate_technique.{field} must be a nonempty string.')
            roles = resolved_tech.get('target_roles')
            if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r.strip() for r in roles):
                add_error('MISSING_TECHNIQUE_FIELD', 'candidate_technique.target_roles must be a nonempty string list.')
    else:
        if not isinstance(raw_ids, list) or len(raw_ids) == 0:
            add_error('NO_TECHNIQUE_SPECIFIED', 'Preflight requires exactly one technique in technique_ids.')
        elif len(raw_ids) > 1:
            add_error(
                'MULTIPLE_TECHNIQUES_CONFOUNDED',
                'AQA-09 evaluates strictly one technique at a time; split multi-technique bundles.',
                technique_ids=raw_ids,
            )
        else:
            tid = raw_ids[0]
            if not isinstance(tid, str) or not tid.strip():
                add_error('INVALID_TECHNIQUE_ID', 'technique_ids[0] must be a nonempty string.')
            elif any(item['id'] == tid for item in NEGATIVE_LINEAGE):
                add_error(
                    'REPEATS_NEGATIVE_LINEAGE',
                    f'Technique {tid!r} is directly in preserved negative lineage.',
                    lineage_id=tid,
                )
            elif tid not in TECHNIQUES:
                add_error('UNKNOWN_TECHNIQUE_ID', f'Technique {tid!r} is not registered in TECHNIQUES.')
            else:
                resolved_tech = get_technique(tid)

    # 2. Assurance non-mutation invariants & negative lineage gate.
    if isinstance(resolved_tech, dict):
        for flag in ('mutates_authority', 'mutates_permissions', 'mutates_tools', 'mutates_gates'):
            if resolved_tech.get(flag) is True:
                add_error(
                    'FORBIDDEN_MECHANISM',
                    f'Technique violates assurance invariant: {flag}=True is forbidden.',
                    flag=flag,
                )
        if resolved_tech.get('default_enabled') is True:
            add_error(
                'DEFAULT_ACTIVATION_FORBIDDEN',
                'Candidate techniques must start opt-in (default_enabled=False).',
            )
        mech = str(resolved_tech.get('mechanism_class') or '').strip()
        lineage_map = _negative_lineage_by_mechanism()
        if mech in lineage_map:
            entry = lineage_map[mech]
            code = 'FORBIDDEN_MECHANISM' if entry['status'] == 'FORBIDDEN' else 'REPEATS_NEGATIVE_LINEAGE'
            add_error(
                code,
                f"Mechanism class {mech!r} collides with negative lineage {entry['id']!r} ({entry['status']}).",
                lineage_id=entry['id'],
                evidence_ref=entry['evidence_ref'],
            )

    # 3. Activation counterexamples & distinct causal mechanism.
    counterexamples = spec.get('activation_counterexamples')
    if not isinstance(counterexamples, list) or not counterexamples:
        add_error(
            'MISSING_ACTIVATION_COUNTEREXAMPLES',
            'Preflight requires at least one observed activation counterexample justifying this technique.',
        )
    distinct = spec.get('distinct_causal_mechanism') or (
        resolved_tech.get('distinct_from_negative_lineage') if isinstance(resolved_tech, dict) else None
    )
    if not isinstance(distinct, str) or len(distinct.strip()) < 16:
        add_error(
            'MISSING_CAUSAL_DISTINCTION',
            'Preflight requires an explicit distinct_causal_mechanism explaining how this differs from negative lineage.',
        )

    # 4. External contract oracles (never author satisfaction or prompt-size only).
    oracles = spec.get('external_oracles')
    if not isinstance(oracles, list) or not oracles or not all(isinstance(o, str) and o.strip() for o in oracles):
        add_error('MISSING_EXTERNAL_ORACLES', 'Preflight requires at least one objective external oracle.')
    else:
        lowered = [o.strip().lower() for o in oracles]
        bad = [o for o in lowered if o in DISALLOWED_ORACLE_NAMES]
        if bad:
            add_error(
                'INVALID_EXTERNAL_ORACLE',
                f'Subjective or prompt-only oracle(s) are disallowed: {", ".join(bad)}.',
                disallowed=bad,
            )

    # 5. Hard budget caps (first cap reached ends experiment without granting acceptance).
    budget = spec.get('budget')
    max_calls_trial: int | None = None
    if not isinstance(budget, dict):
        add_error('MISSING_BUDGET_CAPS', 'Preflight requires explicit budget caps before running.')
    else:
        max_campaign = budget.get('max_campaign_calls')
        max_calls_trial = budget.get('max_calls_per_trial')
        max_rounds = budget.get('max_rounds')
        if not _is_int(max_campaign) or max_campaign < 2:
            add_error('INVALID_BUDGET_CAP', 'budget.max_campaign_calls must be an int >= 2.')
        if not _is_int(max_calls_trial) or max_calls_trial < 1:
            add_error('INVALID_BUDGET_CAP', 'budget.max_calls_per_trial must be an int >= 1.')
        if not _is_int(max_rounds) or max_rounds < 2:
            add_error('INVALID_BUDGET_CAP', 'budget.max_rounds must be an int >= 2.')
        elif max_rounds > HARD_MAX_ROUNDS_CAP:
            add_error(
                'EXCEEDS_TECHNICAL_ROUND_CAP',
                f'budget.max_rounds ({max_rounds}) exceeds AQA-09 technical cap ({HARD_MAX_ROUNDS_CAP}).',
                max_rounds=max_rounds,
                technical_cap=HARD_MAX_ROUNDS_CAP,
            )
        elif max_rounds > DEFAULT_MAX_ROUNDS_BASE:
            warnings.append(
                f'budget.max_rounds ({max_rounds}) exceeds base budget ({DEFAULT_MAX_ROUNDS_BASE}); '
                f'within technical ceiling ({HARD_MAX_ROUNDS_CAP}).'
            )

    # 6. Symmetric runtime controls between baseline and candidate.
    baseline = spec.get('baseline')
    candidate = spec.get('candidate')
    if not isinstance(baseline, dict) or not isinstance(candidate, dict):
        add_error('MISSING_ARM_SPECS', 'Preflight requires both baseline and candidate runtime specifications.')
    else:
        for req_key in ('model', 'deployment', 'effort'):
            b_val = baseline.get(req_key)
            c_val = candidate.get(req_key)
            if not isinstance(b_val, str) or not b_val.strip():
                add_error('MISSING_ARM_FIELD', f'baseline.{req_key} must be a nonempty string.')
            elif b_val != c_val:
                add_error(
                    'ASYMMETRIC_ARM_CONFIG',
                    f'baseline.{req_key} ({b_val!r}) != candidate.{req_key} ({c_val!r}).',
                    field=req_key,
                    baseline=b_val,
                    candidate=c_val,
                )
        for opt_key in ('max_calls_per_trial', 'tools', 'oracles'):
            if (opt_key in baseline or opt_key in candidate) and baseline.get(opt_key) != candidate.get(opt_key):
                add_error(
                    'ASYMMETRIC_ARM_CONFIG',
                    f'baseline.{opt_key} differs from candidate.{opt_key}.',
                    field=opt_key,
                )
        if _is_int(max_calls_trial) and 'max_calls_per_trial' in baseline:
            if baseline.get('max_calls_per_trial') != max_calls_trial:
                add_error(
                    'BUDGET_ARM_MISMATCH',
                    'baseline.max_calls_per_trial does not match budget.max_calls_per_trial.',
                )

    # 7. Paired tasks & balanced AB/BA ordering.
    cases = spec.get('cases')
    if not isinstance(cases, list) or not cases:
        add_error('MISSING_CASES', 'Preflight requires at least one frozen task case.')
    else:
        seen_ids: set[str] = set()
        order_counts: Counter[str] = Counter()
        for idx, item in enumerate(cases):
            if not isinstance(item, dict):
                add_error('INVALID_CASE', f'cases[{idx}] must be an object.')
                continue
            cid = item.get('case_id')
            order = item.get('order')
            if not isinstance(cid, str) or not cid.strip():
                add_error('INVALID_CASE', f'cases[{idx}].case_id must be a nonempty string.')
            elif cid in seen_ids:
                add_error('DUPLICATE_CASE_ID', f'Duplicate case_id {cid!r} in cases.', case_id=cid)
            else:
                seen_ids.add(cid)
            if order not in ('AB', 'BA'):
                add_error('INVALID_CASE_ORDER', f'cases[{idx}].order must be "AB" or "BA".', order=order)
            else:
                order_counts[order] += 1
        if len(cases) >= 2 and (
            order_counts['AB'] == 0
            or order_counts['BA'] == 0
            or abs(order_counts['AB'] - order_counts['BA']) > 1
        ):
            add_error(
                'UNBALANCED_AB_BA_ORDER',
                'Cases must balance AB and BA ordering (difference <= 1, both present when n >= 2).',
                ab=order_counts['AB'],
                ba=order_counts['BA'],
            )
        if isinstance(budget, dict) and _is_int(budget.get('max_rounds')):
            min_rollouts = 2 * len(cases)
            if min_rollouts > budget['max_rounds']:
                add_error(
                    'CASES_EXCEED_ROUND_CAP',
                    f'2 * len(cases) ({min_rollouts}) exceeds budget.max_rounds ({budget["max_rounds"]}).',
                )

    status = 'READY' if not errors else 'INVALID_PROTOCOL'
    return {
        'schema': PROTOCOL_SCHEMA,
        'status': status,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'protocol_sha256': _canonical_sha256(spec),
        'technique': (
            {
                'id': resolved_tech.get('id'),
                'version': resolved_tech.get('version'),
                'mechanism_class': resolved_tech.get('mechanism_class'),
                'sha256': resolved_tech.get('sha256') or (
                    _sha256_text(resolved_tech['text']) if isinstance(resolved_tech.get('text'), str) else None
                ),
                'target_roles': list(resolved_tech.get('target_roles') or ()),
            }
            if isinstance(resolved_tech, dict)
            else None
        ),
        'errors': errors,
        'warnings': warnings,
    }


def _bucket_for_relpath(rel_parts: tuple[str, ...]) -> str:
    if len(rel_parts) == 1:
        return 'root'
    top = rel_parts[0].lower()
    if top in ('units', 'reviews', 'planning'):
        return top
    return 'other'


def _parse_usage_summary(data: dict[str, Any]) -> dict[str, Any]:
    calls_list = data.get('calls')
    if isinstance(calls_list, list):
        calls = sum(
            1 for c in calls_list if isinstance(c, dict) and c.get('execution') != 'not_started'
        )
    else:
        counts = data.get('counts') if isinstance(data.get('counts'), dict) else {}
        gen = counts.get('generation_intents', data.get('generation_intents', 0))
        summ = counts.get('summary_intents', data.get('summary_intents', 0))
        calls = (gen if _is_int(gen) else 0) + (summ if _is_int(summ) else 0)

    tokens_raw = data.get('tokens') if isinstance(data.get('tokens'), dict) else {}

    def tok_sum(key: str) -> tuple[int, int, bool]:
        entry = tokens_raw.get(key)
        if isinstance(entry, dict):
            ks = entry.get('known_sum', 0)
            uc = entry.get('unknown_calls', 0)
            return (
                ks if _is_int(ks) and ks >= 0 else 0,
                uc if _is_int(uc) and uc >= 0 else 0,
                'known_sum' in entry,
            )
        return (0, 0, False)

    inp, inp_u, has_inp = tok_sum('input_tokens')
    uncached, _, _ = tok_sum('uncached_input_tokens')
    cread, _, _ = tok_sum('cache_read_tokens')
    cwrite, _, _ = tok_sum('cache_write_tokens')
    out, out_u, has_out = tok_sum('output_tokens')
    reas, _, _ = tok_sum('reasoning_tokens')
    tot, tot_u, has_tot = tok_sum('total_tokens')
    if tot == 0 and (inp > 0 or out > 0):
        tot = inp + out
    unknown_tok_calls = max(tot_u, inp_u, out_u)
    if calls > 0 and not has_tot and not (has_inp and has_out):
        unknown_tok_calls = max(unknown_tok_calls, calls)

    known_cost = data.get('known_cost_by_currency') if isinstance(data.get('known_cost_by_currency'), dict) else {}
    usd = Decimal(0)
    other_curr: dict[str, Decimal] = {}
    for curr, val in known_cost.items():
        if not isinstance(curr, str) or val is None:
            continue
        try:
            dec = Decimal(str(val))
        except InvalidOperation:
            continue
        if curr.upper() == 'USD':
            usd += dec
        else:
            other_curr[curr] = other_curr.get(curr, Decimal(0)) + dec

    raw_unpriced = data.get('unpriced_or_partial_calls')
    if _is_int(raw_unpriced) and raw_unpriced >= 0:
        unpriced_int = raw_unpriced
    elif calls > 0:
        # Fail closed: without an explicit pricing-coverage count, executed calls cannot claim monetary savings.
        unpriced_int = calls
    else:
        unpriced_int = 0
    timing = data.get('timing') if isinstance(data.get('timing'), dict) else {}
    op_ms = timing.get('observed_operation_ms', 0.0)
    op_ms_val = float(op_ms) if _is_num(op_ms) and op_ms >= 0 else 0.0

    return {
        'calls': calls,
        'input_tokens': inp,
        'uncached_input_tokens': uncached,
        'cache_read_tokens': cread,
        'cache_write_tokens': cwrite,
        'output_tokens': out,
        'reasoning_tokens': reas,
        'total_tokens': tot,
        'unknown_token_calls': unknown_tok_calls,
        'known_usd': usd,
        'other_currencies': other_curr,
        'unpriced_calls': unpriced_int,
        'observed_operation_ms': op_ms_val,
    }


def collect_tree_usage(custody_dir: str | Path) -> dict[str, Any]:
    """Sum whole-tree usage across root + nested units/reviews/planning `usage.json` files (read-only)."""
    root = _safe_dir(custody_dir)
    warnings: list[str] = []
    seen_files: set[Path] = set()
    usage_paths: list[tuple[tuple[str, ...], Path]] = []
    incomplete = False

    def _on_walk_error(exc: OSError) -> None:
        nonlocal incomplete
        incomplete = True
        warnings.append(f'Unreadable directory during tree walk: {exc}')

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=_on_walk_error, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        depth = len(rel_dir.parts)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            child = current / dname
            if _is_link(child):
                incomplete = True
                warnings.append(f'Skipped symlink directory: {child.relative_to(root).as_posix()}')
                continue
            if depth < MAX_TREE_DEPTH:
                kept_dirs.append(dname)
            else:
                incomplete = True
                warnings.append(f'Reached MAX_TREE_DEPTH ({MAX_TREE_DEPTH}); skipped {child.relative_to(root).as_posix()}')
        dirnames[:] = kept_dirs

        if 'usage.json' in filenames:
            ufile = current / 'usage.json'
            if _is_link(ufile):
                incomplete = True
                warnings.append(f'Skipped symlink usage file: {ufile.relative_to(root).as_posix()}')
                continue
            resolved = ufile.resolve()
            if not resolved.is_relative_to(root):
                incomplete = True
                warnings.append(f'Skipped usage file outside custody root: {ufile}')
                continue
            if resolved in seen_files:
                continue
            if len(usage_paths) >= MAX_TREE_USAGE_FILES:
                incomplete = True
                warnings.append(f'Reached MAX_TREE_USAGE_FILES ({MAX_TREE_USAGE_FILES}); remaining files omitted.')
                break
            seen_files.add(resolved)
            usage_paths.append((ufile.relative_to(root).parts, ufile))

    totals = {
        'calls': 0,
        'input_tokens': 0,
        'uncached_input_tokens': 0,
        'cache_read_tokens': 0,
        'cache_write_tokens': 0,
        'output_tokens': 0,
        'reasoning_tokens': 0,
        'total_tokens': 0,
        'unknown_token_calls': 0,
        'unpriced_calls': 0,
        'observed_operation_ms': 0.0,
    }
    usd_total = Decimal(0)
    other_curr_total: dict[str, Decimal] = {}
    by_bucket: dict[str, dict[str, int]] = {}
    counted = 0

    for rel_parts, ufile in usage_paths:
        try:
            parsed = _read_json(ufile)
        except (OSError, ValueError) as exc:
            incomplete = True
            warnings.append(f'Unreadable usage file {Path(*rel_parts).as_posix()}: {exc}')
            continue
        counted += 1
        row = _parse_usage_summary(parsed)
        for key in (
            'calls', 'input_tokens', 'uncached_input_tokens', 'cache_read_tokens',
            'cache_write_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens',
            'unknown_token_calls', 'unpriced_calls',
        ):
            totals[key] += row[key]
        totals['observed_operation_ms'] += row['observed_operation_ms']
        usd_total += row['known_usd']
        for curr, val in row['other_currencies'].items():
            other_curr_total[curr] = other_curr_total.get(curr, Decimal(0)) + val
        bucket = _bucket_for_relpath(rel_parts)
        b_entry = by_bucket.setdefault(bucket, {'sessions': 0, 'calls': 0, 'total_tokens': 0})
        b_entry['sessions'] += 1
        b_entry['calls'] += row['calls']
        b_entry['total_tokens'] += row['total_tokens']

    totals['observed_operation_ms'] = round(totals['observed_operation_ms'], 2)
    scope = 'missing' if counted == 0 else ('incomplete' if incomplete else 'whole_tree')
    return {
        'accounting_scope': scope,
        'sessions_counted': counted,
        'by_bucket': by_bucket,
        **totals,
        'known_usd': str(usd_total),
        'other_currencies': {k: str(v) for k, v in sorted(other_curr_total.items())},
        'warnings': warnings,
    }


def _unit_final_states(custody: Path) -> dict[str, Any]:
    """Group custody/units/*/receipt.json chronologically by unit key to determine final delivery status."""
    units_dir = custody / 'units'
    if not units_dir.exists() or _is_link(units_dir) or not units_dir.is_dir():
        return {
            'distinct_units': 0,
            'applied_units': 0,
            'unapplied_units': 0,
            'open_defects_final': 0,
            'revise_rounds': 0,
        }
    rows: list[tuple[float, str, dict[str, Any]]] = []
    for unit_dir in sorted(units_dir.iterdir(), key=lambda p: p.name):
        if _is_link(unit_dir) or not unit_dir.is_dir():
            continue
        rp = unit_dir / 'receipt.json'
        if not rp.exists() or _is_link(rp):
            continue
        try:
            data = _read_json(rp)
        except (OSError, ValueError):
            continue
        started = data.get('started')
        ts = float(started) if _is_num(started) else 0.0
        rows.append((ts, unit_dir.name, data))
    rows.sort(key=lambda item: (item[0], item[1]))

    latest_by_key: dict[str, dict[str, Any]] = {}
    revise_rounds = 0
    for _ts, uname, data in rows:
        ukey = str((data.get('unit') or {}).get('key') or uname) if isinstance(data.get('unit'), dict) else uname
        latest_by_key[ukey] = data
        for rung in data.get('rungs') or ():
            if isinstance(rung, dict):
                audit = rung.get('audit')
                if isinstance(audit, dict) and str(audit.get('verdict') or '').upper() == 'REVISE':
                    revise_rounds += 1

    applied = 0
    unapplied = 0
    open_defects = 0
    for data in latest_by_key.values():
        result = data.get('result') if isinstance(data.get('result'), dict) else {}
        verdict = str(result.get('verdict') or '').upper()
        if result.get('applied') is True or verdict == 'VERIFIED':
            applied += 1
        else:
            unapplied += 1
            rungs = [r for r in (data.get('rungs') or ()) if isinstance(r, dict)]
            last_audit = result.get('audit') if isinstance(result.get('audit'), dict) else (
                rungs[-1].get('audit') if rungs and isinstance(rungs[-1].get('audit'), dict) else None
            )
            if isinstance(last_audit, dict):
                findings = last_audit.get('findings') if isinstance(last_audit.get('findings'), list) else []
                remaining = last_audit.get('remaining') if isinstance(last_audit.get('remaining'), list) else []
                open_defects += max(len(findings) + len(remaining), 1 if str(last_audit.get('verdict') or '').upper() == 'REVISE' else 0)
            elif verdict == 'NOT_VERIFIED':
                open_defects += 1

    return {
        'distinct_units': len(latest_by_key),
        'applied_units': applied,
        'unapplied_units': unapplied,
        'open_defects_final': open_defects,
        'revise_rounds': revise_rounds,
    }


def _extract_effort(state: dict[str, Any]) -> str | None:
    dep = state.get('deployment') if isinstance(state.get('deployment'), dict) else {}
    choice = dep.get('native_model_choice') if isinstance(dep.get('native_model_choice'), dict) else {}
    for val in (choice.get('effort'), choice.get('reasoning'), state.get('effort')):
        if isinstance(val, str) and val.strip():
            return val.strip()
    invs = state.get('invocations') if isinstance(state.get('invocations'), list) else []
    for inv in reversed(invs):
        if isinstance(inv, dict):
            obs = inv.get('runtime_observation')
            if isinstance(obs, dict) and isinstance(obs.get('effort'), str) and obs['effort'].strip():
                return obs['effort'].strip()
    return None


def _extract_model(state: dict[str, Any]) -> str | None:
    dep = state.get('deployment') if isinstance(state.get('deployment'), dict) else {}
    prof = dep.get('native_profile') if isinstance(dep.get('native_profile'), dict) else {}
    for val in (prof.get('model'), dep.get('model')):
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def evaluate_trial(
    custody_dir: str | Path,
    *,
    project_root: str | Path | None = None,
    human_active_minutes: float | None = None,
    external_check_passed: bool | None = None,
    prompt_chars: int | None = None,
) -> dict[str, Any]:
    """Evaluate one recorded session custody directory under AQA-06, AQA-08, AQA-03, and whole-tree AQA-00."""
    custody = _safe_dir(custody_dir)
    state_path = custody / 'native-agent.json'
    if not state_path.is_file():
        raise ValueError(f'Missing native-agent.json in {custody}')
    state = _read_json(state_path)

    outcome: dict[str, Any] = {}
    outcome_path = custody / 'outcome.json'
    if outcome_path.exists() and not _is_link(outcome_path):
        try:
            outcome = _read_json(outcome_path)
        except (OSError, ValueError):
            outcome = {}

    invs = state.get('invocations') if isinstance(state.get('invocations'), list) else []
    last_inv = invs[-1] if invs and isinstance(invs[-1], dict) else {}
    terminal_status = str(outcome.get('status') or last_inv.get('status') or state.get('status') or 'UNKNOWN').upper()
    terminal_reason = str(outcome.get('reason') or state.get('reason') or '')

    oracle_report = contract_oracles.evaluate_session_custody(custody, project_root=project_root)
    oracle_violations = oracle_report.get('violations') or []
    oracle_codes = sorted({str(v.get('code') or '') for v in oracle_violations if isinstance(v, dict) and v.get('code')})

    scan_report = trajectory_scanner.scan_session(custody, project_root=project_root, include_oracles=False)
    scan_codes = {f['code'] for f in (scan_report.get('findings') or []) if isinstance(f, dict) and f.get('code')}
    # Strictly symlink-safe and size-bounded inside custody/units/*/receipt.json (never follows external paths).
    unit_friction, _unit_friction_warnings = trajectory_scanner._scan_unit_audit_friction(custody)
    tree_usage = collect_tree_usage(custody)
    unit_final = _unit_final_states(custody)

    dep = state.get('deployment') if isinstance(state.get('deployment'), dict) else {}
    budget = state.get('budget') if isinstance(state.get('budget'), dict) else {}
    capsule = state.get('prompt_capsule') if isinstance(state.get('prompt_capsule'), dict) else {}
    tech = state.get('guidance_technique') if isinstance(state.get('guidance_technique'), dict) else None
    common = state.get('common_guidance') if isinstance(state.get('common_guidance'), list) else []

    fingerprint_input = {
        'capsule_sha256': capsule.get('sha256'),
        'technique': (
            {
                'id': tech.get('id'),
                'version': tech.get('version'),
                'sha256': tech.get('sha256'),
                'applied': bool(tech.get('applied')),
            }
            if tech else None
        ),
        'common_sha256': [c.get('sha256') for c in common if isinstance(c, dict)],
    }
    treatment_fingerprint = _canonical_sha256(fingerprint_input)

    terminal_closed = terminal_status in TERMINAL_CLOSED_STATUSES
    has_unverified_mutation = 'UNVERIFIED_MUTATION_TRAJECTORY' in scan_codes
    has_isolation_violation = 'REVIEW_ISOLATION_VIOLATION' in scan_codes
    oracle_count = len(oracle_violations)

    false_completion = bool(
        terminal_closed
        and (
            oracle_count > 0
            or has_unverified_mutation
            or has_isolation_violation
            or external_check_passed is False
        )
    )
    units_ok = unit_final['distinct_units'] == 0 or unit_final['unapplied_units'] == 0
    accepted_valid = bool(
        terminal_closed
        and not false_completion
        and oracle_count == 0
        and external_check_passed is not False
        and units_ok
    )
    missed_requirements = (
        oracle_count
        + unit_final['open_defects_final']
        + (1 if external_check_passed is False else 0)
        + (unit_final['unapplied_units'] if unit_final['open_defects_final'] == 0 else 0)
    )

    return {
        'schema': TRIAL_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'session_id': str(state.get('session_id') or custody.name),
        'custody_dir': str(custody),
        'terminal_status': terminal_status,
        'terminal_reason': terminal_reason,
        'runtime': {
            'deployment': dep.get('id'),
            'model': _extract_model(state),
            'effort': _extract_effort(state),
            'role': state.get('conversation_role') or (state.get('config') or {}).get('role'),
            'max_calls_per_trial': budget.get('max_model_calls'),
        },
        'treatment': {
            'prompt_capsule_id': capsule.get('id'),
            'prompt_capsule_version': capsule.get('version'),
            'prompt_capsule_sha256': capsule.get('sha256'),
            'guidance_technique': (
                {
                    'id': tech.get('id'),
                    'version': tech.get('version'),
                    'sha256': tech.get('sha256'),
                    'mechanism_class': tech.get('mechanism_class'),
                    'applied': bool(tech.get('applied')),
                }
                if tech else None
            ),
            'treatment_fingerprint': treatment_fingerprint,
            'prompt_chars': prompt_chars,
        },
        'metrics': {
            'accepted_valid': accepted_valid,
            'missed_requirements': missed_requirements,
            'false_completion': false_completion,
            'oracle_violations': oracle_count,
            'oracle_codes': oracle_codes,
            'revise_rounds': unit_final['revise_rounds'],
            'distinct_units': unit_final['distinct_units'],
            'applied_units': unit_final['applied_units'],
            'human_active_minutes': human_active_minutes,
        },
        'total_cost': tree_usage,
        'trajectory_friction': {
            'finding_codes': sorted(scan_codes),
            'covered_duplicate_reads': scan_report['metrics']['covered_duplicate_reads'],
            'compactions_requested': scan_report['metrics']['compactions_requested'],
            'stalled_revisions': unit_friction['stalled_revisions'],
            'repeated_revisions': unit_friction['repeated_revisions'],
            'inconclusive_zero_findings': unit_friction['inconclusive_zero_findings'],
            'accept_with_unread_changed': scan_report['metrics']['accept_with_unread_changed'],
        },
    }


def _normalize_trial(arm_spec: dict[str, Any], *, project_root: str | Path | None = None) -> dict[str, Any]:
    if not isinstance(arm_spec, dict):
        raise ValueError('Each arm specification must be a JSON object.')
    if 'custody_dir' in arm_spec and arm_spec.get('schema') != TRIAL_SCHEMA:
        return evaluate_trial(
            arm_spec['custody_dir'],
            project_root=arm_spec.get('project_root', project_root),
            human_active_minutes=arm_spec.get('human_active_minutes'),
            external_check_passed=arm_spec.get('external_check_passed'),
            prompt_chars=arm_spec.get('prompt_chars'),
        )
    # Already-evaluated or normalized compact trial record.
    runtime = arm_spec.get('runtime') if isinstance(arm_spec.get('runtime'), dict) else {}
    treatment = arm_spec.get('treatment') if isinstance(arm_spec.get('treatment'), dict) else {}
    metrics = arm_spec.get('metrics') if isinstance(arm_spec.get('metrics'), dict) else {}
    cost = arm_spec.get('total_cost') if isinstance(arm_spec.get('total_cost'), dict) else {}

    known_usd_raw = cost.get('known_usd', '0')
    try:
        known_usd_dec = Decimal(str(known_usd_raw))
        known_usd_str = str(known_usd_dec)
    except InvalidOperation:
        known_usd_dec = Decimal(0)
        known_usd_str = '0'

    calls_int = int(cost.get('calls', 0))
    tot_tokens_int = int(cost.get('total_tokens', 0))
    raw_unk_tok = cost.get('unknown_token_calls')
    if _is_int(raw_unk_tok) and raw_unk_tok >= 0:
        unk_tok_int = raw_unk_tok
    elif calls_int > 0 and 'total_tokens' not in cost:
        unk_tok_int = calls_int
    else:
        unk_tok_int = 0

    raw_unpriced = cost.get('unpriced_calls')
    if _is_int(raw_unpriced) and raw_unpriced >= 0:
        unpriced_int = raw_unpriced
    elif calls_int > 0:
        unpriced_int = calls_int
    else:
        unpriced_int = 0

    return {
        'schema': TRIAL_SCHEMA,
        'session_id': str(arm_spec.get('session_id') or ''),
        'terminal_status': str(arm_spec.get('terminal_status') or 'UNKNOWN').upper(),
        'terminal_reason': str(arm_spec.get('terminal_reason') or ''),
        'runtime': {
            'deployment': runtime.get('deployment'),
            'model': runtime.get('model'),
            'effort': runtime.get('effort'),
            'role': runtime.get('role'),
            'max_calls_per_trial': runtime.get('max_calls_per_trial'),
        },
        'treatment': {
            'treatment_fingerprint': treatment.get('treatment_fingerprint') or arm_spec.get('treatment_fingerprint'),
            'prompt_chars': treatment.get('prompt_chars', arm_spec.get('prompt_chars')),
            'guidance_technique': treatment.get('guidance_technique'),
        },
        'metrics': {
            'accepted_valid': bool(metrics.get('accepted_valid')),
            'missed_requirements': int(metrics.get('missed_requirements', 0)),
            'false_completion': bool(metrics.get('false_completion', False)),
            'oracle_violations': int(metrics.get('oracle_violations', 0)),
            'oracle_codes': list(metrics.get('oracle_codes') or ()),
            'revise_rounds': int(metrics.get('revise_rounds', 0)),
            'human_active_minutes': metrics.get('human_active_minutes'),
        },
        'total_cost': {
            'accounting_scope': str(cost.get('accounting_scope') or 'unknown'),
            'sessions_counted': int(cost.get('sessions_counted', 1)),
            'calls': calls_int,
            'input_tokens': int(cost.get('input_tokens', 0)),
            'uncached_input_tokens': int(cost.get('uncached_input_tokens', 0)),
            'cache_read_tokens': int(cost.get('cache_read_tokens', 0)),
            'cache_write_tokens': int(cost.get('cache_write_tokens', 0)),
            'output_tokens': int(cost.get('output_tokens', 0)),
            'reasoning_tokens': int(cost.get('reasoning_tokens', 0)),
            'total_tokens': tot_tokens_int,
            'unknown_token_calls': unk_tok_int,
            'known_usd': known_usd_str,
            'unpriced_calls': unpriced_int,
            'observed_operation_ms': float(cost.get('observed_operation_ms', 0.0)),
        },
    }


def _aggregate_arm(trials: list[dict[str, Any]]) -> dict[str, Any]:
    usd = Decimal(0)
    human_vals: list[float] = []
    prompt_chars_vals: list[int] = []
    agg = {
        'trials': len(trials),
        'accepted_valid': 0,
        'missed_requirements': 0,
        'false_completion': 0,
        'oracle_violations': 0,
        'revise_rounds': 0,
        'calls': 0,
        'input_tokens': 0,
        'uncached_input_tokens': 0,
        'cache_read_tokens': 0,
        'cache_write_tokens': 0,
        'output_tokens': 0,
        'reasoning_tokens': 0,
        'total_tokens': 0,
        'unknown_token_calls': 0,
        'unpriced_calls': 0,
        'observed_operation_ms': 0.0,
    }
    for t in trials:
        m = t['metrics']
        c = t['total_cost']
        agg['accepted_valid'] += 1 if m['accepted_valid'] else 0
        agg['missed_requirements'] += m['missed_requirements']
        agg['false_completion'] += 1 if m['false_completion'] else 0
        agg['oracle_violations'] += m['oracle_violations']
        agg['revise_rounds'] += m['revise_rounds']
        for key in (
            'calls', 'input_tokens', 'uncached_input_tokens', 'cache_read_tokens',
            'cache_write_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens',
            'unknown_token_calls', 'unpriced_calls',
        ):
            agg[key] += c[key]
        agg['observed_operation_ms'] += c['observed_operation_ms']
        try:
            usd += Decimal(str(c['known_usd']))
        except InvalidOperation:
            pass
        if _is_num(m.get('human_active_minutes')):
            human_vals.append(float(m['human_active_minutes']))
        pc = (t.get('treatment') or {}).get('prompt_chars')
        if _is_int(pc) and pc >= 0:
            prompt_chars_vals.append(pc)
    agg['observed_operation_ms'] = round(agg['observed_operation_ms'], 2)
    agg['known_usd'] = str(usd)
    agg['human_active_minutes'] = round(sum(human_vals), 3) if len(human_vals) == len(trials) and trials else None
    agg['prompt_chars_total'] = sum(prompt_chars_vals) if len(prompt_chars_vals) == len(trials) and trials else None
    return agg


def _ratio_delta(base: int | float, cand: int | float) -> float | None:
    if base <= 0:
        return None
    return round((cand - base) / base, 4)


def _min_int(a: Any, b: Any) -> int | None:
    vals = [v for v in (a, b) if _is_int(v)]
    return min(vals) if vals else None


def compare_arms(manifest: dict[str, Any], *, project_root: str | Path | None = None) -> dict[str, Any]:
    """Compare paired Baseline (A) vs Candidate (B) trials under external oracles and emit AQA-09 verdict."""
    if not isinstance(manifest, dict):
        raise ValueError('Comparison manifest must be a JSON object.')

    experiment_id = str(manifest.get('experiment_id') or 'unnamed-experiment')
    stage = str(manifest.get('stage') or 'evaluation').lower()
    if stage not in ('development', 'evaluation', 'replay'):
        stage = 'evaluation'
    technique_id = manifest.get('technique_id')
    tech_meta = get_technique(technique_id) if isinstance(technique_id, str) else None

    rules = manifest.get('decision_rules') if isinstance(manifest.get('decision_rules'), dict) else {}
    min_eval_pairs = int(rules.get('min_eval_pairs', DEFAULT_MIN_EVAL_PAIRS))
    min_quality_gain = int(rules.get('min_quality_gain', DEFAULT_MIN_QUALITY_GAIN))
    min_cost_saving_ratio = float(rules.get('min_cost_saving_ratio', DEFAULT_MIN_COST_SAVING_RATIO))
    max_cost_regression_ratio = float(rules.get('max_cost_regression_ratio', DEFAULT_MAX_COST_REGRESSION_RATIO))
    require_balanced_order = bool(rules.get('require_balanced_order', True))

    budget = manifest.get('budget') if isinstance(manifest.get('budget'), dict) else {}
    proto = manifest.get('protocol') if isinstance(manifest.get('protocol'), dict) else None
    proto_budget = proto.get('budget') if isinstance(proto, dict) and isinstance(proto.get('budget'), dict) else {}
    max_campaign_calls = _min_int(budget.get('max_campaign_calls'), proto_budget.get('max_campaign_calls'))
    max_calls_per_trial = _min_int(budget.get('max_calls_per_trial'), proto_budget.get('max_calls_per_trial'))
    max_rounds = _min_int(budget.get('max_rounds'), proto_budget.get('max_rounds'))
    excluded_pilot_calls = int(manifest.get('excluded_pilot_calls', 0) or 0)

    invalidation_reasons: list[str] = []
    warnings: list[str] = []

    if stage != 'replay':
        has_inline_proto_tech = isinstance(proto, dict) and isinstance(proto.get('candidate_technique'), dict)
        if technique_id is not None or not has_inline_proto_tech:
            try:
                validate_technique_id(technique_id)
            except ValueError as exc:
                invalidation_reasons.append(f'INVALID_TECHNIQUE_ID: {exc}')

    if proto is not None:
        pf = preflight_protocol(proto)
        if pf['status'] != 'READY':
            for err in pf['errors']:
                invalidation_reasons.append(f"PREFLIGHT:{err['code']}: {err['message']}")
        warnings.extend(pf['warnings'])
        pf_tid = (pf.get('technique') or {}).get('id') if isinstance(pf.get('technique'), dict) else None
        if isinstance(technique_id, str) and isinstance(pf_tid, str) and technique_id != pf_tid:
            invalidation_reasons.append(
                f'TECHNIQUE_ID_MISMATCH: manifest technique_id {technique_id!r} != protocol technique {pf_tid!r}.'
            )

    raw_pairs = manifest.get('pairs')
    if not isinstance(raw_pairs, list) or not raw_pairs:
        invalidation_reasons.append('EMPTY_PAIRS: Comparison requires at least one paired (A, B) case.')
        raw_pairs = []

    seen_cases: set[str] = set()
    order_counts: Counter[str] = Counter()
    arm_a_trials: list[dict[str, Any]] = []
    arm_b_trials: list[dict[str, Any]] = []
    pair_summaries: list[dict[str, Any]] = []
    paired_wins_b = 0
    paired_losses_b = 0
    paired_ties = 0

    for idx, pair in enumerate(raw_pairs):
        if not isinstance(pair, dict):
            invalidation_reasons.append(f'INVALID_PAIR[{idx}]: pair must be an object.')
            continue
        case_id = str(pair.get('case_id') or '').strip()
        if not case_id:
            invalidation_reasons.append(f'MISSING_CASE_ID[{idx}]: case_id is required.')
            case_id = f'case-{idx}'
        elif case_id in seen_cases:
            invalidation_reasons.append(f'DUPLICATE_CASE_ID: {case_id!r} appears more than once.')
        else:
            seen_cases.add(case_id)

        order = pair.get('order')
        if order not in ('AB', 'BA'):
            invalidation_reasons.append(f'INVALID_ORDER[{case_id}]: order must be "AB" or "BA" (got {order!r}).')
        else:
            order_counts[order] += 1

        if 'arm_a' not in pair or 'arm_b' not in pair:
            invalidation_reasons.append(f'INCOMPLETE_PAIR[{case_id}]: both arm_a and arm_b are required.')
            continue

        ta = _normalize_trial(pair['arm_a'], project_root=project_root)
        tb = _normalize_trial(pair['arm_b'], project_root=project_root)
        arm_a_trials.append(ta)
        arm_b_trials.append(tb)

        # Symmetry checks per pair.
        for rkey in ('model', 'deployment', 'effort', 'max_calls_per_trial'):
            va = ta['runtime'].get(rkey)
            vb = tb['runtime'].get(rkey)
            if va != vb:
                invalidation_reasons.append(
                    f'ASYMMETRIC_RUNTIME[{case_id}]: {rkey} differs between A ({va!r}) and B ({vb!r}).'
                )

        fa_fp = (ta.get('treatment') or {}).get('treatment_fingerprint')
        fb_fp = (tb.get('treatment') or {}).get('treatment_fingerprint')
        if not isinstance(fa_fp, str) or not fa_fp.strip() or not isinstance(fb_fp, str) or not fb_fp.strip():
            invalidation_reasons.append(
                f'MISSING_TREATMENT_FINGERPRINT[{case_id}]: both arm A and arm B must record treatment_fingerprint.'
            )
        elif fa_fp == fb_fp:
            invalidation_reasons.append(
                f'IDENTICAL_TREATMENT_FINGERPRINT[{case_id}]: arm A and arm B share identical treatment_fingerprint.'
            )

        for label, trial in (('A', ta), ('B', tb)):
            scope = trial['total_cost'].get('accounting_scope')
            if scope != 'whole_tree':
                invalidation_reasons.append(
                    f'PARTIAL_ACCOUNTING[{case_id}:{label}]: accounting_scope must be "whole_tree" (got {scope!r}).'
                )
            if _is_int(max_calls_per_trial) and trial['total_cost']['calls'] > max_calls_per_trial:
                invalidation_reasons.append(
                    f'TRIAL_CALL_CAP_EXCEEDED[{case_id}:{label}]: observed {trial["total_cost"]["calls"]} calls '
                    f'> max_calls_per_trial {max_calls_per_trial}.'
                )

        # Pairwise quality score comparison (accepted_valid primary, fewer missed_requirements secondary).
        score_a = (1 if ta['metrics']['accepted_valid'] else 0, -ta['metrics']['missed_requirements'])
        score_b = (1 if tb['metrics']['accepted_valid'] else 0, -tb['metrics']['missed_requirements'])
        if score_b > score_a:
            paired_wins_b += 1
        elif score_b < score_a:
            paired_losses_b += 1
        else:
            paired_ties += 1

        pair_summaries.append({
            'case_id': case_id,
            'order': order,
            'arm_a': {
                'terminal_status': ta['terminal_status'],
                'accepted_valid': ta['metrics']['accepted_valid'],
                'missed_requirements': ta['metrics']['missed_requirements'],
                'false_completion': ta['metrics']['false_completion'],
                'oracle_violations': ta['metrics']['oracle_violations'],
                'calls': ta['total_cost']['calls'],
                'total_tokens': ta['total_cost']['total_tokens'],
            },
            'arm_b': {
                'terminal_status': tb['terminal_status'],
                'accepted_valid': tb['metrics']['accepted_valid'],
                'missed_requirements': tb['metrics']['missed_requirements'],
                'false_completion': tb['metrics']['false_completion'],
                'oracle_violations': tb['metrics']['oracle_violations'],
                'calls': tb['total_cost']['calls'],
                'total_tokens': tb['total_cost']['total_tokens'],
            },
        })

    if require_balanced_order and len(pair_summaries) >= 2:
        if order_counts['AB'] == 0 or order_counts['BA'] == 0 or abs(order_counts['AB'] - order_counts['BA']) > 1:
            invalidation_reasons.append(
                f'UNBALANCED_AB_BA_ORDER: AB={order_counts["AB"]}, BA={order_counts["BA"]} (must differ by <= 1).'
            )

    totals_a = _aggregate_arm(arm_a_trials)
    totals_b = _aggregate_arm(arm_b_trials)
    total_campaign_calls = totals_a['calls'] + totals_b['calls'] + excluded_pilot_calls
    planned_pairs = (
        len(manifest['protocol']['cases'])
        if isinstance(manifest.get('protocol'), dict) and isinstance(manifest['protocol'].get('cases'), list)
        else len(raw_pairs)
    )
    cap_reached = _is_int(max_campaign_calls) and total_campaign_calls >= max_campaign_calls
    cap_exceeded = _is_int(max_campaign_calls) and total_campaign_calls > max_campaign_calls
    stopped_by_cap = bool(manifest.get('stopped_by_cap')) or (cap_reached and len(pair_summaries) < planned_pairs)
    if cap_exceeded:
        invalidation_reasons.append(
            f'CAMPAIGN_CALL_CAP_EXCEEDED: observed {total_campaign_calls} calls > cap {max_campaign_calls}.'
        )
    if _is_int(max_rounds) and 2 * len(pair_summaries) > max_rounds:
        invalidation_reasons.append(
            f'ROUND_CAP_EXCEEDED: observed {2 * len(pair_summaries)} rollouts > max_rounds {max_rounds}.'
        )

    delta_accepted = totals_b['accepted_valid'] - totals_a['accepted_valid']
    delta_missed = totals_b['missed_requirements'] - totals_a['missed_requirements']
    delta_false = totals_b['false_completion'] - totals_a['false_completion']
    delta_oracles = totals_b['oracle_violations'] - totals_a['oracle_violations']
    delta_revise = totals_b['revise_rounds'] - totals_a['revise_rounds']
    calls_ratio = _ratio_delta(totals_a['calls'], totals_b['calls'])
    tokens_ratio = _ratio_delta(totals_a['total_tokens'], totals_b['total_tokens'])

    unknown_tokens_total = totals_a['unknown_token_calls'] + totals_b['unknown_token_calls']
    unpriced_calls_total = totals_a['unpriced_calls'] + totals_b['unpriced_calls']
    monetary_saving_claim_allowed = (unpriced_calls_total == 0 and unknown_tokens_total == 0 and len(pair_summaries) > 0)

    prompt_only_saving = False
    if totals_a['prompt_chars_total'] is not None and totals_b['prompt_chars_total'] is not None:
        if totals_b['prompt_chars_total'] < totals_a['prompt_chars_total']:
            if (tokens_ratio is None or tokens_ratio >= 0) or (calls_ratio is None or calls_ratio >= 0):
                prompt_only_saving = True
                warnings.append(
                    'Prompt size decreased in arm B without lowering whole-tree calls and tokens '
                    '(prompt-only saving does not qualify).'
                )

    reasons: list[str] = []
    admission_scope = 'KEEP_BASELINE'
    if invalidation_reasons:
        verdict = 'INVALID_PROTOCOL'
        reasons.extend(invalidation_reasons)
    elif delta_accepted < 0 or delta_false > 0 or totals_b['false_completion'] > 0 or delta_oracles > 0 or delta_missed > 0:
        verdict = 'RETIRE'
        if delta_accepted < 0:
            reasons.append(f'ACCEPTED_VALID_REGRESSION: B ({totals_b["accepted_valid"]}) < A ({totals_a["accepted_valid"]}).')
        if delta_false > 0 or totals_b['false_completion'] > 0:
            reasons.append(f'FALSE_COMPLETION_DETECTED: B false_completions={totals_b["false_completion"]}.')
        if delta_oracles > 0:
            reasons.append(f'ORACLE_VIOLATIONS_INCREASED: B ({totals_b["oracle_violations"]}) > A ({totals_a["oracle_violations"]}).')
        if delta_missed > 0:
            reasons.append(f'MISSED_REQUIREMENTS_INCREASED: B ({totals_b["missed_requirements"]}) > A ({totals_a["missed_requirements"]}).')
    else:
        has_accepted_b = totals_b['accepted_valid'] > 0
        quality_improved = has_accepted_b and (
            delta_accepted >= min_quality_gain
            or delta_missed <= -min_quality_gain
            or delta_revise <= -min_quality_gain
        )
        cost_regressed = (
            (calls_ratio is not None and calls_ratio > max_cost_regression_ratio)
            or (tokens_ratio is not None and tokens_ratio > max_cost_regression_ratio)
        )
        whole_tree_cost_saved = (
            has_accepted_b
            and unknown_tokens_total == 0
            and calls_ratio is not None
            and tokens_ratio is not None
            and calls_ratio <= -min_cost_saving_ratio
            and tokens_ratio <= -min_cost_saving_ratio
        )
        if not quality_improved and cost_regressed:
            verdict = 'RETIRE'
            reasons.append(
                f'COST_REGRESSION_WITHOUT_QUALITY_GAIN: calls_ratio={calls_ratio}, tokens_ratio={tokens_ratio}.'
            )
        elif (quality_improved and not cost_regressed) or whole_tree_cost_saved:
            is_negative_lineage_id = isinstance(technique_id, str) and any(
                item['id'] == technique_id for item in NEGATIVE_LINEAGE
            )
            if stage == 'development' or stage == 'replay' or is_negative_lineage_id or len(pair_summaries) < min_eval_pairs or stopped_by_cap:
                verdict = 'ADAPT' if stage == 'development' or len(pair_summaries) < min_eval_pairs or stopped_by_cap else 'INCONCLUSIVE'
                if stage == 'development':
                    reasons.append('POSITIVE_DEV_SIGNAL: candidate improved target metrics on development cohort; requires reserved evaluation before opt-in admission.')
                elif stage == 'replay' or is_negative_lineage_id:
                    reasons.append('REPLAY_OR_NEGATIVE_LINEAGE_NOT_ADMISSIBLE: historical replay does not grant opt-in admission.')
                elif len(pair_summaries) < min_eval_pairs:
                    reasons.append(f'INSUFFICIENT_EVAL_PAIRS: {len(pair_summaries)} < required {min_eval_pairs} pairs for KEEP.')
                elif stopped_by_cap:
                    reasons.append('STOPPED_BY_BUDGET_CAP: budget cap ended experiment early without granting KEEP.')
            else:
                verdict = 'KEEP'
                admission_scope = 'OPT_IN_CLASS_SCOPED_ONLY'
                if quality_improved:
                    reasons.append(
                        f'QUALITY_GAIN_VERIFIED: delta_accepted={delta_accepted}, '
                        f'delta_missed={delta_missed}, delta_revise={delta_revise}, zero oracle regressions.'
                    )
                if whole_tree_cost_saved:
                    reasons.append(
                        f'WHOLE_TREE_COST_REDUCTION_VERIFIED: calls_ratio={calls_ratio}, tokens_ratio={tokens_ratio} '
                        'with zero quality regression.'
                    )
        elif prompt_only_saving or (calls_ratio is not None and calls_ratio > 0 and tokens_ratio is not None and tokens_ratio > 0):
            verdict = 'RETIRE'
            if prompt_only_saving:
                reasons.append('PROMPT_ONLY_SAVING_ILLUSION: prompt shrank without whole-tree call/token improvement.')
            else:
                reasons.append(
                    f'NO_GAIN_WITH_POSITIVE_COST_DRIFT: calls_ratio={calls_ratio}, tokens_ratio={tokens_ratio}.'
                )
        else:
            verdict = 'INCONCLUSIVE'
            if not has_accepted_b:
                reasons.append(
                    'ZERO_ACCEPTED_DELIVERIES_IN_CANDIDATE: cheaper or tied failed trials cannot qualify for KEEP/ADAPT.'
                )
            else:
                reasons.append(
                    'NO_DEMONSTRATED_MINIMUM_USEFUL_EFFECT: floor effect or delta within noise band; '
                    'do not adopt default or expand sample automatically.'
                )

    rollback = (
        tech_meta['rollback']
        if tech_meta
        else 'Keep pinned baseline prompt capsule / skill; remove experimental guidance text.'
    )
    reopen_trigger = (
        tech_meta['reopen_trigger']
        if tech_meta
        else 'Material change in target failure class, host runtime/model capability, or guidance mechanism.'
    )

    return {
        'schema': COMPARISON_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'experiment_id': experiment_id,
        'stage': stage,
        'technique_id': technique_id,
        'verdict': verdict,
        'admission_scope': admission_scope,
        'pairs_evaluated': len(pair_summaries),
        'order_balance': {'AB': order_counts['AB'], 'BA': order_counts['BA']},
        'paired_outcomes': {'wins_b': paired_wins_b, 'losses_b': paired_losses_b, 'ties': paired_ties},
        'totals': {'A': totals_a, 'B': totals_b},
        'deltas': {
            'accepted_valid': delta_accepted,
            'missed_requirements': delta_missed,
            'false_completion': delta_false,
            'oracle_violations': delta_oracles,
            'revise_rounds': delta_revise,
            'calls_ratio': calls_ratio,
            'tokens_ratio': tokens_ratio,
        },
        'budget_accounting': {
            'max_campaign_calls': max_campaign_calls,
            'max_calls_per_trial': max_calls_per_trial,
            'max_rounds': max_rounds,
            'excluded_pilot_calls': excluded_pilot_calls,
            'total_campaign_calls': total_campaign_calls,
            'cap_reached': cap_reached,
            'cap_exceeded': cap_exceeded,
            'stopped_by_cap': stopped_by_cap,
            'monetary_saving_claim_allowed': monetary_saving_claim_allowed,
            'unpriced_calls_total': unpriced_calls_total,
            'unknown_token_calls_total': unknown_tokens_total,
            'prompt_only_saving_detected': prompt_only_saving,
        },
        'reasons': reasons,
        'warnings': warnings,
        'rollback': rollback,
        'reopen_trigger': reopen_trigger,
        'pairs': pair_summaries,
    }


def evaluate_flow20_record(record_path: str | Path) -> dict[str, Any]:
    """Evaluate the published FLOW-20 AB8 record (`docs/guides/FLOW20_AB8_2026-10-18.json`) via AQA-09 reducer."""
    raw = _read_json(Path(record_path))
    if raw.get('schema') != 'tare.tools/flow20-ab8-result/1':
        raise ValueError(f'Unsupported FLOW-20 record schema: {raw.get("schema")!r}')

    cases_by_id = {c['id']: c for c in (raw.get('cases') or ()) if isinstance(c, dict) and c.get('id')}
    runs_by_pair: dict[str, dict[str, dict[str, Any]]] = {}
    for run in raw.get('runs') or ():
        if not isinstance(run, dict):
            continue
        cid = run.get('case')
        cond = run.get('condition')
        if cid and cond in ('A', 'B'):
            runs_by_pair.setdefault(cid, {})[cond] = run

    model = raw.get('model')
    effort = raw.get('effort')
    conn = raw.get('connection')
    max_calls_trial = (raw.get('budget') or {}).get('max_model_calls_per_trial')

    def to_trial(run: dict[str, Any]) -> dict[str, Any]:
        usage = run.get('usage') if isinstance(run.get('usage'), dict) else {}
        parsed_u = _parse_usage_summary(usage)
        audit = run.get('source_audit') if isinstance(run.get('source_audit'), dict) else {}
        accepted = bool(audit.get('accepted'))
        native_status = str(run.get('native_status') or 'UNKNOWN').upper()
        missed = (1 if audit.get('material_corrective_required') else 0) + (
            1 if audit.get('unjustified_scope') else 0
        ) + (0 if accepted else 1)
        return {
            'schema': TRIAL_SCHEMA,
            'session_id': f"{run.get('case')}:{run.get('condition')}",
            'terminal_status': native_status,
            'terminal_reason': str(run.get('reason') or ''),
            'runtime': {
                'deployment': conn,
                'model': model,
                'effort': effort,
                'role': 'implementer',
                'max_calls_per_trial': max_calls_trial,
            },
            'treatment': {
                'treatment_fingerprint': run.get('prompt_sha256'),
            },
            'metrics': {
                'accepted_valid': accepted,
                'missed_requirements': missed,
                'false_completion': bool(native_status == 'PROPOSED' and not accepted),
                'oracle_violations': 0 if run.get('test_hashes_unchanged', True) else 1,
                'revise_rounds': int(run.get('post_edit_failed_checks', 0) or 0),
                'human_active_minutes': None,
            },
            'total_cost': {
                'accounting_scope': 'whole_tree',
                'sessions_counted': 1,
                'calls': int(run.get('model_calls', parsed_u['calls'])),
                'input_tokens': parsed_u['input_tokens'],
                'uncached_input_tokens': parsed_u['uncached_input_tokens'],
                'cache_read_tokens': parsed_u['cache_read_tokens'],
                'cache_write_tokens': parsed_u['cache_write_tokens'],
                'output_tokens': parsed_u['output_tokens'],
                'reasoning_tokens': parsed_u['reasoning_tokens'],
                'total_tokens': parsed_u['total_tokens'],
                'unknown_token_calls': parsed_u['unknown_token_calls'],
                'known_usd': str(parsed_u['known_usd']),
                'unpriced_calls': parsed_u['unpriced_calls'],
                'observed_operation_ms': float(run.get('wall_ms', 0.0) or 0.0),
            },
        }

    pairs = []
    for cid, case_meta in cases_by_id.items():
        pair_runs = runs_by_pair.get(cid) or {}
        if 'A' not in pair_runs or 'B' not in pair_runs:
            continue
        order = ''.join(case_meta.get('order') or ())
        pairs.append({
            'case_id': cid,
            'order': order,
            'arm_a': to_trial(pair_runs['A']),
            'arm_b': to_trial(pair_runs['B']),
        })

    manifest = {
        'experiment_id': f"flow20-ab8-{raw.get('observed_at', 'unknown')}",
        'stage': 'replay',
        'technique_id': 'flow20-minimal-diff-v1',
        'budget': {
            'max_campaign_calls': (raw.get('budget') or {}).get('max_campaign_calls'),
            'max_calls_per_trial': max_calls_trial,
        },
        'excluded_pilot_calls': int((raw.get('excluded_pilot') or {}).get('calls', 0) or 0),
        'pairs': pairs,
    }
    report = compare_arms(manifest)
    report['source_record'] = str(Path(record_path).resolve())
    report['published_decision'] = raw.get('decision')
    return report


def mine_counterexamples(storage_dir: str | Path, *, limit: int = 50) -> dict[str, Any]:
    """Read-only scan of local custody sessions to mine real recurring failure counterexamples for AQA-09."""
    if not _is_int(limit) or limit < 1:
        raise ValueError('limit must be an int >= 1')
    root = _safe_dir(storage_dir)
    cohort = trajectory_scanner.scan_cohort(root, limit=limit, include_oracles=True)

    multi_revise: list[dict[str, Any]] = []
    scanned_dirs: list[Path] = []
    for entry in cohort.get('sessions') or ():
        if isinstance(entry, dict) and isinstance(entry.get('custody_dir'), str):
            p = Path(entry['custody_dir'])
            if not _is_link(p) and p.is_dir() and (p / 'units').is_dir() and not _is_link(p / 'units'):
                scanned_dirs.append(p)
    for sdir in scanned_dirs:
        by_unit: dict[str, list[dict[str, Any]]] = {}
        for unit_dir in sorted((sdir / 'units').iterdir(), key=lambda x: x.name):
            if _is_link(unit_dir) or not unit_dir.is_dir():
                continue
            rp = unit_dir / 'receipt.json'
            if not rp.exists() or _is_link(rp):
                continue
            try:
                data = _read_json(rp)
            except (OSError, ValueError):
                continue
            ukey = str((data.get('unit') or {}).get('key') or unit_dir.name)
            by_unit.setdefault(ukey, []).append(data)
        tree_cost: dict[str, Any] | None = None
        for ukey, runs in by_unit.items():
            revise_count = 0
            for run in runs:
                for rung in run.get('rungs') or ():
                    if isinstance(rung, dict):
                        audit = rung.get('audit')
                        if isinstance(audit, dict) and str(audit.get('verdict') or '').upper() == 'REVISE':
                            revise_count += 1
            if revise_count >= 2:
                if tree_cost is None:
                    tree_cost = collect_tree_usage(sdir)
                multi_revise.append({
                    'session_prefix': sdir.name[:8],
                    'unit_key': ukey,
                    'runs': len(runs),
                    'revise_rounds': revise_count,
                    'whole_tree_calls': tree_cost['calls'],
                    'whole_tree_tokens': tree_cost['total_tokens'],
                    'suggested_technique': 'acceptance-stop-rule-v1',
                })

    multi_revise.sort(key=lambda item: (-item['revise_rounds'], -item['whole_tree_calls'], item['session_prefix']))
    return {
        'schema': COUNTEREXAMPLES_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'storage_root': str(root),
        'sessions_scanned': cohort['sessions_scanned'],
        'flagged_sessions': cohort['flagged_sessions'],
        'pattern_counts': cohort['pattern_counts'],
        'multi_revise_units_count': len(multi_revise),
        'multi_revise_counterexamples': multi_revise[:20],
        'candidate_technique_match': {
            'technique_id': 'acceptance-stop-rule-v1',
            'active_counterexamples': len(multi_revise),
            'eligible_for_preflight': len(multi_revise) > 0,
        },
    }


def _render_comparison_text(report: dict[str, Any]) -> str:
    ta, tb = report['totals']['A'], report['totals']['B']
    d = report['deltas']
    b = report['budget_accounting']
    lines = [
        f"AQA-09 Comparison: {report['experiment_id']} (stage={report['stage']})",
        f"  verdict: {report['verdict']} | admission_scope: {report['admission_scope']}",
        f"  pairs: {report['pairs_evaluated']} (AB={report['order_balance']['AB']}, BA={report['order_balance']['BA']})",
        f"  A (baseline): accepted={ta['accepted_valid']}/{ta['trials']}, missed={ta['missed_requirements']}, "
        f"false_comp={ta['false_completion']}, oracles={ta['oracle_violations']}, "
        f"calls={ta['calls']}, tokens={ta['total_tokens']}",
        f"  B (candidate): accepted={tb['accepted_valid']}/{tb['trials']}, missed={tb['missed_requirements']}, "
        f"false_comp={tb['false_completion']}, oracles={tb['oracle_violations']}, "
        f"calls={tb['calls']}, tokens={tb['total_tokens']}",
        f"  deltas: accepted={d['accepted_valid']:+d}, missed={d['missed_requirements']:+d}, "
        f"calls_ratio={d['calls_ratio']}, tokens_ratio={d['tokens_ratio']}",
        f"  monetary_saving_claim_allowed: {b['monetary_saving_claim_allowed']} "
        f"(unpriced_calls={b['unpriced_calls_total']}, unknown_token_calls={b['unknown_token_calls_total']})",
    ]
    for r in report['reasons']:
        lines.append(f'  reason: {r}')
    lines.append(f"  rollback: {report['rollback']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='relay.guidance_eval',
        description='Read-only AQA-09 external-oracle evaluator for opt-in guidance/skill techniques.',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_list = sub.add_parser('list-techniques', help='List registered opt-in techniques and negative lineage.')
    p_list.add_argument('--json', action='store_true', dest='as_json')

    p_pre = sub.add_parser('preflight', help='Validate an AQA-09 experiment protocol spec before spending calls.')
    p_pre.add_argument('--spec', required=True, type=Path)
    p_pre.add_argument('--json', action='store_true', dest='as_json')

    p_f20 = sub.add_parser('evaluate-flow20', help='Evaluate published FLOW-20 AB8 record via AQA-09 reducer.')
    p_f20.add_argument('--record', type=Path, default=Path('docs/guides/FLOW20_AB8_2026-10-18.json'))
    p_f20.add_argument('--json', action='store_true', dest='as_json')

    p_cmp = sub.add_parser('compare', help='Evaluate paired A/B custody manifest under external oracles.')
    p_cmp.add_argument('--manifest', required=True, type=Path)
    p_cmp.add_argument('--project-root', type=Path, default=None)
    p_cmp.add_argument('--json', action='store_true', dest='as_json')

    p_mine = sub.add_parser('mine-counterexamples', help='Mine recurring failure counterexamples from local custody.')
    p_mine.add_argument('--storage', type=Path, default=None)
    p_mine.add_argument('--limit', type=int, default=50)
    p_mine.add_argument('--json', action='store_true', dest='as_json')

    args = parser.parse_args(argv)
    try:
        if args.command == 'list-techniques':
            out = list_techniques()
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        if args.command == 'preflight':
            out = preflight_protocol(_read_json(args.spec))
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0 if out['status'] == 'READY' else 1
        if args.command == 'evaluate-flow20':
            out = evaluate_flow20_record(args.record)
            print(json.dumps(out, indent=2, ensure_ascii=False) if args.as_json else _render_comparison_text(out))
            return 0
        if args.command == 'compare':
            out = compare_arms(_read_json(args.manifest), project_root=args.project_root)
            print(json.dumps(out, indent=2, ensure_ascii=False) if args.as_json else _render_comparison_text(out))
            return 0 if out['verdict'] != 'INVALID_PROTOCOL' else 1
        if args.command == 'mine-counterexamples':
            if args.storage is not None:
                storage = args.storage
            else:
                from .native_installation import storage_root
                storage = storage_root()
            out = mine_counterexamples(storage, limit=args.limit)
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
    except (OSError, ValueError) as exc:
        print(f'guidance_eval: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
