# Selective Context Compaction (DEC-08) & Complementary Evidence-Set Selection (MEM-03 / DEC-06)

This guide covers two bounded, deterministic, zero-model-call capabilities built over Tare's existing session custody (`journal.jsonl`, `native-agent.json`, `conversation-tasks.json`):

1. **DEC-08 — Selective compaction under pressure & invariant recovery contract (`relay/selective_compaction.py`, `tare compaction`)**
2. **MEM-03 / DEC-06 — Deterministic complementary sufficient evidence-set selection (`relay/evidence_set.py`, `tare evidence-set`)**

Both preserve Tare's negative lineage:
- No SpecGraph X1 `utility-v1` scoring (rejected after 5 context overflows).
- No automatic SpecGraph X3 transmission deltas (bytes are never equated with provider-billed tokens; token estimates are always marked `tokens_estimate_only=True`).
- No SpecGraph X5 / C7 automatic role expansion (`automatic_roles=[]`).
- No age-based general observation masking (`age_masking_enabled=False`).
- No blind summary-less discard (`fast_jev_blind_discard=False`; full immutable journal remains on disk).
- No new authority (`authority_granted=False`, `effects_authorized=False`, `widens_permit=False`).

---

## 1. Selective Compaction & Recovery Contract (DEC-08 / AQA-10)

### 7 Recovery Invariants (`tare.tools/selective-compaction-contract/1`)

1. `scoped_instructions_preserved`: every observed `AGENTS.md` / scoped project instruction survives compaction.
2. `tool_call_result_pairs_intact`: retained sequences never split a `model_returned(tool_calls)` from its `effect_returned`.
3. `open_failures_and_refusals_preserved`: distinct unresolved failures/refusals are retained grouped by `(tool, status, reason)` with count and latest receipt within the checkpoint byte budget (when an extreme session exceeds `max_bytes`, the most recent distinct groups are kept with an explicit `omitted_unresolved_failure_groups` count pointing back to the immutable journal).
4. `unknown_effects_preserved_no_replay`: every `status='unknown'` uncertain effect is retained with `must_not_replay=True` (never trimmed).
5. `demand_and_criteria_obligations_preserved`: active demand objective and up to all 16 demand criteria (plus split-plan progress) from `conversation-tasks.json` survive compaction.
6. `unverified_claim_clearly_marked`: any retained `previous_proposed_answer` keeps its explicit unverified-claim marker.
7. `provenance_and_journal_lossless`: omitted prose remains recoverable from the immutable `journal.jsonl`, and merged unchanged read spans (`read_coverage_summary`) surface already-read files to avoid unnecessary post-compaction re-reads.

### Reversible Opt-In Runtime Profile

- **Default:** `TARE_SELECTIVE_COMPACTION=off` (zero change to default runtime behavior).
- **Opt-in active:** `TARE_SELECTIVE_COMPACTION=active` enables deterministic verbatim duplicate-read and safe edited-read elision (respecting explicit deployment `native_context_projection` overrides and keeping AGY `--resume` delta-cache leaves untouched) and passes `selective_checkpoint()` into `NativeContext`.
- **Instant rollback:** set `TARE_SELECTIVE_COMPACTION=off` (or unset it).

### CLI Usage

```bash
tare compaction contract [--json]
tare compaction audit --session PATH [--json]
tare compaction checkpoint --session PATH [--max-bytes 20480]
tare compaction eval --storage PATH [--storage PATH ...] [--json]
```

`relay.context_recall.inspect_session_context()` also surfaces a read-only `compaction_continuity` summary alongside `explanation` and `recall`.

---

## 2. Complementary Sufficient Evidence-Set Selection (MEM-03 / DEC-06)

Over already-retrieved eligible candidates under an identical `budget_bytes`, `relay/evidence_set.py` compares:

- **Arm A (`mode='baseline'`):** isolated lexical top-k relevance packing.
- **Arm B (`mode='complementary'`):** deterministic complementary set packing (0 learned rankers, 0 model calls) that:
  1. Admits `mandatory=True` obligations first (failing closed with `MANDATORY_OVER_BUDGET` if mandatory items alone exceed the budget).
  2. Excludes stale superseded versions when a fresher eligible successor exists (`supersedes` links or higher `version` on the same `source_key`), guaranteeing `wrong_version_introduced == 0`.
  3. Abstains honestly (`ABSTAIN_INSUFFICIENT_EVIDENCE`, honoring `SPECGRAPH-X2`) when no eligible candidate provides grounded facet support for the query.
  4. Greedily packs marginal new query-facet coverage and atomic `(claim + counter_evidence/review)` pairs across distinct source families rather than letting redundant chunks from one file starve complementary evidence.
  5. Preserves every omitted eligible candidate in `expandable_refs`, expandable via `expand_evidence_set()` without re-running retrieval (`DEC-06`).

### Exact MEM-03 Denominator & Promotion Policy

- `recall_all` is computed **strictly over answerable queries** (empty gold never counts as `recall_all = 1.0`; zero answerable queries yields `INVALID_PROTOCOL`).
- `abstention_accuracy` is computed **separately over unanswerable queries**.
- Promotion requires `>= +3` additional complete answerable queries on the 18 held-out answerable queries (or proportional on custom corpora), `0` wrong versions introduced, `0` mandatory drops, and zero abstention or per-stratum regressions.

### CLI Usage

```bash
tare evidence-set select --input candidates.json [--budget 1024] [--mode complementary|baseline]
tare evidence-set expand --selection sel.json --input candidates.json --id cand-3 [--extra-budget 256]
tare evidence-set eval [--include-dev] [--storage PATH ...] [--json]
```
