"""Offline tests for DEC-05 deterministic clear-case + bounded residual delegation routing."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from relay import residual_routing as rr
from relay import turn_engine as engine
from relay import work_units
import tare_ops


def _classified_tiers():
    eligible = {0: ['local-cheap'], 1: ['hosted-mid'], 2: ['hosted-frontier']}
    descs = {
        0: [{'route': 'local-cheap', 'model': 'swift27b', 'protocol': 'openai-chat'}],
        1: [{'route': 'hosted-mid', 'model': 'sonnet-mid', 'protocol': 'anthropic'}],
        2: [{'route': 'hosted-frontier', 'model': 'opus-frontier', 'protocol': 'anthropic'}],
    }
    classes = {0: {'cheap'}, 1: {'middling'}, 2: {'frontier'}}
    return eligible, descs, classes


def test_policy_defaults_persistence_env_override_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING', raising=False)
    default_pol = rr.get_residual_policy(storage_root=tmp_path)
    assert default_pol['initial_mode'] == 'residual'
    assert default_pol['unit_mode'] == 'shadow'
    assert default_pol['min_confidence'] == rr.DEFAULT_MIN_CONFIDENCE
    assert default_pol['min_margin'] == rr.DEFAULT_MIN_MARGIN
    assert default_pol['source'] == 'default'

    updated = rr.set_residual_policy(
        unit_mode='residual',
        initial_mode='shadow',
        min_confidence=0.72,
        min_margin=0.20,
        storage_root=tmp_path,
    )
    assert updated['unit_mode'] == 'residual'
    assert updated['initial_mode'] == 'shadow'
    assert updated['min_confidence'] == 0.72
    assert updated['min_margin'] == 0.20
    assert updated['source'] == 'stored'

    # Instant rollback via env override without mutating stored file.
    monkeypatch.setenv('TARE_RESIDUAL_ROUTING', 'off')
    overridden = rr.get_residual_policy(storage_root=tmp_path)
    assert overridden['unit_mode'] == 'off'
    assert overridden['initial_mode'] == 'off'
    assert overridden['source'] == 'env'
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING')
    assert rr.get_residual_policy(storage_root=tmp_path)['unit_mode'] == 'residual'

    reset = rr.set_residual_policy(reset=True, storage_root=tmp_path)
    assert reset['source'] == 'default'
    assert reset['unit_mode'] == 'shadow'

    with pytest.raises(ValueError):
        rr.set_residual_policy(unit_mode='invalid', storage_root=tmp_path)
    with pytest.raises(ValueError):
        rr.set_residual_policy(min_confidence=1.5, storage_root=tmp_path)


def test_initial_clear_cases_cost_zero_model_calls_and_residual_invokes_jev() -> None:
    eligible, descs, classes = _classified_tiers()
    calls: list[dict] = []

    def fake_assess(req: dict) -> dict:
        calls.append(req)
        assert rr.ABSTAIN_OPTION in req['options']
        return {
            'choice': 'tier_1',
            'probabilities': {'tier_0': 0.1, 'tier_1': 0.8, 'tier_2': 0.05, rr.ABSTAIN_OPTION: 0.05},
            'model_identity': {'model': engine.HOSTED_JEV_MODEL},
            'usage': {'input_tokens': 250},
        }

    # 1. Clear trivial request -> tier 0 at ZERO model calls.
    triv = rr.decide_initial_tier(eligible, descs, classes, 'Fix typo in docs/README.md', assess_fn=fake_assess)
    assert triv['selected_tier'] == 0
    assert triv['source'] == 'deterministic_clear'
    assert triv['reason'] == 'clear_trivial_bounded_request'
    assert triv['residual_receipt']['called_model'] is False
    assert calls == []

    # 2. Clear high-risk security/confinement request -> frontier tier 2 at ZERO model calls.
    sec = rr.decide_initial_tier(
        eligible, descs, classes,
        'Audit sandbox confinement and OAuth permission invariants across gateway.',
        assess_fn=fake_assess,
    )
    assert sec['selected_tier'] == 2
    assert sec['source'] == 'deterministic_clear'
    assert sec['reason'] == 'clear_high_risk_or_broad_scope'
    assert sec['residual_receipt']['called_model'] is False
    assert calls == []

    # 3. Borderline residual task -> invokes JEV once with explicit abstain option.
    res = rr.decide_initial_tier(
        eligible, descs, classes,
        'Update parser edge case for quoted YAML arrays in relay/config.py and add tests.',
        assess_fn=fake_assess,
    )
    assert len(calls) == 1
    assert res['selected_tier'] == 1
    assert res['source'] == 'hosted_jev'
    assert res['residual_receipt']['classification'] == 'RESIDUAL_AMBIGUOUS'
    assert res['residual_receipt']['called_model'] is True
    assert res['residual_receipt']['confidence'] == 0.8
    assert res['residual_receipt']['margin'] == 0.7
    # Ensure zero prompt text leaked into persisted receipt.
    assert 'quoted YAML arrays' not in json.dumps(res['residual_receipt'])


@pytest.mark.parametrize('mode,expected_reason', [
    ('explicit_abstain', 'abstained_explicit'),
    ('low_confidence', 'abstained_low_confidence'),
    ('low_margin', 'abstained_low_margin'),
])
def test_residual_abstention_and_calibration_floors_fallback_to_arm_b(mode: str, expected_reason: str) -> None:
    eligible, descs, classes = _classified_tiers()

    def fake_assess(req: dict) -> dict:
        if mode == 'explicit_abstain':
            probs = {'tier_0': 0.1, 'tier_1': 0.1, 'tier_2': 0.1, rr.ABSTAIN_OPTION: 0.7}
            choice = rr.ABSTAIN_OPTION
        elif mode == 'low_confidence':
            probs = {'tier_0': 0.2, 'tier_1': 0.45, 'tier_2': 0.2, rr.ABSTAIN_OPTION: 0.15}
            choice = 'tier_1'
        else:  # low_margin (0.52 vs 0.44 -> margin 0.08 < 0.15, even with min_confidence=0.50)
            probs = {'tier_0': 0.44, 'tier_1': 0.52, 'tier_2': 0.02, rr.ABSTAIN_OPTION: 0.02}
            choice = 'tier_1'
        return {
            'choice': choice,
            'probabilities': probs,
            'model_identity': {'model': engine.HOSTED_JEV_MODEL},
            'usage': {'input_tokens': 150},
        }

    pol = {'initial_mode': 'residual', 'unit_mode': 'shadow', 'min_confidence': 0.50 if mode == 'low_margin' else 0.60, 'min_margin': 0.15}
    res = rr.decide_initial_tier(
        eligible, descs, classes,
        'Investigate flaky parser edge case in module handler.',
        policy_override=pol,
        assess_fn=fake_assess,
    )
    assert res['selected_tier'] == 0  # fell back to Arm B baseline
    assert res['source'] == 'policy'
    assert res['reason'] == expected_reason
    assert res['residual_receipt']['abstained'] is True


def test_unit_delegation_clear_cases_vs_residual_shadow_and_active() -> None:
    candidates = [
        {'route': 'local-27b', 'model': 'swift27b', 'model_class': 'cheap', 'surplus_lapsing': False},
        {'route': 'hosted-mid', 'model': 'sonnet-mid', 'model_class': 'middling', 'surplus_lapsing': False},
        {'route': 'hosted-top', 'model': 'opus-top', 'model_class': 'frontier', 'surplus_lapsing': False},
    ]

    # Clear overrides never trigger residual call: pin, critical, retry, frontier floor.
    for extra, want_reason in [
        ({'has_explicit_pin': True, 'needs': None}, 'explicit_pin_or_choice'),
        ({'critical': True, 'needs': 'cheap'}, 'critical_requires_best'),
        ({'retry': True, 'needs': None}, 'retry_escalation_ladder'),
        ({'needs': 'frontier'}, 'frontier_floor_explicit'),
        ({'skill_min_model_class': 'frontier', 'needs': None}, 'frontier_floor_explicit'),
        ({'needs': 'cheap', 'instruction': 'Fix typo in docs/README.md', 'target_paths': ['docs/README.md']}, 'clear_trivial_bounded_unit'),
    ]:
        cls = rr.classify_unit_delegation({'instruction': 'Update helper', **extra}, candidates)
        assert cls['classification'] == 'CLEAR_DETERMINISTIC'
        assert cls['reason'] == want_reason

    # Conflict: planner marked needs='cheap' on a 6-file security refactor -> RESIDUAL_AMBIGUOUS!
    ambig_ctx = {
        'instruction': 'Refactor OAuth token verification and sandbox confinement rules across 6 modules.',
        'needs': 'cheap',
        'target_paths': [f'relay/m{i}.py' for i in range(6)],
    }
    shadow = rr.evaluate_unit_delegation(
        ambig_ctx,
        candidates,
        policy_override={'unit_mode': 'shadow', 'initial_mode': 'residual', 'min_confidence': 0.60, 'min_margin': 0.15},
        assess_fn=lambda _r: pytest.fail('shadow mode must not invoke decision model automatically'),
    )
    assert shadow['classification'] == 'RESIDUAL_AMBIGUOUS'
    assert shadow['mode'] == 'shadow'
    assert shadow['called_model'] is False
    assert shadow['apply_preference'] is False
    assert 'cheap_hint_vs_broad_or_risky_scope' in shadow['ambiguity_reasons']

    # Opt-in active residual mode invokes bounded JEV with abstain and recommends frontier cleanly.
    seen_reqs: list[dict] = []

    def pick_frontier(req: dict) -> dict:
        seen_reqs.append(req)
        assert rr.ABSTAIN_OPTION in req['options']
        probs = {k: (0.85 if k == 'class_frontier' else 0.05) for k in req['options']}
        return {
            'choice': 'class_frontier',
            'probabilities': probs,
            'model_identity': {'model': engine.HOSTED_JEV_MODEL},
            'usage': {'input_tokens': 300},
        }

    active = rr.evaluate_unit_delegation(
        ambig_ctx,
        candidates,
        policy_override={'unit_mode': 'residual', 'initial_mode': 'residual', 'min_confidence': 0.60, 'min_margin': 0.15},
        assess_fn=pick_frontier,
    )
    assert len(seen_reqs) == 1
    assert active['mode'] == 'residual'
    assert active['decision_source'] == 'hosted_jev'
    assert active['preferred_class'] == 'frontier'
    assert active['apply_preference'] is True
    assert active['called_model'] is True


def test_work_units_routes_shadow_vs_residual_preserves_fallbacks_and_never_overrides_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING', raising=False)

    profiles = {
        'r-cheap': {'id': 'r-cheap', 'native_profile': {'model': 'swift27b', 'protocol': 'openai-chat'}},
        'r-mid': {'id': 'r-mid', 'native_profile': {'model': 'sonnet-mid', 'protocol': 'anthropic'}},
        'r-top': {'id': 'r-top', 'native_profile': {'model': 'opus-top', 'protocol': 'anthropic'}},
    }
    class_map = {'r-cheap': {'class': 'cheap'}, 'r-mid': {'class': 'middling'}, 'r-top': {'class': 'frontier'}}
    monkeypatch.setattr('relay.native_catalog.select', lambda name: profiles[name])
    monkeypatch.setattr('relay.turn_engine.implementer_tiers', lambda role='implementer': [['r-cheap', 'r-mid', 'r-top']])
    monkeypatch.setattr('relay.turn_engine.surplus_first', lambda names: list(names))
    monkeypatch.setattr('relay.turn_engine.available', lambda name: (profiles[name], None))
    monkeypatch.setattr('relay.execution_scope.refusal', lambda role, dep, name: None)
    monkeypatch.setattr('relay.work_units.lapsing_outside', lambda ladder: [])
    monkeypatch.setattr('relay.model_signals.klass', lambda dep: class_map.get(dep['id']))
    monkeypatch.setattr('relay.model_signals.short', lambda dep, needs, wt=None, kept=None: 0)

    ambig_ctx = {
        'instruction': 'Refactor multi-module concurrency state handling across 6 files.',
        'target_paths': [f'relay/f{i}.py' for i in range(6)],
    }

    # 1. Default shadow mode: records residual receipt, NEVER reorders routes!
    shadow_receipt: dict = {}
    shadow_order = [
        name for name, _ in work_units.routes(
            {}, needs='cheap', residual_context=ambig_ctx, residual_receipt=shadow_receipt,
        )
    ]
    assert shadow_order == ['r-cheap', 'r-mid', 'r-top']
    assert shadow_receipt['mode'] == 'shadow'
    assert shadow_receipt['classification'] == 'RESIDUAL_AMBIGUOUS'

    # 2. Opt-in active residual mode: promotes frontier ahead of cheap/mid while preserving ALL fallback routes.
    rr.set_residual_policy(unit_mode='residual', storage_root=tmp_path)
    monkeypatch.setattr(
        rr,
        'assess_residual_options',
        lambda **kw: {
            'selected_key': 'class_frontier', 'source': 'hosted_jev', 'reason': 'tier_advice',
            'jev_model': engine.HOSTED_JEV_MODEL, 'input_tokens': 200, 'cost_usd': '0.00003',
            'confidence': 0.85, 'margin': 0.70, 'probabilities': None, 'raw_choice': 'class_frontier',
            'abstained': False, 'called': True, 'latency_ms': 12.0,
        },
    )
    active_receipt: dict = {}
    active_order = [
        name for name, _ in work_units.routes(
            {}, needs='cheap', residual_context=ambig_ctx, residual_receipt=active_receipt,
        )
    ]
    assert active_order[0] == 'r-top'
    assert set(active_order) == {'r-cheap', 'r-mid', 'r-top'}  # all fallback routes preserved!
    assert active_receipt['decision_source'] == 'hosted_jev'
    assert active_receipt['preferred_class'] == 'frontier'


def test_turn_engine_initial_choice_fast_paths_classified_tiers_with_zero_jev_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import compute_plane.jev_choice_worker as worker
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING', raising=False)
    monkeypatch.delenv('TARE_JEV_SHADOW', raising=False)
    monkeypatch.setattr('relay.environment.decides', lambda name: True)
    monkeypatch.setattr(engine, 'jev_key', lambda: 'fixture-key')
    monkeypatch.setattr(engine, 'local_judge', lambda: None)

    profiles = {
        'r-cheap': {'id': 'r-cheap', 'native_profile': {'model': 'swift27b', 'protocol': 'openai-chat'}},
        'r-mid': {'id': 'r-mid', 'native_profile': {'model': 'sonnet-mid', 'protocol': 'anthropic'}},
        'r-top': {'id': 'r-top', 'native_profile': {'model': 'opus-top', 'protocol': 'anthropic'}},
    }
    class_map = {'r-cheap': {'class': 'cheap'}, 'r-mid': {'class': 'middling'}, 'r-top': {'class': 'frontier'}}
    tiers = [['r-cheap'], ['r-mid'], ['r-top']]
    monkeypatch.setattr(engine, 'available', lambda name: (profiles[name], None))
    monkeypatch.setattr('relay.execution_scope.refusal', lambda role, dep, name: None)
    monkeypatch.setattr('relay.model_signals.klass', lambda dep: class_map.get(dep['id']))
    monkeypatch.setattr(worker, 'assess', lambda *a, **kw: pytest.fail('clear classified task must not call JEV'))

    # Trivial request -> tier 0 at 0 JEV calls.
    tier0, name0, chosen0, _ = engine.initial_choice(tiers, 'Fix typo in docs/README.md')
    assert tier0 == 0 and name0 == 'r-cheap'
    assert chosen0['native_auto_selection']['decision']['source'] == 'deterministic_clear'
    assert chosen0['native_auto_selection']['decision']['residual_routing']['called_model'] is False

    # High-risk security request -> tier 2 at 0 JEV calls.
    tier2, name2, chosen2, _ = engine.initial_choice(tiers, 'Review sandbox confinement and OAuth security invariants.')
    assert tier2 == 2 and name2 == 'r-top'
    assert chosen2['native_auto_selection']['decision']['source'] == 'deterministic_clear'
    assert chosen2['native_auto_selection']['decision']['residual_routing']['called_model'] is False


def test_dec05_eval_verdict_enforces_paired_outcomes_and_rejects_always_middling(tmp_path: Path) -> None:
    # Build 15 synthetic custody tasks: 9 dev + 6 holdout (all residual).
    # Single-arm observational tasks (only cheap observed) vs paired tasks (cheap + middling observed).
    single_arm_tasks = []
    paired_tasks = []
    for i in range(15):
        is_hard_residual = (i % 2 == 0)
        base = {
            'task_id': f't-{i:02d}',
            'created_at': f'2026-12-01T00:{i:02d}:00Z',
            'instruction': (
                f'Investigate failing multi-step parser regression #{i} and update edge cases cleanly.'
                if is_hard_residual else
                f'Update moderate layout helper #{i} across two parser modules with unit coverage.'
            ),
            'observed_model_class': 'cheap',
            'outcome_status': 'BLOCKED' if is_hard_residual else 'PROPOSED',
            'failed_or_rework': is_hard_residual,
            'known_cost_usd': None,  # local/unpriced: must report monetary_comparison_available=False!
            'known_cost_complete': False,
        }
        single_arm_tasks.append(dict(base))
        paired_tasks.append({
            **base,
            'observed_outcomes_by_class': {
                'cheap': 'FAILED' if is_hard_residual else 'ACCEPTED',
                'middling': 'ACCEPTED',
                'frontier': 'ACCEPTED',
            },
        })

    def smart_assess(req: dict) -> dict:
        hard = 'failing multi-step parser regression' in req['state']
        choice = 'tier_1' if hard else 'tier_0'
        probs = {k: (0.85 if k == choice else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': choice, 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 200}}

    def always_middling_assess(req: dict) -> dict:
        probs = {k: (0.85 if k == 'tier_1' else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': 'tier_1', 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 200}}

    def dumb_assess(req: dict) -> dict:
        probs = {k: (0.85 if k == 'tier_0' else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': 'tier_0', 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 200}}

    # Case 1 (Single-arm observational custody): smart_assess & always_middling MUST NOT earn ADOPT_C without counterfactuals!
    rep_obs_smart = rr.evaluate_residual_routing(tasks=single_arm_tasks, assess_fn=smart_assess)
    assert rep_obs_smart['verdict'] == 'INCONCLUSIVE'
    assert any('COUNTERFACTUAL_OUTCOMES_UNOBSERVED' in r for r in rep_obs_smart['verdict_reasons'])
    assert rep_obs_smart['holdout']['arm_c']['grounded_score'] is None
    assert rep_obs_smart['dataset']['monetary_comparison_available'] is False
    assert any('MONETARY_TASK_COST_INCOMPLETE' in r for r in rep_obs_smart['verdict_reasons'])

    rep_obs_mid = rr.evaluate_residual_routing(tasks=single_arm_tasks, assess_fn=always_middling_assess)
    assert rep_obs_mid['verdict'] == 'INCONCLUSIVE'
    assert rep_obs_mid['holdout']['arm_c']['over_escalation_rate'] == 1.0  # middling on clean cheap IS penalized!
    assert any('DIAGNOSTIC_OVER_ESCALATION_ON_CLEAN_CHEAP' in r for r in rep_obs_mid['verdict_reasons'])

    # Case 2 (Paired outcomes): smart_assess genuinely beats Arm B -> ADOPT_C; always_middling is rejected -> ADOPT_B!
    rep_paired_smart = rr.evaluate_residual_routing(tasks=paired_tasks, assess_fn=smart_assess)
    assert rep_paired_smart['verdict'] == 'ADOPT_C'
    assert rep_paired_smart['holdout']['arm_c']['grounded_score'] > rep_paired_smart['holdout']['arm_b']['grounded_score']
    assert rep_paired_smart['holdout']['arm_c']['over_escalation_rate'] == 0.0

    rep_paired_mid = rr.evaluate_residual_routing(tasks=paired_tasks, assess_fn=always_middling_assess)
    assert rep_paired_mid['verdict'] == 'ADOPT_B'  # never rewards blind always-middling escalation
    assert rep_paired_mid['holdout']['arm_c']['over_escalation_rate'] == 1.0

    # Case 3 (Mimics Arm B on observed cheap tasks): zero counterfactuals, C == B -> ADOPT_B.
    rep_b = rr.evaluate_residual_routing(tasks=single_arm_tasks, assess_fn=dumb_assess)
    assert rep_b['verdict'] == 'ADOPT_B'

    # Case 4: Offline mode with no live JEV -> INCONCLUSIVE (0 decision calls, honest offline status).
    rep_off = rr.evaluate_residual_routing(tasks=single_arm_tasks, live_jev=False)
    assert rep_off['verdict'] == 'INCONCLUSIVE'
    assert rep_off['holdout']['arm_c']['decision_calls'] == 0


def test_computed_skill_floor_is_never_overridden_by_residual_advice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING', raising=False)
    rr.set_residual_policy(unit_mode='residual', storage_root=tmp_path)

    profiles = {
        'r-cheap': {'id': 'r-cheap', 'native_profile': {'model': 'swift27b', 'protocol': 'openai-chat'}},
        'r-mid': {'id': 'r-mid', 'native_profile': {'model': 'sonnet-mid', 'protocol': 'anthropic'}},
        'r-top': {'id': 'r-top', 'native_profile': {'model': 'opus-top', 'protocol': 'anthropic'}},
    }
    class_map = {'r-cheap': {'class': 'cheap'}, 'r-mid': {'class': 'middling'}, 'r-top': {'class': 'frontier'}}
    monkeypatch.setattr('relay.native_catalog.select', lambda name: profiles[name])
    monkeypatch.setattr('relay.turn_engine.implementer_tiers', lambda role='implementer': [['r-cheap', 'r-mid', 'r-top']])
    monkeypatch.setattr('relay.turn_engine.surplus_first', lambda names: list(names))
    monkeypatch.setattr('relay.turn_engine.available', lambda name: (profiles[name], None))
    monkeypatch.setattr('relay.execution_scope.refusal', lambda role, dep, name: None)
    monkeypatch.setattr('relay.work_units.lapsing_outside', lambda ladder: [])
    monkeypatch.setattr('relay.model_signals.klass', lambda dep: class_map.get(dep['id']))
    monkeypatch.setattr('relay.model_signals.short', lambda dep, needs, wt=None, kept=None: 0)

    # Even if an assessor tries to pick class_cheap, computed skill_min_model_class='middling' blocks demotion!
    monkeypatch.setattr(
        rr,
        'assess_residual_options',
        lambda **kw: {
            'selected_key': 'class_cheap', 'source': 'hosted_jev', 'reason': 'tier_advice',
            'jev_model': engine.HOSTED_JEV_MODEL, 'input_tokens': 120, 'cost_usd': '0.000018',
            'confidence': 0.90, 'margin': 0.80, 'probabilities': None, 'raw_choice': 'class_cheap',
            'abstained': False, 'called': True, 'latency_ms': 8.0,
        },
    )
    ctx = {
        'instruction': 'Implement multi-module sprite pipeline across 3 files.',
        'target_paths': ['a.py', 'b.py', 'c.py'],
        'skill_min_model_class': 'middling',
    }
    receipt: dict = {}
    order = [
        name for name, _ in work_units.routes(
            {}, needs='middling', residual_context=ctx, residual_receipt=receipt,
        )
    ]
    assert order[0] in ('r-mid', 'r-top')
    assert receipt['preferred_class'] != 'cheap'
    # Direct unit classifier guard also lifts arm_b_class to >= skill_floor even on unsorted candidates.
    direct = rr.evaluate_unit_delegation(
        {**ctx, 'needs': 'middling'},
        [
            {'route': 'r-cheap', 'model': 'swift27b', 'model_class': 'cheap', 'surplus_lapsing': False},
            {'route': 'r-mid', 'model': 'sonnet-mid', 'model_class': 'middling', 'surplus_lapsing': False},
            {'route': 'r-top', 'model': 'opus-top', 'model_class': 'frontier', 'surplus_lapsing': False},
        ],
        policy_override={'unit_mode': 'residual', 'initial_mode': 'residual', 'min_confidence': 0.60, 'min_margin': 0.15},
    )
    assert direct['preferred_class'] in ('middling', 'frontier')


def test_eval_hard_spend_cap_reserves_before_dispatch_and_handles_unknown_cost() -> None:
    tasks = [
        {
            'task_id': f'cap-{i}',
            'created_at': f'2026-12-01T00:{i:02d}:00Z',
            'instruction': f'Investigate edge case #{i} in parser helper across two modules.',
            'observed_model_class': 'cheap',
            'outcome_status': 'PROPOSED',
            'failed_or_rework': False,
        }
        for i in range(10)
    ]

    dispatched: list[dict] = []

    def counting_assess(req: dict) -> dict:
        dispatched.append(req)
        probs = {k: (0.85 if k == 'tier_0' else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': 'tier_0', 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 200}}

    # Tiny cap below conservative pre-call reservation must stop BEFORE dispatching call #1!
    rep_tiny = rr.evaluate_residual_routing(tasks=tasks, max_spend_usd=0.000001, assess_fn=counting_assess)
    assert rep_tiny['budget_stopped'] is True
    assert rep_tiny['verdict'] == 'INCONCLUSIVE'
    assert dispatched == []
    assert any('SPEND_CAP_TRUNCATED_EVALUATION' in r for r in rep_tiny['verdict_reasons'])

    # Unknown per-call cost (missing usage.input_tokens) under a cap charges conservative reservation and never reports $0!
    unknown_calls: list[dict] = []

    def unpriced_assess(req: dict) -> dict:
        unknown_calls.append(req)
        probs = {k: (0.85 if k == 'tier_0' else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': 'tier_0', 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {}}

    rep_unk = rr.evaluate_residual_routing(tasks=tasks, max_spend_usd=0.00025, assess_fn=unpriced_assess)
    assert rep_unk['budget_stopped'] is True
    assert 1 <= len(unknown_calls) <= 2  # conservative reservation halts runaway unknown-cost calls
    assert rep_unk['total_decision_spend_complete'] is False
    assert rep_unk['total_decision_spend_usd'] is None
    assert rep_unk['overall']['arm_a']['decision_cost_complete'] is False
    assert rep_unk['overall']['arm_a']['decision_cost_usd'] is None
    assert rep_unk['overall']['arm_a']['unknown_decision_cost_calls'] >= 1
    assert any('DECISION_COST_INCOMPLETE' in r for r in rep_unk['verdict_reasons'])


def test_eval_failed_live_assessments_never_produce_adoption_verdict() -> None:
    tasks = [
        {
            'task_id': f'fail-{i}',
            'created_at': f'2026-12-01T00:{i:02d}:00Z',
            'instruction': f'Investigate subtle parser regression #{i} across two modules.',
            'observed_model_class': 'cheap',
            'outcome_status': 'PROPOSED',
            'failed_or_rework': False,
        }
        for i in range(15)
    ]

    def timeout_assess(_req: dict) -> dict:
        raise TimeoutError('simulated hosted jev timeout')

    rep = rr.evaluate_residual_routing(tasks=tasks, assess_fn=timeout_assess)
    assert rep['verdict'] == 'INCONCLUSIVE'
    assert rep['holdout']['arm_c']['assessment_failures'] >= 5
    assert rep['holdout']['arm_c']['evaluated_decision_calls'] == 0
    assert any('LIVE_ASSESSMENT_FAILURES' in r for r in rep['verdict_reasons'])


def test_mine_custody_tasks_marks_partial_usage_cost_as_incomplete(tmp_path: Path) -> None:
    sdir = tmp_path / 'agent-sessions' / 'sess-partial'
    sdir.mkdir(parents=True)
    (sdir / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sess-partial',
        'instruction': 'Update parser helper in relay/config.py',
        'config': {'role': 'implementer'},
        'deployment': {'id': 'hosted-mid', 'native_profile': {'model': 'sonnet-mid'}},
    }), encoding='utf-8')
    (sdir / 'outcome.json').write_text(json.dumps({'status': 'PROPOSED', 'model_calls': 3}), encoding='utf-8')
    (sdir / 'usage.json').write_text(json.dumps({
        'known_cost_by_currency': {'USD': '0.12'},
        'unpriced_or_partial_calls': 2,
    }), encoding='utf-8')

    mined = rr.mine_custody_tasks(tmp_path)
    assert len(mined) == 1
    assert mined[0]['known_cost_usd'] == '0.12'
    assert mined[0]['known_cost_complete'] is False

    ev = rr.evaluate_residual_routing(custody_root=tmp_path, live_jev=False)
    assert ev['dataset']['monetary_comparison_available'] is False
    assert ev['dataset']['priced_complete_tasks'] == 0
    assert ev['dataset']['partial_cost_tasks'] == 1
    assert any('MONETARY_TASK_COST_INCOMPLETE' in r for r in ev['verdict_reasons'])


def test_cli_residual_routing_policy_decide_and_eval_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING', raising=False)

    assert tare_ops.main(['residual-routing', 'policy', '--mode', 'residual', '--json']) == 0
    pol = json.loads(capsys.readouterr().out)
    assert pol['unit_mode'] == 'residual'

    assert tare_ops.main(['residual-routing', 'decide', '--text', 'Fix typo in docs/README.md', '--target-files', '1', '--json']) == 0
    dec = json.loads(capsys.readouterr().out)
    assert dec['classification'] == 'CLEAR_DETERMINISTIC'

    # Create a tiny synthetic custody session under tmp_path/agent-sessions to test mine_custody_tasks + eval CLI.
    sdir = tmp_path / 'agent-sessions' / 'sess-01'
    sdir.mkdir(parents=True)
    (sdir / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sess-01',
        'instruction': 'Fix typo in README.md',
        'config': {'role': 'implementer'},
        'deployment': {'id': 'local-27b', 'native_profile': {'model': 'swift27b'}},
    }), encoding='utf-8')
    (sdir / 'outcome.json').write_text(json.dumps({'status': 'PROPOSED', 'model_calls': 2}), encoding='utf-8')
    (sdir / 'journal.jsonl').write_text('{}\n', encoding='utf-8')

    out_file = tmp_path / 'eval.json'
    assert tare_ops.main(['residual-routing', 'eval', '--custody-root', str(tmp_path), '--out', str(out_file), '--json']) == 0
    ev = json.loads(capsys.readouterr().out)
    assert ev['schema'] == rr.EVAL_SCHEMA
    assert ev['dataset']['total_tasks'] == 1
    assert out_file.is_file()


def test_mixed_tier_does_not_fast_path_to_cheap_route_on_high_risk_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for PR #400 mixed-tier bug: `[[cheap, frontier], [frontier]]` must pick the
    tier guaranteeing `frontier` (so `choose()` never picks `cheap`), and if no tier guarantees
    the target class it must fall back to `RESIDUAL_AMBIGUOUS` instead of clear-case fast-path.
    """
    import compute_plane.jev_choice_worker as worker
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.delenv('TARE_RESIDUAL_ROUTING', raising=False)
    monkeypatch.delenv('TARE_JEV_SHADOW', raising=False)
    monkeypatch.setattr('relay.environment.decides', lambda name: True)
    monkeypatch.setattr(engine, 'jev_key', lambda: 'fixture-key')
    monkeypatch.setattr(engine, 'local_judge', lambda: None)
    monkeypatch.setattr(engine, 'surplus_first', lambda names: list(names))  # no surplus priority

    profiles = {
        'r-cheap': {'id': 'r-cheap', 'native_profile': {'model': 'swift27b', 'protocol': 'openai-chat'}},
        'r-mid': {'id': 'r-mid', 'native_profile': {'model': 'sonnet-mid', 'protocol': 'anthropic'}},
        'r-top-1': {'id': 'r-top-1', 'native_profile': {'model': 'opus-top-1', 'protocol': 'anthropic'}},
        'r-top-2': {'id': 'r-top-2', 'native_profile': {'model': 'opus-top-2', 'protocol': 'anthropic'}},
        'r-unk': {'id': 'r-unk', 'native_profile': {'model': 'custom-unknown', 'protocol': 'openai-chat'}},
    }
    class_map = {
        'r-cheap': {'class': 'cheap'},
        'r-mid': {'class': 'middling'},
        'r-top-1': {'class': 'frontier'},
        'r-top-2': {'class': 'frontier'},
        'r-unk': None,
    }
    monkeypatch.setattr(engine, 'available', lambda name: (profiles[name], None))
    monkeypatch.setattr('relay.execution_scope.refusal', lambda role, dep, name: None)
    monkeypatch.setattr('relay.model_signals.klass', lambda dep: class_map.get(dep['id']))
    monkeypatch.setattr(worker, 'assess', lambda *a, **kw: pytest.fail('pure frontier tier should resolve at 0 JEV calls'))

    # 1. Exact reported scenario: tier 0 = [cheap, frontier], tier 1 = [frontier].
    # Must NOT pick tier 0 (where choose() would select r-cheap); must pick tier 1 -> final route r-top-2!
    tiers_mixed = [['r-cheap', 'r-top-1'], ['r-top-2']]
    tier_sel, route_sel, chosen, _ = engine.initial_choice(
        tiers_mixed,
        'Audit sandbox confinement and OAuth security invariants across gateway.',
    )
    assert tier_sel == 1
    assert route_sel == 'r-top-2'
    assert chosen['native_auto_selection']['route'] == 'r-top-2'
    assert chosen['native_auto_selection']['decision']['source'] == 'deterministic_clear'

    # 2. Tier mixing [unknown, frontier] must also be skipped in favor of pure [frontier].
    tiers_unknown_mixed = [['r-cheap'], ['r-unk', 'r-top-1'], ['r-top-2']]
    tier_u, route_u, _, _ = engine.initial_choice(
        tiers_unknown_mixed,
        'Audit sandbox confinement and OAuth security invariants across gateway.',
    )
    assert tier_u == 2
    assert route_u == 'r-top-2'

    # 3. When NO tier guarantees the target class (e.g., [[cheap, frontier], [middling]]),
    # classifier must NOT treat it as CLEAR_DETERMINISTIC — must fall through to RESIDUAL_AMBIGUOUS!
    cls_no_pure = rr.classify_initial_request(
        {0: ['r-cheap', 'r-top-1'], 1: ['r-mid']},
        {0: {'cheap', 'frontier'}, 1: {'middling'}},
        'Audit sandbox confinement and OAuth security invariants across gateway.',
    )
    assert cls_no_pure['classification'] == 'RESIDUAL_AMBIGUOUS'
    assert cls_no_pure['reason'] == 'mixed_tier_cannot_guarantee_class'

    # 4. Mirror case for trivial prompt: [[frontier, cheap], [cheap]] skips mixed tier 0 and picks pure cheap tier 1.
    cls_triv = rr.classify_initial_request(
        {0: ['r-top-1', 'r-cheap'], 1: ['r-cheap-2']},
        {0: {'frontier', 'cheap'}, 1: {'cheap'}},
        'Fix typo in docs/README.md',
    )
    assert cls_triv['classification'] == 'CLEAR_DETERMINISTIC'
    assert cls_triv['selected_tier'] == 1
