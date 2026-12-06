# Offline Bounded Procedural Skill Repair (`SKL-09 / DEC-14 / AQA-14`)

`relay/skill_repair.py` provides a strictly bounded, offline procedural repair and optimization harness (`SkillOpt` / `Gear` style) for `tare.tools/skill-procedure-spec/1` procedures with recurring real failures.

## Non-Negotiable Invariants

1. **One axis at a time (`ALLOWED_AXES = {'prompt', 'recipe', 'parameter'}`):**
   - `prompt`: may mutate **only** `steps.plan.instructions`.
   - `recipe`: may **only** reorder or prune pre-approved baseline `steps.observe.optional_args` / `steps.observe.followup_commands` entries (never introduce new commands or alter argv tokens), or toggle `steps.plan.supports_crops`.
   - `parameter`: may mutate **only** `budgets.default_max_revisions` (never above immutable `budgets.hard_max_revisions`), `budgets.cmd_timeout_s`, `steps.plan.max_payload_bytes`, and `steps.plan.max_payload_items`.
2. **Hard fail-closed veto on permissions, verifiers, judges, and gates:**
   - Any attempt to mutate `mode`, `runner`, `target`, `parameters`, `contract_probe`, `steps.apply`, `steps.dry_run`, `steps.execute`, `steps.verify`, `steps.review` (the reviewer/judge prompt), `steps.plan.allowed_flags`, `steps.plan.supports_allow`, `budgets.hard_max_revisions`, `allow_write`, `permissions`, `capabilities`, `allowed_effects`, `gates`, `judge`, `verifier`, or `oracle` is rejected immediately (`SKILL_REPAIR_FORBIDDEN_MUTATION`).
   - Multi-axis edits (e.g., changing both `prompt` and `parameter`) are rejected fail-closed (`SKILL_REPAIR_MULTI_AXIS_FORBIDDEN`).
   - Every candidate must pass `skill_procedure.validate_procedure_spec()` and `skill_procedure.compile_procedure()`.
3. **Hard search ceilings:**
   - Maximum `2` rounds x `4` candidates per round (`<= 8` targeted candidates total).
   - Paired seeded simple random/untargeted search competitor over the exact same single axis and candidate budget (`<= 8`).
4. **Blind holdout split (zero leakage):**
   - `validate_case_splits()` enforces disjoint `case_id`s and disjoint case content fingerprints between `dev_cases` and `holdout_cases` (`>= 2` holdout cases required).
   - Targeted and random proposers receive only `dev` evaluation summaries and never observe `holdout_cases`.
5. **Full break-even cost accounting:**
   - Every candidate evaluation — including **all discarded proposals**, baseline dev evaluation, random search baseline, and holdout verification — is summed into `total_campaign_cost_usd` and `total_campaign_tokens` before computing `break_even_runs_full_campaign` against `expected_production_runs`.
6. **External Evolution Control — zero auto-adopt:**
   - Output (`tare.tools/skill-repair-candidate/1`) always carries `auto_adopted = False`, `authority_granted = False`, `effects_authorized = False`, SHA-256 pinned diffs (`pinned_diff`), and a verifiable inverse rollback bundle (`tare.tools/skill-repair-rollback/1`).
   - A candidate is marked `PROPOSE_CANDIDATE` (`PENDING_EXTERNAL_APPROVAL`) **only** when the targeted winner strictly beats **both** the fixed baseline **and** simple random search on blind holdout **and** amortizes full campaign cost within `expected_production_runs`.
7. **Historical PER reference hygiene:**
   - `PER-R0` and `PER-Q0` are preserved strictly in `unresolved_historical_references` without fabricating a new canonical PER identity.

## CLI Usage

```bash
# Run offline reproducible demo campaign (prompt | parameter | recipe)
python -m relay.skill_repair demo --axis prompt
python -m relay.skill_repair demo --axis parameter --json

# Fail-closed single-axis & anti-gate-mutation diff audit between two spec files
python -m relay.skill_repair audit-diff --baseline base.json --candidate cand.json --axis prompt
```

## Activation Trigger

Keep `SKL-09` offline and opt-in: activate a paid repair campaign only when a recurring procedural skill accumulates concrete failure volume that can plausibly amortize the full bounded search cost (`<= 8` targeted + `<= 8` random + holdout evals).
