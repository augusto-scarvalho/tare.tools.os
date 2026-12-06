# DEC-13 Offline Routing Evaluation & LAB-JUDGE-001 Blind Human Judge Calibration

## 1. DEC-13 Doubly-Robust Offline Routing Evaluator (`relay/routing_offline_eval.py`)

Strictly read-only and non-authoritative (`STEERS_ROUTING = False`, `authority_granted = False`, `auto_adopted = False`):

- **Estimators:** IPS, SNIPS (self-normalized IPS), Direct Method (DM), and Doubly Robust (DR) with asymptotic 95% confidence intervals, weight clipping diagnostics (`clipped_fraction`, `max_raw_weight`), Kish effective sample size (`ESS`), and OOD stratum shift (`tv_distance`, `unseen_mass`).
- **Hard RETIRE vetoes (fail-closed):**
  - `RETIRE_VETO_POST_INFERENCE_PERMISSION_FILTER`: refuses any candidate policy that filters or mutates permissions post-inference.
  - `RETIRE_VETO_INELIGIBLE_ARM_MASS`: refuses any candidate placing positive probability on an arm outside `eligible_arms`.
  - `RETIRE_VETO_CROSS_UNIVERSE`: refuses comparing probabilities across incompatible action universes.
- **Single-arm logging protection:** refuses deterministic single-arm logs (`propensity >= 0.9999` on ≥95% of episodes with ≤1 arm) as counterfactual evidence (`INCONCLUSIVE_SINGLE_ARM_LOGGING`).
- **Live custody audit CLI:**

```bash
python -m relay.routing_offline_eval audit-custody --format md
```

## 2. LAB-JUDGE-001 Blind Human Judge Calibration (`relay/judge_calibration.py`)

Prepares anonymized, seed-randomized 50–100 pair blind calibration packs (`tare.tools/human-judge-calibration-pack/1`) with a separate reveal key (`tare.tools/human-judge-calibration-reveal/1`), generates a zero-network single-file HTML/JS blind A/B preference labeler (`1/2/3/4` shortcuts + localStorage resume + JSON export), and scores local or hosted judges against human labels (`Cohen's kappa`, `position_bias_a_minus_b`, `swap_flip_inconsistency`, `verbosity_bias_delta`):

```bash
python -m relay.judge_calibration mine --target-pairs 60 --out-dir ./calibration_pack
python -m relay.judge_calibration evaluate --pack blind_pack.json --labels human_labels.json --judge judge_preds.json
```
