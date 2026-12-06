"""DEC-13 offline doubly-robust (IPS / SNIPS / DR) routing policy evaluator and real-custody paired-mass auditor.

Strictly read-only and non-authoritative (`STEERS_ROUTING = False`, `authority_granted = False`):
- Enforces real logged propensities (`0 < propensity <= 1.0`) and refuses single-arm deterministic logs as
  counterfactual proof (`INCONCLUSIVE_SINGLE_ARM_LOGGING`).
- Enforces hard RETIRE vetoes: refuses post-inference permission filtering and cross-universe probability comparison.
- Reports clipping diagnostics, Kish effective sample size (ESS), 95% confidence intervals, and OOD stratum shift.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path

SCHEMA = 'tare.tools/routing-offline-eval/1'
CUSTODY_AUDIT_SCHEMA = 'tare.tools/routing-paired-mass-audit/1'
STEERS_ROUTING = False
DEFAULT_CLIP_MAX = 10.0
DEFAULT_MIN_ESS = 30.0
MAX_TV_DISTANCE = 0.25
MAX_UNSEEN_MASS = 0.10
_SKIP_DIRS = frozenset({'wt', 'worktree-adds', '.git', '__pycache__', 'node_modules'})
_MAX_FILE_BYTES = 4 * 1024 * 1024


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
    except OSError:
        return True


def _validate_episode(ep: dict, idx: int) -> dict:
    if not isinstance(ep, dict):
        raise ValueError(f'episode[{idx}] must be a mapping')
    arm = ep.get('logged_arm')
    if not isinstance(arm, str) or not arm.strip():
        raise ValueError(f'episode[{idx}].logged_arm must be a non-empty string')
    prop = ep.get('propensity')
    if type(prop) not in (int, float) or math.isnan(float(prop)) or not (0.0 < float(prop) <= 1.0):
        raise ValueError(f'episode[{idx}].propensity must be in (0, 1]')
    reward = ep.get('reward')
    if type(reward) not in (int, float) or math.isnan(float(reward)) or math.isinf(float(reward)):
        raise ValueError(f'episode[{idx}].reward must be a finite number')
    eligible = ep.get('eligible_arms')
    if not isinstance(eligible, (list, tuple)) or not eligible or not all(isinstance(a, str) and a.strip() for a in eligible):
        raise ValueError(f'episode[{idx}].eligible_arms must be a non-empty list of arm IDs')
    if arm not in eligible:
        raise ValueError(f'episode[{idx}].logged_arm {arm!r} is not in eligible_arms')
    cand_probs = ep.get('candidate_probs')
    if not isinstance(cand_probs, dict) or not cand_probs:
        raise ValueError(f'episode[{idx}].candidate_probs must be a non-empty mapping')
    prob_sum = 0.0
    for k, v in cand_probs.items():
        if not isinstance(k, str) or type(v) not in (int, float) or math.isnan(float(v)) or float(v) < 0.0:
            raise ValueError(f'episode[{idx}].candidate_probs[{k!r}] must be a non-negative number')
        prob_sum += float(v)
    if abs(prob_sum - 1.0) > 1e-4:
        raise ValueError(f'episode[{idx}].candidate_probs must sum to 1.0 (got {prob_sum:.6f})')
    q_hat = ep.get('q_hat')
    if q_hat is not None:
        if not isinstance(q_hat, dict):
            raise ValueError(f'episode[{idx}].q_hat must be a mapping when provided')
        for k, v in q_hat.items():
            if type(v) not in (int, float) or math.isnan(float(v)) or math.isinf(float(v)):
                raise ValueError(f'episode[{idx}].q_hat[{k!r}] must be a finite number')
    return {
        'episode_id': str(ep.get('episode_id') or f'ep-{idx}'),
        'stratum': str(ep.get('stratum') or 'default'),
        'universe_id': str(ep.get('universe_id') or 'default'),
        'logged_arm': arm,
        'propensity': float(prop),
        'reward': float(reward),
        'eligible_arms': list(eligible),
        'candidate_probs': {k: float(v) for k, v in cand_probs.items()},
        'q_hat': {k: float(v) for k, v in q_hat.items()} if q_hat is not None else {},
    }


def _ood_shift(train_strata: list[str] | None, eval_strata: list[str]) -> dict:
    if not train_strata or not eval_strata:
        return {'checked': False, 'tv_distance': None, 'unseen_mass': None, 'shift_detected': False}
    t_counts: dict[str, int] = {}
    for s in train_strata:
        t_counts[s] = t_counts.get(s, 0) + 1
    e_counts: dict[str, int] = {}
    for s in eval_strata:
        e_counts[s] = e_counts.get(s, 0) + 1
    nt, ne = float(len(train_strata)), float(len(eval_strata))
    all_keys = set(t_counts) | set(e_counts)
    tv = 0.5 * sum(abs(t_counts.get(k, 0) / nt - e_counts.get(k, 0) / ne) for k in all_keys)
    unseen = sum(e_counts[k] for k in e_counts if k not in t_counts) / ne
    return {
        'checked': True,
        'tv_distance': round(tv, 4),
        'unseen_mass': round(unseen, 4),
        'shift_detected': bool(tv > MAX_TV_DISTANCE or unseen > MAX_UNSEEN_MASS),
    }


def _ci95(values: list[float]) -> dict:
    n = len(values)
    if n == 0:
        return {'mean': None, 'se': None, 'ci_low': None, 'ci_high': None}
    mean = sum(values) / n
    if n == 1:
        return {'mean': round(mean, 6), 'se': None, 'ci_low': None, 'ci_high': None}
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    se = math.sqrt(var / n)
    margin = 1.96 * se
    return {
        'mean': round(mean, 6),
        'se': round(se, 6),
        'ci_low': round(mean - margin, 6),
        'ci_high': round(mean + margin, 6),
    }


def evaluate_offline_policy(
    episodes: list[dict],
    *,
    clip_max: float = DEFAULT_CLIP_MAX,
    min_ess: float = DEFAULT_MIN_ESS,
    train_strata: list[str] | None = None,
    post_inference_permission_filter: bool = False,
) -> dict:
    """Evaluate a candidate routing policy offline via IPS, SNIPS, DM, and Doubly Robust (DR) estimators.

    Hard RETIRE vetoes:
    - `post_inference_permission_filter=True` -> immediate `RETIRE_VETO_POST_INFERENCE_PERMISSION_FILTER`.
    - Candidate places positive probability mass on any arm outside `eligible_arms` -> `RETIRE_VETO_INELIGIBLE_ARM_MASS`.
    - Multiple incompatible `universe_id` values compared in one probability pool -> `RETIRE_VETO_CROSS_UNIVERSE`.
    """
    if type(clip_max) not in (int, float) or float(clip_max) <= 0.0:
        raise ValueError('clip_max must be a positive number')
    if type(min_ess) not in (int, float) or float(min_ess) <= 0.0:
        raise ValueError('min_ess must be a positive number')
    if type(post_inference_permission_filter) is not bool:
        raise ValueError('post_inference_permission_filter must be a boolean')
    if not isinstance(episodes, (list, tuple)) or not episodes:
        raise ValueError('episodes must be a non-empty sequence')

    validated = [_validate_episode(ep, i) for i, ep in enumerate(episodes)]
    vetoes: list[str] = []

    if post_inference_permission_filter:
        vetoes.append('RETIRE_VETO_POST_INFERENCE_PERMISSION_FILTER')

    universes = sorted({ep['universe_id'] for ep in validated})
    if len(universes) > 1:
        vetoes.append('RETIRE_VETO_CROSS_UNIVERSE')

    ineligible_mass_episodes = 0
    for ep in validated:
        eligible_set = set(ep['eligible_arms'])
        if any(prob > 0.0 and arm not in eligible_set for arm, prob in ep['candidate_probs'].items()):
            ineligible_mass_episodes += 1
    if ineligible_mass_episodes > 0:
        vetoes.append('RETIRE_VETO_INELIGIBLE_ARM_MASS')

    n = len(validated)
    logged_arms = sorted({ep['logged_arm'] for ep in validated})
    deterministic_prop_count = sum(ep['propensity'] >= 0.9999 for ep in validated)
    zero_overlap_episodes = sum(
        ep['propensity'] >= 0.9999 and ep['candidate_probs'].get(ep['logged_arm'], 0.0) < 0.9999
        for ep in validated
    )
    deterministic_no_support = (deterministic_prop_count / n) >= 0.95 or (zero_overlap_episodes / n) >= 0.05

    raw_weights: list[float] = []
    clipped_weights: list[float] = []
    ips_terms: list[float] = []
    dm_terms: list[float] = []
    dr_terms: list[float] = []
    dr_unclipped_lift_terms: list[float] = []
    lift_dr_terms: list[float] = []
    baseline_rewards: list[float] = []
    clipped_count = 0

    for ep in validated:
        arm = ep['logged_arm']
        pi_a = ep['candidate_probs'].get(arm, 0.0)
        w_raw = pi_a / ep['propensity']
        if w_raw > float(clip_max):
            clipped_count += 1
            w = float(clip_max)
        else:
            w = w_raw
        raw_weights.append(w_raw)
        clipped_weights.append(w)

        r = ep['reward']
        baseline_rewards.append(r)
        ips_terms.append(w * r)

        q_map = ep['q_hat']
        dm_val = sum(prob * q_map.get(a, 0.0) for a, prob in ep['candidate_probs'].items())
        q_logged = q_map.get(arm, 0.0)
        dr_val = dm_val + w * (r - q_logged)
        dr_unclipped = dm_val + w_raw * (r - q_logged)
        dm_terms.append(dm_val)
        dr_terms.append(dr_val)
        lift_dr_terms.append(dr_val - r)
        dr_unclipped_lift_terms.append(dr_unclipped - r)

    sum_w = sum(clipped_weights)
    sum_w2 = sum(w * w for w in clipped_weights)
    ess = (sum_w * sum_w / sum_w2) if sum_w2 > 0.0 else 0.0
    snips_val = (sum(w * r for w, r in zip(clipped_weights, baseline_rewards)) / sum_w) if sum_w > 0.0 else None

    ips_stats = _ci95(ips_terms)
    dm_stats = _ci95(dm_terms)
    dr_stats = _ci95(dr_terms)
    baseline_stats = _ci95(baseline_rewards)
    lift_stats = _ci95(lift_dr_terms)
    unclipped_lift_stats = _ci95(dr_unclipped_lift_terms)
    ood = _ood_shift(train_strata, [ep['stratum'] for ep in validated])

    clipping_bias_risk = bool(
        clipped_count > 0
        and (
            (clipped_count / n) > 0.05
            or unclipped_lift_stats['ci_low'] is None
            or unclipped_lift_stats['ci_low'] <= 0.0
        )
    )

    if vetoes:
        verdict = vetoes[0]
    elif deterministic_no_support:
        verdict = 'INCONCLUSIVE_SINGLE_ARM_LOGGING'
    elif ess < float(min_ess):
        verdict = 'INCONCLUSIVE_LOW_ESS'
    elif ood['shift_detected']:
        verdict = 'INCONCLUSIVE_OOD_SHIFT'
    elif clipping_bias_risk and lift_stats['ci_low'] is not None and lift_stats['ci_low'] > 0.0:
        verdict = 'INCONCLUSIVE_CLIPPING_BIAS'
    elif lift_stats['ci_low'] is not None and lift_stats['ci_low'] > 0.0:
        verdict = 'CANDIDATE_PROMISING_OFFLINE'
    else:
        verdict = 'KEEP_BASELINE'

    result = {
        'schema': SCHEMA,
        'authority_granted': False,
        'steers_routing': STEERS_ROUTING,
        'auto_adopted': False,
        'episode_count': n,
        'logged_arms': logged_arms,
        'universes': universes,
        'vetoes': vetoes,
        'ineligible_mass_episodes': ineligible_mass_episodes,
        'single_arm_deterministic': deterministic_no_support,
        'zero_overlap_episodes': zero_overlap_episodes,
        'propensity_diagnostics': {
            'clip_max': float(clip_max),
            'clipped_count': clipped_count,
            'clipped_fraction': round(clipped_count / n, 4),
            'max_raw_weight': round(max(raw_weights), 4),
            'effective_sample_size': round(ess, 2),
            'min_ess_required': float(min_ess),
            'clipping_bias_risk': clipping_bias_risk,
        },
        'ood_shift': ood,
        'estimators': {
            'logging_baseline': baseline_stats,
            'ips': ips_stats,
            'snips': round(snips_val, 6) if snips_val is not None else None,
            'dm': dm_stats,
            'dr': dr_stats,
            'dr_lift_vs_logging': lift_stats,
            'dr_unclipped_lift_vs_logging': unclipped_lift_stats,
        },
        'verdict': verdict,
    }
    digest_bytes = json.dumps(result, sort_keys=True, ensure_ascii=False).encode('utf-8')
    result['evaluation_sha256'] = hashlib.sha256(digest_bytes).hexdigest()
    return result


def audit_custody_paired_mass(storage=None, *, min_paired_episodes: int = 50) -> dict:
    """Strictly read-only audit of real custody storage for DEC-13 counterfactual / paired routing support.

    Distinguishes single-arm deterministic sessions from genuinely paired challenger/shadow comparisons with
    recorded propensities, preventing premature policy training on confounded single-arm logs.
    """
    if storage is None:
        from .native_installation import storage_root
        root = Path(storage_root())
    else:
        root = Path(storage)

    sessions_total = 0
    single_arm_sessions = 0
    paired_challenger_records = 0
    paired_with_valid_propensity = 0
    propensity_logged_records = 0
    arms_by_role: dict[str, set[str]] = {}
    routes_seen: dict[str, int] = {}

    def _valid_exploring_propensity(val) -> bool:
        return type(val) in (int, float) and not math.isnan(float(val)) and (0.0 < float(val) < 1.0)

    if root.is_dir() and not _is_reparse_or_symlink(root):
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not _is_reparse_or_symlink(current / d))
            if 'native-agent.json' in filenames:
                p = current / 'native-agent.json'
                if not _is_reparse_or_symlink(p):
                    try:
                        if p.stat().st_size <= _MAX_FILE_BYTES:
                            st = json.loads(p.read_text(encoding='utf-8'))
                            if isinstance(st, dict):
                                sessions_total += 1
                                dep = st.get('deployment') if isinstance(st.get('deployment'), dict) else {}
                                cfg = st.get('config') if isinstance(st.get('config'), dict) else {}
                                route_id = str(dep.get('id') or 'unknown')
                                role = str(st.get('conversation_role') or cfg.get('role') or 'unknown').lower()
                                routes_seen[route_id] = routes_seen.get(route_id, 0) + 1
                                arms_by_role.setdefault(role, set()).add(route_id)
                                if _valid_exploring_propensity(st.get('routing_propensity')):
                                    propensity_logged_records += 1
                                else:
                                    single_arm_sessions += 1
                    except (OSError, ValueError):
                        pass
            for fname in filenames:
                if fname.endswith('.json') and ('challenger' in fname.lower() or 'pair' in fname.lower()):
                    p = current / fname
                    if not _is_reparse_or_symlink(p):
                        try:
                            if p.stat().st_size <= _MAX_FILE_BYTES:
                                data = json.loads(p.read_text(encoding='utf-8'))
                                if isinstance(data, dict) and (
                                    'challenger' in str(data.get('schema', '')).lower()
                                    or ('baseline' in data and 'challenger' in data)
                                    or ('arm_a' in data and 'arm_b' in data)
                                ):
                                    paired_challenger_records += 1
                                    if _valid_exploring_propensity(data.get('propensity')):
                                        paired_with_valid_propensity += 1
                                        propensity_logged_records += 1
                        except (OSError, ValueError):
                            pass

    ready = paired_with_valid_propensity >= min_paired_episodes
    status = 'READY_FOR_OFFLINE_DR_TRAINING' if ready else 'OBSERVE_INSUFFICIENT_PAIRED_PROPENSITY_MASS'
    return {
        'schema': CUSTODY_AUDIT_SCHEMA,
        'authority_granted': False,
        'steers_routing': STEERS_ROUTING,
        'storage_written': False,
        'storage_root': str(root),
        'sessions_total': sessions_total,
        'single_arm_deterministic_sessions': single_arm_sessions,
        'paired_challenger_records': paired_challenger_records,
        'paired_with_valid_propensity': paired_with_valid_propensity,
        'propensity_logged_records': propensity_logged_records,
        'min_paired_episodes_required': min_paired_episodes,
        'distinct_routes': len(routes_seen),
        'routes_by_role': {k: sorted(v) for k, v in sorted(arms_by_role.items())},
        'status': status,
    }


def render_custody_audit_markdown(audit: dict) -> str:
    lines = [
        '# DEC-13 Custody Paired-Mass & Propensity Audit (Read-Only)',
        '',
        f"- Status: **`{audit['status']}`** (`steers_routing={audit['steers_routing']}`, `authority_granted={audit['authority_granted']}`)",
        f"- Sessions scanned: `{audit['sessions_total']}` (single-arm deterministic: `{audit['single_arm_deterministic_sessions']}`)",
        f"- Paired challenger records: `{audit['paired_challenger_records']}` · Logged propensities: `{audit['propensity_logged_records']}` / `{audit['min_paired_episodes_required']}` required",
        f"- Distinct routes observed: `{audit['distinct_routes']}`",
    ]
    return '\n'.join(lines)


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description='DEC-13 offline doubly-robust routing evaluator and custody auditor.')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_aud = sub.add_parser('audit-custody', help='Audit real custody for paired propensity support.')
    p_aud.add_argument('--storage', type=Path, default=None)
    p_aud.add_argument('--min-paired', type=int, default=50)
    p_aud.add_argument('--format', choices=('md', 'json'), default='md')
    p_ev = sub.add_parser('evaluate', help='Evaluate a logged-episodes JSON file offline via IPS/SNIPS/DR.')
    p_ev.add_argument('episodes_json', type=Path)
    p_ev.add_argument('--clip-max', type=float, default=DEFAULT_CLIP_MAX)
    p_ev.add_argument('--min-ess', type=float, default=DEFAULT_MIN_ESS)
    args = parser.parse_args(argv)
    if args.cmd == 'audit-custody':
        rep = audit_custody_paired_mass(storage=args.storage, min_paired_episodes=args.min_paired)
        print(json.dumps(rep, indent=2, ensure_ascii=False) if args.format == 'json' else render_custody_audit_markdown(rep))
        return 0
    eps = json.loads(args.episodes_json.read_text(encoding='utf-8'))
    rep = evaluate_offline_policy(eps, clip_max=args.clip_max, min_ess=args.min_ess)
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
