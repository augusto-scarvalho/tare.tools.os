---
name: offline-binary-recon
description: "Strictly read-only offline structural binary inspection (PE32/PE32+, ELF32/ELF64) with bounded typed JSON queries, SHA-256 original immutability, optional Ghidra headless backend, SpecGraph projection, and canary ledger discipline."
---

# Offline Structural Binary Recon Skill (`RCN-01`)

Use this skill for defensive, strictly read-only inspection of compiled binaries and release artifacts (architecture and entry-point verification, section permission checks, DLL/`DT_NEEDED` dependency auditing, bounded printable-string checks, symbol/export auditing, and optional headless Ghidra function inventory).

> **Inert skill notice:** Installing or reading this skill grants **zero** execution authority, writes no files, and does not override Tare permissions or custody boundaries. Every run closes through `tare.tools/investigative-closure/1` (`authority_granted=False`, `effects_authorized=False`, `landing_performed=False`).

## Scope & Hard Vetoes

- **Strictly defensive structural inspection only:** Never perform vulnerability discovery, exploit generation, DRM circumvention, or binary patching/repacking.
- **Never execute or modify target originals:** Always store derived caches, Ghidra projects, and outputs in an external `--custody` directory strictly outside the target's folder. Pre- and post-run SHA-256 verification enforces `ORIGIN_MUTATED` fail-closed.
- **Never invent unobserved bytes:** Every reported observation must carry grounded `(artifact_id, sha256)` provenance plus either an in-bounds `(file_offset, byte_len)` span or a registered `query_artifact` SHA-256.
- **Keep hypotheses strictly separate from facts:** Any inference not directly observed in bytes or tool output must stay tagged `epistemic_status="HYPOTHESIS"` and `verified=False` — never promoted to `OBSERVED_FACT` or `EXECUTED_COVERAGE`.
- **Never hide limits:** `UNSUPPORTED`, `TIMEOUT`, stripped symbol tables, sectionless ELFs, or byte-bounded string scans must close as `PARTIAL`, `UNSUPPORTED`, or `INCONCLUSIVE` — never `COMPLETE`.

## Evidence-First Investigation Protocol

1. **Check available local backends first (zero mutation):**
   ```powershell
   tare recon backends
   ```
2. **Start with bounded structural queries before escalating to heavier analysis:**
   - Run `inventory` -> `sections` -> `imports_exports` -> `symbols` -> `strings` (filtered/paginated).
   ```powershell
   tare recon inspect --target C:\path\to\release.dll --custody C:\temp\recon-run-01
   tare recon query --target C:\path\to\release.dll --op imports_exports --limit 25
   tare recon query --target C:\path\to\release.dll --op strings --filter "RELEASE_" --limit 20
   ```
3. **Escalate to Ghidra headless only when function-level inventory is required and installed:**
   ```powershell
   tare recon inspect --target C:\path\to\release.dll --custody C:\temp\recon-ghidra --backend ghidra --query inventory --query functions
   ```
   When Ghidra headless (`analyzeHeadless`) is not installed, `tare recon` reports `UNSUPPORTED` honestly rather than fabricating function boundaries.
4. **Project verified closures into SpecGraph context packs (`RCN-03`) or export reproducible bundles (`RCN-18`):**
   ```powershell
   tare recon project --report C:\temp\recon-run-01\report.json --max-bytes 8192
   tare recon export --custody C:\temp\recon-run-01 --out C:\temp\recon-export-01
   ```
5. **Verify qualification & track real canary jobs before changing profile defaults (`RCN-02` / `RCN-18`):**
   ```powershell
   tare recon qualify --custody C:\temp\recon-qual
   tare recon canary report
   tare recon canary decide
   ```

## Output Structure (`finding -> origin -> limit -> next action`)

Every sealed `dossier.md` and `report.json` reports:
1. **Originals:** Immutable input paths, byte sizes, and verified pre/post SHA-256 digests.
2. **Verified Observations:** Concrete structural findings tied to exact offsets or derived query artifacts.
3. **Hypotheses (if any):** Explicitly isolated, unverified, and never counted as executed coverage.
4. **Unknowns & Limitations:** Explicit caps, stripped symbols, unsupported containers, or missing backends.
5. **Next Actions:** Bounded follow-up steps without pretending code landing occurred.
