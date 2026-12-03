# SKL-08 / DEC-11 / AQA-11: Local Decision-Binding Qualification

`relay/local_decision_qualify.py` implements the read-only qualification harness for local
resident decision bindings (such as LitJEV on `qwen38-gsq` via NInfer on an RTX 3090) compared
against a hosted incumbent (such as `jev-1.14.0`) or deterministic rule baseline on one bounded
choice decision family (for example, skill-selection disambiguation or audit materiality triage).

Every emitted report carries `authority_granted=False`, `evidence_only=True`,
`storage_written=False`, and `scope_limit="BOUNDED_SINGLE_DECISION_ONLY_NOT_AGENT_LOOP"`.

## Locked Protocol & Binding Identity

Before spending any GPU or API calls, `preflight_qualification()` validates:

1. **Pre-declared primary objective:** `residency`, `offline_availability`, or `cost_reduction`
   (locked before execution; cannot be changed after observing results).
2. **Pinned binding identities:** both `local_binding` and `hosted_binding` must pin
   `binding_id`, `role`, `model_id`, `quantization`, `backend`, `hardware`, `readout_method`,
   and `contract_schema`.
3. **Hard caps & single-GPU discipline:** `max_jobs <= 72` (base budget `60`, warning above `60`),
   `max_cold_probes <= 4`, and `max_concurrent_gpu_jobs == 1`.
4. **Envelope parity:** every case passes `compute_plane.choice_assessment.validate_request`
   (8 KiB ceiling, 2–6 options) with a valid `expected_choice`, and both bindings evaluate
   identical case sets and `request_sha256` digests.

## Cold-Start vs Warm Separation & Honest Resource Accounting

- **Cold-start load probes** (`cold_probes`, up to 4 technical load probes) measure model load
  time, VRAM delta, and load energy separately without entering warm quality metrics. Mixing
  `cold_start=True` into `warm_runs` fails closed as `INVALID_PROTOCOL`.
- **No GPU = `$0` illusion:** local runs account for warm GPU seconds, peak VRAM pressure
  (`vram_mib_peak / vram_total_mib`), average watts, warm + cold watt-hours, queue wait, and GPU
  contention fallbacks. Dollar comparisons (`monetary_comparison_allowed`) require both measured
  energy (`energy_wh` + positive `price_kwh`) and complete hosted pricing (`unpriced_calls == 0`).
- **Safe contention fallback:** `run_qualification()` checks `gpu_coordination.held`,
  `backend_load.admitted`, and resident `current_model` before dispatching each local call,
  falling back cleanly without colliding with active GPU leases or dropping material findings.

## Joint Metrics & Deterministic Verdicts

Each binding is scored jointly on `accuracy`, `coverage`, `abstention_rate`, `material_recall`,
`high_confidence_error_rate`, multiclass `brier_score`, 10-bin Expected Calibration Error (`ece`),
`fallback_safety_ok`, and latency (`mean_ms`, `p50_ms`, `p95_ms`, `max_ms`).

`evaluate_qualification()` reduces observed results to one of four verdicts:

- `INVALID_PROTOCOL` — preflight, envelope, cap, concurrency, or cold/warm-mixing violation
  (all observed cost and GPU time are preserved).
- `KEEP_INCUMBENT` — unsafe fallback drop, zero local answers, excessive VRAM pressure,
  accuracy/material-recall/calibration/high-confidence-error/p95-latency/coverage regression,
  or no net USD advantage under `primary_objective="cost_reduction"`.
- `INCONCLUSIVE` — passed non-regression gates on a development or under-sized cohort
  (`< min_eval_cases`), unmeasured VRAM pressure, or unavailable monetary comparison under
  `cost_reduction`.
- `ADMIT_OPT_IN_BINDING` (`OPT_IN_BY_CLASS_AND_LOAD_ONLY`) — reserved holdout evaluation passes
  every safety, quality, calibration, latency, resource, and objective gate. Qualifying a single
  decision binding never extends to the full agent loop.

## Read-Only CLI

```bash
python -m relay.local_decision_qualify builtin-spec --family skill_selection --stage development --objective residency
python -m relay.local_decision_qualify preflight --spec <PROTOCOL_JSON>
python -m relay.local_decision_qualify evaluate --manifest <MANIFEST_JSON>
python -m relay.local_decision_qualify summarize-logs --storage <STATE_DIR>
```

## Limits

- Built-in CLI subcommands perform zero GPU loads and zero API calls; live hardware runs require
  an explicit reservation (`tare gpu run` / `gpu-lease/2`) and operator-supplied assessors.
- Format-valid next-token logprob readouts (`litjev-ninfer-chat-first-token-v1`) are not assumed
  calibrated; `brier_score`, `ece`, and `high_confidence_error_rate` govern admission.
