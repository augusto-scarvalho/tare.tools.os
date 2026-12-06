# Bounded Programmatic Dense Read (`MEM-09`)

`relay/programmatic_read.py` (also available via `tare memory aggregate` and `python -m relay.programmatic_read`) performs strictly read-only, deterministic multi-step evidence aggregation over large session custody and documentation corpora where linear reading or single-pass retrieval overflows context.

## Hard Ceilings (Fail-Closed)

| Limit | Ceiling | Behavior on Exceeding |
| --- | --- | --- |
| Subqueries per episode | `<= 4` (`MAX_SUBQUERIES`) | Caller request `> 4` rejected; runtime stops cleanly with `PARTIAL_BUDGET_CAPPED` |
| Recursion / follow-up depth | `<= 2` (`MAX_DEPTH`) | Depth `> 2` rejected before execution |
| Total bytes read per episode | `<= 1 MiB` (`MAX_EPISODE_READ_BYTES`) | Running meter halts reads at cap; skipped files recorded in `omitted_refs` |
| Wall-clock deadline | `<= 120 s` (`MAX_DEADLINE_SECONDS`) | Halts cleanly with `budget_stop_reason = "deadline_exceeded"` |
| Serialized report output | `<= 32 KiB` (`MAX_OUTPUT_BYTES`) | Deterministically trims excerpts while keeping provenance and `output_truncated = true` |

## Security & Epistemic Invariants

- **Strictly read-only & zero authority:** `authority_granted = false`, `effects_authorized = false`, `evidence_only = true`, `storage_written = false`, `model_calls = 0`.
- **No arbitrary code execution:** Closed-catalog declarative plan (`tare.tools/programmatic-read-plan/1`) supporting only `scan_files`, `grep_pattern`, `json_extract`, `session_summary`, and `cross_reference`.
- **Symlink & reparse-point refusal:** Never traverses symlinks or Windows junctions/reparse points.
- **Explicit abstention & provenance:** Unmatched queries return `ABSTAIN_INSUFFICIENT_EVIDENCE`; every hit carries exact source path and SHA-256 of the observed slice.

## Usage

```bash
# Automatic 3-stage dense aggregation (depth 0 scan -> depth 1 entity drilldown -> depth 2 counter-evidence + session rollup)
python -m relay.programmatic_read --root <custody_dir> --query "ci_watch failed GONE" --json

# Via tare memory CLI
python -m relay.advisory_memory_cli aggregate --root <custody_dir> --query "strict_guidance_lineage_drifted" --max-read-bytes 262144 --json
```
