# Procedural skills: deriving and running host-controlled CLI workflows

Most agent skills are shipped as markdown files (`SKILL.md`) paired with a local CLI tool. When a free agent runs those skills turn by turn, it spends most of its latency and tokens on repetitive plumbing: shell/PowerShell JSON quoting retries, repeated `--help` calls, sequential screenshot/render reads, forgotten final checks, and ad-hoc edits without rollback snapshots.

**Tare turns any compatible local CLI skill into a host-controlled, fail-closed declarative procedure** — without hardcoding a single skill into `tare.tools.os`:

- **Deterministic host plumbing:** Tare executes `observe`, `dry_run`, `apply`, and `verify` directly with `shell=False`, temp JSON payload files, immutable pre-edit snapshots, and deterministic verification checks.
- **Creative reasoning stays with the model:** The model only runs on `plan` and `review`, keeping full creative/visual judgment, finite revision budgets, and a first-class `escalate` exit back to free editing whenever a task outgrows the CLI.
- **100% skill-agnostic and strictly local:** `tare.tools.os` ships only the generic compiler, reducer-driven executor, contract probe, and automatic deriver (`tare skills derive-procedure`). Every derived pure-data spec (`tare.tools/skill-procedure-spec/1`) lives strictly in your local storage (`<storage>/serve/skills/procedures/<skill_id>/`).

> For importing, freezing, role-scoping, and auditing managed skills before deriving a procedure, see [Managed skills and inert bundle snapshots](SKILLS.md).

---

## 1. Quickstart: from any local CLI skill to a verified procedure

### Step 1 — Adopt the skill into tare's managed store
```powershell
tare skills catalog                      # discover local Claude/Codex/AGY skills (read-only)
tare skills import <skill-slug>          # capture inert snapshot + adopt as managed skill
# or capture any local folder containing SKILL.md:
tare skills capture C:\path\to\my-skill --name my-tool
tare skills adopt my-tool
```

### Step 2 — Derive a pure-data procedure spec automatically
Start in dry-run mode (default — writes nothing to managed storage):
```powershell
tare skills derive-procedure my-tool
```
Tare reads `SKILL.md`, scans the skill folder read-only (bounded breadth-first inventory, skipping symlinks and Windows directory junctions), and asks an admitted frontier CLI route to:
1. **Abstain honestly (`DECLINED`)** if the skill is pure prose/methodology or has no safe deterministic CLI edit/verify loop.
2. Otherwise emit a pure-data `tare.tools/skill-procedure-spec/1` JSON candidate (including a self-contained `contract_probe`), validate it fail-closed, and test the real CLI inside an isolated temporary directory (zero writes to your projects, up to `--max-attempts 2` self-repair rounds).

Once the dry-run passes (`DERIVED_VERIFIED`, `COMPATIBLE`), adopt it into local storage:
```powershell
tare skills derive-procedure my-tool --adopt
```
This stores the spec locally at `<storage>/serve/skills/procedures/my-tool/<procedure>.json`, binds it to `my-tool`, and records a `VERIFIED` contract receipt pinned to the skill's snapshot, Git HEAD, executable source tree SHA-256, and spec SHA-256.

### Step 3 — Inspect the compiled 6-stage DAG (zero execution)
```powershell
tare workflow analyze --skill my-tool
```
Every skill procedure compiles onto Tare's frozen `tare.tools/workflow-ir/1` and `workflow_reducer.reduce_workflow()` with a fixed, auditable 6-stage topology:

| # | Stage | Owner | Mutating | Purpose |
|---|---|---|---|---|
| 1 | `observe` | Host CLI | No | Inspect target state + optional baseline artifact (`baseline.*` on rev 1, `rev_{rev}_before.*` on rev 2+) |
| 2 | `plan` | Model | No | Produce structured JSON payload (plus optional verification crop rects) — or `escalate` to free editing |
| 3 | `dry_run` | Host CLI | No | Validate payload without modifying the target file (with optional single-file diff confinement) |
| 4 | `apply` | Host CLI | **Yes** | Snapshot target, persist write-ahead `UNKNOWN`, and apply validated payload (requires `--approve-write`) |
| 5 | `verify` | Host CLI | No | Render post-edit artifact/crops and run deterministic check command |
| 6 | `review` | Model | No | Inspect baseline vs. after artifacts + check output; choose `accept`, `refine`, or `escalate` |

For strictly non-mutating inspection/query CLIs (such as offline binary auditors, archive/asset inspectors, or static analyzers), `tare.tools/skill-procedure-spec/1` also supports **`mode: "read_only_investigation"`**, which compiles onto a 4-stage zero-mutation DAG (`observe -> plan -> execute -> review`):
- Requires **zero** write capabilities (`mutating_nodes == []`) and never asks for `--approve-write`.
- Verifies target file SHA-256 immutability before and after `observe` and `execute` (failing closed with `PROCEDURE_READ_ONLY_TARGET_MUTATED` if any byte changes).
- Allows `plan` to either emit a structured read-only query/recipe payload (`{"action":"query", ...}`), return immediately (`{"action":"finish","summary":"..."}`) when `observe` already answered the request, or `escalate`.
- In `contract_probe`, stages `{fixture_file}` (UTF-8 `fixture_content` or binary `fixture_content_base64`) inside a dedicated `input/` directory strictly outside `{work_dir}`, `{payload_file}`, and `{out_file}`, and enforces `expect_unchanged_fixture: true` on every step.

### Step 4 — Preview read-only first, then approve writes
By default, `run-procedure` **fails closed before `apply`** — it runs `observe -> plan -> dry_run`, prints the dry-run preview, leaves your workspace byte-for-byte untouched, and stops with `awaiting_write_approval=true`:

```powershell
tare workflow run-procedure tool.edit/v1 `
  --workspace C:\path\to\project `
  --target path/to/file.ext `
  --param section=main `
  --prompt "Describe the targeted change you want" `
  --run-dir C:\path\to\outside-run-dir `
  --skill my-tool
```

When the preview looks right, resume the exact pinned payload and authorize the write:
```powershell
tare workflow run-procedure tool.edit/v1 `
  --workspace C:\path\to\project `
  --target path/to/file.ext `
  --param section=main `
  --prompt "Describe the targeted change you want" `
  --run-dir C:\path\to\outside-run-dir `
  --skill my-tool `
  --resume --approve-write
```
You can also pass `--approve-write` directly on the first run when you already want single-command execution.

---

## 2. Multimodal review optimization and immutable baselines

Two production behaviors make visual/multimodal CLI procedures fast and reliable across vendor CLIs:

- **Immutable `baseline` artifacts across `refine` rounds:** Revision 1 saves the original target render to `baseline.*`. When `review` asks for `refine`, revision 2+ writes its pre-round capture to `rev_{rev}_before.*` and never overwrites `baseline.*`. Validation rejects any spec whose `rev_filename`, `verify.render.filename`, or `verify.crop.filename` could collide with the baseline filename.
- **Automatic composite sheets for `cli://agy`:** When `turn_engine.see()` receives 2 or more images on `cli://agy`, `_pack_vision_sheet()` packs them into one labeled PNG sheet (`[1] baseline.png`, `[2] rev_1_after.png`, `[3] rev_1_crop_0.png`, ...), preserving crisp pixel edges on small sprites (`<= 256 px`, nearest-neighbor upscale up to 3x) and smooth readability on large images (`> 960 px`, LANCZOS downscale). This turns 4–6 sequential `view_file` turns into **1 turn** and falls back transparently to individual files if Pillow is unavailable.

Non-visual CLI procedures (for example JSON config editors or schema/audio validators without `capture_artifact` or `verify.render`) run through the exact same engine with zero image attachments (`paths=[]`).

---

## 3. When to mechanize vs. when to keep free-agent editing

Procedural skills are not meant to replace free-agent editing everywhere. Use the rule of thumb below:

| Skill / task type | Right mode | Why |
|---|---|---|
| Targeted edits over a local CLI with `inspect`/`--dry`/`apply`/`check` | **Procedural skill (`derive-procedure --adopt`)** | Eliminates shell quoting errors, repeated `--help`/read turns, and forgotten checks while preserving visual/semantic model judgment. |
| Pure prose methodology, code-review checklists, style guides | **Free-agent managed skill (`DECLINED`)** | No local CLI loop exists; `derive-procedure` explicitly returns `DECLINED`. |
| Greenfield creative authoring from scratch (new sprites, new architectures, open code design) | **Free-agent editing (or `escalate` from procedure)** | Structured EditIR/patch payloads cannot express open-ended creation; `plan` and `review` return `{"action":"escalate","reason":"..."}` cleanly without corrupting files. |
| Multi-file refactors or arbitrary branching pipelines | **Native Tare conversation / Work** | Procedural specs deliberately confine mutations to a single target file inside `--workspace`. |

---

## 4. Complete CLI reference

### Deriving and managing local specs (`tare skills`)
```powershell
# Analyze a managed skill and test-probe a candidate spec without saving (dry-run)
tare skills derive-procedure <skill-id> [--route ROUTE] [--max-attempts 2] [--json]

# Export the validated candidate spec to an explicit local path outside managed storage and the repo
tare skills derive-procedure <skill-id> --out C:\temp\candidate.json

# Derive, probe in an isolated temp dir, and adopt into local storage (requires COMPATIBLE probe)
tare skills derive-procedure <skill-id> --adopt [--route ROUTE]

# Static schema check only (no CLI probe; cannot be combined with --adopt)
tare skills derive-procedure <skill-id> --no-probe

# Import an existing pure-data spec JSON into local storage (optionally binding & verifying)
tare skills procedure <skill-id> --import-spec C:\temp\candidate.json [--no-bind] [--verify]

# List locally stored procedure specs (all skills or one skill)
tare skills procedure --list
tare skills procedure <skill-id> --list

# Inspect, bind, unbind, or re-verify a bound procedure against the live skill origin
tare skills procedure <skill-id>
tare skills procedure <skill-id> --bind <procedure-id> [--verify]
tare skills procedure <skill-id> --unbind
tare skills procedure <skill-id> --verify

# Update a managed skill from its live origin and immediately re-probe its bound procedure (0 LLM tokens)
tare skills update <skill-id> --from-origin --verify-procedure
```

### Analyzing, executing, and reconciling (`tare workflow`)
```powershell
# Compile and inspect a procedure DAG without executing anything
tare workflow analyze --skill <skill-id> [--procedure <procedure-id>] [--format text|json]
tare workflow analyze --spec C:\temp\candidate.json [--format text|json]

# Run or resume via a managed skill's locally stored spec
tare workflow run-procedure <procedure-id> `
  --workspace <DIR> --target <REL_PATH> --prompt "<REQUEST>" --run-dir <OUTSIDE_DIR> `
  --skill <SKILL_ID> [--param key=value ...] [--verify-contract] `
  [--route ROUTE] [--max-revisions N] [--approve-write] [--resume] [--format text|json]

# Run directly from an explicit local spec JSON + skill root (runs live contract probe first)
tare workflow run-procedure <procedure-id> `
  --workspace <DIR> --target <REL_PATH> --prompt "<REQUEST>" --run-dir <OUTSIDE_DIR> `
  --spec C:\temp\candidate.json --skill-root C:\path\to\skill `
  [--param key=value ...] [--approve-write] [--resume]

# Explicitly reconcile an interrupted UNKNOWN run (never blind-retried)
tare workflow reconcile-procedure --run-dir <OUTSIDE_DIR> --resolution rollback --approve-write
tare workflow reconcile-procedure --run-dir <OUTSIDE_DIR> --resolution accept_disk
```

---

## 5. Pure-data spec anatomy (`tare.tools/skill-procedure-spec/1`)

A procedure spec is a bounded (`<= 128 KiB`) JSON document containing **zero executable code**. It supports script runners (`node`, `python`, `executable`) as well as Python package CLIs (`python_module` with optional confined skill-local `venv`), both `json_file` and closed-allowlist `cli_flags` (`{payload_flags}`) edit payloads, confined scratch workspaces (`{work_dir}`), and declarative JSON extraction (`extract_json` → `{observed:<var>}`) with up to 2 read-only `observe.followup_commands`:

```json
{
  "schema": "tare.tools/skill-procedure-spec/1",
  "procedure_id": "tool.patch/v1",
  "title": "Structured target edit with dry-run and check",
  "description": "Host-controlled inspect -> dry-run -> apply -> verify loop.",
  "runner": {
    "runtime": "python",
    "entrypoint": "bin/tool.py",
    "runtime_source_dirs": ["bin", "lib"],
    "runtime_source_exts": [".py"]
  },
  "target": {
    "allowed_extensions": [".json"],
    "single_file_diff_header": "Changed files:",
    "single_file_diff_line_pattern": "^\\s+([^:\\r\\n]+):\\d+\\s*$"
  },
  "parameters": {
    "section": { "required": true, "flag_safe": true, "description": "Target section name" }
  },
  "steps": {
    "observe": { "argv": ["inspect", "{target_file}", "--section", "{param:section}"] },
    "plan": {
      "instructions": "Return a JSON patch object under `patch`, or escalate if unsupported.",
      "payload_field": "patch",
      "payload_type": "object",
      "supports_crops": false,
      "supports_allow": false
    },
    "dry_run": {
      "argv": ["apply", "{target_file}", "--section", "{param:section}", "--patch", "{payload_file}", "--dry"],
      "require_unchanged_target": true,
      "verify_single_file_diff": true
    },
    "apply": {
      "argv": ["apply", "{target_file}", "--section", "{param:section}", "--patch", "{payload_file}"]
    },
    "verify": {
      "check": { "argv": ["check", "{target_file}"], "require_zero_for_accept": true }
    },
    "review": { "instructions": "Verify check output and confirm the patch satisfies the request." }
  },
  "contract_probe": {
    "fixture_filename": "probe.json",
    "fixture_content": "{\"section\": \"main\", \"value\": 1}\n",
    "payload_filename": "probe_patch.json",
    "payload_content": "{\"value\": 2}\n",
    "steps": [
      { "name": "inspect", "argv": ["inspect", "{fixture_file}", "--section", "main"], "expect_unchanged_fixture": true },
      { "name": "dry", "argv": ["apply", "{fixture_file}", "--section", "main", "--patch", "{payload_file}", "--dry"], "expect_unchanged_fixture": true, "verify_single_file_diff": true },
      { "name": "apply", "argv": ["apply", "{fixture_file}", "--section", "main", "--patch", "{payload_file}"], "expect_changed_fixture": true },
      { "name": "check", "argv": ["check", "{fixture_file}"], "expect_rc": 0 }
    ]
  }
}
```

---

## 6. Security, durability, and update-drift guarantees

- **No arbitrary code or shell expansion:** Specs are pure JSON validated fail-closed; every CLI step runs with `shell=False` and a closed set of template variables (`{target_file}`, `{payload_file}`, `{artifact_path}`, `{crop_rect}`, `{fixture_file}`, `{out_file}`, and declared `{param:<name>}`).
- **Confinement everywhere:** `runner.entrypoint` must stay inside `skill_root` (no `..`, no symlinks); `--target` must stay inside `--workspace`; `--run-dir` must stay outside `--workspace`; `--out` on `derive-procedure` refuses symlinks/reparse points, `<storage>/serve/skills/`, and the `tare.tools.os` repository root.
- **Prompt-injection defense during derivation:** Model-generated `contract_probe` commands cannot contain literal path separators, `..`, `~`, or Windows drive letters (`C:`) — all probe file paths must come solely from `{fixture_file}`, `{payload_file}`, or `{out_file}` inside the isolated temp directory. Before probing or adopting, Tare also checks that live entrypoint and runtime source SHA-256 digests match the adopted immutable snapshot.
- **Write-ahead `UNKNOWN` durability & explicit reconciliation:** Both `dry_run` and `apply` persist an immutable pre-step snapshot and record `UNKNOWN` **before** spawning the CLI subprocess. If a run is interrupted, `workflow_reducer` halts in `NEEDS_RECONCILIATION` and refuses blind retries until you explicitly call `reconcile-procedure --resolution rollback --approve-write` (which restores even a deleted target file) or `--resolution accept_disk` (allowed only for `apply`).
- **Drift invalidation without manual tracking:**
  - Editing the local spec JSON changes `spec_sha256` and drops status to `UNVERIFIED_AFTER_UPDATE`.
  - Removing a local spec while still bound surfaces `SPEC_MISSING` cleanly without breaking `tare skills managed`.
  - Updating the skill's files/Git HEAD drops status to `UNVERIFIED_AFTER_UPDATE`; editing executable sources mid-run aborts before the next CLI call (`PROCEDURE_RUNTIME_DRIFTED_MID_RUN`).
  - Re-verifying (`tare skills procedure <id> --verify`) costs zero LLM tokens; if the upstream CLI changed its interface (`INCOMPATIBLE`), re-running `tare skills derive-procedure <id> --adopt` synthesizes and verifies an updated local spec on the spot.
- **Scope note:** Probing executes the adopted skill's own already-captured local binary in an isolated temporary directory without an additional OS-level sandbox around the binary itself; trust in third-party skill binaries remains anchored in explicit operator audit (`tare skills scan`) and adoption (`tare skills adopt`).
