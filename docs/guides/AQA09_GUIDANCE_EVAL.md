# AQA-09: External-Oracle Guidance & Skill Evaluation (Chisle ADAPT)

`relay/guidance_eval.py` implements the read-only evaluation harness and opt-in single-technique
catalog for **AQA-09** (*Guidance and skills under external oracles, one technique at a time*).
It composes existing custody receipts with `relay/contract_oracles.py` (AQA-06) and
`relay/trajectory_scanner.py` (AQA-08) using symlink-safe, size-bounded readers without adding a
parallel telemetry store or changing any default prompt capsule.

Every report carries `authority_granted=False`, `evidence_only=True`, and `storage_written=False`.

## Preserved Negative Lineage

AQA-09 starts from explicit negative precedents so refuted mechanisms are not silently re-run:

| ID | Mechanism class | Status | Recorded basis |
| --- | --- | --- | --- |
| `flow20-minimal-diff-v1` | `minimal_diff_pressure` | `RETIRED` | [FLOW20_AB8_2026-10-18.json](FLOW20_AB8_2026-10-18.json): baseline `8/8` (`48` calls, `420,937` tokens) vs guidance `7/8` (`50` calls, `442,874` tokens, `+4.2%` calls, `+5.2%` tokens, 1 budget exhaustion after green checks). |
| `chisle-universal-telegraphic` | `universal_telegraphic_style` | `REJECTED` | Universal terse/telegraphic output rules drop calibrated caveats and conflate per-message output tokens with whole-tree accepted-delivery cost. |
| `chisle-auto-smallest-diff` | `auto_smallest_diff` | `REJECTED` | Shortest-diff or one-liner preference is not a correctness oracle and duplicates FLOW-20 minimal-diff pressure. |
| `prompt-gate-or-permission-relaxation` | `prompt_gate_relaxation` | `FORBIDDEN` | Prompt text may never skip ratified verifiers, relax audit gates, mutate tool schemas, or expand permissions. |

## Opt-In Candidate Technique (Off by Default)

The catalog registers one opt-in candidate technique at a time (`default_enabled=False`):

- **`acceptance-stop-rule-v1`** (`target_roles=['implementer']`, `mechanism_class='acceptance_bound_stopping'`):
  - Grounded in recurring multi-`REVISE` custody failures where implementers stopped on partial greens
    while leaving frozen criteria unmet, prior `REVISE` findings unresolved, or tests running against
    decoupled local copies.
  - Instructs the implementer to map every frozen criterion and prior `REVISE` finding to the real
    production code path before editing, read progressively while reusing unchanged files, avoid
    delivering with unmet criteria/checks, and stop immediately once all required criteria and checks
    are green while preserving calibrated caveats.
  - **Opt-in only:** pass `'guidance_technique': 'acceptance-stop-rule-v1'` in `native_agent` session
    config. The choice is frozen in `native-agent.json` with its `sha256` and `applied` flag, propagates
    from a opted-in parent conversation only to delegated `implementer` units, and injects **zero bytes**
    into `coordinator`, `planner`, `explorer`, or `auditor` roles.
  - **Rollback:** omit `guidance_technique` from session config (default is `None`). Default
    `relay/prompt_capsules.json` and `/guidance` settings remain untouched.

## External-Oracle & Whole-Tree Evaluation Contract

1. **Preflight (`preflight_protocol`):** before spending any model call, validates strictly one
   technique, negative-lineage non-collision, non-empty activation counterexamples, explicit objective
   external oracles (rejecting author-satisfaction or prompt-length-only checks), symmetric baseline vs
   candidate runtime controls (`model`, `deployment`, `effort`, `max_calls_per_trial`), balanced
   `AB`/`BA` ordering, and explicit hard budget caps (`max_rounds <= 72`).
2. **Whole-tree accounting (`collect_tree_usage`):** recursively walks `usage.json` inside a custody
   tree (`root`, `units/`, `reviews/`, `planning/`) with symlink refusal and size/depth bounds, never
   counting only the orchestrator message or prompt length. Monetary saving claims are allowed only when
   `unpriced_calls == 0` and `unknown_token_calls == 0` in both arms.
3. **Verdict reduction (`compare_arms`):** emits one of five deterministic verdicts:
   - `INVALID_PROTOCOL` — protocol/symmetry/lineage/cap/partial-accounting violation (preserves attempt
     cost without granting acceptance).
   - `RETIRE` — regression in `accepted_valid`, any `false_completion` or `oracle_violations` increase,
     `missed_requirements` increase, prompt-only saving illusion, or cost regression without quality gain.
   - `KEEP` — zero quality/oracle regressions plus verified quality gain or `>= 10%` whole-tree call and
     token savings on a reserved evaluation cohort meeting `min_eval_pairs`. Admission is strictly
     `OPT_IN_CLASS_SCOPED_ONLY` (never auto-promoted to default).
   - `ADAPT` — positive directional signal on a development or under-sized cohort; requires reserved
     evaluation before opt-in admission.
   - `INCONCLUSIVE` — floor effect or noise-band delta; forbids automatic sample expansion or default
     adoption.

## Read-Only CLI

```bash
python -m relay.guidance_eval list-techniques
python -m relay.guidance_eval evaluate-flow20
python -m relay.guidance_eval mine-counterexamples --storage <STATE_DIR> --limit 50
python -m relay.guidance_eval preflight --spec <PROTOCOL_JSON>
python -m relay.guidance_eval compare --manifest <MANIFEST_JSON>
```

## Limits

- `relay/guidance_eval.py` performs no model calls and writes no files; running a live paired campaign
  remains an explicit operator action within preflighted budget caps.
- Subscription-backed CLI calls report `unpriced_or_partial_calls > 0`, so `compare_arms` sets
  `monetary_saving_claim_allowed=False` rather than extrapolating synthetic dollar savings.
- `mine-counterexamples` summarizes only sessions already present under the target custody root.
