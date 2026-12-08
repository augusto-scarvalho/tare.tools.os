# Identity, Authority, and Lineage Delegation Boundaries (`identity-lineage`)

This technical specification defines the non-negotiable separation between **Identity**, **Evidence**, and **Authority** across `tare.tools.os`, and establishes the unidirectional research feed into downstream portfolio projections (`p21` Reputation/Qualification and `p30` Experience/Evolution Control) without creating blocking loops on the runtime control plane.

## Core Invariant: Evidence != Authority

No identifier, content hash, scan result, shadow comparison, or lineage receipt may mint or substitute execution Authority:

| Subsystem | Identity / Evidence Object | Authority Boundary (Enforced in Code) |
| :--- | :--- | :--- |
| **Work Execution** (`relay/work_run.py`, `relay/native_agent.py`) | `work_id`, `session_id`, `profile_digest`, `journal.jsonl` hash chain, candidate diff | Delivery (`tare_deliver`) proposes an unapplied candidate only; Work admission, independent audit acceptance, and commit require explicit governed gates and operator permissions. |
| **Incumbent Rotation** (`relay/incumbent_rotation.py`) | `tare.tools/i2i-transition-spec/1`, `spec_sha256`, `tare.tools/i2i-shadow-canary/1` | `auto_adopt=True` is rejected fail-closed; shadow qualification always reports `authority_granted=False`; promotion requires a matching `CANARY_READY` receipt plus explicit `operator_confirmed=True` and CAS generation match. |
| **Project Admission** (`relay/project_admission.py`, `relay/project_permissions.py`) | Root `AGENTS.md` SHA-256 preview, Git common-dir identity | New repositories start in `quarantine` (`mode="quarantine"`, `root_sha256=None`, `nested=False`). Reading a preview never grants file-edit or command authority; uncommitted or outside-Git drift fails closed (`AdmissionRejected`). |
| **Skills Intake & Sanitization** (`relay/skill_scanner.py`, `relay/skill_sanitizer.py`) | `tare.tools/skill-security-scan/1`, `tare.tools/skill-sanitization-report/1`, `provenance.derived_from` | Static scans and derived inert snapshots emit advisory evidence only (`authority_granted=False`, `effects_authorized=False`, `inert_only=True`). Clean scans never activate or authorize tool execution. |
| **Vendor Guidance & Strict Lineage** (`relay/guidance.py`) | `tare.tools/vendor-guidance-reading/1`, `guidance_lineage` snapshot digests | Reading vendor CLI prompts or remote caches never alters owner choices. Sessions freeze `frozen_vendor_guidance` at start; under strict guidance (`TARE_STRICT_GUIDANCE=1`), resume fails closed on lineage drift unless `approve_guidance_drift=True`. |
| **Backlog & SpecGraph** (`relay/backlog_delivery.py`, `satellites/tare.tools.specgraph`) | `revision` hash, evidence grade (`A`/`B`/`C`/`D`), `tare.tools/specgraph-hook-context/1` | Hook context and graph projections always carry `authority="NONE"`. Declared links never prove execution or authorize commits. |

## Delegation Boundaries

1. **Subagent and Role Narrowing:** Delegated sessions (`planner`, `explorer`, `auditor`, `implementer`) inherit at most a strict subset of the parent's admitted roots, tools, and admission policy; a quarantined parent never delegates unquarantined instruction loading unless explicitly authorized for leaf instructions.
2. **Single-Writer Custody:** Mutable state ledgers (`writer.lock` via `compute_plane.native_journal.custody_lock`, `RotationLedger`, `work-graph.json` CAS revision checks) enforce single-writer exclusivity and monotonic generations so concurrent readers or stale retries cannot silently overwrite authority state.
3. **Emergency Override Asymmetry:** Revocation and emergency rollback (for example `RotationLedger.rollback()` and `ScopedRotationRegistry.freeze_all()`) remain permitted even while promotion is frozen, whereas expansion of scope or authority always fails closed.

## Unidirectional Research Feed (No Circular Trust Trap)

`identity-lineage` feeds downstream portfolio research unidirectionally in `work-graph.json`:

```text
identity-lineage ──(RELATED_RESEARCH)──► p21 (Reputation / Qualification from evidence)
identity-lineage ──(RELATED_RESEARCH)──► p30 (Memory / Experience / Evolution Control)
```

- **No circular bootstrap:** `p21` reputation scores consume verified receipts produced under existing authority boundaries; reputation never mints bootstrap authority needed to produce or verify those receipts.
- **No runtime control-plane loop:** Neither `p21` nor `p30` has any blocking incoming or reverse dependency into `identity-lineage` or into live turn execution, approval, or landing gates.
- **Verification:** Enforced by `tests/test_identity_authority_boundaries.py`.
