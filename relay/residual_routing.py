"""Deterministic clear-case delegation routing with bounded decision model only on the ambiguous residual (DEC-05).

Design invariants:
- Advice grants NO tool, repository, or execution authority (`authority_granted=False`, `effects_authorized=False`).
- Explicit user pins (`--implementer` / role pins), explicit coordinator route choices, `critical` units,
  retry escalations, auditor independence, and live availability/refusal gates are NEVER overridden.
- Deterministic Arm B handles clear cases at zero decision-model calls.
- Bounded Arm C invokes a decision model (`local_judge` opportunistically when already loaded & idle, or
  hosted `jev-1.14.0` with exact checkpoint verification) ONLY when Arm B classifies the dispatch as
  `RESIDUAL_AMBIGUOUS`, always exposing an explicit `abstain_insufficient_context` option plus calibrated
  confidence (`min_confidence`) and margin (`min_margin`) floors that fall back cleanly to Arm B.
- Choice is frozen for the turn/unit (never switched mid-tool-loop); rollback is instant via
  `TARE_RESIDUAL_ROUTING=off` or `tare residual-routing policy --mode off --initial-mode off`.
- Qualification harness compares Arm A (incumbent) vs Arm B (deterministic clear-case) vs Arm C (B + Choice
  on residual only). Per DEC-05 promotion criteria, C must strictly beat B — beating only A does not justify
  adding a decision model.
"""
from __future__ import annotations

import argparse
import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable

DECISION_SCHEMA = 'tare.tools/residual-routing-decision/1'
POLICY_SCHEMA = 'tare.tools/residual-routing-policy/1'
EVAL_SCHEMA = 'tare.tools/residual-routing-eval/1'

VALID_MODES = ('off', 'shadow', 'residual')
DEFAULT_INITIAL_MODE = 'residual'
DEFAULT_UNIT_MODE = 'shadow'
DEFAULT_MIN_CONFIDENCE = 0.60
DEFAULT_MIN_MARGIN = 0.15
DEFAULT_HOSTED_USD_PER_1M_INPUT = 0.15
ABSTAIN_OPTION = 'abstain_insufficient_context'
MAX_STATE_BYTES = 8 * 1024

_CLASS_ORDER = ('cheap', 'middling', 'frontier')

# High-risk / complex architectural cues that clearly require the strongest eligible class without spending a JEV call.
_HIGH_RISK_RE = re.compile(
    r'\b('
    r'security|vulnerabilit(?:y|ies)|cve|exploit|sandbox|confinement|permission(?:s)?|consent|'
    r'auth(?:entication|orization)?|oauth|credential(?:s)?|cryptograph\w*|'
    r'deadlock|race condition|concurrency|atomicity|migration|schema migration|'
    r'architecture|architectural|cross-repo|multi-repo|protocol|invariants?|fail-closed'
    r')\b',
    re.IGNORECASE,
)

# Bounded trivial / routine cues eligible for zero-token fast-path to the cheapest class ONLY when scope is tiny.
_TRIVIAL_CUE_RE = re.compile(
    r'\b('
    r'typo|typos|spelling|rename|formatting|format|lint|whitespace|docstring|comment(?:s)?|'
    r'explain|what does|what is|summarize|list files|status|help|hello|hi|ping|'
    r'corrigir typo|ortografia|explica|o que faz|resumo|renomear|formatar'
    r')\b',
    re.IGNORECASE,
)

# Complexity / multi-step cues that disqualify the trivial fast-path even on short prompts.
_NON_TRIVIAL_RE = re.compile(
    r'\b('
    r'refactor|redesign|debug|investigate|failing tests?|broken|regression|performance|optimize|'
    r'implement|add feature|integrate|pipeline|workflow|async|thread|lock|retry|fallback|'
    r'complex|subtle|tricky|multiple files|across'
    r')\b',
    re.IGNORECASE,
)

_FILE_PATH_RE = re.compile(
    r'(?<![A-Za-z0-9_./-])(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,10}(?![A-Za-z0-9_.-])'
)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _is_real_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _storage_root(storage_root=None) -> Path:
    if storage_root is not None:
        return Path(storage_root)
    from .native_installation import storage_root as _default_storage
    return _default_storage()


def policy_path(storage_root=None) -> Path:
    return _storage_root(storage_root) / 'residual-routing.json'


def _validate_mode(value: str, label: str) -> str:
    norm = str(value or '').strip().lower()
    if norm not in VALID_MODES:
        raise ValueError(f'{label} must be one of {", ".join(VALID_MODES)} (got {value!r}).')
    return norm


def _validate_threshold(value: Any, label: str) -> float:
    if not _is_real_number(value) or not (0.0 <= float(value) <= 1.0):
        raise ValueError(f'{label} must be a finite number in [0.0, 1.0] (got {value!r}).')
    return round(float(value), 4)


def get_residual_policy(*, storage_root=None) -> dict[str, Any]:
    """Return effective DEC-05 residual routing policy (stored settings + TARE_RESIDUAL_ROUTING env override)."""
    cfg: dict[str, Any] = {
        'schema': POLICY_SCHEMA,
        'initial_mode': DEFAULT_INITIAL_MODE,
        'unit_mode': DEFAULT_UNIT_MODE,
        'min_confidence': DEFAULT_MIN_CONFIDENCE,
        'min_margin': DEFAULT_MIN_MARGIN,
        'source': 'default',
        'env_override': None,
    }
    p = policy_path(storage_root)
    if p.is_file() and not p.is_symlink():
        try:
            saved = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, dict):
            if saved.get('initial_mode') in VALID_MODES:
                cfg['initial_mode'] = saved['initial_mode']
                cfg['source'] = 'stored'
            if saved.get('unit_mode') in VALID_MODES:
                cfg['unit_mode'] = saved['unit_mode']
                cfg['source'] = 'stored'
            if _is_real_number(saved.get('min_confidence')) and 0.0 <= float(saved['min_confidence']) <= 1.0:
                cfg['min_confidence'] = round(float(saved['min_confidence']), 4)
            if _is_real_number(saved.get('min_margin')) and 0.0 <= float(saved['min_margin']) <= 1.0:
                cfg['min_margin'] = round(float(saved['min_margin']), 4)

    env_val = os.environ.get('TARE_RESIDUAL_ROUTING', '').strip().lower()
    if env_val in VALID_MODES:
        cfg['initial_mode'] = env_val
        cfg['unit_mode'] = env_val
        cfg['env_override'] = env_val
        cfg['source'] = 'env'
    return cfg


def set_residual_policy(
    *,
    unit_mode: str | None = None,
    initial_mode: str | None = None,
    min_confidence: float | None = None,
    min_margin: float | None = None,
    reset: bool = False,
    storage_root=None,
) -> dict[str, Any]:
    """Persist or reset DEC-05 residual routing policy under user storage (never inside a project repo)."""
    p = policy_path(storage_root)
    if reset:
        if p.exists() and not p.is_symlink():
            p.unlink()
        return get_residual_policy(storage_root=storage_root)

    cur = get_residual_policy(storage_root=storage_root)
    # Read raw stored values if env override is active so we don't accidentally persist the env override.
    stored_initial = cur['initial_mode'] if cur['source'] != 'env' else DEFAULT_INITIAL_MODE
    stored_unit = cur['unit_mode'] if cur['source'] != 'env' else DEFAULT_UNIT_MODE
    if p.is_file() and not p.is_symlink():
        try:
            raw = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                if raw.get('initial_mode') in VALID_MODES:
                    stored_initial = raw['initial_mode']
                if raw.get('unit_mode') in VALID_MODES:
                    stored_unit = raw['unit_mode']
        except (OSError, ValueError):
            pass

    payload = {
        'schema': POLICY_SCHEMA,
        'initial_mode': _validate_mode(initial_mode, 'initial_mode') if initial_mode is not None else stored_initial,
        'unit_mode': _validate_mode(unit_mode, 'unit_mode') if unit_mode is not None else stored_unit,
        'min_confidence': _validate_threshold(min_confidence, 'min_confidence') if min_confidence is not None else cur['min_confidence'],
        'min_margin': _validate_threshold(min_margin, 'min_margin') if min_margin is not None else cur['min_margin'],
        'updated_at': _now_iso(),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
    os.replace(tmp, p)
    return get_residual_policy(storage_root=storage_root)


def _extract_prompt_signals(text: str, *, target_paths: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    raw = text if isinstance(text, str) else ''
    stripped = raw.strip()
    mentioned_files = sorted(set(_FILE_PATH_RE.findall(stripped)))
    explicit_paths = sorted({str(p).strip() for p in (target_paths or ()) if str(p).strip()})
    file_count = max(len(mentioned_files), len(explicit_paths))
    high_risk_hits = sorted({m.group(0).lower() for m in _HIGH_RISK_RE.finditer(stripped)})
    trivial_hits = sorted({m.group(0).lower() for m in _TRIVIAL_CUE_RE.finditer(stripped)})
    non_trivial_hits = sorted({m.group(0).lower() for m in _NON_TRIVIAL_RE.finditer(stripped)})
    line_count = len([ln for ln in stripped.splitlines() if ln.strip()])
    return {
        'char_len': len(stripped),
        'line_count': line_count,
        'file_count': file_count,
        'high_risk_hits': high_risk_hits[:6],
        'trivial_hits': trivial_hits[:6],
        'non_trivial_hits': non_trivial_hits[:6],
    }


def _safe_signals(signals: dict[str, Any]) -> dict[str, Any]:
    """Strip any matched prompt substrings so raw request text can never leak into persisted receipts."""
    return {
        'char_len': int(signals.get('char_len') or 0),
        'line_count': int(signals.get('line_count') or 0),
        'file_count': int(signals.get('file_count') or 0),
        'has_high_risk_cue': bool(signals.get('high_risk_hits')),
        'has_trivial_cue': bool(signals.get('trivial_hits')),
        'has_non_trivial_cue': bool(signals.get('non_trivial_hits')),
    }


def _guaranteed_tier_for_class(tier_classes: dict[int, set[str]], target_class: str) -> int | None:
    """Find the earliest eligible tier where EVERY eligible route guarantees `target_class`.

    Because `turn_engine.choose(tiers, selected)` selects the first available route inside the chosen
    tier, a mixed tier (e.g. `[cheap, frontier]` or `[unknown, frontier]`) cannot guarantee the target
    class and must NOT be returned as a clear deterministic fast-path match.
    """
    if target_class not in _CLASS_ORDER:
        return None
    for tier in sorted(tier_classes):
        raw_classes = tier_classes.get(tier) or set()
        if raw_classes and all(c == target_class for c in raw_classes):
            return tier
    return None


def classify_initial_request(
    eligible_tiers: dict[int, list[str]],
    tier_classes: dict[int, set[str]],
    text: str,
) -> dict[str, Any]:
    """Arm B deterministic clear-case classifier for `turn_engine.initial_choice`.

    Never assumes tier index implies intelligence when tiers carry no `model_signals` classes (opaque custom lists),
    and never treats a mixed-class tier as a clear deterministic match unless every eligible route in the chosen
    tier guarantees the target class.
    """
    ordered_tiers = sorted(eligible_tiers)
    if not ordered_tiers:
        return {
            'classification': 'NO_ELIGIBLE_TIERS',
            'selected_tier': None,
            'reason': 'no_eligible_tiers',
            'classified_tiers': False,
            'signals': _extract_prompt_signals(text),
        }
    earliest = ordered_tiers[0]
    signals = _extract_prompt_signals(text)

    if len(ordered_tiers) == 1:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'selected_tier': earliest,
            'reason': 'single_eligible_tier',
            'classified_tiers': False,
            'signals': signals,
        }
    if not isinstance(text, str) or not text.strip():
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'selected_tier': earliest,
            'reason': 'no_request',
            'classified_tiers': False,
            'signals': signals,
        }

    # Check whether eligible tiers carry recognized model_signals classes spanning >= 2 distinct tiers.
    known_per_tier = {t: {c for c in tier_classes.get(t, set()) if c in _CLASS_ORDER} for t in ordered_tiers}
    distinct_classes = {c for cs in known_per_tier.values() for c in cs}
    tier_signatures = {frozenset(cs) for cs in known_per_tier.values() if cs}
    classified = len(distinct_classes) >= 2 and len(tier_signatures) >= 2

    if not classified:
        return {
            'classification': 'RESIDUAL_AMBIGUOUS',
            'selected_tier': earliest,
            'reason': 'opaque_custom_tiers',
            'ambiguity_reasons': ['opaque_custom_tiers'],
            'classified_tiers': False,
            'signals': signals,
        }

    # Clear high-risk / security / architecture / deep multi-file prompt -> earliest tier guaranteeing
    # the strongest configured class (0 JEV calls). If only mixed tiers contain that class, fall through
    # to RESIDUAL_AMBIGUOUS instead of risking choose() picking a weaker route inside a mixed tier.
    if (
        signals['high_risk_hits']
        or signals['file_count'] >= 4
        or (signals['char_len'] >= 1200 and signals['line_count'] >= 6)
    ):
        desired_high = max(distinct_classes, key=_CLASS_ORDER.index)
        top_tier = _guaranteed_tier_for_class(tier_classes, desired_high)
        if top_tier is not None:
            return {
                'classification': 'CLEAR_DETERMINISTIC',
                'selected_tier': top_tier,
                'reason': 'clear_high_risk_or_broad_scope',
                'classified_tiers': True,
                'signals': signals,
            }
        return {
            'classification': 'RESIDUAL_AMBIGUOUS',
            'selected_tier': earliest,
            'reason': 'mixed_tier_cannot_guarantee_class',
            'ambiguity_reasons': ['mixed_tier_cannot_guarantee_class'],
            'classified_tiers': True,
            'signals': signals,
        }

    # Clear tiny trivial/explanation/typo request -> earliest tier guaranteeing the cheapest configured class.
    if (
        signals['char_len'] <= 140
        and signals['line_count'] <= 2
        and signals['file_count'] <= 1
        and signals['trivial_hits']
        and not signals['non_trivial_hits']
    ):
        desired_low = min(distinct_classes, key=_CLASS_ORDER.index)
        low_tier = _guaranteed_tier_for_class(tier_classes, desired_low)
        if low_tier is not None:
            return {
                'classification': 'CLEAR_DETERMINISTIC',
                'selected_tier': low_tier,
                'reason': 'clear_trivial_bounded_request',
                'classified_tiers': True,
                'signals': signals,
            }
        return {
            'classification': 'RESIDUAL_AMBIGUOUS',
            'selected_tier': earliest,
            'reason': 'mixed_tier_cannot_guarantee_class',
            'ambiguity_reasons': ['mixed_tier_cannot_guarantee_class'],
            'classified_tiers': True,
            'signals': signals,
        }

    return {
        'classification': 'RESIDUAL_AMBIGUOUS',
        'selected_tier': earliest,
        'reason': 'borderline_task_scope',
        'ambiguity_reasons': ['borderline_task_scope'],
        'classified_tiers': True,
        'signals': signals,
    }


def classify_unit_delegation(
    unit_context: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Arm B deterministic clear-case classifier for implementer unit delegation (`work_units.routes`)."""
    instruction = str(unit_context.get('instruction') or unit_context.get('summary') or '')
    target_paths = list(unit_context.get('target_paths') or ())
    signals = _extract_prompt_signals(instruction, target_paths=target_paths)
    needs = unit_context.get('needs')
    work_type = unit_context.get('work_type')
    parts = unit_context.get('parts') or ()
    critical = bool(unit_context.get('critical'))
    retry = bool(unit_context.get('retry'))
    skill_floor = unit_context.get('skill_min_model_class')

    if not candidates:
        return {
            'classification': 'NO_ELIGIBLE_CANDIDATES',
            'arm_b_route': None,
            'arm_b_class': None,
            'reason': 'no_eligible_candidates',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    top = candidates[0]
    top_route = top['route']
    top_class = top.get('model_class')

    if unit_context.get('has_explicit_pin') or unit_context.get('has_explicit_chosen'):
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': top_route,
            'arm_b_class': top_class,
            'reason': 'explicit_pin_or_choice',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }
    if len(candidates) == 1:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': top_route,
            'arm_b_class': top_class,
            'reason': 'single_eligible_candidate',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }
    if critical:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': top_route,
            'arm_b_class': top_class,
            'reason': 'critical_requires_best',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }
    if retry:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': top_route,
            'arm_b_class': top_class,
            'reason': 'retry_escalation_ladder',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }
    if needs == 'frontier' or skill_floor == 'frontier':
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': top_route,
            'arm_b_class': top_class,
            'reason': 'frontier_floor_explicit',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Group eligible candidates by distinct recognized model class (preserving owner/surplus order within each class).
    by_class: dict[str, dict[str, Any]] = {}
    for cand in candidates:
        cls = cand.get('model_class')
        if cls in _CLASS_ORDER and cls not in by_class:
            by_class[cls] = cand

    if len(by_class) < 2:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': top_route,
            'arm_b_class': top_class,
            'reason': 'single_distinct_model_class',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Respect any computed skill_min_model_class floor across every branch (never return arm_b below floor).
    floor_idx = _CLASS_ORDER.index(skill_floor) if skill_floor in _CLASS_ORDER else 0
    eligible_floor_classes = [cls for cls in _CLASS_ORDER[floor_idx:] if cls in by_class]
    top_below_floor = (
        floor_idx > 0
        and bool(eligible_floor_classes)
        and (top_class not in _CLASS_ORDER or _CLASS_ORDER.index(top_class) < floor_idx)
    )
    floor_top = by_class[eligible_floor_classes[0]] if top_below_floor else top
    floor_top_route = floor_top['route']
    floor_top_class = floor_top.get('model_class')

    # Clear high-risk / broad-scope unit where deterministic Arm B can already choose frontier cleanly.
    broad_or_risky = bool(signals['high_risk_hits']) or signals['file_count'] >= 5
    if needs is None and broad_or_risky and 'frontier' in by_class:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': by_class['frontier']['route'],
            'arm_b_class': 'frontier',
            'reason': 'clear_high_risk_or_broad_scope',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Clear trivial tiny unit with no risk/complexity cues -> cheap class cleanly at 0 calls.
    if (
        needs in (None, 'cheap')
        and skill_floor in (None, 'cheap')
        and signals['char_len'] <= 140
        and signals['file_count'] <= 1
        and signals['trivial_hits']
        and not signals['high_risk_hits']
        and not signals['non_trivial_hits']
        and 'cheap' in by_class
    ):
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': by_class['cheap']['route'],
            'arm_b_class': 'cheap',
            'reason': 'clear_trivial_bounded_unit',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Check if measured custody delivery stats clearly dominate (n >= 5, accept >= 0.90, rework margin >= 0.20).
    top_n = int(floor_top.get('measured_n') or 0)
    top_acc = floor_top.get('measured_accept_rate')
    top_rew = floor_top.get('measured_rework_rate')
    other_with_stats = [
        c for cls, c in by_class.items()
        if cls != floor_top_class and int(c.get('measured_n') or 0) >= 5 and c.get('measured_rework_rate') is not None
    ]
    if (
        top_n >= 5
        and _is_real_number(top_acc) and float(top_acc) >= 0.90
        and _is_real_number(top_rew)
        and other_with_stats
        and all(float(c['measured_rework_rate']) - float(top_rew) >= 0.20 for c in other_with_stats)
    ):
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': floor_top_route,
            'arm_b_class': floor_top_class,
            'reason': 'measured_delivery_dominates',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Detect concrete residual ambiguity reasons rather than calling a decision model blindly.
    ambiguity_reasons: list[str] = []
    if needs is None:
        ambiguity_reasons.append('needs_missing_or_uncalibrated')
    if needs == 'cheap' and broad_or_risky:
        ambiguity_reasons.append('cheap_hint_vs_broad_or_risky_scope')
    if needs == 'cheap' and signals['non_trivial_hits'] and signals['file_count'] >= 2:
        ambiguity_reasons.append('cheap_hint_vs_non_trivial_multi_file')
    if parts and len({p.get('kind') for p in parts if p.get('kind')}) >= 2 and len({p.get('needs') for p in parts if p.get('needs')}) >= 2:
        ambiguity_reasons.append('mixed_parts_ambiguous_complexity')

    # Check whether multiple classes are tied at the top short_distance (e.g., middling + frontier both meet needs='middling').
    if not ambiguity_reasons and needs in ('cheap', 'middling') and signals['file_count'] >= 3 and signals['non_trivial_hits']:
        ambiguity_reasons.append('multi_class_tradeoff_on_mid_scope')

    if not ambiguity_reasons:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': floor_top_route,
            'arm_b_class': floor_top_class,
            'reason': 'clear_needs_class_match',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Build bounded class-representative options (at most 3 classes, never below skill_floor).
    reps: dict[str, dict[str, Any]] = {}
    for cls in _CLASS_ORDER[floor_idx:]:
        if cls in by_class:
            reps[f'class_{cls}'] = by_class[cls]

    if len(reps) < 2:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_route': floor_top_route,
            'arm_b_class': floor_top_class,
            'reason': 'skill_floor_leaves_single_class',
            'ambiguity_reasons': [],
            'option_representatives': {},
            'signals': signals,
        }

    # Arm B conservative default when cheap hint conflicts with broad/risky scope -> middling if available, else floor_top.
    arm_b_route = floor_top_route
    arm_b_class = floor_top_class
    if 'cheap_hint_vs_broad_or_risky_scope' in ambiguity_reasons and 'middling' in by_class and _CLASS_ORDER.index('middling') >= floor_idx:
        arm_b_route = by_class['middling']['route']
        arm_b_class = 'middling'

    return {
        'classification': 'RESIDUAL_AMBIGUOUS',
        'arm_b_route': arm_b_route,
        'arm_b_class': arm_b_class,
        'reason': ambiguity_reasons[0],
        'ambiguity_reasons': ambiguity_reasons,
        'option_representatives': reps,
        'signals': signals,
        'work_type': work_type,
    }


def _validate_probabilities(answer: Any, option_keys: set[str]) -> tuple[bool, str | None, dict[str, float] | None]:
    if not isinstance(answer, dict):
        return False, None, None
    probabilities = answer.get('probabilities')
    choice = answer.get('choice')
    if not isinstance(probabilities, dict) or set(probabilities) != option_keys:
        return False, None, None
    if not all(_is_real_number(p) and 0.0 <= float(p) <= 1.0 for p in probabilities.values()):
        return False, None, None
    total = sum(float(p) for p in probabilities.values())
    if abs(total - 1.0) > 0.01:
        return False, None, None
    if choice not in option_keys:
        return False, None, None
    floats = {k: float(v) for k, v in probabilities.items()}
    if floats[choice] != max(floats.values()):
        return False, None, None
    return True, choice, floats


def assess_residual_options(
    *,
    state_text: str,
    options: dict[str, str],
    question: str,
    default_key: str,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    min_margin: float = DEFAULT_MIN_MARGIN,
    allow_abstain: bool = True,
    resident_local_only: bool = False,
    timeout_s: int = 3,
    hosted_usd_per_1m_input: float | None = DEFAULT_HOSTED_USD_PER_1M_INPUT,
    assess_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one bounded residual decision call with explicit abstain + confidence/margin floors."""
    from . import turn_engine as _engine

    opts = dict(options)
    if allow_abstain and ABSTAIN_OPTION not in opts:
        opts[ABSTAIN_OPTION] = (
            'Insufficient context or genuinely uncertain tradeoff; abstain and keep the deterministic baseline route.'
        )

    request = {'state': state_text, 'options': opts, 'question': question}
    result: dict[str, Any] = {
        'selected_key': default_key,
        'source': 'policy',
        'reason': 'jev_unavailable',
        'jev_model': None,
        'input_tokens': None,
        'cost_usd': None,
        'confidence': None,
        'margin': None,
        'probabilities': None,
        'raw_choice': None,
        'abstained': False,
        'called': False,
        'latency_ms': None,
    }

    max_bytes = getattr(_engine, 'INITIAL_JEV_BYTES', MAX_STATE_BYTES)
    if len(json.dumps(request, ensure_ascii=False).encode('utf-8')) > max_bytes:
        result['reason'] = 'input_bound'
        return result

    started = time.monotonic()
    try:
        if assess_fn is not None:
            result['called'] = True
            answer = assess_fn(request)
            source_name = 'hosted_jev'
        else:
            from .environment import decides
            if os.environ.get('TARE_JEV_SHADOW', '').lower() == 'off' or not decides(
                'local_judge' if resident_local_only else 'jev'
            ):
                result['reason'] = 'jev_disabled'
                return result
            endpoint = _engine.local_judge() if resident_local_only else None
            key = None if resident_local_only else _engine.jev_key()
            if not endpoint and not key:
                result['reason'] = 'jev_unavailable'
                return result
            result['called'] = True
            if endpoint:
                from compute_plane.ninfer_litjev import assess as local_assess
                answer = local_assess(request, url=endpoint, model=_engine.LOCAL_JUDGE, timeout=timeout_s)
                source_name = 'local_judge'
            else:
                from compute_plane.jev_choice_worker import assess as hosted_assess
                answer = hosted_assess(request, key=key, timeout=timeout_s, model=_engine.HOSTED_JEV_MODEL)
                if (answer.get('model_identity') or {}).get('model') != _engine.HOSTED_JEV_MODEL:
                    raise ValueError('ASSESSMENT_CHECKPOINT_CHANGED')
                source_name = 'hosted_jev'
    except Exception:
        result['reason'] = 'jev_failed'
        result['latency_ms'] = round((time.monotonic() - started) * 1000.0, 2)
        return result

    result['latency_ms'] = round((time.monotonic() - started) * 1000.0, 2)
    model = (answer.get('model_identity') or {}).get('model') if isinstance(answer, dict) else None
    tokens = (answer.get('usage') or {}).get('input_tokens') if isinstance(answer, dict) else None
    result['jev_model'] = model[:120] if isinstance(model, str) else None
    result['input_tokens'] = tokens if type(tokens) is int and tokens >= 0 else None
    if source_name == 'hosted_jev' and result['input_tokens'] is not None and hosted_usd_per_1m_input is not None:
        try:
            usd = (Decimal(result['input_tokens']) * Decimal(str(hosted_usd_per_1m_input))) / Decimal('1000000')
            result['cost_usd'] = str(usd)
        except (InvalidOperation, ValueError):
            result['cost_usd'] = None

    ok, choice, probs = _validate_probabilities(answer, set(opts))
    if not ok or choice is None or probs is None:
        result['reason'] = 'invalid_or_abstained'
        return result

    result['probabilities'] = {k: round(v, 4) for k, v in probs.items()}
    result['raw_choice'] = choice

    if choice == ABSTAIN_OPTION:
        result['abstained'] = True
        result['reason'] = 'abstained_explicit'
        result['confidence'] = round(probs[choice], 4)
        return result

    top_prob = probs[choice]
    other_probs = [v for k, v in probs.items() if k != choice]
    second_prob = max(other_probs) if other_probs else 0.0
    margin = top_prob - second_prob
    result['confidence'] = round(top_prob, 4)
    result['margin'] = round(margin, 4)

    if top_prob < min_confidence:
        result['abstained'] = True
        result['reason'] = 'abstained_low_confidence'
        return result
    if margin < min_margin:
        result['abstained'] = True
        result['reason'] = 'abstained_low_margin'
        return result

    result['selected_key'] = choice
    result['source'] = source_name
    result['reason'] = 'tier_advice'
    return result


def decide_initial_tier(
    eligible_tiers: dict[int, list[str]],
    tier_descriptions: dict[int, list[dict[str, Any]]],
    tier_classes: dict[int, set[str]],
    text: str,
    *,
    resident_local_only: bool = False,
    policy_override: dict[str, Any] | None = None,
    assess_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """DEC-05 decision wrapper for `turn_engine.initial_choice`.

    Returns dict with: selected_tier, source, reason, jev_model, input_tokens, residual_receipt.
    """
    pol = policy_override or get_residual_policy()
    mode = pol.get('initial_mode', DEFAULT_INITIAL_MODE)
    ordered = sorted(eligible_tiers)
    earliest = ordered[0]

    options = {f'tier_{t}': json.dumps(tier_descriptions[t], ensure_ascii=False) for t in ordered}
    question = (
        'Choose the first suitable tier in the owner policy for the full task. Use the configured model '
        'identities and profile evidence, not the tier number as a quality score. Routes within a tier '
        'are alternatives in owner order. Prefer the earliest suitable tier; advice grants no tool authority.'
    )

    if mode == 'off':
        # Rollback mode: deterministic earliest tier, zero JEV calls.
        return {
            'selected_tier': earliest,
            'source': 'policy',
            'reason': 'residual_routing_off',
            'jev_model': None,
            'input_tokens': None,
            'residual_receipt': {
                'schema': DECISION_SCHEMA,
                'surface': 'initial_choice',
                'authority_granted': False,
                'effects_authorized': False,
                'mode': 'off',
                'classification': 'DISABLED',
                'decision_source': 'policy',
                'reason': 'residual_routing_off',
                'selected_tier': earliest,
                'called_model': False,
            },
        }

    arm_b = classify_initial_request(eligible_tiers, tier_classes, text)
    if arm_b['classification'] == 'CLEAR_DETERMINISTIC':
        selected_tier = arm_b['selected_tier']
        # Preserve exact legacy source='policy' for single_eligible_tier / no_request.
        legacy_policy_reasons = {'single_eligible_tier', 'no_request'}
        src = 'policy' if arm_b['reason'] in legacy_policy_reasons else 'deterministic_clear'
        return {
            'selected_tier': selected_tier,
            'source': src,
            'reason': arm_b['reason'],
            'jev_model': None,
            'input_tokens': None,
            'residual_receipt': {
                'schema': DECISION_SCHEMA,
                'surface': 'initial_choice',
                'authority_granted': False,
                'effects_authorized': False,
                'mode': mode,
                'classification': 'CLEAR_DETERMINISTIC',
                'decision_source': src,
                'reason': arm_b['reason'],
                'selected_tier': selected_tier,
                'called_model': False,
                'signals': _safe_signals(arm_b['signals']),
            },
        }

    # Residual ambiguous: invoke bounded decision model. Include explicit abstain option on classified tiers
    # (opaque custom tiers keep exact tier_N option set for strict backward compatibility with custom policy lists).
    allow_abstain = bool(arm_b.get('classified_tiers'))
    assessed = assess_residual_options(
        state_text=text,
        options=options,
        question=question,
        default_key=f'tier_{arm_b["selected_tier"]}',
        min_confidence=float(pol.get('min_confidence', DEFAULT_MIN_CONFIDENCE)),
        min_margin=float(pol.get('min_margin', DEFAULT_MIN_MARGIN)),
        allow_abstain=allow_abstain,
        resident_local_only=resident_local_only,
        assess_fn=assess_fn,
    )
    suggested_tier = int(assessed['selected_key'].removeprefix('tier_'))
    final_tier = arm_b['selected_tier'] if mode == 'shadow' else suggested_tier
    final_source = 'policy' if mode == 'shadow' else assessed['source']
    final_reason = f"shadow:{assessed['reason']}" if mode == 'shadow' else assessed['reason']

    return {
        'selected_tier': final_tier,
        'source': final_source,
        'reason': final_reason,
        'jev_model': assessed['jev_model'],
        'input_tokens': assessed['input_tokens'],
        'residual_receipt': {
            'schema': DECISION_SCHEMA,
            'surface': 'initial_choice',
            'authority_granted': False,
            'effects_authorized': False,
            'mode': mode,
            'classification': 'RESIDUAL_AMBIGUOUS',
            'ambiguity_reasons': arm_b.get('ambiguity_reasons', []),
            'decision_source': final_source,
            'reason': final_reason,
            'arm_b_tier': arm_b['selected_tier'],
            'suggested_tier': suggested_tier,
            'selected_tier': final_tier,
            'called_model': assessed['called'],
            'abstained': assessed['abstained'],
            'confidence': assessed['confidence'],
            'margin': assessed['margin'],
            'jev_model': assessed['jev_model'],
            'input_tokens': assessed['input_tokens'],
            'cost_usd': assessed['cost_usd'],
            'signals': _safe_signals(arm_b['signals']),
        },
    }


def evaluate_unit_delegation(
    unit_context: dict[str, Any],
    candidates: list[dict[str, Any]],
    *,
    resident_local_only: bool = False,
    policy_override: dict[str, Any] | None = None,
    assess_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """DEC-05 decision wrapper for implementer unit delegation (`work_units.routes`).

    In `shadow` mode (default), records classification & ambiguity receipt at ZERO model calls without
    reordering candidates. In opt-in `residual` mode, invokes bounded JEV/local_judge ONLY on
    `RESIDUAL_AMBIGUOUS` with explicit abstain + confidence/margin floors and returns preferred_class.
    """
    pol = policy_override or get_residual_policy()
    mode = pol.get('unit_mode', DEFAULT_UNIT_MODE)
    if mode == 'off':
        return {
            'schema': DECISION_SCHEMA,
            'surface': 'work_unit',
            'authority_granted': False,
            'effects_authorized': False,
            'mode': 'off',
            'classification': 'DISABLED',
            'decision_source': 'policy',
            'reason': 'residual_routing_off',
            'preferred_class': None,
            'apply_preference': False,
            'called_model': False,
        }

    arm_b = classify_unit_delegation(unit_context, candidates)
    skill_floor = unit_context.get('skill_min_model_class')
    floor_idx = _CLASS_ORDER.index(skill_floor) if skill_floor in _CLASS_ORDER else 0
    if arm_b['classification'] != 'RESIDUAL_AMBIGUOUS':
        arm_b_cls = arm_b['arm_b_class']
        respects_floor = arm_b_cls not in _CLASS_ORDER or _CLASS_ORDER.index(arm_b_cls) >= floor_idx
        return {
            'schema': DECISION_SCHEMA,
            'surface': 'work_unit',
            'authority_granted': False,
            'effects_authorized': False,
            'mode': mode,
            'classification': arm_b['classification'],
            'decision_source': 'deterministic_clear',
            'reason': arm_b['reason'],
            'arm_b_route': arm_b['arm_b_route'],
            'arm_b_class': arm_b_cls,
            'preferred_class': arm_b_cls if (mode == 'residual' and respects_floor) else None,
            'apply_preference': bool(
                mode == 'residual'
                and respects_floor
                and arm_b['reason'] == 'clear_high_risk_or_broad_scope'
            ),
            'called_model': False,
            'signals': _safe_signals(arm_b['signals']),
        }

    # In shadow mode, never spend tokens automatically; record exact residual trigger for qualification & observability.
    if mode == 'shadow':
        return {
            'schema': DECISION_SCHEMA,
            'surface': 'work_unit',
            'authority_granted': False,
            'effects_authorized': False,
            'mode': 'shadow',
            'classification': 'RESIDUAL_AMBIGUOUS',
            'ambiguity_reasons': arm_b['ambiguity_reasons'],
            'decision_source': 'shadow_observed',
            'reason': 'shadow_residual_recorded',
            'arm_b_route': arm_b['arm_b_route'],
            'arm_b_class': arm_b['arm_b_class'],
            'candidate_classes': sorted(arm_b['option_representatives'].keys()),
            'preferred_class': None,
            'apply_preference': False,
            'called_model': False,
            'signals': _safe_signals(arm_b['signals']),
        }

    # Opt-in `residual` active mode: bounded JEV/local_judge call ONLY over the distinct class representatives.
    reps = arm_b['option_representatives']
    options: dict[str, str] = {}
    for opt_key, cand in reps.items():
        safe_desc = {
            'class': cand.get('model_class'),
            'route': cand.get('route'),
            'model': cand.get('model'),
            'surplus_lapsing': bool(cand.get('surplus_lapsing')),
        }
        if cand.get('measured_n'):
            safe_desc['measured_n'] = cand['measured_n']
            safe_desc['measured_accept_rate'] = cand.get('measured_accept_rate')
            safe_desc['measured_rework_rate'] = cand.get('measured_rework_rate')
        options[opt_key] = json.dumps(safe_desc, ensure_ascii=False)

    default_cls = arm_b['arm_b_class'] if f'class_{arm_b["arm_b_class"]}' in options else next(iter(options)).removeprefix('class_')
    default_key = f'class_{default_cls}'
    state_payload = json.dumps({
        'task': str(unit_context.get('instruction') or unit_context.get('summary') or '')[:2400],
        'needs_hint': unit_context.get('needs'),
        'work_type': unit_context.get('work_type'),
        'target_file_count': len(unit_context.get('target_paths') or ()),
        'ambiguity_reasons': arm_b['ambiguity_reasons'],
    }, ensure_ascii=False)
    question = (
        'Choose the lowest-cost implementer model class that can complete this unit cleanly without '
        'triggering expensive audit rework, or abstain_insufficient_context to keep the deterministic baseline. '
        'Advice grants no tool or approval authority.'
    )

    assessed = assess_residual_options(
        state_text=state_payload,
        options=options,
        question=question,
        default_key=default_key,
        min_confidence=float(pol.get('min_confidence', DEFAULT_MIN_CONFIDENCE)),
        min_margin=float(pol.get('min_margin', DEFAULT_MIN_MARGIN)),
        allow_abstain=True,
        resident_local_only=resident_local_only,
        assess_fn=assess_fn,
    )
    chosen_class = assessed['selected_key'].removeprefix('class_')
    applied = assessed['source'] in ('hosted_jev', 'local_judge') and not assessed['abstained']
    if chosen_class in _CLASS_ORDER and _CLASS_ORDER.index(chosen_class) < floor_idx:
        chosen_class = default_cls
        applied = False
    return {
        'schema': DECISION_SCHEMA,
        'surface': 'work_unit',
        'authority_granted': False,
        'effects_authorized': False,
        'mode': 'residual',
        'classification': 'RESIDUAL_AMBIGUOUS',
        'ambiguity_reasons': arm_b['ambiguity_reasons'],
        'decision_source': assessed['source'] if applied else 'abstained_fallback_b',
        'reason': assessed['reason'],
        'arm_b_route': arm_b['arm_b_route'],
        'arm_b_class': default_cls,
        'preferred_class': chosen_class if applied else default_cls,
        'apply_preference': applied or (default_cls != candidates[0].get('model_class')),
        'called_model': assessed['called'],
        'abstained': assessed['abstained'],
        'confidence': assessed['confidence'],
        'margin': assessed['margin'],
        'jev_model': assessed['jev_model'],
        'input_tokens': assessed['input_tokens'],
        'cost_usd': assessed['cost_usd'],
        'signals': _safe_signals(arm_b['signals']),
    }


# ---------------------------------------------------------------------------
# DEC-05 Offline & Live A vs B vs C Qualification Harness over Custody
# ---------------------------------------------------------------------------

def _infer_model_class(deployment: dict[str, Any] | None) -> str | None:
    if not isinstance(deployment, dict):
        return None
    try:
        from .model_signals import klass
        found = (klass(deployment) or {}).get('class')
        if found in _CLASS_ORDER:
            return found
    except Exception:
        pass
    model = str((deployment.get('native_profile') or {}).get('model') or deployment.get('id') or '').lower()
    if any(tok in model for tok in ('27b', 'swift27b', 'qwen', 'mini', 'haiku', 'flash', 'nano', 'local', 'slop')):
        return 'cheap'
    if any(tok in model for tok in ('sonnet', 'gpt-6-luna', 'astra', 'medium')):
        return 'middling'
    if any(tok in model for tok in ('opus', 'fable', 'sol', 'pro', 'frontier')):
        return 'frontier'
    return None


_VALID_EVALUATED_REASONS = frozenset({
    'tier_advice',
    'abstained_explicit',
    'abstained_low_confidence',
    'abstained_low_margin',
})


def _extract_known_usd(usage: dict[str, Any] | None, outcome: dict[str, Any] | None) -> tuple[str | None, bool]:
    """Return `(known_usd_or_None, cost_is_complete)`.

    Never treats a partial sum (when `unpriced_or_partial_calls > 0` or `cost.complete is False`) as complete.
    """
    unpriced = 0
    if isinstance(usage, dict):
        raw_unpriced = usage.get('unpriced_or_partial_calls')
        if type(raw_unpriced) is int and raw_unpriced > 0:
            unpriced = raw_unpriced
        elif isinstance(usage.get('calls'), list):
            unpriced = sum(
                1 for c in usage['calls']
                if isinstance(c, dict) and isinstance(c.get('cost'), dict) and c['cost'].get('complete') is False
            )

    for src in (usage, outcome):
        if not isinstance(src, dict):
            continue
        kcost = src.get('known_cost_by_currency')
        if isinstance(kcost, dict) and kcost.get('USD') is not None:
            try:
                val = Decimal(str(kcost['USD']))
                if val >= 0:
                    return str(val), (unpriced == 0)
            except (InvalidOperation, ValueError):
                pass
        cost = src.get('cost')
        if isinstance(cost, dict) and cost.get('currency') == 'USD' and cost.get('known_amount') is not None:
            try:
                val = Decimal(str(cost['known_amount']))
                if val >= 0:
                    complete_flag = cost.get('complete')
                    return str(val), (unpriced == 0 and complete_flag is not False)
            except (InvalidOperation, ValueError):
                pass
    return None, False


def mine_custody_tasks(custody_root: str | Path, *, limit: int = 200) -> list[dict[str, Any]]:
    """Read-only, symlink-safe extraction of real implementer sessions from custody for DEC-05 A/B/C qualification."""
    root = Path(custody_root)
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f'Custody root directory not found or symlink refused: {root}')

    sessions_dir = root / 'agent-sessions'
    search_root = sessions_dir if (sessions_dir.is_dir() and not sessions_dir.is_symlink()) else root
    session_dirs: list[Path] = []
    for child in sorted(search_root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if (child / 'native-agent.json').is_file() and not (child / 'native-agent.json').is_symlink():
            session_dirs.append(child)
    # Most recent first when capping by limit, then sorted temporally below for deterministic dev/holdout split.
    session_dirs.sort(key=lambda p: (p / 'native-agent.json').stat().st_mtime, reverse=True)
    session_dirs = session_dirs[:max(1, int(limit))]

    tasks: list[dict[str, Any]] = []
    for cd in session_dirs:
        na_p = cd / 'native-agent.json'
        out_p = cd / 'outcome.json'
        if not na_p.is_file() or na_p.is_symlink():
            continue
        try:
            na = json.loads(na_p.read_text(encoding='utf-8'))
            out = json.loads(out_p.read_text(encoding='utf-8')) if out_p.is_file() and not out_p.is_symlink() else {}
            usg = json.loads((cd / 'usage.json').read_text(encoding='utf-8')) if (cd / 'usage.json').is_file() else {}
        except (OSError, ValueError):
            continue
        cfg = na.get('config') or {}
        role = cfg.get('role') or na.get('role') or 'unknown'
        if role != 'implementer':
            continue
        instruction = str(na.get('instruction') or '').strip()
        if not instruction:
            continue
        dep = na.get('deployment') or {}
        obs_class = _infer_model_class(dep)
        review_paths: list[str] = []
        rev_dir = cd / 'review'
        if rev_dir.is_dir() and not rev_dir.is_symlink():
            for rf in sorted(rev_dir.glob('*.json'))[:40]:
                if rf.is_symlink():
                    continue
                try:
                    rv = json.loads(rf.read_text(encoding='utf-8'))
                    if isinstance(rv, dict) and isinstance(rv.get('path'), str):
                        review_paths.append(rv['path'])
                except (OSError, ValueError):
                    continue
        status = str(out.get('status') or 'UNKNOWN')
        reason = str(out.get('reason') or '')
        calls = out.get('model_calls') if type(out.get('model_calls')) is int else None
        elapsed_ms = out.get('elapsed_from_preparation_ms') if _is_real_number(out.get('elapsed_from_preparation_ms')) else None
        known_usd, known_cost_complete = _extract_known_usd(usg, out)
        # Observed failure/rework indicator grounded strictly in custody outcome (never synthetic).
        failed_or_rework = status in ('BLOCKED', 'RECONCILIATION_REQUIRED') or (
            status == 'PROPOSED' and calls is not None and calls >= 25
        )
        created_at = str(na.get('deadline_utc') or '') or datetime.datetime.fromtimestamp(
            na_p.stat().st_mtime, tz=datetime.timezone.utc
        ).isoformat(timespec='seconds')
        tasks.append({
            'task_id': str(na.get('session_id') or cd.name),
            'created_at': created_at,
            'instruction': instruction[:3000],
            'observed_route': dep.get('id'),
            'observed_model': (dep.get('native_profile') or {}).get('model'),
            'observed_model_class': obs_class,
            'target_paths': sorted(set(review_paths)),
            'outcome_status': status,
            'outcome_reason': reason[:120],
            'model_calls': calls,
            'elapsed_ms': elapsed_ms,
            'known_cost_usd': known_usd,
            'known_cost_complete': known_cost_complete,
            'failed_or_rework': failed_or_rework,
            'needs_hint': None,
            'critical': False,
        })

    # Stable temporal ordering for reproducible dev/holdout split.
    tasks.sort(key=lambda t: (t['created_at'], t['task_id']))
    return tasks


def _standard_eval_tiers() -> tuple[dict[int, list[str]], dict[int, list[dict[str, Any]]], dict[int, set[str]]]:
    eligible = {0: ['local-cheap'], 1: ['hosted-middling'], 2: ['hosted-frontier']}
    descs = {
        0: [{'route': 'local-cheap', 'model': 'swift27b', 'class': 'cheap',
             'note': 'Local 27B open model: routine edits, small 1-2 file fixes, simple explanations.'}],
        1: [{'route': 'hosted-middling', 'model': 'sonnet-mid', 'class': 'middling',
             'note': 'Middling hosted model: moderate multi-file changes, debugging, unfamiliar code.'}],
        2: [{'route': 'hosted-frontier', 'model': 'frontier-strong', 'class': 'frontier',
             'note': 'Frontier model: complex refactors, security/gates, concurrency, architecture.'}],
    }
    classes = {0: {'cheap'}, 1: {'middling'}, 2: {'frontier'}}
    return eligible, descs, classes


def _tier_to_class(tier: int) -> str:
    return _CLASS_ORDER[min(max(tier, 0), len(_CLASS_ORDER) - 1)]


def _score_arm_choice(chosen_class: str, task: dict[str, Any]) -> dict[str, Any]:
    """Evaluate one arm's chosen class strictly against observed outcomes (never invents counterfactual labels).

    - When paired outcomes (`observed_outcomes_by_class`) contain `chosen_class`, records exact `observed_accepted`.
    - When only single-arm observational custody exists, records `observed_accepted` ONLY if `chosen_class`
      matches `observed_model_class`; otherwise marks `counterfactual_unobserved=True` and exposes directional
      escalation/over-escalation diagnostics without crediting unproven counterfactual success.
    - Any escalation above `'cheap'` (`'middling'` or `'frontier'`) on a clean cheap task counts as
      `over_escalated_clean_cheap=True`.
    """
    obs_cls = task.get('observed_model_class')
    failed = bool(task.get('failed_or_rework'))
    status = str(task.get('outcome_status') or '').upper()
    c_idx = _CLASS_ORDER.index(chosen_class) if chosen_class in _CLASS_ORDER else 0

    paired = task.get('observed_outcomes_by_class')
    observed_accepted: bool | None = None
    counterfactual_unobserved = False
    if isinstance(paired, dict) and chosen_class in paired:
        raw_out = str(paired[chosen_class]).upper()
        observed_accepted = raw_out in ('ACCEPTED', 'PROPOSED', 'PASS', 'OK')
    elif obs_cls in _CLASS_ORDER:
        if chosen_class == obs_cls:
            if status in ('PROPOSED', 'ACCEPTED') and not failed:
                observed_accepted = True
            elif failed or status in ('BLOCKED', 'RECONCILIATION_REQUIRED', 'FAILED'):
                observed_accepted = False
        else:
            counterfactual_unobserved = True

    cheap_observed_failed = (obs_cls == 'cheap' and failed) or (
        isinstance(paired, dict)
        and 'cheap' in paired
        and str(paired['cheap']).upper() in ('FAILED', 'BLOCKED', 'RECONCILIATION_REQUIRED', 'REWORK')
    )
    cheap_observed_clean = (obs_cls == 'cheap' and status in ('PROPOSED', 'ACCEPTED') and not failed) or (
        isinstance(paired, dict)
        and 'cheap' in paired
        and str(paired['cheap']).upper() in ('ACCEPTED', 'PROPOSED', 'PASS', 'OK')
    )

    escalated_observed_cheap_failure: bool | None = (c_idx >= 1) if cheap_observed_failed else None
    over_escalated_clean_cheap: bool | None = (c_idx > 0) if cheap_observed_clean else None
    return {
        'chosen_class': chosen_class,
        'observed_accepted': observed_accepted,
        'counterfactual_unobserved': counterfactual_unobserved,
        'escalated_observed_cheap_failure': escalated_observed_cheap_failure,
        'over_escalated_clean_cheap': over_escalated_clean_cheap,
    }


def _aggregate_arm(rows: list[dict[str, Any]], *, arm_name: str) -> dict[str, Any]:
    n = len(rows)
    calls = sum(1 for r in rows if r['decision_called'])
    assessment_failures = sum(1 for r in rows if r.get('assessment_failed'))
    evaluated_calls = sum(1 for r in rows if r['decision_called'] and not r.get('assessment_failed'))
    abstains = sum(1 for r in rows if r['abstained'])
    total_jev_tokens = sum(int(r['input_tokens'] or 0) for r in rows)
    unknown_cost_calls = sum(1 for r in rows if r['decision_called'] and r.get('decision_cost_usd') is None)
    decision_cost_complete = (unknown_cost_calls == 0)
    total_jev_usd = sum(
        (Decimal(r['decision_cost_usd']) for r in rows if r.get('decision_cost_usd') is not None),
        Decimal('0'),
    )
    latencies = sorted(float(r['latency_ms']) for r in rows if _is_real_number(r.get('latency_ms')))
    p95_ms = latencies[min(len(latencies) - 1, int(0.95 * (len(latencies) - 1)))] if latencies else 0.0

    obs_rows = [r for r in rows if r.get('observed_accepted') is not None]
    obs_acc = sum(1 for r in obs_rows if r['observed_accepted'])
    obs_acc_rate = round(obs_acc / len(obs_rows), 4) if obs_rows else None
    counterfactual_unobserved = sum(1 for r in rows if r.get('counterfactual_unobserved'))

    fail_cases = [r for r in rows if r.get('escalated_observed_cheap_failure') is not None]
    fail_escalated = sum(1 for r in fail_cases if r['escalated_observed_cheap_failure'])
    clean_cheap = [r for r in rows if r.get('over_escalated_clean_cheap') is not None]
    over_esc = sum(1 for r in clean_cheap if r['over_escalated_clean_cheap'])

    class_dist = {cls: sum(1 for r in rows if r['chosen_class'] == cls) for cls in _CLASS_ORDER}
    fail_esc_rate = round(fail_escalated / len(fail_cases), 4) if fail_cases else None
    over_esc_rate = round(over_esc / len(clean_cheap), 4) if clean_cheap else None

    # Grounded score is computed ONLY when every evaluated task has an observed outcome for the chosen class
    # (never invented from unobserved counterfactuals).
    grounded_score: float | None = None
    if n > 0 and counterfactual_unobserved == 0 and len(obs_rows) == n and obs_acc_rate is not None:
        grounded_score = round(obs_acc_rate - 0.5 * (over_esc_rate or 0.0), 4)

    return {
        'arm': arm_name,
        'tasks': n,
        'decision_calls': calls,
        'evaluated_decision_calls': evaluated_calls,
        'assessment_failures': assessment_failures,
        'decision_call_rate': round(calls / n, 4) if n else 0.0,
        'abstentions': abstains,
        'abstention_rate_on_calls': round(abstains / evaluated_calls, 4) if evaluated_calls else 0.0,
        'decision_input_tokens': total_jev_tokens,
        'decision_cost_usd': str(total_jev_usd) if decision_cost_complete else None,
        'decision_cost_known_usd': str(total_jev_usd),
        'decision_cost_complete': decision_cost_complete,
        'unknown_decision_cost_calls': unknown_cost_calls,
        'decision_latency_p95_ms': round(p95_ms, 2),
        'class_distribution': class_dist,
        'observed_outcome_cases': len(obs_rows),
        'observed_accepted_cases': obs_acc,
        'observed_acceptance_rate': obs_acc_rate,
        'counterfactual_unobserved_cases': counterfactual_unobserved,
        'observed_cheap_failure_cases': len(fail_cases),
        'observed_cheap_failures_escalated': fail_escalated,
        'observed_cheap_failure_escalation_rate': fail_esc_rate,
        'observed_clean_cheap_cases': len(clean_cheap),
        'over_escalated_clean_cheap': over_esc,
        'over_escalation_rate': over_esc_rate,
        'grounded_score': grounded_score,
    }


def evaluate_residual_routing(
    custody_root: str | Path | None = None,
    *,
    tasks: list[dict[str, Any]] | None = None,
    limit: int = 200,
    live_jev: bool = False,
    max_spend_usd: float | None = None,
    hosted_usd_per_1m_input: float | None = DEFAULT_HOSTED_USD_PER_1M_INPUT,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    min_margin: float = DEFAULT_MIN_MARGIN,
    assess_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare Arm A (incumbent) vs Arm B (deterministic) vs Arm C (B + Choice on residual only) per DEC-05.

    - Offline by default (`live_jev=False` and `assess_fn=None`): runs Arm A & Arm B deterministically and
      marks Arm C residual calls as `offline_unexecuted` unless `assess_fn` or `live_jev=True` is supplied.
    - When `live_jev=True`: invokes real hosted `jev-1.14.0` (exact checkpoint check) on Arm A (every task)
      and Arm C (ONLY residual tasks). Optional `max_spend_usd` reserves a conservative pre-call bound before
      every uncached call so actual spend cannot knowingly exceed the cap.
    """
    if max_spend_usd is not None and (not _is_real_number(max_spend_usd) or float(max_spend_usd) < 0):
        raise ValueError('--max-spend-usd must be a non-negative finite number.')
    _validate_threshold(min_confidence, 'min_confidence')
    _validate_threshold(min_margin, 'min_margin')

    if tasks is None:
        if custody_root is None:
            custody_root = _storage_root()
        mined = mine_custody_tasks(custody_root, limit=limit)
    else:
        mined = list(tasks)

    eligible, descs, classes = _standard_eval_tiers()
    options_all = {f'tier_{t}': json.dumps(descs[t], ensure_ascii=False) for t in sorted(eligible)}
    question = (
        'Choose the lowest-cost tier that can complete this software task cleanly without audit rework, '
        'or abstain_insufficient_context to keep the deterministic baseline.'
    )

    # Split 60% dev / 40% holdout deterministically by temporal order.
    split_idx = max(1, int(len(mined) * 0.6)) if len(mined) >= 5 else 0
    for idx, t in enumerate(mined):
        t = dict(t)
        t['split'] = 'dev' if idx < split_idx else 'holdout'
        mined[idx] = t

    spend_reserved = Decimal('0')
    observed_spend_usd = Decimal('0')
    unknown_live_cost_calls = 0
    budget_cap = Decimal(str(max_spend_usd)) if max_spend_usd is not None else None
    budget_stopped = False
    budget_stop_reason: str | None = None
    live_cache: dict[str, dict[str, Any]] = {}

    def _call_decision_model(task_id: str, state_text: str, *, allow_abstain: bool, default_tier: int) -> dict[str, Any]:
        nonlocal spend_reserved, observed_spend_usd, unknown_live_cost_calls, budget_stopped, budget_stop_reason
        if not live_jev and assess_fn is None:
            return {
                'selected_key': f'tier_{default_tier}',
                'source': 'offline_unexecuted',
                'reason': 'offline_mode_no_live_jev',
                'called': False,
                'abstained': False,
                'input_tokens': 0,
                'cost_usd': None,
                'latency_ms': None,
                'confidence': None,
                'margin': None,
                'assessment_failed': False,
            }
        if budget_cap is not None and budget_stopped:
            return {
                'selected_key': f'tier_{default_tier}',
                'source': 'policy',
                'reason': budget_stop_reason or 'max_spend_usd_reached',
                'called': False,
                'abstained': True,
                'input_tokens': 0,
                'cost_usd': None,
                'latency_ms': None,
                'confidence': None,
                'margin': None,
                'assessment_failed': False,
            }
        cache_key = hashlib.sha256(f'{task_id}:{allow_abstain}:{state_text}'.encode('utf-8')).hexdigest()
        if cache_key in live_cache:
            return dict(live_cache[cache_key])

        reserved_usd: Decimal | None = None
        if budget_cap is not None:
            if (
                hosted_usd_per_1m_input is None
                or not _is_real_number(hosted_usd_per_1m_input)
                or float(hosted_usd_per_1m_input) < 0
            ):
                budget_stopped = True
                budget_stop_reason = 'max_spend_usd_unbounded_tariff'
                return {
                    'selected_key': f'tier_{default_tier}',
                    'source': 'policy',
                    'reason': budget_stop_reason,
                    'called': False,
                    'abstained': True,
                    'input_tokens': 0,
                    'cost_usd': None,
                    'latency_ms': None,
                    'confidence': None,
                    'margin': None,
                    'assessment_failed': False,
                }
            opts_preview = dict(options_all)
            if allow_abstain and ABSTAIN_OPTION not in opts_preview:
                opts_preview[ABSTAIN_OPTION] = (
                    'Insufficient context or genuinely uncertain tradeoff; abstain and keep the deterministic baseline route.'
                )
            req_bytes = len(
                json.dumps({'state': state_text, 'options': opts_preview, 'question': question}, ensure_ascii=False).encode('utf-8')
            )
            # True byte-level BPE upper bound (1 token per UTF-8 byte + 512 framing tokens) enforced BEFORE dispatch.
            est_tokens = max(1, req_bytes) + 512
            reserved_usd = (Decimal(est_tokens) * Decimal(str(hosted_usd_per_1m_input))) / Decimal('1000000')
            if spend_reserved + reserved_usd > budget_cap:
                budget_stopped = True
                budget_stop_reason = 'max_spend_usd_reached'
                return {
                    'selected_key': f'tier_{default_tier}',
                    'source': 'policy',
                    'reason': budget_stop_reason,
                    'called': False,
                    'abstained': True,
                    'input_tokens': 0,
                    'cost_usd': None,
                    'latency_ms': None,
                    'confidence': None,
                    'margin': None,
                    'assessment_failed': False,
                }

        res = assess_residual_options(
            state_text=state_text,
            options=options_all,
            question=question,
            default_key=f'tier_{default_tier}',
            min_confidence=min_confidence,
            min_margin=min_margin,
            allow_abstain=allow_abstain,
            resident_local_only=False,
            timeout_s=10,
            hosted_usd_per_1m_input=hosted_usd_per_1m_input,
            assess_fn=assess_fn,
        )
        res = dict(res)
        res['assessment_failed'] = res.get('reason') not in _VALID_EVALUATED_REASONS
        if res.get('cost_usd') is not None:
            actual_usd = Decimal(res['cost_usd'])
            observed_spend_usd += actual_usd
            spend_reserved += actual_usd
        elif res.get('called'):
            unknown_live_cost_calls += 1
            if budget_cap is not None and reserved_usd is not None:
                spend_reserved += reserved_usd
        live_cache[cache_key] = dict(res)
        return res

    arm_a_rows: list[dict[str, Any]] = []
    arm_b_rows: list[dict[str, Any]] = []
    arm_c_rows: list[dict[str, Any]] = []
    per_task_records: list[dict[str, Any]] = []

    priced_complete_tasks = sum(
        1 for t in mined
        if t.get('known_cost_usd') is not None and t.get('known_cost_complete', True) is True
    )
    partial_cost_tasks = sum(
        1 for t in mined
        if t.get('known_cost_usd') is not None and t.get('known_cost_complete', True) is False
    )
    unpriced_tasks = len(mined) - priced_complete_tasks - partial_cost_tasks
    monetary_comparison_available = bool(mined) and priced_complete_tasks == len(mined)

    for task in mined:
        text = str(task.get('instruction') or '')
        tid = str(task.get('task_id') or '')
        split = task['split']
        # Arm B: deterministic clear-case rules (0 model calls).
        b_cls = classify_initial_request(eligible, classes, text)
        is_residual = b_cls['classification'] == 'RESIDUAL_AMBIGUOUS'
        b_tier = int(b_cls['selected_tier'] if b_cls['selected_tier'] is not None else 0)
        b_class = _tier_to_class(b_tier)
        b_score = _score_arm_choice(b_class, task)
        arm_b_rows.append({
            'task_id': tid,
            'split': split,
            'is_residual': is_residual,
            'decision_called': False,
            'assessment_failed': False,
            'abstained': False,
            'input_tokens': 0,
            'decision_cost_usd': '0',
            'latency_ms': 0.0,
            **b_score,
        })

        # Arm A (incumbent initial_choice): calls decision model unconditionally on every multi-tier task (no abstain).
        if live_jev or assess_fn is not None:
            a_res = _call_decision_model(tid, text, allow_abstain=False, default_tier=0)
            a_tier = int(a_res['selected_key'].removeprefix('tier_'))
            a_called = bool(a_res['called'])
            a_failed = bool(a_res.get('assessment_failed'))
            a_cost = a_res.get('cost_usd')
            a_tokens = a_res.get('input_tokens') or 0
            a_lat = a_res.get('latency_ms')
        else:
            a_tier = 0
            a_called = False
            a_failed = False
            a_cost = None
            a_tokens = 0
            a_lat = None
        a_class = _tier_to_class(a_tier)
        a_score = _score_arm_choice(a_class, task)
        arm_a_rows.append({
            'task_id': tid,
            'split': split,
            'is_residual': is_residual,
            'decision_called': a_called,
            'assessment_failed': a_failed,
            'abstained': False,
            'input_tokens': a_tokens,
            'decision_cost_usd': a_cost,
            'latency_ms': a_lat,
            **a_score,
        })

        # Arm C (DEC-05: Arm B on clear cases, bounded JEV with abstain + floors ONLY on RESIDUAL_AMBIGUOUS).
        if not is_residual:
            c_tier = b_tier
            c_called = False
            c_failed = False
            c_abstained = False
            c_cost = '0'
            c_tokens = 0
            c_lat = 0.0
            c_reason = b_cls['reason']
        else:
            c_res = _call_decision_model(tid, text, allow_abstain=True, default_tier=b_tier)
            c_tier = int(c_res['selected_key'].removeprefix('tier_'))
            c_called = bool(c_res['called'])
            c_failed = bool(c_res.get('assessment_failed'))
            c_abstained = bool(c_res['abstained'])
            c_cost = c_res.get('cost_usd')
            c_tokens = c_res.get('input_tokens') or 0
            c_lat = c_res.get('latency_ms')
            c_reason = c_res['reason']
        c_class = _tier_to_class(c_tier)
        c_score = _score_arm_choice(c_class, task)
        arm_c_rows.append({
            'task_id': tid,
            'split': split,
            'is_residual': is_residual,
            'decision_called': c_called,
            'assessment_failed': c_failed,
            'abstained': c_abstained,
            'input_tokens': c_tokens,
            'decision_cost_usd': c_cost,
            'latency_ms': c_lat,
            **c_score,
        })

        per_task_records.append({
            'task_id': tid,
            'split': split,
            'classification': b_cls['classification'],
            'clear_or_ambiguity_reason': b_cls['reason'],
            'observed_model_class': task.get('observed_model_class'),
            'outcome_status': task.get('outcome_status'),
            'failed_or_rework': task.get('failed_or_rework'),
            'arm_a_class': a_class,
            'arm_b_class': b_class,
            'arm_c_class': c_class,
            'arm_c_called': c_called,
            'arm_c_failed': c_failed,
            'arm_c_abstained': c_abstained,
            'arm_c_reason': c_reason,
            'arm_c_counterfactual_unobserved': c_score['counterfactual_unobserved'],
        })

    # Compute overall and holdout aggregates.
    overall = {
        'arm_a': _aggregate_arm(arm_a_rows, arm_name='A_incumbent'),
        'arm_b': _aggregate_arm(arm_b_rows, arm_name='B_deterministic'),
        'arm_c': _aggregate_arm(arm_c_rows, arm_name='C_residual_choice'),
    }
    holdout_a = [r for r in arm_a_rows if r['split'] == 'holdout']
    holdout_b = [r for r in arm_b_rows if r['split'] == 'holdout']
    holdout_c = [r for r in arm_c_rows if r['split'] == 'holdout']
    holdout = {
        'arm_a': _aggregate_arm(holdout_a, arm_name='A_incumbent'),
        'arm_b': _aggregate_arm(holdout_b, arm_name='B_deterministic'),
        'arm_c': _aggregate_arm(holdout_c, arm_name='C_residual_choice'),
    }

    residual_total = sum(1 for r in arm_b_rows if r['is_residual'])
    holdout_residual = sum(1 for r in holdout_b if r['is_residual'])
    clear_total = len(arm_b_rows) - residual_total

    # Strict DEC-05 verdict:
    # - Never declare ADOPT_B/ADOPT_C/KEEP_A on failed live assessments or unobserved counterfactual outcomes.
    # - C must strictly beat B on observed holdout outcomes without exceeding the over-escalation ceiling.
    verdict = 'INCONCLUSIVE'
    verdict_reasons: list[str] = []
    ha = holdout['arm_a']
    hb = holdout['arm_b']
    hc = holdout['arm_c']
    if not mined:
        verdict_reasons.append('NO_CUSTODY_TASKS_FOUND')
    elif not live_jev and assess_fn is None:
        verdict_reasons.append('OFFLINE_REPLAY_ONLY_NO_LIVE_DECISION_MODEL')
        verdict_reasons.append(
            f"Deterministic Arm B cleared {clear_total}/{len(mined)} task(s) at 0 calls; "
            f"{residual_total} residual task(s) await --live-jev evaluation."
        )
    elif budget_stopped:
        verdict_reasons.append(
            f"SPEND_CAP_TRUNCATED_EVALUATION ({budget_stop_reason or 'max_spend_usd_reached'})"
        )
    elif overall['arm_c']['assessment_failures'] > 0 or overall['arm_a']['assessment_failures'] > 0:
        verdict_reasons.append(
            f"LIVE_ASSESSMENT_FAILURES (overall arm_a_failures={overall['arm_a']['assessment_failures']}, "
            f"arm_c_failures={overall['arm_c']['assessment_failures']}); failed calls cannot produce an adoption verdict."
        )
    elif holdout_residual < 5 or hc['evaluated_decision_calls'] < 5:
        verdict_reasons.append(
            f"INSUFFICIENT_EVALUATED_HOLDOUT_RESIDUAL (residual={holdout_residual}, "
            f"evaluated_calls={hc['evaluated_decision_calls']} < 5)"
        )
    elif (
        ha['counterfactual_unobserved_cases'] > 0
        or hb['counterfactual_unobserved_cases'] > 0
        or hc['counterfactual_unobserved_cases'] > 0
    ):
        verdict_reasons.append(
            f"COUNTERFACTUAL_OUTCOMES_UNOBSERVED (holdout unobserved counterfactuals: "
            f"A={ha['counterfactual_unobserved_cases']}, B={hb['counterfactual_unobserved_cases']}, "
            f"C={hc['counterfactual_unobserved_cases']}; single-arm custody cannot prove counterfactual "
            "escalation success without paired outcomes)."
        )
        c_over = hc['over_escalation_rate'] or 0.0
        b_over = hb['over_escalation_rate'] or 0.0
        if (c_over - b_over) > 0.10:
            verdict_reasons.append(
                f"DIAGNOSTIC_OVER_ESCALATION_ON_CLEAN_CHEAP (C={c_over:.3f} vs B={b_over:.3f} exceeds +0.10 ceiling)."
            )
    else:
        a_sc, b_sc, c_sc = ha['grounded_score'], hb['grounded_score'], hc['grounded_score']
        if c_sc is None or b_sc is None:
            verdict_reasons.append('INSUFFICIENT_OBSERVED_OUTCOME_LABELS_ON_HOLDOUT')
        else:
            c_over = hc['over_escalation_rate'] or 0.0
            b_over = hb['over_escalation_rate'] or 0.0
            # C beats B strictly when observed grounded score improves by >= 0.05 without excess over-escalation (+0.10).
            if (c_sc - b_sc) >= 0.05 and (c_over - b_over) <= 0.10:
                verdict = 'ADOPT_C'
                verdict_reasons.append(
                    f'Arm C strictly improved observed holdout grounded score over Arm B ({c_sc:.3f} vs {b_sc:.3f}) '
                    f'while calling JEV only on {hc["evaluated_decision_calls"]}/{len(holdout_b)} residual holdout task(s).'
                )
            elif a_sc is not None and b_sc >= a_sc:
                verdict = 'ADOPT_B'
                verdict_reasons.append(
                    f'Arm C did not strictly beat Arm B on holdout ({c_sc:.3f} vs {b_sc:.3f}); '
                    f'Arm B matches/beats Arm A ({b_sc:.3f} vs {a_sc:.3f}) at 0 decision calls.'
                )
            elif a_sc is not None and a_sc > b_sc and a_sc > c_sc:
                verdict = 'KEEP_A'
                verdict_reasons.append(
                    f'Incumbent Arm A outperformed Arm B and Arm C on holdout ({a_sc:.3f} vs B={b_sc:.3f}, C={c_sc:.3f}).'
                )
            else:
                verdict = 'ADOPT_B'
                verdict_reasons.append(
                    f'Arm C did not justify model overhead over deterministic Arm B on holdout ({c_sc:.3f} vs {b_sc:.3f}).'
                )

    if not monetary_comparison_available and mined:
        verdict_reasons.append(
            f'MONETARY_TASK_COST_INCOMPLETE (complete={priced_complete_tasks}/{len(mined)}, '
            f'partial={partial_cost_tasks}, unpriced={unpriced_tasks}; '
            'partial or local task costs are never treated as complete or fabricated as $0).'
        )
    if unknown_live_cost_calls > 0:
        verdict_reasons.append(
            f'DECISION_COST_INCOMPLETE ({unknown_live_cost_calls} live decision call(s) lacked USD pricing).'
        )

    return {
        'schema': EVAL_SCHEMA,
        'authority_granted': False,
        'effects_authorized': False,
        'created_at': _now_iso(),
        'custody_root': str(custody_root) if custody_root is not None else None,
        'mode': 'live_jev' if live_jev else ('injected_assessor' if assess_fn is not None else 'offline_replay'),
        'thresholds': {
            'min_confidence': min_confidence,
            'min_margin': min_margin,
            'max_spend_usd': max_spend_usd,
            'hosted_usd_per_1m_input': hosted_usd_per_1m_input,
        },
        'dataset': {
            'total_tasks': len(mined),
            'dev_tasks': sum(1 for t in mined if t['split'] == 'dev'),
            'holdout_tasks': len(holdout_b),
            'clear_deterministic_tasks': clear_total,
            'residual_ambiguous_tasks': residual_total,
            'residual_share': round(residual_total / len(mined), 4) if mined else 0.0,
            'holdout_residual_tasks': holdout_residual,
            'priced_tasks': priced_complete_tasks,
            'priced_complete_tasks': priced_complete_tasks,
            'partial_cost_tasks': partial_cost_tasks,
            'unpriced_tasks': unpriced_tasks,
            'monetary_comparison_available': monetary_comparison_available,
        },
        'total_decision_spend_usd': str(observed_spend_usd) if unknown_live_cost_calls == 0 else None,
        'total_decision_spend_known_usd': str(observed_spend_usd),
        'total_decision_spend_complete': (unknown_live_cost_calls == 0),
        'unknown_decision_cost_calls': unknown_live_cost_calls,
        'budget_stopped': budget_stopped,
        'overall': overall,
        'holdout': holdout,
        'verdict': verdict,
        'verdict_reasons': verdict_reasons,
        'tasks': per_task_records,
    }


def format_eval_report(report: dict[str, Any]) -> str:
    ds = report['dataset']
    spend_disp = (
        f"USD {report['total_decision_spend_usd']}"
        if report.get('total_decision_spend_complete', True) and report.get('total_decision_spend_usd') is not None
        else f"INCOMPLETE (known USD {report.get('total_decision_spend_known_usd', '0')}, "
             f"unknown calls={report.get('unknown_decision_cost_calls', 0)})"
    )
    lines = [
        f"DEC-05 Residual Delegation Routing Evaluation ({report['mode']}) — Verdict: {report['verdict']}",
        f"Authority granted: no · Effects authorized: no",
        (
            f"Dataset: {ds['total_tasks']} tasks (dev={ds['dev_tasks']}, holdout={ds['holdout_tasks']}) | "
            f"Clear deterministic: {ds['clear_deterministic_tasks']} | "
            f"Residual ambiguous: {ds['residual_ambiguous_tasks']} ({ds['residual_share'] * 100:.1f}%)"
        ),
        f"Total decision-model spend observed: {spend_disp}",
        '',
        'Holdout arm comparison (A incumbent vs B deterministic vs C B+Choice residual):',
    ]
    for key in ('arm_a', 'arm_b', 'arm_c'):
        a = report['holdout'][key]
        jev_disp = (
            a['decision_cost_usd']
            if a.get('decision_cost_complete', True) and a.get('decision_cost_usd') is not None
            else f"incomplete(known={a.get('decision_cost_known_usd', '0')},unk={a.get('unknown_decision_cost_calls', 0)})"
        )
        lines.append(
            f"  - {a['arm']}: calls={a['decision_calls']}/{a['tasks']} ({a['decision_call_rate'] * 100:.1f}%), "
            f"eval_ok={a['evaluated_decision_calls']}, fail={a['assessment_failures']}, "
            f"abstains={a['abstentions']}, cf_unobs={a['counterfactual_unobserved_cases']}, "
            f"esc_fail={a['observed_cheap_failure_escalation_rate']}, over_esc={a['over_escalation_rate']}, "
            f"score={a['grounded_score']}, jev_usd={jev_disp}, dist={a['class_distribution']}"
        )
    lines.append('')
    lines.append('Verdict reasons:')
    for r in report.get('verdict_reasons') or ():
        lines.append(f'  * {r}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare residual-routing',
        description='DEC-05 deterministic clear-case + bounded residual delegation routing policy and A/B/C qualification.',
    )
    sub = parser.add_subparsers(dest='action', required=True)

    p_pol = sub.add_parser('policy', help='Show, update, or reset residual routing policy (with instant rollback)')
    p_pol.add_argument('--mode', choices=VALID_MODES, dest='unit_mode', help='Set work_units delegation mode (off|shadow|residual)')
    p_pol.add_argument('--initial-mode', choices=VALID_MODES, dest='initial_mode', help='Set initial_choice mode (off|shadow|residual)')
    p_pol.add_argument('--min-confidence', type=float, default=None, dest='min_confidence')
    p_pol.add_argument('--min-margin', type=float, default=None, dest='min_margin')
    p_pol.add_argument('--reset', action='store_true')
    p_pol.add_argument('--json', action='store_true', dest='as_json')

    p_dec = sub.add_parser('decide', help='Dry-run Arm B clear-case vs residual classification on one task description (0 calls)')
    p_dec.add_argument('--text', required=True, help='Task description / instruction to classify')
    p_dec.add_argument('--needs', choices=_CLASS_ORDER, default=None)
    p_dec.add_argument('--critical', action='store_true')
    p_dec.add_argument('--target-files', type=int, default=0, dest='target_files')
    p_dec.add_argument('--json', action='store_true', dest='as_json')

    p_eval = sub.add_parser('eval', help='Run DEC-05 A vs B vs C qualification over real local custody sessions')
    p_eval.add_argument('--custody-root', type=Path, default=None, dest='custody_root',
                        help='Custody root containing agent-sessions/ (default: active tare storage root)')
    p_eval.add_argument('--limit', type=int, default=200, help='Maximum custody sessions to scan (default: 200)')
    p_eval.add_argument('--live-jev', action='store_true', dest='live_jev',
                        help='Invoke real hosted jev-1.14.0 for Arms A & C (opt-in)')
    p_eval.add_argument('--max-spend-usd', type=float, default=None, dest='max_spend_usd',
                        help='Optional hard pre-call USD cap for --live-jev (omit for uncapped)')
    p_eval.add_argument('--min-confidence', type=float, default=DEFAULT_MIN_CONFIDENCE, dest='min_confidence')
    p_eval.add_argument('--min-margin', type=float, default=DEFAULT_MIN_MARGIN, dest='min_margin')
    p_eval.add_argument('--out', type=Path, default=None, help='Optional JSON output report path')
    p_eval.add_argument('--json', action='store_true', dest='as_json')

    args = parser.parse_args(argv)
    try:
        if args.action == 'policy':
            if any(v is not None for v in (args.unit_mode, args.initial_mode, args.min_confidence, args.min_margin)) or args.reset:
                pol = set_residual_policy(
                    unit_mode=args.unit_mode,
                    initial_mode=args.initial_mode,
                    min_confidence=args.min_confidence,
                    min_margin=args.min_margin,
                    reset=bool(args.reset),
                )
            else:
                pol = get_residual_policy()
            if args.as_json:
                print(json.dumps(pol, indent=2, ensure_ascii=False))
            else:
                print(
                    f"Residual routing policy ({pol['source']}): "
                    f"initial_mode={pol['initial_mode']}, unit_mode={pol['unit_mode']}, "
                    f"min_confidence={pol['min_confidence']}, min_margin={pol['min_margin']}"
                )
            return 0

        if args.action == 'decide':
            candidates = [
                {'route': 'local-cheap', 'model': 'swift27b', 'model_class': 'cheap', 'surplus_lapsing': False},
                {'route': 'hosted-middling', 'model': 'sonnet-mid', 'model_class': 'middling', 'surplus_lapsing': False},
                {'route': 'hosted-frontier', 'model': 'frontier-strong', 'model_class': 'frontier', 'surplus_lapsing': False},
            ]
            fake_paths = [f'src/file_{i}.py' for i in range(max(0, args.target_files))]
            res = classify_unit_delegation(
                {'instruction': args.text, 'needs': args.needs, 'critical': bool(args.critical), 'target_paths': fake_paths},
                candidates,
            )
            out = {k: v for k, v in res.items() if k != 'option_representatives'}
            out['candidate_classes'] = sorted(res.get('option_representatives', {}).keys())
            if args.as_json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(
                    f"Classification: {out['classification']} | Reason: {out['reason']} | "
                    f"Arm B: {out['arm_b_route']} ({out['arm_b_class']})"
                )
            return 0

        if args.action == 'eval':
            report = evaluate_residual_routing(
                args.custody_root,
                limit=args.limit,
                live_jev=bool(args.live_jev),
                max_spend_usd=args.max_spend_usd,
                min_confidence=args.min_confidence,
                min_margin=args.min_margin,
            )
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
            print(json.dumps(report, indent=2, ensure_ascii=False) if args.as_json else format_eval_report(report))
            return 0
    except ValueError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
