"""Durable multi-operator Workflow IR v2 execution engine (SPEC-OS-WORKFLOW-IR-V2-001).

Composes the frozen `workflow_reducer.reduce_workflow()` over standalone
`tare.tools/workflow-ir/2` plans with:
- Write-ahead node attempt reservation under `custody_lock(run_dir)`
- SHA-256 artifact ledger (intermediates confined to `run_dir`, workspace outputs
  gated by explicit `mutating: true` + `--approve-write`)
- Composable `human.gate/v1` checkpoints with CAS `request_sha256`, optional
  variant selection (`--select`), `decline`, and `reconsider`
- Transitive downstream invalidation (`retry_node`) preserving upstream/unrelated work
- Disjoint-resource parallel batching (`--max-parallel N`), serializing
  `workspace_write` and identical `gpu:<target>` classes while allowing disjoint
  `cpu`/`gpu:*` nodes to run concurrently
- Fail-closed `UNKNOWN` semantics requiring explicit `reconcile_node`
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable
from uuid import uuid4

from compute_plane.native_journal import custody_lock, regular, save_json
from graph_backlog.jsonutil import sha256_canonical

from .workflow_ir_v2 import (
    MAX_PLAN_BYTES,
    OP_COMMAND,
    OP_HUMAN,
    OP_MEDIA,
    OP_SKILL,
    OP_WORK,
    compile_workflow_v2,
    descendants_of,
    is_exclusive_resource,
    referenced_params,
    resolve_params,
    to_reducer_plan,
    validate_relative_path,
    validate_workflow_v2,
)
from .workflow_reducer import reduce_workflow

RUN_SCHEMA = 'tare.tools/workflow-run/2'
STATE_FILE = 'workflow_state.json'
DISCOVERY_REL_DIR = Path('.tare') / 'workflows'
MAX_DISCOVERED_WORKFLOWS = 128
MAX_PARALLEL_LIMIT = 8
MAX_STDIO_BYTES = 1024 * 1024
MAX_NOTE_BYTES = 8192
MAX_ARTIFACT_HASH_BYTES = 256 * 1024 * 1024

_PLACEHOLDER_RE = re.compile(r'\{([^{}]+)\}')
_SAFE_ENV_KEYS = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'COMSPEC', 'TEMP', 'TMP',
                  'WINDIR', 'HOME', 'USERPROFILE', 'LANG', 'LC_ALL', 'TERM')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> tuple[str, int]:
    size = path.stat().st_size
    if size > MAX_ARTIFACT_HASH_BYTES:
        raise ValueError(f'WORKFLOW_V2_ARTIFACT_TOO_LARGE: {path.name}')
    h = hashlib.sha256()
    with path.open('rb') as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), size


def _assert_no_symlink_chain(base: Path, target: Path, code: str) -> Path:
    """Ensure `target` lies inside `base` with zero symlink hops in between."""
    base_res = base.resolve()
    if base.is_symlink():
        raise ValueError(code)
    rel = target.relative_to(base) if target.is_relative_to(base) else target.relative_to(base_res)
    cur = base_res
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(code)
    resolved = cur.resolve()
    if not resolved.is_relative_to(base_res):
        raise ValueError(code)
    return resolved


def _confined_path(base: Path, rel_str: str, *, code: str = 'WORKFLOW_V2_PATH_ESCAPES_ROOT',
                   allow_dot: bool = False) -> Path:
    clean = validate_relative_path(rel_str, code=code, allow_dot=allow_dot)
    base_res = base.resolve()
    if base.is_symlink():
        raise ValueError(code)
    if clean == '.':
        return base_res
    candidate = base_res / clean
    return _assert_no_symlink_chain(base_res, candidate, code)


def _check_run_dir(run_dir: Path, workspace_root: Path) -> tuple[Path, Path]:
    ws = Path(workspace_root)
    if ws.is_symlink() or not ws.is_dir():
        raise ValueError('WORKFLOW_V2_WORKSPACE_INVALID')
    ws_res = ws.resolve()
    rd = Path(run_dir)
    if rd.is_symlink():
        raise ValueError('WORKFLOW_V2_RUN_DIR_SYMLINK_FORBIDDEN')
    rd_res = rd.resolve()
    if rd_res == ws_res or rd_res.is_relative_to(ws_res) or ws_res.is_relative_to(rd_res):
        raise ValueError('WORKFLOW_V2_RUN_DIR_INSIDE_WORKSPACE')
    return rd_res, ws_res


def workflow_runs_root() -> Path:
    from .native_installation import storage_root
    return (storage_root() / 'workflow-runs').resolve()


def default_run_dir(workflow_id: str) -> Path:
    return (workflow_runs_root() / f'{workflow_id}-{uuid4().hex[:12]}').resolve()


def load_workflow_file(path: Path) -> dict[str, Any]:
    """Read, bound-check, and compile a standalone `tare.tools/workflow-ir/2` JSON file."""
    wf_path = Path(path)
    if wf_path.is_symlink() or not wf_path.is_file():
        raise ValueError('WORKFLOW_V2_FILE_INVALID: ' + str(path))
    with wf_path.open('rb') as stream:
        raw = stream.read(MAX_PLAN_BYTES + 1)
    if len(raw) > MAX_PLAN_BYTES:
        raise ValueError('WORKFLOW_V2_PLAN_TOO_LARGE')
    try:
        parsed = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('WORKFLOW_V2_JSON_INVALID') from exc
    return compile_workflow_v2(parsed)


def discover_workflows(workspace_root: Path) -> list[dict[str, Any]]:
    """Safely discover `.tare/workflows/*.json` files in a project workspace (read-only)."""
    ws = Path(workspace_root)
    if ws.is_symlink() or not ws.is_dir():
        raise ValueError('WORKFLOW_V2_WORKSPACE_INVALID')
    ws_res = ws.resolve()
    wf_dir = ws_res / DISCOVERY_REL_DIR
    if not wf_dir.exists():
        return []
    if wf_dir.is_symlink() or not wf_dir.is_dir():
        raise ValueError('WORKFLOW_V2_DISCOVERY_DIR_INVALID')
    _assert_no_symlink_chain(ws_res, wf_dir, 'WORKFLOW_V2_DISCOVERY_DIR_INVALID')
    entries: list[dict[str, Any]] = []
    candidates = sorted(p for p in wf_dir.iterdir() if p.suffix == '.json')[:MAX_DISCOVERED_WORKFLOWS]
    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(ws_res).as_posix()
        try:
            compiled = load_workflow_file(path)
            entries.append({
                'id': compiled['id'],
                'path': rel,
                'abs_path': str(path.resolve()),
                'title': compiled.get('title') or '',
                'revision': compiled['revision'],
                'node_count': len(compiled['nodes']),
                'operators': sorted({n['operator_ref'] for n in compiled['nodes']}),
                'params': list((compiled.get('params') or {}).keys()),
                'valid': True,
                'error': None,
            })
        except (ValueError, OSError) as exc:
            entries.append({
                'id': path.stem,
                'path': rel,
                'abs_path': str(path.resolve()),
                'title': '',
                'revision': None,
                'node_count': 0,
                'operators': [],
                'params': [],
                'valid': False,
                'error': str(exc),
            })
    return entries


def list_runs(workspace_root: Path | None = None, *, runs_root: Path | None = None,
              limit: int = 40) -> list[dict[str, Any]]:
    """Read-only listing of saved Workflow IR v2 runs under `<storage>/workflow-runs/`.

    When `workspace_root` is provided, only runs bound to that canonical workspace
    are returned. Corrupt, symlinked, or unreadable run directories are skipped.
    """
    cap = max(1, min(int(limit), 100))
    base = Path(runs_root) if runs_root is not None else workflow_runs_root()
    if base.is_symlink() or not base.is_dir():
        return []
    ws_norm: str | None = None
    if workspace_root is not None:
        ws_norm = os.path.normcase(str(Path(workspace_root).resolve()))
    items: list[dict[str, Any]] = []
    try:
        children = list(base.iterdir())
    except OSError:
        return []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        state_path = child / STATE_FILE
        if state_path.is_symlink() or not state_path.is_file():
            continue
        try:
            state = _read_state(child.resolve())
        except (ValueError, OSError, json.JSONDecodeError):
            continue
        run_ws = state.get('workspace_root') or ''
        if ws_norm is not None:
            if not isinstance(run_ws, str) or not run_ws.strip():
                continue
            try:
                if os.path.normcase(str(Path(run_ws).resolve())) != ws_norm:
                    continue
            except OSError:
                continue
        nodes = state.get('nodes') or {}
        plan = state.get('plan') or {}
        plan_nodes = plan.get('nodes') or []
        waiting_gates: list[dict[str, Any]] = []
        declined_gates: list[dict[str, Any]] = []
        unknown_nodes: list[str] = []
        succeeded = 0
        for pnode in plan_nodes:
            nid = pnode['id']
            ns = nodes.get(nid) or {}
            st = ns.get('status')
            if st == 'SUCCEEDED':
                succeeded += 1
            elif st == 'UNKNOWN':
                unknown_nodes.append(nid)
            gate = ns.get('gate')
            if isinstance(gate, dict):
                gst = gate.get('status')
                if gst == 'WAITING_FOR_HUMAN':
                    waiting_gates.append({
                        'node_id': nid,
                        'prompt': str(gate.get('prompt') or ''),
                        'request_sha256': str(gate.get('request_sha256') or ''),
                        'choices': sorted((gate.get('choices') or {}).keys()),
                    })
                elif gst == 'HUMAN_DECLINED':
                    declined_gates.append({
                        'node_id': nid,
                        'request_sha256': str(gate.get('request_sha256') or ''),
                    })
        frontier = state.get('frontier') or {}
        blocked = dict(frontier.get('blocked') or {})
        items.append({
            'run_id': str(state.get('run_id') or ''),
            'run_dir': str(child.resolve()),
            'workflow_id': str(state.get('workflow_id') or ''),
            'title': str(plan.get('title') or ''),
            'workflow_sha256': str(state.get('workflow_sha256') or ''),
            'workspace_root': run_ws,
            'status': str(state.get('status') or 'UNKNOWN'),
            'reason': state.get('reason'),
            'allow_write': bool(state.get('allow_write')),
            'max_parallel': int(state.get('max_parallel') or 1),
            'created_at': str(state.get('created_at') or ''),
            'updated_at': str(state.get('updated_at') or ''),
            'node_count': len(plan_nodes),
            'succeeded_count': succeeded,
            'waiting_gates': waiting_gates,
            'declined_gates': declined_gates,
            'blocked_nodes': blocked,
            'unknown_nodes': unknown_nodes,
        })
    items.sort(key=lambda r: (r['updated_at'], r['created_at'], r['run_id']), reverse=True)
    return items[:cap]


def _read_state(run_dir: Path) -> dict[str, Any]:
    path = regular(run_dir / STATE_FILE)
    if not path.is_file():
        raise ValueError('WORKFLOW_V2_STATE_MISSING')
    with path.open('rb') as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('WORKFLOW_V2_STATE_TOO_LARGE')
    state = json.loads(raw.decode('utf-8'))
    if not isinstance(state, dict) or state.get('schema') != RUN_SCHEMA:
        raise ValueError('WORKFLOW_V2_STATE_INVALID')
    plan = validate_workflow_v2(state['plan'])
    if sha256_canonical(plan) != state.get('workflow_sha256'):
        raise ValueError('WORKFLOW_V2_PLAN_INTEGRITY_MISMATCH')
    return state


def _save_state(run_dir: Path, state: dict[str, Any]) -> None:
    state['updated_at'] = _now()
    save_json(regular(run_dir / STATE_FILE), state)


def _initial_node_state(node: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': node['id'],
        'operator_ref': node['operator_ref'],
        'resource_class': node['resource_class'],
        'status': 'PENDING',
        'revision_epoch': 1,
        'attempts': [],
        'artifacts': {},
        'gate': None,
        'reason': None,
    }


def _upstream_digests(state: dict[str, Any], node: dict[str, Any]) -> dict[str, dict[str, str]]:
    digests: dict[str, dict[str, str]] = {}
    for dep in node['depends_on']:
        dep_state = state['nodes'][dep]
        digests[dep] = {k: v['sha256'] for k, v in sorted((dep_state.get('artifacts') or {}).items())}
    return digests


def _resolve_artifact_ref(state: dict[str, Any], ref_token: str, *, verify_disk: bool = True) -> dict[str, Any]:
    """Resolve `artifact:<node>.<name>` and optionally re-verify SHA-256 on disk."""
    body = ref_token[len('artifact:'):]
    src_node, art_name = body.split('.', 1)
    node_state = state['nodes'].get(src_node)
    if not node_state or node_state['status'] != 'SUCCEEDED':
        raise ValueError(f'WORKFLOW_V2_ARTIFACT_UNAVAILABLE: {src_node}.{art_name}')
    art = (node_state.get('artifacts') or {}).get(art_name)
    if not art:
        raise ValueError(f'WORKFLOW_V2_ARTIFACT_MISSING: {src_node}.{art_name}')
    if verify_disk:
        p = Path(art['path'])
        if p.is_symlink() or not p.is_file():
            raise ValueError(f'WORKFLOW_V2_ARTIFACT_DRIFT: {src_node}.{art_name} missing on disk')
        digest, _ = _sha256_file(p)
        if digest != art['sha256']:
            raise ValueError(f'WORKFLOW_V2_ARTIFACT_DRIFT: {src_node}.{art_name} digest changed')
    return art


def _interpolate_text(text: str, *, state: dict[str, Any], workspace: Path,
                      run_dir: Path, node_dir: Path, verify_disk: bool = True) -> str:
    params = state['params']

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token == 'workspace':
            return str(workspace)
        if token == 'run_dir':
            return str(run_dir)
        if token == 'node_dir':
            return str(node_dir)
        if token.startswith('param:'):
            pname = token[len('param:'):]
            if pname not in params:
                raise ValueError('WORKFLOW_V2_PARAM_MISSING: ' + pname)
            val = params[pname]
            if type(val) is bool:
                return 'true' if val else 'false'
            return str(val)
        if token.startswith('artifact:'):
            art = _resolve_artifact_ref(state, token, verify_disk=verify_disk)
            return str(art['path'])
        raise ValueError('WORKFLOW_V2_PLACEHOLDER_UNKNOWN: ' + token)

    out = _PLACEHOLDER_RE.sub(replace, text)
    if '\x00' in out:
        raise ValueError('WORKFLOW_V2_SUBSTITUTION_INVALID')
    return out


def _node_requires_write(node: dict[str, Any]) -> bool:
    op = node['operator_ref']
    spec = node['spec']
    if op == OP_WORK:
        return True
    if op in (OP_COMMAND, OP_SKILL):
        return bool(spec.get('mutating'))
    return False


def _observe_work_owner(state: dict[str, Any], node: dict[str, Any], *,
                        work_observer: Callable[..., dict[str, Any]] | None,
                        interrupted: bool = False) -> dict[str, Any]:
    """Inspect a `work.execute/v1` owner to decide WAITING vs RECOVERABLE vs UNKNOWN."""
    spec = node['spec']
    workspace = Path(state['workspace_root']).resolve()
    try:
        graph_path = (_confined_path(workspace, spec['graph_path'], code='WORKFLOW_V2_WORK_GRAPH_INVALID')
                      if spec.get('graph_path') else None)
        if work_observer is not None:
            info = work_observer(work_id=spec['work_id'], graph_path=graph_path,
                                 workspace_root=workspace, node=node, state=state)
        else:
            from . import work_run
            info = work_run.status(spec['work_id'], graph_path=graph_path)
    except (ValueError, OSError) as exc:
        if interrupted:
            return {'state': 'UNKNOWN', 'reason': 'WORK_STATUS_UNAVAILABLE: ' + str(exc)}
        return {'state': 'WAITING', 'reason': 'WORK_STATUS_UNAVAILABLE: ' + str(exc)}
    if not isinstance(info, dict):
        if interrupted:
            return {'state': 'UNKNOWN', 'reason': 'prior Work attempt interrupted without owner status'}
        return {'state': 'WAITING', 'reason': state['nodes'][node['id']].get('reason') or 'WORK_WAITING'}
    hw = info.get('human_wait') or {}
    if hw.get('status') in ('WAITING_FOR_HUMAN', 'HUMAN_DECLINED'):
        return {'state': 'WAITING', 'reason': 'WORK_' + hw['status']}
    ctrl = info.get('operational_control') or {}
    if ctrl.get('status') in ('PAUSED', 'PAUSE_REQUESTED'):
        return {'state': 'WAITING', 'reason': 'WORK_' + ctrl['status']}
    if interrupted and not (info.get('train') or info.get('last_run') or hw or ctrl):
        return {'state': 'UNKNOWN', 'reason': 'prior Work attempt interrupted without durable train state'}
    return {'state': 'RECOVERABLE', 'reason': 'underlying Work ready to resume'}


def _observe_skill_interrupted(state: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    """Inspect the current epoch's `procedure_state.json` before classifying an interrupted skill as UNKNOWN."""
    nid = node['id']
    ns = state['nodes'][nid]
    epoch = int(ns.get('revision_epoch', 1))
    run_dir = Path(state['run_dir']).resolve()
    proc_state_path = run_dir / 'nodes' / nid / f'procedure-e{epoch}' / 'procedure_state.json'
    if proc_state_path.is_symlink() or not proc_state_path.is_file():
        return {'state': 'UNKNOWN', 'reason': 'prior skill attempt interrupted without procedure state'}
    try:
        raw = proc_state_path.read_bytes()
        if len(raw) > 2 * 1024 * 1024:
            return {'state': 'UNKNOWN', 'reason': 'procedure state exceeds size limit'}
        pdata = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeError):
        return {'state': 'UNKNOWN', 'reason': 'unreadable procedure state after interruption'}
    pstatus = pdata.get('status') if isinstance(pdata, dict) else None
    if pstatus in ('UNKNOWN', 'NEEDS_RECONCILIATION', None):
        return {'state': 'UNKNOWN', 'reason': f'skill procedure interrupted in {pstatus or "invalid"} state'}
    return {'state': 'RECOVERABLE', 'reason': f'skill procedure recoverable ({pstatus})'}


def _observe_node(state: dict[str, Any], node: dict[str, Any], *, allow_write: bool,
                  work_observer: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Translate persisted node state + owner observations into a workflow_reducer observation."""
    nid = node['id']
    ns = state['nodes'][nid]
    status = ns['status']

    if status == 'SUCCEEDED':
        return {'state': 'SUCCEEDED'}
    if status == 'UNKNOWN':
        return {'state': 'UNKNOWN', 'reason': ns.get('reason') or 'interrupted attempt requires reconciliation'}
    if status == 'RUNNING':
        # A RUNNING marker found outside an active worker means a prior process crashed mid-node.
        op = node['operator_ref']
        if op == OP_HUMAN:
            return {'state': 'RECOVERABLE', 'reason': 'human gate interrupted before wait write'}
        if op == OP_WORK:
            return _observe_work_owner(state, node, work_observer=work_observer, interrupted=True)
        if op == OP_SKILL:
            return _observe_skill_interrupted(state, node)
        if op == OP_MEDIA:
            try:
                from . import media_comfyui
                return media_comfyui.observe_interrupted_media(state, node)
            except ImportError:
                return {'state': 'UNKNOWN', 'reason': 'prior media attempt interrupted without finalized receipt'}
        return {'state': 'UNKNOWN', 'reason': 'prior attempt interrupted without finalized receipt'}
    if status == 'WAITING':
        if node['operator_ref'] == OP_WORK:
            return _observe_work_owner(state, node, work_observer=work_observer, interrupted=False)
        gate = ns.get('gate')
        if gate and gate.get('status') == 'HUMAN_DECLINED':
            return {'state': 'WAITING', 'reason': 'HUMAN_DECLINED: reconsider or retry an upstream node'}
        return {'state': 'WAITING', 'reason': ns.get('reason') or 'WAITING_FOR_HUMAN'}
    if status == 'RECOVERABLE':
        return {'state': 'RECOVERABLE', 'reason': ns.get('reason') or 'recoverable attempt'}
    if status == 'FAILED':
        return {'state': 'FAILED', 'reason': ns.get('reason') or 'node failed'}
    if status == 'CANCELLED':
        return {'state': 'CANCELLED', 'reason': ns.get('reason') or 'node cancelled'}

    # PENDING — check write approval once upstream dependencies have succeeded so
    # an active upstream human gate reports WAITING rather than premature BLOCKED.
    deps_satisfied = all(state['nodes'][dep]['status'] == 'SUCCEEDED' for dep in node['depends_on'])
    if deps_satisfied and _node_requires_write(node) and not allow_write:
        return {'state': 'PENDING', 'ready': False,
                'reason': 'WRITE_APPROVAL_REQUIRED: pass --approve-write'}
    return {'state': 'PENDING', 'ready': True}


def _select_batch(compiled: dict[str, Any], ready_ids: list[str], max_parallel: int) -> list[str]:
    """Greedily pick up to `max_parallel` ready nodes with disjoint exclusive resources."""
    by_id = {n['id']: n for n in compiled['nodes']}
    batch: list[str] = []
    taken_exclusive: set[str] = set()
    for nid in ready_ids:
        if len(batch) >= max_parallel:
            break
        res = by_id[nid]['resource_class']
        if is_exclusive_resource(res):
            if res in taken_exclusive:
                continue
            taken_exclusive.add(res)
        batch.append(nid)
    return batch


def _resolve_python_executable(workspace: Path, venv_rel: str | None) -> str:
    if not venv_rel:
        return sys.executable
    venv_dir = _confined_path(workspace, venv_rel, code='WORKFLOW_V2_COMMAND_VENV_INVALID')
    if not venv_dir.is_dir():
        raise ValueError('WORKFLOW_V2_COMMAND_VENV_MISSING: ' + venv_rel)
    candidates = ([venv_dir / 'Scripts' / 'python.exe', venv_dir / 'bin' / 'python']
                  if os.name == 'nt' else [venv_dir / 'bin' / 'python', venv_dir / 'bin' / 'python3'])
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink():
            if cand.resolve().is_relative_to(venv_dir.resolve()):
                return str(cand.resolve())
    raise ValueError('WORKFLOW_V2_COMMAND_VENV_PYTHON_MISSING: ' + venv_rel)


def _build_command_argv(spec: dict[str, Any], *, workspace: Path, state: dict[str, Any],
                        run_dir: Path, node_dir: Path) -> list[str]:
    interpolated = [
        _interpolate_text(arg, state=state, workspace=workspace, run_dir=run_dir, node_dir=node_dir)
        for arg in spec['argv']
    ]
    runtime = spec.get('runtime', 'executable')
    if runtime == 'python':
        exe = _resolve_python_executable(workspace, spec.get('venv'))
        return [exe, *interpolated]
    if runtime == 'node':
        node_bin = shutil.which('node')
        if not node_bin:
            raise ValueError('WORKFLOW_V2_RUNTIME_MISSING: node')
        return [node_bin, *interpolated]
    return interpolated


def _build_command_env(spec: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                       run_dir: Path, node_dir: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    for k, v in (spec.get('env') or {}).items():
        env[k] = _interpolate_text(v, state=state, workspace=workspace, run_dir=run_dir, node_dir=node_dir)
    return env


def _run_sandboxed(argv: list[str], *, cwd: Path, workspace: Path, node_dir: Path,
                   attempt_dir: Path, env: dict[str, str], timeout_s: float,
                   mutating: bool, artifact_dirs: list[Path]) -> dict[str, Any]:
    """Run a command inside tare's existing OS confinement backend (MXC or bubblewrap); fail closed."""
    from . import command_protection, sandbox_secrets
    from compute_plane.managed_process import run_process

    windows = os.name == 'nt'
    backend = command_protection.probe_sandbox()
    if not backend:
        why = command_protection.no_sandbox_why() or 'OS sandbox unavailable'
        raise ValueError('WORKFLOW_V2_SANDBOX_UNAVAILABLE: ' + str(why))

    exe_path = Path(argv[0])
    if not exe_path.is_absolute():
        found = shutil.which(argv[0])
        if not found:
            raise ValueError('WORKFLOW_V2_COMMAND_NOT_FOUND: ' + argv[0])
        exe_path = Path(found)
        argv = [str(exe_path), *argv[1:]]

    runtime_roots: list[str] = []
    for base in (Path(sys.base_prefix), Path(sys.prefix), exe_path.resolve().parent):
        if base.exists():
            runtime_roots.append(str(base.resolve()))
    for art_dir in artifact_dirs:
        if art_dir.exists():
            runtime_roots.append(str(art_dir.resolve()))

    if windows:
        from compute_plane.windows_mxc import MxcPolicy, WindowsMxcProfile
        read_roots = [str(Path(os.environ['SystemRoot']).resolve()), str(workspace), *runtime_roots]
    else:
        from compute_plane import linux_bwrap
        read_roots = [*linux_bwrap.SYSTEM_ROOTS, str(workspace), *runtime_roots]

    write_roots = [str(node_dir)]
    if mutating:
        write_roots.append(str(workspace))
    read_roots = [p for p in dict.fromkeys(read_roots) if p not in write_roots]
    denied = tuple(sandbox_secrets.find([workspace], git=not mutating))

    dest = attempt_dir / 'sandbox'
    dest.mkdir(parents=True, exist_ok=True)
    if windows:
        policy = MxcPolicy(tuple(read_roots), tuple(dict.fromkeys(write_roots)), denied, registry_read=True)
        profile = WindowsMxcProfile(policy, cwd=str(cwd), environment=env)
        proc = run_process(argv, cwd=str(cwd), dest=str(dest), timeout=timeout_s,
                           env=env, max_output=MAX_STDIO_BYTES, process_factory=profile)
    else:
        policy = linux_bwrap.BwrapPolicy(tuple(read_roots), tuple(dict.fromkeys(write_roots)), denied)
        profile = linux_bwrap.LinuxBwrapProfile(policy, cwd=str(cwd), environment=env)
        proc = run_process(argv, cwd=str(cwd), dest=str(dest), timeout=timeout_s,
                           env=env, max_output=MAX_STDIO_BYTES, process_factory=profile)

    stdout = regular(dest / 'stdout.txt').read_text(encoding='utf-8', errors='replace') if (dest / 'stdout.txt').is_file() else ''
    stderr = regular(dest / 'stderr.txt').read_text(encoding='utf-8', errors='replace') if (dest / 'stderr.txt').is_file() else ''
    return {
        'exit_code': proc.get('exit_code'),
        'timeout': bool(proc.get('timeout')),
        'output_limit': bool(proc.get('output_limit')),
        'cleanup_verified': bool(proc.get('cleanup_verified')),
        'isolation_violation': bool(proc.get('isolation_violation')),
        'stdout': stdout,
        'stderr': stderr,
        'sandbox_backend': backend,
    }


def _run_unsandboxed_managed(argv: list[str], *, cwd: Path, attempt_dir: Path,
                             env: dict[str, str], timeout_s: float) -> dict[str, Any]:
    """Run an unsandboxed command via Kernel's managed process-tree runner (Windows Job / POSIX pgroup)."""
    from compute_plane.managed_process import owned_popen, run_process

    dest = regular(attempt_dir / 'proc')
    dest.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        no_win = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

        def factory(cmd, **opts):
            opts['creationflags'] = opts.get('creationflags', 0) | no_win
            return owned_popen(cmd, **opts)
    else:
        factory = owned_popen

    proc = run_process(
        argv, cwd=str(cwd), dest=str(dest), timeout=timeout_s,
        env=env, max_output=MAX_STDIO_BYTES, process_factory=factory,
    )
    stdout = regular(dest / 'stdout.txt').read_text(encoding='utf-8', errors='replace') if (dest / 'stdout.txt').is_file() else ''
    stderr = regular(dest / 'stderr.txt').read_text(encoding='utf-8', errors='replace') if (dest / 'stderr.txt').is_file() else ''
    return {
        'exit_code': proc.get('exit_code'),
        'timeout': bool(proc.get('timeout')),
        'output_limit': bool(proc.get('output_limit')),
        'cleanup_verified': bool(proc.get('cleanup_verified')),
        'isolation_violation': False,
        'stdout': stdout,
        'stderr': stderr,
        'sandbox_backend': None,
    }


def _referenced_artifact_dirs(node: dict[str, Any], state: dict[str, Any]) -> list[Path]:
    """Collect parent directories of every ancestor artifact referenced in `node['spec']`."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            for token in _PLACEHOLDER_RE.findall(value):
                if token.startswith('artifact:'):
                    art = _resolve_artifact_ref(state, token, verify_disk=True)
                    parent = Path(art['path']).parent.resolve()
                    key = str(parent)
                    if key not in seen:
                        seen.add(key)
                        dirs.append(parent)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    walk(node['spec'])
    return dirs


def _execute_command_node(node: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                          run_dir: Path, node_dir: Path, attempt_dir: Path,
                          allow_write: bool) -> dict[str, Any]:
    spec = node['spec']
    mutating = bool(spec.get('mutating'))
    if mutating and not allow_write:
        raise ValueError('WRITE_APPROVAL_REQUIRED: pass --approve-write')

    # Pre-validate all output paths before spawning the child process.
    expected_outputs: dict[str, tuple[Path, str, str]] = {}
    for out_name, decl in (node.get('outputs') or {}).items():
        rel_interp = _interpolate_text(decl['path'], state=state, workspace=workspace,
                                       run_dir=run_dir, node_dir=node_dir)
        base = workspace if decl['scope'] == 'workspace' else node_dir
        target = _confined_path(base, rel_interp, code=f'WORKFLOW_V2_OUTPUT_PATH_INVALID: {node["id"]}.{out_name}')
        expected_outputs[out_name] = (target, validate_relative_path(rel_interp), decl['scope'])

    cwd_spec = spec.get('cwd', '{workspace}')
    if cwd_spec == '{workspace}':
        cwd = workspace
    elif cwd_spec == '{run_dir}':
        cwd = run_dir
    elif cwd_spec == '{node_dir}':
        cwd = node_dir
    else:
        cwd = _confined_path(workspace, cwd_spec, code='WORKFLOW_V2_COMMAND_CWD_INVALID', allow_dot=True)
    if not cwd.is_dir():
        raise ValueError('WORKFLOW_V2_COMMAND_CWD_MISSING: ' + str(cwd))

    argv = _build_command_argv(spec, workspace=workspace, state=state, run_dir=run_dir, node_dir=node_dir)
    env = _build_command_env(spec, state=state, workspace=workspace, run_dir=run_dir, node_dir=node_dir)
    timeout_s = float(spec.get('timeout_seconds', 120.0))

    if spec.get('sandbox'):
        art_dirs = _referenced_artifact_dirs(node, state)
        proc = _run_sandboxed(argv, cwd=cwd, workspace=workspace, node_dir=node_dir,
                              attempt_dir=attempt_dir, env=env, timeout_s=timeout_s,
                              mutating=mutating, artifact_dirs=art_dirs)
    else:
        proc = _run_unsandboxed_managed(argv, cwd=cwd, attempt_dir=attempt_dir, env=env, timeout_s=timeout_s)

    regular(attempt_dir / 'stdout.txt').write_text(proc['stdout'], encoding='utf-8')
    regular(attempt_dir / 'stderr.txt').write_text(proc['stderr'], encoding='utf-8')

    if not proc['cleanup_verified']:
        return {
            'status': 'UNKNOWN',
            'reason': 'COMMAND_CLEANUP_UNVERIFIED',
            'receipt': {'exit_code': proc['exit_code'], 'timeout': proc['timeout'],
                        'cleanup_verified': False, 'sandbox_backend': proc['sandbox_backend']},
            'artifacts': {},
        }
    if proc['timeout']:
        return {
            'status': 'FAILED',
            'reason': f'COMMAND_TIMEOUT after {timeout_s}s',
            'receipt': {'exit_code': None, 'timeout': True, 'cleanup_verified': True,
                        'sandbox_backend': proc['sandbox_backend']},
            'artifacts': {},
        }
    if proc['output_limit']:
        return {
            'status': 'FAILED',
            'reason': 'COMMAND_OUTPUT_LIMIT_EXCEEDED',
            'receipt': {'exit_code': proc['exit_code'], 'output_limit': True, 'cleanup_verified': True,
                        'sandbox_backend': proc['sandbox_backend']},
            'artifacts': {},
        }
    if proc['isolation_violation']:
        return {
            'status': 'FAILED',
            'reason': 'COMMAND_SANDBOX_VIOLATION',
            'receipt': {'exit_code': proc['exit_code'], 'isolation_violation': True,
                        'cleanup_verified': True, 'sandbox_backend': proc['sandbox_backend']},
            'artifacts': {},
        }
    if proc['exit_code'] != 0:
        tail = proc['stderr'].strip().splitlines()[-1] if proc['stderr'].strip() else ''
        return {
            'status': 'FAILED',
            'reason': f'COMMAND_EXIT_{proc["exit_code"]}' + (': ' + tail[:240] if tail else ''),
            'receipt': {'exit_code': proc['exit_code'], 'cleanup_verified': True,
                        'sandbox_backend': proc['sandbox_backend']},
            'artifacts': {},
        }

    artifacts: dict[str, dict[str, Any]] = {}
    for out_name, (target, rel_clean, scope) in expected_outputs.items():
        base = workspace if scope == 'workspace' else node_dir
        verified = _assert_no_symlink_chain(base, target, f'WORKFLOW_V2_OUTPUT_SYMLINK: {node["id"]}.{out_name}')
        if not verified.is_file():
            return {
                'status': 'FAILED',
                'reason': f'WORKFLOW_V2_OUTPUT_MISSING: {node["id"]}.{out_name} ({rel_clean})',
                'receipt': {'exit_code': 0, 'sandbox_backend': proc['sandbox_backend']},
                'artifacts': {},
            }
        digest, size = _sha256_file(verified)
        artifacts[out_name] = {
            'path': str(verified),
            'rel_path': rel_clean,
            'scope': scope,
            'sha256': digest,
            'size_bytes': size,
        }

    return {
        'status': 'SUCCEEDED',
        'reason': None,
        'receipt': {'exit_code': 0, 'cleanup_verified': True, 'sandbox_backend': proc['sandbox_backend'],
                    'stdout_bytes': len(proc['stdout'].encode('utf-8')),
                    'stderr_bytes': len(proc['stderr'].encode('utf-8'))},
        'artifacts': artifacts,
    }


def _open_human_gate(node: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                     run_dir: Path, node_dir: Path) -> dict[str, Any]:
    spec = node['spec']
    prompt = _interpolate_text(spec['prompt'], state=state, workspace=workspace,
                               run_dir=run_dir, node_dir=node_dir)
    review_items = []
    for ref in spec.get('review_artifacts', []):
        token = ref[1:-1]
        art = _resolve_artifact_ref(state, token, verify_disk=True)
        review_items.append({'ref': ref, 'path': art['path'], 'sha256': art['sha256'], 'size_bytes': art['size_bytes']})
    choices_info: dict[str, dict[str, Any]] | None = None
    if spec.get('choices'):
        choices_info = {}
        for cid, ref in spec['choices'].items():
            token = ref[1:-1]
            art = _resolve_artifact_ref(state, token, verify_disk=True)
            choices_info[cid] = {'ref': ref, 'path': art['path'], 'sha256': art['sha256'],
                                 'rel_path': art['rel_path'], 'scope': art['scope'], 'size_bytes': art['size_bytes']}
    request_round = 1
    revision_epoch = int(state['nodes'][node['id']].get('revision_epoch', 1))
    params_sha256 = sha256_canonical(state['params'])
    digest = sha256_canonical({
        'run_id': state['run_id'],
        'workflow_sha256': state['workflow_sha256'],
        'node_id': node['id'],
        'revision_epoch': revision_epoch,
        'params_sha256': params_sha256,
        'request_round': request_round,
        'prompt': prompt,
        'review_artifacts': review_items,
        'choices': choices_info,
    })
    gate = {
        'status': 'WAITING_FOR_HUMAN',
        'request_sha256': digest,
        'revision_epoch': revision_epoch,
        'params_sha256': params_sha256,
        'request_round': request_round,
        'prompt': prompt,
        'review_artifacts': review_items,
        'choices': choices_info,
        'answer': None,
        'selected_choice': None,
        'selected_artifact': None,
        'note': '',
        'prior_decisions': [],
        'last_command': None,
    }
    return {
        'status': 'WAITING',
        'reason': 'WAITING_FOR_HUMAN',
        'gate': gate,
        'receipt': {'request_sha256': digest, 'request_round': request_round},
        'artifacts': {},
    }


def _execute_work_node(node: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                       allow_write: bool, resume: bool,
                       work_runner: Callable[..., dict[str, Any]] | None) -> dict[str, Any]:
    if not allow_write:
        raise ValueError('WRITE_APPROVAL_REQUIRED: pass --approve-write')
    spec = node['spec']
    graph_path = (_confined_path(workspace, spec['graph_path'], code='WORKFLOW_V2_WORK_GRAPH_INVALID')
                  if spec.get('graph_path') else None)
    if work_runner is not None:
        receipt = work_runner(node=node, workspace_root=workspace, graph_path=graph_path,
                              resume=resume, state=state)
    else:
        from . import work_run
        options: dict[str, Any] = {'repository_root': workspace, 'resume': resume}
        if graph_path is not None:
            options['graph_path'] = graph_path
        if not resume:
            if spec.get('native_deployment'):
                options['deployment'] = spec['native_deployment']
            if spec.get('wait_before_implement'):
                options['wait_before_implement'] = spec['wait_before_implement']
            if spec.get('unlimited'):
                options['unlimited'] = True
            if spec.get('limits'):
                options['limits'] = spec['limits']
        receipt = work_run.run_work(spec['work_id'], **options)

    rstatus = (receipt or {}).get('status')
    if rstatus == 'SETTLED':
        return {'status': 'SUCCEEDED', 'reason': None, 'receipt': receipt, 'artifacts': {}}
    if rstatus in ('PAUSED', 'WAITING_FOR_HUMAN', 'HUMAN_DECLINED'):
        return {'status': 'WAITING', 'reason': f'WORK_{rstatus}', 'receipt': receipt, 'artifacts': {}}
    if rstatus == 'CANCELLED':
        return {'status': 'CANCELLED', 'reason': 'WORK_CANCELLED', 'receipt': receipt, 'artifacts': {}}
    return {
        'status': 'FAILED',
        'reason': f'WORK_{rstatus or "FAILED"}' + (': ' + str(receipt.get('error')) if receipt and receipt.get('error') else ''),
        'receipt': receipt,
        'artifacts': {},
    }


def _execute_skill_node(node: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                        run_dir: Path, node_dir: Path, allow_write: bool, resume: bool,
                        skill_runner: Callable[..., dict[str, Any]] | None) -> dict[str, Any]:
    spec = node['spec']
    mutating = bool(spec.get('mutating'))
    if mutating and not allow_write:
        raise ValueError('WRITE_APPROVAL_REQUIRED: pass --approve-write')

    target_rel = validate_relative_path(
        _interpolate_text(spec['target'], state=state, workspace=workspace, run_dir=run_dir, node_dir=node_dir),
        code='WORKFLOW_V2_SKILL_TARGET_INVALID',
    )
    target_abs = _confined_path(workspace, target_rel, code='WORKFLOW_V2_SKILL_TARGET_INVALID')
    prompt = _interpolate_text(spec['prompt'], state=state, workspace=workspace, run_dir=run_dir, node_dir=node_dir)
    proc_params = {
        k: _interpolate_text(v, state=state, workspace=workspace, run_dir=run_dir, node_dir=node_dir)
        for k, v in (spec.get('params') or {}).items()
    }
    epoch = int(state['nodes'][node['id']].get('revision_epoch', 1))
    proc_run_dir = node_dir / f'procedure-e{epoch}'
    proc_run_dir.mkdir(parents=True, exist_ok=True)

    if skill_runner is not None:
        receipt = skill_runner(
            node=node, workspace_root=workspace, target=target_rel, prompt=prompt,
            params=proc_params, run_dir=proc_run_dir, allow_write=mutating and allow_write,
            resume=resume, state=state,
        )
    else:
        from . import skill_procedure as proc
        min_model_class = None
        skill_meta: dict[str, Any] = {}
        if spec.get('spec_file'):
            spec_path = _confined_path(workspace, spec['spec_file'], code='WORKFLOW_V2_SKILL_SPEC_INVALID')
            skill_root = _confined_path(workspace, spec['skill_root'], code='WORKFLOW_V2_SKILL_ROOT_INVALID', allow_dot=True)
            proc_spec = proc.load_procedure_spec_file(spec_path)
            if proc_spec['procedure_id'] != spec['procedure_id']:
                raise ValueError('WORKFLOW_V2_SKILL_PROCEDURE_ID_MISMATCH')
            probe = proc.probe_procedure_contract(proc_spec, skill_root)
            if probe['status'] != 'COMPATIBLE':
                raise ValueError(f"WORKFLOW_V2_SKILL_CONTRACT_BROKEN: {probe.get('failed_step')}")
            contract_status = 'VERIFIED'
        else:
            skill_meta = proc.resolve_managed_skill_for_procedure(
                spec['skill'], spec['procedure_id'], verify_contract=bool(spec.get('verify_contract'))
            )
            proc_spec = skill_meta['spec']
            skill_root = Path(skill_meta['skill_root'])
            contract_status = skill_meta['contract_status']
            min_model_class = skill_meta.get('min_model_class')
        route_name, deployment = proc.resolve_procedure_deployment(
            route=spec.get('route'),
            min_model_class=min_model_class,
            role='implementer',
            require_multimodal=proc.procedure_requires_multimodal(proc_spec),
        )
        model_name = (deployment.get('native_profile') or {}).get('model')
        plan_fn, review_fn = proc.make_model_hooks(deployment, procedure_id=proc_spec['procedure_id'], role='implementer')
        receipt = proc.run_procedure(
            proc_spec,
            workspace_root=workspace,
            target_file=target_rel,
            prompt=prompt,
            skill_root=skill_root,
            run_dir=proc_run_dir,
            plan_fn=plan_fn,
            review_fn=review_fn,
            params=proc_params,
            allow_write=bool(mutating and allow_write),
            max_revisions=spec.get('max_revisions'),
            contract_status=contract_status,
            skill_origin_git_head=skill_meta.get('origin_git_head'),
            skill_snapshot_id=skill_meta.get('snapshot_id'),
            resume=resume,
            route_name=route_name,
            model_name=model_name,
        )

    rstatus = (receipt or {}).get('status')
    if rstatus in ('UNKNOWN', 'NEEDS_RECONCILIATION'):
        return {'status': 'UNKNOWN', 'reason': f'SKILL_PROCEDURE_{rstatus}', 'receipt': receipt, 'artifacts': {}}
    dry_ok = (not mutating and (rstatus in ('DRY_RUN_PASSED', 'DRY_RUN_ONLY')
                                or (rstatus == 'BLOCKED' and bool((receipt or {}).get('awaiting_write_approval')))))
    if rstatus == 'ACCEPTED' or dry_ok:
        artifacts: dict[str, dict[str, Any]] = {}
        if target_abs.is_file() and not target_abs.is_symlink():
            tdigest, tsize = _sha256_file(target_abs)
            artifacts['target'] = {
                'path': str(target_abs),
                'rel_path': target_rel,
                'scope': 'workspace' if mutating else 'run',
                'sha256': tdigest,
                'size_bytes': tsize,
            }
        rec_arts = (receipt or {}).get('artifacts') if isinstance((receipt or {}).get('artifacts'), dict) else {}
        raw_art = (rec_arts.get('after_artifact') or rec_arts.get('baseline_artifact')
                   or (receipt or {}).get('artifact_path') or (receipt or {}).get('final_artifact'))
        if isinstance(raw_art, str) and raw_art:
            art_p = Path(raw_art)
            if art_p.is_file() and not art_p.is_symlink() and art_p.resolve().is_relative_to(proc_run_dir.resolve()):
                adigest, asize = _sha256_file(art_p.resolve())
                artifacts['artifact'] = {
                    'path': str(art_p.resolve()),
                    'rel_path': art_p.resolve().relative_to(node_dir.resolve()).as_posix(),
                    'scope': 'run',
                    'sha256': adigest,
                    'size_bytes': asize,
                }
        return {'status': 'SUCCEEDED', 'reason': None, 'receipt': receipt, 'artifacts': artifacts}
    return {
        'status': 'FAILED',
        'reason': f'SKILL_PROCEDURE_{rstatus or "FAILED"}',
        'receipt': receipt,
        'artifacts': {},
    }


def _execute_media_node(node: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                        run_dir: Path, node_dir: Path, attempt_dir: Path, resume: bool,
                        media_runner: Callable[..., dict[str, Any]] | None) -> dict[str, Any]:
    if media_runner is not None:
        return media_runner(node=node, state=state, workspace_root=workspace,
                            run_dir=run_dir, node_dir=node_dir, attempt_dir=attempt_dir, resume=resume)
    try:
        from . import media_comfyui  # pragma: no cover - added in PR 2
    except ImportError as exc:
        raise ValueError(
            'WORKFLOW_V2_OPERATOR_UNAVAILABLE: media.generate/v1 comfyui backend is not installed yet'
        ) from exc
    return media_comfyui.run_media_node(
        node=node, state=state, workspace_root=workspace,
        run_dir=run_dir, node_dir=node_dir, attempt_dir=attempt_dir, resume=resume,
    )


def create_run(plan: dict[str, Any], *, workspace_root: Path, run_dir: Path | None = None,
               params: dict[str, Any] | None = None, from_cli: bool = False,
               allow_write: bool = False, max_parallel: int = 1) -> dict[str, Any]:
    """Create a durable workflow v2 run directory and initial state without executing nodes."""
    if type(max_parallel) is not int or not (1 <= max_parallel <= MAX_PARALLEL_LIMIT):
        raise ValueError('WORKFLOW_V2_MAX_PARALLEL_INVALID')
    if type(allow_write) is not bool:
        raise ValueError('WORKFLOW_V2_ALLOW_WRITE_INVALID')
    compiled = compile_workflow_v2(plan)
    resolved_params = resolve_params(compiled, params, from_cli=from_cli)
    target_dir = Path(run_dir) if run_dir is not None else default_run_dir(compiled['id'])
    rd_res, ws_res = _check_run_dir(target_dir, workspace_root)
    if (rd_res / STATE_FILE).exists():
        raise ValueError('WORKFLOW_V2_RUN_DIR_ALREADY_EXISTS')
    rd_res.mkdir(parents=True, exist_ok=True)
    with custody_lock(rd_res):
        if (rd_res / STATE_FILE).exists():
            raise ValueError('WORKFLOW_V2_RUN_DIR_ALREADY_EXISTS')
        now = _now()
        state: dict[str, Any] = {
            'schema': RUN_SCHEMA,
            'run_id': uuid4().hex,
            'workflow_id': compiled['id'],
            'workflow_sha256': sha256_canonical(compiled),
            'plan': compiled,
            'workspace_root': str(ws_res),
            'run_dir': str(rd_res),
            'params': resolved_params,
            'allow_write': allow_write,
            'write_approved_at': now if allow_write else None,
            'max_parallel': max_parallel,
            'status': 'READY',
            'reason': None,
            'nodes': {n['id']: _initial_node_state(n) for n in compiled['nodes']},
            'frontier': None,
            'created_at': now,
            'updated_at': now,
        }
        reducer_plan = to_reducer_plan(compiled)
        obs = {n['id']: _observe_node(state, n, allow_write=allow_write) for n in compiled['nodes']}
        state['frontier'] = reduce_workflow(reducer_plan, obs)
        _save_state(rd_res, state)
        return deepcopy(state)


def inspect_run(run_dir: Path, *,
                work_observer: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Strictly read-only observation of a saved workflow v2 run."""
    rd = Path(run_dir)
    if rd.is_symlink() or not rd.is_dir():
        raise ValueError('WORKFLOW_V2_RUN_DIR_INVALID')
    rd_res = rd.resolve()
    state = _read_state(rd_res)
    compiled = state['plan']
    reducer_plan = to_reducer_plan(compiled)
    obs = {n['id']: _observe_node(state, n, allow_write=bool(state['allow_write']),
                                  work_observer=work_observer) for n in compiled['nodes']}
    frontier = reduce_workflow(reducer_plan, obs)
    view = deepcopy(state)
    view['frontier'] = frontier
    return view


def execute_run(run_dir: Path, *, allow_write: bool | None = None, max_parallel: int | None = None,
                work_runner: Callable[..., dict[str, Any]] | None = None,
                work_observer: Callable[..., dict[str, Any]] | None = None,
                skill_runner: Callable[..., dict[str, Any]] | None = None,
                media_runner: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Execute or resume a durable workflow v2 run until terminal, waiting, blocked, or UNKNOWN."""
    rd = Path(run_dir)
    if rd.is_symlink() or not rd.is_dir():
        raise ValueError('WORKFLOW_V2_RUN_DIR_INVALID')
    rd_res = rd.resolve()
    if max_parallel is not None and (type(max_parallel) is not int or not (1 <= max_parallel <= MAX_PARALLEL_LIMIT)):
        raise ValueError('WORKFLOW_V2_MAX_PARALLEL_INVALID')
    if allow_write is not None and type(allow_write) is not bool:
        raise ValueError('WORKFLOW_V2_ALLOW_WRITE_INVALID')

    state_mutex = threading.Lock()
    # Hold custody_lock for the entire dispatch loop so no concurrent resume,
    # reconcile, retry-node, or gate mutation can race against live workers.
    with custody_lock(rd_res):
        while True:
            state = _read_state(rd_res)
            ws_res = Path(state['workspace_root']).resolve()
            if not ws_res.is_dir():
                raise ValueError('WORKFLOW_V2_WORKSPACE_INVALID')
            if allow_write is True and not state['allow_write']:
                state['allow_write'] = True
                state['write_approved_at'] = _now()
            eff_allow_write = bool(state['allow_write']) if allow_write is None else bool(allow_write)
            eff_parallel = max_parallel if max_parallel is not None else int(state.get('max_parallel', 1))
            state['max_parallel'] = eff_parallel

            compiled = state['plan']
            by_id = {n['id']: n for n in compiled['nodes']}
            reducer_plan = to_reducer_plan(compiled)
            obs = {n['id']: _observe_node(state, n, allow_write=eff_allow_write,
                                          work_observer=work_observer) for n in compiled['nodes']}
            decision = reduce_workflow(reducer_plan, obs)
            state['frontier'] = decision

            if decision['status'] == 'COMPLETED':
                state['status'] = 'COMPLETED'
                state['reason'] = None
                _save_state(rd_res, state)
                return deepcopy(state)
            if decision['status'] == 'NEEDS_RECONCILIATION':
                # Materialize interrupted RUNNING nodes as UNKNOWN explicitly on disk.
                for nid, ns in state['nodes'].items():
                    if ns['status'] == 'RUNNING' and obs[nid]['state'] == 'UNKNOWN':
                        ns['status'] = 'UNKNOWN'
                        ns['reason'] = obs[nid].get('reason') or 'prior attempt interrupted without finalized receipt'
                state['status'] = 'NEEDS_RECONCILIATION'
                state['reason'] = 'One or more nodes require explicit reconciliation.'
                _save_state(rd_res, state)
                return deepcopy(state)
            if decision['status'] in ('WAITING', 'BLOCKED'):
                state['status'] = decision['status']
                state['reason'] = None if decision['status'] == 'WAITING' else 'Workflow blocked.'
                _save_state(rd_res, state)
                return deepcopy(state)

            if decision['status'] == 'RECOVER':
                batch_ids = [decision['next_node']]
                is_resume = True
            else:
                batch_ids = _select_batch(compiled, decision['ready'], eff_parallel)
                is_resume = False

            # Write-ahead reservation of the entire selected batch before spawning workers.
            dispatch_items: list[tuple[dict[str, Any], str, Path, Path, bool]] = []
            for nid in batch_ids:
                node = by_id[nid]
                ns = state['nodes'][nid]
                attempt_id = uuid4().hex[:16]
                node_dir = rd_res / 'nodes' / nid
                node_dir.mkdir(parents=True, exist_ok=True)
                # Host logs and sandbox scratch stay outside child-writable node_dir.
                attempt_dir = rd_res / 'host' / nid / attempt_id
                attempt_dir.mkdir(parents=True, exist_ok=True)
                attempt_rec = {
                    'attempt_id': attempt_id,
                    'revision_epoch': ns['revision_epoch'],
                    'resume': is_resume,
                    'started_at': _now(),
                    'ended_at': None,
                    'status': 'RUNNING',
                    'resource_class': node['resource_class'],
                    'upstream_digests': _upstream_digests(state, node),
                    'receipt': None,
                    'error': None,
                }
                ns['status'] = 'RUNNING'
                ns['reason'] = None
                ns['attempts'].append(attempt_rec)
                dispatch_items.append((deepcopy(node), attempt_id, node_dir, attempt_dir, is_resume))
            state['status'] = 'RUNNING'
            state['reason'] = None
            state_snapshot = deepcopy(state)
            _save_state(rd_res, state)

            # Execute reserved node(s); worker threads never mutate shared state directly.
            def _run_one(item: tuple[dict[str, Any], str, Path, Path, bool]) -> tuple[str, str, dict[str, Any]]:
                node, attempt_id, node_dir, attempt_dir, resume_flag = item
                op = node['operator_ref']
                try:
                    if op == OP_COMMAND:
                        res = _execute_command_node(
                            node, state=state_snapshot, workspace=ws_res, run_dir=rd_res,
                            node_dir=node_dir, attempt_dir=attempt_dir, allow_write=eff_allow_write,
                        )
                    elif op == OP_HUMAN:
                        res = _open_human_gate(
                            node, state=state_snapshot, workspace=ws_res, run_dir=rd_res, node_dir=node_dir,
                        )
                    elif op == OP_WORK:
                        res = _execute_work_node(
                            node, state=state_snapshot, workspace=ws_res,
                            allow_write=eff_allow_write, resume=resume_flag, work_runner=work_runner,
                        )
                    elif op == OP_SKILL:
                        res = _execute_skill_node(
                            node, state=state_snapshot, workspace=ws_res, run_dir=rd_res, node_dir=node_dir,
                            allow_write=eff_allow_write, resume=resume_flag, skill_runner=skill_runner,
                        )
                    elif op == OP_MEDIA:
                        res = _execute_media_node(
                            node, state=state_snapshot, workspace=ws_res, run_dir=rd_res,
                            node_dir=node_dir, attempt_dir=attempt_dir, resume=resume_flag,
                            media_runner=media_runner,
                        )
                    else:
                        raise ValueError('WORKFLOW_V2_UNSUPPORTED_OPERATOR: ' + op)
                    return node['id'], attempt_id, res
                except ValueError as exc:
                    return node['id'], attempt_id, {
                        'status': 'FAILED', 'reason': str(exc), 'receipt': None, 'artifacts': {},
                    }
                except Exception as exc:
                    # Unexpected runtime failure after reservation: mark UNKNOWN fail-closed.
                    return node['id'], attempt_id, {
                        'status': 'UNKNOWN',
                        'reason': f'{type(exc).__name__}: {exc}',
                        'receipt': None,
                        'artifacts': {},
                    }

            def _commit_outcome(nid: str, attempt_id: str, res: dict[str, Any]) -> None:
                with state_mutex:
                    cur = _read_state(rd_res)
                    ns = cur['nodes'][nid]
                    attempt = next((a for a in reversed(ns['attempts']) if a['attempt_id'] == attempt_id), None)
                    if attempt is None or attempt['status'] != 'RUNNING':
                        return
                    attempt['ended_at'] = _now()
                    attempt['status'] = res['status']
                    attempt['receipt'] = res.get('receipt')
                    attempt['error'] = res.get('reason')
                    ns['status'] = res['status']
                    ns['reason'] = res.get('reason')
                    if 'gate' in res:
                        ns['gate'] = res['gate']
                    if res.get('artifacts'):
                        ns['artifacts'] = res['artifacts']
                    _save_state(rd_res, cur)

            if len(dispatch_items) == 1:
                nid, aid, outcome = _run_one(dispatch_items[0])
                _commit_outcome(nid, aid, outcome)
            else:
                with ThreadPoolExecutor(max_workers=len(dispatch_items)) as pool:
                    futures = [pool.submit(_run_one, item) for item in dispatch_items]
                    for fut in as_completed(futures):
                        nid, aid, outcome = fut.result()
                        _commit_outcome(nid, aid, outcome)


def answer_gate(run_dir: Path, node_id: str, expected_digest: str, decision: str, *,
                select: str | None = None, note: str = '') -> dict[str, Any]:
    """Answer (`approve`, `decline`, `reconsider`) a `human.gate/v1` node with CAS protection."""
    if decision not in ('approve', 'decline', 'reconsider'):
        raise ValueError('WORKFLOW_V2_GATE_DECISION_INVALID')
    if not isinstance(expected_digest, str) or len(expected_digest) != 64:
        raise ValueError('WORKFLOW_V2_GATE_EXPECTED_INVALID')
    if not isinstance(note, str) or len(note.encode('utf-8')) > MAX_NOTE_BYTES or '\x00' in note:
        raise ValueError('WORKFLOW_V2_GATE_NOTE_INVALID')
    rd = Path(run_dir)
    if rd.is_symlink() or not rd.is_dir():
        raise ValueError('WORKFLOW_V2_RUN_DIR_INVALID')
    rd_res = rd.resolve()

    with custody_lock(rd_res):
        state = _read_state(rd_res)
        if node_id not in state['nodes']:
            raise ValueError('WORKFLOW_V2_NODE_UNKNOWN: ' + node_id)
        ns = state['nodes'][node_id]
        if ns['operator_ref'] != OP_HUMAN:
            raise ValueError('WORKFLOW_V2_NODE_NOT_HUMAN_GATE: ' + node_id)
        gate = ns.get('gate')
        if not isinstance(gate, dict):
            raise ValueError('WORKFLOW_V2_GATE_NOT_OPEN: ' + node_id)

        request = {'decision': decision, 'expected': expected_digest, 'select': select, 'note': note}
        if gate.get('last_command') == request:
            return deepcopy(gate)
        if expected_digest != gate['request_sha256']:
            raise ValueError('WORKFLOW_V2_GATE_STALE_TOKEN')
        if gate.get('params_sha256') and gate['params_sha256'] != sha256_canonical(state['params']):
            raise ValueError('WORKFLOW_V2_GATE_STALE_PARAMS')

        if decision == 'approve':
            if gate['status'] != 'WAITING_FOR_HUMAN':
                raise ValueError('WORKFLOW_V2_GATE_NOT_WAITING')
            choices = gate.get('choices')
            if choices:
                if not select or select not in choices:
                    raise ValueError('WORKFLOW_V2_GATE_SELECTION_REQUIRED' if not select
                                     else 'WORKFLOW_V2_GATE_SELECTION_INVALID: ' + str(select))
                chosen = choices[select]
                chosen_path = Path(chosen['path'])
                if chosen_path.is_symlink() or not chosen_path.is_file():
                    raise ValueError('WORKFLOW_V2_ARTIFACT_DRIFT: selected artifact missing')
                digest, size = _sha256_file(chosen_path)
                if digest != chosen['sha256']:
                    raise ValueError('WORKFLOW_V2_ARTIFACT_DRIFT: selected artifact digest changed')
                selected_art = {
                    'path': chosen['path'],
                    'rel_path': chosen['rel_path'],
                    'scope': chosen['scope'],
                    'sha256': digest,
                    'size_bytes': size,
                    'choice': select,
                }
                ns['artifacts'] = {'selected': selected_art}
                gate['selected_choice'] = select
                gate['selected_artifact'] = selected_art
            elif select is not None:
                raise ValueError('WORKFLOW_V2_GATE_UNEXPECTED_SELECTION')
            gate['status'] = 'HUMAN_APPROVED'
            gate['answer'] = {'decision': 'approve', 'select': select, 'note': note, 'at': _now()}
            gate['note'] = note
            gate['last_command'] = request
            ns['status'] = 'SUCCEEDED'
            ns['reason'] = None
        elif decision == 'decline':
            if gate['status'] != 'WAITING_FOR_HUMAN':
                raise ValueError('WORKFLOW_V2_GATE_NOT_WAITING')
            if select is not None:
                raise ValueError('WORKFLOW_V2_GATE_UNEXPECTED_SELECTION')
            gate['status'] = 'HUMAN_DECLINED'
            gate['answer'] = {'decision': 'decline', 'select': None, 'note': note, 'at': _now()}
            gate['note'] = note
            gate['last_command'] = request
            ns['status'] = 'WAITING'
            ns['reason'] = 'HUMAN_DECLINED'
        else:  # reconsider
            if gate['status'] != 'HUMAN_DECLINED':
                raise ValueError('WORKFLOW_V2_GATE_RECONSIDER_REQUIRES_DECLINED')
            if select is not None:
                raise ValueError('WORKFLOW_V2_GATE_UNEXPECTED_SELECTION')
            for item in gate.get('review_artifacts') or []:
                p = Path(item['path'])
                if p.is_symlink() or not p.is_file() or _sha256_file(p)[0] != item['sha256']:
                    raise ValueError('WORKFLOW_V2_ARTIFACT_DRIFT: review artifact changed before reconsider')
            for cid, item in (gate.get('choices') or {}).items():
                p = Path(item['path'])
                if p.is_symlink() or not p.is_file() or _sha256_file(p)[0] != item['sha256']:
                    raise ValueError(f'WORKFLOW_V2_ARTIFACT_DRIFT: choice {cid} changed before reconsider')
            gate['prior_decisions'].append({
                'request_round': gate['request_round'],
                'request_sha256': gate['request_sha256'],
                'answer': deepcopy(gate['answer']),
                'reconsidered_at': _now(),
                'note': note,
            })
            gate['request_round'] += 1
            revision_epoch = int(ns.get('revision_epoch', 1))
            params_sha256 = sha256_canonical(state['params'])
            new_digest = sha256_canonical({
                'run_id': state['run_id'],
                'workflow_sha256': state['workflow_sha256'],
                'node_id': node_id,
                'revision_epoch': revision_epoch,
                'params_sha256': params_sha256,
                'request_round': gate['request_round'],
                'prompt': gate['prompt'],
                'review_artifacts': gate['review_artifacts'],
                'choices': gate['choices'],
            })
            gate['request_sha256'] = new_digest
            gate['revision_epoch'] = revision_epoch
            gate['params_sha256'] = params_sha256
            gate['status'] = 'WAITING_FOR_HUMAN'
            gate['answer'] = None
            gate['selected_choice'] = None
            gate['selected_artifact'] = None
            gate['note'] = note
            gate['last_command'] = request
            ns['status'] = 'WAITING'
            ns['reason'] = 'WAITING_FOR_HUMAN'

        compiled = state['plan']
        obs = {n['id']: _observe_node(state, n, allow_write=bool(state['allow_write'])) for n in compiled['nodes']}
        state['frontier'] = reduce_workflow(to_reducer_plan(compiled), obs)
        state['status'] = state['frontier']['status']
        _save_state(rd_res, state)
        return deepcopy(gate)


def retry_node(run_dir: Path, node_id: str, *, param_overrides: dict[str, Any] | None = None,
               from_cli: bool = False) -> dict[str, Any]:
    """Reset `node_id` and its transitive downstream dependents to PENDING without touching unrelated nodes."""
    rd = Path(run_dir)
    if rd.is_symlink() or not rd.is_dir():
        raise ValueError('WORKFLOW_V2_RUN_DIR_INVALID')
    rd_res = rd.resolve()

    with custody_lock(rd_res):
        state = _read_state(rd_res)
        compiled = state['plan']
        if node_id not in state['nodes']:
            raise ValueError('WORKFLOW_V2_NODE_UNKNOWN: ' + node_id)
        for nid, ns in state['nodes'].items():
            if ns['status'] in ('RUNNING', 'UNKNOWN'):
                raise ValueError(f'WORKFLOW_V2_RETRY_BLOCKED_BY_ACTIVE_OR_UNKNOWN: {nid} ({ns["status"]})')

        new_params = dict(state['params'])
        changed_params: set[str] = set()
        if param_overrides:
            merged = dict(state['params'])
            declared = compiled.get('params') or {}
            for k, v in param_overrides.items():
                if k not in declared:
                    raise ValueError('WORKFLOW_V2_PARAM_UNKNOWN: ' + k)
                merged[k] = v
            new_params = resolve_params(compiled, merged, from_cli=from_cli)
            changed_params = {k for k in new_params if new_params[k] != state['params'].get(k)}

        affected = {node_id} | descendants_of(compiled, node_id)
        if changed_params:
            # Invalidate any open human gates (and their dependents) so stale
            # approval tokens from prior parameter values cannot authorize new params.
            for gid, gns in state['nodes'].items():
                if gns['operator_ref'] == OP_HUMAN and gns['status'] == 'WAITING':
                    affected.add(gid)
                    affected.update(descendants_of(compiled, gid))
            # Fail closed if changing a run-level parameter would leave settled outputs
            # outside the retried subgraph produced under stale parameter values.
            conflict_nodes: list[str] = []
            conflict_params: set[str] = set()
            for node in compiled['nodes']:
                nid = node['id']
                if nid in affected:
                    continue
                nst = state['nodes'][nid]['status']
                if nst == 'PENDING':
                    continue
                overlap = referenced_params(node) & changed_params
                if overlap:
                    conflict_nodes.append(f'{nid} ({nst})')
                    conflict_params.update(overlap)
            if conflict_nodes:
                raise ValueError(
                    'WORKFLOW_V2_RETRY_PARAM_CONFLICT: cannot change '
                    + ', '.join(sorted(conflict_params))
                    + ' while settled node(s) outside the retried subgraph depend on them: '
                    + ', '.join(conflict_nodes)
                    + '. Start a new workflow run instead, or use separate parameters per branch.'
                )
            state['params'] = new_params
        reset_order = [n['id'] for n in compiled['nodes'] if n['id'] in affected]
        for nid in reset_order:
            ns = state['nodes'][nid]
            ns['status'] = 'PENDING'
            ns['revision_epoch'] = int(ns.get('revision_epoch', 1)) + 1
            ns['artifacts'] = {}
            ns['gate'] = None
            ns['reason'] = f'invalidated by retry-node {node_id}'

        obs = {n['id']: _observe_node(state, n, allow_write=bool(state['allow_write'])) for n in compiled['nodes']}
        state['frontier'] = reduce_workflow(to_reducer_plan(compiled), obs)
        state['status'] = state['frontier']['status']
        state['reason'] = None
        _save_state(rd_res, state)
        return {'reset_nodes': reset_order, 'params': deepcopy(state['params']),
                'status': state['status'], 'frontier': deepcopy(state['frontier'])}


def reconcile_node(run_dir: Path, node_id: str, *, resolution: str) -> dict[str, Any]:
    """Explicitly resolve an `UNKNOWN` node (`reset` to PENDING or `fail` to FAILED)."""
    if resolution not in ('reset', 'fail'):
        raise ValueError('WORKFLOW_V2_RECONCILE_RESOLUTION_INVALID')
    rd = Path(run_dir)
    if rd.is_symlink() or not rd.is_dir():
        raise ValueError('WORKFLOW_V2_RUN_DIR_INVALID')
    rd_res = rd.resolve()

    with custody_lock(rd_res):
        state = _read_state(rd_res)
        if node_id not in state['nodes']:
            raise ValueError('WORKFLOW_V2_NODE_UNKNOWN: ' + node_id)
        ns = state['nodes'][node_id]
        if ns['status'] not in ('UNKNOWN', 'RUNNING'):
            raise ValueError(f'WORKFLOW_V2_RECONCILE_REQUIRES_UNKNOWN: {node_id} is {ns["status"]}')
        if ns['attempts']:
            ns['attempts'][-1]['reconciled_at'] = _now()
            ns['attempts'][-1]['reconciliation'] = resolution
            if ns['attempts'][-1]['ended_at'] is None:
                ns['attempts'][-1]['ended_at'] = _now()
            ns['attempts'][-1]['status'] = 'RECONCILED_' + resolution.upper()
        if resolution == 'reset':
            ns['status'] = 'PENDING'
            ns['revision_epoch'] = int(ns.get('revision_epoch', 1)) + 1
            ns['artifacts'] = {}
            ns['gate'] = None
            ns['reason'] = 'reconciled: reset to PENDING'
        else:
            ns['status'] = 'FAILED'
            ns['reason'] = 'reconciled: marked FAILED'

        compiled = state['plan']
        obs = {n['id']: _observe_node(state, n, allow_write=bool(state['allow_write'])) for n in compiled['nodes']}
        state['frontier'] = reduce_workflow(to_reducer_plan(compiled), obs)
        state['status'] = state['frontier']['status']
        state['reason'] = None
        _save_state(rd_res, state)
        return {'node_id': node_id, 'resolution': resolution, 'node_status': ns['status'],
                'workflow_status': state['status'], 'frontier': deepcopy(state['frontier'])}


def render_run_status(view: dict[str, Any]) -> str:
    """Render a workflow v2 run state as concise human-readable text."""
    lines = [
        f"Workflow v2 run: {view['workflow_id']} ({view['run_id'][:12]})",
        f"Status: {view['status']}  |  write_approved={view['allow_write']}  |  max_parallel={view['max_parallel']}",
        f"Run dir: {view['run_dir']}",
    ]
    if view.get('params'):
        lines.append('Params: ' + ', '.join(f'{k}={v!r}' for k, v in sorted(view['params'].items())))
    lines.append('Nodes:')
    for node in view['plan']['nodes']:
        ns = view['nodes'][node['id']]
        extra = ''
        if ns.get('gate') and ns['gate']['status'] in ('WAITING_FOR_HUMAN', 'HUMAN_DECLINED'):
            g = ns['gate']
            extra = f" | gate={g['status']} expected={g['request_sha256']}"
            if g.get('choices'):
                extra += ' choices=[' + ', '.join(g['choices'].keys()) + ']'
        elif ns.get('reason'):
            extra = f" | {ns['reason']}"
        lines.append(f"  - {node['id']} [{node['operator_ref']}] ({node['resource_class']}): {ns['status']}{extra}")
    frontier = view.get('frontier') or {}
    if frontier.get('waiting'):
        lines.append('Waiting: ' + ', '.join(frontier['waiting']))
    if frontier.get('blocked'):
        for nid, why in frontier['blocked'].items():
            lines.append(f'Blocked {nid}: {why}')
    return '\n'.join(lines)
