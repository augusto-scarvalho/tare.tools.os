# SPEC-OS-ADVISORY-MEMORY-001 — Scoped Advisory Project Notes & Finite Reproducible Consolidation (MEM-04 / MEM-06)

**Status:** Draft (PR 1 implementation)
**Owners:** `tare.tools.os` (`relay/advisory_memory.py`, `relay/advisory_memory_cli.py`, `relay/context_recall.py`)
**Backlog lineage:** `mem-04-06-nota-advisory-consolidacao-finita` (`MEM-04`, `MEM-06` from `MEM-20261113`)
**Authority:** `NONE` (advisory evidence only; never grants execution, edit, admission, or refresh authority)

---

## 1. Purpose and Non-Goals

Provide one bounded family of reusable project-scoped advisory notes (`family = "project_gotcha"`) with explicit provenance, hybrid fail-closed freshness, conservative withdrawal, and deterministic on-demand batch consolidation.

### Non-Goals
- No universal memory CRUD store or cross-project knowledge graph.
- No background daemon, dreaming loop, or silent publication by a writer.
- No spoofing of `work_context_reuse` `origin.kind = "parallel"` findings.
- No storage inside any project's Git working tree.
- No mandatory LLM calls (deterministic core = 0 paid calls; optional LLM synthesis remains a future opt-in slice).

---

## 2. Storage and Path Confinement

All notes, per-project configuration, tombstones, and consolidation manifests live strictly outside the project repository under:

```text
<storage_root>/advisory-notes/<project_key>/
  config.json
  tombstones.json
  notes/<note_id>.json
  consolidations/<batch_digest>/candidate.json
```

- `<project_key>` is the first 24 hex characters of `sha256(os.path.normcase(str(Path(project_root).resolve())))`.
- Storage roots located inside `project_root` are refused fail-closed.
- Every storage path and every cited project path is checked against symlinks and Windows junctions/reparse points (`_no_links`).
- All mutations run under `custody_lock(<store_dir>)`.

---

## 3. Schemas and Lifecycle (MEM-04)

### 3.1 Single Family and Distinct Origins
- `family` MUST be `"project_gotcha"`.
- `authority` MUST be `"NONE"`.
- Allowed `origin.kind` values:
  - `"operator_note"` (`review_state = "reviewed"`)
  - `"agent_note"` (`review_state = "unreviewed"`; requires `session_id`; subject to per-session cap and body/TTL bounds)
  - `"consolidated_note"` (`review_state = "reviewed"`; produced only by explicit `apply_consolidation`, linking `derivation_batch_digest` and `derived_from_note_ids`)
- An advisory note MUST NEVER set `origin.kind = "parallel"`.

### 3.2 Hybrid Fail-Closed Freshness and Scope
1. **`anchor_mode = "source_anchored"`:**
   - Requires at least one regular project file in `cited_sources` (`repository = "project"`, safe relative POSIX path excluding `.git`, `<= 2 MiB`, SHA-256 recorded at creation/re-anchor).
   - At projection time, every cited file is re-hashed on disk. Any `changed` or `missing` file omits the entire note with that reason; hashes are never silently refreshed.
2. **`anchor_mode = "operational"`:**
   - Used when a project gotcha does not belong to one specific file (e.g., shell/toolchain/environment quirk).
   - Requires non-empty `unanchored_reason` and bounded `review_by_days` (`1..90`; default `30` for operator notes, `14` and max `30` for agent notes), producing `expires_at_utc`.
   - At projection time, `now_utc >= expires_at_utc` omits the note with `reason = "expired"`.
3. **Optional `scope_paths`:**
   - Safe relative POSIX path prefixes.
   - When `target_paths` are known (e.g., managed `Work` target paths), a note with non-empty `scope_paths` is eligible only if at least one target path matches a prefix (`reason = "out_of_scope"` otherwise).
   - Notes with empty `scope_paths` apply project-wide.

### 3.3 Conservative Withdrawal and Anti-Resurrection
- Active notes use `schema = "tare.tools/advisory-note/1"`.
- Operator withdrawal (`withdraw_note`, requiring a non-empty `reason <= 1024` chars) rewrites the record in place with:
  - `schema = "tare.tools/advisory-note-withdrawn/2"`
  - `withdrawal = {reason, withdrawn_at_utc, recorded_by, original_schema, content_sha256}`
  - Original claim, sources, and provenance remain preserved for audit.
- Older `v1`-only readers reject `v2` conservatively instead of ignoring `withdrawal` and reactivating a withdrawn note after rollback.
- Presence of the `withdrawal` key always excludes a note regardless of schema field.
- `tombstones.json` records withdrawn `note_id`, `chain_root`, and normalized `content_sha256`.
  - Agents can NEVER modify, supersede, delete, or override any operator note or withdrawn tombstone (`MEMORY_NOTE_WITHDRAWN_CONFLICT`).
  - Consolidation can NEVER reactivate any withdrawn note, chain, or content hash.

### 3.4 Causal Revision (`supersede_note`)
- Corrections and re-anchoring after source drift create a new `v1` revision linked via `supersedes = old_note_id`, preserving `chain_root` and incrementing `revision`, and record `superseded_by = new_note_id` on the prior revision.
- Withdrawn or already-superseded notes cannot be superseded.

---

## 4. Projection, Frozen Snapshots, and Consumption

- `project_advisory_notes(...)` emits `schema = "tare.tools/advisory-notes-projection/1"`, `authority = "NONE"`, bounded to `MAX_PROJECTION_BYTES = 16384`.
- Ordering: `reviewed` notes before `unreviewed` notes, then newest `updated_at_utc`, then `note_id`.
- Whole-note budget enforcement: notes exceeding the remaining budget are omitted with `reason = "budget_exceeded"` (never truncated).
- Per-project config controls consumption:
  - `enabled` (default `false`): when `true`, new `native_agent` sessions, managed `Work` runs, and `tare console` conversations automatically project eligible fresh notes unless `--no-advisory-notes` is passed.
  - `require_review_before_projection` (default `false`): when `false`, `agent_note` entries project labeled `agent_unreviewed` immediately without modal popups; when `true`, they are omitted with `reason = "awaiting_review"` until operator approval.
- Frozen snapshots (`snapshot_advisory_notes`) are stored in `native-agent.json` (`config.advisory_notes`) and Work host/origin records (`tare.tools/native-work-host/3`, `tare.tools/work-run-origin/3` when present) so resumed sessions/Works never reread modified disk files mid-run.
- `relay/context_recall.py` surfaces `advisory_notes_reuse` in its report and `/usage` rows.

---

## 5. Finite Reproducible Consolidation (MEM-06)

- `plan_consolidation(project_root, *, after_cursor=None, max_batch=25, findings=None)`:
  - Deterministic batch ordered by `(created_at_utc, note_id)` up to `max_batch` (`1..100`), plus optional reviewed `planning-findings` manifests validated through `planning_findings.load(...)`.
  - Excludes all withdrawn notes/chains/tombstones (`excluded_withdrawn`).
  - Resolves `supersedes` chains causally so later corrections always supersede earlier revisions (`superseded_consumed`).
  - Separates stale heads (`stale_for_archive`) without silently refreshing hashes.
  - Collapses exact canonical duplicates (`duplicates_collapsed`) and emits `overlap_warnings` when distinct fresh notes share cited files or scope prefixes.
  - Produces a content-addressed `consolidations/<batch_digest>/candidate.json` (`status = "PENDING_REVIEW"`, `input_fingerprints`). Re-running on identical inputs is strictly idempotent (`idempotent_replay = True`, same `batch_digest`).
- `apply_consolidation(project_root, batch_digest, ...)`:
  - Operator-only. Re-verifies every `input_fingerprints` digest, tombstone ledger, and disk freshness before writing; fails closed on drift (`CONSOLIDATION_INPUT_DRIFT`) or new withdrawal (`CONSOLIDATION_WITHDRAWN_CONFLICT`).
  - Promotes fresh agent notes / findings into `consolidated_note` (`reviewed`), archives duplicates and optionally stale notes, and records an idempotent `APPLIED` receipt.
- `discard_consolidation(project_root, batch_digest, *, reason)`:
  - Marks a `PENDING_REVIEW` candidate `DISCARDED` without modifying active notes.
