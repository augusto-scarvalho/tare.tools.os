# Project Advisory Memory (`tare memory` & `/memory`)

Tare supports a single bounded family of reusable project notes (`family = "project_gotcha"`) with explicit provenance, hybrid fail-closed freshness, conservative withdrawal, and deterministic on-demand consolidation (`SPEC-OS-ADVISORY-MEMORY-001`, MEM-04 / MEM-06).

Every advisory note carries `authority = "NONE"`: it is untrusted attributed context, never edit/command/admission permission and never a substitute for reading current files or running checks.

---

## Where Notes Live

All notes, per-project toggles, tombstones, and consolidation manifests live strictly **outside the project's Git working tree**:

```text
<storage_root>/advisory-notes/<project_key>/
  config.json
  tombstones.json
  notes/<note_id>.json
  consolidations/<batch_digest>/candidate.json
```

Notes are never committed to public or private repositories.

---

## Quick Start

### Enable for a project
```bash
tare memory toggle --root . --enable
```
Or open **`/memory`** inside `tare console` and check **Enable project advisory notes**.

When enabled, every new `tare console` conversation, `native_agent` session, and managed `Work` in that project automatically receives a frozen projection of eligible fresh notes (up to 16 KiB, `operator_reviewed` before `agent_unreviewed`, scope-filtered against `Work` `target_paths`). Pass `--no-advisory-notes` to suppress projection for a specific run, or inspect what was included/omitted in **`/usage`**.

### Record a note manually
File-anchored (recommended — auto-invalidates to `stale` whenever any cited file's SHA-256 changes or disappears):
```bash
tare memory create --root . \
  --title "CI fails on EOF blank line" \
  --body "Run git diff --check before committing; scripts/ci_suite.py fails on trailing EOF blank lines." \
  --cite scripts/ci_suite.py \
  --scope-path relay
```

Operational note (not tied to one file — requires `--operational-reason` and expires to `stale` after a reviewable TTL, default 30 days):
```bash
tare memory create --root . \
  --title "PowerShell 5.1 UTF-8 BOM" \
  --body "Use Python write_text(..., encoding='utf-8') instead of Set-Content -Encoding UTF8." \
  --operational-reason "Windows shell behavior not tied to one source file." \
  --review-days 30
```

---

## Frictionless Agent Capture in Conversations

During `tare console` conversations, the agent can call `record_memory_note` directly without popping up a blocking approval modal. Hard code-enforced guardrails always apply:
- Stored outside Git with `origin.kind = "agent_note"`, `review_state = "unreviewed"`, `authority = "NONE"`.
- Bounded body size (`<= 2 KiB`), per-session limit (default `5`), real on-disk SHA-256 verification for `cited_paths`, and short operational TTL (default `14` days, max `30`).
- Agents can never modify, supersede, or delete operator notes or resurrect any withdrawn note/chain.
- A quiet 1-line activity row confirms the write (`Save advisory note · <title> · /memory to review or withdraw`).

By default, once project advisory memory is enabled, fresh agent notes project into subsequent sessions labeled `agent_unreviewed`. If a project prefers holding agent notes until review, enable **Require review before projecting agent notes** in `/memory` (or `tare memory toggle --root . --require-review`).

---

## Re-Anchoring, Withdrawal, and Consolidation (MEM-06)

- **Approve an agent note:** `tare memory approve --root . <note_id>` (or **Approve** in `/memory`).
- **Re-anchor or correct a stale/outdated note:** `tare memory supersede --root . <note_id> --reanchor [--body "..."]` creates a causal revision (`revision + 1`) with fresh disk hashes.
- **Withdraw permanently:** `tare memory withdraw --root . <note_id> --reason "..."` bumps the record to `tare.tools/advisory-note-withdrawn/2` and records tombstones for the entire revision chain so neither rollback nor future agent writes can resurrect it.
- **Finite on-demand consolidation (MEM-06):**
  ```bash
  tare memory consolidate --root . --max-batch 25
  tare memory consolidate --root . --apply <batch_digest>
  ```
  Consolidation runs strictly on demand (no background daemon), resolves `supersedes` chains causally, permanently excludes withdrawn chains, surfaces overlapping active notes touching the same files, imports optional reviewed `--findings` manifests, retries idempotently (including after interruption), and fails closed if any input note drifts or is withdrawn before `--apply`.
