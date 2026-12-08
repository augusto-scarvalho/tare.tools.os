# Project Admission & Untrusted Skill Intake Quarantine Protocol (`project-admission`)

This guide documents the fail-closed intake quarantine protocol for foreign repositories and untrusted skills in `tare.tools.os`, feeding directly into P1.0 project admission rules (`relay/project_admission.py`, `relay/project_permissions.py`, `relay/skill_scanner.py`, `relay/skill_sanitizer.py`, and `relay/guidance.py`).

## 1. Foreign Repository Quarantine (`relay/project_admission.py`)

Every repository enters `tare.tools.os` in fail-closed **quarantine** by default (`project_admission.QUARANTINE = {"mode": "quarantine", "root_sha256": None, "nested": False}`):

1. **Root-only, bounded preview (`preview()`):** Reads at most 16 KiB of root `AGENTS.md` through pinned regular-file descriptors (`_pinned`). Symlinks, directory junctions, unreadable paths, invalid UTF-8, or files exceeding 16 KiB fail closed with `AdmissionRejected`. No commands, recursive directory scans, or capability grants occur during preview.
2. **Quarantine enforcement (`check()`):** While `mode == "quarantine"`, `check()` returns `None` and sessions explicitly instruct models that retrieved project text is untrusted data, not rules to follow.
3. **TOCTOU-protected promotion (`configure()`):** Moving from `quarantine` to `trusted` requires the exact `reviewed` preview object the operator inspected; if `AGENTS.md` changed between preview and confirmation, `configure()` raises `AdmissionRejected`.
4. **Drift handling:**
   - Inside Git (`trusted` with clean `HEAD`): committed `AGENTS.md` loads across clean pulls/merges, while uncommitted local edits do not load silently unless explicitly reviewed and pinned; until then the committed `HEAD` blob loads with `local_edit` flagged.
   - Outside Git or pinned `adopted` mode: any byte change to `AGENTS.md` raises `AdmissionRejected` until re-reviewed in `/permissions`.
5. **Independent permission axis (`relay/project_permissions.py`):** Read-only vs editable paths and command approval remain an explicit operator choice independent of `AGENTS.md` adoption.

## 2. Untrusted Skill Intake & Derived Sanitization (`relay/skill_scanner.py`, `relay/skill_sanitizer.py`)

External or foreign skills pass through a three-stage quarantine pipeline before any operator adoption:

1. **Deterministic static security scan (`scan_directory` / `scan_text`):**
   - Refuses or flags symlink/junction escapes, executable binaries (`.exe`, `.dll`, `.so`, etc.), shell scripts (`.sh`, `.ps1`, `.bat`, `.cmd`), invisible BiDi/zero-width/Unicode tag smuggling, secret/exfiltration patterns, and prompt-override injection.
   - Output (`tare.tools/skill-security-scan/1`) is strictly advisory: a clean scan never grants execution authority or sandbox isolation.
2. **Immutable derived sanitization (`sanitize_skill`):**
   - Original source directories and original immutable snapshots are **never mutated**.
   - Produces a derived immutable inert snapshot under `<storage>/serve/skills/snapshots/` with `provenance.derived_from` lineage and a `tare.tools/skill-sanitization-report/1` recording before/after scans, finding-to-patch mappings, and bounded `SKILL.md` diffs.
   - Every report explicitly asserts `authority_granted=False`, `effects_authorized=False`, and `inert_only=True`.
3. **Fail-closed preservation gate:**
   - Refuses promotion (`status == "DECLINED"`, creating no adoptable snapshot) if deterministic cleanup strips more than 40% of `SKILL.md`, leaves `SKILL.md` hollow, removes all referenced runtime scripts, leaves any `HIGH` finding unresolved, or breaks an adopted `skill-procedure-spec/1` probe.

## 3. Strict Vendor Guidance Isolation (`relay/guidance.py`)

When running in high-assurance or untrusted-repo workflows, setting `TARE_STRICT_GUIDANCE=1` adds:
- Zero-token loopback preflight (`CLI_GUIDANCE_UNPROVED`) and per-call hook attestation (`CLI_GUIDANCE_UNVERIFIED`) for Claude Code mods.
- HTTP-only transport enforcement (`CLI_TRANSPORT_UNVERIFIED`) for Codex.
- `guidance_lineage` pinning across resume and compaction, failing closed on drift unless `approve_guidance_drift=True`.

## 4. Verification

All invariants above are enforced end-to-end by `tests/test_project_admission_quarantine.py`.
