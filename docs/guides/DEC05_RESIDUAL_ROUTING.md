# Residual Delegation Routing (`DEC-05`)

Deterministic rules handle unambiguous delegation cases at **zero decision-model calls**, while a bounded decision model (`local_judge` opportunistically when already loaded & idle, or hosted `jev-1.14.0` with exact checkpoint verification) is consulted **only on the ambiguous residual** — with explicit `abstain_insufficient_context` and calibrated confidence/margin floors that fall back to the deterministic baseline.

## 1. Boundaries and invariants

- **Advice only (`authority_granted=False`, `effects_authorized=False`):** routing advice never grants tool, repository, or approval authority and never weakens auditor independence.
- **Hard overrides always win:** explicit user pins (`--implementer` / role pins), explicit coordinator route choices, `critical` units (`best_first`), retry escalations, skill `min_model_class` floors, and live availability/refusal gates are never overridden.
- **No mid-loop switching:** the choice is evaluated once per initial turn or delegated unit and frozen for its execution.
- **No prompt text leakage:** persisted routing receipts store only safe numeric/boolean signal summaries and class/tier identifiers — never raw request prose, credentials, or endpoints.
- **Instant rollback:** set `TARE_RESIDUAL_ROUTING=off` or run `tare residual-routing policy --mode off --initial-mode off` to revert new dispatches immediately without affecting running or saved sessions.

## 2. Default modes and CLI

| Surface | Default mode | Behavior |
|---|---|---|
| `turn_engine.initial_choice` (`tare auto`) | `residual` | Clear high-risk/broad or tiny trivial tasks on classified tiers resolve deterministically at **0 JEV calls**; borderline requests call JEV with `abstain_insufficient_context` + `(min_confidence=0.60, min_margin=0.15)` floors. Opaque custom tier lists preserve exact policy semantics. |
| `work_units.routes` (implementer unit delegation) | `shadow` | Deterministic clear-case vs residual classification is recorded in `receipt['residual_routing']` at **0 model calls** without changing selection order. Opt into active residual advice via `--mode residual`. |

```powershell
# Inspect or configure policy (stored in <storage>/residual-routing.json)
tare residual-routing policy
tare residual-routing policy --mode residual --initial-mode residual --min-confidence 0.60 --min-margin 0.15
tare residual-routing policy --mode off --initial-mode off     # instant rollback
tare residual-routing policy --reset

# Zero-token dry-run classification of one task
tare residual-routing decide --text "Fix typo in README.md" --target-files 1
tare residual-routing decide --text "Refactor auth token rotation across 6 files" --needs cheap --target-files 6

# DEC-05 A vs B vs C qualification over real custody sessions
tare residual-routing eval --custody-root "%LOCALAPPDATA%\tare.tools\tui-development"
tare residual-routing eval --custody-root "%LOCALAPPDATA%\tare.tools\tui-development" --live-jev --out dec05_eval.json
```

## 3. DEC-05 promotion rule (`C` must beat `B`)

`tare residual-routing eval` splits custody sessions deterministically into temporal `dev` (60%) and `holdout` (40%) sets and evaluates three arms:

- **Arm A (Incumbent):** baseline unconditional decision call on multi-tier dispatches.
- **Arm B (Deterministic):** clear-case deterministic rules at **0 decision calls**.
- **Arm C (B + Choice on residual only):** identical to Arm B on clear cases, invoking the bounded decision model with `abstain_insufficient_context` + confidence/margin floors only on `RESIDUAL_AMBIGUOUS`.

Promotion follows the strict DEC-05 rule:

- **`ADOPT_C`** only when paired observed holdout outcomes prove Arm C strictly improves grounded accuracy over **Arm B** (beating only Arm A does not justify a decision model) without exceeding the clean-cheap over-escalation ceiling (penalizing both `middling` and `frontier` over-escalation).
- **`ADOPT_B`** when Arm B matches or beats Arm A on observed holdout outcomes and Arm C does not justify model overhead over Arm B.
- **`KEEP_A`** when incumbent Arm A outperforms both B and C on observed holdout outcomes.
- **`INCONCLUSIVE`** when holdout residual evaluated calls `< 5`, live assessments fail/time out, a spend cap truncates the run, live evaluation was not executed, or single-arm custody lacks counterfactual outcomes (`COUNTERFACTUAL_OUTCOMES_UNOBSERVED`). Partial/unpriced task costs (`MONETARY_TASK_COST_INCOMPLETE`) and unpriced decision calls (`DECISION_COST_INCOMPLETE`) are flagged explicitly and never reported as complete or `$0`.

Offline learned routing/abstention policies (`DEC-13`) remain explicitly deferred in `Observar` until sufficient real delivery volume accumulates.
