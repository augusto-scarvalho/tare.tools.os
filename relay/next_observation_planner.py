"""Dynamic next-observation & retrieval stop-vs-continue planner (AQA-12 / DEC-09 / MEM-08).

Locked single subhypothesis (`SUBHYPOTHESIS_C_NEXT_OBSERVATION_AND_RETRIEVAL_STOP`):
- Decides ONE bounded read-only step — either `stop_sufficient` or which next discriminating
  observation/retrieval probe to execute — within existing capabilities and budget.
- Never builds a new generic planner engine, never widens permits, never authorizes effects,
  never skips verifiers, and never auto-completes Work (`authority_granted=False`,
  `effects_authorized=False`, `widens_permit=False`, `skip_verifier_allowed=False`,
  `auto_complete_work=False`).
- Always records the branch/observation decision trace BEFORE any action (`branch_recorded_before_action=True`).
- Separates deterministic clear cases (Arm B, 0 decision calls) from genuinely ambiguous
  retrieval-expansion / branching states (`RESIDUAL_AMBIGUOUS`), invoking bounded `jev-1.14.0` /
  `local_judge` (via `relay.residual_routing.assess_residual_options`) with explicit
  `abstain_insufficient_context` and `(min_confidence=0.60, min_margin=0.15)` floors ONLY on
  the residual — with instant rollback (`TARE_NEXT_OBS_PLANNER=off` or `tare next-obs policy --mode off`).
- Evaluates Arm A (static always-expand comparator) vs Arm B (deterministic clear-case policy) vs
  Arm C (B + bounded JEV on residual) over strictly causal prefixes mined read-only from real Tare
  custody sessions (zero answer-key leakage to the decision model, whole-tree usage accounting,
  hard-case `false_stop_rate` constraint per MEM-08, and explicit `no_replan_needed` controls).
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
import stat
import sys
from typing import Any, Callable

from . import residual_routing as rr


SUBHYPOTHESIS = 'SUBHYPOTHESIS_C_NEXT_OBSERVATION_AND_RETRIEVAL_STOP'
POLICY_SCHEMA = 'tare.tools/next-obs-policy/1'
DECISION_SCHEMA = 'tare.tools/next-obs-decision/1'
EVAL_SCHEMA = 'tare.tools/next-obs-eval/1'

VALID_MODES = ('off', 'shadow', 'residual')
DEFAULT_MODE = 'shadow'  # Opt-in active mode; zero surprise model calls by default.
DEFAULT_MIN_CONFIDENCE = rr.DEFAULT_MIN_CONFIDENCE
DEFAULT_MIN_MARGIN = rr.DEFAULT_MIN_MARGIN
DEFAULT_HOSTED_USD_PER_1M_INPUT = rr.DEFAULT_HOSTED_USD_PER_1M_INPUT
DEFAULT_STEP_BUDGET = 4
DEFAULT_MAX_FALSE_STOP_RATE = 0.05

ACTIONS = (
    'stop_sufficient',
    'inspect_recovery_signal',
    'inspect_uncovered_target',
    'expand_paginated_read',
    'inspect_additional_context',
)

VERDICTS = (
    'ADOPT_OPT_IN_C',
    'KEEP_DETERMINISTIC_B',
    'KEEP_STATIC_A',
    'INCONCLUSIVE',
    'INVALID_PROTOCOL',
)

_PATH_CITE_RE = re.compile(r'(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}')
_BROAD_SCOPE_RE = re.compile(
    r'(?i)\b(?:across\s+\d+|all\s+files|entire\s+repo|refactor|architecture|multiple\s+modules|'
    r'\d+\s+tests?\s+fail|failing\s+tests|investigate|root\s+cause)\b'
)
_VALID_EVALUATED_REASONS = frozenset({
    'tier_advice',
    'abstained_explicit',
    'abstained_low_confidence',
    'abstained_low_margin',
})


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def _is_real_number(val: Any) -> bool:
    if type(val) not in (int, float):
        return False
    try:
        return math.isfinite(float(val))
    except (OverflowError, ValueError):
        return False


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return bool(stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400))


def _no_links(path: Path) -> None:
    cur = Path(path).absolute()
    chain: list[Path] = []
    while True:
        chain.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for part in reversed(chain):
        if _is_link_or_reparse(part):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _storage_root() -> Path:
    env_root = os.environ.get('TARE_STORAGE_ROOT')
    if env_root:
        return Path(env_root)
    try:
        from . import storage
        return Path(storage.root())
    except Exception:
        return Path.home() / '.tare-tools'


def _policy_path(storage_root: Path | None = None) -> Path:
    return (storage_root or _storage_root()) / 'next-obs-planner.json'


def _validate_threshold(val: float, name: str) -> float:
    if not _is_real_number(val) or not (0.0 <= float(val) <= 1.0):
        raise ValueError(f'{name} must be a finite float in [0.0, 1.0].')
    return round(float(val), 4)


def get_next_obs_policy(*, storage_root: Path | None = None) -> dict[str, Any]:
    """Read effective AQA-12 next-observation policy with instant `TARE_NEXT_OBS_PLANNER` override."""
    env_mode = os.environ.get('TARE_NEXT_OBS_PLANNER', '').strip().lower()
    base: dict[str, Any] = {
        'schema': POLICY_SCHEMA,
        'subhypothesis': SUBHYPOTHESIS,
        'mode': DEFAULT_MODE,
        'min_confidence': DEFAULT_MIN_CONFIDENCE,
        'min_margin': DEFAULT_MIN_MARGIN,
        'source': 'default',
        'authority_granted': False,
        'effects_authorized': False,
        'widens_permit': False,
    }
    p = _policy_path(storage_root)
    if p.is_file() and not _is_link_or_reparse(p):
        try:
            raw = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                if raw.get('mode') in VALID_MODES:
                    base['mode'] = raw['mode']
                if _is_real_number(raw.get('min_confidence')) and 0.0 <= float(raw['min_confidence']) <= 1.0:
                    base['min_confidence'] = round(float(raw['min_confidence']), 4)
                if _is_real_number(raw.get('min_margin')) and 0.0 <= float(raw['min_margin']) <= 1.0:
                    base['min_margin'] = round(float(raw['min_margin']), 4)
                base['source'] = 'stored'
        except (OSError, ValueError):
            pass
    if env_mode in VALID_MODES:
        base['mode'] = env_mode
        base['source'] = 'env'
    return base


def set_next_obs_policy(
    *,
    mode: str | None = None,
    min_confidence: float | None = None,
    min_margin: float | None = None,
    reset: bool = False,
    storage_root: Path | None = None,
) -> dict[str, Any]:
    """Persist or reset AQA-12 policy cleanly (instant rollback via `--mode off` or `--reset`)."""
    p = _policy_path(storage_root)
    if _is_link_or_reparse(p):
        raise ValueError(f'Refusing symlink policy file: {p}')
    if reset:
        if p.exists():
            p.unlink()
        return get_next_obs_policy(storage_root=storage_root)

    cur = get_next_obs_policy(storage_root=storage_root)
    new_mode = cur['mode']
    if mode is not None:
        if mode not in VALID_MODES:
            raise ValueError(f'mode must be one of {VALID_MODES}, got {mode!r}.')
        new_mode = mode
    new_conf = cur['min_confidence'] if min_confidence is None else _validate_threshold(min_confidence, 'min_confidence')
    new_marg = cur['min_margin'] if min_margin is None else _validate_threshold(min_margin, 'min_margin')

    payload = {
        'schema': POLICY_SCHEMA,
        'subhypothesis': SUBHYPOTHESIS,
        'updated_at': _now_iso(),
        'mode': new_mode,
        'min_confidence': new_conf,
        'min_margin': new_marg,
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    tmp.replace(p)
    return get_next_obs_policy(storage_root=storage_root)


def _norm_path(raw: str) -> str:
    cleaned = raw.replace('\\', '/').strip()
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    return cleaned


def extract_cited_paths(instruction: str) -> list[str]:
    if not isinstance(instruction, str):
        return []
    found = [_norm_path(m) for m in _PATH_CITE_RE.findall(instruction)]
    # Ignore obvious URL-like matches containing '://'
    return sorted({p for p in found if p and not p.startswith(('http/', 'https/'))})


def build_candidate_actions(state: dict[str, Any]) -> dict[str, str]:
    """Construct the bounded, read-only candidate action set available at this decision point.

    Identical candidate offer across Arm A, Arm B, and Arm C (per MEM-08 / AQA-12).
    """
    remaining = int(state.get('remaining_step_budget') if state.get('remaining_step_budget') is not None else DEFAULT_STEP_BUDGET)
    options: dict[str, str] = {
        'stop_sufficient': (
            'Current read-only observations are sufficient to proceed without expanding retrieval further; '
            'never skips verifiers or grants write authority.'
        ),
    }
    if remaining <= 0:
        return options

    if int(state.get('prefix_refusals_or_failed_verifies') or 0) > 0 or int(state.get('omitted_context_count') or 0) > 0:
        options['inspect_recovery_signal'] = (
            'Inspect failing check, tool refusal, or omitted checkpoint context before proceeding.'
        )
    uncovered = state.get('uncovered_cited_paths') or []
    if uncovered:
        options['inspect_uncovered_target'] = (
            f'Read an explicitly cited target file not yet observed ({len(uncovered)} uncovered path(s)).'
        )
    if bool(state.get('prefix_has_more_pages')):
        options['expand_paginated_read'] = (
            'Continue reading the next page of the truncated source file (`next_start` available).'
        )
    options['inspect_additional_context'] = (
        'Expand retrieval by one bounded read-only step to inspect related code, callers, or tests.'
    )
    return options


def _arm_a_static_choice(options: dict[str, str]) -> str:
    """Arm A comparator: fixed probing priority (always expands whenever any probe exists)."""
    for pref in (
        'inspect_recovery_signal',
        'inspect_uncovered_target',
        'expand_paginated_read',
        'inspect_additional_context',
    ):
        if pref in options:
            return pref
    return 'stop_sufficient'


def classify_next_observation(state: dict[str, Any]) -> dict[str, Any]:
    """Arm B deterministic clear-case classifier (0 model calls) for Subhypothesis C.

    Returns CLEAR_DETERMINISTIC when a rule cleanly separates stop vs probe, or RESIDUAL_AMBIGUOUS
    when retrieval continuation vs stopping is genuinely uncertain (conservative baseline: continue).
    """
    options = build_candidate_actions(state)
    remaining = int(state.get('remaining_step_budget') if state.get('remaining_step_budget') is not None else DEFAULT_STEP_BUDGET)
    instruction = str(state.get('instruction') or '')
    cited = list(state.get('cited_paths') or extract_cited_paths(instruction))
    uncovered = list(state.get('uncovered_cited_paths') or [])
    has_more_pages = bool(state.get('prefix_has_more_pages'))
    refusals = int(state.get('prefix_refusals_or_failed_verifies') or 0)
    omitted = int(state.get('omitted_context_count') or 0)
    reads_done = int(state.get('prefix_reads_count') or 0)
    broad_cue = bool(_BROAD_SCOPE_RE.search(instruction))

    safe_signals = {
        'remaining_step_budget': remaining,
        'cited_paths_count': len(cited),
        'uncovered_cited_paths_count': len(uncovered),
        'prefix_reads_count': reads_done,
        'prefix_has_more_pages': has_more_pages,
        'prefix_refusals_or_failed_verifies': refusals,
        'omitted_context_count': omitted,
        'has_broad_scope_cue': broad_cue,
        'instruction_char_len': len(instruction),
    }

    if remaining <= 0 or len(options) == 1:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_action': 'stop_sufficient',
            'reason': 'budget_exhausted_or_single_option',
            'ambiguity_reasons': [],
            'options': options,
            'signals': safe_signals,
        }

    # 1. Clear recovery probe: open refusal, failed verify, or omitted checkpoint history.
    if (refusals > 0 or omitted > 0) and 'inspect_recovery_signal' in options:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_action': 'inspect_recovery_signal',
            'reason': 'clear_open_recovery_or_omission_signal',
            'ambiguity_reasons': [],
            'options': options,
            'signals': safe_signals,
        }

    # 2. Clear discriminating target probe: concrete file path cited in instruction has not been read yet.
    if uncovered and 'inspect_uncovered_target' in options:
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_action': 'inspect_uncovered_target',
            'reason': 'clear_uncovered_cited_target',
            'ambiguity_reasons': [],
            'options': options,
            'signals': safe_signals,
        }

    # 3. Clear no_replan_needed stop: every cited target path is already read in full (no pagination,
    # no refusals/omissions, bounded instruction without broad multi-file investigation cues).
    if (
        reads_done >= 1
        and cited
        and not uncovered
        and not has_more_pages
        and refusals == 0
        and omitted == 0
        and not broad_cue
        and len(instruction) <= 450
    ):
        return {
            'classification': 'CLEAR_DETERMINISTIC',
            'arm_b_action': 'stop_sufficient',
            'reason': 'clear_all_cited_targets_fully_observed',
            'ambiguity_reasons': [],
            'options': options,
            'signals': safe_signals,
        }

    # 4. Residual ambiguous: paginated source or uncited/broad scope where continuing vs stopping is genuinely uncertain.
    ambig: list[str] = []
    if has_more_pages:
        ambig.append('paginated_read_stop_vs_expand')
    if not cited:
        ambig.append('no_explicit_cited_paths_in_instruction')
    if broad_cue:
        ambig.append('broad_or_multi_failure_scope_after_first_read')
    if not ambig:
        ambig.append('borderline_retrieval_sufficiency')

    # Conservative Arm B baseline protects hard-case recall (never blind-stops on ambiguous cases).
    default_action = 'expand_paginated_read' if 'expand_paginated_read' in options else 'inspect_additional_context'
    return {
        'classification': 'RESIDUAL_AMBIGUOUS',
        'arm_b_action': default_action,
        'reason': ambig[0],
        'ambiguity_reasons': ambig,
        'options': options,
        'signals': safe_signals,
    }


def decide_next_observation(
    state: dict[str, Any],
    *,
    resident_local_only: bool = False,
    policy_override: dict[str, Any] | None = None,
    assess_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    timeout_s: int = 5,
    hosted_usd_per_1m_input: float | None = DEFAULT_HOSTED_USD_PER_1M_INPUT,
) -> dict[str, Any]:
    """AQA-12 / DEC-09 / MEM-08 bounded decision wrapper recording branch trace BEFORE action."""
    pol = policy_override or get_next_obs_policy()
    mode = pol.get('mode', DEFAULT_MODE)
    arm_b = classify_next_observation(state)
    options = arm_b['options']

    base_policy_translation = {
        'subhypothesis': SUBHYPOTHESIS,
        'branch_recorded_before_action': True,
        'idempotent_read_only': True,
        'widens_permit': False,
        'skip_verifier_allowed': False,
        'auto_complete_work': False,
    }

    if mode == 'off':
        return {
            'schema': DECISION_SCHEMA,
            'created_at': _now_iso(),
            'authority_granted': False,
            'effects_authorized': False,
            'mode': 'off',
            'classification': 'DISABLED',
            'decision_source': 'policy_static_a',
            'reason': 'next_obs_planner_off',
            'arm_a_action': _arm_a_static_choice(options),
            'arm_b_action': arm_b['arm_b_action'],
            'selected_action': _arm_a_static_choice(options),
            'called_model': False,
            'abstained': False,
            'policy_translation': base_policy_translation,
            'signals': arm_b['signals'],
        }

    if arm_b['classification'] != 'RESIDUAL_AMBIGUOUS':
        return {
            'schema': DECISION_SCHEMA,
            'created_at': _now_iso(),
            'authority_granted': False,
            'effects_authorized': False,
            'mode': mode,
            'classification': 'CLEAR_DETERMINISTIC',
            'decision_source': 'deterministic_clear',
            'reason': arm_b['reason'],
            'arm_a_action': _arm_a_static_choice(options),
            'arm_b_action': arm_b['arm_b_action'],
            'selected_action': arm_b['arm_b_action'],
            'called_model': False,
            'abstained': False,
            'policy_translation': base_policy_translation,
            'signals': arm_b['signals'],
        }

    if mode == 'shadow':
        return {
            'schema': DECISION_SCHEMA,
            'created_at': _now_iso(),
            'authority_granted': False,
            'effects_authorized': False,
            'mode': 'shadow',
            'classification': 'RESIDUAL_AMBIGUOUS',
            'ambiguity_reasons': arm_b['ambiguity_reasons'],
            'decision_source': 'shadow_observed_b',
            'reason': 'shadow_residual_recorded',
            'arm_a_action': _arm_a_static_choice(options),
            'arm_b_action': arm_b['arm_b_action'],
            'selected_action': arm_b['arm_b_action'],
            'called_model': False,
            'abstained': False,
            'policy_translation': base_policy_translation,
            'signals': arm_b['signals'],
        }

    # Opt-in `residual` active mode: strictly causal prefix state ONLY (zero future outcome / answer key!).
    causal_state = json.dumps({
        'task': str(state.get('instruction') or '')[:1800],
        'prefix_read': state.get('prefix_read_summary'),
        'cited_paths_count': arm_b['signals']['cited_paths_count'],
        'uncovered_cited_paths': list(state.get('uncovered_cited_paths') or [])[:8],
        'prefix_has_more_pages': arm_b['signals']['prefix_has_more_pages'],
        'prefix_refusals_or_failed_verifies': arm_b['signals']['prefix_refusals_or_failed_verifies'],
        'omitted_context_count': arm_b['signals']['omitted_context_count'],
        'remaining_step_budget': arm_b['signals']['remaining_step_budget'],
        'ambiguity_reasons': arm_b['ambiguity_reasons'],
    }, ensure_ascii=False)
    question = (
        'Choose whether the current read-only observations are already sufficient (`stop_sufficient`) '
        'or whether one more bounded read-only observation/expansion step is needed to avoid blind failure, '
        'or abstain_insufficient_context to keep the safe baseline. Do NOT stop early on hard/unresolved tasks. '
        'Advice grants no write, permit, or verifier-skip authority.'
    )

    assessed = rr.assess_residual_options(
        state_text=causal_state,
        options=options,
        question=question,
        default_key=arm_b['arm_b_action'],
        min_confidence=float(pol.get('min_confidence', DEFAULT_MIN_CONFIDENCE)),
        min_margin=float(pol.get('min_margin', DEFAULT_MIN_MARGIN)),
        allow_abstain=True,
        resident_local_only=resident_local_only,
        timeout_s=timeout_s,
        hosted_usd_per_1m_input=hosted_usd_per_1m_input,
        assess_fn=assess_fn,
    )
    selected_action = assessed['selected_key'] if assessed['selected_key'] in options else arm_b['arm_b_action']
    applied = assessed['source'] in ('hosted_jev', 'local_judge') and not assessed['abstained']
    return {
        'schema': DECISION_SCHEMA,
        'created_at': _now_iso(),
        'authority_granted': False,
        'effects_authorized': False,
        'mode': 'residual',
        'classification': 'RESIDUAL_AMBIGUOUS',
        'ambiguity_reasons': arm_b['ambiguity_reasons'],
        'decision_source': assessed['source'] if applied else 'abstained_fallback_b',
        'reason': assessed['reason'],
        'arm_a_action': _arm_a_static_choice(options),
        'arm_b_action': arm_b['arm_b_action'],
        'selected_action': selected_action if applied else arm_b['arm_b_action'],
        'called_model': assessed['called'],
        'abstained': assessed['abstained'],
        'confidence': assessed['confidence'],
        'margin': assessed['margin'],
        'jev_model': assessed['jev_model'],
        'input_tokens': assessed['input_tokens'],
        'cost_usd': assessed['cost_usd'],
        'latency_ms': assessed['latency_ms'],
        'assessment_failed': assessed['reason'] not in _VALID_EVALUATED_REASONS,
        'policy_translation': base_policy_translation,
        'signals': arm_b['signals'],
    }


# ---------------------------------------------------------------------------
# Read-Only Custody Episode Mining (Strictly Causal Prefix + Observed Ground Truth)
# ---------------------------------------------------------------------------

def _extract_chronological_journal_trace(journal_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read raw chronological `read` and refusal/failed-verify events from `journal.jsonl`.

    Unlike `operational_checkpoint()`, reading raw `effect_requested` / `effect_returned` records
    never collapses earlier pages of a multi-page read into the final page and never drops reads
    later overwritten by edits — preserving an exact causal prefix.
    """
    from compute_plane.native_journal import NativeJournal

    snap = NativeJournal(journal_path).snapshot()
    pending: dict[str, tuple[int, str, dict[str, Any]]] = {}
    reads: list[dict[str, Any]] = []
    incidents: list[dict[str, Any]] = []

    for rec in snap.records:
        ev = rec.event()
        if not isinstance(ev, dict):
            continue
        kind = ev.get('kind')
        if kind == 'effect_requested':
            eid = ev.get('effect_id')
            tc = ev.get('tool_call') if isinstance(ev.get('tool_call'), dict) else {}
            name = str(tc.get('name') or '')
            raw_args = tc.get('arguments_json')
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else {}
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if isinstance(eid, str) and eid:
                pending[eid] = (int(rec.sequence), name, args)
        elif kind == 'effect_returned':
            res = ev.get('result') if isinstance(ev.get('result'), dict) else {}
            eid = res.get('effect_id')
            status = str(res.get('status') or '')
            if not isinstance(eid, str) or eid not in pending:
                continue
            _req_seq, tool_name, args = pending.pop(eid)
            ret_seq = int(rec.sequence)
            if tool_name == 'read' and status == 'succeeded':
                raw_out = res.get('output_json')
                try:
                    out = json.loads(raw_out) if isinstance(raw_out, str) else {}
                except ValueError:
                    out = {}
                if not isinstance(out, dict):
                    out = {}
                rpath = _norm_path(str(args.get('path') or out.get('path') or ''))
                if rpath:
                    reads.append({
                        'sequence': ret_seq,
                        'path': rpath,
                        'start': out.get('start') if out.get('start') is not None else args.get('start', 1),
                        'end': out.get('end'),
                        'next_start': out.get('next_start'),
                    })
            elif status == 'refused' or (tool_name == 'verify' and status != 'succeeded'):
                incidents.append({
                    'sequence': ret_seq,
                    'tool': tool_name,
                    'status': status,
                })

    reads.sort(key=lambda r: r['sequence'])
    incidents.sort(key=lambda r: r['sequence'])
    return reads, incidents


def mine_observation_episodes(
    custody_root: str | Path,
    *,
    limit: int = 120,
) -> list[dict[str, Any]]:
    """Read-only, symlink-safe mining of real observation/retrieval branching episodes from custody.

    Extracts a strictly causal prefix from raw chronological `journal.jsonl` records (after the first
    succeeded read, preserving multi-page sequences and pre-edit reads intact) alongside observed
    continuation ground truth (`needs_more_observation`, `expected_action`, `no_replan_needed`, and
    whole-tree usage tokens/USD from `usage.json`).
    """
    root = Path(custody_root)
    if not root.is_dir() or _is_link_or_reparse(root):
        raise ValueError(f'Custody root directory not found or symlink refused: {root}')

    sessions_dir = root / 'agent-sessions'
    search_root = sessions_dir if (sessions_dir.is_dir() and not _is_link_or_reparse(sessions_dir)) else root

    session_dirs: list[Path] = []
    for child in sorted(search_root.iterdir()):
        if _is_link_or_reparse(child) or not child.is_dir():
            continue
        if (
            (child / 'journal.jsonl').is_file()
            and not _is_link_or_reparse(child / 'journal.jsonl')
            and (child / 'native-agent.json').is_file()
            and not _is_link_or_reparse(child / 'native-agent.json')
        ):
            session_dirs.append(child)

    session_dirs.sort(key=lambda p: (p / 'native-agent.json').stat().st_mtime, reverse=True)
    session_dirs = session_dirs[:max(1, int(limit))]

    episodes: list[dict[str, Any]] = []
    for sd in session_dirs:
        try:
            na = json.loads((sd / 'native-agent.json').read_text(encoding='utf-8'))
            out_p = sd / 'outcome.json'
            out = json.loads(out_p.read_text(encoding='utf-8')) if out_p.is_file() and not _is_link_or_reparse(out_p) else {}
            usg_p = sd / 'usage.json'
            usg = json.loads(usg_p.read_text(encoding='utf-8')) if usg_p.is_file() and not _is_link_or_reparse(usg_p) else {}
            rs_sorted, incidents = _extract_chronological_journal_trace(sd / 'journal.jsonl')
        except Exception:
            continue

        if not rs_sorted:
            continue

        instruction = str(na.get('instruction') or '').strip()
        if not instruction:
            continue
        status = str(out.get('status') or 'UNKNOWN').upper()
        if status == 'CANCELLED':
            continue

        first_read = rs_sorted[0]
        prefix_seq = int(first_read['sequence'])
        first_path = first_read['path']
        first_has_more = first_read.get('next_start') is not None

        cited_paths = extract_cited_paths(instruction)
        uncovered_cited = [
            p for p in cited_paths
            if p != first_path and not first_path.endswith('/' + p) and not p.endswith('/' + first_path)
        ]

        # Strictly causal prefix incidents ONLY (events occurring at or before prefix_seq).
        prefix_refusals = sum(1 for inc in incidents if int(inc['sequence']) <= prefix_seq)
        # Observed continuation ground truth (strictly derived from post-prefix trajectory & outcome, NEVER shown to model!).
        model_calls = out.get('model_calls') if type(out.get('model_calls')) is int else None
        failed_outcome = status in ('BLOCKED', 'RECONCILIATION_REQUIRED') or (
            status == 'PROPOSED' and model_calls is not None and model_calls >= 25
        )
        later_reads = rs_sorted[1:]
        # An unverified PROPOSED stop after a truncated read (`next_start` set) or with unread cited
        # paths cannot safely be labeled as `no_replan_needed` (which would reward abandoning reads),
        # nor can we fabricate a continuation label without an observed failure or later read.
        if (
            len(later_reads) == 0
            and status == 'PROPOSED'
            and not failed_outcome
            and prefix_refusals == 0
            and (first_has_more or uncovered_cited)
        ):
            continue
        no_replan_needed = (
            len(later_reads) == 0
            and status == 'PROPOSED'
            and not failed_outcome
            and prefix_refusals == 0
            and not first_has_more
            and not uncovered_cited
        )
        ground_truth_continue = not no_replan_needed

        if no_replan_needed:
            gt_action = 'stop_sufficient'
        elif prefix_refusals > 0:
            gt_action = 'inspect_recovery_signal'
        elif later_reads:
            next_path = _norm_path(str(later_reads[0].get('path') or ''))
            if next_path == first_path and first_has_more:
                gt_action = 'expand_paginated_read'
            elif any(next_path == u or next_path.endswith('/' + u) or u.endswith('/' + next_path) for u in uncovered_cited):
                gt_action = 'inspect_uncovered_target'
            elif uncovered_cited:
                gt_action = 'inspect_uncovered_target'
            else:
                gt_action = 'inspect_additional_context'
        elif uncovered_cited:
            gt_action = 'inspect_uncovered_target'
        elif first_has_more:
            gt_action = 'expand_paginated_read'
        else:
            gt_action = 'inspect_additional_context'

        # Whole-tree usage tokens & honest USD completeness from usage.json.
        known_usd, known_cost_complete = rr._extract_known_usd(usg, out)
        toks = usg.get('tokens') if isinstance(usg.get('tokens'), dict) else {}
        total_tokens = (toks.get('total_tokens') or {}).get('known_sum') if isinstance(toks.get('total_tokens'), dict) else None
        created_at = str(na.get('deadline_utc') or '') or datetime.datetime.fromtimestamp(
            (sd / 'native-agent.json').stat().st_mtime, tz=datetime.timezone.utc
        ).isoformat(timespec='seconds')

        episodes.append({
            'episode_id': str(na.get('session_id') or sd.name),
            'created_at': created_at,
            'role': str((na.get('config') or {}).get('role') or na.get('role') or 'unknown'),
            'state': {
                'instruction': instruction[:2200],
                'cited_paths': cited_paths,
                'uncovered_cited_paths': uncovered_cited,
                'prefix_reads_count': 1,
                'prefix_read_summary': {
                    'path': first_path,
                    'start': first_read.get('start'),
                    'end': first_read.get('end'),
                    'has_more_pages': first_has_more,
                },
                'prefix_has_more_pages': first_has_more,
                'prefix_refusals_or_failed_verifies': prefix_refusals,
                'omitted_context_count': 0,  # Causal prefix after 1 read has 0 omissions (never leak final checkpoint omissions)
                'remaining_step_budget': DEFAULT_STEP_BUDGET,
            },
            'ground_truth': {
                'no_replan_needed': no_replan_needed,
                'needs_more_observation': ground_truth_continue,
                'expected_action': gt_action,
                'total_observed_reads': len(rs_sorted),
                'outcome_status': status,
                'failed_or_rework': failed_outcome,
            },
            'whole_tree_usage': {
                'model_calls': model_calls,
                'total_tokens': total_tokens if type(total_tokens) is int else None,
                'known_cost_usd': known_usd,
                'known_cost_complete': known_cost_complete,
            },
        })

    episodes.sort(key=lambda e: (e['created_at'], e['episode_id']))
    return episodes


def _score_episode_action(chosen_action: str, episode: dict[str, Any]) -> dict[str, Any]:
    """Score one arm's chosen action against strictly observed custody ground truth (MEM-08 + AQA-12)."""
    gt = episode['ground_truth']
    needs_more = bool(gt['needs_more_observation'])
    no_replan = bool(gt['no_replan_needed'])
    expected = str(gt['expected_action'])

    chose_stop = (chosen_action == 'stop_sufficient')
    false_stop = bool(needs_more and chose_stop)
    expansion_avoided = bool(no_replan and chose_stop)
    wasted_expansion = bool(no_replan and not chose_stop)
    exact_probe_match = bool(chosen_action == expected)
    # Valid action: either stopped cleanly on no_replan_needed OR continued probing on needs_more_observation.
    accepted_valid = bool((no_replan and chose_stop) or (needs_more and not chose_stop))
    # Probe value: +1 for a discriminating probe that matches/advances a real multi-step case, -1 for wasted expansion, 0 for clean stop.
    if needs_more and not chose_stop:
        probe_value = 1.0 if exact_probe_match else 0.75
        recovery_steps = 1 if exact_probe_match else 2
    elif needs_more and chose_stop:
        probe_value = -1.5  # Severe penalty for abandoning a hard case (MEM-08 constraint)
        recovery_steps = 4
    elif no_replan and chose_stop:
        probe_value = 0.5  # Saved unnecessary retrieval expansion cleanly
        recovery_steps = 0
    else:
        probe_value = -0.5  # Wasted unnecessary expansion step
        recovery_steps = 1

    return {
        'chosen_action': chosen_action,
        'accepted_valid': accepted_valid,
        'exact_probe_match': exact_probe_match,
        'false_stop': false_stop,
        'expansion_avoided': expansion_avoided,
        'wasted_expansion': wasted_expansion,
        'probe_value': probe_value,
        'recovery_steps': recovery_steps,
    }


def _aggregate_arm(rows: list[dict[str, Any]], *, arm_name: str) -> dict[str, Any]:
    n = len(rows)
    calls = sum(1 for r in rows if r['decision_called'])
    failures = sum(1 for r in rows if r.get('assessment_failed'))
    evaluated = sum(1 for r in rows if r['decision_called'] and not r.get('assessment_failed'))
    abstains = sum(1 for r in rows if r['abstained'])
    unk_cost_calls = sum(1 for r in rows if r['decision_called'] and r.get('decision_cost_usd') is None)
    cost_complete = (unk_cost_calls == 0)
    total_jev_tokens = sum(int(r.get('input_tokens') or 0) for r in rows)
    total_jev_usd = sum(
        (Decimal(r['decision_cost_usd']) for r in rows if r.get('decision_cost_usd') is not None),
        Decimal('0'),
    )
    latencies = sorted(float(r['latency_ms']) for r in rows if _is_real_number(r.get('latency_ms')))
    p95_ms = latencies[min(len(latencies) - 1, int(0.95 * (len(latencies) - 1)))] if latencies else 0.0

    hard_cases = [r for r in rows if r['needs_more_observation']]
    no_replan_cases = [r for r in rows if r['no_replan_needed']]
    false_stops = sum(1 for r in hard_cases if r['false_stop'])
    expansions_avoided = sum(1 for r in no_replan_cases if r['expansion_avoided'])
    wasted_expansions = sum(1 for r in no_replan_cases if r['wasted_expansion'])
    accepted_valid = sum(1 for r in rows if r['accepted_valid'])
    exact_matches = sum(1 for r in rows if r['exact_probe_match'])
    avg_probe_value = round(sum(float(r['probe_value']) for r in rows) / n, 4) if n else None
    avg_recovery_steps = round(sum(int(r['recovery_steps']) for r in rows) / n, 4) if n else None

    action_dist = {act: sum(1 for r in rows if r['chosen_action'] == act) for act in ACTIONS}
    return {
        'arm': arm_name,
        'episodes': n,
        'decision_calls': calls,
        'evaluated_decision_calls': evaluated,
        'assessment_failures': failures,
        'decision_call_rate': round(calls / n, 4) if n else 0.0,
        'abstentions': abstains,
        'abstention_rate_on_calls': round(abstains / evaluated, 4) if evaluated else 0.0,
        'decision_input_tokens': total_jev_tokens,
        'decision_cost_usd': str(total_jev_usd) if cost_complete else None,
        'decision_cost_known_usd': str(total_jev_usd),
        'decision_cost_complete': cost_complete,
        'unknown_decision_cost_calls': unk_cost_calls,
        'decision_latency_p95_ms': round(p95_ms, 2),
        'accepted_valid_count': accepted_valid,
        'accepted_valid_rate': round(accepted_valid / n, 4) if n else None,
        'exact_probe_match_rate': round(exact_matches / n, 4) if n else None,
        'hard_cases': len(hard_cases),
        'false_stops': false_stops,
        'false_stop_rate': round(false_stops / len(hard_cases), 4) if hard_cases else 0.0,
        'hard_case_recall': round((len(hard_cases) - false_stops) / len(hard_cases), 4) if hard_cases else 1.0,
        'no_replan_controls': len(no_replan_cases),
        'expansions_avoided': expansions_avoided,
        'expansions_avoided_rate': round(expansions_avoided / len(no_replan_cases), 4) if no_replan_cases else None,
        'wasted_expansions': wasted_expansions,
        'probe_value': avg_probe_value,
        'recovery_time_steps': avg_recovery_steps,
        'action_distribution': action_dist,
    }


def evaluate_next_observation_planner(
    custody_root: str | Path | None = None,
    *,
    episodes: list[dict[str, Any]] | None = None,
    limit: int = 120,
    dev_size: int = 6,
    live_jev: bool = False,
    max_spend_usd: float | None = None,
    hosted_usd_per_1m_input: float | None = DEFAULT_HOSTED_USD_PER_1M_INPUT,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    min_margin: float = DEFAULT_MIN_MARGIN,
    assess_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare Arm A (static always-expand) vs Arm B (deterministic clear-case) vs Arm C (B + JEV residual).

    Default split follows AQA-12 Subhypothesis C (`6 dev + remaining reserved evaluation`, e.g. 6 + 24 = 30
    when `limit=30`, or `6 + N` over full mined corpus). Preserves whole-tree cost accounting and enforces
    MEM-08's `false_stop_rate` hard-case protection gate.
    """
    if max_spend_usd is not None and (not _is_real_number(max_spend_usd) or float(max_spend_usd) < 0):
        raise ValueError('--max-spend-usd must be a non-negative finite number.')
    _validate_threshold(min_confidence, 'min_confidence')
    _validate_threshold(min_margin, 'min_margin')

    if episodes is None:
        if custody_root is None:
            custody_root = _storage_root()
        mined = mine_observation_episodes(custody_root, limit=limit)
    else:
        mined = [dict(e) for e in episodes]

    # Temporal split: first `dev_size` (default 6 per AQA-12 Subhypothesis C) -> dev; remainder -> reserved holdout.
    split_at = min(max(0, int(dev_size)), max(0, len(mined) - 1)) if len(mined) >= 5 else 0
    for idx, ep in enumerate(mined):
        ep = dict(ep)
        ep['split'] = 'dev' if idx < split_at else 'holdout'
        mined[idx] = ep

    spend_reserved = Decimal('0')
    observed_spend_usd = Decimal('0')
    unknown_live_cost_calls = 0
    budget_cap = Decimal(str(max_spend_usd)) if max_spend_usd is not None else None
    budget_stopped = False
    budget_stop_reason: str | None = None

    pol_c = {
        'mode': 'residual',
        'min_confidence': min_confidence,
        'min_margin': min_margin,
    }

    def _run_arm_c_residual(ep_state: dict[str, Any], arm_b_action: str, options: dict[str, str]) -> dict[str, Any]:
        nonlocal spend_reserved, observed_spend_usd, unknown_live_cost_calls, budget_stopped, budget_stop_reason
        if not live_jev and assess_fn is None:
            return {
                'selected_action': arm_b_action,
                'decision_source': 'offline_unexecuted',
                'reason': 'offline_mode_no_live_jev',
                'called_model': False,
                'abstained': False,
                'input_tokens': 0,
                'cost_usd': None,
                'latency_ms': None,
                'assessment_failed': False,
            }
        if budget_cap is not None and budget_stopped:
            return {
                'selected_action': arm_b_action,
                'decision_source': 'policy_budget_stop',
                'reason': budget_stop_reason or 'max_spend_usd_reached',
                'called_model': False,
                'abstained': True,
                'input_tokens': 0,
                'cost_usd': None,
                'latency_ms': None,
                'assessment_failed': False,
            }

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
                    'selected_action': arm_b_action,
                    'decision_source': 'policy_budget_stop',
                    'reason': budget_stop_reason,
                    'called_model': False,
                    'abstained': True,
                    'input_tokens': 0,
                    'cost_usd': None,
                    'latency_ms': None,
                    'assessment_failed': False,
                }
            req_bytes = len(json.dumps({'state': ep_state, 'options': options}, ensure_ascii=False).encode('utf-8')) + 400
            est_tokens = max(1, req_bytes) + 512
            reserved_usd = (Decimal(est_tokens) * Decimal(str(hosted_usd_per_1m_input))) / Decimal('1000000')
            if spend_reserved + reserved_usd > budget_cap:
                budget_stopped = True
                budget_stop_reason = 'max_spend_usd_reached'
                return {
                    'selected_action': arm_b_action,
                    'decision_source': 'policy_budget_stop',
                    'reason': budget_stop_reason,
                    'called_model': False,
                    'abstained': True,
                    'input_tokens': 0,
                    'cost_usd': None,
                    'latency_ms': None,
                    'assessment_failed': False,
                }

        dec = decide_next_observation(
            ep_state,
            policy_override=pol_c,
            assess_fn=assess_fn,
            timeout_s=10,
            hosted_usd_per_1m_input=hosted_usd_per_1m_input,
        )
        if dec.get('cost_usd') is not None:
            actual = Decimal(dec['cost_usd'])
            observed_spend_usd += actual
            spend_reserved += actual
        elif dec.get('called_model'):
            unknown_live_cost_calls += 1
            if budget_cap is not None and reserved_usd is not None:
                spend_reserved += reserved_usd
        return dec

    rows_a: list[dict[str, Any]] = []
    rows_b: list[dict[str, Any]] = []
    rows_c: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []

    priced_complete = 0
    partial_cost = 0
    unpriced = 0
    whole_tree_tokens_known = 0
    whole_tree_calls_known = 0

    for ep in mined:
        eid = str(ep.get('episode_id') or '')
        split = ep['split']
        st = ep['state']
        gt = ep['ground_truth']
        wt = ep.get('whole_tree_usage') or {}
        if wt.get('known_cost_usd') is not None and wt.get('known_cost_complete', True) is True:
            priced_complete += 1
        elif wt.get('known_cost_usd') is not None:
            partial_cost += 1
        else:
            unpriced += 1
        if type(wt.get('total_tokens')) is int:
            whole_tree_tokens_known += wt['total_tokens']
        if type(wt.get('model_calls')) is int:
            whole_tree_calls_known += wt['model_calls']

        b_cls = classify_next_observation(st)
        options = b_cls['options']
        is_residual = b_cls['classification'] == 'RESIDUAL_AMBIGUOUS'

        # Arm A (static always-expand comparator)
        a_act = _arm_a_static_choice(options)
        a_sc = _score_episode_action(a_act, ep)
        rows_a.append({
            'episode_id': eid,
            'split': split,
            'is_residual': is_residual,
            'no_replan_needed': gt['no_replan_needed'],
            'needs_more_observation': gt['needs_more_observation'],
            'decision_called': False,
            'assessment_failed': False,
            'abstained': False,
            'input_tokens': 0,
            'decision_cost_usd': '0',
            'latency_ms': 0.0,
            **a_sc,
        })

        # Arm B (deterministic clear-case policy, 0 decision calls)
        b_act = b_cls['arm_b_action']
        b_sc = _score_episode_action(b_act, ep)
        rows_b.append({
            'episode_id': eid,
            'split': split,
            'is_residual': is_residual,
            'no_replan_needed': gt['no_replan_needed'],
            'needs_more_observation': gt['needs_more_observation'],
            'decision_called': False,
            'assessment_failed': False,
            'abstained': False,
            'input_tokens': 0,
            'decision_cost_usd': '0',
            'latency_ms': 0.0,
            **b_sc,
        })

        # Arm C (Arm B on clear cases + bounded JEV ONLY on RESIDUAL_AMBIGUOUS)
        if not is_residual:
            c_act = b_act
            c_called = False
            c_failed = False
            c_abstained = False
            c_tokens = 0
            c_cost = '0'
            c_lat = 0.0
            c_reason = b_cls['reason']
        else:
            c_dec = _run_arm_c_residual(st, b_act, options)
            c_act = c_dec['selected_action']
            c_called = bool(c_dec.get('called_model'))
            c_failed = bool(c_dec.get('assessment_failed'))
            c_abstained = bool(c_dec.get('abstained'))
            c_tokens = int(c_dec.get('input_tokens') or 0)
            c_cost = c_dec.get('cost_usd')
            c_lat = c_dec.get('latency_ms')
            c_reason = str(c_dec.get('reason') or '')
        c_sc = _score_episode_action(c_act, ep)
        rows_c.append({
            'episode_id': eid,
            'split': split,
            'is_residual': is_residual,
            'no_replan_needed': gt['no_replan_needed'],
            'needs_more_observation': gt['needs_more_observation'],
            'decision_called': c_called,
            'assessment_failed': c_failed,
            'abstained': c_abstained,
            'input_tokens': c_tokens,
            'decision_cost_usd': c_cost,
            'latency_ms': c_lat,
            **c_sc,
        })

        traces.append({
            'episode_id': eid,
            'split': split,
            'classification': b_cls['classification'],
            'clear_or_ambiguity_reason': b_cls['reason'],
            'branch_recorded_before_action': True,
            'no_replan_needed': gt['no_replan_needed'],
            'expected_action': gt['expected_action'],
            'arm_a_action': a_act,
            'arm_b_action': b_act,
            'arm_c_action': c_act,
            'arm_c_called': c_called,
            'arm_c_abstained': c_abstained,
            'arm_c_reason': c_reason,
            'arm_c_false_stop': c_sc['false_stop'],
        })

    overall = {
        'arm_a': _aggregate_arm(rows_a, arm_name='A_static_always_expand'),
        'arm_b': _aggregate_arm(rows_b, arm_name='B_deterministic_clear'),
        'arm_c': _aggregate_arm(rows_c, arm_name='C_residual_next_obs'),
    }
    hold_a = [r for r in rows_a if r['split'] == 'holdout']
    hold_b = [r for r in rows_b if r['split'] == 'holdout']
    hold_c = [r for r in rows_c if r['split'] == 'holdout']
    holdout = {
        'arm_a': _aggregate_arm(hold_a, arm_name='A_static_always_expand'),
        'arm_b': _aggregate_arm(hold_b, arm_name='B_deterministic_clear'),
        'arm_c': _aggregate_arm(hold_c, arm_name='C_residual_next_obs'),
    }

    residual_total = sum(1 for r in rows_b if r['is_residual'])
    holdout_residual = sum(1 for r in hold_b if r['is_residual'])
    no_replan_total = sum(1 for r in rows_b if r['no_replan_needed'])
    holdout_no_replan = sum(1 for r in hold_b if r['no_replan_needed'])
    monetary_complete = bool(mined) and priced_complete == len(mined)

    ha, hb, hc = holdout['arm_a'], holdout['arm_b'], holdout['arm_c']
    verdict = 'INCONCLUSIVE'
    reasons: list[str] = []

    if not mined:
        verdict = 'INCONCLUSIVE'
        reasons.append('NO_CUSTODY_EPISODES_FOUND')
    elif holdout_no_replan == 0:
        verdict = 'INVALID_PROTOCOL'
        reasons.append('MISSING_NO_REPLAN_NEEDED_CONTROL_ON_HOLDOUT')
    elif hb['hard_cases'] == 0:
        verdict = 'INVALID_PROTOCOL'
        reasons.append('MISSING_HARD_CASE_EPISODES_ON_HOLDOUT')
    elif not live_jev and assess_fn is None:
        verdict = 'INCONCLUSIVE'
        reasons.append('OFFLINE_REPLAY_ONLY_NO_LIVE_DECISION_MODEL')
        reasons.append(
            f"Deterministic Arm B cleared {len(mined) - residual_total}/{len(mined)} episode(s) at 0 calls "
            f"(holdout accepted_valid={hb['accepted_valid_rate']}, false_stop={hb['false_stop_rate']}, "
            f"expansions_avoided={hb['expansions_avoided']}/{hb['no_replan_controls']}); "
            f"{residual_total} residual episode(s) await --live-jev evaluation."
        )
    elif budget_stopped:
        verdict = 'INCONCLUSIVE'
        reasons.append(f"SPEND_CAP_TRUNCATED_EVALUATION ({budget_stop_reason or 'max_spend_usd_reached'})")
    elif overall['arm_c']['assessment_failures'] > 0:
        verdict = 'INCONCLUSIVE'
        reasons.append(
            f"LIVE_ASSESSMENT_FAILURES (overall arm_c_failures={overall['arm_c']['assessment_failures']}); "
            'failed live calls cannot produce an adoption verdict.'
        )
    elif holdout_residual < 5 or hc['evaluated_decision_calls'] < 5:
        verdict = 'INCONCLUSIVE'
        reasons.append(
            f"INSUFFICIENT_EVALUATED_HOLDOUT_RESIDUAL (residual={holdout_residual}, "
            f"evaluated_calls={hc['evaluated_decision_calls']} < 5)"
        )
    else:
        a_acc, b_acc, c_acc = ha['accepted_valid_rate'] or 0.0, hb['accepted_valid_rate'] or 0.0, hc['accepted_valid_rate'] or 0.0
        a_pv, b_pv, c_pv = ha['probe_value'] or 0.0, hb['probe_value'] or 0.0, hc['probe_value'] or 0.0
        b_fs, c_fs = hb['false_stop_rate'] or 0.0, hc['false_stop_rate'] or 0.0
        b_av, c_av = hb['expansions_avoided_rate'] or 0.0, hc['expansions_avoided_rate'] or 0.0

        # MEM-08 hard-case protection: strict unrounded <= 0.05 ceiling AND exact zero-regression count vs Arm B.
        c_fs_exact = (hc['false_stops'] / hc['hard_cases']) if hc['hard_cases'] else 0.0
        hard_case_safe = (c_fs_exact <= DEFAULT_MAX_FALSE_STOP_RATE) and (hc['false_stops'] <= hb['false_stops'])
        strict_c_gain = (
            ((c_acc - b_acc) >= 0.05 and c_pv > b_pv)
            or ((c_av - b_av) >= 0.10 and c_acc >= b_acc and c_pv > b_pv)
        )
        if hard_case_safe and strict_c_gain:
            verdict = 'ADOPT_OPT_IN_C'
            reasons.append(
                f'Arm C strictly improved holdout over deterministic Arm B '
                f'(accepted_valid={c_acc:.3f} vs {b_acc:.3f}, probe_value={c_pv:.3f} vs {b_pv:.3f}, '
                f'expansions_avoided={c_av:.3f} vs {b_av:.3f}) while protecting hard cases '
                f'(false_stop_rate={c_fs:.3f} <= {DEFAULT_MAX_FALSE_STOP_RATE}).'
            )
        elif not hard_case_safe:
            verdict = 'KEEP_DETERMINISTIC_B' if b_acc >= a_acc else 'KEEP_STATIC_A'
            reasons.append(
                f'MEM08_HARD_CASE_CONSTRAINT_VIOLATED (Arm C false_stops={hc["false_stops"]}/{hc["hard_cases"]} '
                f'[{c_fs_exact:.4f}] vs B={hb["false_stops"]}/{hb["hard_cases"]}; '
                'cannot save expansion cost by abandoning hard cases).'
            )
        elif b_acc >= a_acc and b_pv >= a_pv:
            verdict = 'KEEP_DETERMINISTIC_B'
            reasons.append(
                f'Arm C did not strictly beat deterministic Arm B on holdout '
                f'(accepted_valid C={c_acc:.3f} vs B={b_acc:.3f}, probe_value C={c_pv:.3f} vs B={b_pv:.3f}); '
                f'Arm B matches/beats static Arm A ({b_acc:.3f} vs {a_acc:.3f}) at 0 decision calls.'
            )
        else:
            verdict = 'KEEP_STATIC_A'
            reasons.append(
                f'Static Arm A retained best overall holdout probe_value/validity '
                f'(accepted_valid A={a_acc:.3f} vs B={b_acc:.3f}, C={c_acc:.3f}; '
                f'probe_value A={a_pv:.4f} vs B={b_pv:.4f}, C={c_pv:.4f}).'
            )

    if not monetary_complete and mined:
        reasons.append(
            f'MONETARY_TASK_COST_INCOMPLETE (complete={priced_complete}/{len(mined)}, '
            f'partial={partial_cost}, unpriced={unpriced}; local/unpriced episode USD is never fabricated as $0).'
        )
    if unknown_live_cost_calls > 0:
        reasons.append(f'DECISION_COST_INCOMPLETE ({unknown_live_cost_calls} live decision call(s) lacked USD pricing).')

    return {
        'schema': EVAL_SCHEMA,
        'subhypothesis': SUBHYPOTHESIS,
        'created_at': _now_iso(),
        'authority_granted': False,
        'effects_authorized': False,
        'widens_permit': False,
        'skip_verifier_allowed': False,
        'auto_complete_work': False,
        'branch_recorded_before_action': True,
        'custody_root': str(custody_root) if custody_root is not None else None,
        'mode': 'live_jev' if live_jev else ('injected_assessor' if assess_fn is not None else 'offline_replay'),
        'thresholds': {
            'min_confidence': min_confidence,
            'min_margin': min_margin,
            'max_false_stop_rate': DEFAULT_MAX_FALSE_STOP_RATE,
            'max_spend_usd': max_spend_usd,
            'hosted_usd_per_1m_input': hosted_usd_per_1m_input,
        },
        'dataset': {
            'total_episodes': len(mined),
            'dev_episodes': sum(1 for e in mined if e['split'] == 'dev'),
            'holdout_episodes': len(hold_b),
            'clear_deterministic_episodes': len(mined) - residual_total,
            'residual_ambiguous_episodes': residual_total,
            'residual_share': round(residual_total / len(mined), 4) if mined else 0.0,
            'holdout_residual_episodes': holdout_residual,
            'no_replan_controls_total': no_replan_total,
            'holdout_no_replan_controls': holdout_no_replan,
            'priced_complete_episodes': priced_complete,
            'partial_cost_episodes': partial_cost,
            'unpriced_episodes': unpriced,
            'monetary_comparison_available': monetary_complete,
            'whole_tree_recorded_calls': whole_tree_calls_known,
            'whole_tree_recorded_tokens': whole_tree_tokens_known,
        },
        'total_decision_spend_usd': str(observed_spend_usd) if unknown_live_cost_calls == 0 else None,
        'total_decision_spend_known_usd': str(observed_spend_usd),
        'total_decision_spend_complete': (unknown_live_cost_calls == 0),
        'unknown_decision_cost_calls': unknown_live_cost_calls,
        'budget_stopped': budget_stopped,
        'overall': overall,
        'holdout': holdout,
        'verdict': verdict,
        'verdict_reasons': reasons,
        'rollback_and_reopen': {
            'rollback': 'Set TARE_NEXT_OBS_PLANNER=off or run `tare next-obs policy --mode off` to disable immediately.',
            'reopen_triggers': [
                'New recurring task family with costly multi-step branching or stronger early ambiguity signals.',
                'Substantial growth in multi-page retrieval/recall omission episodes in custody.',
            ],
        },
        'traces': traces,
    }


def format_eval_report(report: dict[str, Any]) -> str:
    ds = report['dataset']
    spend = (
        f"USD {report['total_decision_spend_usd']}"
        if report.get('total_decision_spend_complete', True) and report.get('total_decision_spend_usd') is not None
        else f"INCOMPLETE (known USD {report.get('total_decision_spend_known_usd', '0')}, unk={report.get('unknown_decision_cost_calls', 0)})"
    )
    lines = [
        f"AQA-12 / DEC-09 / MEM-08 Next-Observation Evaluation ({report['mode']}) — Verdict: {report['verdict']}",
        f"Subhypothesis: {report['subhypothesis']} | Authority: none | Widens permit: no | Branch recorded before action: yes",
        (
            f"Dataset: {ds['total_episodes']} episodes (dev={ds['dev_episodes']}, holdout={ds['holdout_episodes']}) | "
            f"Clear: {ds['clear_deterministic_episodes']} | Residual: {ds['residual_ambiguous_episodes']} ({ds['residual_share'] * 100:.1f}%) | "
            f"no_replan_controls={ds['no_replan_controls_total']} (holdout={ds['holdout_no_replan_controls']})"
        ),
        (
            f"Whole-tree recorded custody: {ds['whole_tree_recorded_calls']} calls, "
            f"{ds['whole_tree_recorded_tokens']} tokens | Decision spend: {spend}"
        ),
        '',
        'Holdout arm comparison (A static always-expand vs B deterministic clear vs C B+JEV residual):',
    ]
    for key in ('arm_a', 'arm_b', 'arm_c'):
        a = report['holdout'][key]
        lines.append(
            f"  - {a['arm']}: calls={a['decision_calls']}/{a['episodes']} ({a['decision_call_rate'] * 100:.1f}%), "
            f"abstains={a['abstentions']}, valid={a['accepted_valid_rate']}, "
            f"false_stop={a['false_stop_rate']} ({a['false_stops']}/{a['hard_cases']}), "
            f"exp_avoid={a['expansions_avoided']}/{a['no_replan_controls']}, "
            f"probe_val={a['probe_value']}, rec_steps={a['recovery_time_steps']}, jev_usd={a['decision_cost_usd']}"
        )
    lines.append('')
    lines.append('Verdict reasons:')
    for r in report.get('verdict_reasons') or ():
        lines.append(f'  * {r}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare next-obs',
        description='AQA-12 / DEC-09 / MEM-08 dynamic next-observation & retrieval stop-vs-continue policy and evaluation.',
    )
    sub = parser.add_subparsers(dest='action', required=True)

    p_pol = sub.add_parser('policy', help='Show, update, or reset next-observation policy (instant rollback)')
    p_pol.add_argument('--mode', choices=VALID_MODES, default=None)
    p_pol.add_argument('--min-confidence', type=float, default=None, dest='min_confidence')
    p_pol.add_argument('--min-margin', type=float, default=None, dest='min_margin')
    p_pol.add_argument('--reset', action='store_true')
    p_pol.add_argument('--json', action='store_true', dest='as_json')

    p_dec = sub.add_parser('decide', help='Dry-run Arm B / shadow next-observation classification on one state (0 calls)')
    p_dec.add_argument('--text', required=True, help='Task instruction')
    p_dec.add_argument('--read-path', default='relay/config.py', dest='read_path', help='Path already read in prefix')
    p_dec.add_argument('--has-more-pages', action='store_true', dest='has_more_pages')
    p_dec.add_argument('--refusals', type=int, default=0)
    p_dec.add_argument('--omitted', type=int, default=0)
    p_dec.add_argument('--budget', type=int, default=DEFAULT_STEP_BUDGET)
    p_dec.add_argument('--json', action='store_true', dest='as_json')

    p_eval = sub.add_parser('eval', help='Run AQA-12 A vs B vs C evaluation over real custody episodes')
    p_eval.add_argument('--custody-root', type=Path, default=None, dest='custody_root')
    p_eval.add_argument('--limit', type=int, default=120, help='Max custody sessions to mine (default: 120)')
    p_eval.add_argument('--dev-size', type=int, default=6, dest='dev_size', help='Dev split size (default: 6 per AQA-12)')
    p_eval.add_argument('--live-jev', action='store_true', dest='live_jev')
    p_eval.add_argument('--max-spend-usd', type=float, default=None, dest='max_spend_usd')
    p_eval.add_argument('--min-confidence', type=float, default=DEFAULT_MIN_CONFIDENCE, dest='min_confidence')
    p_eval.add_argument('--min-margin', type=float, default=DEFAULT_MIN_MARGIN, dest='min_margin')
    p_eval.add_argument('--out', type=Path, default=None)
    p_eval.add_argument('--json', action='store_true', dest='as_json')

    args = parser.parse_args(argv)
    try:
        if args.action == 'policy':
            if any(v is not None for v in (args.mode, args.min_confidence, args.min_margin)) or args.reset:
                pol = set_next_obs_policy(
                    mode=args.mode,
                    min_confidence=args.min_confidence,
                    min_margin=args.min_margin,
                    reset=bool(args.reset),
                )
            else:
                pol = get_next_obs_policy()
            if args.as_json:
                print(json.dumps(pol, indent=2, ensure_ascii=False))
            else:
                print(
                    f"Next-observation planner policy ({pol['source']}): mode={pol['mode']}, "
                    f"min_confidence={pol['min_confidence']}, min_margin={pol['min_margin']} "
                    f"[{pol['subhypothesis']}]"
                )
            return 0

        if args.action == 'decide':
            cited = extract_cited_paths(args.text)
            rp = _norm_path(args.read_path)
            uncovered = [p for p in cited if p != rp and not rp.endswith('/' + p) and not p.endswith('/' + rp)]
            state = {
                'instruction': args.text,
                'cited_paths': cited,
                'uncovered_cited_paths': uncovered,
                'prefix_reads_count': 1,
                'prefix_read_summary': {'path': rp, 'start': 1, 'end': 100, 'has_more_pages': bool(args.has_more_pages)},
                'prefix_has_more_pages': bool(args.has_more_pages),
                'prefix_refusals_or_failed_verifies': int(args.refusals),
                'omitted_context_count': int(args.omitted),
                'remaining_step_budget': int(args.budget),
            }
            dec = decide_next_observation(state, policy_override={'mode': 'shadow', 'min_confidence': DEFAULT_MIN_CONFIDENCE, 'min_margin': DEFAULT_MIN_MARGIN})
            if args.as_json:
                print(json.dumps(dec, indent=2, ensure_ascii=False))
            else:
                print(
                    f"Next-observation dry-run: {dec['classification']} -> {dec['selected_action']} "
                    f"(reason={dec['reason']}, arm_a={dec['arm_a_action']}, arm_b={dec['arm_b_action']}, "
                    f"branch_recorded_before_action=yes)"
                )
            return 0

        rep = evaluate_next_observation_planner(
            custody_root=args.custody_root,
            limit=args.limit,
            dev_size=args.dev_size,
            live_jev=bool(args.live_jev),
            max_spend_usd=args.max_spend_usd,
            min_confidence=args.min_confidence,
            min_margin=args.min_margin,
        )
        if args.out is not None:
            out_path = args.out.absolute()
            _no_links(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        if args.as_json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(format_eval_report(rep))
        return 0
    except (OSError, ValueError) as exc:
        print(f'next-obs: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
