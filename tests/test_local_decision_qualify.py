"""Offline regression tests for SKL-08 / DEC-11 / AQA-11 local decision-binding qualification."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from compute_plane.choice_assessment import request_digest, validate_request
from relay import local_decision_qualify as ldq


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding='utf-8')
    return path


def _make_probs(options: dict[str, str], chosen: str, peak: float = 0.90) -> dict[str, float]:
    others = [k for k in options if k != chosen]
    rem = round((1.0 - peak) / len(others), 6)
    probs = {k: rem for k in others}
    probs[chosen] = round(1.0 - sum(probs.values()), 6)
    return probs


def _make_run(
    case: dict,
    *,
    role: str,
    choice: str | None = None,
    peak: float = 0.90,
    status: str = 'answered',
    latency_ms: float | None = 180.0,
    vram_peak: float | None = 16000.0,
    vram_total: float | None = 24576.0,
    watts: float | None = 180.0,
    energy_wh: float | None = None,
    usd: str | None = '0.0005',
    unpriced: bool = False,
    fallback_preserved_material: bool = True,
    cold_start: bool = False,
    model_id: str | None = None,
    readout_method: str | None = None,
    include_digest: bool = True,
) -> dict:
    req = case['request']
    chosen = case['expected_choice'] if choice is None else choice
    row: dict = {
        'case_id': case['case_id'],
        'status': status,
        **({'request_sha256': request_digest(req)} if include_digest else {}),
        **({'latency_ms': latency_ms} if latency_ms is not None else {}),
    }
    if cold_start:
        row['cold_start'] = True
    if status == 'answered':
        row['choice'] = chosen
        row['probabilities'] = _make_probs(req['options'], chosen, peak=peak)
        row['usage'] = {'input_tokens': 250, 'output_tokens': 1 if role == 'local' else 0}
        row['model_identity'] = {
            'model': model_id or ('qwen38-gsq' if role == 'local' else 'jev-1.14.0'),
            'method': readout_method or (
                'litjev-ninfer-chat-first-token-v1' if role == 'local' else 'jev-systemone-choice-v1'
            ),
        }
        if role == 'hosted':
            if unpriced:
                row['unpriced'] = True
            elif usd is not None:
                row['usd'] = usd
        else:
            res: dict = {}
            if vram_peak is not None:
                res['vram_mib_peak'] = vram_peak
            if vram_total is not None:
                res['vram_total_mib'] = vram_total
            if watts is not None:
                res['power_watts'] = watts
            if energy_wh is not None:
                res['energy_wh'] = energy_wh
            row['resources'] = res
    else:
        row['fallback_preserved_material'] = fallback_preserved_material
        if role == 'local' and status == 'failed':
            res = {}
            if vram_peak is not None:
                res['vram_mib_peak'] = vram_peak
            if vram_total is not None:
                res['vram_total_mib'] = vram_total
            if watts is not None:
                res['power_watts'] = watts
            if energy_wh is not None:
                res['energy_wh'] = energy_wh
            if res:
                row['resources'] = res
    return row


def test_builtin_benchmarks_pass_validate_request_and_preflight():
    for family in ('skill_selection', 'materiality_triage'):
        for stage, expected_cases, expected_reps in (('development', 6, 1), ('evaluation', 12, 2)):
            spec = ldq.build_builtin_protocol(family=family, stage=stage, primary_objective='residency')
            assert len(spec['cases']) == expected_cases
            assert spec['repetitions'] == expected_reps
            for case in spec['cases']:
                validate_request(case['request'])
                assert case['expected_choice'] in case['request']['options']
            pf = ldq.preflight_qualification(spec)
            assert pf['status'] == 'READY'
            assert pf['errors'] == []
            assert pf['scope_limit'] == ldq.SCOPE_LIMIT
            assert pf['authority_granted'] is False


def test_preflight_rejects_invalid_objective_caps_concurrency_and_envelope():
    base = ldq.build_builtin_protocol(family='skill_selection', stage='development', primary_objective='residency')

    bad_obj = ldq.preflight_qualification({**base, 'primary_objective': 'vibes'})
    assert bad_obj['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'INVALID_PRIMARY_OBJECTIVE' for e in bad_obj['errors'])

    bad_conc = ldq.preflight_qualification({**base, 'budget': {**base['budget'], 'max_concurrent_gpu_jobs': 2}})
    assert bad_conc['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'CONCURRENT_GPU_LIMIT_VIOLATION' for e in bad_conc['errors'])

    over_jobs = ldq.preflight_qualification({**base, 'budget': {**base['budget'], 'max_jobs': 80}})
    assert over_jobs['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'EXCEEDS_TECHNICAL_JOB_CAP' for e in over_jobs['errors'])

    over_cold = ldq.preflight_qualification({**base, 'budget': {**base['budget'], 'max_cold_probes': 5}})
    assert over_cold['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'INVALID_COLD_PROBE_CAP' for e in over_cold['errors'])

    # Missing binding identity field fails closed.
    bad_bind = {**base, 'local_binding': {**base['local_binding'], 'quantization': ''}}
    pf_bind = ldq.preflight_qualification(bad_bind)
    assert pf_bind['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'INCOMPLETE_BINDING_IDENTITY' for e in pf_bind['errors'])

    # Oversized >8 KiB choice request fails validate_request.
    big_case = {
        'case_id': 'oversize',
        'request': {'state': 'x' * 9000, 'question': 'Pick?', 'options': {'a': 'A', 'b': 'B'}},
        'expected_choice': 'a',
    }
    pf_big = ldq.preflight_qualification({**base, 'cases': [big_case]})
    assert pf_big['status'] == 'INVALID_PROTOCOL'
    assert any(e['code'] == 'INVALID_DECISION_REQUEST' for e in pf_big['errors'])


def test_evaluate_qualification_admit_inconclusive_keep_incumbent_and_invalid():
    eval_spec = ldq.build_builtin_protocol(
        family='materiality_triage',
        stage='evaluation',
        primary_objective='cost_reduction',
        price_kwh=0.18,
    )
    eval_spec['budget']['max_cold_probes'] = 2
    cases = eval_spec['cases']

    # 1. Clean reserved evaluation with lower total effective USD (energy included!) -> ADMIT_OPT_IN_BINDING.
    local_ok = [_make_run(c, role='local', latency_ms=220.0, watts=200.0) for _ in range(2) for c in cases]
    hosted_ok = [_make_run(c, role='hosted', latency_ms=420.0, usd='0.0020') for _ in range(2) for c in cases]
    cold_probes = [{'probe_index': 0, 'load_ms': 12000.0, 'vram_mib_before': 500, 'vram_mib_after': 16200, 'vram_total_mib': 24576, 'power_watts': 220.0}]

    admitted = ldq.evaluate_qualification({
        'experiment_id': 'qual-admit-cost',
        'protocol': eval_spec,
        'cold_probes': cold_probes,
        'warm_runs': {'local': local_ok, 'hosted': hosted_ok},
    })
    assert admitted['verdict'] == 'ADMIT_OPT_IN_BINDING'
    assert admitted['admission_scope'] == 'OPT_IN_BY_CLASS_AND_LOAD_ONLY'
    assert admitted['metrics']['monetary_comparison_allowed'] is True
    assert admitted['metrics']['local']['accuracy'] == 1.0
    assert admitted['metrics']['local']['material_recall'] == 1.0
    assert admitted['metrics']['local']['brier_score'] < 0.05
    assert admitted['metrics']['local']['local_resources']['energy_wh_cold'] > 0
    assert admitted['metrics']['local']['local_resources']['energy_wh_warm'] > 0
    assert admitted['metrics']['local']['local_resources']['energy_usd'] is not None

    # 2. cost_reduction WITHOUT price_kwh -> INCONCLUSIVE (never treats GPU as $0 free!).
    no_price_spec = ldq.build_builtin_protocol(
        family='materiality_triage',
        stage='evaluation',
        primary_objective='cost_reduction',
        price_kwh=None,
    )
    inconc_price = ldq.evaluate_qualification({
        'experiment_id': 'qual-no-price',
        'protocol': no_price_spec,
        'warm_runs': {'local': local_ok, 'hosted': hosted_ok},
    })
    assert inconc_price['verdict'] == 'INCONCLUSIVE'
    assert inconc_price['metrics']['monetary_comparison_allowed'] is False
    assert any('MONETARY_COMPARISON_UNAVAILABLE' in r for r in inconc_price['reasons'])

    # 3. Development stage passes checks -> INCONCLUSIVE (holdout required before admission).
    dev_spec = ldq.build_builtin_protocol(family='skill_selection', stage='development', primary_objective='residency')
    dev_l = [_make_run(c, role='local') for c in dev_spec['cases']]
    dev_h = [_make_run(c, role='hosted', unpriced=True) for c in dev_spec['cases']]
    dev_rep = ldq.evaluate_qualification({
        'experiment_id': 'qual-dev',
        'protocol': dev_spec,
        'warm_runs': {'local': dev_l, 'hosted': dev_h},
    })
    assert dev_rep['verdict'] == 'INCONCLUSIVE'
    assert any('DEVELOPMENT_STAGE_ONLY' in r for r in dev_rep['reasons'])

    # 4. Unsafe fallback dropping a material finding -> KEEP_INCUMBENT.
    unsafe_local = list(local_ok)
    mat_idx = next(i for i, c in enumerate(cases) if c['expected_choice'] == 'material')
    unsafe_local[mat_idx] = _make_run(cases[mat_idx], role='local', status='unavailable', fallback_preserved_material=False)
    rep_unsafe = ldq.evaluate_qualification({
        'experiment_id': 'qual-unsafe-fallback',
        'protocol': eval_spec,
        'warm_runs': {'local': unsafe_local, 'hosted': hosted_ok},
    })
    assert rep_unsafe['verdict'] == 'KEEP_INCUMBENT'
    assert rep_unsafe['metrics']['local']['fallback_safety_ok'] is False
    assert any('FALLBACK_SAFETY_VIOLATION' in r for r in rep_unsafe['reasons'])

    # 5. Memory pressure exceeding threshold (>90% VRAM) -> KEEP_INCUMBENT.
    vram_heavy = [_make_run(c, role='local', vram_peak=23500.0, vram_total=24576.0) for _ in range(2) for c in cases]
    rep_vram = ldq.evaluate_qualification({
        'experiment_id': 'qual-vram-pressure',
        'protocol': eval_spec,
        'warm_runs': {'local': vram_heavy, 'hosted': hosted_ok},
    })
    assert rep_vram['verdict'] == 'KEEP_INCUMBENT'
    assert any('MEMORY_PRESSURE_EXCEEDED' in r for r in rep_vram['reasons'])

    # 6. Poor calibration / high-confidence errors -> KEEP_INCUMBENT.
    wrong_hc = [
        _make_run(
            c,
            role='local',
            choice=('non_material' if c['expected_choice'] == 'material' else 'material'),
            peak=0.95,
        )
        for _ in range(2)
        for c in cases
    ]
    rep_cal = ldq.evaluate_qualification({
        'experiment_id': 'qual-bad-cal',
        'protocol': eval_spec,
        'warm_runs': {'local': wrong_hc, 'hosted': hosted_ok},
    })
    assert rep_cal['verdict'] == 'KEEP_INCUMBENT'
    assert rep_cal['metrics']['local']['high_confidence_error_rate'] == 1.0
    assert rep_cal['metrics']['local']['brier_score'] > 1.0

    # 7. Mixing cold_start into warm_runs -> INVALID_PROTOCOL.
    mixed = list(local_ok)
    mixed[0] = _make_run(cases[0], role='local', cold_start=True)
    rep_cold_mix = ldq.evaluate_qualification({
        'experiment_id': 'qual-cold-mix',
        'protocol': eval_spec,
        'warm_runs': {'local': mixed, 'hosted': hosted_ok},
    })
    assert rep_cold_mix['verdict'] == 'INVALID_PROTOCOL'
    assert any('COLD_MIXED_INTO_WARM' in r for r in rep_cold_mix['reasons'])


def test_run_qualification_handles_gpu_contention_safely_and_preserves_material():
    spec = ldq.build_builtin_protocol(
        family='materiality_triage',
        stage='evaluation',
        primary_objective='residency',
        price_kwh=0.18,
    )
    # 24 local calls: first call sees GPU held by another job (safe fallback!), remaining 23 run warm and accurate.
    probe_calls = {'n': 0}

    def status_probe():
        probe_calls['n'] += 1
        if probe_calls['n'] == 1:
            return {
                'current_model': 'qwen38-gsq',
                'gpu_coordination': {'enabled': True, 'held': True},
                'backend_load': {'admitted': 0},
                'vram_mib_used': 15800.0,
                'vram_total_mib': 24576.0,
            }
        return {
            'current_model': 'qwen38-gsq',
            'gpu_coordination': {'enabled': True, 'held': False},
            'backend_load': {'admitted': 0},
            'vram_mib_used': 15800.0,
            'vram_total_mib': 24576.0,
        }

    expected_by_digest = {request_digest(c['request']): c['expected_choice'] for c in spec['cases']}

    def local_assess(req):
        exp = expected_by_digest[request_digest(req)]
        return {
            'choice': exp,
            'probabilities': _make_probs(req['options'], exp, peak=0.92),
            'usage': {'input_tokens': 200, 'output_tokens': 1},
            'model_identity': {'model': 'qwen38-gsq', 'method': 'litjev-ninfer-chat-first-token-v1'},
        }

    def hosted_assess(req):
        exp = expected_by_digest[request_digest(req)]
        return {
            'choice': exp,
            'probabilities': _make_probs(req['options'], exp, peak=0.91),
            'usage': {'input_tokens': 200, 'output_tokens': 0},
            'model_identity': {'model': 'jev-1.14.0', 'method': 'jev-systemone-choice-v1'},
        }

    report = ldq.run_qualification(
        spec,
        local_assess=local_assess,
        hosted_assess=hosted_assess,
        status_probe=status_probe,
        power_probe=lambda _b, _e: (175.0, 0.25),
        hosted_usd_per_1m_input=0.50,
    )
    assert report['verdict'] == 'ADMIT_OPT_IN_BINDING'
    assert report['metrics']['local']['local_resources']['gpu_contention_events'] == 1
    assert report['metrics']['local']['fallback_count'] == 1
    assert report['metrics']['local']['fallback_safety_ok'] is True
    assert report['metrics']['local']['material_recall'] == 1.0
    assert report['metrics']['agreement_when_both_answered']['rate'] == 1.0


def test_summarize_judge_logs_and_cli_smoke(tmp_path, capsys):
    serve = tmp_path / 'serve'
    serve.mkdir(parents=True)
    (serve / 'jev-shadow.jsonl').write_text(
        json.dumps({'local': {'choice': 'cheap'}, 'jev': {'choice': 'cheap'}}) + '\n'
        + json.dumps({'local': {'choice': 'local'}, 'jev': {'choice': 'cheap'}}) + '\n',
        encoding='utf-8',
    )
    (serve / 'audit-judge.jsonl').write_text(
        json.dumps({'kind': 'materiality', 'items': [{'local': {'choice': 'material'}, 'jev': {'choice': 'material'}}]}) + '\n'
        + json.dumps({
            'kind': 'fix',
            'novelty': [{'local': {'choice': 'new'}, 'jev': {'choice': 'new'}}],
            'proportion': {'local': {'choice': 'proportional'}, 'jev': {'choice': 'overbuilt'}},
        }) + '\n',
        encoding='utf-8',
    )

    summary = ldq.summarize_judge_logs(tmp_path)
    assert summary['schema'] == ldq.LOG_SUMMARY_SCHEMA
    assert summary['logs']['jev-shadow.jsonl']['both_answered'] == 2
    assert summary['logs']['jev-shadow.jsonl']['agreed'] == 1
    assert summary['logs']['audit-judge.jsonl']['both_answered'] == 3
    assert summary['logs']['audit-judge.jsonl']['agreed'] == 2

    # CLI smoke: builtin-spec -> preflight -> summarize-logs -> evaluate.
    assert ldq.main(['builtin-spec', '--family', 'skill_selection', '--stage', 'development', '--objective', 'residency']) == 0
    spec = json.loads(capsys.readouterr().out)
    spec_file = _write_json(tmp_path / 'spec.json', spec)
    assert ldq.main(['preflight', '--spec', str(spec_file)]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'READY'

    assert ldq.main(['summarize-logs', '--storage', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['logs']['jev-shadow.jsonl']['rows'] == 2

    manifest = _write_json(tmp_path / 'manifest.json', {
        'experiment_id': 'cli-dev-smoke',
        'protocol': spec,
        'warm_runs': {
            'local': [_make_run(c, role='local') for c in spec['cases']],
            'hosted': [_make_run(c, role='hosted') for c in spec['cases']],
        },
    })
    assert ldq.main(['evaluate', '--manifest', str(manifest), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['verdict'] == 'INCONCLUSIVE'


def test_codex_hardening_invariants_all_ten_guards():
    eval_spec = ldq.build_builtin_protocol(
        family='materiality_triage',
        stage='evaluation',
        primary_objective='cost_reduction',
        price_kwh=0.18,
    )
    eval_spec['budget']['max_cold_probes'] = 2
    cases = eval_spec['cases']
    local_ok = [_make_run(c, role='local', latency_ms=200.0, watts=180.0) for _ in range(2) for c in cases]
    hosted_ok = [_make_run(c, role='hosted', latency_ms=400.0, usd='0.0020') for _ in range(2) for c in cases]

    # 1. Locked protocol cannot be overridden via top-level manifest keys (including omitted thresholds).
    dev_spec = ldq.build_builtin_protocol(family='materiality_triage', stage='development', primary_objective='cost_reduction')
    override_rep = ldq.evaluate_qualification({
        'experiment_id': 'override-attempt',
        'protocol': dev_spec,
        'stage': 'evaluation',
        'primary_objective': 'residency',
        'warm_runs': {
            'local': [_make_run(c, role='local') for c in dev_spec['cases']],
            'hosted': [_make_run(c, role='hosted') for c in dev_spec['cases']],
        },
    })
    assert override_rep['verdict'] == 'INVALID_PROTOCOL'
    assert any('PROTOCOL_OVERRIDE_FORBIDDEN' in r for r in override_rep['reasons'])

    thresh_override_rep = ldq.evaluate_qualification({
        'experiment_id': 'thresh-override',
        'protocol': eval_spec,
        'thresholds': {'max_p95_latency_ms': 9999.0},
        'warm_runs': {
            'local': [_make_run(c, role='local', latency_ms=3000.0, watts=180.0) for _ in range(2) for c in cases],
            'hosted': hosted_ok,
        },
    })
    assert thresh_override_rep['verdict'] == 'INVALID_PROTOCOL'
    assert any('PROTOCOL_OVERRIDE_FORBIDDEN' in r for r in thresh_override_rep['reasons'])

    # 2 & 4. Double failure OR disabled/incomplete gpu_coordination fails closed without local dispatch!
    dispatched_local = {'n': 0}

    def unexpected_local(_req):
        dispatched_local['n'] += 1
        raise AssertionError('local_assess must not run when GPU coordination is disabled/unknown')

    double_fail = ldq.run_qualification(
        eval_spec,
        local_assess=unexpected_local,
        hosted_assess=lambda _req: (_ for _ in ()).throw(ValueError('ASSESSMENT_BACKEND_UNAVAILABLE')),
        status_probe=lambda: {
            'current_model': 'qwen38-gsq',
            'gpu_coordination': {'enabled': False, 'held': False},
            'backend_load': {'admitted': 0},
        },
    )
    assert dispatched_local['n'] == 0
    assert double_fail['verdict'] == 'KEEP_INCUMBENT'
    assert double_fail['metrics']['local']['fallback_safety_ok'] is False

    # 3 & 5. Wrong binding identity or missing request digest -> INVALID_PROTOCOL.
    wrong_id_local = [_make_run(c, role='local', model_id='unrelated-model') for _ in range(2) for c in cases]
    rep_wrong_id = ldq.evaluate_qualification({
        'experiment_id': 'wrong-id',
        'protocol': eval_spec,
        'warm_runs': {'local': wrong_id_local, 'hosted': hosted_ok},
    })
    assert rep_wrong_id['verdict'] == 'INVALID_PROTOCOL'
    assert any('BINDING_MODEL_MISMATCH' in r for r in rep_wrong_id['reasons'])

    no_digest_local = [_make_run(c, role='local', include_digest=False) for _ in range(2) for c in cases]
    rep_no_dig = ldq.evaluate_qualification({
        'experiment_id': 'no-digest',
        'protocol': eval_spec,
        'warm_runs': {'local': no_digest_local, 'hosted': hosted_ok},
    })
    assert rep_no_dig['verdict'] == 'INVALID_PROTOCOL'
    assert any('MISSING_REQUEST_DIGEST' in r for r in rep_no_dig['reasons'])

    # 6. Truncated repetitions (1 rep when protocol requires 2) -> INVALID_PROTOCOL.
    rep_trunc = ldq.evaluate_qualification({
        'experiment_id': 'trunc-reps',
        'protocol': eval_spec,
        'warm_runs': {
            'local': [_make_run(c, role='local') for c in cases],
            'hosted': [_make_run(c, role='hosted') for c in cases],
        },
    })
    assert rep_trunc['verdict'] == 'INVALID_PROTOCOL'
    assert any('INCOMPLETE_CASE_REPETITIONS' in r for r in rep_trunc['reasons'])

    # 7. Unmeasured cold probe blocks monetary_comparison_allowed -> INCONCLUSIVE under cost_reduction.
    rep_unmeas_cold = ldq.evaluate_qualification({
        'experiment_id': 'unmeas-cold',
        'protocol': eval_spec,
        'cold_probes': [{'probe_index': 0, 'load_ms': 120000.0}],  # missing power_watts/energy_wh!
        'warm_runs': {'local': local_ok, 'hosted': hosted_ok},
    })
    assert rep_unmeas_cold['verdict'] == 'INCONCLUSIVE'
    assert rep_unmeas_cold['metrics']['monetary_comparison_allowed'] is False
    assert rep_unmeas_cold['metrics']['local']['local_resources']['unmeasured_energy_calls'] == 1

    # 8. Missing latency_ms blocks admission -> INCONCLUSIVE (LATENCY_UNMEASURED).
    no_lat_local = [_make_run(c, role='local', latency_ms=None, energy_wh=0.01) for _ in range(2) for c in cases]
    rep_no_lat = ldq.evaluate_qualification({
        'experiment_id': 'no-latency',
        'protocol': eval_spec,
        'warm_runs': {'local': no_lat_local, 'hosted': hosted_ok},
    })
    assert rep_no_lat['verdict'] == 'INCONCLUSIVE'
    assert any('LATENCY_UNMEASURED' in r for r in rep_no_lat['reasons'])

    # 9. Selective risk is NOT diluted by low-confidence answers (1/1 wrong high-conf -> 100% HC error rate -> KEEP_INCUMBENT).
    diluted_local = [
        _make_run(c, role='local', peak=0.70) for _ in range(2) for c in cases
    ]
    diluted_local[0] = _make_run(
        cases[0],
        role='local',
        choice=('non_material' if cases[0]['expected_choice'] == 'material' else 'material'),
        peak=0.95,
    )
    rep_diluted = ldq.evaluate_qualification({
        'experiment_id': 'selective-risk-undiluted',
        'protocol': eval_spec,
        'warm_runs': {'local': diluted_local, 'hosted': hosted_ok},
    })
    assert rep_diluted['verdict'] == 'KEEP_INCUMBENT'
    assert rep_diluted['metrics']['local']['high_confidence_decisions'] == 1
    assert rep_diluted['metrics']['local']['high_confidence_error_rate'] == 1.0
