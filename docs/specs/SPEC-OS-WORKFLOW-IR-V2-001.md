# SPEC-OS-WORKFLOW-IR-V2-001: Typed Multi-Operator Workflow IR v2 and Durable Engine

- **Status:** ACTIVE (Slice 1 + Slice 2 complete: PR 1 core engine + 4 local operators, PR 2 `media.generate/v1` ComfyUI backend + `tare-node` input upload, PR 3 conversation discovery/proposal + `/workflows` TUI panel)
- **Extends:** [SPEC-OS-WORKFLOW-IR-COMPILER-001](SPEC-OS-WORKFLOW-IR-COMPILER-001.md) (`tare.tools/workflow-ir/1` and `relay/work_sequence.py` remain frozen and unchanged)
- **Target Repository:** `tare.tools.os` (`relay/workflow_ir_v2.py`, `relay/workflow_engine.py`, `relay/workflow_compiler.py`, `relay/media_comfyui.py`, `node/tare_node/comfy_routes.py`, `relay/console_workflows.py`, `relay/conversation_tasks.py`, `relay/conversation_permissions.py`)
- **Version:** 0.2.0
- **Backlog Item:** `workflow-ir-v2-operadores-tipados`

---

## 1. Context & Objective

`tare.tools/workflow-ir/1` (`relay/workflow_ir.py`) intentionally freezes one operator (`work.execute/v1`) so Work sequences over `work-graph.json` remain simple and provable. Real project workflows — combining deterministic zero-token scripts, procedural skills (`pxl`, `tune`, etc.), local GPU media generation (ComfyUI on the shared GPU node), composable human approval/selection gates, and code Works — need a small, typed, closed-catalog IR without inventing an arbitrary DSL or executing model-generated code.

Design boundaries:

1. **Standalone versioned workflow document (`tare.tools/workflow-ir/2`):** lives in a project as `.tare/workflows/<name>.json` (or an explicit JSON path). References `work-graph.json` only when a plan contains `work.execute/v1` nodes.
2. **Closed 5-operator catalog:** `work.execute/v1`, `skill.procedure/v1`, `command.run/v1`, `media.generate/v1`, and `human.gate/v1`. Unknown operators fail closed at compile time.
3. **Reuse proven scheduling semantics:** `relay/workflow_ir_v2.py` adapts the validated DAG to `relay/workflow_reducer.reduce_workflow()` without modifying `workflow_ir.py`, `workflow_reducer.py`, or `work_sequence.py`.
4. **Zero `eval`, zero shell expansion:** deterministic placeholders come from a closed allowlist (`{param:<name>}`, `{artifact:<node>.<name>}`, `{run_dir}`, `{node_dir}`, `{workspace}`, and `{uploaded:<input>}` for `media.generate/v1`). `command.run/v1` runs strictly with `shell=False` and explicit `argv`.
5. **Explicit artifacts and fail-closed write authority:** intermediate artifacts stay confined to `run_dir` (never dirtying Git before approval); workspace writes require both declared `mutating: true` and explicit `--approve-write`.

---

## 2. Interface Contract & Data Structures

### 2.1 Plan Envelope (`tare.tools/workflow-ir/2`)

```json
{
  "schema": "tare.tools/workflow-ir/2",
  "id": "sprite-pipeline",
  "revision": 1,
  "title": "Sprite generation and post-processing",
  "params": {
    "prompt": {"type": "string", "required": true},
    "seed": {"type": "int", "required": false, "default": 42}
  },
  "nodes": [
    {
      "id": "render_base",
      "operator_ref": "command.run/v1",
      "depends_on": [],
      "spec": {
        "runtime": "python",
        "argv": ["scripts/render.py", "--out", "{node_dir}/base.png"],
        "mutating": false,
        "sandbox": false
      },
      "outputs": {
        "base": {"path": "base.png", "scope": "run"}
      }
    }
  ]
}
```

### 2.2 Closed Operator Catalog

| Operator | Purpose | Default Resource Class | Mutates Workspace? |
|---|---|---|---|
| `work.execute/v1` | Existing managed code Work (`work_run` / `work_resume`) | `workspace_write` | Yes (requires `--approve-write`) |
| `skill.procedure/v1` | Agnostic declarative skill procedure (`relay/skill_procedure.py`) | `workspace_write` if `mutating`, else `cpu` | Only when `mutating: true` + `--approve-write` |
| `command.run/v1` | Deterministic zero-token script/tool (`shell=False`, explicit `argv`, optional OS sandbox `sandbox: true\|false`) | `workspace_write` if `mutating`, else `cpu` | Only when `mutating: true` + `--approve-write` |
| `media.generate/v1` | Typed media generation (first backend: `comfyui` via `tare-node` HTTP `/v1/images/inputs` + `/v1/images/jobs`, write-ahead `job_id`, `UNKNOWN` on restart) | `gpu:<gateway>` (`gpu:default` if omitted) | No (downloads confined to `run_dir`) |
| `human.gate/v1` | Composable zero-token human checkpoint (`approve` with optional `--select <choice>`, `decline`, `reconsider`, CAS `request_sha256`) | `wait` | No |

### 2.3 Artifact Flow & Placeholders

- Outputs declare `scope: "run"` (relative to `run_dir/nodes/<node_id>/`) or `scope: "workspace"` (relative to `workspace_root`; requires `mutating: true`).
- `human.gate/v1` with `choices: {<choice_id>: "{artifact:<upstream>.<name>}"}` automatically exposes virtual output `selected` (`{artifact:<gate_id>.selected}`), verified by SHA-256 at approval time.
- `skill.procedure/v1` automatically exposes `target` and `artifact`.
- `media.generate/v1` automatically exposes `image_0` .. `image_<N-1>` (`N = expected_outputs`, default `1`).
- Every `{artifact:<src>.<name>}` reference must name a transitive ancestor in `depends_on` that produces `<name>`; violations fail closed at compile time.

### 2.4 Security & Confinement Boundaries for `command.run/v1`

- Every `command.run/v1` executes with `shell=False`, explicit `argv`, and managed process-tree cleanup (`compute_plane.managed_process.run_process`); unverified process-tree cleanup after timeout or interruption fails closed as `UNKNOWN`.
- `--approve-write` gates nodes declared `mutating: true` (as well as `work.execute/v1`).
- OS-enforced filesystem write confinement for `mutating: false` commands requires `sandbox: true` (failing closed with `WORKFLOW_V2_SANDBOX_UNAVAILABLE` if the OS sandbox is unavailable). With `sandbox: false`, the command runs under the local operator's account trusting the project workflow's `mutating: false` declaration (intended for local toolchains such as `.venv`, Godot CLI, or `ffmpeg` that cannot initialize inside a restricted sandbox).
- Host-managed attempt logs (`stdout.txt`, `stderr.txt`, sandbox scratch) live under `run_dir/host/<node_id>/<attempt_id>`, strictly outside child-writable `node_dir`.

### 2.5 Resource Classes & Disjoint Parallelism

- **Exclusive classes:** `workspace_write` and `gpu:<target>` — at most one node per exclusive class executes at any time.
- **Shared classes:** `cpu` and `wait` — multiple ready `cpu` nodes may run concurrently up to `--max-parallel N` (default `1`), each writing only to its own `run_dir/nodes/<node_id>/`.
- When `max_parallel > 1`, the dispatcher selects a batch greedily from `reduce_workflow()['ready']` in plan order, admitting a candidate only if its resource class does not conflict with any exclusive class already in the batch.

### 2.6 Durability, `UNKNOWN`, and `--retry-node`

- `run_dir` must lie outside `workspace_root` (default `<storage_root>/workflow-runs/<workflow_id>-<hex>/`).
- `workflow_state.json` (`tare.tools/workflow-run/2`) freezes the compiled plan, `workflow_sha256`, validated `params`, and per-node attempts/artifacts under `custody_lock(run_dir)`.
- Write-ahead reservation records `status = "RUNNING"` and `upstream_digests` before spawning any operator. An interrupted `RUNNING` attempt without a finalized receipt is observed as `UNKNOWN` (vetoing all further dispatch until explicit `tare workflow reconcile --node <id> --resolution reset|fail`), except when an underlying durable owner (`work.execute/v1` or `skill.procedure/v1`) reports a concrete `RECOVERABLE`, `WAITING`, or `SUCCEEDED` state.
- `tare workflow retry-node --node <id> [--param k=v]` refuses while any node is `RUNNING` or `UNKNOWN`, refuses fail-closed (`WORKFLOW_V2_RETRY_PARAM_CONFLICT`) if changing a run-level parameter would leave any already-settled node outside the retried subgraph depending on that parameter (directing the operator to start a new run or split parameters per branch), preserves prior attempts in history, resets `<id>` and its transitive downstream dependents to `PENDING`, and leaves unrelated/upstream `SUCCEEDED` nodes untouched.

---

## 3. Verifiable Acceptance Criteria

- **`AC-01` Closed-catalog & static legality:** unknown operators, cycles, missing dependencies, undeclared `{param:...}` or `{artifact:...}`, non-ancestor artifact references, path traversal, and undeclared workspace writes fail closed with `WORKFLOW_V2_*` errors.
- **`AC-02` Frozen `workflow-ir/1` compatibility:** existing `workflow_ir.py`, `workflow_reducer.py`, `work_sequence.py`, and `tare workflow analyze|run-procedure|reconcile-procedure` keep identical contracts.
- **`AC-03` Deterministic `command.run/v1` with write gate & optional sandbox:** runs with `shell=False`, records SHA-256 outputs, blocks `mutating: true` without `--approve-write` before spawning, and supports `sandbox: true` via the OS confinement backend (failing closed if unavailable).
- **`AC-04` Composable `human.gate/v1` with selection & CAS:** pauses at 0 tokens, enforces CAS `request_sha256`, supports `approve --select <choice>` exporting `{artifact:<gate>.selected}` with SHA-256 verification, `decline`, and `reconsider` (invalidating prior tokens), and never auto-executes on answer or status inspection.
- **`AC-05` Downstream-only invalidation (`--retry-node`):** re-running a node with updated params preserves unrelated/upstream `SUCCEEDED` nodes and invalidates only the node and its transitive dependents.
- **`AC-06` Write-ahead `UNKNOWN` and explicit `reconcile`:** an interrupted `RUNNING` attempt becomes `UNKNOWN`, globally vetoes further dispatch (`NEEDS_RECONCILIATION`), and clears only via explicit `reconcile --resolution reset|fail`.
- **`AC-07` Disjoint-resource parallelism (`--max-parallel N`):** independent `cpu`/`gpu:*` nodes run concurrently when `N > 1`, while two `workspace_write` or two identical `gpu:*` nodes never execute concurrently.
- **`AC-08` Local owner composition (`work.execute/v1` and `skill.procedure/v1`):** dispatches and recovers through existing Work and skill-procedure owners without duplicating authority or mutating `TrainExecutionDescriptor`.
- **`AC-09` Media generation (`media.generate/v1`, PR 2):** supports `comfyui` presets, parameterized API JSON workflows, bounded `/v1/images/inputs` upload (`img2img`/ControlNet), write-ahead `job_id` recovery, and `UNKNOWN` on lost backend history.
- **`AC-10` Project discovery & CLI ergonomics:** `tare workflow list` discovers `.tare/workflows/*.json` safely (bounded, symlink-safe), and CLI commands emit both human-readable text and structured JSON receipts.
- **`AC-11` Conversation discovery & revisable proposals (PR 3):** the conversation coordinator exposes read-only `list_workflows` (and `product_help('workflow').available_workflows`) plus consent-gated `propose_workflow`, which validates workflow ID and typed parameters, refuses fail-closed in headless mode, displays an inline revisable modal (`Run workflow` / `Revise proposal` / `Do not run` with safe default focus on `Do not run` and same-turn denial guard), and re-verifies `workflow_sha256` on disk before execution to prevent TOCTOU drift.
- **`AC-12` TUI `/workflows` panel & visual `human.gate/v1` approval (PR 3):** `/workflows` in `tare console` lists discovered `.tare/workflows/*.json` definitions and saved workspace runs (`list_runs`), displays per-node progress and artifact digests, previews image review/choice artifacts via `ImagePreview`, enforces CAS `request_sha256` on `Approve gate` / `Decline gate` / `Reconsider`, and separates `Resume` from explicit `Resume + write` (`allow_write=True`).
