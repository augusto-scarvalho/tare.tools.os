"""Offline tests for AQA-12 / DEC-09 / MEM-08 dynamic next-observation & retrieval stop-vs-continue planner."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from relay import next_observation_planner as nop
from relay import residual_routing as rr
from relay import turn_engine as engine
import tare_ops


def test_policy_defaults_persistence_env_rollback_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv('TARE_NEXT_OBS_PLANNER', raising=False)
    pol = nop.get_next_obs_policy(storage_root=tmp_path)
    assert pol['mode'] == 'shadow'
    assert pol['source'] == 'default'
    assert pol['authority_granted'] is False
    assert pol['widens_permit'] is False

    upd = nop.set_next_obs_policy(mode='residual', min_confidence=0.70, min_margin=0.20, storage_root=tmp_path)
    assert upd['mode'] == 'residual'
    assert upd['min_confidence'] == 0.70
    assert upd['min_margin'] == 0.20
    assert upd['source'] == 'stored'

    # Instant rollback via env override without mutating stored file.
    monkeypatch.setenv('TARE_NEXT_OBS_PLANNER', 'off')
    env_pol = nop.get_next_obs_policy(storage_root=tmp_path)
    assert env_pol['mode'] == 'off'
    assert env_pol['source'] == 'env'
    monkeypatch.delenv('TARE_NEXT_OBS_PLANNER')
    assert nop.get_next_obs_policy(storage_root=tmp_path)['mode'] == 'residual'

    rst = nop.set_next_obs_policy(reset=True, storage_root=tmp_path)
    assert rst['mode'] == 'shadow'
    assert rst['source'] == 'default'

    with pytest.raises(ValueError):
        nop.set_next_obs_policy(mode='invalid', storage_root=tmp_path)
    with pytest.raises(ValueError):
        nop.set_next_obs_policy(min_margin=2.0, storage_root=tmp_path)


def test_clear_cases_cost_zero_calls_and_residual_invokes_bounded_assessor_with_abstain() -> None:
    calls: list[dict] = []

    def fake_assess(req: dict) -> dict:
        calls.append(req)
        assert rr.ABSTAIN_OPTION in req['options']
        # Confirm strictly causal state: zero answer-key or future outcome keys!
        payload = json.loads(req['state'])
        for forbidden in ('ground_truth', 'outcome_status', 'expected_action', 'no_replan_needed'):
            assert forbidden not in payload
        probs = {k: (0.85 if k == 'stop_sufficient' else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {
            'choice': 'stop_sufficient',
            'probabilities': probs,
            'model_identity': {'model': engine.HOSTED_JEV_MODEL},
            'usage': {'input_tokens': 200},
        }

    pol_active = {'mode': 'residual', 'min_confidence': 0.60, 'min_margin': 0.15}

    # 1. Clear stop (all cited targets read in full, no pagination/refusal/broad cues) -> 0 calls.
    clear_stop = nop.decide_next_observation(
        {
            'instruction': 'Fix typo in docs/README.md',
            'cited_paths': ['docs/README.md'],
            'uncovered_cited_paths': [],
            'prefix_reads_count': 1,
            'prefix_has_more_pages': False,
            'prefix_refusals_or_failed_verifies': 0,
            'omitted_context_count': 0,
            'remaining_step_budget': 4,
        },
        policy_override=pol_active,
        assess_fn=fake_assess,
    )
    assert clear_stop['classification'] == 'CLEAR_DETERMINISTIC'
    assert clear_stop['selected_action'] == 'stop_sufficient'
    assert clear_stop['called_model'] is False
    assert clear_stop['policy_translation']['branch_recorded_before_action'] is True
    assert clear_stop['policy_translation']['widens_permit'] is False
    assert clear_stop['policy_translation']['skip_verifier_allowed'] is False
    assert calls == []

    # 2. Clear uncovered cited target -> inspect_uncovered_target at 0 calls.
    clear_uncov = nop.decide_next_observation(
        {
            'instruction': 'Update helper in relay/a.py and tests/test_a.py',
            'cited_paths': ['relay/a.py', 'tests/test_a.py'],
            'uncovered_cited_paths': ['tests/test_a.py'],
            'prefix_reads_count': 1,
            'prefix_has_more_pages': False,
            'prefix_refusals_or_failed_verifies': 0,
            'omitted_context_count': 0,
            'remaining_step_budget': 4,
        },
        policy_override=pol_active,
        assess_fn=fake_assess,
    )
    assert clear_uncov['classification'] == 'CLEAR_DETERMINISTIC'
    assert clear_uncov['selected_action'] == 'inspect_uncovered_target'
    assert clear_uncov['called_model'] is False
    assert calls == []

    # 3. Clear open recovery signal -> inspect_recovery_signal at 0 calls.
    clear_rec = nop.decide_next_observation(
        {
            'instruction': 'Fix parser bug',
            'cited_paths': [],
            'uncovered_cited_paths': [],
            'prefix_reads_count': 1,
            'prefix_has_more_pages': False,
            'prefix_refusals_or_failed_verifies': 1,
            'omitted_context_count': 0,
            'remaining_step_budget': 4,
        },
        policy_override=pol_active,
        assess_fn=fake_assess,
    )
    assert clear_rec['classification'] == 'CLEAR_DETERMINISTIC'
    assert clear_rec['selected_action'] == 'inspect_recovery_signal'
    assert clear_rec['called_model'] is False
    assert calls == []

    # 4. Residual paginated case: shadow does 0 calls; active invokes bounded assessor once without leaking prompt text.
    ambig_state = {
        'instruction': 'Check SECRET_PHRASE_XYZ parser boundary behavior and update edge handling.',
        'cited_paths': [],
        'uncovered_cited_paths': [],
        'prefix_reads_count': 1,
        'prefix_read_summary': {'path': 'relay/parser.py', 'start': 1, 'end': 200, 'has_more_pages': True},
        'prefix_has_more_pages': True,
        'prefix_refusals_or_failed_verifies': 0,
        'omitted_context_count': 0,
        'remaining_step_budget': 4,
    }
    sh = nop.decide_next_observation(
        ambig_state,
        policy_override={'mode': 'shadow', 'min_confidence': 0.60, 'min_margin': 0.15},
        assess_fn=lambda _r: pytest.fail('shadow mode must never call decision model'),
    )
    assert sh['classification'] == 'RESIDUAL_AMBIGUOUS'
    assert sh['called_model'] is False
    assert sh['selected_action'] == 'expand_paginated_read'  # conservative Arm B fallback

    act = nop.decide_next_observation(ambig_state, policy_override=pol_active, assess_fn=fake_assess)
    assert len(calls) == 1
    assert act['called_model'] is True
    assert act['selected_action'] == 'stop_sufficient'
    assert 'SECRET_PHRASE_XYZ' not in json.dumps(act)  # zero raw prompt prose leaked into receipt


def _make_eval_episodes(n: int = 30) -> list[dict]:
    """Build 30 synthetic residual episodes (6 dev + 24 reserved holdout): half no_replan_needed, half hard multi-step."""
    eps = []
    for i in range(n):
        no_replan = (i % 2 == 0)
        eps.append({
            'episode_id': f'ep-{i:02d}',
            'created_at': f'2026-12-01T00:{i:02d}:00Z',
            'role': 'implementer',
            'state': {
                'instruction': (
                    f'Adjust tiny local formatting constant #{i} after reading main helper.'
                    if no_replan else
                    f'Investigate complex multi-file parser regression #{i} needing additional module reads.'
                ),
                'cited_paths': [],
                'uncovered_cited_paths': [],
                'prefix_reads_count': 1,
                'prefix_read_summary': {'path': 'relay/helper.py', 'start': 1, 'end': 120, 'has_more_pages': not no_replan},
                'prefix_has_more_pages': not no_replan,
                'prefix_refusals_or_failed_verifies': 0,
                'omitted_context_count': 0,
                'remaining_step_budget': 4,
            },
            'ground_truth': {
                'no_replan_needed': no_replan,
                'needs_more_observation': not no_replan,
                'expected_action': 'stop_sufficient' if no_replan else 'expand_paginated_read',
                'total_observed_reads': 1 if no_replan else 3,
                'outcome_status': 'PROPOSED',
                'failed_or_rework': False,
            },
            'whole_tree_usage': {
                'model_calls': 3 if no_replan else 10,
                'total_tokens': 4000 if no_replan else 18000,
                'known_cost_usd': None,
                'known_cost_complete': False,
            },
        })
    return eps


def test_aqa12_verdict_gates_hard_case_protection_spend_cap_and_failures() -> None:
    episodes = _make_eval_episodes(30)

    # 1. Smart assessor stops cleanly on no_replan_needed and expands on hard cases -> ADOPT_OPT_IN_C!
    def smart_assess(req: dict) -> dict:
        simple = 'tiny local formatting constant' in req['state']
        choice = 'stop_sufficient' if simple else ('expand_paginated_read' if 'expand_paginated_read' in req['options'] else 'inspect_additional_context')
        probs = {k: (0.85 if k == choice else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': choice, 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 220}}

    rep_c = nop.evaluate_next_observation_planner(episodes=episodes, dev_size=6, assess_fn=smart_assess)
    assert rep_c['verdict'] == 'ADOPT_OPT_IN_C'
    assert rep_c['dataset']['dev_episodes'] == 6
    assert rep_c['dataset']['holdout_episodes'] == 24
    assert rep_c['holdout']['arm_c']['false_stop_rate'] == 0.0
    assert rep_c['holdout']['arm_c']['expansions_avoided_rate'] == 1.0
    assert rep_c['holdout']['arm_c']['accepted_valid_rate'] > rep_c['holdout']['arm_b']['accepted_valid_rate']
    assert rep_c['dataset']['monetary_comparison_available'] is False
    assert any('MONETARY_TASK_COST_INCOMPLETE' in r for r in rep_c['verdict_reasons'])

    # 2. Blind "always-stop" assessor abandons hard cases -> REJECTED by MEM-08 false_stop_rate gate!
    def always_stop(req: dict) -> dict:
        probs = {k: (0.90 if k == 'stop_sufficient' else 0.10 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': 'stop_sufficient', 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 200}}

    rep_bad = nop.evaluate_next_observation_planner(episodes=episodes, dev_size=6, assess_fn=always_stop)
    assert rep_bad['verdict'] == 'KEEP_DETERMINISTIC_B'
    assert rep_bad['holdout']['arm_c']['false_stop_rate'] == 1.0
    assert any('MEM08_HARD_CASE_CONSTRAINT_VIOLATED' in r for r in rep_bad['verdict_reasons'])

    # 3. Missing no_replan_needed control on holdout -> INVALID_PROTOCOL!
    hard_only = [e for e in episodes if e['ground_truth']['needs_more_observation']]
    rep_inv = nop.evaluate_next_observation_planner(episodes=hard_only, dev_size=2, assess_fn=smart_assess)
    assert rep_inv['verdict'] == 'INVALID_PROTOCOL'
    assert any('MISSING_NO_REPLAN_NEEDED_CONTROL_ON_HOLDOUT' in r for r in rep_inv['verdict_reasons'])

    # 4. Live failures never produce adoption verdict -> INCONCLUSIVE!
    def failing_assess(_req: dict) -> dict:
        raise TimeoutError('simulated timeout')

    rep_fail = nop.evaluate_next_observation_planner(episodes=episodes, dev_size=6, assess_fn=failing_assess)
    assert rep_fail['verdict'] == 'INCONCLUSIVE'
    assert any('LIVE_ASSESSMENT_FAILURES' in r for r in rep_fail['verdict_reasons'])

    # 5. Tiny --max-spend-usd stops BEFORE dispatching call #1 -> INCONCLUSIVE (0 calls dispatched).
    dispatched: list[dict] = []

    def track_assess(req: dict) -> dict:
        dispatched.append(req)
        return smart_assess(req)

    rep_cap = nop.evaluate_next_observation_planner(episodes=episodes, dev_size=6, max_spend_usd=0.000001, assess_fn=track_assess)
    assert rep_cap['verdict'] == 'INCONCLUSIVE'
    assert rep_cap['budget_stopped'] is True
    assert dispatched == []

    # 6. Offline replay (no live JEV) -> INCONCLUSIVE with 0 decision calls.
    rep_off = nop.evaluate_next_observation_planner(episodes=episodes, dev_size=6, live_jev=False)
    assert rep_off['verdict'] == 'INCONCLUSIVE'
    assert rep_off['holdout']['arm_c']['decision_calls'] == 0

    # 7. Zero holdout hard cases -> INVALID_PROTOCOL (never ADOPT_OPT_IN_C without testing hard-case protection).
    simple_only = [e for e in episodes if e['ground_truth']['no_replan_needed']]
    rep_no_hard = nop.evaluate_next_observation_planner(episodes=simple_only, dev_size=2, assess_fn=smart_assess)
    assert rep_no_hard['verdict'] == 'INVALID_PROTOCOL'
    assert any('MISSING_HARD_CASE_EPISODES_ON_HOLDOUT' in r for r in rep_no_hard['verdict_reasons'])

    # 8. Strict zero regression vs Arm B: even 1/50 (2%) false stop when B has 0% is REJECTED!
    big_eps = _make_eval_episodes(106)

    def slight_regress_assess(req: dict) -> dict:
        st_txt = req['state']
        # Wrongly stop on ONE hard episode (#11) while getting everything else right!
        stop = ('tiny local formatting constant' in st_txt) or ('regression #11 ' in st_txt)
        choice = 'stop_sufficient' if stop else ('expand_paginated_read' if 'expand_paginated_read' in req['options'] else 'inspect_additional_context')
        probs = {k: (0.85 if k == choice else 0.15 / max(1, len(req['options']) - 1)) for k in req['options']}
        return {'choice': choice, 'probabilities': probs, 'model_identity': {'model': engine.HOSTED_JEV_MODEL}, 'usage': {'input_tokens': 200}}

    rep_reg = nop.evaluate_next_observation_planner(episodes=big_eps, dev_size=6, assess_fn=slight_regress_assess)
    assert rep_reg['verdict'] == 'KEEP_DETERMINISTIC_B'
    assert rep_reg['holdout']['arm_c']['false_stops'] == 1
    assert rep_reg['holdout']['arm_b']['false_stops'] == 0
    assert any('MEM08_HARD_CASE_CONSTRAINT_VIOLATED' in r for r in rep_reg['verdict_reasons'])


def test_raw_journal_mining_preserves_two_page_read_causal_prefix(tmp_path: Path) -> None:
    """Regression: a two-page read of the same file must preserve page 1 (has_more_pages=True) as causal prefix
    and label continuation as expand_paginated_read (never collapsed into page 2 / no_replan_needed).
    """
    from compute_plane.native_journal import NativeJournal

    sdir = tmp_path / 'agent-sessions' / 'sess-twopage'
    sdir.mkdir(parents=True)
    (sdir / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sess-twopage',
        'instruction': 'Inspect relay/a.py and fix edge handling.',
        'config': {'role': 'implementer'},
    }), encoding='utf-8')
    (sdir / 'outcome.json').write_text(json.dumps({'status': 'PROPOSED', 'model_calls': 4}), encoding='utf-8')

    j = NativeJournal(sdir / 'journal.jsonl')
    j.append({'kind': 'effect_requested', 'effect_id': 'e1', 'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'relay/a.py', 'start': 1})}})
    j.append({'kind': 'effect_returned', 'result': {'effect_id': 'e1', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 'h1', 'start': 1, 'end': 100, 'next_start': 101})}})
    j.append({'kind': 'effect_requested', 'effect_id': 'e2', 'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'relay/a.py', 'start': 101})}})
    j.append({'kind': 'effect_returned', 'result': {'effect_id': 'e2', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 'h1', 'start': 101, 'end': 200, 'next_start': None})}})

    mined = nop.mine_observation_episodes(tmp_path)
    assert len(mined) == 1
    ep = mined[0]
    assert ep['state']['prefix_has_more_pages'] is True
    assert ep['state']['prefix_read_summary']['end'] == 100
    assert ep['ground_truth']['no_replan_needed'] is False
    assert ep['ground_truth']['needs_more_observation'] is True
    assert ep['ground_truth']['expected_action'] == 'expand_paginated_read'
    assert ep['ground_truth']['total_observed_reads'] == 2


def test_raw_journal_mining_never_labels_truncated_or_uncovered_proposed_stop_as_safe(tmp_path: Path) -> None:
    """Regression (#404 follow-up): stopping at PROPOSED after only page 1 (next_start set) or leaving
    explicitly cited targets unread must never be labeled as a safe no_replan_needed / stop_sufficient
    control (which would reward abandoning reads). Failed/BLOCKED truncated reads still mine as hard cases.
    """
    from compute_plane.native_journal import NativeJournal

    # 1. Single paginated read (next_start=101) ending in PROPOSED -> skipped, never a safe-stop control.
    s_trunc = tmp_path / 'agent-sessions' / 'sess-trunc-proposed'
    s_trunc.mkdir(parents=True)
    (s_trunc / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sess-trunc-proposed',
        'instruction': 'Inspect all of relay/a.py and fix edge handling.',
        'config': {'role': 'implementer'},
    }), encoding='utf-8')
    (s_trunc / 'outcome.json').write_text(json.dumps({'status': 'PROPOSED', 'model_calls': 3}), encoding='utf-8')
    j1 = NativeJournal(s_trunc / 'journal.jsonl')
    j1.append({'kind': 'effect_requested', 'effect_id': 'e1', 'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'relay/a.py', 'start': 1})}})
    j1.append({'kind': 'effect_returned', 'result': {'effect_id': 'e1', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 'h1', 'start': 1, 'end': 100, 'next_start': 101})}})

    # 2. Single full read of relay/a.py while instruction also cites relay/b.py, ending in PROPOSED -> skipped.
    s_uncov = tmp_path / 'agent-sessions' / 'sess-uncov-proposed'
    s_uncov.mkdir(parents=True)
    (s_uncov / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sess-uncov-proposed',
        'instruction': 'Compare relay/a.py and relay/b.py and reconcile both.',
        'config': {'role': 'implementer'},
    }), encoding='utf-8')
    (s_uncov / 'outcome.json').write_text(json.dumps({'status': 'PROPOSED', 'model_calls': 3}), encoding='utf-8')
    j2 = NativeJournal(s_uncov / 'journal.jsonl')
    j2.append({'kind': 'effect_requested', 'effect_id': 'e1', 'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'relay/a.py', 'start': 1})}})
    j2.append({'kind': 'effect_returned', 'result': {'effect_id': 'e1', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 'h1', 'start': 1, 'end': 40, 'next_start': None})}})

    # 3. Same single paginated read (next_start=101) ending in BLOCKED -> still mined as hard case (expand_paginated_read).
    s_blk = tmp_path / 'agent-sessions' / 'sess-trunc-blocked'
    s_blk.mkdir(parents=True)
    (s_blk / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sess-trunc-blocked',
        'instruction': 'Inspect all of relay/a.py and fix edge handling.',
        'config': {'role': 'implementer'},
    }), encoding='utf-8')
    (s_blk / 'outcome.json').write_text(json.dumps({'status': 'BLOCKED', 'model_calls': 3}), encoding='utf-8')
    j3 = NativeJournal(s_blk / 'journal.jsonl')
    j3.append({'kind': 'effect_requested', 'effect_id': 'e1', 'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'repo', 'path': 'relay/a.py', 'start': 1})}})
    j3.append({'kind': 'effect_returned', 'result': {'effect_id': 'e1', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 'h1', 'start': 1, 'end': 100, 'next_start': 101})}})

    mined = nop.mine_observation_episodes(tmp_path)
    assert [e['episode_id'] for e in mined] == ['sess-trunc-blocked']
    ep = mined[0]
    assert ep['ground_truth']['no_replan_needed'] is False
    assert ep['ground_truth']['needs_more_observation'] is True
    assert ep['ground_truth']['expected_action'] == 'expand_paginated_read'


def test_cli_roundtrip_and_causal_custody_mining(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path))
    monkeypatch.delenv('TARE_NEXT_OBS_PLANNER', raising=False)

    assert tare_ops.main(['next-obs', 'policy', '--mode', 'residual', '--json']) == 0
    pol = json.loads(capsys.readouterr().out)
    assert pol['mode'] == 'residual'

    assert tare_ops.main([
        'next-obs', 'decide',
        '--text', 'Fix typo in docs/README.md',
        '--read-path', 'docs/README.md',
        '--json',
    ]) == 0
    dec = json.loads(capsys.readouterr().out)
    assert dec['classification'] == 'CLEAR_DETERMINISTIC'
    assert dec['selected_action'] == 'stop_sufficient'

    # Exercise CLI eval with empty custody root (returns honest INCONCLUSIVE JSON and writes --out).
    (tmp_path / 'agent-sessions').mkdir(parents=True, exist_ok=True)
    out_file = tmp_path / 'eval.json'
    assert tare_ops.main(['next-obs', 'eval', '--custody-root', str(tmp_path), '--out', str(out_file), '--json']) == 0
    ev = json.loads(capsys.readouterr().out)
    assert ev['schema'] == nop.EVAL_SCHEMA
    assert ev['verdict'] == 'INCONCLUSIVE'
    assert out_file.is_file()
