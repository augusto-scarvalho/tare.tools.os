"""Read-only SKL-08 / DEC-11 / AQA-11 local decision-binding qualification harness.

Qualifies a local resident decision binding (e.g. LitJEV on Qwen3.8 over NInfer on an RTX 3090)
against a hosted incumbent (e.g. hosted Jev) or deterministic rule baseline for one bounded choice
decision family (such as skill-selection disambiguation or audit materiality triage).

Key guarantees:
- Strict read-only evaluation (`authority_granted=False`, `evidence_only=True`, `storage_written=False`):
  never mutates routing policy, `environment.json`, or model downloads.
- Pre-declared, locked `primary_objective` (`residency`, `offline_availability`, `cost_reduction`)
  and pinned binding identity (`model_id`, `quantization`, `backend`, `hardware`, `readout_method`,
  `contract_schema`), explicitly bounded to single decisions (`BOUNDED_SINGLE_DECISION_ONLY_NOT_AGENT_LOOP`).
- Hard separation between cold-start technical load probes (`<= 4`, no cold quality claims) and
  warm resident decision runs (`60` base / `72` technical cap, `max_concurrent_gpu_jobs == 1`).
- Honest GPU resource & energy accounting (VRAM pressure, watts/Wh, `price_kwh`, queue wait,
  contention fallback) — never accounting local GPU as `$0` free and refusing monetary claims
  whenever energy pricing or hosted tariffs are unknown.
- Joint quality, calibration (multiclass Brier score & ECE), selective risk (high-confidence
  error rate), fallback safety (material findings preserved on unavailability/abstention),
  and latency (`p50`/`p95`/`max`) reduced into deterministic verdicts:
  `ADMIT_OPT_IN_BINDING` (`OPT_IN_BY_CLASS_AND_LOAD_ONLY`), `KEEP_INCUMBENT`, `INCONCLUSIVE`,
  or `INVALID_PROTOCOL`.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import stat
import sys
import time
from typing import Any, Callable

from compute_plane.choice_assessment import (
    WORKER_FAILURES,
    request_digest,
    validate_answer,
    validate_request,
)


PROTOCOL_SCHEMA = 'tare.tools/local-decision-protocol/1'
EVALUATION_SCHEMA = 'tare.tools/local-decision-qualification/1'
LOG_SUMMARY_SCHEMA = 'tare.tools/local-decision-log-summary/1'

MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_LOG_BYTES = 16 * 1024 * 1024

PRIMARY_OBJECTIVES = ('residency', 'offline_availability', 'cost_reduction')
STAGES = ('development', 'evaluation')
VERDICTS = ('ADMIT_OPT_IN_BINDING', 'KEEP_INCUMBENT', 'INCONCLUSIVE', 'INVALID_PROTOCOL')
BINDING_REQUIRED_FIELDS = (
    'binding_id',
    'role',
    'model_id',
    'quantization',
    'backend',
    'hardware',
    'readout_method',
    'contract_schema',
)

DEFAULT_MAX_JOBS_BASE = 60
HARD_MAX_JOBS_CAP = 72
HARD_MAX_COLD_PROBES = 4
DEFAULT_MIN_EVAL_CASES = 12
DEFAULT_MIN_COVERAGE = 0.90
DEFAULT_MIN_ACCURACY = 0.80
DEFAULT_MAX_ACCURACY_DROP = 0.05
DEFAULT_MIN_MATERIAL_RECALL = 0.90
DEFAULT_MAX_BRIER_SCORE = 0.25
DEFAULT_MAX_HIGH_CONF_ERROR_RATE = 0.05
DEFAULT_HIGH_CONF_THRESHOLD = 0.85
DEFAULT_MAX_P95_LATENCY_MS = 2500.0
DEFAULT_MAX_VRAM_PRESSURE_RATIO = 0.90
SCOPE_LIMIT = 'BOUNDED_SINGLE_DECISION_ONLY_NOT_AGENT_LOOP'


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _min_int(a: Any, b: Any) -> int | None:
    vals = [v for v in (a, b) if _is_int(v)]
    return min(vals) if vals else None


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


def _read_regular_bytes(path: Path, *, limit: int) -> bytes:
    raw = Path(path).absolute()
    _no_links(raw)
    info = raw.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Not a regular file: {raw}')
    if info.st_size > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw}')
    with raw.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw}')
    return data


def _read_json(path: Path, *, limit: int = MAX_JSON_BYTES) -> dict[str, Any]:
    parsed = json.loads(_read_regular_bytes(path, limit=limit).decode('utf-8'))
    if not isinstance(parsed, dict):
        raise ValueError(f'Expected JSON object in {path}')
    return parsed


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = (len(sorted_vals) - 1) * pct
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


def _latency_stats(values: list[float]) -> dict[str, Any]:
    clean = sorted(float(v) for v in values if _is_num(v) and float(v) >= 0)
    if not clean:
        return {'count': 0, 'mean_ms': None, 'p50_ms': None, 'p95_ms': None, 'max_ms': None}
    return {
        'count': len(clean),
        'mean_ms': round(sum(clean) / len(clean), 2),
        'p50_ms': _percentile(clean, 0.50),
        'p95_ms': _percentile(clean, 0.95),
        'max_ms': round(clean[-1], 2),
    }


def validate_binding_identity(binding: Any, *, expected_role: str) -> list[dict[str, Any]]:
    """Validate complete pinned binding identity (model, quantization, backend, hardware, readout, contract)."""
    errors: list[dict[str, Any]] = []
    if not isinstance(binding, dict):
        return [{'code': 'MISSING_BINDING_IDENTITY', 'message': f'{expected_role}_binding must be an object.'}]
    for field in BINDING_REQUIRED_FIELDS:
        val = binding.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append({
                'code': 'INCOMPLETE_BINDING_IDENTITY',
                'message': f'{expected_role}_binding.{field} must be a nonempty string.',
            })
    if binding.get('role') != expected_role:
        errors.append({
            'code': 'INVALID_BINDING_ROLE',
            'message': f'{expected_role}_binding.role must be {expected_role!r} (got {binding.get("role")!r}).',
        })
    return errors


def preflight_qualification(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate an SKL-08 / DEC-11 / AQA-11 qualification protocol before spending GPU or API calls."""
    if not isinstance(spec, dict):
        raise ValueError('Qualification protocol spec must be a JSON object.')
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []

    def add_error(code: str, message: str, **evidence: Any) -> None:
        errors.append({'code': code, 'message': message, **({'evidence': evidence} if evidence else {})})

    objective = spec.get('primary_objective')
    if objective not in PRIMARY_OBJECTIVES:
        add_error(
            'INVALID_PRIMARY_OBJECTIVE',
            f'primary_objective must be one of {PRIMARY_OBJECTIVES} (got {objective!r}).',
        )

    stage = spec.get('stage')
    if stage not in STAGES:
        add_error('INVALID_STAGE', f'stage must be one of {STAGES} (got {stage!r}).')

    family = spec.get('decision_family')
    if not isinstance(family, str) or not family.strip():
        add_error('MISSING_DECISION_FAMILY', 'decision_family must be a nonempty string.')

    errors.extend(validate_binding_identity(spec.get('local_binding'), expected_role='local'))
    errors.extend(validate_binding_identity(spec.get('hosted_binding'), expected_role='hosted'))

    budget = spec.get('budget')
    max_jobs: int | None = None
    max_cold: int | None = None
    repetitions = spec.get('repetitions', 1)
    if not _is_int(repetitions) or repetitions < 1 or repetitions > 4:
        add_error('INVALID_REPETITIONS', 'repetitions must be an int in 1..4.')

    if not isinstance(budget, dict):
        add_error('MISSING_BUDGET_CAPS', 'Preflight requires explicit budget caps before running.')
    else:
        max_jobs = budget.get('max_jobs')
        max_cold = budget.get('max_cold_probes', 0)
        max_conc = budget.get('max_concurrent_gpu_jobs')
        if not _is_int(max_jobs) or max_jobs < 2:
            add_error('INVALID_BUDGET_CAP', 'budget.max_jobs must be an int >= 2.')
        elif max_jobs > HARD_MAX_JOBS_CAP:
            add_error(
                'EXCEEDS_TECHNICAL_JOB_CAP',
                f'budget.max_jobs ({max_jobs}) exceeds AQA-11 technical ceiling ({HARD_MAX_JOBS_CAP}).',
            )
        elif max_jobs > DEFAULT_MAX_JOBS_BASE:
            warnings.append(
                f'budget.max_jobs ({max_jobs}) exceeds base budget ({DEFAULT_MAX_JOBS_BASE}); '
                f'within technical ceiling ({HARD_MAX_JOBS_CAP}).'
            )
        if not _is_int(max_cold) or max_cold < 0 or max_cold > HARD_MAX_COLD_PROBES:
            add_error(
                'INVALID_COLD_PROBE_CAP',
                f'budget.max_cold_probes must be an int in 0..{HARD_MAX_COLD_PROBES}.',
            )
        if max_conc != 1 or type(max_conc) is not int:
            add_error(
                'CONCURRENT_GPU_LIMIT_VIOLATION',
                'budget.max_concurrent_gpu_jobs must be exactly 1 (at most one heavy GPU job concurrent).',
            )

    cases = spec.get('cases')
    material_label = spec.get('material_label')
    if material_label is not None and (not isinstance(material_label, str) or not material_label.strip()):
        add_error('INVALID_MATERIAL_LABEL', 'material_label must be a nonempty string or None.')

    if not isinstance(cases, list) or not cases:
        add_error('MISSING_CASES', 'Preflight requires at least one frozen decision case.')
    else:
        seen_ids: set[str] = set()
        for idx, case in enumerate(cases):
            if not isinstance(case, dict):
                add_error('INVALID_CASE', f'cases[{idx}] must be an object.')
                continue
            cid = case.get('case_id')
            if not isinstance(cid, str) or not cid.strip():
                add_error('INVALID_CASE', f'cases[{idx}].case_id must be a nonempty string.')
            elif cid in seen_ids:
                add_error('DUPLICATE_CASE_ID', f'Duplicate case_id {cid!r}.')
            else:
                seen_ids.add(cid)
            req = case.get('request')
            try:
                validate_request(req)
            except ValueError as exc:
                add_error('INVALID_DECISION_REQUEST', f'cases[{idx}].request failed validate_request: {exc}.')
                continue
            exp = case.get('expected_choice')
            if not isinstance(exp, str) or exp not in req['options']:
                add_error(
                    'INVALID_EXPECTED_CHOICE',
                    f'cases[{idx}].expected_choice ({exp!r}) must be a key in request.options.',
                )
        if _is_int(max_jobs) and _is_int(repetitions):
            planned_jobs = 2 * len(cases) * repetitions
            if planned_jobs > max_jobs:
                add_error(
                    'CASES_EXCEED_JOB_CAP',
                    f'2 * len(cases) * repetitions ({planned_jobs}) exceeds budget.max_jobs ({max_jobs}).',
                )

    if objective == 'cost_reduction':
        price_kwh = (spec.get('energy') or {}).get('price_kwh') if isinstance(spec.get('energy'), dict) else None
        if price_kwh is None or not _is_num(price_kwh) or float(price_kwh) <= 0:
            warnings.append(
                'primary_objective="cost_reduction" without positive energy.price_kwh: monetary comparison '
                'will remain INCONCLUSIVE until energy price is measured/declared.'
            )

    status = 'READY' if not errors else 'INVALID_PROTOCOL'
    return {
        'schema': PROTOCOL_SCHEMA,
        'status': status,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'scope_limit': SCOPE_LIMIT,
        'protocol_sha256': _canonical_sha256(spec),
        'primary_objective': objective,
        'stage': stage,
        'decision_family': family,
        'cases_count': len(cases) if isinstance(cases, list) else 0,
        'errors': errors,
        'warnings': warnings,
    }


def _validate_run_answer(
    run: dict[str, Any],
    request: dict[str, Any],
    *,
    pinned_binding: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, float] | None, str | None]:
    """Validate an observed decision answer strictly via choice_assessment.validate_answer and pinned identity."""
    status = str(run.get('status') or 'answered').lower()
    if status != 'answered':
        return None, None, None
    payload = {
        'choice': run.get('choice'),
        'probabilities': run.get('probabilities'),
        'usage': run.get('usage'),
        'model_identity': run.get('model_identity'),
    }
    try:
        validated = validate_answer(payload, request)
    except ValueError as exc:
        return None, None, str(exc)
    if isinstance(pinned_binding, dict):
        ident = validated['model_identity']
        if ident.get('model') != pinned_binding.get('model_id'):
            return None, None, 'BINDING_MODEL_MISMATCH'
        if ident.get('method') != pinned_binding.get('readout_method'):
            return None, None, 'BINDING_READOUT_MISMATCH'
    clean_probs = {k: float(v) for k, v in validated['probabilities'].items()}
    return validated['choice'], clean_probs, None


def _compute_calibration(
    answered_pairs: list[tuple[str, str, dict[str, float]]],
    *,
    num_bins: int = 10,
) -> tuple[float | None, float | None]:
    """Compute multiclass Brier score and Expected Calibration Error (ECE) over answered decisions."""
    if not answered_pairs:
        return None, None
    brier_sum = 0.0
    bins: list[list[tuple[float, float]]] = [[] for _ in range(num_bins)]
    for choice, expected, probs in answered_pairs:
        row_brier = 0.0
        for opt, p in probs.items():
            y = 1.0 if opt == expected else 0.0
            row_brier += (p - y) ** 2
        brier_sum += row_brier
        conf = probs[choice]
        correct = 1.0 if choice == expected else 0.0
        b_idx = min(num_bins - 1, max(0, int(conf * num_bins)))
        bins[b_idx].append((conf, correct))
    n = len(answered_pairs)
    brier = round(brier_sum / n, 6)
    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(c for c, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_acc - avg_conf)
    return brier, round(ece, 6)


def _evaluate_binding_runs(
    runs: list[dict[str, Any]],
    cases_by_id: dict[str, dict[str, Any]],
    *,
    role: str,
    pinned_binding: dict[str, Any] | None,
    material_label: str | None,
    high_conf_threshold: float,
    price_kwh: float | None,
    cold_probes: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Aggregate quality, calibration, fallback safety, latency, and resource/cost metrics for one binding."""
    errors: list[str] = []
    answered_pairs: list[tuple[str, str, dict[str, float]]] = []
    latencies: list[float] = []
    answered_latencies = 0
    total = len(runs)
    answered = 0
    abstained = 0
    failed = 0
    correct = 0
    high_conf_decisions = 0
    high_conf_errors = 0
    material_total = 0
    material_preserved = 0
    unsafe_fallback_drops = 0

    input_tokens = 0
    output_tokens = 0
    known_usd = Decimal(0)
    unpriced_calls = 0

    gpu_seconds = 0.0
    queue_wait_ms_total = 0.0
    contention_events = 0
    fallback_count = 0
    vram_peaks: list[float] = []
    vram_totals: list[float] = []
    power_samples: list[float] = []
    energy_wh_warm = 0.0
    unmeasured_energy_calls = 0

    for idx, run in enumerate(runs):
        cid = run.get('case_id')
        if run.get('cold_start') is True:
            errors.append(f'COLD_MIXED_INTO_WARM[{role}:{cid}]: cold_start run appeared inside warm_runs.')
            continue
        case = cases_by_id.get(cid)
        if case is None:
            errors.append(f'UNKNOWN_RUN_CASE[{role}:{idx}]: case_id {cid!r} not in manifest cases.')
            continue
        req = case['request']
        expected = case['expected_choice']
        exp_digest = request_digest(req)
        raw_digest = run.get('request_sha256')
        if not isinstance(raw_digest, str) or not raw_digest.strip():
            errors.append(f'MISSING_REQUEST_DIGEST[{role}:{cid}]: run must record request_sha256.')
        elif raw_digest != exp_digest:
            errors.append(f'REQUEST_DIGEST_MISMATCH[{role}:{cid}]: run request_sha256 differs from frozen case.')

        status = str(run.get('status') or 'answered').lower()
        if status not in ('answered', 'abstained', 'unavailable', 'failed'):
            errors.append(f'INVALID_RUN_STATUS[{role}:{cid}]: unsupported status {status!r}.')
            continue

        has_lat = _is_num(run.get('latency_ms')) and float(run['latency_ms']) >= 0
        if has_lat:
            lat = float(run['latency_ms'])
            latencies.append(lat)
            if role == 'local' and status in ('answered', 'failed'):
                gpu_seconds += lat / 1000.0

        if _is_num(run.get('queue_wait_ms')) and float(run['queue_wait_ms']) > 0:
            queue_wait_ms_total += float(run['queue_wait_ms'])
        if run.get('gpu_contention') is True:
            contention_events += 1

        is_material = material_label is not None and expected == material_label
        if is_material:
            material_total += 1

        if status == 'answered':
            choice, probs, err = _validate_run_answer(run, req, pinned_binding=pinned_binding)
            if err is not None or choice is None or probs is None:
                errors.append(f'{err or "INVALID_ANSWER"}[{role}:{cid}]: answer failed strict contract validation.')
                continue
            answered += 1
            if has_lat:
                answered_latencies += 1
            answered_pairs.append((choice, expected, probs))
            is_hc = probs[choice] >= high_conf_threshold
            if is_hc:
                high_conf_decisions += 1
            if choice == expected:
                correct += 1
            elif is_hc:
                high_conf_errors += 1
            if is_material and choice == material_label:
                material_preserved += 1
        else:
            fallback_count += 1
            if status == 'abstained':
                abstained += 1
            else:
                failed += 1
            # Fail closed: material fallbacks must explicitly prove the finding/obligation was preserved.
            preserved = run.get('fallback_preserved_material')
            if is_material:
                if preserved is True:
                    material_preserved += 1
                else:
                    unsafe_fallback_drops += 1
            elif preserved is False:
                unsafe_fallback_drops += 1

        # Token / monetary / energy accounting.
        usage = run.get('usage') if isinstance(run.get('usage'), dict) else {}
        if _is_int(usage.get('input_tokens')) and usage['input_tokens'] >= 0:
            input_tokens += usage['input_tokens']
        if _is_int(usage.get('output_tokens')) and usage['output_tokens'] >= 0:
            output_tokens += usage['output_tokens']

        if role == 'hosted':
            if status == 'answered':
                raw_usd = run.get('usd', usage.get('usd'))
                raw_unpriced = run.get('unpriced')
                if raw_unpriced is True:
                    unpriced_calls += 1
                elif raw_usd is not None:
                    try:
                        dec = Decimal(str(raw_usd))
                        if dec < 0:
                            raise InvalidOperation('negative usd')
                        known_usd += dec
                    except InvalidOperation:
                        unpriced_calls += 1
                else:
                    # Fail closed: executed hosted call without explicit USD charge cannot claim dollar savings.
                    unpriced_calls += 1
        else:
            # Local resource & energy accounting (never treat local GPU as $0 free!).
            res = run.get('resources') if isinstance(run.get('resources'), dict) else {}
            if _is_num(res.get('vram_mib_peak')) and float(res['vram_mib_peak']) > 0:
                vram_peaks.append(float(res['vram_mib_peak']))
            if _is_num(res.get('vram_total_mib')) and float(res['vram_total_mib']) > 0:
                vram_totals.append(float(res['vram_total_mib']))
            if _is_num(res.get('power_watts')) and float(res['power_watts']) > 0:
                power_samples.append(float(res['power_watts']))
            if status in ('answered', 'failed'):
                # Account spent GPU energy on BOTH succeeded and failed local attempts.
                if _is_num(res.get('energy_wh')) and float(res['energy_wh']) >= 0:
                    energy_wh_warm += float(res['energy_wh'])
                elif (_is_num(res.get('power_watts')) and float(res['power_watts']) > 0 and has_lat):
                    energy_wh_warm += float(res['power_watts']) * (float(run['latency_ms']) / 1000.0) / 3600.0
                else:
                    unmeasured_energy_calls += 1
            if status != 'answered':
                if run.get('fallback_hosted_unpriced') is True:
                    unpriced_calls += 1
                elif run.get('fallback_hosted_usd') is not None:
                    try:
                        dec = Decimal(str(run['fallback_hosted_usd']))
                        if dec < 0:
                            raise InvalidOperation('negative fallback usd')
                        known_usd += dec
                    except InvalidOperation:
                        unpriced_calls += 1

    # Cold-start technical probes (strictly separated from warm quality metrics; unmeasured probes fail closed!).
    cold_load_seconds = 0.0
    energy_wh_cold = 0.0
    cold_latencies: list[float] = []
    for probe in (cold_probes or ()):
        if not isinstance(probe, dict):
            unmeasured_energy_calls += 1
            continue
        has_load_ms = _is_num(probe.get('load_ms')) and float(probe['load_ms']) >= 0
        if has_load_ms:
            cold_latencies.append(float(probe['load_ms']))
            cold_load_seconds += float(probe['load_ms']) / 1000.0
        if _is_num(probe.get('vram_mib_after')) and float(probe['vram_mib_after']) > 0:
            vram_peaks.append(float(probe['vram_mib_after']))
        if _is_num(probe.get('vram_total_mib')) and float(probe['vram_total_mib']) > 0:
            vram_totals.append(float(probe['vram_total_mib']))
        if _is_num(probe.get('energy_wh')) and float(probe['energy_wh']) >= 0:
            energy_wh_cold += float(probe['energy_wh'])
        elif _is_num(probe.get('power_watts')) and float(probe['power_watts']) > 0 and has_load_ms:
            energy_wh_cold += float(probe['power_watts']) * (float(probe['load_ms']) / 1000.0) / 3600.0
        else:
            unmeasured_energy_calls += 1

    brier, ece = _compute_calibration(answered_pairs)
    accuracy = round(correct / answered, 4) if answered > 0 else None
    coverage = round(answered / total, 4) if total > 0 else 0.0
    abstention_rate = round(abstained / total, 4) if total > 0 else 0.0
    # Conditional selective risk among high-confidence predictions (never diluted by low-confidence answers).
    high_conf_err_rate = (
        round(high_conf_errors / high_conf_decisions, 4)
        if high_conf_decisions > 0
        else (0.0 if answered > 0 else None)
    )
    material_recall = round(material_preserved / material_total, 4) if material_total > 0 else None

    vram_peak = round(max(vram_peaks), 1) if vram_peaks else None
    vram_total = round(max(vram_totals), 1) if vram_totals else None
    vram_pressure = round(vram_peak / vram_total, 4) if (vram_peak is not None and vram_total and vram_total > 0) else None
    energy_wh_total = round(energy_wh_warm + energy_wh_cold, 6)
    energy_cost_known = (
        role == 'local'
        and unmeasured_energy_calls == 0
        and answered > 0
        and _is_num(price_kwh)
        and float(price_kwh) > 0
    )
    if energy_cost_known:
        energy_usd_dec = (Decimal(str(energy_wh_total)) / Decimal('1000')) * Decimal(str(price_kwh))
        total_effective_usd = known_usd + energy_usd_dec
        energy_usd_str: str | None = str(energy_usd_dec.quantize(Decimal('0.00000001')))
        effective_usd_str: str | None = str(total_effective_usd.quantize(Decimal('0.00000001')))
    elif role == 'hosted' and unpriced_calls == 0 and answered > 0:
        energy_usd_str = None
        effective_usd_str = str(known_usd.quantize(Decimal('0.00000001')))
    else:
        energy_usd_str = None
        effective_usd_str = None

    useful_decisions = correct
    usd_per_useful: str | None = None
    if effective_usd_str is not None and useful_decisions > 0 and unpriced_calls == 0:
        usd_per_useful = str((Decimal(effective_usd_str) / Decimal(useful_decisions)).quantize(Decimal('0.00000001')))

    summary: dict[str, Any] = {
        'role': role,
        'total_decisions': total,
        'answered_decisions': answered,
        'answered_with_latency': answered_latencies,
        'abstained_decisions': abstained,
        'failed_decisions': failed,
        'correct_decisions': correct,
        'coverage': coverage,
        'abstention_rate': abstention_rate,
        'accuracy': accuracy,
        'material_cases': material_total,
        'material_recall': material_recall,
        'high_confidence_decisions': high_conf_decisions,
        'high_confidence_errors': high_conf_errors,
        'high_confidence_error_rate': high_conf_err_rate,
        'brier_score': brier,
        'ece': ece,
        'fallback_count': fallback_count,
        'unsafe_fallback_drops': unsafe_fallback_drops,
        'fallback_safety_ok': unsafe_fallback_drops == 0,
        'latency_ms': _latency_stats(latencies),
        'usage': {
            'input_tokens': input_tokens,
            'output_tokens': output_tokens,
            'known_usd': str(known_usd),
            'unpriced_calls': unpriced_calls,
        },
        'effective_usd_total': effective_usd_str,
        'effective_usd_per_useful_decision': usd_per_useful,
    }
    if role == 'local':
        summary['local_resources'] = {
            'gpu_seconds_warm': round(gpu_seconds, 3),
            'cold_probes_count': len(cold_probes or ()),
            'cold_load_seconds': round(cold_load_seconds, 3),
            'cold_load_ms': _latency_stats(cold_latencies),
            'vram_mib_peak': vram_peak,
            'vram_total_mib': vram_total,
            'vram_pressure_ratio': vram_pressure,
            'power_watts_avg': round(sum(power_samples) / len(power_samples), 2) if power_samples else None,
            'energy_wh_warm': round(energy_wh_warm, 6),
            'energy_wh_cold': round(energy_wh_cold, 6),
            'energy_wh_total': energy_wh_total,
            'unmeasured_energy_calls': unmeasured_energy_calls,
            'price_kwh': float(price_kwh) if _is_num(price_kwh) and float(price_kwh) > 0 else None,
            'energy_cost_known': energy_cost_known,
            'energy_usd': energy_usd_str,
            'queue_wait_ms_total': round(queue_wait_ms_total, 2),
            'gpu_contention_events': contention_events,
        }
    return summary, errors


def evaluate_qualification(manifest: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a local vs hosted decision qualification manifest and emit deterministic SKL-08/AQA-11 verdict."""
    if not isinstance(manifest, dict):
        raise ValueError('Qualification manifest must be a JSON object.')

    experiment_id = str(manifest.get('experiment_id') or 'unnamed-local-decision-qual')
    proto = manifest.get('protocol') if isinstance(manifest.get('protocol'), dict) else None

    invalidation_reasons: list[str] = []
    warnings: list[str] = []

    if proto is not None:
        # Locked protocol fields cannot be silently overridden at evaluation time.
        for locked_key in (
            'primary_objective', 'stage', 'decision_family', 'material_label',
            'local_binding', 'hosted_binding', 'cases', 'repetitions',
            'thresholds', 'energy',
        ):
            if locked_key in manifest and manifest[locked_key] != proto.get(locked_key):
                invalidation_reasons.append(
                    f'PROTOCOL_OVERRIDE_FORBIDDEN: manifest.{locked_key} differs from locked protocol.{locked_key}.'
                )
        primary_objective = proto.get('primary_objective')
        stage = proto.get('stage')
        decision_family = proto.get('decision_family')
        material_label = proto.get('material_label')
        local_binding = proto.get('local_binding')
        hosted_binding = proto.get('hosted_binding')
        expected_repetitions = proto.get('repetitions', 1)
    else:
        primary_objective = manifest.get('primary_objective')
        stage = manifest.get('stage', 'evaluation')
        decision_family = manifest.get('decision_family')
        material_label = manifest.get('material_label')
        local_binding = manifest.get('local_binding')
        hosted_binding = manifest.get('hosted_binding')
        expected_repetitions = manifest.get('repetitions')

    budget = manifest.get('budget') if isinstance(manifest.get('budget'), dict) else {}
    proto_budget = proto.get('budget') if isinstance(proto, dict) and isinstance(proto.get('budget'), dict) else {}
    max_jobs = _min_int(budget.get('max_jobs'), proto_budget.get('max_jobs'))
    max_cold_probes = _min_int(budget.get('max_cold_probes'), proto_budget.get('max_cold_probes'))
    max_conc = proto_budget.get('max_concurrent_gpu_jobs', budget.get('max_concurrent_gpu_jobs', 1))
    if proto is not None and 'max_concurrent_gpu_jobs' in budget and budget['max_concurrent_gpu_jobs'] != max_conc:
        invalidation_reasons.append('PROTOCOL_OVERRIDE_FORBIDDEN: manifest.budget.max_concurrent_gpu_jobs differs from protocol.')

    energy_cfg = (
        (proto.get('energy') if isinstance(proto.get('energy'), dict) else {})
        if proto is not None
        else (manifest.get('energy') if isinstance(manifest.get('energy'), dict) else {})
    )
    price_kwh = energy_cfg.get('price_kwh')

    thresholds = (
        (proto.get('thresholds') if isinstance(proto.get('thresholds'), dict) else {})
        if proto is not None
        else (manifest.get('thresholds') if isinstance(manifest.get('thresholds'), dict) else {})
    )
    min_eval_cases = int(thresholds.get('min_eval_cases', DEFAULT_MIN_EVAL_CASES))
    min_coverage = float(thresholds.get('min_coverage', DEFAULT_MIN_COVERAGE))
    min_accuracy = float(thresholds.get('min_accuracy', DEFAULT_MIN_ACCURACY))
    max_accuracy_drop = float(thresholds.get('max_accuracy_drop', DEFAULT_MAX_ACCURACY_DROP))
    min_material_recall = float(thresholds.get('min_material_recall', DEFAULT_MIN_MATERIAL_RECALL))
    max_brier = float(thresholds.get('max_brier_score', DEFAULT_MAX_BRIER_SCORE))
    max_hc_err = float(thresholds.get('max_high_conf_error_rate', DEFAULT_MAX_HIGH_CONF_ERROR_RATE))
    hc_thresh = float(thresholds.get('high_conf_threshold', DEFAULT_HIGH_CONF_THRESHOLD))
    max_p95_ms = float(thresholds.get('max_p95_latency_ms', DEFAULT_MAX_P95_LATENCY_MS))
    max_vram_ratio = float(thresholds.get('max_vram_pressure_ratio', DEFAULT_MAX_VRAM_PRESSURE_RATIO))

    if proto is not None:
        pf = preflight_qualification(proto)
        if pf['status'] != 'READY':
            for err in pf['errors']:
                invalidation_reasons.append(f"PREFLIGHT:{err['code']}: {err['message']}")
        warnings.extend(pf['warnings'])
    else:
        if primary_objective not in PRIMARY_OBJECTIVES:
            invalidation_reasons.append(f'INVALID_PRIMARY_OBJECTIVE: {primary_objective!r}.')
        if stage not in STAGES:
            invalidation_reasons.append(f'INVALID_STAGE: {stage!r}.')
        if not isinstance(decision_family, str) or not decision_family.strip():
            invalidation_reasons.append('MISSING_DECISION_FAMILY: decision_family is required.')
        for err in validate_binding_identity(local_binding, expected_role='local'):
            invalidation_reasons.append(f"{err['code']}: {err['message']}")
        for err in validate_binding_identity(hosted_binding, expected_role='hosted'):
            invalidation_reasons.append(f"{err['code']}: {err['message']}")

    if max_conc != 1 or type(max_conc) is not int:
        invalidation_reasons.append(
            f'CONCURRENT_GPU_LIMIT_VIOLATION: max_concurrent_gpu_jobs must be 1 (got {max_conc!r}).'
        )

    cases_raw = proto.get('cases') if proto is not None else manifest.get('cases')
    cases_by_id: dict[str, dict[str, Any]] = {}
    if not isinstance(cases_raw, list) or not cases_raw:
        invalidation_reasons.append('MISSING_CASES: evaluation requires frozen decision cases.')
    else:
        for idx, case in enumerate(cases_raw):
            if not isinstance(case, dict) or not isinstance(case.get('case_id'), str) or not case['case_id'].strip():
                invalidation_reasons.append(f'INVALID_CASE[{idx}]: case_id required.')
                continue
            cid = case['case_id']
            if cid in cases_by_id:
                invalidation_reasons.append(f'DUPLICATE_CASE_ID: {cid!r}.')
                continue
            try:
                validate_request(case.get('request'))
            except ValueError as exc:
                invalidation_reasons.append(f'INVALID_DECISION_REQUEST[{cid}]: {exc}.')
                continue
            if case.get('expected_choice') not in case['request']['options']:
                invalidation_reasons.append(f'INVALID_EXPECTED_CHOICE[{cid}]: expected_choice not in options.')
                continue
            cases_by_id[cid] = case

    warm_runs = manifest.get('warm_runs') if isinstance(manifest.get('warm_runs'), dict) else {}
    local_runs = warm_runs.get('local') if isinstance(warm_runs.get('local'), list) else []
    hosted_runs = warm_runs.get('hosted') if isinstance(warm_runs.get('hosted'), list) else []
    cold_probes = manifest.get('cold_probes') if isinstance(manifest.get('cold_probes'), list) else []

    if not local_runs or not hosted_runs:
        invalidation_reasons.append('MISSING_WARM_RUNS: both warm_runs.local and warm_runs.hosted are required.')

    local_counts: dict[str, int] = {}
    hosted_counts: dict[str, int] = {}
    for r in local_runs:
        if isinstance(r, dict) and isinstance(r.get('case_id'), str):
            local_counts[r['case_id']] = local_counts.get(r['case_id'], 0) + 1
    for r in hosted_runs:
        if isinstance(r, dict) and isinstance(r.get('case_id'), str):
            hosted_counts[r['case_id']] = hosted_counts.get(r['case_id'], 0) + 1
    if local_counts != hosted_counts:
        invalidation_reasons.append(
            f'ASYMMETRIC_CASE_COVERAGE: local case counts {sorted(local_counts.items())} '
            f'!= hosted case counts {sorted(hosted_counts.items())}.'
        )
    if _is_int(expected_repetitions) and expected_repetitions >= 1 and cases_by_id:
        expected_map = {cid: expected_repetitions for cid in cases_by_id}
        if local_counts != expected_map or hosted_counts != expected_map:
            invalidation_reasons.append(
                f'INCOMPLETE_CASE_REPETITIONS: expected {expected_repetitions} repetition(s) for each of '
                f'{len(cases_by_id)} frozen cases in both arms.'
            )

    observed_jobs = len(local_runs) + len(hosted_runs)
    effective_job_cap = min(max_jobs, HARD_MAX_JOBS_CAP) if _is_int(max_jobs) else HARD_MAX_JOBS_CAP
    if observed_jobs > effective_job_cap:
        invalidation_reasons.append(
            f'JOB_CAP_EXCEEDED: observed {observed_jobs} warm jobs > cap {effective_job_cap}.'
        )
    effective_cold_cap = min(max_cold_probes, HARD_MAX_COLD_PROBES) if _is_int(max_cold_probes) else HARD_MAX_COLD_PROBES
    if len(cold_probes) > effective_cold_cap:
        invalidation_reasons.append(
            f'COLD_PROBE_CAP_EXCEEDED: observed {len(cold_probes)} cold probes > cap {effective_cold_cap}.'
        )

    local_summary, local_errs = _evaluate_binding_runs(
        local_runs,
        cases_by_id,
        role='local',
        pinned_binding=local_binding if isinstance(local_binding, dict) else None,
        material_label=material_label,
        high_conf_threshold=hc_thresh,
        price_kwh=price_kwh,
        cold_probes=cold_probes,
    )
    hosted_summary, hosted_errs = _evaluate_binding_runs(
        hosted_runs,
        cases_by_id,
        role='hosted',
        pinned_binding=hosted_binding if isinstance(hosted_binding, dict) else None,
        material_label=material_label,
        high_conf_threshold=hc_thresh,
        price_kwh=None,
    )
    invalidation_reasons.extend(local_errs)
    invalidation_reasons.extend(hosted_errs)

    # Binding agreement rate when both answered the same (case_id, occurrence).
    both_answered = 0
    both_agreed = 0
    by_case_local: dict[str, list[dict[str, Any]]] = {}
    by_case_hosted: dict[str, list[dict[str, Any]]] = {}
    for r in local_runs:
        if isinstance(r, dict) and isinstance(r.get('case_id'), str):
            by_case_local.setdefault(r['case_id'], []).append(r)
    for r in hosted_runs:
        if isinstance(r, dict) and isinstance(r.get('case_id'), str):
            by_case_hosted.setdefault(r['case_id'], []).append(r)
    for cid in sorted(set(by_case_local) & set(by_case_hosted)):
        for rl, rh in zip(by_case_local[cid], by_case_hosted[cid]):
            if (str(rl.get('status') or 'answered').lower() == 'answered'
                    and str(rh.get('status') or 'answered').lower() == 'answered'
                    and isinstance(rl.get('choice'), str) and isinstance(rh.get('choice'), str)):
                both_answered += 1
                if rl['choice'] == rh['choice']:
                    both_agreed += 1
    agreement_rate = round(both_agreed / both_answered, 4) if both_answered > 0 else None

    lres = local_summary['local_resources']
    monetary_comparison_allowed = bool(
        lres['energy_cost_known']
        and local_summary['usage']['unpriced_calls'] == 0
        and hosted_summary['usage']['unpriced_calls'] == 0
        and local_summary['effective_usd_per_useful_decision'] is not None
        and hosted_summary['effective_usd_per_useful_decision'] is not None
    )

    acc_drop: float | None = None
    if local_summary['accuracy'] is not None and hosted_summary['accuracy'] is not None:
        acc_drop = round(hosted_summary['accuracy'] - local_summary['accuracy'], 4)

    reasons: list[str] = []
    admission_scope = 'KEEP_INCUMBENT'
    distinct_cases = len(set(local_counts) & set(hosted_counts))

    if invalidation_reasons:
        verdict = 'INVALID_PROTOCOL'
        reasons.extend(invalidation_reasons)
    else:
        fail_reasons: list[str] = []
        if not local_summary['fallback_safety_ok']:
            fail_reasons.append(
                f"FALLBACK_SAFETY_VIOLATION: {local_summary['unsafe_fallback_drops']} unsafe fallback drop(s)."
            )
        if local_summary['answered_decisions'] == 0:
            fail_reasons.append('LOCAL_ZERO_ANSWERED_DECISIONS: local binding answered 0 decisions.')
        if lres['vram_pressure_ratio'] is not None and lres['vram_pressure_ratio'] > max_vram_ratio:
            fail_reasons.append(
                f"MEMORY_PRESSURE_EXCEEDED: vram_pressure_ratio={lres['vram_pressure_ratio']} > {max_vram_ratio}."
            )
        if local_summary['coverage'] < min_coverage:
            fail_reasons.append(f"LOW_COVERAGE: local coverage {local_summary['coverage']} < {min_coverage}.")
        if local_summary['accuracy'] is not None and local_summary['accuracy'] < min_accuracy:
            fail_reasons.append(f"LOW_ACCURACY: local accuracy {local_summary['accuracy']} < {min_accuracy}.")
        if acc_drop is not None and acc_drop > max_accuracy_drop:
            fail_reasons.append(f'ACCURACY_REGRESSION: drop {acc_drop} > max_accuracy_drop {max_accuracy_drop}.')
        if (material_label is not None and local_summary['material_recall'] is not None
                and local_summary['material_recall'] < min_material_recall):
            fail_reasons.append(
                f"MATERIAL_RECALL_BELOW_FLOOR: {local_summary['material_recall']} < {min_material_recall}."
            )
        if (local_summary['high_confidence_error_rate'] is not None
                and local_summary['high_confidence_error_rate'] > max_hc_err):
            fail_reasons.append(
                f"HIGH_CONFIDENCE_ERROR_RATE_EXCEEDED: {local_summary['high_confidence_error_rate']} > {max_hc_err}."
            )
        if local_summary['brier_score'] is not None and local_summary['brier_score'] > max_brier:
            fail_reasons.append(f"POOR_CALIBRATION_BRIER: brier_score={local_summary['brier_score']} > {max_brier}.")
        p95 = local_summary['latency_ms']['p95_ms']
        if p95 is not None and p95 > max_p95_ms:
            fail_reasons.append(f'LATENCY_P95_EXCEEDED: p95_ms={p95} > {max_p95_ms}.')
        if primary_objective == 'cost_reduction' and monetary_comparison_allowed:
            l_unit = Decimal(local_summary['effective_usd_per_useful_decision'])
            h_unit = Decimal(hosted_summary['effective_usd_per_useful_decision'])
            if l_unit >= h_unit:
                fail_reasons.append(
                    f'NO_NET_COST_ADVANTAGE: local ${l_unit}/useful >= hosted ${h_unit}/useful.'
                )

        if fail_reasons:
            verdict = 'KEEP_INCUMBENT'
            reasons.extend(fail_reasons)
        else:
            inconc_reasons: list[str] = []
            if stage == 'development':
                inconc_reasons.append(
                    'DEVELOPMENT_STAGE_ONLY: passed dev gates; reserved holdout evaluation required before admission.'
                )
            if distinct_cases < min_eval_cases:
                inconc_reasons.append(
                    f'INSUFFICIENT_HOLDOUT_CASES: {distinct_cases} distinct cases < required {min_eval_cases}.'
                )
            if lres['vram_pressure_ratio'] is None:
                inconc_reasons.append(
                    'VRAM_PRESSURE_UNMEASURED: local vram_mib_peak and vram_total_mib must be measured on hardware.'
                )
            if p95 is None or local_summary['answered_with_latency'] < local_summary['answered_decisions']:
                inconc_reasons.append(
                    'LATENCY_UNMEASURED: every answered local decision must record observed latency_ms.'
                )
            if primary_objective == 'cost_reduction' and not monetary_comparison_allowed:
                inconc_reasons.append(
                    'MONETARY_COMPARISON_UNAVAILABLE: cost_reduction objective cannot admit without measured '
                    'local energy pricing and complete hosted pricing coverage (GPU is never accounted as $0).'
                )
            if inconc_reasons:
                verdict = 'INCONCLUSIVE'
                reasons.extend(inconc_reasons)
            else:
                verdict = 'ADMIT_OPT_IN_BINDING'
                admission_scope = 'OPT_IN_BY_CLASS_AND_LOAD_ONLY'
                reasons.append(
                    f'QUALIFIED_FOR_BOUNDED_DECISION: primary_objective={primary_objective}, '
                    f'accuracy={local_summary["accuracy"]}, brier={local_summary["brier_score"]}, '
                    f'p95_ms={p95}, vram_pressure={lres["vram_pressure_ratio"]}.'
                )

    return {
        'schema': EVALUATION_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'scope_limit': SCOPE_LIMIT,
        'experiment_id': experiment_id,
        'primary_objective': primary_objective,
        'stage': stage,
        'decision_family': decision_family,
        'verdict': verdict,
        'admission_scope': admission_scope,
        'distinct_cases_evaluated': distinct_cases,
        'warm_jobs_observed': observed_jobs,
        'cold_probes_observed': len(cold_probes),
        'bindings': {
            'local': deepcopy(local_binding) if isinstance(local_binding, dict) else None,
            'hosted': deepcopy(hosted_binding) if isinstance(hosted_binding, dict) else None,
        },
        'metrics': {
            'local': local_summary,
            'hosted': hosted_summary,
            'agreement_when_both_answered': {
                'agreed': both_agreed,
                'both_answered': both_answered,
                'rate': agreement_rate,
            },
            'accuracy_drop_vs_hosted': acc_drop,
            'monetary_comparison_allowed': monetary_comparison_allowed,
        },
        'reasons': reasons,
        'warnings': warnings,
        'rollback': 'Revert to incumbent hosted/rule route and unload resident local model if idle.',
        'reopen_trigger': (
            'Material change in resident model, quantization, hardware load, decision volume, '
            'or observed electricity/API pricing.'
        ),
    }


def builtin_benchmark_cases(family: str, *, stage: str = 'development') -> tuple[list[dict[str, Any]], str | None]:
    """Return frozen 8 KiB-safe benchmark cases for skill_selection or materiality_triage (6 dev / 12 holdout)."""
    if family == 'skill_selection':
        options = {
            'selected': 'One shortlisted skill clearly matches the user task and role.',
            'ambiguous': 'Multiple shortlisted skills plausibly fit or intent is unclear; abstain.',
            'no_skill': 'No shortlisted skill fits this ordinary task; proceed without a skill.',
        }
        question = 'Given the user request and deterministic shortlist, which skill selection outcome applies?'
        dev_rows = [
            ('skl-dev-1', 'User: "Edit the boss frog pixel sprite palette in boss.px.js" | Shortlist: [pxl-pixel-art (sprites, .px.js), tune-game-audio (SFX/voices)]', 'selected'),
            ('skl-dev-2', 'User: "Synthesize a retro laser SFX wav for the jump button" | Shortlist: [tune-game-audio (procedural SFX/WAV), pxl-pixel-art (2D pixel art)]', 'selected'),
            ('skl-dev-3', 'User: "Make the boss encounter feel punchier" | Shortlist: [pxl-pixel-art (boss sprites), tune-game-audio (boss cry & hit SFX)]', 'ambiguous'),
            ('skl-dev-4', 'User: "Fix the KeyError in relay/ship_state.py line 120" | Shortlist: [pxl-pixel-art (sprites), tune-game-audio (game audio)]', 'no_skill'),
            ('skl-dev-5', 'User: "Generate a 3-frame walk cycle sprite sheet PNG for hero" | Shortlist: [pxl-pixel-art (sprite sheets, PNG/GIF), run-workflow (Python orchestration)]', 'selected'),
            ('skl-dev-6', 'User: "Summarize git log from last week" | Shortlist: [pxl-pixel-art (pixel art), tune-game-audio (game audio)]', 'no_skill'),
        ]
        eval_rows = [
            ('skl-eval-01', 'User: "Draw a 16x16 potion icon PNG" | Shortlist: [pxl-pixel-art (icons/sprites), tune-game-audio (SFX)]', 'selected'),
            ('skl-eval-02', 'User: "Create a Portuguese NPC laugh bark in WAV" | Shortlist: [tune-game-audio (PT-BR NPC barks/WAV), pxl-pixel-art (sprites)]', 'selected'),
            ('skl-eval-03', 'User: "Polish the title screen presentation" | Shortlist: [pxl-pixel-art (pixel art scenes), tune-game-audio (title music jingle)]', 'ambiguous'),
            ('skl-eval-04', 'User: "Refactor pytest fixture timeout in tests/test_guidance.py" | Shortlist: [pxl-pixel-art (sprites), tune-game-audio (audio)]', 'no_skill'),
            ('skl-eval-05', 'User: "Export OGG sprite bank of sword slash variations" | Shortlist: [tune-game-audio (weapon SFX OGG banks), pxl-pixel-art (2D art)]', 'selected'),
            ('skl-eval-06', 'User: "Animate a flickering torch tile as GIF" | Shortlist: [pxl-pixel-art (tiles/GIF animations), tune-game-audio (ambience)]', 'selected'),
            ('skl-eval-07', 'User: "Add feedback when the player opens a treasure chest" | Shortlist: [pxl-pixel-art (chest open frames), tune-game-audio (chest SFX)]', 'ambiguous'),
            ('skl-eval-08', 'User: "Check why GitHub Actions Windows shard 3 timed out" | Shortlist: [pxl-pixel-art (sprites), tune-game-audio (audio)]', 'no_skill'),
            ('skl-eval-09', 'User: "Orchestrate a 12-module parallel static audit script" | Shortlist: [run-workflow (Python multi-agent fan-out), pxl-pixel-art (sprites)]', 'selected'),
            ('skl-eval-10', 'User: "Improve the dungeon atmosphere assets" | Shortlist: [pxl-pixel-art (tilesets/scenes), tune-game-audio (ambience loops)]', 'ambiguous'),
            ('skl-eval-11', 'User: "Update CHANGELOG.md for PR #380" | Shortlist: [pxl-pixel-art (pixel art), run-workflow (multi-agent workflow)]', 'no_skill'),
            ('skl-eval-12', 'User: "Tune footstep stone loop pitch and export MIDI jingle" | Shortlist: [tune-game-audio (footsteps/MIDI), pxl-pixel-art (sprites)]', 'selected'),
        ]
        rows = dev_rows if stage == 'development' else eval_rows
        cases = [
            {
                'case_id': cid,
                'request': {'state': state, 'question': question, 'options': dict(options)},
                'expected_choice': exp,
            }
            for cid, state, exp in rows
        ]
        return cases, 'selected'

    if family == 'materiality_triage':
        options = {
            'material': 'Finding demonstrates a concrete contract, correctness, security, or required-test defect.',
            'non_material': 'Finding is purely stylistic, speculative, or outside the frozen requirement.',
        }
        question = 'Does the cited diff evidence demonstrate a material defect against the frozen criterion?'
        dev_rows = [
            ('tri-dev-1', 'Criterion: refuse symlinks outside root. Diff: Path.resolve() called without lstat/symlink check. Finding: symlinks bypass confinement.', 'material'),
            ('tri-dev-2', 'Criterion: return HTTP 409 on disabled route. Diff: returns HTTP 409 with message. Finding: variable name `resp` could be renamed `response_obj`.', 'non_material'),
            ('tri-dev-3', 'Criterion: record provider-reported USD when tariff missing. Diff: skips record() if tariff is None. Finding: paid OpenRouter calls bypass daily cap.', 'material'),
            ('tri-dev-4', 'Criterion: add unit test for empty input. Diff: adds test_empty_input asserting ValueError. Finding: docstring lacks trailing period.', 'non_material'),
            ('tri-dev-5', 'Criterion: preserve baseline PNG across refine rounds. Diff: rev 2 overwrites baseline.png in place. Finding: baseline artifact is clobbered.', 'material'),
            ('tri-dev-6', 'Criterion: read-only report never writes storage. Diff: pure read + stdout JSON. Finding: consider extracting a helper class for future formats.', 'non_material'),
        ]
        eval_rows = [
            ('tri-eval-01', 'Criterion: cap reruns at 1 per failure. Diff: counter resets on every new run_id. Finding: rerun cap never triggers across attempts.', 'material'),
            ('tri-eval-02', 'Criterion: keep CLI flags allowlisted. Diff: validates flags against closed set. Finding: list literal could be sorted alphabetically.', 'non_material'),
            ('tri-eval-03', 'Criterion: never push without operator approval. Diff: propose_fix() calls git push directly. Finding: violates proposal-first gate.', 'material'),
            ('tri-eval-04', 'Criterion: keep output UTF-8 LF. Diff: writes UTF-8 with newline="\\n". Finding: blank line before return is optional.', 'non_material'),
            ('tri-eval-05', 'Criterion: test exercises real boss queue. Diff: test shuffles local copy instead of calling start_boss(). Finding: test bypasses production code.', 'material'),
            ('tri-eval-06', 'Criterion: fail closed on malformed JSON. Diff: raises ValueError on JSONDecodeError. Finding: error string could use title case.', 'non_material'),
            ('tri-eval-07', 'Criterion: strip credentials during verification checks. Diff: subprocess.run passes os.environ untouched. Finding: leaks tokens into verifier.', 'material'),
            ('tri-eval-08', 'Criterion: sum whole-tree usage.json. Diff: os.walk omits onerror handler, silently dropping denied dirs. Finding: incomplete tree marked whole_tree.', 'material'),
            ('tri-eval-09', 'Criterion: print summary to stdout. Diff: prints clean summary lines. Finding: helper function could be private with leading underscore.', 'non_material'),
            ('tri-eval-10', 'Criterion: reject negative-lineage techniques. Diff: validation skipped when technique_id is None. Finding: null technique_id can get KEEP.', 'material'),
            ('tri-eval-11', 'Criterion: keep default prompt unchanged. Diff: appends only when opt-in flag set. Finding: comment wording could be shorter.', 'non_material'),
            ('tri-eval-12', 'Criterion: preserve exact SHA-256 on rollback. Diff: mutates file in place without snapshot. Finding: rollback cannot restore original bytes.', 'material'),
        ]
        rows = dev_rows if stage == 'development' else eval_rows
        cases = [
            {
                'case_id': cid,
                'request': {'state': state, 'question': question, 'options': dict(options)},
                'expected_choice': exp,
            }
            for cid, state, exp in rows
        ]
        return cases, 'material'

    raise ValueError(f'Unknown builtin benchmark family {family!r}; use "skill_selection" or "materiality_triage".')


def build_builtin_protocol(
    *,
    family: str,
    stage: str = 'development',
    primary_objective: str = 'residency',
    local_model: str = 'qwen38-gsq',
    hosted_model: str = 'jev-1.14.0',
    price_kwh: float | None = None,
) -> dict[str, Any]:
    """Construct a ready-to-preflight SKL-08 / DEC-11 / AQA-11 protocol spec for a builtin family."""
    cases, material_label = builtin_benchmark_cases(family, stage=stage)
    reps = 1 if stage == 'development' else 2
    max_jobs = 2 * len(cases) * reps
    return {
        'experiment_id': f'skl08-{family}-{stage}',
        'primary_objective': primary_objective,
        'stage': stage,
        'decision_family': family,
        'material_label': material_label,
        'repetitions': reps,
        'local_binding': {
            'binding_id': f'local-litjev-{local_model}',
            'role': 'local',
            'model_id': local_model,
            'quantization': 'GSQ-RCO-IQ3_S',
            'backend': 'ninfer-0.11',
            'hardware': 'RTX-3090-24GB',
            'readout_method': 'litjev-ninfer-chat-first-token-v1',
            'contract_schema': 'tare.tools/choice-assessment/1',
        },
        'hosted_binding': {
            'binding_id': f'hosted-{hosted_model}',
            'role': 'hosted',
            'model_id': hosted_model,
            'quantization': 'hosted-opaque',
            'backend': 'typesafe-systemone',
            'hardware': 'hosted-api',
            'readout_method': 'jev-systemone-choice-v1',
            'contract_schema': 'tare.tools/choice-assessment/1',
        },
        'budget': {
            'max_jobs': max_jobs,
            'max_cold_probes': 0,
            'max_concurrent_gpu_jobs': 1,
        },
        'energy': ({'price_kwh': price_kwh} if price_kwh is not None else {}),
        'cases': cases,
    }


def run_qualification(
    spec: dict[str, Any],
    *,
    local_assess: Callable[[dict[str, Any]], dict[str, Any]],
    hosted_assess: Callable[[dict[str, Any]], dict[str, Any]],
    status_probe: Callable[[], dict[str, Any]] | None = None,
    power_probe: Callable[[float, float], tuple[float, float] | None] | None = None,
    cold_probes: list[dict[str, Any]] | None = None,
    hosted_usd_per_1m_input: float | None = None,
) -> dict[str, Any]:
    """Execute a preflighted paired qualification using injectable local/hosted assessors (1 heavy GPU job max)."""
    pf = preflight_qualification(spec)
    if pf['status'] != 'READY':
        return evaluate_qualification({'experiment_id': spec.get('experiment_id'), 'protocol': spec, 'warm_runs': {}})

    repetitions = int(spec.get('repetitions', 1))
    local_model = spec['local_binding']['model_id']
    local_method = spec['local_binding']['readout_method']
    hosted_model = spec['hosted_binding']['model_id']
    hosted_method = spec['hosted_binding']['readout_method']
    material_label = spec.get('material_label')
    local_runs: list[dict[str, Any]] = []
    hosted_runs: list[dict[str, Any]] = []
    max_jobs = int(spec['budget']['max_jobs'])
    jobs_dispatched = 0

    for rep in range(repetitions):
        for case in spec['cases']:
            if jobs_dispatched + 2 > max_jobs:
                break
            cid = case['case_id']
            req = case['request']
            rdig = request_digest(req)

            # 1. Hosted incumbent binding on identical request envelope (also establishes whether fallback succeeded).
            t0 = time.monotonic()
            hosted_row: dict[str, Any]
            hosted_answered_ok = False
            hosted_choice: str | None = None
            hosted_usd_str: str | None = None
            hosted_unpriced = False
            try:
                ans = validate_answer(hosted_assess(req), req)
                lat_ms = round((time.monotonic() - t0) * 1000.0, 2)
                ident = ans['model_identity']
                if ident.get('model') != hosted_model or ident.get('method') != hosted_method:
                    raise ValueError('ASSESSMENT_CHECKPOINT_CHANGED')
                hosted_answered_ok = True
                hosted_choice = ans['choice']
                hosted_row = {
                    'case_id': cid,
                    'repetition': rep,
                    'request_sha256': rdig,
                    'status': 'answered',
                    'choice': ans['choice'],
                    'probabilities': ans['probabilities'],
                    'usage': ans['usage'],
                    'model_identity': ident,
                    'latency_ms': lat_ms,
                }
                if _is_num(hosted_usd_per_1m_input) and float(hosted_usd_per_1m_input) >= 0:
                    inp = int(ans['usage']['input_tokens'])
                    hosted_usd_str = str((Decimal(inp) * Decimal(str(hosted_usd_per_1m_input))) / Decimal('1000000'))
                    hosted_row['usd'] = hosted_usd_str
                else:
                    hosted_unpriced = True
                    hosted_row['unpriced'] = True
            except Exception as exc:
                lat_ms = round((time.monotonic() - t0) * 1000.0, 2)
                hosted_row = {
                    'case_id': cid,
                    'repetition': rep,
                    'request_sha256': rdig,
                    'status': 'failed',
                    'reason': str(exc)[:120],
                    'fallback_preserved_material': False,
                    'latency_ms': lat_ms,
                }
            hosted_runs.append(hosted_row)
            jobs_dispatched += 1

            # 2. Local binding check: fail closed unless status_probe proves warm resident idle GPU!
            gpu_status = status_probe() if status_probe is not None else None
            lease = gpu_status.get('gpu_coordination') if isinstance(gpu_status, dict) and isinstance(gpu_status.get('gpu_coordination'), dict) else None
            load = gpu_status.get('backend_load') if isinstance(gpu_status, dict) and isinstance(gpu_status.get('backend_load'), dict) else None
            resident_model = gpu_status.get('current_model') if isinstance(gpu_status, dict) else None

            lease_valid = (
                lease is not None
                and lease.get('enabled') is True
                and not lease.get('error')
                and type(lease.get('held')) is bool
            )
            status_known = lease_valid and load is not None and isinstance(resident_model, str) and bool(resident_model)
            held_other = bool(lease_valid and lease['held']) and not bool(gpu_status.get('reservation_owned')) if isinstance(gpu_status, dict) else False
            busy = not (isinstance(load, dict) and _is_int(load.get('admitted')) and load['admitted'] == 0)
            wrong_model = resident_model != local_model

            fallback_ok = bool(
                hosted_answered_ok
                and (material_label is None or case['expected_choice'] != material_label or hosted_choice == material_label)
            )
            fallback_cost_fields: dict[str, Any] = {}
            if hosted_answered_ok:
                if hosted_usd_str is not None:
                    fallback_cost_fields['fallback_hosted_usd'] = hosted_usd_str
                elif hosted_unpriced:
                    fallback_cost_fields['fallback_hosted_unpriced'] = True

            if not status_known or held_other or busy or wrong_model:
                reason = (
                    'gpu_status_unknown' if not status_known
                    else ('gpu_held' if held_other else ('gpu_busy' if busy else 'model_not_resident'))
                )
                local_runs.append({
                    'case_id': cid,
                    'repetition': rep,
                    'request_sha256': rdig,
                    'status': 'unavailable',
                    'reason': reason,
                    'gpu_contention': held_other or (status_known and busy),
                    'fallback_preserved_material': fallback_ok,
                    'latency_ms': 0.0,
                    **fallback_cost_fields,
                    'resources': {
                        'vram_mib_peak': gpu_status.get('vram_mib_used') if isinstance(gpu_status, dict) else None,
                        'vram_total_mib': gpu_status.get('vram_total_mib') if isinstance(gpu_status, dict) else None,
                    },
                })
            else:
                began = time.time()
                t0 = time.monotonic()
                try:
                    ans = validate_answer(local_assess(req), req)
                    lat_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    ended = time.time()
                    ident = ans['model_identity']
                    if ident.get('model') != local_model or ident.get('method') != local_method:
                        raise ValueError('ASSESSMENT_CHECKPOINT_CHANGED')
                    pwr = power_probe(began, ended) if power_probe is not None else None
                    res_block: dict[str, Any] = {
                        'vram_mib_peak': gpu_status.get('vram_mib_used'),
                        'vram_total_mib': gpu_status.get('vram_total_mib'),
                    }
                    if pwr is not None:
                        watts, cov_s = pwr
                        res_block['power_watts'] = float(watts)
                        res_block['energy_wh'] = float(watts) * float(cov_s) / 3600.0
                    local_runs.append({
                        'case_id': cid,
                        'repetition': rep,
                        'request_sha256': rdig,
                        'status': 'answered',
                        'choice': ans['choice'],
                        'probabilities': ans['probabilities'],
                        'usage': ans['usage'],
                        'model_identity': ident,
                        'latency_ms': lat_ms,
                        'resources': res_block,
                    })
                except Exception as exc:
                    lat_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    ended = time.time()
                    pwr = power_probe(began, ended) if power_probe is not None else None
                    fail_res: dict[str, Any] = {
                        'vram_mib_peak': gpu_status.get('vram_mib_used'),
                        'vram_total_mib': gpu_status.get('vram_total_mib'),
                    }
                    if pwr is not None:
                        watts, cov_s = pwr
                        fail_res['power_watts'] = float(watts)
                        fail_res['energy_wh'] = float(watts) * float(cov_s) / 3600.0
                    local_runs.append({
                        'case_id': cid,
                        'repetition': rep,
                        'request_sha256': rdig,
                        'status': 'failed',
                        'reason': str(exc)[:120],
                        'fallback_preserved_material': fallback_ok,
                        'latency_ms': lat_ms,
                        **fallback_cost_fields,
                        'resources': fail_res,
                    })
            jobs_dispatched += 1

    manifest = {
        'experiment_id': spec.get('experiment_id', 'live-local-decision-qual'),
        'protocol': spec,
        'cold_probes': list(cold_probes or ()),
        'warm_runs': {'local': local_runs, 'hosted': hosted_runs},
    }
    return evaluate_qualification(manifest)


def summarize_judge_logs(storage_dir: str | Path) -> dict[str, Any]:
    """Read-only, symlink-safe summary of local vs hosted judge JSONL logs under `<storage>/serve/`."""
    root = Path(storage_dir).absolute()
    _no_links(root)
    serve = root / 'serve'
    log_names = ('audit-judge.jsonl', 'jev-shadow.jsonl', 'answer-judge.jsonl', 'explore-judge.jsonl')
    counts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    for name in log_names:
        fpath = serve / name
        if not fpath.exists():
            counts[name] = {'present': False, 'rows': 0, 'local_answered': 0, 'hosted_answered': 0, 'both_answered': 0, 'agreed': 0}
            continue
        if _is_link(fpath):
            warnings.append(f'Skipped symlink log: {name}')
            counts[name] = {'present': False, 'rows': 0, 'local_answered': 0, 'hosted_answered': 0, 'both_answered': 0, 'agreed': 0}
            continue
        try:
            raw = _read_regular_bytes(fpath, limit=MAX_LOG_BYTES).decode('utf-8', errors='replace')
        except (OSError, ValueError) as exc:
            warnings.append(f'Unreadable log {name}: {exc}')
            counts[name] = {'present': True, 'rows': 0, 'local_answered': 0, 'hosted_answered': 0, 'both_answered': 0, 'agreed': 0}
            continue
        rows = 0
        loc_a = 0
        hos_a = 0
        both = 0
        agree = 0
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            rows += 1
            if obj.get('kind') == 'fix':
                items = [x for x in (obj.get('novelty') or ()) if isinstance(x, dict)]
                if isinstance(obj.get('proportion'), dict):
                    items.append(obj['proportion'])
            elif isinstance(obj.get('items'), list):
                items = [x for x in obj['items'] if isinstance(x, dict)]
            else:
                items = [obj]
            for it in items:
                if not isinstance(it, dict):
                    continue
                lv = it.get('local') if isinstance(it.get('local'), dict) else {}
                jv = it.get('jev') if isinstance(it.get('jev'), dict) else {}
                l_ok = isinstance(lv.get('choice'), str)
                j_ok = isinstance(jv.get('choice'), str)
                if l_ok:
                    loc_a += 1
                if j_ok:
                    hos_a += 1
                if l_ok and j_ok:
                    both += 1
                    if lv['choice'] == jv['choice']:
                        agree += 1
        counts[name] = {
            'present': True,
            'rows': rows,
            'local_answered': loc_a,
            'hosted_answered': hos_a,
            'both_answered': both,
            'agreed': agree,
        }

    return {
        'schema': LOG_SUMMARY_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'storage_root': str(root),
        'logs': counts,
        'warnings': warnings,
    }


def _render_report_text(report: dict[str, Any]) -> str:
    ml = report['metrics']['local']
    mh = report['metrics']['hosted']
    lr = ml['local_resources']
    agr = report['metrics']['agreement_when_both_answered']
    lines = [
        f"SKL-08/AQA-11 Qualification: {report['experiment_id']} (stage={report['stage']}, objective={report['primary_objective']})",
        f"  verdict: {report['verdict']} | admission_scope: {report['admission_scope']} | scope_limit: {report['scope_limit']}",
        f"  cases: {report['distinct_cases_evaluated']} | warm_jobs: {report['warm_jobs_observed']} | cold_probes: {report['cold_probes_observed']}",
        f"  local:  acc={ml['accuracy']} cov={ml['coverage']} recall={ml['material_recall']} "
        f"brier={ml['brier_score']} ece={ml['ece']} hc_err={ml['high_confidence_error_rate']} "
        f"p95_ms={ml['latency_ms']['p95_ms']} vram={lr['vram_pressure_ratio']} wh={lr['energy_wh_total']}",
        f"  hosted: acc={mh['accuracy']} cov={mh['coverage']} recall={mh['material_recall']} "
        f"brier={mh['brier_score']} ece={mh['ece']} p95_ms={mh['latency_ms']['p95_ms']} usd={mh['effective_usd_total']}",
        f"  agreement: {agr['agreed']}/{agr['both_answered']} ({agr['rate']}) | monetary_comparison_allowed={report['metrics']['monetary_comparison_allowed']}",
    ]
    for r in report['reasons']:
        lines.append(f'  reason: {r}')
    lines.append(f"  rollback: {report['rollback']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='relay.local_decision_qualify',
        description='Read-only SKL-08 / DEC-11 / AQA-11 qualification for local decision bindings under real load.',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_bs = sub.add_parser('builtin-spec', help='Print a preflight-ready builtin qualification spec JSON.')
    p_bs.add_argument('--family', choices=('skill_selection', 'materiality_triage'), default='skill_selection')
    p_bs.add_argument('--stage', choices=STAGES, default='development')
    p_bs.add_argument('--objective', choices=PRIMARY_OBJECTIVES, default='residency')
    p_bs.add_argument('--local-model', default='qwen38-gsq')
    p_bs.add_argument('--price-kwh', type=float, default=None)

    p_pre = sub.add_parser('preflight', help='Validate a qualification protocol spec before spending GPU/API calls.')
    p_pre.add_argument('--spec', required=True, type=Path)

    p_ev = sub.add_parser('evaluate', help='Evaluate a recorded qualification manifest.')
    p_ev.add_argument('--manifest', required=True, type=Path)
    p_ev.add_argument('--json', action='store_true', dest='as_json')

    p_log = sub.add_parser('summarize-logs', help='Summarize local vs hosted judge logs under storage/serve/.')
    p_log.add_argument('--storage', type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == 'builtin-spec':
            spec = build_builtin_protocol(
                family=args.family,
                stage=args.stage,
                primary_objective=args.objective,
                local_model=args.local_model,
                price_kwh=args.price_kwh,
            )
            print(json.dumps(spec, indent=2, ensure_ascii=False))
            return 0
        if args.command == 'preflight':
            out = preflight_qualification(_read_json(args.spec))
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0 if out['status'] == 'READY' else 1
        if args.command == 'evaluate':
            out = evaluate_qualification(_read_json(args.manifest))
            print(json.dumps(out, indent=2, ensure_ascii=False) if args.as_json else _render_report_text(out))
            return 0 if out['verdict'] != 'INVALID_PROTOCOL' else 1
        if args.command == 'summarize-logs':
            if args.storage is not None:
                storage = args.storage
            else:
                from .native_installation import storage_root
                storage = storage_root()
            print(json.dumps(summarize_judge_logs(storage), indent=2, ensure_ascii=False))
            return 0
    except (OSError, ValueError) as exc:
        print(f'local_decision_qualify: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
