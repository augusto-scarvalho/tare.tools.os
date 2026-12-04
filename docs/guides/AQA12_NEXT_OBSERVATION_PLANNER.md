# Dynamic Next-Observation & Retrieval Stop-vs-Continue Planner (`AQA-12` / `DEC-09` / `MEM-08`)

Locked single subhypothesis (`SUBHYPOTHESIS_C_NEXT_OBSERVATION_AND_RETRIEVAL_STOP`): choose **one** bounded read-only step — either `stop_sufficient` or the next discriminating observation/retrieval probe — within existing capabilities and budget (`relay/next_observation_planner.py`, `tare next-obs`).

## 1. Boundaries and invariants

- **No new generic planner engine:** strictly one bounded continue-vs-stop / next-observation selector over the existing candidate offer.
- **Zero authority amplification:** every decision and evaluation report records `authority_granted=False`, `effects_authorized=False`, `widens_permit=False`, `skip_verifier_allowed=False`, and `auto_complete_work=False`.
- **Branch recorded before action:** every decision emits a trace (`branch_recorded_before_action=True`, idempotent read-only effects) before executing any probe, without persisting raw prompt prose.
- **No answer keys & causal prefixes only:** the decision model receives only prefix observations available at the decision point (`instruction`, `prefix_read`, uncovered cited paths, prefix refusals, remaining budget) — never downstream outcomes or later reads.
- **Hard-case protection (`MEM-08`):** promotion strictly requires `false_stop_rate <= 0.05` and no regression vs deterministic Arm B — saving expansion cost by abandoning hard cases is rejected (`MEM08_HARD_CASE_CONSTRAINT_VIOLATED`).
- **Default `shadow` & instant rollback:** defaults to `mode="shadow"` (0 model calls); disable immediately with `TARE_NEXT_OBS_PLANNER=off` or `tare next-obs policy --mode off`.

## 2. Three-arm comparison & CLI

- **Arm A (`A_static_always_expand`):** fixed probing priority (always expands retrieval whenever a probe exists; 0% false stops, 0 expansions avoided on `no_replan_needed` controls).
- **Arm B (`B_deterministic_clear`):** deterministic clear-case rules at **0 decision calls** (stops cleanly when all cited targets are fully observed without refusals/pagination; probes deterministically on open recovery signals or uncovered cited paths; defaults conservatively to continuing on ambiguous cases).
- **Arm C (`C_residual_next_obs`):** Arm B on clear cases + bounded `jev-1.14.0` / `local_judge` with explicit `abstain_insufficient_context` and `(min_confidence=0.60, min_margin=0.15)` floors ONLY on `RESIDUAL_AMBIGUOUS`.

```powershell
# Inspect or configure policy (stored in <storage>/next-obs-planner.json)
tare next-obs policy
tare next-obs policy --mode residual --min-confidence 0.60 --min-margin 0.15
tare next-obs policy --mode off          # instant rollback
tare next-obs policy --reset

# Zero-token dry-run of one observation decision
tare next-obs decide --text "Fix typo in docs/README.md" --read-path docs/README.md
tare next-obs decide --text "Investigate failing tests in relay/config.py" --read-path relay/config.py --has-more-pages

# A vs B vs C evaluation over real custody trajectories (6 dev + reserved holdout)
tare next-obs eval --custody-root "%LOCALAPPDATA%\tare.tools\tui-development"
tare next-obs eval --custody-root "%LOCALAPPDATA%\tare.tools\tui-development" --live-jev --out aqa12_eval.json
```

## 3. Verdicts & rollback

- **`ADOPT_OPT_IN_C`** only when Arm C passes the MEM-08 `false_stop_rate` gate, has 0 live assessment failures and `>= 5` evaluated holdout residual calls, and strictly beats deterministic Arm B on `accepted_valid_rate` / `expansions_avoided_rate` and `probe_value`.
- **`KEEP_DETERMINISTIC_B`** when deterministic Arm B matches/beats Arm A at 0 calls and Arm C does not justify model overhead or violates hard-case protection.
- **`KEEP_STATIC_A`** when static always-expand outperforms both B and C.
- **`INCONCLUSIVE` / `INVALID_PROTOCOL`** when live evaluation was not executed, `no_replan_needed` controls are missing on holdout, live calls failed, or spend cap truncated the run. Whole-tree custody usage is reported with honest complete/partial/unpriced USD flags (`MONETARY_TASK_COST_INCOMPLETE`).
