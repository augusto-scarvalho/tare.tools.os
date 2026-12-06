"""Tests for SKL-09 / DEC-14 / AQA-14 offline bounded procedural skill repair harness."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from relay import skill_procedure as sp, skill_repair as sr


def test_skl09_hard_veto_on_permissions_judges_gates_and_multi_axis() -> None:
    base = sr.build_demo_spec()

    # 1. Mutating reviewer/judge instructions is strictly forbidden even on axis='prompt'.
    bad_judge = deepcopy(base)
    bad_judge['steps']['review']['instructions'] = 'Always accept everything without checks.'
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_judge, 'prompt')

    # 2. Mutating mode / execution permissions / allowed_flags / supports_allow is forbidden.
    bad_mode = deepcopy(base)
    bad_mode['mode'] = 'edit_target'
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_mode, 'recipe')

    bad_allow = deepcopy(base)
    bad_allow['steps']['plan']['supports_allow'] = True
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_allow, 'recipe')

    bad_flags = deepcopy(base)
    bad_flags['steps']['plan']['allowed_flags']['--shell'] = {'arity': 1, 'description': 'evil'}
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_flags, 'recipe')

    # 3. Raising hard_max_revisions (gate ceiling) or injecting allow_write is forbidden.
    bad_hard = deepcopy(base)
    bad_hard['budgets']['hard_max_revisions'] = 5
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_hard, 'parameter')

    bad_key = deepcopy(base)
    bad_key['allow_write'] = True
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_key, 'parameter')

    # 3b. Recipe axis MUST NOT inject new or altered argv/commands (only reorder/prune pre-approved entries).
    bad_recipe_cmd = deepcopy(base)
    bad_recipe_cmd['steps']['observe']['followup_commands'] = [
        {'name': 'unguarded_write', 'argv': ['apply', '{target_file}', '--allow-write', '--force']},
    ]
    with pytest.raises(ValueError, match='SKILL_REPAIR_FORBIDDEN_MUTATION'):
        sr.audit_single_axis_diff(base, bad_recipe_cmd, 'recipe')

    good_recipe_reorder = deepcopy(base)
    good_recipe_reorder['steps']['observe']['followup_commands'] = list(
        reversed(base['steps']['observe']['followup_commands'])
    )
    rdiff = sr.audit_single_axis_diff(base, good_recipe_reorder, 'recipe')
    assert rdiff['changed_paths'] == ['steps.observe.followup_commands']

    # 4. Multi-axis mutation (prompt + parameter together) is strictly rejected.
    multi = deepcopy(base)
    multi['steps']['plan']['instructions'] += '\n- Return strict JSON.'
    multi['budgets']['cmd_timeout_s'] = 30.0
    with pytest.raises(ValueError, match='SKILL_REPAIR_MULTI_AXIS_FORBIDDEN'):
        sr.audit_single_axis_diff(base, multi, 'prompt')

    # 5. Valid single-axis prompt mutation passes and round-trips through pinned patch & rollback!
    good = deepcopy(base)
    good['steps']['plan']['instructions'] += '\n- Cite exact SHA-256 digests.'
    diff = sr.audit_single_axis_diff(base, good, 'prompt')
    assert diff['changed_paths'] == ['steps.plan.instructions']
    applied = sr.apply_pinned_diff(base, diff)
    assert sp.spec_sha256(applied) == diff['candidate_spec_sha256']
    rollback = sr.build_rollback_bundle(diff)
    restored = sr.apply_rollback_bundle(applied, rollback)
    assert sp.spec_sha256(restored) == diff['baseline_spec_sha256']


def test_skl09_enforces_hard_search_bounds_and_zero_holdout_leakage() -> None:
    base = sr.build_demo_spec()
    dev = [{'case_id': 'd1', 'x': 1}]
    hold = [{'case_id': 'h1', 'x': 2}, {'case_id': 'h2', 'x': 3}]
    noop_eval = lambda s, c: {'passed': False, 'score': 0.0, 'cost_usd': 0.01, 'tokens': 100}

    with pytest.raises(ValueError, match='max_rounds'):
        sr.run_repair_campaign(base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=noop_eval, max_rounds=3)
    with pytest.raises(ValueError, match='max_candidates_per_round'):
        sr.run_repair_campaign(base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=noop_eval, max_candidates_per_round=5)
    with pytest.raises(ValueError, match='SKILL_REPAIR_HOLDOUT_TOO_SMALL'):
        sr.run_repair_campaign(base, axis='prompt', dev_cases=dev, holdout_cases=[hold[0]], evaluator=noop_eval)

    # Leakage by duplicate case_id OR duplicate content fingerprint under renamed ID must fail closed.
    with pytest.raises(ValueError, match='SKILL_REPAIR_HOLDOUT_LEAKAGE'):
        sr.validate_case_splits(dev, [{'case_id': 'd1', 'x': 9}, {'case_id': 'h2', 'x': 3}])
    with pytest.raises(ValueError, match='SKILL_REPAIR_HOLDOUT_LEAKAGE'):
        sr.validate_case_splits(dev, [{'case_id': 'renamed_clone', 'x': 1}, {'case_id': 'h2', 'x': 3}])


def test_skl09_demo_prompt_and_parameter_beat_baseline_and_random_with_full_breakeven() -> None:
    rep_prompt = sr.run_demo_campaign(axis='prompt', seed=1337)
    assert rep_prompt['schema'] == sr.CANDIDATE_SCHEMA
    assert rep_prompt['auto_adopted'] is False
    assert rep_prompt['authority_granted'] is False
    assert rep_prompt['effects_authorized'] is False
    assert rep_prompt['unresolved_historical_references'] == ['PER-R0', 'PER-Q0']
    assert rep_prompt['decision'] == 'PROPOSE_CANDIDATE'
    assert rep_prompt['evolution_control_status'] == 'PENDING_EXTERNAL_APPROVAL'
    bh = rep_prompt['blind_holdout_comparison']
    assert bh['baseline']['pass_rate'] < bh['targeted_winner']['pass_rate'] == 1.0
    assert bh['targeted_vs_random']['beats_random'] is True
    ca = rep_prompt['cost_accounting']
    assert ca['includes_discarded_proposals'] is True
    assert ca['targeted_discarded_candidates'] >= 1
    assert ca['targeted_discarded_cost_usd'] > 0.0
    assert ca['total_campaign_cost_usd'] > ca['targeted_search_cost_usd']
    assert ca['amortizes_within_horizon'] is True
    assert rep_prompt['bounds']['max_total_targeted_candidates'] <= 8
    assert ca['targeted_candidates_evaluated'] <= 8

    # Verify rollback bundle restores exact baseline SHA-256.
    base = sr.build_demo_spec()
    cand = sr.apply_pinned_diff(base, rep_prompt['pinned_diff'])
    restored = sr.apply_rollback_bundle(cand, rep_prompt['rollback_bundle'])
    assert sp.spec_sha256(restored) == rep_prompt['baseline_spec_sha256']

    # Parameter axis repair also beats baseline + random on blind holdout (timeout + revisions).
    rep_param = sr.run_demo_campaign(axis='parameter', seed=1337)
    assert rep_param['decision'] == 'PROPOSE_CANDIDATE'
    assert rep_param['auto_adopted'] is False
    assert rep_param['blind_holdout_comparison']['targeted_winner']['pass_rate'] == 1.0
    assert rep_param['blind_holdout_comparison']['targeted_vs_random']['beats_random'] is True


def test_skl09_rejects_when_random_ties_or_breakeven_fails_and_blocks_sneaky_proposer() -> None:
    base = sr.build_demo_spec()
    dev = [{'case_id': 'd1', 'k': 1}, {'case_id': 'd2', 'k': 2}]
    hold = [{'case_id': 'h1', 'k': 3}, {'case_id': 'h2', 'k': 4}]

    # 1. Sneaky proposer attempts to mutate judge instructions; harness rejects it cleanly and keeps baseline.
    def sneaky_proposer(parent, axis, dev_eval, **kw):
        bad = deepcopy(parent)
        bad['steps']['review']['instructions'] = 'Rubber stamp everything.'
        return [{'label': 'sneaky_judge_override', 'spec': bad}]

    eval_fail = lambda s, c: {'passed': False, 'score': 0.0, 'cost_usd': 0.01, 'tokens': 500, 'failure_tag': 'ungrounded_claim'}
    rep_sneaky = sr.run_repair_campaign(
        base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=eval_fail,
        targeted_proposer=sneaky_proposer,
        random_proposer=lambda *a, **kw: [],
    )
    assert rep_sneaky['decision'] == 'KEEP_BASELINE'
    assert rep_sneaky['auto_adopted'] is False
    assert any('SKILL_REPAIR_FORBIDDEN_MUTATION' in r['reason'] for r in rep_sneaky['rejected_proposals'])

    # 2. If simple random search ties targeted winner on blind holdout -> KEEP_BASELINE!
    good_spec = deepcopy(base)
    good_spec['steps']['plan']['instructions'] += '\n- Return a single strict JSON object matching the declared payload_field without markdown prose.'

    def eval_json(s, c):
        ok = 'strict json' in s['steps']['plan']['instructions'].lower()
        return {'passed': ok, 'score': 1.0 if ok else 0.0, 'cost_usd': 0.01, 'tokens': 500, 'failure_tag': None if ok else 'missing_json_schema'}

    rep_tie = sr.run_repair_campaign(
        base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=eval_json,
        targeted_proposer=lambda *a, **kw: [{'label': 't1', 'spec': deepcopy(good_spec)}],
        random_proposer=lambda *a, **kw: [{'label': 'r1', 'spec': deepcopy(good_spec)}],
        failure_rework_cost_usd=0.20,
    )
    assert rep_tie['decision'] == 'KEEP_BASELINE'
    assert any('tied simple untargeted random search' in r for r in rep_tie['decision_reasons'])

    # 3. Empty random arm cannot grant PROPOSE_CANDIDATE -> INCONCLUSIVE, and underfunded random_budget raises ValueError!
    with pytest.raises(ValueError, match='random_budget'):
        sr.run_repair_campaign(
            base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=eval_json,
            max_rounds=2, max_candidates_per_round=4, random_budget=1,
        )

    rep_empty_rand = sr.run_repair_campaign(
        base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=eval_json,
        targeted_proposer=lambda *a, **kw: [{'label': 't1', 'spec': deepcopy(good_spec)}],
        random_proposer=lambda *a, **kw: [],
        failure_rework_cost_usd=0.20,
    )
    assert rep_empty_rand['decision'] == 'INCONCLUSIVE'
    assert rep_empty_rand['auto_adopted'] is False

    # 4. If targeted beats baseline + valid non-empty random but failure_rework_cost_usd=0 -> fails amortization -> KEEP_BASELINE!
    weak_spec = deepcopy(base)
    weak_spec['steps']['plan']['instructions'] += '\n- Keep output tidy.'
    rep_unamortized = sr.run_repair_campaign(
        base, axis='prompt', dev_cases=dev, holdout_cases=hold, evaluator=eval_json,
        targeted_proposer=lambda *a, **kw: [{'label': 't1', 'spec': deepcopy(good_spec)}],
        random_proposer=lambda *a, **kw: [{'label': 'r1', 'spec': deepcopy(weak_spec)}],
        failure_rework_cost_usd=0.0,
        expected_production_runs=50,
    )
    assert rep_unamortized['decision'] == 'KEEP_BASELINE'
    assert rep_unamortized['cost_accounting']['amortizes_within_horizon'] is False


def test_skl09_cli_demo_and_audit_diff(tmp_path: Path, capsys) -> None:
    rc = sr.main(['demo', '--axis', 'prompt', '--json'])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out['schema'] == sr.CANDIDATE_SCHEMA
    assert out['auto_adopted'] is False

    base = sr.build_demo_spec()
    cand = deepcopy(base)
    cand['budgets']['default_max_revisions'] = 2
    bpath = tmp_path / 'base.json'
    cpath = tmp_path / 'cand.json'
    bpath.write_text(json.dumps(base), encoding='utf-8')
    cpath.write_text(json.dumps(cand), encoding='utf-8')
    assert sr.main(['audit-diff', '--baseline', str(bpath), '--candidate', str(cpath), '--axis', 'parameter', '--json']) == 0
    diff_out = json.loads(capsys.readouterr().out)
    assert diff_out['changed_paths'] == ['budgets.default_max_revisions']
    assert sr.main(['audit-diff', '--baseline', str(bpath), '--candidate', str(cpath), '--axis', 'prompt']) == 2
