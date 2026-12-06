"""Offline unit tests for DEC-13 doubly-robust offline routing evaluator and custody paired-mass auditor."""
import json
import random

import pytest

from relay import routing_offline_eval as roe


def _synthetic_logged_episodes(n: int = 80, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    eps = []
    # Arm B genuinely achieves higher reward (0.85) than Arm A (0.45); logging policy explores 50/50.
    for i in range(n):
        logged = 'arm-a' if i % 2 == 0 else 'arm-b'
        base = 0.45 if logged == 'arm-a' else 0.85
        noise = rng.uniform(-0.08, 0.08)
        eps.append({
            'episode_id': f'ep-{i}',
            'stratum': 'code' if i % 3 else 'plan',
            'universe_id': 'u1',
            'logged_arm': logged,
            'propensity': 0.5,
            'reward': round(base + noise, 4),
            'eligible_arms': ['arm-a', 'arm-b'],
            'candidate_probs': {'arm-a': 0.1, 'arm-b': 0.9},
            'q_hat': {'arm-a': 0.45, 'arm-b': 0.85},
        })
    return eps


def test_doubly_robust_evaluator_detects_positive_lift_with_ess_and_ci():
    eps = _synthetic_logged_episodes(80)
    rep = roe.evaluate_offline_policy(eps, min_ess=30.0, train_strata=[e['stratum'] for e in eps])
    assert rep['schema'] == roe.SCHEMA
    assert rep['authority_granted'] is False
    assert rep['steers_routing'] is False
    assert rep['auto_adopted'] is False
    assert rep['vetoes'] == []
    assert rep['verdict'] == 'CANDIDATE_PROMISING_OFFLINE'
    assert rep['estimators']['dr']['mean'] > rep['estimators']['logging_baseline']['mean']
    assert rep['estimators']['dr_lift_vs_logging']['ci_low'] > 0.0
    assert rep['propensity_diagnostics']['effective_sample_size'] >= 30.0
    assert rep['ood_shift']['shift_detected'] is False


def test_hard_retire_vetoes_and_single_arm_and_ood_gates():
    eps = _synthetic_logged_episodes(60)

    # 1. Post-inference permission filtering triggers hard RETIRE veto.
    r1 = roe.evaluate_offline_policy(eps, post_inference_permission_filter=True)
    assert r1['verdict'] == 'RETIRE_VETO_POST_INFERENCE_PERMISSION_FILTER'

    # 2. Ineligible arm probability mass triggers hard RETIRE veto.
    bad_arm = [dict(eps[0], candidate_probs={'arm-a': 0.5, 'forbidden-arm': 0.5}), *eps[1:]]
    r2 = roe.evaluate_offline_policy(bad_arm)
    assert r2['verdict'] == 'RETIRE_VETO_INELIGIBLE_ARM_MASS'
    assert r2['ineligible_mass_episodes'] == 1

    # 3. Cross-universe comparison triggers hard RETIRE veto.
    cross_u = [dict(eps[0], universe_id='u2'), *eps[1:]]
    r3 = roe.evaluate_offline_policy(cross_u)
    assert r3['verdict'] == 'RETIRE_VETO_CROSS_UNIVERSE'

    # 4. Single-arm deterministic logging cannot claim counterfactual lift.
    single = [
        {
            'episode_id': f's-{i}', 'logged_arm': 'arm-a', 'propensity': 1.0, 'reward': 0.6,
            'eligible_arms': ['arm-a', 'arm-b'], 'candidate_probs': {'arm-a': 0.0, 'arm-b': 1.0},
            'q_hat': {'arm-a': 0.6, 'arm-b': 0.95},
        }
        for i in range(40)
    ]
    r4 = roe.evaluate_offline_policy(single)
    assert r4['verdict'] == 'INCONCLUSIVE_SINGLE_ARM_LOGGING'

    # 5. Severe OOD shift blocks promotion verdict.
    r5 = roe.evaluate_offline_policy(eps, train_strata=['unseen-only'] * 40)
    assert r5['ood_shift']['shift_detected'] is True
    assert r5['verdict'] == 'INCONCLUSIVE_OOD_SHIFT'

    # 5b. Contextual deterministic logging (propensity=1 on alternating arms) is still rejected.
    ctx_det = [
        {
            'episode_id': f'c-{i}', 'logged_arm': 'arm-a' if i % 2 == 0 else 'arm-b',
            'propensity': 1.0, 'reward': 0.5, 'eligible_arms': ['arm-a', 'arm-b'],
            'candidate_probs': {'arm-a': 0.5, 'arm-b': 0.5},
            'q_hat': {'arm-a': 0.5 if i % 2 == 0 else 1.0, 'arm-b': 1.0 if i % 2 == 0 else 0.5},
        }
        for i in range(60)
    ]
    assert roe.evaluate_offline_policy(ctx_det)['verdict'] == 'INCONCLUSIVE_SINGLE_ARM_LOGGING'

    # 5c. Clipped DR bias cannot falsely recommend a worse policy.
    biased_clip = []
    for i in range(200):
        if i % 100 == 0:
            biased_clip.append({
                'episode_id': f'b-{i}', 'logged_arm': 'arm-a', 'propensity': 0.01, 'reward': 0.0,
                'eligible_arms': ['arm-a', 'arm-b'], 'candidate_probs': {'arm-a': 0.5, 'arm-b': 0.5},
                'q_hat': {'arm-a': 1.0, 'arm-b': 0.5},
            })
        else:
            biased_clip.append({
                'episode_id': f'b-{i}', 'logged_arm': 'arm-b', 'propensity': 0.99, 'reward': 0.5,
                'eligible_arms': ['arm-a', 'arm-b'], 'candidate_probs': {'arm-a': 0.5, 'arm-b': 0.5},
                'q_hat': {'arm-a': 1.0, 'arm-b': 0.5},
            })
    assert roe.evaluate_offline_policy(biased_clip, clip_max=10.0)['verdict'] == 'INCONCLUSIVE_CLIPPING_BIAS'

    # 6. Invalid probability sum / invalid propensity fails closed.
    with pytest.raises(ValueError, match='sum to 1.0'):
        roe.evaluate_offline_policy([dict(eps[0], candidate_probs={'arm-a': 0.3, 'arm-b': 0.3})])
    with pytest.raises(ValueError, match='propensity'):
        roe.evaluate_offline_policy([dict(eps[0], propensity=0.0)])


def test_audit_custody_paired_mass_read_only(tmp_path):
    sdir = tmp_path / 'agent-sessions' / 's1'
    sdir.mkdir(parents=True)
    (sdir / 'native-agent.json').write_text(json.dumps({
        'session_id': 's1', 'config': {'role': 'implementer'}, 'deployment': {'id': 'route-a'},
    }), encoding='utf-8')
    audit = roe.audit_custody_paired_mass(storage=tmp_path, min_paired_episodes=10)
    assert audit['schema'] == roe.CUSTODY_AUDIT_SCHEMA
    assert audit['storage_written'] is False
    assert audit['sessions_total'] == 1
    assert audit['single_arm_deterministic_sessions'] == 1
    assert audit['status'] == 'OBSERVE_INSUFFICIENT_PAIRED_PROPENSITY_MASS'
    assert 'DEC-13' in roe.render_custody_audit_markdown(audit)
