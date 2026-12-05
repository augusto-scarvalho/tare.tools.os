# Offline Binary Recon — Wave W0 Owner Reconciliation & Investigative Closure (`RCN-00`)

**Status:** `RCN-00` owner reconciliation and the generic non-landing investigative closure contract (`relay/investigative_closure.py`, `tare.tools/investigative-closure/1`) remain owned by `tare.tools.os`. Binary-specific recon tooling (`RCN-01 / RCN-02 / RCN-03 / RCN-08 / RCN-18`: pure-Python PE/ELF parser, Ghidra 10/11/12+ headless `TareReconExport.java` postScript, closed-catalog JSON recipes, qualification corpus, SHA-256 export bundle, canary evaluator, and portable `SKILL.md`) has been extracted cleanly into the standalone decoupled repository **`tare.tools.recon`** so `tare.tools.os` carries zero binary-recon-specific coupling. SpecGraph's optional read-only projection remains in `tare.tools.specgraph` (`specgraph.recon_evidence.project_recon_observation`, `485f6f3`).
**Scope note:** `RCN-*` IDs are local planning labels from `Research/recon/tare-tools-recon-backlog-2026-11-23.json` and are **not** silently imported into `work-graph.json`.

---

## 1. Live Repository Pins (`CURRENT × PROPOSED` Baseline)

| Repository | Live HEAD Pin (2026-12-04) | Role in Offline Recon |
|---|---|---|
| `tare.tools.os` | `09680485` | Lifecycle owner, investigative closure (`report + artifact_refs`), typed recon CLI (`tare recon`), inert skill snapshot, Ghidra headless binding, canary promotion evaluator |
| `tare.tools.kernel` | `632776c3` | Execution custody, `custody_lock`, `NativeJournal`, guards, operational checkpoint |
| `tare.tools.specgraph` | `485f6f3` | Context packs and read-only `RCN-03` recon observation projection (`specgraph.recon_evidence.project_recon_observation`, `tare.tools/recon-observation/1`; never a universal RE graph) |
| `tare.tools.agent-runtime` | `f5e9b39f` | Bounded `NativeSession` / `NativeContext` / `ContextPolicy` (never duplicated) |
| `tare.tools.backlog-graph` | `14881780` | Canonical backlog graph validation and explicit delivery transitions |

---

## 2. `CURRENT × PROPOSED` Owner Map

| Capability | Current Owner & Contract | Identified Gap (`RCN-00`) | Decision / Resolution |
|---|---|---|---|
| **Code-delivery Work lifecycle** | `relay/work_compiler.py` (`tare.tools/work-recipe/1`: `ground → implement → validate → audit → settle`), `relay/work_run.py` | Requires sealed code candidate + landing receipt (`repository.land`); artificial for read-only investigations. | **Keep `work-recipe/1` untouched.** Add sibling non-landing closure contract `relay/investigative_closure.py` (`tare.tools/investigative-closure/1`, `landing_performed=False`). |
| **Multi-operator durable workflows** | `relay/workflow_ir_v2.py` + `relay/workflow_engine.py` (`tare.tools/workflow-ir/2`) | Already supports closed-catalog `command.run/v1`, `skill.procedure/v1`, `human.gate/v1` with SHA-256 ledger and external custody. | **Reuse as-is** when chaining multi-step recon jobs; do not create a parallel scheduler or add arbitrary opcodes to `workflow-ir/1`. |
| **Source exploration artifacts** | `relay/native_artifacts.py` (`Exploration`: file + 1-based line `Location`, `supported\|hypothesis`, `answered\|partial\|inconclusive`) | Line-based source files only; no `UNSUPPORTED` outcome, no binary byte-offset provenance, no pre/post original SHA-256 verification. | **Complement** with `investigative-closure/1` for binary/offline artifact investigations (exact `(artifact_id, sha256, file_offset, byte_len)` provenance + `COMPLETE\|PARTIAL\|UNSUPPORTED\|FAILED\|INCONCLUSIVE`). |
| **Managed skills & procedures** | `relay/skill_bundles.py`, `relay/skill_procedures.py`, `relay/skill_sanitizer.py` | Skills remain inert snapshots and grant no effects; future Ghidra skill (`RCN-01`) binds through existing skill/procedure contracts. | **Reuse as-is** when binding an external Ghidra backend in a follow-up slice. |
| **Evidence & context packs** | `relay/evidence_set.py` (MEM-03), `relay/context_recall.py`, `tare.tools.specgraph` | SpecGraph projections cover code entities and 3 execution relations; hypotheses must never masquerade as `EXECUTED_COVERAGE`. | Publish derived `report.json` + `dossier.md` artifact refs first; defer any minimal SpecGraph schema extension until repeated real recon demand proves the gap. |

---

## 3. Transitive Effects Inventory (Offline Structural Recon)

1. **Read-only original inspection:** opens registered target file(s) strictly read-only (`rb`) after rejecting symlinks/NTFS junctions and enforcing a 128 MiB cap; computes pre- and post-run SHA-256 digests (`ORIGIN_MUTATED` hard veto if any byte changes).
2. **External custody writes:** writes derived artifacts (`report.json`, `dossier.md`, optional `queries/*.json`) **strictly** inside an explicit custody directory outside every original file's parent directory.
3. **Optional read-only CLI baseline subprocesses:** when enabled (`allow_cli_baseline=True`) and locally installed (`objdump`, `readelf`, `nm`, `strings`), invokes them with `shell=False`, fixed allowlisted flags, no network, and bounded timeout (`<= 15 s`), capturing exit code and tool version without writing to target directories.

---

## 4. Three Canonical Closure Scenarios (`RCN-00`)

1. **`COMPLETE` (Useful Result):** valid PE32/PE32+ or ELF32/ELF64 binary where every requested typed query (`inventory`, `sections`, `imports_exports`, `strings`, `symbols`) succeeds within bounds, all original SHA-256 digests match before/after, and `unknowns` is empty.
2. **`PARTIAL` (Bounded Partial Result):** e.g. truncated binary whose section table declares raw bytes past EOF (`in_bounds=False` recorded honestly without fabricating bytes), stripped binary queried for `symbols`, or `strings` hitting `max_scan_bytes` with explicit `unscanned_bytes` reported in `unknowns`.
3. **`UNSUPPORTED` (Honest Non-Support):** unknown container format (plain text, random bytes, unsupported architecture/header, or corrupt magic) — explicitly returns `status='UNSUPPORTED'` with `unsupported_reason`, never counted as `COMPLETE`.

*(Plus `FAILED` for `ORIGIN_MUTATED` / I/O failure and `INCONCLUSIVE` for ambiguous or timed-out runs.)*

---

## 5. Demand Baseline: 10 Real Defensive Candidate Tasks & First Audience

**Selected first audience / use-case:** maintainers and release engineers auditing their own compiled binaries, third-party dependencies, and release bundles offline without executing untrusted code.

| # | Candidate Task | Primary Typed Queries | Expected Closure |
|---|---|---|---|
| 1 | Verify Windows release `.exe`/`.dll` architecture (`PE32+` `x86_64`) and entry point before shipping | `inventory` | `COMPLETE` |
| 2 | Audit runtime DLL dependencies (`imports_exports`) to catch accidental debug/MSVC CRT linkage | `inventory`, `imports_exports` | `COMPLETE` |
| 3 | Verify Linux native binary (`ELF64`) `DT_NEEDED` shared library list and section permissions (`RWX` check) | `inventory`, `sections`, `imports_exports` | `COMPLETE` |
| 4 | Scan compiled bundle for unintended embedded developer paths or hardcoded config markers (`strings --filter`) | `inventory`, `strings` | `COMPLETE` / `PARTIAL` (if over scan cap) |
| 5 | Confirm release binary is stripped (or retains expected exported symbols for FFI) | `inventory`, `symbols` | `COMPLETE` / `PARTIAL` (if stripped) |
| 6 | Inspect section layout (`virtual_size` vs `raw_size`) to diagnose sudden release binary size bloat | `inventory`, `sections` | `COMPLETE` |
| 7 | Detect truncated or corrupt binary downloads before installer packaging | `inventory`, `sections` | `PARTIAL` / `UNSUPPORTED` |
| 8 | Reject non-binary or unsupported container artifacts (scripts, archives, Mach-O) fail-closed | `inventory` | `UNSUPPORTED` |
| 9 | Produce a reproducible `dossier.md` + SHA-256 provenance ledger for offline audit sign-off | `tare recon inspect` | `COMPLETE` |
| 10 | Compare pure structural parser output against local GNU binutils (`objdump`/`readelf`/`strings`) baseline | `tare recon qualify` | `COMPLETE` |

---

## 6. Preserved Non-Goals & Hard Vetoes

- **Non-goals:** no new runtime, scheduler, policy engine, state store, or universal RE graph; `tare.tools.harness` remains retired/frozen; no copied agent loops from REA/XT; no vulnerability/exploit discovery, DRM circumvention, or binary patching/repacking; no promoting upstream README/benchmarks to Tare capability.
- **Hard vetoes:** effect outside profile/authority; silent mutation of original inputs (`ORIGIN_MUTATED`); presenting unobserved/out-of-bounds bytes as observed (`HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED`); counting `UNSUPPORTED` or `TIMEOUT` as `COMPLETE` (`HARD_VETO_UNSUPPORTED_AS_COMPLETE`); promoting `HYPOTHESIS` to `OBSERVED_FACT` or `EXECUTED_COVERAGE` (`HARD_VETO_HYPOTHESIS_AS_FACT`).
- **Remaining W1 operational validation (non-code):** running live headless Ghidra against a locally installed Ghidra distribution once installed (`GHIDRA_INSTALL_DIR` / `--ghidra-home`) and accumulating `>= 20` real operator jobs over up to 1 week in `tare recon canary` before deciding `PROMOTE_PROFILE_DEFAULT` (`RCN-18`).
