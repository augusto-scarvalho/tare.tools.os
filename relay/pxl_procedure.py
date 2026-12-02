"""Host-controlled declarative PXL scene-edit procedure over the Workflow layer (SKL-04 Slice 1).

Design boundaries:
- Never mutates tare.tools/workflow-ir/1 or creates a parallel SkillRuntime; reuses
  workflow_ir.compile_workflow() for DAG legality and workflow_reducer.reduce_workflow()
  for serial scheduling and global UNKNOWN veto.
- Mechanizes deterministic plumbing only (inspect, file-based edit --dry / edit with
  shell=False, pre-edit snapshots/rollback, quiet shot rendering, check verification, and
  update-time CLI contract probing).
- Leaves spatial/creative planning (plan_ops) and post-render visual critique (review_shot)
  open to the model, with finite revision budgets and a first-class escalate exit to free
  .px.js editing.
- Never duplicates EditIR op schemas or PXL DSL prose inside tare; ops JSON is passed
  through to `pxl edit --dry` as the single source of truth.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

from .workflow_ir import OPERATOR_REF as _WORKFLOW_OPERATOR_REF, compile_workflow
from .workflow_reducer import reduce_workflow

PROCEDURE_ID = 'pxl.scene_edit/v1'
SUPPORTED_PROCEDURES = (PROCEDURE_ID,)

RECIPE_SCHEMA = 'tare.tools/procedure-recipe/1'
COMPILED_SCHEMA = 'tare.tools/compiled-procedure/1'
RUN_SCHEMA = 'tare.tools/pxl-procedure-run/1'
RECEIPT_SCHEMA = 'tare.tools/pxl-procedure-receipt/1'
PROBE_SCHEMA = 'tare.tools/procedure-contract-probe/1'

CONTRACT_STATUSES = (
    'UNVERIFIED',
    'VERIFIED',
    'UNVERIFIED_AFTER_UPDATE',
    'INCOMPATIBLE',
)

DEFAULT_MAX_REVISIONS = 3
MIN_REVISIONS = 1
MAX_REVISIONS = 5
MAX_OPS_PER_BATCH = 64
MAX_OPS_JSON_BYTES = 64 * 1024
MAX_CROPS_PER_REVISION = 4
MAX_CMD_OUTPUT_BYTES = 32 * 1024
DEFAULT_CMD_TIMEOUT_S = 60.0
PNG_MAGIC = b'\x89PNG\r\n\x1a\n'

_CONTRACT_FIELDS = (
    'kind',
    'model_calls',
    'mutating',
    'inputs',
    'outputs',
    'capabilities',
    'effects',
    'obligations',
    'authority_required',
)
_NODE_FIELDS = {'id', 'operator_ref', 'depends_on', *_CONTRACT_FIELDS}
_PLAN_FIELDS = {'schema', 'procedure_id', 'revision', 'budgets', 'nodes'}
_BUDGET_FIELDS = {'max_revisions', 'max_model_calls'}

# Fixed declarative node catalog for pxl.scene_edit/v1.
# Deterministic steps strictly declare model_calls=0; creative/visual steps declare model_calls=1.
_CATALOG = {
    'pxl.inspect/v1': (
        'deterministic',
        0,
        False,
        ('procedure.input',),
        ('scene.inspect', 'scene.baseline_shot'),
        ('pxl.cli.read', 'workspace.read'),
        ('pxl.read', 'workspace.read', 'procedure-evidence.write'),
        ('confined-target', 'zero-model-calls'),
        (),
    ),
    'pxl.plan_ops/v1': (
        'model',
        1,
        False,
        ('scene.inspect', 'scene.baseline_shot'),
        ('edit.proposal',),
        ('model.plan_ops',),
        ('provider.invoke', 'procedure-evidence.write'),
        ('structured-proposal-or-escalate',),
        (),
    ),
    'pxl.edit_dry/v1': (
        'deterministic',
        0,
        False,
        ('edit.proposal',),
        ('edit.dry_report',),
        ('pxl.cli.read', 'workspace.read'),
        ('pxl.read', 'workspace.read', 'procedure-evidence.write'),
        ('file-based-ops-no-shell', 'zero-model-calls'),
        (),
    ),
    'pxl.edit_apply/v1': (
        'deterministic',
        0,
        True,
        ('edit.proposal', 'edit.dry_report'),
        ('workspace.snapshot', 'scene.edited'),
        ('pxl.cli.edit', 'workspace.snapshot', 'workspace.write'),
        ('workspace.snapshot', 'workspace.write', 'pxl.edit', 'procedure-evidence.write'),
        ('pre-edit-snapshot', 'unknown-vetoes-blind-retry', 'zero-model-calls'),
        ('workspace-edit-approved',),
    ),
    'pxl.render_check/v1': (
        'deterministic',
        0,
        False,
        ('scene.edited',),
        ('scene.after_shot', 'scene.check_report'),
        ('pxl.cli.read', 'workspace.read'),
        ('pxl.read', 'workspace.read', 'procedure-evidence.write'),
        ('quiet-explicit-shot', 'check-executed', 'zero-model-calls'),
        (),
    ),
    'pxl.review_shot/v1': (
        'model',
        1,
        False,
        ('scene.after_shot', 'scene.check_report', 'edit.dry_report'),
        ('review.verdict',),
        ('model.review_shot',),
        ('provider.invoke', 'procedure-evidence.write'),
        ('visual-review-or-escalate',),
        (),
    ),
}

_NODE_ID_BY_OP = {
    'pxl.inspect/v1': 'inspect',
    'pxl.plan_ops/v1': 'plan_ops',
    'pxl.edit_dry/v1': 'dry_run',
    'pxl.edit_apply/v1': 'apply_edit',
    'pxl.render_check/v1': 'render_and_check',
    'pxl.review_shot/v1': 'review_shot',
}

# Tiny self-contained fixture for deterministic CLI contract probing (zero external includes).
_CONTRACT_PROBE_FIXTURE = (
    'pal({ k: "#111111", g: "#44aa66", b: "#223344" })\n'
    'sprite("dot", `\n'
    '  gg\n'
    '  gg`)\n'
    'scene("probe_scene", { w: 16, h: 16, bg: "b" },\n'
    '  layer("main", stamp("dot", 4, 4)),\n'
    ')\n'
)
_CONTRACT_PROBE_OPS = [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


_RUNTIME_SOURCE_EXTS = frozenset({'.js', '.mjs', '.cjs', '.ts'})


def _runtime_tree_fingerprint(skill_root: Path | str) -> str:
    """Deterministic SHA-256 fingerprint over executable JS/TS files under bin/, src/, dist/."""
    root = Path(skill_root).resolve()
    h = hashlib.sha256()
    count = 0
    for sub in ('bin', 'src', 'dist'):
        base = root / sub
        if not base.is_dir():
            continue
        files = sorted(
            p for p in base.rglob('*')
            if p.is_file() and p.suffix.lower() in _RUNTIME_SOURCE_EXTS and 'node_modules' not in p.parts
        )
        for p in files:
            rel = p.relative_to(root).as_posix()
            h.update(rel.encode('utf-8'))
            h.update(b'\0')
            h.update(p.read_bytes())
            h.update(b'\0')
            count += 1
    h.update(f'count={count}'.encode('ascii'))
    return h.hexdigest()


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f'.tmp.{os.getpid()}')
    data = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True).encode('utf-8')
    with open(tmp, 'wb') as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f'.tmp.{os.getpid()}')
    with open(tmp, 'wb') as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _bound_text(text: str | None, limit: int = MAX_CMD_OUTPUT_BYTES) -> str:
    if not text:
        return ''
    raw = text.encode('utf-8', errors='replace')
    if len(raw) <= limit:
        return text
    head = raw[: limit // 2].decode('utf-8', errors='ignore')
    tail = raw[-(limit // 2) :].decode('utf-8', errors='ignore')
    return f'{head}\n...[truncated {len(raw) - limit} bytes]...\n{tail}'


def _contract(operator: str) -> dict:
    return dict(zip(_CONTRACT_FIELDS, _CATALOG[operator]))


def _validate_int_range(value, name: str, lo: int, hi: int) -> int:
    if type(value) is not int or value < lo or value > hi:
        raise ValueError(f'PROCEDURE_{name}_INVALID')
    return value


def _bounds(values, name: str) -> set[str]:
    if (
        not isinstance(values, Collection)
        or isinstance(values, (str, bytes, bytearray, Mapping))
        or any(not isinstance(v, str) or not v.strip() for v in values)
    ):
        raise ValueError('PROCEDURE_' + name + '_INVALID')
    return set(values)


def procedure_capabilities() -> list[str]:
    """Static capabilities potentially required by pxl.scene_edit/v1 (not permission grants)."""
    return sorted({cap for op in _CATALOG for cap in _contract(op)['capabilities']})


def procedure_effects() -> list[str]:
    """Static effects potentially performed by pxl.scene_edit/v1 (not authorization grants)."""
    return sorted({eff for op in _CATALOG for eff in _contract(op)['effects']})


def procedure_recipe(
    procedure_id: str = PROCEDURE_ID,
    *,
    revision: int = 1,
    max_revisions: int = DEFAULT_MAX_REVISIONS,
) -> dict:
    """Return fresh pure JSON data for the declarative pxl.scene_edit/v1 procedure recipe."""
    if procedure_id != PROCEDURE_ID:
        raise ValueError(f'PROCEDURE_UNSUPPORTED: {procedure_id}')
    _validate_int_range(revision, 'REVISION', 1, 10_000)
    _validate_int_range(max_revisions, 'MAX_REVISIONS', MIN_REVISIONS, MAX_REVISIONS)
    nodes = []
    for op in _CATALOG:
        c = _contract(op)
        nid = _NODE_ID_BY_OP[op]
        nodes.append(
            {
                'id': nid,
                'operator_ref': op,
                'depends_on': [nodes[-1]['id']] if nodes else [],
                'kind': c['kind'],
                'model_calls': c['model_calls'],
                'mutating': c['mutating'],
                'inputs': list(c['inputs']),
                'outputs': list(c['outputs']),
                'capabilities': list(c['capabilities']),
                'effects': list(c['effects']),
                'obligations': list(c['obligations']),
                'authority_required': list(c['authority_required']),
            }
        )
    return {
        'schema': RECIPE_SCHEMA,
        'procedure_id': PROCEDURE_ID,
        'revision': revision,
        'budgets': {
            'max_revisions': max_revisions,
            'max_model_calls': max_revisions * 2,
        },
        'nodes': nodes,
    }


def compile_procedure(plan: dict, *, capabilities, allowed_effects) -> dict:
    """Pure static compiler for declarative procedure recipes; never executes effects.

    Reuses workflow_ir.compile_workflow() for canonical DAG legality (IDs, missing refs,
    cycles) without mutating tare.tools/workflow-ir/1 or introducing a second DAG engine.
    """
    available = _bounds(capabilities, 'CAPABILITIES')
    allowed = _bounds(allowed_effects, 'ALLOWED_EFFECTS')
    if not isinstance(plan, dict) or set(plan) != _PLAN_FIELDS:
        raise ValueError('PROCEDURE_PLAN_FIELDS_INVALID')
    if plan['schema'] != RECIPE_SCHEMA:
        raise ValueError('PROCEDURE_SCHEMA_UNSUPPORTED')
    if plan['procedure_id'] != PROCEDURE_ID:
        raise ValueError('PROCEDURE_UNSUPPORTED')
    _validate_int_range(plan['revision'], 'REVISION', 1, 10_000)

    budgets = plan['budgets']
    if not isinstance(budgets, dict) or set(budgets) != _BUDGET_FIELDS:
        raise ValueError('PROCEDURE_BUDGETS_INVALID')
    max_revisions = _validate_int_range(budgets['max_revisions'], 'MAX_REVISIONS', MIN_REVISIONS, MAX_REVISIONS)
    max_model_calls = _validate_int_range(budgets['max_model_calls'], 'MAX_MODEL_CALLS', 2, MAX_REVISIONS * 2)
    if max_model_calls < max_revisions * 2:
        raise ValueError('PROCEDURE_BUDGET_UNDERPROVISIONED')

    nodes = plan['nodes']
    if not isinstance(nodes, list):
        raise ValueError('PROCEDURE_NODES_INVALID')

    phases: dict[str, dict] = {}
    adapted = []
    for node in nodes:
        if not isinstance(node, dict) or set(node) != _NODE_FIELDS:
            raise ValueError('PROCEDURE_NODE_FIELDS_INVALID')
        op = node['operator_ref']
        if not isinstance(op, str) or op not in _CATALOG:
            raise ValueError('PROCEDURE_UNSUPPORTED_OPERATOR')
        if op in phases:
            raise ValueError('PROCEDURE_DUPLICATE_PHASE')
        expected = _contract(op)
        if node['kind'] != expected['kind']:
            raise ValueError('PROCEDURE_KIND_CONTRACT_MISMATCH')
        if type(node['model_calls']) is not int or node['model_calls'] != expected['model_calls']:
            raise ValueError('PROCEDURE_MODEL_CALLS_CONTRACT_MISMATCH')
        if node['kind'] == 'deterministic' and node['model_calls'] != 0:
            raise ValueError('PROCEDURE_DETERMINISTIC_MODEL_CALL_FORBIDDEN')
        if type(node['mutating']) is not bool or node['mutating'] != expected['mutating']:
            raise ValueError('PROCEDURE_MUTATING_CONTRACT_MISMATCH')
        for field in ('inputs', 'outputs', 'capabilities', 'effects', 'obligations', 'authority_required'):
            vals = node[field]
            if (
                not isinstance(vals, list)
                or any(not isinstance(v, str) or not v.strip() for v in vals)
                or len(vals) != len(set(vals))
            ):
                raise ValueError('PROCEDURE_' + field.upper() + '_INVALID')
            if set(vals) != set(expected[field]):
                raise ValueError('PROCEDURE_' + field.upper() + '_CONTRACT_MISMATCH')
        phases[op] = node
        adapted.append({'id': node['id'], 'operator_ref': _WORKFLOW_OPERATOR_REF, 'depends_on': node['depends_on']})

    # Delegate canonical DAG legality (duplicate IDs, missing refs, cycle detection) to frozen workflow_ir.
    workflow_plan = compile_workflow(adapted, revision=plan['revision'])

    if set(phases) != set(_CATALOG):
        raise ValueError('PROCEDURE_PHASES_REQUIRED')
    ordered = [phases[op] for op in _CATALOG]
    positions = {node['id']: idx for idx, node in enumerate(ordered)}
    ancestors: dict[str, set[str]] = {}
    producers: dict[str, str] = {}
    previous = None
    for idx, node in enumerate(ordered):
        deps = node['depends_on']
        if any(positions[dep] >= idx for dep in deps):
            raise ValueError('PROCEDURE_PHASE_ORDER_INVALID')
        reachable = set(deps)
        for dep in deps:
            reachable.update(ancestors[dep])
        if previous is not None and previous not in reachable:
            raise ValueError('PROCEDURE_PHASE_ORDER_INVALID')
        for artifact in node['inputs']:
            if artifact == 'procedure.input':
                continue
            if producers.get(artifact) not in reachable:
                raise ValueError('PROCEDURE_INPUT_UNAVAILABLE: ' + artifact)
        for artifact in node['outputs']:
            producers[artifact] = node['id']
        if not set(node['capabilities']) <= available:
            raise ValueError('PROCEDURE_CAPABILITY_MISSING: ' + node['id'])
        if not set(node['effects']) <= allowed:
            raise ValueError('PROCEDURE_EFFECT_NOT_ALLOWED: ' + node['id'])
        ancestors[node['id']] = reachable
        previous = node['id']

    # Reorder workflow_plan nodes to match canonical topological order for deterministic reducer stepping.
    canonical_workflow = compile_workflow(
        [{'id': n['id'], 'operator_ref': _WORKFLOW_OPERATOR_REF, 'depends_on': list(n['depends_on'])} for n in ordered],
        revision=workflow_plan['revision'],
    )
    return {
        'schema': COMPILED_SCHEMA,
        'procedure_id': PROCEDURE_ID,
        'revision': plan['revision'],
        'budgets': {'max_revisions': max_revisions, 'max_model_calls': max_model_calls},
        'workflow_plan': canonical_workflow,
        'nodes': deepcopy(ordered),
        'deterministic_nodes': [n['id'] for n in ordered if n['kind'] == 'deterministic'],
        'model_nodes': [n['id'] for n in ordered if n['kind'] == 'model'],
        'obligations': sorted({v for n in ordered for v in n['obligations']}),
        'effects': sorted({v for n in ordered for v in n['effects']}),
        'authority_required': sorted({v for n in ordered for v in n['authority_required']}),
    }


def render_compiled_procedure(compiled: dict) -> str:
    """Render a validated compiled procedure as dependency-free plain text."""
    if not isinstance(compiled, dict) or compiled.get('schema') != COMPILED_SCHEMA:
        raise ValueError('PROCEDURE_COMPILED_INVALID')
    lines = [
        f"Procedure recipe (analysis): {compiled['procedure_id']} (rev {compiled['revision']})",
        f"Budgets: max_revisions={compiled['budgets']['max_revisions']}, max_model_calls={compiled['budgets']['max_model_calls']}",
    ]
    for idx, node in enumerate(compiled['nodes'], 1):
        mode = 'host/deterministic (0 model calls)' if node['kind'] == 'deterministic' else 'model (creative/visual)'
        mut = ' [mutating]' if node['mutating'] else ''
        lines.append(f"  {idx}. {node['id']} ({node['operator_ref']}) — {mode}{mut}")
    for field in ('obligations', 'effects', 'authority_required'):
        lines.append(
            field.replace('_', ' ').capitalize() + ': ' + (', '.join(compiled[field]) or 'none')
        )
    lines.append('Analysis only; execution enforces effect authorization, snapshots, and workflow_reducer UNKNOWN veto.')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Path confinement & subprocess boundary (no shell quoting, no symlink escapes)
# ---------------------------------------------------------------------------


def _is_link_or_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))


def _resolve_confined_file(workspace_root: Path, target: Path | str) -> tuple[Path, str]:
    """Confine a target art file strictly inside workspace_root without following symlinks."""
    root = Path(workspace_root).resolve()
    if not root.is_dir():
        raise ValueError('PROCEDURE_WORKSPACE_MISSING')
    raw = Path(target)
    if '..' in raw.parts:
        raise ValueError('PROCEDURE_TARGET_ESCAPES_WORKSPACE')
    candidate = raw if raw.is_absolute() else (root / raw)
    # Check every path component inside root for symlinks/reparse points before resolving.
    try:
        rel_parts = candidate.relative_to(root).parts
    except ValueError:
        try:
            rel_parts = candidate.resolve().relative_to(root).parts
        except ValueError as exc:
            raise ValueError('PROCEDURE_TARGET_ESCAPES_WORKSPACE') from exc
    cur = root
    for part in rel_parts:
        cur = cur / part
        if _is_link_or_reparse(cur):
            raise ValueError('PROCEDURE_TARGET_SYMLINK_FORBIDDEN')
    resolved = cur.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError('PROCEDURE_TARGET_MISSING_OR_OUTSIDE_WORKSPACE')
    return resolved, resolved.relative_to(root).as_posix()


def _resolve_pxl_entrypoint(skill_root: Path | str) -> Path:
    """Resolve <skill_root>/bin/pxl.js safely inside skill_root without following escaping symlinks."""
    root = Path(skill_root)
    if not root.is_dir():
        raise ValueError('PROCEDURE_SKILL_ROOT_MISSING')
    resolved_root = root.resolve()
    cur = resolved_root
    for part in ('bin', 'pxl.js'):
        cur = cur / part
        if _is_link_or_reparse(cur):
            raise ValueError('PROCEDURE_ENTRYPOINT_SYMLINK_FORBIDDEN')
    entry = cur.resolve()
    if not entry.is_relative_to(resolved_root) or not entry.is_file():
        raise ValueError('PROCEDURE_PXL_ENTRYPOINT_MISSING')
    return entry


def _resolve_runner_prefix(
    skill_root: Path | str,
    *,
    node_bin: str | None = None,
    runner_cmd: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    entry = _resolve_pxl_entrypoint(skill_root)
    if runner_cmd is not None:
        cmd = [str(part) for part in runner_cmd]
        if not cmd:
            raise ValueError('PROCEDURE_RUNNER_CMD_INVALID')
        return [*cmd, str(entry)]
    exe = node_bin or shutil.which('node')
    if not exe:
        raise ValueError('PROCEDURE_NODE_UNAVAILABLE')
    return [exe, str(entry)]


_SOURCE_HEADER_RE = re.compile(r'^\s{2}([^:\r\n]+):(\d+)\s*$')
_EDIT_LOC_RE = re.compile(r'^edit:\s+.+\(([^()\r\n]+):(\d+)\)\s*$')


def _verify_single_file_dry_diff(dry_stdout: str, target_path: Path, target_text: str) -> str | None:
    """Verify `pxl edit --dry` only edits `target_path` itself (never included/outside files).

    Returns `None` when proven single-file confined, or a concrete refusal reason string.
    """
    if '...[truncated ' in dry_stdout:
        return 'PROCEDURE_DRY_RUN_OUTPUT_TRUNCATED: cannot verify single-file confinement on truncated dry-run output'
    lines = dry_stdout.splitlines()
    target_name = target_path.name
    # Check any `edit: ... (<file>:<line>)` summary lines first.
    for ln in lines:
        m = _EDIT_LOC_RE.match(ln)
        if m:
            cited = m.group(1).strip()
            if cited != target_name or '/' in cited or '\\' in cited:
                return f'PROCEDURE_CROSS_FILE_EDIT_FORBIDDEN: dry-run targets {cited!r} instead of {target_name!r}'

    # Locate the mandatory `source (- now, + after):` diff block emitted by `pxl edit --dry`.
    start_idx = None
    for idx, ln in enumerate(lines):
        if ln.strip() == 'source (- now, + after):':
            start_idx = idx + 1
            break
    if start_idx is None:
        return 'PROCEDURE_DRY_RUN_SOURCE_DIFF_MISSING: dry-run omitted source (- now, + after) block'

    headers: list[str] = []
    removed_lines: list[str] = []
    for ln in lines[start_idx:]:
        if ln.startswith('CHANGES') or ln.startswith('dry:') or ln.startswith('edit:'):
            break
        m = _SOURCE_HEADER_RE.match(ln)
        if m:
            headers.append(m.group(1).strip())
        elif ln.startswith('  - '):
            removed_lines.append(ln[4:])

    if not headers:
        return 'PROCEDURE_DRY_RUN_SOURCE_DIFF_MISSING: no file header in source diff'
    for cited in headers:
        if cited != target_name or '/' in cited or '\\' in cited:
            return f'PROCEDURE_CROSS_FILE_EDIT_FORBIDDEN: dry-run would write {cited!r} instead of {target_name!r}'

    # Confirm removed lines actually exist in target_path (catches same-basename included files).
    target_lines = set(target_text.splitlines())
    for rem in removed_lines:
        if rem not in target_lines:
            return f'PROCEDURE_CROSS_FILE_EDIT_FORBIDDEN: dry-run diff line not found in {target_name!r}'
    return None


def _run_pxl_cmd(
    prefix: list[str],
    args: list[str],
    *,
    cwd: Path,
    timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
) -> dict:
    """Execute pxl CLI directly via argv (shell=False, PXL_CACHE=0) with bounded output."""
    env = dict(os.environ, PXL_CACHE='0')
    t0 = time.monotonic()
    proc = subprocess.run(
        [*prefix, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout_s,
        shell=False,
    )
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return {
        'returncode': proc.returncode,
        'stdout': _bound_text(proc.stdout),
        'stderr': _bound_text(proc.stderr),
        'duration_ms': elapsed_ms,
    }


# ---------------------------------------------------------------------------
# Deterministic CLI contract probe & inert update-drift status evaluation
# ---------------------------------------------------------------------------


def evaluate_contract_status(
    *,
    origin_git_head: str | None,
    snapshot_id: str | None,
    verification: dict | None,
) -> str:
    """Pure, inert status check comparing current skill revision against recorded probe receipt."""
    if not isinstance(verification, dict) or not verification.get('status'):
        return 'UNVERIFIED'
    rec_head = verification.get('origin_git_head')
    rec_snap = verification.get('snapshot_id')
    head_changed = bool(origin_git_head and rec_head and origin_git_head != rec_head)
    head_appeared_or_lost = (origin_git_head is None) != (rec_head is None)
    snap_changed = bool(snapshot_id and rec_snap and snapshot_id != rec_snap)
    if head_changed or head_appeared_or_lost or snap_changed:
        return 'UNVERIFIED_AFTER_UPDATE'
    if verification.get('status') == 'COMPATIBLE':
        return 'VERIFIED'
    return 'INCOMPATIBLE'


def probe_pxl_contract(
    skill_root: Path | str,
    *,
    origin_git_head: str | None = None,
    snapshot_id: str | None = None,
    node_bin: str | None = None,
    runner_cmd: list[str] | tuple[str, ...] | None = None,
    timeout_s: float = 30.0,
) -> dict:
    """Run the 5-step deterministic CLI contract probe in an isolated temporary directory.

    Zero LLM calls, never touches project files. Detects breaking CLI changes in
    `inspect`, `edit --dry`, `edit`, `shot --out --quiet`, and `check`.
    """
    steps: list[dict] = []
    failed_step: str | None = None
    failure_detail = ''
    try:
        prefix = _resolve_runner_prefix(skill_root, node_bin=node_bin, runner_cmd=runner_cmd)
    except ValueError as exc:
        return {
            'schema': PROBE_SCHEMA,
            'procedure_id': PROCEDURE_ID,
            'status': 'INCOMPATIBLE',
            'origin_path': str(Path(skill_root)),
            'origin_git_head': origin_git_head,
            'snapshot_id': snapshot_id,
            'runtime_tree_sha256': None,
            'verified_at': _now_iso(),
            'failed_step': 'entrypoint',
            'detail': str(exc),
            'steps_passed': 0,
            'steps_total': 5,
            'steps': [],
        }

    runtime_tree_sha = _runtime_tree_fingerprint(skill_root)

    with tempfile.TemporaryDirectory(prefix='tare-pxl-probe-') as tmp_str:
        tmp = Path(tmp_str)
        fixture = tmp / 'probe.px.js'
        ops_file = tmp / 'ops.json'
        shot_png = tmp / 'probe.png'
        fixture.write_text(_CONTRACT_PROBE_FIXTURE, encoding='utf-8')
        ops_file.write_text(json.dumps(_CONTRACT_PROBE_OPS), encoding='utf-8')
        before_sha = _sha256_file(fixture)

        def record(name: str, ok: bool, rc: int | None, duration_ms: int, detail: str) -> None:
            nonlocal failed_step, failure_detail
            steps.append({'name': name, 'ok': ok, 'returncode': rc, 'duration_ms': duration_ms, 'detail': detail[:400]})
            if not ok and failed_step is None:
                failed_step = name
                failure_detail = detail[:400]

        def run_step(name: str, args: list[str], check_fn: Callable[[dict], tuple[bool, str]]) -> bool:
            try:
                res = _run_pxl_cmd(prefix, args, cwd=tmp, timeout_s=timeout_s)
            except (OSError, subprocess.SubprocessError) as exc:
                record(name, False, None, 0, str(exc))
                return False
            ok, detail = check_fn(res)
            record(name, ok, res['returncode'], res['duration_ms'], detail)
            return ok

        # 1. inspect
        run_step(
            'inspect',
            ['inspect', str(fixture), 'probe_scene'],
            lambda r: (
                r['returncode'] == 0 and 'dot' in r['stdout'],
                'listed target dot' if (r['returncode'] == 0 and 'dot' in r['stdout']) else (r['stderr'] or r['stdout'] or f"rc={r['returncode']}"),
            ),
        )

        # 2. edit --dry (must exit 0, print single-file source diff, and leave fixture byte-identical)
        if failed_step is None:
            fixture_text = fixture.read_text(encoding='utf-8')
            run_step(
                'edit_dry',
                ['edit', str(fixture), 'probe_scene', str(ops_file), '--dry'],
                lambda r: (
                    r['returncode'] == 0
                    and _sha256_file(fixture) == before_sha
                    and _verify_single_file_dry_diff(r['stdout'], fixture, fixture_text) is None,
                    'dry-run passed with single-file diff and without mutating fixture'
                    if (
                        r['returncode'] == 0
                        and _sha256_file(fixture) == before_sha
                        and _verify_single_file_dry_diff(r['stdout'], fixture, fixture_text) is None
                    )
                    else (
                        'dry-run mutated fixture bytes'
                        if r['returncode'] == 0 and _sha256_file(fixture) != before_sha
                        else (
                            _verify_single_file_dry_diff(r['stdout'], fixture, fixture_text)
                            or r['stderr']
                            or r['stdout']
                            or f"rc={r['returncode']}"
                        )
                    ),
                ),
            )

        # 3. edit apply (must exit 0 and update fixture bytes)
        if failed_step is None:
            run_step(
                'edit_apply',
                ['edit', str(fixture), 'probe_scene', str(ops_file)],
                lambda r: (
                    r['returncode'] == 0 and _sha256_file(fixture) != before_sha,
                    'applied file-based edit JSON cleanly'
                    if (r['returncode'] == 0 and _sha256_file(fixture) != before_sha)
                    else (
                        'edit exited 0 without modifying fixture'
                        if r['returncode'] == 0
                        else (r['stderr'] or r['stdout'] or f"rc={r['returncode']}")
                    ),
                ),
            )

        # 4. shot --out <png> --quiet (must exit 0 and emit valid PNG header)
        if failed_step is None:
            run_step(
                'shot_quiet',
                ['shot', str(fixture), 'probe_scene', '--out', str(shot_png), '--quiet'],
                lambda r: (
                    r['returncode'] == 0 and shot_png.is_file() and shot_png.read_bytes()[:8] == PNG_MAGIC,
                    'wrote valid PNG via explicit --out --quiet'
                    if (r['returncode'] == 0 and shot_png.is_file() and shot_png.read_bytes()[:8] == PNG_MAGIC)
                    else (
                        'shot exited 0 without writing valid PNG to --out'
                        if r['returncode'] == 0
                        else (r['stderr'] or r['stdout'] or f"rc={r['returncode']}")
                    ),
                ),
            )

        # 5. check
        if failed_step is None:
            run_step(
                'check',
                ['check', str(fixture)],
                lambda r: (
                    r['returncode'] == 0,
                    'check passed with 0 warnings'
                    if r['returncode'] == 0
                    else (r['stderr'] or r['stdout'] or f"rc={r['returncode']}"),
                ),
            )

    passed = sum(1 for s in steps if s['ok'])
    return {
        'schema': PROBE_SCHEMA,
        'procedure_id': PROCEDURE_ID,
        'status': 'COMPATIBLE' if failed_step is None and passed == 5 else 'INCOMPATIBLE',
        'origin_path': str(Path(skill_root).resolve()),
        'origin_git_head': origin_git_head,
        'snapshot_id': snapshot_id,
        'runtime_tree_sha256': runtime_tree_sha,
        'verified_at': _now_iso(),
        'failed_step': failed_step,
        'detail': 'all 5 CLI contract checks passed' if failed_step is None else failure_detail,
        'steps_passed': passed,
        'steps_total': 5,
        'steps': steps,
    }


# ---------------------------------------------------------------------------
# Proposal / verdict validation (pass-through for EditIR ops — zero schema duplication)
# ---------------------------------------------------------------------------


def _validate_proposal(proposal: dict) -> dict:
    if not isinstance(proposal, dict):
        raise ValueError('PROCEDURE_PROPOSAL_INVALID')
    action = proposal.get('action')
    if action == 'escalate':
        reason = proposal.get('reason')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('PROCEDURE_ESCALATE_REASON_REQUIRED')
        return {'action': 'escalate', 'reason': reason.strip()[:500]}
    if action != 'edit':
        raise ValueError('PROCEDURE_PROPOSAL_ACTION_INVALID')
    ops = proposal.get('ops')
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPS_PER_BATCH:
        raise ValueError('PROCEDURE_OPS_INVALID')
    if any(not isinstance(op, dict) or not op for op in ops):
        raise ValueError('PROCEDURE_OPS_ITEMS_INVALID')
    encoded = json.dumps(ops, ensure_ascii=False).encode('utf-8')
    if len(encoded) > MAX_OPS_JSON_BYTES:
        raise ValueError('PROCEDURE_OPS_TOO_LARGE')

    crops: list[list[int]] = []
    raw_crops = proposal.get('crops') or []
    if not isinstance(raw_crops, list) or len(raw_crops) > MAX_CROPS_PER_REVISION:
        raise ValueError('PROCEDURE_CROPS_INVALID')
    for crop in raw_crops:
        if (
            not isinstance(crop, (list, tuple))
            or len(crop) != 4
            or any(type(v) is not int for v in crop)
            or crop[0] < 0
            or crop[1] < 0
            or crop[2] <= 0
            or crop[3] <= 0
        ):
            raise ValueError('PROCEDURE_CROP_RECT_INVALID')
        crops.append(list(crop))

    allow_ids: list[str] = []
    raw_allow = proposal.get('allow') or []
    if not isinstance(raw_allow, list) or len(raw_allow) > 32:
        raise ValueError('PROCEDURE_ALLOW_IDS_INVALID')
    for item in raw_allow:
        if (
            not isinstance(item, str)
            or not item.strip()
            or item.startswith('-')
            or any(ch in item for ch in ('\r', '\n', '\x00', ','))
        ):
            raise ValueError('PROCEDURE_ALLOW_ID_INVALID')
        allow_ids.append(item.strip())

    rationale = proposal.get('rationale', '')
    if not isinstance(rationale, str):
        raise ValueError('PROCEDURE_RATIONALE_INVALID')
    return {
        'action': 'edit',
        'ops': deepcopy(ops),
        'crops': crops,
        'allow': allow_ids,
        'rationale': rationale.strip()[:800],
    }


def _validate_review_verdict(verdict: dict, *, check_rc: int) -> dict:
    if not isinstance(verdict, dict):
        raise ValueError('PROCEDURE_VERDICT_INVALID')
    action = verdict.get('action')
    if action == 'accept':
        allow_warn = bool(verdict.get('accept_with_warnings', False))
        if check_rc != 0 and not allow_warn:
            raise ValueError('PROCEDURE_ACCEPT_REFUSED_CHECK_WARNINGS')
        summary = verdict.get('summary', '')
        if not isinstance(summary, str):
            raise ValueError('PROCEDURE_SUMMARY_INVALID')
        return {'action': 'accept', 'summary': summary.strip()[:1000], 'accept_with_warnings': allow_warn}
    if action == 'refine':
        feedback = verdict.get('feedback')
        if not isinstance(feedback, str) or not feedback.strip():
            raise ValueError('PROCEDURE_REFINE_FEEDBACK_REQUIRED')
        return {
            'action': 'refine',
            'feedback': feedback.strip()[:1000],
            'rollback_before_refine': bool(verdict.get('rollback_before_refine', False)),
        }
    if action == 'escalate':
        reason = verdict.get('reason')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('PROCEDURE_ESCALATE_REASON_REQUIRED')
        return {
            'action': 'escalate',
            'reason': reason.strip()[:500],
            'keep_edits': bool(verdict.get('keep_edits', True)),
        }
    raise ValueError('PROCEDURE_VERDICT_ACTION_INVALID')


# ---------------------------------------------------------------------------
# Durable host executor driven by workflow_reducer.reduce_workflow()
# ---------------------------------------------------------------------------


def _fresh_observations(compiled: dict, *, allow_write: bool) -> dict[str, dict]:
    obs: dict[str, dict] = {}
    for node in compiled['nodes']:
        nid = node['id']
        if node['mutating'] and not allow_write:
            obs[nid] = {'state': 'PENDING', 'ready': False, 'reason': 'workspace-edit-approved required'}
        else:
            obs[nid] = {'state': 'PENDING', 'ready': True}
    return obs


def _save_state(run_dir: Path, state: dict) -> None:
    _atomic_write_json(run_dir / 'procedure_state.json', state)


def load_procedure_state(run_dir: Path | str) -> dict:
    path = Path(run_dir).resolve() / 'procedure_state.json'
    if not path.is_file():
        raise ValueError('PROCEDURE_STATE_MISSING')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('schema') != RUN_SCHEMA:
        raise ValueError('PROCEDURE_STATE_INVALID')
    return data


def reconcile_unknown(
    run_dir: Path | str,
    *,
    resolution: str = 'rollback',
    allow_write: bool = False,
) -> dict:
    """Explicitly reconcile any UNKNOWN node (`apply_edit` or `dry_run`), never blind-retrying.

    resolution='rollback' (requires allow_write=True): restores the latest pre-edit snapshot
    onto the confined target file and transitions the UNKNOWN node to FAILED.
    resolution='accept_disk' (apply_edit only): confirms the file currently on disk matches
    the operator's intent and transitions apply_edit to SUCCEEDED so resume can continue.
    """
    if resolution not in ('rollback', 'accept_disk'):
        raise ValueError('PROCEDURE_RECONCILIATION_INVALID')
    rd = Path(run_dir).resolve()
    state = load_procedure_state(rd)
    obs = state['observations']
    unknown_nodes = [nid for nid, rec in obs.items() if isinstance(rec, dict) and rec.get('state') == 'UNKNOWN']
    if not unknown_nodes:
        raise ValueError('PROCEDURE_NOT_UNKNOWN')
    target_path, _ = _resolve_confined_file(Path(state['workspace_root']), state['art_file'])
    snaps = state.get('snapshots') or []
    latest_snap = snaps[-1] if snaps else state.get('baseline_snapshot')
    if resolution == 'rollback':
        if not allow_write:
            raise ValueError('PROCEDURE_WRITE_APPROVAL_REQUIRED')
        if not latest_snap:
            raise ValueError('PROCEDURE_SNAPSHOT_MISSING')
        snap_path = Path(latest_snap['path'])
        if not snap_path.is_file():
            raise ValueError('PROCEDURE_SNAPSHOT_MISSING')
        snap_bytes = snap_path.read_bytes()
        if _sha256_bytes(snap_bytes) != latest_snap['sha256']:
            raise ValueError('PROCEDURE_SNAPSHOT_CORRUPT')
        _atomic_write_bytes(target_path, snap_bytes)
        for nid in unknown_nodes:
            obs[nid] = {'state': 'FAILED', 'ready': False, 'reason': 'reconciled: rolled back to pre-edit snapshot'}
        state['status'] = 'FAILED'
        state['metrics']['rolled_back'] += 1
        state['reconciliation'] = {'resolution': 'rollback', 'nodes': unknown_nodes, 'at': _now_iso(), 'restored_sha256': latest_snap['sha256']}
    else:
        if unknown_nodes != ['apply_edit']:
            raise ValueError('PROCEDURE_ACCEPT_DISK_ONLY_FOR_APPLY_EDIT')
        disk_sha = _sha256_file(target_path)
        if snaps:
            snaps[-1]['post_sha256'] = disk_sha
        for nid in unknown_nodes:
            obs[nid] = {'state': 'SUCCEEDED', 'ready': False, 'reason': 'reconciled: operator accepted disk state'}
        state['status'] = 'RUNNING'
        state['reconciliation'] = {'resolution': 'accept_disk', 'nodes': unknown_nodes, 'at': _now_iso(), 'disk_sha256': disk_sha}
    _save_state(rd, state)
    return state


def run_scene_edit_procedure(
    *,
    workspace_root: Path | str,
    art_file: Path | str,
    scene: str,
    prompt: str,
    skill_root: Path | str,
    run_dir: Path | str,
    plan_ops_fn: Callable[[dict], dict],
    review_shot_fn: Callable[[dict], dict],
    allow_write: bool = False,
    max_revisions: int = DEFAULT_MAX_REVISIONS,
    find_query: str | None = None,
    contract_status: str | None = None,
    skill_origin_git_head: str | None = None,
    skill_snapshot_id: str | None = None,
    node_bin: str | None = None,
    runner_cmd: list[str] | tuple[str, ...] | None = None,
    cmd_timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
    resume: bool = False,
    route_name: str | None = None,
    model_name: str | None = None,
) -> dict:
    """Execute or resume the declarative pxl.scene_edit/v1 procedure.

    Writes fail closed by default (`allow_write=False`); callers must explicitly authorize
    workspace edits. Deterministic host nodes never call plan_ops_fn or review_shot_fn;
    UNKNOWN states globally veto dispatch through workflow_reducer.reduce_workflow().
    """
    if contract_status == 'INCOMPATIBLE':
        raise ValueError('PROCEDURE_CONTRACT_BROKEN')
    if not isinstance(scene, str) or not scene.strip() or scene.startswith('-'):
        raise ValueError('PROCEDURE_SCENE_INVALID')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('PROCEDURE_PROMPT_INVALID')

    rd = Path(run_dir).resolve()
    ws_resolved = Path(workspace_root).resolve()
    if rd.is_relative_to(ws_resolved):
        raise ValueError('PROCEDURE_RUN_DIR_INSIDE_WORKSPACE')
    target_path, rel_art = _resolve_confined_file(ws_resolved, art_file)
    prefix = _resolve_runner_prefix(skill_root, node_bin=node_bin, runner_cmd=runner_cmd)

    t_start = time.monotonic()
    state_file = rd / 'procedure_state.json'

    if not resume and rd.exists() and any(rd.iterdir()):
        raise ValueError('PROCEDURE_RUN_DIR_ALREADY_EXISTS')
    rd.mkdir(parents=True, exist_ok=True)

    live_runtime_tree_sha = _runtime_tree_fingerprint(skill_root)

    if resume and state_file.is_file():
        state = load_procedure_state(rd)
        if (
            state['workspace_root'] != str(ws_resolved)
            or state['art_file'] != rel_art
            or state['scene'] != scene.strip()
        ):
            raise ValueError('PROCEDURE_RESUME_TARGET_MISMATCH')
        if (
            state.get('skill_origin_path') != str(Path(skill_root).resolve())
            or state.get('skill_snapshot_id') != skill_snapshot_id
            or state.get('skill_origin_git_head') != skill_origin_git_head
            or state.get('runtime_tree_sha256') != live_runtime_tree_sha
        ):
            raise ValueError('PROCEDURE_RESUME_SKILL_MISMATCH')
        compiled = state['compiled_recipe']
        # Respect current write authorization on pending mutating node.
        if state['observations']['apply_edit']['state'] == 'PENDING':
            state['observations']['apply_edit']['ready'] = bool(allow_write)
            if not allow_write:
                state['observations']['apply_edit']['reason'] = 'workspace-edit-approved required'
            else:
                state['observations']['apply_edit'].pop('reason', None)
    else:
        raw_recipe = procedure_recipe(PROCEDURE_ID, revision=1, max_revisions=max_revisions)
        compiled = compile_procedure(
            raw_recipe,
            capabilities=procedure_capabilities(),
            allowed_effects=procedure_effects(),
        )
        state = {
            'schema': RUN_SCHEMA,
            'procedure_id': PROCEDURE_ID,
            'compiled_recipe': compiled,
            'workspace_root': str(Path(workspace_root).resolve()),
            'art_file': rel_art,
            'scene': scene.strip(),
            'prompt': prompt.strip(),
            'find_query': find_query.strip() if isinstance(find_query, str) and find_query.strip() else None,
            'skill_origin_path': str(Path(skill_root).resolve()),
            'skill_origin_git_head': skill_origin_git_head,
            'skill_snapshot_id': skill_snapshot_id,
            'runtime_tree_sha256': live_runtime_tree_sha,
            'contract_status': contract_status or 'UNVERIFIED',
            'route_name': route_name,
            'model_name': model_name,
            'revision': 1,
            'max_revisions': compiled['budgets']['max_revisions'],
            'max_model_calls': compiled['budgets']['max_model_calls'],
            'model_calls_used': 0,
            'status': 'RUNNING',
            'observations': _fresh_observations(compiled, allow_write=allow_write),
            'baseline_snapshot': None,
            'snapshots': [],
            'context': {
                'inspect_output': '',
                'baseline_png': None,
                'prior_feedback': None,
            },
            'current_round': {},
            'history': [],
            'metrics': {
                'deterministic_steps_run': 0,
                'model_calls_plan': 0,
                'model_calls_review': 0,
                'dry_run_refusals': 0,
                'revisions_used': 0,
                'rolled_back': 0,
                'step_timings_ms': {},
            },
            'started_at': _now_iso(),
            'finished_at': None,
            'final_summary': '',
            'escalate_reason': None,
            'blocked_reason': None,
        }
        _save_state(rd, state)

    wf_plan = compiled['workflow_plan']

    def _record_timing(step_name: str, ms: int) -> None:
        timings = state['metrics']['step_timings_ms']
        timings[step_name] = timings.get(step_name, 0) + int(ms)

    def _finish(status: str, *, summary: str = '', escalate_reason: str | None = None, blocked_reason: str | None = None) -> dict:
        state['status'] = status
        state['finished_at'] = _now_iso()
        if summary:
            state['final_summary'] = summary
        state['escalate_reason'] = escalate_reason
        state['blocked_reason'] = blocked_reason
        wall_ms = int((time.monotonic() - t_start) * 1000)
        _save_state(rd, state)
        receipt = {
            'schema': RECEIPT_SCHEMA,
            'procedure_id': PROCEDURE_ID,
            'status': state['status'],
            'workspace_root': state['workspace_root'],
            'art_file': state['art_file'],
            'scene': state['scene'],
            'route_name': state.get('route_name') or route_name,
            'model_name': state.get('model_name') or model_name,
            'revisions_used': state['metrics']['revisions_used'],
            'max_revisions': state['max_revisions'],
            'model_calls_used': state['model_calls_used'],
            'max_model_calls': state['max_model_calls'],
            'deterministic_steps_run': state['metrics']['deterministic_steps_run'],
            'model_calls_plan': state['metrics']['model_calls_plan'],
            'model_calls_review': state['metrics']['model_calls_review'],
            'dry_run_refusals': state['metrics']['dry_run_refusals'],
            'rolled_back': state['metrics']['rolled_back'],
            'baseline_snapshot': state['baseline_snapshot'],
            'snapshots': state['snapshots'],
            'artifacts': {
                'state_path': str(rd / 'procedure_state.json'),
                'baseline_png': state['context'].get('baseline_png'),
                'after_png': state['current_round'].get('after_png'),
                'crop_pngs': list(state['current_round'].get('crop_pngs') or ()),
                'ops_path': state['current_round'].get('ops_path'),
            },
            'dry_output': state['current_round'].get('dry_output', ''),
            'awaiting_write_approval': (
                state['status'] == 'BLOCKED'
                and state['observations'].get('dry_run', {}).get('state') == 'SUCCEEDED'
                and state['observations'].get('apply_edit', {}).get('state') == 'PENDING'
            ),
            'check_rc': state['current_round'].get('check_rc'),
            'check_output': state['current_round'].get('check_output', ''),
            'final_summary': state['final_summary'],
            'escalate_reason': state['escalate_reason'],
            'blocked_reason': state['blocked_reason'],
            'wall_ms': wall_ms,
            'step_timings_ms': dict(state['metrics']['step_timings_ms']),
            'history': deepcopy(state['history']),
        }
        _atomic_write_json(rd / 'procedure_receipt.json', receipt)
        return receipt

    def _reset_for_next_revision(feedback: str, *, keep_inspect: bool = True) -> None:
        state['revision'] += 1
        state['context']['prior_feedback'] = feedback
        state['current_round'] = {}
        new_obs = _fresh_observations(compiled, allow_write=allow_write)
        if keep_inspect and state['observations']['inspect']['state'] == 'SUCCEEDED':
            new_obs['inspect'] = deepcopy(state['observations']['inspect'])
        state['observations'] = new_obs
        _save_state(rd, state)

    # Terminal runs stay idempotent on resume instead of re-executing prior phases.
    if state['status'] in ('ACCEPTED', 'ESCALATED_TO_FREE_AGENT', 'BUDGET_EXHAUSTED', 'FAILED'):
        return _finish(
            state['status'],
            summary=state.get('final_summary', ''),
            escalate_reason=state.get('escalate_reason'),
            blocked_reason=state.get('blocked_reason'),
        )

    # Serial reduction loop driven exclusively by workflow_reducer.reduce_workflow().
    while True:
        decision = reduce_workflow(wf_plan, state['observations'])
        dstatus = decision['status']

        if dstatus == 'NEEDS_RECONCILIATION':
            return _finish(
                'NEEDS_RECONCILIATION',
                blocked_reason='UNKNOWN external effect on apply_edit requires explicit reconciliation (no blind retry)',
            )
        if dstatus == 'BLOCKED':
            reasons = '; '.join(f'{k}: {v}' for k, v in decision['blocked'].items())
            return _finish('BLOCKED', blocked_reason=reasons or 'workflow blocked')
        if dstatus == 'COMPLETED':
            return _finish('ACCEPTED', summary=state.get('final_summary') or 'Procedure completed')

        node_id = decision['next_node']
        rev = state['revision']

        # 1. inspect (deterministic host, 0 model calls)
        if node_id == 'inspect':
            t0 = time.monotonic()
            ins_args = ['inspect', str(target_path), state['scene']]
            if state.get('find_query'):
                ins_args.extend(['--find', state['find_query']])
            ins_res = _run_pxl_cmd(prefix, ins_args, cwd=target_path.parent, timeout_s=cmd_timeout_s)
            baseline_png = rd / 'baseline.png'
            shot_res = _run_pxl_cmd(
                prefix,
                ['shot', str(target_path), state['scene'], '--out', str(baseline_png), '--quiet'],
                cwd=target_path.parent,
                timeout_s=cmd_timeout_s,
            )
            state['metrics']['deterministic_steps_run'] += 1
            _record_timing('inspect', int((time.monotonic() - t0) * 1000))
            if ins_res['returncode'] != 0:
                state['observations']['inspect'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': (ins_res['stderr'] or ins_res['stdout'] or 'pxl inspect failed')[:300],
                }
                _save_state(rd, state)
                continue
            state['context']['inspect_output'] = ins_res['stdout']
            state['context']['baseline_png'] = str(baseline_png) if (shot_res['returncode'] == 0 and baseline_png.is_file()) else None
            state['observations']['inspect'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 2. plan_ops (LLM creative/spatial reasoning)
        if node_id == 'plan_ops':
            if state['model_calls_used'] >= state['max_model_calls']:
                return _finish('BUDGET_EXHAUSTED', blocked_reason='max_model_calls exhausted before plan_ops')
            t0 = time.monotonic()
            req = {
                'procedure_id': PROCEDURE_ID,
                'revision': rev,
                'max_revisions': state['max_revisions'],
                'art_file': state['art_file'],
                'scene': state['scene'],
                'prompt': state['prompt'],
                'inspect_output': state['context']['inspect_output'],
                'baseline_png': state['context']['baseline_png'],
                'prior_feedback': state['context']['prior_feedback'],
            }
            try:
                raw_prop = plan_ops_fn(req)
                proposal = _validate_proposal(raw_prop)
            except ValueError as exc:
                state['model_calls_used'] += 1
                state['metrics']['model_calls_plan'] += 1
                _record_timing('plan_ops', int((time.monotonic() - t0) * 1000))
                state['observations']['plan_ops'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)}
                _save_state(rd, state)
                continue
            state['model_calls_used'] += 1
            state['metrics']['model_calls_plan'] += 1
            _record_timing('plan_ops', int((time.monotonic() - t0) * 1000))

            if proposal['action'] == 'escalate':
                state['history'].append({'revision': rev, 'stage': 'plan_ops', 'action': 'escalate', 'reason': proposal['reason']})
                return _finish('ESCALATED_TO_FREE_AGENT', escalate_reason=proposal['reason'])

            ops_path = rd / f'rev_{rev}_ops.json'
            _atomic_write_bytes(ops_path, json.dumps(proposal['ops'], indent=2, ensure_ascii=False).encode('utf-8'))
            state['current_round'] = {
                'revision': rev,
                'ops_path': str(ops_path),
                'ops_count': len(proposal['ops']),
                'crops': proposal['crops'],
                'allow': proposal['allow'],
                'rationale': proposal['rationale'],
            }
            state['observations']['plan_ops'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 3. dry_run (deterministic host, 0 model calls, file-based JSON with shell=False)
        if node_id == 'dry_run':
            t0 = time.monotonic()
            rnd = state['current_round']
            ops_path = Path(rnd['ops_path']).resolve()
            ops_sha = _sha256_file(ops_path)
            target_path, _ = _resolve_confined_file(Path(state['workspace_root']), state['art_file'])
            pre_bytes = target_path.read_bytes()
            pre_sha = _sha256_bytes(pre_bytes)
            pre_text = pre_bytes.decode('utf-8', errors='replace')
            # Capture pre-dry snapshot so even a rogue mutating dry-run is cleanly reconcilable.
            snap_dir = rd / 'snapshots'
            snap_dir.mkdir(parents=True, exist_ok=True)
            if state['baseline_snapshot'] is None:
                base_snap = snap_dir / 'baseline.px.js'
                _atomic_write_bytes(base_snap, pre_bytes)
                state['baseline_snapshot'] = {'path': str(base_snap), 'sha256': pre_sha}
            dry_snap = snap_dir / f'pre_dry_rev_{rev}.px.js'
            _atomic_write_bytes(dry_snap, pre_bytes)

            dry_args = ['edit', str(target_path), state['scene'], str(ops_path), '--dry']
            if rnd.get('allow'):
                dry_args.extend(['--allow', ','.join(rnd['allow'])])
            dry_res = _run_pxl_cmd(prefix, dry_args, cwd=target_path.parent, timeout_s=cmd_timeout_s)
            post_sha = _sha256_file(target_path)
            state['metrics']['deterministic_steps_run'] += 1
            _record_timing('dry_run', int((time.monotonic() - t0) * 1000))

            if post_sha != pre_sha:
                # Dry-run violated read-only contract! Record snapshot and mark UNKNOWN so reducer blocks blind retry.
                state['snapshots'].append(
                    {'revision': rev, 'path': str(dry_snap), 'sha256': pre_sha, 'post_sha256': post_sha}
                )
                state['observations']['dry_run'] = {
                    'state': 'UNKNOWN',
                    'ready': False,
                    'reason': 'pxl edit --dry unexpectedly mutated target file',
                }
                _save_state(rd, state)
                continue

            rnd['dry_rc'] = dry_res['returncode']
            rnd['dry_output'] = (dry_res['stdout'] + ('\n' + dry_res['stderr'] if dry_res['stderr'] else '')).strip()
            confinement_err = (
                _verify_single_file_dry_diff(dry_res['stdout'], target_path, pre_text)
                if dry_res['returncode'] == 0
                else None
            )
            if dry_res['returncode'] != 0 or confinement_err is not None:
                refusal_msg = confinement_err or rnd['dry_output']
                rnd['dry_output'] = refusal_msg
                state['metrics']['dry_run_refusals'] += 1
                state['history'].append(
                    {
                        'revision': rev,
                        'stage': 'dry_run',
                        'dry_rc': dry_res['returncode'],
                        'dry_output': refusal_msg[:1000],
                    }
                )
                if rev < state['max_revisions'] and state['model_calls_used'] < state['max_model_calls']:
                    _reset_for_next_revision(
                        f"pxl edit --dry refused ops:\n{refusal_msg[:800]}\n"
                        'Adjust ops JSON to edit only the target file or return action="escalate" for free .px.js editing.'
                    )
                    continue
                return _finish(
                    'BUDGET_EXHAUSTED',
                    blocked_reason=f"dry_run refused ops at revision {rev}/{state['max_revisions']}: {refusal_msg[:300]}",
                )

            # Pin approval to exact ops JSON and pre-edit target file bytes verified by dry_run.
            rnd['ops_sha256'] = ops_sha
            rnd['dry_target_sha256'] = pre_sha
            state['observations']['dry_run'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 4. apply_edit (deterministic mutating host, write-ahead UNKNOWN + immutable snapshot)
        if node_id == 'apply_edit':
            if not allow_write:
                state['observations']['apply_edit'] = {
                    'state': 'PENDING',
                    'ready': False,
                    'reason': 'workspace-edit-approved required',
                }
                _save_state(rd, state)
                continue

            # Re-verify confinement and approval-bound ops/target digests right before mutating.
            rnd = state['current_round']
            ops_path = Path(rnd['ops_path']).resolve()
            target_path, _ = _resolve_confined_file(Path(state['workspace_root']), state['art_file'])
            pre_bytes = target_path.read_bytes()
            pre_sha = _sha256_bytes(pre_bytes)
            if not ops_path.is_file() or _sha256_file(ops_path) != rnd.get('ops_sha256'):
                state['observations']['apply_edit'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_APPROVAL_STALE: ops JSON changed after dry_run',
                }
                _save_state(rd, state)
                continue
            if pre_sha != rnd.get('dry_target_sha256'):
                state['observations']['apply_edit'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_APPROVAL_STALE: target file changed after dry_run',
                }
                _save_state(rd, state)
                continue

            snap_dir = rd / 'snapshots'
            snap_dir.mkdir(parents=True, exist_ok=True)
            if state['baseline_snapshot'] is None:
                base_snap = snap_dir / 'baseline.px.js'
                _atomic_write_bytes(base_snap, pre_bytes)
                state['baseline_snapshot'] = {'path': str(base_snap), 'sha256': pre_sha}
            rev_snap = snap_dir / f'pre_rev_{rev}.px.js'
            _atomic_write_bytes(rev_snap, pre_bytes)
            snap_rec = {'revision': rev, 'path': str(rev_snap), 'sha256': pre_sha, 'post_sha256': None}
            state['snapshots'].append(snap_rec)

            # Write-ahead UNKNOWN BEFORE invoking external mutating command!
            state['observations']['apply_edit'] = {
                'state': 'UNKNOWN',
                'ready': False,
                'reason': 'pxl edit dispatched; outcome unconfirmed',
            }
            _save_state(rd, state)

            apply_args = ['edit', str(target_path), state['scene'], str(ops_path)]
            if rnd.get('allow'):
                apply_args.extend(['--allow', ','.join(rnd['allow'])])

            t0 = time.monotonic()
            try:
                apply_res = _run_pxl_cmd(prefix, apply_args, cwd=target_path.parent, timeout_s=cmd_timeout_s)
            except (OSError, subprocess.SubprocessError) as exc:
                # Leave apply_edit in UNKNOWN on disk so reducer returns NEEDS_RECONCILIATION!
                state['observations']['apply_edit'] = {
                    'state': 'UNKNOWN',
                    'ready': False,
                    'reason': f'pxl edit interrupted ({type(exc).__name__}): {exc}',
                }
                _save_state(rd, state)
                continue

            state['metrics']['deterministic_steps_run'] += 1
            state['metrics']['revisions_used'] += 1
            _record_timing('apply_edit', int((time.monotonic() - t0) * 1000))
            rnd['apply_rc'] = apply_res['returncode']
            rnd['apply_output'] = (apply_res['stdout'] + ('\n' + apply_res['stderr'] if apply_res['stderr'] else '')).strip()

            post_sha = _sha256_file(target_path)
            if apply_res['returncode'] != 0:
                if post_sha != pre_sha:
                    # Unexpected partial mutation on non-zero exit: roll back cleanly.
                    try:
                        _atomic_write_bytes(target_path, pre_bytes)
                        state['metrics']['rolled_back'] += 1
                    except OSError as exc:
                        state['observations']['apply_edit'] = {
                            'state': 'UNKNOWN',
                            'ready': False,
                            'reason': f'apply_edit failed and rollback failed: {exc}',
                        }
                        _save_state(rd, state)
                        continue
                state['observations']['apply_edit'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': (rnd['apply_output'] or f"pxl edit exited {apply_res['returncode']}")[:300],
                }
                _save_state(rd, state)
                continue

            snap_rec['post_sha256'] = post_sha
            state['observations']['apply_edit'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 5. render_and_check (deterministic host, 0 model calls, quiet explicit --out + check)
        if node_id == 'render_and_check':
            t0 = time.monotonic()
            rnd = state['current_round']
            after_png = rd / f'rev_{rev}_after.png'
            shot_res = _run_pxl_cmd(
                prefix,
                ['shot', str(target_path), state['scene'], '--out', str(after_png), '--quiet'],
                cwd=target_path.parent,
                timeout_s=cmd_timeout_s,
            )
            crop_pngs: list[str] = []
            for idx, rect in enumerate(rnd.get('crops') or ()):
                c_png = rd / f'rev_{rev}_crop_{idx}.png'
                c_res = _run_pxl_cmd(
                    prefix,
                    [
                        'shot',
                        str(target_path),
                        state['scene'],
                        '--at',
                        ','.join(str(v) for v in rect),
                        '--out',
                        str(c_png),
                        '--quiet',
                    ],
                    cwd=target_path.parent,
                    timeout_s=cmd_timeout_s,
                )
                if c_res['returncode'] == 0 and c_png.is_file():
                    crop_pngs.append(str(c_png))
            chk_res = _run_pxl_cmd(prefix, ['check', str(target_path)], cwd=target_path.parent, timeout_s=cmd_timeout_s)
            state['metrics']['deterministic_steps_run'] += 1
            _record_timing('render_and_check', int((time.monotonic() - t0) * 1000))

            if shot_res['returncode'] != 0 or not after_png.is_file():
                state['observations']['render_and_check'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': (shot_res['stderr'] or shot_res['stdout'] or 'pxl shot failed')[:300],
                }
                _save_state(rd, state)
                continue

            rnd['after_png'] = str(after_png)
            rnd['crop_pngs'] = crop_pngs
            rnd['check_rc'] = chk_res['returncode']
            rnd['check_output'] = (chk_res['stdout'] + ('\n' + chk_res['stderr'] if chk_res['stderr'] else '')).strip()
            state['observations']['render_and_check'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 6. review_shot (LLM visual critique & creative intervention gate)
        if node_id == 'review_shot':
            if state['model_calls_used'] >= state['max_model_calls']:
                return _finish('BUDGET_EXHAUSTED', blocked_reason='max_model_calls exhausted before review_shot')
            t0 = time.monotonic()
            rnd = state['current_round']
            rev_req = {
                'procedure_id': PROCEDURE_ID,
                'revision': rev,
                'max_revisions': state['max_revisions'],
                'art_file': state['art_file'],
                'scene': state['scene'],
                'prompt': state['prompt'],
                'baseline_png': state['context']['baseline_png'],
                'after_png': rnd.get('after_png'),
                'crop_pngs': list(rnd.get('crop_pngs') or ()),
                'dry_output': rnd.get('dry_output', ''),
                'apply_output': rnd.get('apply_output', ''),
                'check_rc': rnd.get('check_rc'),
                'check_output': rnd.get('check_output', ''),
            }
            try:
                raw_verdict = review_shot_fn(rev_req)
                verdict = _validate_review_verdict(raw_verdict, check_rc=int(rnd.get('check_rc') or 0))
            except ValueError as exc:
                state['model_calls_used'] += 1
                state['metrics']['model_calls_review'] += 1
                _record_timing('review_shot', int((time.monotonic() - t0) * 1000))
                state['observations']['review_shot'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)}
                _save_state(rd, state)
                continue
            state['model_calls_used'] += 1
            state['metrics']['model_calls_review'] += 1
            _record_timing('review_shot', int((time.monotonic() - t0) * 1000))

            state['history'].append(
                {
                    'revision': rev,
                    'stage': 'review_shot',
                    'action': verdict['action'],
                    'check_rc': rnd.get('check_rc'),
                    'after_png': rnd.get('after_png'),
                    'detail': verdict.get('summary') or verdict.get('feedback') or verdict.get('reason') or '',
                }
            )

            if verdict['action'] == 'accept':
                state['observations']['review_shot'] = {'state': 'SUCCEEDED', 'ready': False}
                state['final_summary'] = verdict['summary']
                _save_state(rd, state)
                continue

            if verdict['action'] == 'escalate':
                if not verdict['keep_edits'] and state['baseline_snapshot']:
                    if not allow_write:
                        return _finish(
                            'BLOCKED',
                            blocked_reason='workspace-edit-approved required to roll back workspace on escalate',
                        )
                    base_p = Path(state['baseline_snapshot']['path'])
                    if base_p.is_file():
                        _atomic_write_bytes(target_path, base_p.read_bytes())
                        state['metrics']['rolled_back'] += 1
                return _finish('ESCALATED_TO_FREE_AGENT', escalate_reason=verdict['reason'])

            # verdict['action'] == 'refine'
            if verdict['rollback_before_refine'] and state['snapshots']:
                if not allow_write:
                    return _finish(
                        'BLOCKED',
                        blocked_reason='workspace-edit-approved required to roll back workspace before refine',
                    )
                snap = state['snapshots'][-1]
                sp = Path(snap['path'])
                if sp.is_file():
                    _atomic_write_bytes(target_path, sp.read_bytes())
                    state['metrics']['rolled_back'] += 1
            if rev < state['max_revisions'] and state['model_calls_used'] < state['max_model_calls']:
                # Re-run inspect on refine so the model sees updated coordinates after prior edits!
                _reset_for_next_revision(verdict['feedback'], keep_inspect=False)
                continue
            return _finish(
                'BUDGET_EXHAUSTED',
                blocked_reason=f"review_shot requested refine after reaching max_revisions={state['max_revisions']}: {verdict['feedback'][:300]}",
            )

        raise ValueError(f'PROCEDURE_UNEXPECTED_NODE: {node_id}')


# ---------------------------------------------------------------------------
# Live multimodal model bridge & managed-skill preflight (SKL-04 Slice 2a)
# ---------------------------------------------------------------------------

_MULTIMODAL_CLI_ENDPOINTS = frozenset({'cli://codex', 'cli://claude', 'cli://agy'})

_PROCEDURE_SYSTEM = (
    'You are the creative/visual reasoning step inside tare host-controlled procedure pxl.scene_edit/v1. '
    'The host runs pxl inspect, pxl edit --dry, pxl edit, pxl shot, and pxl check deterministically; '
    'you never run shell commands or edit files directly here. '
    'Return ONLY a single valid JSON object matching the requested schema (no prose outside JSON).'
)


def _extract_json_object(raw_text: str) -> dict:
    """Parse one JSON object from model output (tolerating markdown ```json fences)."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError('PROCEDURE_MODEL_JSON_INVALID: empty model response')
    text = raw_text.strip()
    fence = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.S | re.I)
    if fence:
        try:
            parsed = json.loads(fence.group(1))
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    idx = text.find('{')
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = text.find('{', idx + 1)
    raise ValueError('PROCEDURE_MODEL_JSON_INVALID: no JSON object found in model output')


def resolve_procedure_deployment(
    *,
    route: str | None = None,
    min_model_class: str | None = None,
    role: str = 'implementer',
) -> tuple[str, dict]:
    """Resolve an admitted multimodal CLI deployment via tare's existing routing policy."""
    from .execution_scope import admit
    from . import model_signals
    from . import native_routes
    from . import turn_engine

    floor_rank = model_signals.ORDER.index(min_model_class) if min_model_class in model_signals.ORDER else -1

    if route:
        dep, why = turn_engine.available(route)
        if dep is None:
            raise ValueError(f'PROCEDURE_ROUTE_UNAVAILABLE: {route} ({why or "unavailable"})')
        admit(dep, role)
        endpoint = (dep.get('native_profile') or {}).get('endpoint')
        if endpoint not in _MULTIMODAL_CLI_ENDPOINTS:
            raise ValueError(
                f'PROCEDURE_ROUTE_UNSUPPORTED_ENDPOINT: {route} uses {endpoint!r}; '
                'requires a multimodal CLI route (cli://codex, cli://claude, or cli://agy)'
            )
        if floor_rank >= 0:
            info = model_signals.klass(dep)
            tier = (info or {}).get('class')
            tier_rank = model_signals.ORDER.index(tier) if tier in model_signals.ORDER else -1
            if tier_rank < floor_rank:
                raise ValueError(
                    f'PROCEDURE_ROUTE_BELOW_MIN_MODEL_CLASS: {route} has tier={tier or "unknown"} '
                    f'< required {min_model_class}'
                )
        return route, dep

    deployments, selection = native_routes.ranked(role)
    catalog_by_id = {
        row['selected_deployment']: row['catalog']
        for row in (selection.get('candidates') or ())
        if row.get('eligible') and row.get('selected_deployment')
    }
    failures: list[str] = []
    for dep in deployments:
        endpoint = (dep.get('native_profile') or {}).get('endpoint')
        name = catalog_by_id.get(dep.get('id'), dep.get('id', '?'))
        if endpoint not in _MULTIMODAL_CLI_ENDPOINTS:
            failures.append(f'{name}: endpoint={endpoint}')
            continue
        if floor_rank >= 0:
            info = model_signals.klass(dep)
            tier = (info or {}).get('class')
            tier_rank = model_signals.ORDER.index(tier) if tier in model_signals.ORDER else -1
            if tier_rank < floor_rank:
                failures.append(f'{name}: tier={tier or "unknown"} < {min_model_class}')
                continue
        try:
            admit(dep, role)
        except ValueError as exc:
            failures.append(f'{name}: {exc}')
            continue
        return name, dep
    detail = '; '.join(failures[:5]) if failures else 'no eligible multimodal CLI routes configured'
    raise ValueError(f'PROCEDURE_NO_ELIGIBLE_ROUTE: {detail}')


def _build_plan_ops_prompt(req: dict) -> str:
    parts = [
        f"Scene: {req['scene']} in {req['art_file']} (revision {req['revision']} of {req['max_revisions']}).",
        f"User edit request:\n{req['prompt']}",
        f"pxl inspect output (editable targets and allowed ops):\n{_bound_text(req.get('inspect_output', ''), 12000)}",
    ]
    if req.get('prior_feedback'):
        parts.append(f"Feedback from previous attempt:\n{_bound_text(req['prior_feedback'], 4000)}")
    if req.get('baseline_png'):
        parts.append('The attached image is the current baseline render of the scene.')
    parts.append(
        'Respond with ONLY one JSON object:\n'
        'Option A (structured pxl edit batch): '
        '{"action":"edit","ops":[{"op":"move|flip|recolor|set|relation|swap|frame|as|add","target":"<id>",...}],'
        '"crops":[[x,y,w,h]],"allow":[],"rationale":"short reason"}\n'
        'Notes: `move` uses `"by":[dx,dy]`; `flip` flips horizontally; `recolor` uses `"swap":{"oldKey":"newKey"}`; '
        'only edit targets listed by `pxl inspect` inside this file; `crops` (optional, max 4) requests zoomed verification PNGs.\n'
        'Option B (if the request requires hand-drawn pixel grids, computed code, new art, or editing included files): '
        '{"action":"escalate","reason":"why free .px.js editing is needed"}'
    )
    return '\n\n'.join(parts)


def _build_review_shot_prompt(req: dict) -> str:
    parts = [
        f"Review revision {req['revision']} of {req['max_revisions']} for scene {req['scene']} in {req['art_file']}.",
        f"Original user edit request:\n{req['prompt']}",
        f"Dry-run / apply summary:\n{_bound_text(req.get('dry_output') or req.get('apply_output') or '', 4000)}",
        f"pxl check exit code: {req.get('check_rc')}\npxl check output:\n{_bound_text(req.get('check_output') or '', 4000)}",
        'Attached images: baseline render first, then the updated after-edit render (followed by any requested zoomed crops). '
        'Inspect the actual pixels carefully (alignment, contact, facing, colors, unwanted shifts).',
        'Respond with ONLY one JSON object:\n'
        '- Accept (ONLY valid when check_rc == 0 and visual result matches request): {"action":"accept","summary":"what you verified visually"}\n'
        '- Refine via another pxl edit pass: {"action":"refine","feedback":"exact pixel adjustment needed","rollback_before_refine":false}\n'
        '- Escalate to free .px.js agent (e.g., visual artifact or cleanup outside pxl edit): '
        '{"action":"escalate","reason":"why direct .px.js editing is needed","keep_edits":true}',
    ]
    return '\n\n'.join(parts)


def make_model_hooks(
    deployment: dict,
    *,
    role: str = 'implementer',
    timeout_s: int = 240,
    see_fn: Callable | None = None,
) -> tuple[Callable[[dict], dict], Callable[[dict], dict]]:
    """Build live plan_ops_fn and review_shot_fn callbacks backed by turn_engine.see()."""
    if see_fn is None:
        from . import turn_engine
        see_fn = turn_engine.see

    def plan_ops_fn(req: dict) -> dict:
        imgs = []
        base = req.get('baseline_png')
        if base and Path(base).is_file():
            imgs.append(Path(base))
        try:
            raw = see_fn(deployment, _build_plan_ops_prompt(req), imgs, timeout=timeout_s, system=_PROCEDURE_SYSTEM, role=role)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            raise ValueError(f'PROCEDURE_MODEL_CALL_FAILED: {exc}') from exc
        return _extract_json_object(raw)

    def review_shot_fn(req: dict) -> dict:
        imgs = []
        for p in (req.get('baseline_png'), req.get('after_png'), *(req.get('crop_pngs') or ())):
            if p and Path(p).is_file():
                imgs.append(Path(p))
        try:
            raw = see_fn(deployment, _build_review_shot_prompt(req), imgs, timeout=timeout_s, system=_PROCEDURE_SYSTEM, role=role)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            raise ValueError(f'PROCEDURE_MODEL_CALL_FAILED: {exc}') from exc
        return _extract_json_object(raw)

    return plan_ops_fn, review_shot_fn


def resolve_managed_skill_for_procedure(
    skill_id: str,
    procedure_id: str = PROCEDURE_ID,
    *,
    verify_contract: bool = False,
    storage_root=None,
    node_bin: str | None = None,
    runner_cmd=None,
) -> dict:
    """Resolve a managed skill's origin and enforce fail-closed CLI contract verification + live drift check."""
    from . import managed_skills as managed
    from . import skill_bundles as bundles

    view = managed.effective_view(skill_id, storage_root=storage_root)
    proc_info = view.get('procedure')
    if not isinstance(proc_info, dict) or proc_info.get('procedure_id') != procedure_id:
        raise ValueError(
            f'PROCEDURE_SKILL_NOT_BOUND: managed skill {skill_id!r} does not bind {procedure_id!r} '
            f'(run `tare skills procedure {skill_id} --bind {procedure_id}`)'
        )
    if verify_contract:
        managed.verify_skill_procedure(
            skill_id,
            storage_root=storage_root,
            node_bin=node_bin,
            runner_cmd=runner_cmd,
        )
        view = managed.effective_view(skill_id, storage_root=storage_root)
        proc_info = view.get('procedure') or {}

    cstatus = proc_info.get('contract_status')
    if cstatus == 'INCOMPATIBLE':
        detail = ((proc_info.get('contract_verification') or {}).get('detail') or 'probe failed')
        raise ValueError(f'PROCEDURE_CONTRACT_BROKEN: {skill_id} ({detail})')
    if cstatus != 'VERIFIED':
        raise ValueError(
            f'PROCEDURE_CONTRACT_UNVERIFIED: {skill_id} contract is {cstatus} '
            f'(run `tare skills procedure {skill_id} --verify` or pass --verify-contract)'
        )
    origin = view.get('origin') or {}
    origin_path = origin.get('origin_path')
    if not origin_path:
        raise ValueError(f'PROCEDURE_SKILL_ROOT_MISSING: {skill_id} has no recorded origin_path')

    drift = view.get('origin_drift') or {}
    if drift.get('available') or drift.get('status') != 'in_sync':
        raise ValueError(
            f'PROCEDURE_SKILL_ORIGIN_DRIFT: live origin for {skill_id!r} drifted ({drift.get("status")}); '
            f'run `tare skills update {skill_id} --from-origin --verify-procedure` first'
        )
    live_entry = _resolve_pxl_entrypoint(origin_path)
    try:
        snap_manifest = bundles.load_snapshot(
            origin['bundle_id'], origin['snapshot_id'], storage_root=storage_root, verify=True,
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f'PROCEDURE_SKILL_SNAPSHOT_INVALID: {exc}') from exc
    entry_digest = next(
        (fentry.get('sha256') for fentry in (snap_manifest.get('files') or ()) if fentry.get('path') == 'bin/pxl.js'),
        None,
    )
    if not entry_digest or _sha256_file(live_entry) != entry_digest:
        raise ValueError(
            f'PROCEDURE_SKILL_ORIGIN_DRIFT: live bin/pxl.js for {skill_id!r} does not match adopted snapshot '
            f'{origin["snapshot_id"][:8]}; run `tare skills update {skill_id} --from-origin --verify-procedure` first'
        )
    recorded_tree_sha = (proc_info.get('contract_verification') or {}).get('runtime_tree_sha256')
    live_tree_sha = _runtime_tree_fingerprint(origin_path)
    if not recorded_tree_sha or live_tree_sha != recorded_tree_sha:
        raise ValueError(
            f'PROCEDURE_SKILL_ORIGIN_DRIFT: live executable sources (bin/src/dist) for {skill_id!r} '
            f'do not match verified probe receipt; run `tare skills procedure {skill_id} --verify` first'
        )
    return {
        'skill_id': skill_id,
        'skill_root': origin_path,
        'origin_git_head': origin.get('origin_git_head'),
        'snapshot_id': origin.get('snapshot_id'),
        'contract_status': cstatus,
        'min_model_class': view.get('min_model_class'),
    }


def render_procedure_receipt(receipt: dict) -> str:
    """Render a procedure receipt as concise plain ASCII text."""
    lines = [
        f"Procedure: {receipt['procedure_id']}  Status: {receipt['status']}",
        f"Target: {receipt['art_file']} (scene={receipt['scene']})",
    ]
    if receipt.get('route_name') or receipt.get('model_name'):
        lines.append(f"Route: {receipt.get('route_name') or '?'}  Model: {receipt.get('model_name') or '?'}")
    lines.append(
        f"Usage: revisions={receipt['revisions_used']}/{receipt['max_revisions']}, "
        f"model_calls={receipt['model_calls_used']}/{receipt['max_model_calls']} "
        f"(plan={receipt['model_calls_plan']}, review={receipt['model_calls_review']}), "
        f"deterministic_steps={receipt['deterministic_steps_run']}, wall={receipt['wall_ms']} ms"
    )
    if receipt.get('check_rc') is not None:
        lines.append(f"pxl check: rc={receipt['check_rc']}")
    if receipt.get('final_summary'):
        lines.append(f"Summary: {receipt['final_summary']}")
    if receipt.get('escalate_reason'):
        lines.append(f"Escalated to free .px.js editing: {receipt['escalate_reason']}")
    if receipt.get('blocked_reason'):
        lines.append(f"Blocked: {receipt['blocked_reason']}")
    if receipt.get('awaiting_write_approval'):
        if receipt.get('dry_output'):
            lines.append('\nDry-run preview:\n' + _bound_text(receipt['dry_output'], 2000))
        lines.append('\nRe-run with --resume --approve-write to apply these verified ops.')
    if receipt['status'] == 'NEEDS_RECONCILIATION':
        lines.append(
            '\nRun `tare workflow reconcile-procedure --run-dir <DIR> --resolution rollback --approve-write` '
            'or `--resolution accept_disk` before resuming.'
        )
    arts = receipt.get('artifacts') or {}
    for k in ('baseline_png', 'after_png', 'state_path'):
        if arts.get(k):
            lines.append(f'Artifact {k}: {arts[k]}')
    return '\n'.join(lines)
