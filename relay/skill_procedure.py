"""Agnostic host-controlled declarative skill procedures over tare's Workflow layer (SKL-04 / SKL-07).

This module contains ZERO skill-specific logic. Concrete skill procedures live solely as pure-data
JSON specs (`tare.tools/skill-procedure-spec/1`) in the user's local storage
(`<storage>/serve/skills/procedures/<skill_id>/`) or explicit local spec files.

Architecture boundaries:
- Zero mutation to `tare.tools/workflow-ir/1`: compiles any validated skill procedure spec into an
  explicit `tare.tools/compiled-procedure/1` artifact backed by `workflow_ir.compile_workflow()` and
  driven by `workflow_reducer.reduce_workflow()`.
- Deterministic host plumbing (`observe`, `dry_run`, `apply`, `verify`) executes strictly with
  `shell=False`, confined entrypoints inside `skill_root`, confined target files inside
  `workspace_root`, and a closed placeholder allowlist — never `eval` or arbitrary code.
- Open creative/visual/semantic steps (`plan`, `review`) invoke admitted CLI deployments via
  `turn_engine.see()` with finite revision budgets and first-class `escalate` exits back to free
  agent editing.
- Write authorization fails closed by default (`allow_write=False`), pins payload/target/spec/runtime
  digests across resume, persists immutable pre-edit snapshots, and halts in `NEEDS_RECONCILIATION`
  on `UNKNOWN` states until `reconcile_unknown()` is called explicitly.
"""

from __future__ import annotations

import base64
import binascii
from copy import deepcopy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable

from .workflow_ir import OPERATOR_REF, compile_workflow
from .workflow_reducer import reduce_workflow

SPEC_SCHEMA = 'tare.tools/skill-procedure-spec/1'
RECIPE_SCHEMA = 'tare.tools/procedure-recipe/1'
COMPILED_SCHEMA = 'tare.tools/compiled-procedure/1'
PROBE_SCHEMA = 'tare.tools/procedure-contract-probe/1'
RUN_SCHEMA = 'tare.tools/procedure-run/1'
RECEIPT_SCHEMA = 'tare.tools/procedure-receipt/1'

PROCEDURE_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,47}/v[1-9][0-9]*$')
PARAM_NAME_RE = re.compile(r'^[a-z][a-z0-9_]{0,31}$')
STEP_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,47}$')
PLACEHOLDER_RE = re.compile(r'\{([^{}]+)\}')
SAFE_FILENAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
EXT_RE = re.compile(r'^\.[a-z0-9][a-z0-9._-]{0,15}$')
HEX_RE = re.compile(r'^[0-9a-fA-F]{2,64}$')
PYTHON_MODULE_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}$')
JSON_PATH_RE = re.compile(r'^[A-Za-z0-9_.-]{1,128}$')
NUMERIC_ARG_RE = re.compile(r'^-?(?:\d+\.?\d*|\.\d+)$')
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')

ALLOWED_MODES = frozenset({'edit_target', 'read_only_investigation'})
DEFAULT_MODE = 'edit_target'
ALLOWED_RUNTIMES = frozenset({'node', 'python', 'python_module', 'executable'})
ALLOWED_PAYLOAD_FORMATS = frozenset({'json_file', 'cli_flags'})
ALLOWED_PAYLOAD_TYPES = frozenset({'list', 'object'})
MAX_EXTRACT_VARS = 8
MAX_FOLLOWUP_COMMANDS = 2
MAX_ALLOWED_FLAGS = 16
MAX_FLAG_ARITY = 4
DEFAULT_MAX_REVISIONS = 3
HARD_MAX_REVISIONS = 5
DEFAULT_CMD_TIMEOUT_S = 45.0
HARD_MAX_CMD_TIMEOUT_S = 180.0
MAX_SPEC_BYTES = 128 * 1024
MAX_SPEC_TEXT_BYTES = 64 * 1024
MAX_PAYLOAD_JSON_BYTES = 64 * 1024
MAX_PAYLOAD_ITEMS = 64
MAX_CROPS_PER_REVISION = 4
MAX_ALLOW_IDS = 32
MAX_CONTEXT_TEXT_CHARS = 32_000
MAX_OUTPUT_CHARS = 12_000
_MULTIMODAL_CLI_ENDPOINTS = frozenset({'cli://codex', 'cli://claude', 'cli://agy'})

_BASE_PLACEHOLDERS = frozenset({'target_file', 'payload_file', 'artifact_path', 'crop_rect', 'fixture_file', 'out_file'})

# Fixed 6-stage workflow topology mapped onto workflow_ir/workflow_reducer.
_NODE_CATALOG: tuple[dict, ...] = (
    {
        'id': 'observe',
        'phase': 'PREPARE',
        'title': 'Observe target state and capture baseline artifact',
        'owner': 'host',
        'kind': 'deterministic_cli',
        'mutating': False,
        'requires': ('skill_cli', 'workspace_read'),
        'effects': ('cli_read_only',),
        'depends_on': (),
    },
    {
        'id': 'plan',
        'phase': 'PLAN',
        'title': 'Plan structured payload or escalate to free editing',
        'owner': 'model',
        'kind': 'creative_model',
        'mutating': False,
        'requires': ('model_reasoning',),
        'effects': ('model_inference',),
        'depends_on': ('observe',),
    },
    {
        'id': 'dry_run',
        'phase': 'PLAN',
        'title': 'Validate payload via non-mutating CLI dry-run',
        'owner': 'host',
        'kind': 'deterministic_cli',
        'mutating': False,
        'requires': ('skill_cli', 'workspace_read'),
        'effects': ('cli_read_only',),
        'depends_on': ('plan',),
    },
    {
        'id': 'apply',
        'phase': 'EXECUTE',
        'title': 'Snapshot target and apply validated payload',
        'owner': 'host',
        'kind': 'deterministic_cli',
        'mutating': True,
        'requires': ('skill_cli', 'workspace_write'),
        'effects': ('workspace_write',),
        'depends_on': ('dry_run',),
    },
    {
        'id': 'verify',
        'phase': 'VERIFY',
        'title': 'Render post-edit artifacts and run deterministic check',
        'owner': 'host',
        'kind': 'deterministic_cli',
        'mutating': False,
        'requires': ('skill_cli', 'workspace_read'),
        'effects': ('cli_read_only',),
        'depends_on': ('apply',),
    },
    {
        'id': 'review',
        'phase': 'AUDIT',
        'title': 'Review result and decide accept, refine, or escalate',
        'owner': 'model',
        'kind': 'creative_model',
        'mutating': False,
        'requires': ('model_reasoning',),
        'effects': ('model_inference',),
        'depends_on': ('verify',),
    },
)

# Fixed 4-stage read-only investigation topology mapped onto workflow_ir/workflow_reducer.
_READ_ONLY_NODE_CATALOG: tuple[dict, ...] = (
    {
        'id': 'observe',
        'phase': 'PREPARE',
        'title': 'Observe target read-only and pin immutable SHA-256',
        'owner': 'host',
        'kind': 'deterministic_cli',
        'mutating': False,
        'requires': ('skill_cli', 'workspace_read'),
        'effects': ('cli_read_only',),
        'depends_on': (),
    },
    {
        'id': 'plan',
        'phase': 'PLAN',
        'title': 'Plan bounded read-only query/recipe, finish, or escalate',
        'owner': 'model',
        'kind': 'creative_model',
        'mutating': False,
        'requires': ('model_reasoning',),
        'effects': ('model_inference',),
        'depends_on': ('observe',),
    },
    {
        'id': 'execute',
        'phase': 'EXECUTE',
        'title': 'Run bounded read-only CLI query/recipe and verify target unchanged',
        'owner': 'host',
        'kind': 'deterministic_cli',
        'mutating': False,
        'requires': ('skill_cli', 'workspace_read'),
        'effects': ('cli_read_only',),
        'depends_on': ('plan',),
    },
    {
        'id': 'review',
        'phase': 'AUDIT',
        'title': 'Review grounded findings and decide accept, refine, or escalate',
        'owner': 'model',
        'kind': 'creative_model',
        'mutating': False,
        'requires': ('model_reasoning',),
        'effects': ('model_inference',),
        'depends_on': ('execute',),
    },
)


def _node_catalog_for_mode(mode: str) -> tuple[dict, ...]:
    if mode == 'read_only_investigation':
        return _READ_ONLY_NODE_CATALOG
    if mode == 'edit_target':
        return _NODE_CATALOG
    raise ValueError(f'PROCEDURE_MODE_INVALID: {mode!r}')


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _canonical_json(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def spec_sha256(spec: dict) -> str:
    """Canonical SHA-256 digest of a validated skill procedure spec."""
    validated = validate_procedure_spec(spec)
    return _sha256_bytes(_canonical_json(validated).encode('utf-8'))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict) -> None:
    _atomic_write_bytes(path, (json.dumps(payload, indent=2, ensure_ascii=False) + '\n').encode('utf-8'))


def _bound_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f'\n...[truncated {len(text) - limit} chars]'


def _is_safe_rel_path(raw: str) -> bool:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 200:
        return False
    if raw.startswith(('/', '\\')) or ':' in raw or '\x00' in raw or '\r' in raw or '\n' in raw:
        return False
    parts = Path(raw).parts
    return bool(parts) and all(p not in ('', '.', '..') for p in parts)


def _validate_argv_template(
    argv,
    *,
    declared_params: set[str],
    allowed_placeholders: frozenset[str],
    declared_observed: frozenset[str] = frozenset(),
    allow_payload_flags: bool = False,
    label: str,
) -> list[str]:
    if not isinstance(argv, list) or not argv or len(argv) > 32:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be a non-empty list of <= 32 tokens')
    out: list[str] = []
    for tok in argv:
        if not isinstance(tok, str) or not tok or len(tok) > 256 or any(c in tok for c in ('\x00', '\r', '\n')):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid token in {label}')
        if tok == '{payload_flags}':
            if not allow_payload_flags:
                raise ValueError(f'PROCEDURE_SPEC_INVALID: {{payload_flags}} is only allowed when payload_format="cli_flags" ({label})')
            out.append(tok)
            continue
        if '{payload_flags}' in tok:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: {{payload_flags}} must be a standalone token in {label}')
        # Verify balanced braces and closed placeholder set.
        stripped = PLACEHOLDER_RE.sub('', tok)
        if '{' in stripped or '}' in stripped:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: unbalanced braces in {label} token {tok!r}')
        for ph in PLACEHOLDER_RE.findall(tok):
            if ph.startswith('param:'):
                pname = ph.split(':', 1)[1]
                if pname not in declared_params:
                    raise ValueError(f'PROCEDURE_SPEC_INVALID: undeclared parameter placeholder {ph!r} in {label}')
            elif ph.startswith('observed:'):
                oname = ph.split(':', 1)[1]
                if oname not in declared_observed:
                    raise ValueError(f'PROCEDURE_SPEC_INVALID: undeclared observed placeholder {ph!r} in {label}')
            elif ph not in allowed_placeholders:
                raise ValueError(f'PROCEDURE_SPEC_INVALID: disallowed placeholder {ph!r} in {label}')
        out.append(tok)
    return out


def _validate_extract_json(raw, *, label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_EXTRACT_VARS:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be an object with <= {MAX_EXTRACT_VARS} entries')
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not PARAM_NAME_RE.fullmatch(k):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid variable name {k!r} in {label}')
        if (
            not isinstance(v, str)
            or not JSON_PATH_RE.fullmatch(v)
            or v.startswith('.')
            or v.endswith('.')
            or '..' in v
        ):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid JSON path {v!r} for {k!r} in {label}')
        out[k] = v
    return out


def _validate_allowed_flags(raw, *, label: str) -> dict[str, dict]:
    if not isinstance(raw, dict) or not raw or len(raw) > MAX_ALLOWED_FLAGS:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be a non-empty object with <= {MAX_ALLOWED_FLAGS} flags')
    out: dict[str, dict] = {}
    for flag, fspec in raw.items():
        _validate_flag_token(flag, label=f'{label}[{flag!r}]')
        if not isinstance(fspec, dict):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: {label}[{flag!r}] must be an object')
        arity = fspec.get('arity', 1)
        if type(arity) is not int or not (0 <= arity <= MAX_FLAG_ARITY):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: {label}[{flag!r}].arity must be int in 0..{MAX_FLAG_ARITY}')
        fdesc = fspec.get('description', '')
        if not isinstance(fdesc, str) or len(fdesc) > 200:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: {label}[{flag!r}].description invalid')
        out[flag] = {'arity': arity, 'description': fdesc.strip()}
    return out


def _validate_cli_flags_payload(payload, *, allowed_flags: dict[str, dict], max_items: int) -> tuple[list[dict], list[str]]:
    """Fail-closed validation of structured `cli_flags` edits into normalized items and flat argv tokens."""
    if not isinstance(payload, list) or not payload or len(payload) > max_items:
        raise ValueError('PROCEDURE_PAYLOAD_INVALID')
    norm_items: list[dict] = []
    flat_tokens: list[str] = []
    for item in payload:
        if not isinstance(item, dict) or set(item) != {'flag', 'args'}:
            raise ValueError('PROCEDURE_PAYLOAD_FLAG_ITEM_INVALID')
        flag = item['flag']
        if not isinstance(flag, str) or flag not in allowed_flags:
            raise ValueError(f'PROCEDURE_PAYLOAD_FLAG_REFUSED: {flag!r}')
        raw_args = item['args']
        expected_arity = allowed_flags[flag]['arity']
        if not isinstance(raw_args, list) or len(raw_args) != expected_arity:
            raise ValueError(f'PROCEDURE_PAYLOAD_FLAG_ARITY_INVALID: {flag} expects {expected_arity} arg(s)')
        clean_args: list[str] = []
        for raw_a in raw_args:
            if isinstance(raw_a, bool):
                s = 'true' if raw_a else 'false'
            elif isinstance(raw_a, (int, float)):
                if raw_a != raw_a or raw_a in (float('inf'), float('-inf')):
                    raise ValueError('PROCEDURE_PAYLOAD_FLAG_ARG_INVALID')
                s = str(raw_a)
            elif isinstance(raw_a, str):
                s = raw_a.strip()
            else:
                raise ValueError('PROCEDURE_PAYLOAD_FLAG_ARG_INVALID')
            if not s or len(s) > 256 or any(ch in s for ch in ('\x00', '\r', '\n')):
                raise ValueError('PROCEDURE_PAYLOAD_FLAG_ARG_INVALID')
            if s.startswith('-') and not NUMERIC_ARG_RE.fullmatch(s):
                raise ValueError(f'PROCEDURE_PAYLOAD_FLAG_ARG_REFUSED: {s!r}')
            clean_args.append(s)
        norm_items.append({'flag': flag, 'args': clean_args})
        flat_tokens.append(flag)
        flat_tokens.extend(clean_args)
    return norm_items, flat_tokens


def _validate_flag_token(val, *, label: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str) or not val.startswith('-') or len(val) > 64 or any(c in val for c in (' ', '\t', '\r', '\n', '\x00')):
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be a single CLI flag like --allow')
    return val


def _validate_magic_hex(val, *, label: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str) or len(val) % 2 != 0 or not HEX_RE.fullmatch(val):
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be even-length hex bytes')
    return val.lower()


def _validate_filename_template(val, *, allow_rev: bool = False, allow_crop: bool = False, label: str) -> str:
    if not isinstance(val, str) or not val.strip() or len(val) > 80:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be a non-empty filename')
    if '/' in val or '\\' in val or '..' in val or any(c in val for c in ('\x00', '\r', '\n')):
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {label} must be a plain filename without path separators')
    allowed = set()
    if allow_rev:
        allowed.add('rev')
    if allow_crop:
        allowed.add('crop_index')
    stripped = PLACEHOLDER_RE.sub('', val)
    if '{' in stripped or '}' in stripped:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: unbalanced braces in {label}')
    for ph in PLACEHOLDER_RE.findall(val):
        if ph not in allowed:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: disallowed placeholder {ph!r} in {label}')
    sample = val.replace('{rev}', '1').replace('{crop_index}', '0')
    if not SAFE_FILENAME_RE.fullmatch(sample):
        raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid filename pattern {val!r} in {label}')
    return val


def validate_procedure_spec(raw: dict) -> dict:
    """Fail-closed validation and normalization of a pure-data `tare.tools/skill-procedure-spec/1` document."""
    if not isinstance(raw, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: spec must be a JSON object')
    if len(_canonical_json(raw).encode('utf-8')) > MAX_SPEC_BYTES:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: spec exceeds {MAX_SPEC_BYTES} bytes')
    if raw.get('schema') != SPEC_SCHEMA:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: schema must be {SPEC_SCHEMA!r}')
    mode = raw.get('mode', DEFAULT_MODE)
    if not isinstance(mode, str) or mode not in ALLOWED_MODES:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: mode must be one of {sorted(ALLOWED_MODES)}')
    is_read_only = mode == 'read_only_investigation'
    pid = raw.get('procedure_id')
    if not isinstance(pid, str) or not PROCEDURE_ID_RE.fullmatch(pid):
        raise ValueError('PROCEDURE_SPEC_INVALID: procedure_id must match <name>/v<N>')
    title = raw.get('title')
    description = raw.get('description')
    if not isinstance(title, str) or not title.strip() or len(title) > 160:
        raise ValueError('PROCEDURE_SPEC_INVALID: title required (<= 160 chars)')
    if not isinstance(description, str) or not description.strip() or len(description) > 1000:
        raise ValueError('PROCEDURE_SPEC_INVALID: description required (<= 1000 chars)')

    # Runner specification (confined inside skill_root).
    runner = raw.get('runner')
    if not isinstance(runner, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: runner object required')
    runtime = runner.get('runtime')
    if runtime not in ALLOWED_RUNTIMES:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: runner.runtime must be one of {sorted(ALLOWED_RUNTIMES)}')
    raw_venv = runner.get('venv')
    norm_venv: str | None = None
    if raw_venv is not None:
        if runtime not in ('python', 'python_module'):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.venv is only valid for python or python_module runtimes')
        if not _is_safe_rel_path(raw_venv):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.venv must be a safe relative directory inside skill_root')
        norm_venv = Path(raw_venv).as_posix()
    if runtime == 'python_module':
        module_name = runner.get('module')
        if not isinstance(module_name, str) or not PYTHON_MODULE_RE.fullmatch(module_name):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.module required (dotted Python module name) for python_module')
        if runner.get('entrypoint') is not None:
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.entrypoint must be omitted/null for python_module')
        src_dirs = runner.get('runtime_source_dirs')
        if not isinstance(src_dirs, list) or not src_dirs or len(src_dirs) > 16 or any(not _is_safe_rel_path(d) for d in src_dirs):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.runtime_source_dirs required for python_module')
        src_exts = runner.get('runtime_source_exts')
        if src_exts is None:
            src_exts = ['.py']
        if (
            not isinstance(src_exts, list)
            or not src_exts
            or len(src_exts) > 16
            or any(not isinstance(e, str) or not EXT_RE.fullmatch(e.lower()) for e in src_exts)
        ):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.runtime_source_exts must be a list of lowercase extensions')
        norm_runner = {
            'runtime': runtime,
            'entrypoint': None,
            'module': module_name,
            'runtime_source_dirs': sorted({Path(d).as_posix() for d in src_dirs}),
            'runtime_source_exts': sorted({e.lower() for e in src_exts}),
            **({'venv': norm_venv} if norm_venv else {}),
        }
    else:
        if runner.get('module') is not None:
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.module is only valid when runner.runtime == "python_module"')
        entrypoint = runner.get('entrypoint')
        if not _is_safe_rel_path(entrypoint):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.entrypoint must be a safe relative path inside skill_root')
        src_dirs = runner.get('runtime_source_dirs')
        if src_dirs is None:
            src_dirs = [Path(entrypoint).parts[0]]
        if not isinstance(src_dirs, list) or not src_dirs or len(src_dirs) > 16 or any(not _is_safe_rel_path(d) for d in src_dirs):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.runtime_source_dirs must be a non-empty list of safe relative dirs')
        src_exts = runner.get('runtime_source_exts')
        if src_exts is None:
            default_ext = Path(entrypoint).suffix.lower()
            src_exts = [default_ext] if default_ext and EXT_RE.fullmatch(default_ext) else ['.js', '.ts', '.py']
        if (
            not isinstance(src_exts, list)
            or not src_exts
            or len(src_exts) > 16
            or any(not isinstance(e, str) or not EXT_RE.fullmatch(e.lower()) for e in src_exts)
        ):
            raise ValueError('PROCEDURE_SPEC_INVALID: runner.runtime_source_exts must be a list of lowercase extensions')
        norm_runner = {
            'runtime': runtime,
            'entrypoint': Path(entrypoint).as_posix(),
            'runtime_source_dirs': sorted({Path(d).as_posix() for d in src_dirs}),
            'runtime_source_exts': sorted({e.lower() for e in src_exts}),
            **({'venv': norm_venv} if norm_venv else {}),
        }

    # Target confinement settings.
    target = raw.get('target') or {}
    if not isinstance(target, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: target must be an object')
    allowed_exts = target.get('allowed_extensions') or []
    if (
        not isinstance(allowed_exts, list)
        or len(allowed_exts) > 16
        or any(not isinstance(e, str) or not EXT_RE.fullmatch(e.lower()) for e in allowed_exts)
    ):
        raise ValueError('PROCEDURE_SPEC_INVALID: target.allowed_extensions must be a list of extensions like ".json"')
    diff_header = target.get('single_file_diff_header')
    if diff_header is not None and (not isinstance(diff_header, str) or not diff_header.strip() or len(diff_header) > 160):
        raise ValueError('PROCEDURE_SPEC_INVALID: target.single_file_diff_header invalid')
    diff_pat = target.get('single_file_diff_line_pattern')
    if diff_pat is not None:
        if not isinstance(diff_pat, str) or not diff_pat or len(diff_pat) > 160:
            raise ValueError('PROCEDURE_SPEC_INVALID: target.single_file_diff_line_pattern invalid')
        try:
            compiled_pat = re.compile(diff_pat)
        except re.error as exc:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid regex in single_file_diff_line_pattern: {exc}') from exc
        if compiled_pat.groups < 1:
            raise ValueError('PROCEDURE_SPEC_INVALID: single_file_diff_line_pattern must contain a capture group for filename')
    norm_target = {
        'allowed_extensions': sorted({e.lower() for e in allowed_exts}),
        'single_file_diff_header': diff_header.strip() if isinstance(diff_header, str) else None,
        'single_file_diff_line_pattern': (
            diff_pat if isinstance(diff_pat, str)
            else (r'^\s+([^:\r\n]+):\d+\s*$' if isinstance(diff_header, str) else None)
        ),
    }

    # Parameters declaration.
    raw_params = raw.get('parameters') or {}
    if not isinstance(raw_params, dict) or len(raw_params) > 16:
        raise ValueError('PROCEDURE_SPEC_INVALID: parameters must be an object with <= 16 entries')
    norm_params: dict[str, dict] = {}
    for pname, pspec in raw_params.items():
        if not isinstance(pname, str) or not PARAM_NAME_RE.fullmatch(pname) or not isinstance(pspec, dict):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid parameter declaration {pname!r}')
        pdesc = pspec.get('description', '')
        if not isinstance(pdesc, str) or len(pdesc) > 200:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid description for parameter {pname!r}')
        norm_params[pname] = {
            'required': bool(pspec.get('required', False)),
            'flag_safe': bool(pspec.get('flag_safe', True)),
            'description': pdesc.strip(),
        }
    declared_params = set(norm_params)

    # Steps specification.
    steps = raw.get('steps')
    if not isinstance(steps, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps object required')

    # observe
    obs = steps.get('observe')
    if not isinstance(obs, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.observe required')
    obs_out_fn = obs.get('out_filename')
    if obs_out_fn is not None:
        obs_out_fn = _validate_filename_template(obs_out_fn, label='steps.observe.out_filename')
    obs_allowed_ph = frozenset({'target_file', 'work_dir', *({'out_file'} if obs_out_fn else ())})
    obs_argv = _validate_argv_template(
        obs.get('argv'), declared_params=declared_params, allowed_placeholders=obs_allowed_ph,
        label='steps.observe.argv',
    )
    opt_args = []
    for idx, entry in enumerate(obs.get('optional_args') or ()):
        if not isinstance(entry, dict) or entry.get('when_param') not in declared_params:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: steps.observe.optional_args[{idx}].when_param must be declared')
        opt_args.append({
            'when_param': entry['when_param'],
            'argv': _validate_argv_template(
                entry.get('argv'), declared_params=declared_params,
                allowed_placeholders=obs_allowed_ph,
                label=f'steps.observe.optional_args[{idx}].argv',
            ),
        })
    obs_extract = _validate_extract_json(obs.get('extract_json'), label='steps.observe.extract_json')
    obs_vars = frozenset(obs_extract)
    raw_followups = obs.get('followup_commands') or []
    if not isinstance(raw_followups, list) or len(raw_followups) > MAX_FOLLOWUP_COMMANDS:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: steps.observe.followup_commands must be a list of <= {MAX_FOLLOWUP_COMMANDS}')
    norm_followups: list[dict] = []
    seen_fnames: set[str] = set()
    for idx, fcmd in enumerate(raw_followups):
        if not isinstance(fcmd, dict):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: steps.observe.followup_commands[{idx}] must be an object')
        fname = fcmd.get('name')
        if not isinstance(fname, str) or not STEP_NAME_RE.fullmatch(fname) or fname in seen_fnames:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: duplicate or invalid followup command name {fname!r}')
        seen_fnames.add(fname)
        norm_followups.append({
            'name': fname,
            'argv': _validate_argv_template(
                fcmd.get('argv'),
                declared_params=declared_params,
                allowed_placeholders=frozenset({'target_file', 'work_dir'}),
                declared_observed=obs_vars,
                label=f'steps.observe.followup_commands[{idx}].argv',
            ),
        })
    cap_art = None
    if obs.get('capture_artifact') is not None:
        ca = obs['capture_artifact']
        if not isinstance(ca, dict):
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.observe.capture_artifact must be an object')
        cap_art = {
            'filename': _validate_filename_template(ca.get('filename', 'baseline.png'), label='observe.capture_artifact.filename'),
            'rev_filename': _validate_filename_template(
                ca.get('rev_filename', 'rev_{rev}_before.png'), allow_rev=True, label='observe.capture_artifact.rev_filename',
            ),
            'argv': _validate_argv_template(
                ca.get('argv'), declared_params=declared_params,
                allowed_placeholders=frozenset({'target_file', 'artifact_path', 'work_dir'}),
                declared_observed=obs_vars,
                label='steps.observe.capture_artifact.argv',
            ),
            'magic_hex': _validate_magic_hex(ca.get('magic_hex'), label='observe.capture_artifact.magic_hex'),
            'multimodal': bool(ca.get('multimodal', True)),
            'optional': bool(ca.get('optional', True)),
        }
    norm_observe = {
        'argv': obs_argv,
        'optional_args': opt_args,
        'capture_artifact': cap_art,
        **({'out_filename': obs_out_fn} if obs_out_fn else {}),
        **({'extract_json': obs_extract} if obs_extract else {}),
        **({'followup_commands': norm_followups} if norm_followups else {}),
    }

    # plan
    plan = steps.get('plan')
    if not isinstance(plan, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan required')
    plan_inst = plan.get('instructions')
    if not isinstance(plan_inst, str) or not plan_inst.strip() or len(plan_inst.encode('utf-8')) > 8192:
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan.instructions required (<= 8192 bytes)')
    payload_format = plan.get('payload_format', 'json_file')
    if payload_format not in ALLOWED_PAYLOAD_FORMATS:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: steps.plan.payload_format must be one of {sorted(ALLOWED_PAYLOAD_FORMATS)}')
    payload_field = plan.get('payload_field', 'ops')
    if not isinstance(payload_field, str) or not PARAM_NAME_RE.fullmatch(payload_field):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan.payload_field invalid')
    payload_type = plan.get('payload_type', 'list')
    if payload_type not in ALLOWED_PAYLOAD_TYPES:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: steps.plan.payload_type must be one of {sorted(ALLOWED_PAYLOAD_TYPES)}')
    allowed_flags: dict[str, dict] | None = None
    if payload_format == 'cli_flags':
        if payload_type != 'list':
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan.payload_type must be "list" when payload_format == "cli_flags"')
        allowed_flags = _validate_allowed_flags(plan.get('allowed_flags'), label='steps.plan.allowed_flags')
    elif plan.get('allowed_flags') is not None:
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan.allowed_flags is only valid when payload_format == "cli_flags"')
    max_pbytes = plan.get('max_payload_bytes', MAX_PAYLOAD_JSON_BYTES)
    if type(max_pbytes) is not int or not (256 <= max_pbytes <= MAX_PAYLOAD_JSON_BYTES):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan.max_payload_bytes must be int in 256..65536')
    max_pitems = plan.get('max_payload_items', 32)
    if type(max_pitems) is not int or not (1 <= max_pitems <= MAX_PAYLOAD_ITEMS):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.plan.max_payload_items must be int in 1..64')
    norm_plan = {
        'instructions': plan_inst.strip(),
        'payload_format': payload_format,
        'payload_field': payload_field,
        'payload_type': payload_type,
        'max_payload_bytes': max_pbytes,
        'max_payload_items': max_pitems,
        'supports_crops': bool(plan.get('supports_crops', False)),
        'supports_allow': bool(plan.get('supports_allow', False)),
        **({'allowed_flags': allowed_flags} if allowed_flags is not None else {}),
    }

    if is_read_only:
        for forbidden_step in ('dry_run', 'apply', 'verify'):
            if steps.get(forbidden_step) is not None:
                raise ValueError(
                    f'PROCEDURE_SPEC_INVALID: steps.{forbidden_step} is not allowed in read_only_investigation mode'
                )
        exe = steps.get('execute')
        if not isinstance(exe, dict):
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.execute required in read_only_investigation mode')
        exe_out_fn = exe.get('out_filename')
        if exe_out_fn is not None:
            exe_out_fn = _validate_filename_template(exe_out_fn, allow_rev=True, label='steps.execute.out_filename')
        exe_allowed_ph = frozenset({
            'target_file', 'payload_file', 'work_dir', *({'out_file'} if exe_out_fn else ()),
        })
        exe_argv = _validate_argv_template(
            exe.get('argv'), declared_params=declared_params,
            allowed_placeholders=exe_allowed_ph,
            declared_observed=obs_vars,
            allow_payload_flags=(payload_format == 'cli_flags'),
            label='steps.execute.argv',
        )
        if payload_format == 'cli_flags' and '{payload_flags}' not in exe_argv:
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.execute.argv must include "{payload_flags}" for cli_flags payload_format')
        exe_extract = _validate_extract_json(exe.get('extract_json'), label='steps.execute.extract_json')
        norm_execute = {
            'argv': exe_argv,
            'require_unchanged_target': True,
            **({'out_filename': exe_out_fn} if exe_out_fn else {}),
            **({'extract_json': exe_extract} if exe_extract else {}),
        }
        norm_dry = None
        norm_apply = None
        norm_verify = None
        ver_render = None
        ver_crop = None
    else:
        if steps.get('execute') is not None:
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.execute is only valid in read_only_investigation mode')
        norm_execute = None
        # dry_run
        dry = steps.get('dry_run')
        if not isinstance(dry, dict):
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.dry_run required')
        verify_diff = bool(dry.get('verify_single_file_diff', bool(norm_target['single_file_diff_header'])))
        if verify_diff and not norm_target['single_file_diff_header']:
            raise ValueError('PROCEDURE_SPEC_INVALID: verify_single_file_diff requires target.single_file_diff_header')
        dry_argv = _validate_argv_template(
            dry.get('argv'), declared_params=declared_params,
            allowed_placeholders=frozenset({'target_file', 'payload_file', 'work_dir'}),
            declared_observed=obs_vars,
            allow_payload_flags=(payload_format == 'cli_flags'),
            label='steps.dry_run.argv',
        )
        if payload_format == 'cli_flags' and '{payload_flags}' not in dry_argv:
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.dry_run.argv must include "{payload_flags}" for cli_flags payload_format')
        norm_dry = {
            'argv': dry_argv,
            'allow_flag': _validate_flag_token(dry.get('allow_flag'), label='steps.dry_run.allow_flag'),
            'require_unchanged_target': bool(dry.get('require_unchanged_target', True)),
            'verify_single_file_diff': verify_diff,
        }

        # apply
        app = steps.get('apply')
        if not isinstance(app, dict):
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.apply required')
        app_argv = _validate_argv_template(
            app.get('argv'), declared_params=declared_params,
            allowed_placeholders=frozenset({'target_file', 'payload_file', 'work_dir'}),
            declared_observed=obs_vars,
            allow_payload_flags=(payload_format == 'cli_flags'),
            label='steps.apply.argv',
        )
        if payload_format == 'cli_flags' and '{payload_flags}' not in app_argv:
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.apply.argv must include "{payload_flags}" for cli_flags payload_format')
        app_extract = _validate_extract_json(app.get('extract_json'), label='steps.apply.extract_json')
        norm_apply = {
            'argv': app_argv,
            'allow_flag': _validate_flag_token(app.get('allow_flag'), label='steps.apply.allow_flag'),
            **({'extract_json': app_extract} if app_extract else {}),
        }

        verify_vars = obs_vars | frozenset(app_extract)

        # verify
        ver = steps.get('verify')
        if not isinstance(ver, dict):
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.verify required')
        ver_render = None
        if ver.get('render') is not None:
            vr = ver['render']
            if not isinstance(vr, dict):
                raise ValueError('PROCEDURE_SPEC_INVALID: steps.verify.render must be an object')
            ver_render = {
                'filename': _validate_filename_template(
                    vr.get('filename', 'rev_{rev}_after.png'), allow_rev=True, label='verify.render.filename',
                ),
                'argv': _validate_argv_template(
                    vr.get('argv'), declared_params=declared_params,
                    allowed_placeholders=frozenset({'target_file', 'artifact_path', 'work_dir'}),
                    declared_observed=verify_vars,
                    label='steps.verify.render.argv',
                ),
                'magic_hex': _validate_magic_hex(vr.get('magic_hex'), label='verify.render.magic_hex'),
                'multimodal': bool(vr.get('multimodal', True)),
            }
        ver_crop = None
        if ver.get('crop') is not None:
            vc = ver['crop']
            if not isinstance(vc, dict):
                raise ValueError('PROCEDURE_SPEC_INVALID: steps.verify.crop must be an object')
            ver_crop = {
                'filename': _validate_filename_template(
                    vc.get('filename', 'rev_{rev}_crop_{crop_index}.png'), allow_rev=True, allow_crop=True,
                    label='verify.crop.filename',
                ),
                'argv': _validate_argv_template(
                    vc.get('argv'), declared_params=declared_params,
                    allowed_placeholders=frozenset({'target_file', 'artifact_path', 'crop_rect', 'work_dir'}),
                    declared_observed=verify_vars,
                    label='steps.verify.crop.argv',
                ),
            }
        ver_check = None
        if ver.get('check') is not None:
            vk = ver['check']
            if not isinstance(vk, dict):
                raise ValueError('PROCEDURE_SPEC_INVALID: steps.verify.check must be an object')
            ver_check = {
                'argv': _validate_argv_template(
                    vk.get('argv'), declared_params=declared_params,
                    allowed_placeholders=frozenset({'target_file', 'work_dir'}),
                    declared_observed=verify_vars,
                    label='steps.verify.check.argv',
                ),
                'require_zero_for_accept': bool(vk.get('require_zero_for_accept', True)),
            }
        if ver_render is None and ver_check is None:
            raise ValueError('PROCEDURE_SPEC_INVALID: steps.verify requires at least render or check')
        norm_verify = {'render': ver_render, 'crop': ver_crop, 'check': ver_check}

    # review
    rev_spec = steps.get('review')
    if not isinstance(rev_spec, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.review required')
    rev_inst = rev_spec.get('instructions')
    if not isinstance(rev_inst, str) or not rev_inst.strip() or len(rev_inst.encode('utf-8')) > 8192:
        raise ValueError('PROCEDURE_SPEC_INVALID: steps.review.instructions required (<= 8192 bytes)')
    norm_review = {'instructions': rev_inst.strip()}

    # budgets
    budgets = raw.get('budgets') or {}
    if not isinstance(budgets, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: budgets must be an object')
    hard_rev = budgets.get('hard_max_revisions', HARD_MAX_REVISIONS)
    def_rev = budgets.get('default_max_revisions', DEFAULT_MAX_REVISIONS)
    cmd_to = budgets.get('cmd_timeout_s', DEFAULT_CMD_TIMEOUT_S)
    if type(hard_rev) is not int or not (1 <= hard_rev <= HARD_MAX_REVISIONS):
        raise ValueError(f'PROCEDURE_SPEC_INVALID: budgets.hard_max_revisions must be int in 1..{HARD_MAX_REVISIONS}')
    if type(def_rev) is not int or not (1 <= def_rev <= hard_rev):
        raise ValueError('PROCEDURE_SPEC_INVALID: budgets.default_max_revisions out of range')
    if type(cmd_to) not in (int, float) or not (5.0 <= float(cmd_to) <= HARD_MAX_CMD_TIMEOUT_S):
        raise ValueError(f'PROCEDURE_SPEC_INVALID: budgets.cmd_timeout_s must be in 5..{int(HARD_MAX_CMD_TIMEOUT_S)}')
    norm_budgets = {
        'default_max_revisions': def_rev,
        'hard_max_revisions': hard_rev,
        'cmd_timeout_s': float(cmd_to),
    }

    # Prevent any subsequent artifact filename from colliding with the immutable baseline artifact.
    if cap_art is not None:
        base_low = cap_art['filename'].lower()
        for r_idx in range(1, hard_rev + 1):
            if cap_art['rev_filename'].replace('{rev}', str(r_idx)).lower() == base_low:
                raise ValueError(
                    'PROCEDURE_SPEC_INVALID: observe.capture_artifact.rev_filename collides with baseline filename'
                )
            if ver_render is not None and ver_render['filename'].replace('{rev}', str(r_idx)).lower() == base_low:
                raise ValueError(
                    'PROCEDURE_SPEC_INVALID: verify.render.filename collides with baseline filename'
                )
            if ver_crop is not None:
                for c_idx in range(MAX_CROPS_PER_REVISION):
                    cname = ver_crop['filename'].replace('{rev}', str(r_idx)).replace('{crop_index}', str(c_idx))
                    if cname.lower() == base_low:
                        raise ValueError(
                            'PROCEDURE_SPEC_INVALID: verify.crop.filename collides with baseline filename'
                        )

    # contract_probe
    probe = raw.get('contract_probe')
    if not isinstance(probe, dict):
        raise ValueError('PROCEDURE_SPEC_INVALID: contract_probe object required')
    fix_name = _validate_filename_template(probe.get('fixture_filename'), label='contract_probe.fixture_filename')
    fix_content = probe.get('fixture_content')
    fix_b64 = probe.get('fixture_content_base64')
    if fix_content is not None and fix_b64 is not None:
        raise ValueError('PROCEDURE_SPEC_INVALID: specify only one of fixture_content or fixture_content_base64')
    if fix_b64 is not None:
        if not isinstance(fix_b64, str) or not fix_b64.strip():
            raise ValueError('PROCEDURE_SPEC_INVALID: contract_probe.fixture_content_base64 must be non-empty string')
        try:
            decoded_fix = base64.b64decode(fix_b64.strip(), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: invalid contract_probe.fixture_content_base64: {exc}') from exc
        if not decoded_fix or len(decoded_fix) > MAX_SPEC_TEXT_BYTES:
            raise ValueError('PROCEDURE_SPEC_INVALID: contract_probe.fixture_content_base64 decoded size out of bounds')
        fix_b64 = fix_b64.strip()
    elif not isinstance(fix_content, str) or not fix_content or len(fix_content.encode('utf-8')) > MAX_SPEC_TEXT_BYTES:
        raise ValueError('PROCEDURE_SPEC_INVALID: contract_probe.fixture_content (or fixture_content_base64) required (<= 64 KiB)')
    pay_name = _validate_filename_template(probe.get('payload_filename'), label='contract_probe.payload_filename')
    pay_content = probe.get('payload_content')
    if not isinstance(pay_content, str) or not pay_content or len(pay_content.encode('utf-8')) > MAX_SPEC_TEXT_BYTES:
        raise ValueError('PROCEDURE_SPEC_INVALID: contract_probe.payload_content required (<= 64 KiB)')
    if fix_name == pay_name:
        raise ValueError('PROCEDURE_SPEC_INVALID: fixture_filename and payload_filename must differ')
    if payload_format == 'cli_flags':
        try:
            probe_pay_parsed = json.loads(pay_content)
        except ValueError as exc:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: contract_probe.payload_content must be JSON for cli_flags: {exc}') from exc
        _validate_cli_flags_payload(probe_pay_parsed, allowed_flags=allowed_flags or {}, max_items=max_pitems)
    raw_psteps = probe.get('steps')
    if not isinstance(raw_psteps, list) or not raw_psteps or len(raw_psteps) > 12:
        raise ValueError('PROCEDURE_SPEC_INVALID: contract_probe.steps must contain 1..12 steps')
    norm_psteps: list[dict] = []
    seen_pnames: set[str] = set()
    probe_observed: set[str] = set()
    for idx, ps in enumerate(raw_psteps):
        if not isinstance(ps, dict):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: contract_probe.steps[{idx}] must be an object')
        sname = ps.get('name')
        if not isinstance(sname, str) or not STEP_NAME_RE.fullmatch(sname) or sname in seen_pnames:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: duplicate or invalid probe step name {sname!r}')
        seen_pnames.add(sname)
        out_fn = ps.get('out_filename')
        if out_fn is not None:
            out_fn = _validate_filename_template(out_fn, label=f'contract_probe.steps[{idx}].out_filename')
        allowed_ph = frozenset({'fixture_file', 'payload_file', 'work_dir', *({'out_file'} if out_fn else ())})
        p_argv = _validate_argv_template(
            ps.get('argv'),
            declared_params=set(),
            allowed_placeholders=allowed_ph,
            declared_observed=frozenset(probe_observed),
            allow_payload_flags=(payload_format == 'cli_flags'),
            label=f'contract_probe.steps[{idx}].argv',
        )
        step_extract = _validate_extract_json(ps.get('extract_json'), label=f'contract_probe.steps[{idx}].extract_json')
        probe_observed.update(step_extract)
        exp_rc = ps.get('expect_rc', 0)
        if type(exp_rc) is not int or not (0 <= exp_rc <= 255):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: contract_probe.steps[{idx}].expect_rc must be 0..255')
        exp_contains = ps.get('expect_stdout_contains')
        if exp_contains is not None and (not isinstance(exp_contains, str) or not exp_contains or len(exp_contains) > 200):
            raise ValueError(f'PROCEDURE_SPEC_INVALID: contract_probe.steps[{idx}].expect_stdout_contains invalid')
        exp_magic = _validate_magic_hex(ps.get('expect_out_magic_hex'), label=f'contract_probe.steps[{idx}].expect_out_magic_hex')
        if exp_magic and not out_fn:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: expect_out_magic_hex requires out_filename in step {sname!r}')
        p_verify_diff = bool(ps.get('verify_single_file_diff', False))
        if p_verify_diff and not norm_target['single_file_diff_header']:
            raise ValueError(f'PROCEDURE_SPEC_INVALID: verify_single_file_diff in probe step {sname!r} requires target.single_file_diff_header')
        exp_unchanged = bool(ps.get('expect_unchanged_fixture', True if is_read_only else False))
        exp_changed = bool(ps.get('expect_changed_fixture', False))
        if is_read_only and exp_changed:
            raise ValueError(
                f'PROCEDURE_SPEC_INVALID: probe step {sname!r} cannot set expect_changed_fixture in read_only_investigation mode'
            )
        if exp_unchanged and exp_changed:
            raise ValueError(
                f'PROCEDURE_SPEC_INVALID: probe step {sname!r} cannot require both unchanged and changed fixture'
            )
        norm_psteps.append({
            'name': sname,
            'argv': p_argv,
            'expect_rc': exp_rc,
            'expect_stdout_contains': exp_contains,
            'expect_unchanged_fixture': exp_unchanged,
            'expect_changed_fixture': exp_changed,
            'verify_single_file_diff': p_verify_diff,
            'out_filename': out_fn,
            'expect_out_magic_hex': exp_magic,
            **({'extract_json': step_extract} if step_extract else {}),
        })
    norm_probe = {
        'fixture_filename': fix_name,
        **({'fixture_content_base64': fix_b64} if fix_b64 is not None else {'fixture_content': fix_content}),
        'payload_filename': pay_name,
        'payload_content': pay_content,
        'steps': norm_psteps,
    }

    norm_steps = (
        {
            'observe': norm_observe,
            'plan': norm_plan,
            'execute': norm_execute,
            'review': norm_review,
        }
        if is_read_only
        else {
            'observe': norm_observe,
            'plan': norm_plan,
            'dry_run': norm_dry,
            'apply': norm_apply,
            'verify': norm_verify,
            'review': norm_review,
        }
    )

    return {
        'schema': SPEC_SCHEMA,
        **({'mode': mode} if mode != DEFAULT_MODE else {}),
        'procedure_id': pid,
        'title': title.strip(),
        'description': description.strip(),
        'runner': norm_runner,
        'target': norm_target,
        'parameters': norm_params,
        'steps': norm_steps,
        'budgets': norm_budgets,
        'contract_probe': norm_probe,
    }


# ---------------------------------------------------------------------------
# Local per-skill procedure spec storage (strictly outside tare.tools.os repo)
# ---------------------------------------------------------------------------


def procedures_root(storage_root=None) -> Path:
    from . import skill_bundles as _bundles
    if storage_root is not None:
        return Path(storage_root).resolve() / 'serve' / 'skills' / 'procedures'
    return _bundles.snapshots_root(None).parent / 'procedures'


def _procedure_slug(procedure_id: str) -> str:
    if not isinstance(procedure_id, str) or not PROCEDURE_ID_RE.fullmatch(procedure_id):
        raise ValueError(f'PROCEDURE_ID_INVALID: {procedure_id!r}')
    return procedure_id.replace('/', '__')


def _spec_file_path(skill_id: str, procedure_id: str, *, storage_root=None) -> Path:
    from . import skill_bundles as _bundles
    sid = _bundles.normalize_bundle_id(skill_id)
    slug = _procedure_slug(procedure_id)
    return procedures_root(storage_root) / sid / f'{slug}.json'


def save_procedure_spec(skill_id: str, spec: dict, *, storage_root=None) -> dict:
    """Validate and atomically store a pure-data procedure spec in local user storage for one managed skill."""
    validated = validate_procedure_spec(spec)
    path = _spec_file_path(skill_id, validated['procedure_id'], storage_root=storage_root)
    _atomic_write_json(path, validated)
    return {
        'skill_id': path.parent.name,
        'procedure_id': validated['procedure_id'],
        'spec_sha256': spec_sha256(validated),
        'path': str(path),
        'title': validated['title'],
    }


def load_procedure_spec_file(path: Path | str) -> dict:
    """Read and fail-closed validate a pure-data procedure spec JSON file from disk."""
    p = Path(path).resolve()
    if not p.is_file():
        raise ValueError(f'PROCEDURE_SPEC_MISSING: {p}')
    raw = p.read_bytes()
    if len(raw) > MAX_SPEC_BYTES:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: file exceeds {MAX_SPEC_BYTES} bytes')
    try:
        parsed = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f'PROCEDURE_SPEC_INVALID: {exc}') from exc
    return validate_procedure_spec(parsed)


def load_procedure_spec(skill_id: str, procedure_id: str, *, storage_root=None) -> dict:
    """Load and validate a locally stored procedure spec for `(skill_id, procedure_id)`."""
    path = _spec_file_path(skill_id, procedure_id, storage_root=storage_root)
    if not path.is_file():
        raise ValueError(
            f'PROCEDURE_SPEC_NOT_FOUND: no local procedure spec {procedure_id!r} for skill {skill_id!r} '
            f'(import one with `tare skills procedure {skill_id} --import-spec <file.json>`)'
        )
    return load_procedure_spec_file(path)


def remove_procedure_spec(skill_id: str, procedure_id: str, *, storage_root=None) -> bool:
    path = _spec_file_path(skill_id, procedure_id, storage_root=storage_root)
    if not path.is_file():
        return False
    path.unlink()
    return True


def list_procedure_specs(skill_id: str | None = None, *, storage_root=None) -> list[dict]:
    """List locally stored pure-data procedure specs (optionally filtered to one skill_id)."""
    root = procedures_root(storage_root)
    if not root.is_dir():
        return []
    if skill_id is not None:
        from . import skill_bundles as _bundles
        skill_dirs = [root / _bundles.normalize_bundle_id(skill_id)]
    else:
        skill_dirs = sorted(p for p in root.iterdir() if p.is_dir())
    rows: list[dict] = []
    for sdir in skill_dirs:
        if not sdir.is_dir():
            continue
        for fpath in sorted(sdir.glob('*.json')):
            try:
                spec = load_procedure_spec_file(fpath)
                rows.append({
                    'skill_id': sdir.name,
                    'procedure_id': spec['procedure_id'],
                    'title': spec['title'],
                    'description': spec['description'],
                    'spec_sha256': spec_sha256(spec),
                    'entrypoint': spec['runner'].get('entrypoint') or spec['runner'].get('module') or '',
                    'runtime': spec['runner']['runtime'],
                    'path': str(fpath),
                })
            except ValueError:
                continue
    return rows


# ---------------------------------------------------------------------------
# Pure declarative recipe compiler (over workflow_ir/1 without mutating IR v1)
# ---------------------------------------------------------------------------


def procedure_capabilities(mode: str = DEFAULT_MODE) -> tuple[str, ...]:
    if mode == 'read_only_investigation':
        return ('skill_cli', 'workspace_read', 'model_reasoning')
    return ('skill_cli', 'workspace_read', 'workspace_write', 'model_reasoning')


def procedure_effects(mode: str = DEFAULT_MODE) -> tuple[str, ...]:
    if mode == 'read_only_investigation':
        return ('cli_read_only', 'model_inference')
    return ('cli_read_only', 'workspace_write', 'model_inference')


def procedure_recipe(spec: dict, *, revision: int = 1, max_revisions: int | None = None) -> dict:
    """Return fresh pure JSON recipe data derived from a validated skill procedure spec."""
    validated = validate_procedure_spec(spec)
    mode = validated.get('mode', DEFAULT_MODE)
    catalog = _node_catalog_for_mode(mode)
    if type(revision) is not int or revision < 1:
        raise ValueError('PROCEDURE_REVISION_INVALID')
    hard = validated['budgets']['hard_max_revisions']
    max_rev = validated['budgets']['default_max_revisions'] if max_revisions is None else max_revisions
    if type(max_rev) is not int or max_rev < 1 or max_rev > hard:
        raise ValueError(f'PROCEDURE_MAX_REVISIONS_INVALID: must be 1..{hard}')
    return {
        'schema': RECIPE_SCHEMA,
        **({'mode': mode} if mode != DEFAULT_MODE else {}),
        'procedure_id': validated['procedure_id'],
        'spec_sha256': spec_sha256(validated),
        'title': validated['title'],
        'description': validated['description'],
        'revision': revision,
        'budgets': {
            'max_revisions': max_rev,
            'max_model_calls': max_rev * 2,
            'max_payload_bytes': validated['steps']['plan']['max_payload_bytes'],
            'max_payload_items': validated['steps']['plan']['max_payload_items'],
            'max_crops_per_revision': MAX_CROPS_PER_REVISION if validated['steps']['plan']['supports_crops'] else 0,
            'cmd_timeout_s': validated['budgets']['cmd_timeout_s'],
        },
        'nodes': [
            {
                'id': n['id'],
                'phase': n['phase'],
                'title': n['title'],
                'owner': n['owner'],
                'kind': n['kind'],
                'mutating': n['mutating'],
                'requires': list(n['requires']),
                'effects': list(n['effects']),
                'depends_on': list(n['depends_on']),
            }
            for n in catalog
        ],
    }


def compile_procedure(
    spec_or_recipe: dict,
    *,
    capabilities=None,
    allowed_effects=None,
    revision: int = 1,
    max_revisions: int | None = None,
) -> dict:
    """Pure compiler for a declarative skill procedure spec/recipe over workflow_ir/1."""
    if not isinstance(spec_or_recipe, dict):
        raise ValueError('PROCEDURE_RECIPE_INVALID')
    if spec_or_recipe.get('schema') == SPEC_SCHEMA:
        recipe = procedure_recipe(spec_or_recipe, revision=revision, max_revisions=max_revisions)
    elif spec_or_recipe.get('schema') == RECIPE_SCHEMA:
        recipe = spec_or_recipe
    else:
        raise ValueError('PROCEDURE_RECIPE_SCHEMA_INVALID')

    mode = recipe.get('mode', DEFAULT_MODE)
    catalog = _node_catalog_for_mode(mode)
    pid = recipe.get('procedure_id')
    if not isinstance(pid, str) or not PROCEDURE_ID_RE.fullmatch(pid):
        raise ValueError(f'PROCEDURE_UNSUPPORTED: {pid!r}')
    rev = recipe.get('revision')
    if type(rev) is not int or rev < 1:
        raise ValueError('PROCEDURE_REVISION_INVALID')
    budgets = recipe.get('budgets')
    if not isinstance(budgets, dict):
        raise ValueError('PROCEDURE_BUDGETS_INVALID')
    max_rev = budgets.get('max_revisions')
    max_calls = budgets.get('max_model_calls')
    if type(max_rev) is not int or not (1 <= max_rev <= HARD_MAX_REVISIONS):
        raise ValueError('PROCEDURE_MAX_REVISIONS_INVALID')
    if type(max_calls) is not int or max_calls < 2 or max_calls > HARD_MAX_REVISIONS * 2:
        raise ValueError('PROCEDURE_MAX_MODEL_CALLS_INVALID')

    raw_nodes = recipe.get('nodes')
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError('PROCEDURE_NODES_INVALID')
    expected_ids = [n['id'] for n in catalog]
    actual_ids = [n.get('id') for n in raw_nodes if isinstance(n, dict)]
    if actual_ids != expected_ids:
        raise ValueError('PROCEDURE_NODE_TOPOLOGY_INVALID')

    caps = procedure_capabilities(mode) if capabilities is None else capabilities
    effs = procedure_effects(mode) if allowed_effects is None else allowed_effects
    if isinstance(caps, (str, bytes)) or not hasattr(caps, '__iter__'):
        raise ValueError('PROCEDURE_CAPABILITIES_INVALID')
    if isinstance(effs, (str, bytes)) or not hasattr(effs, '__iter__'):
        raise ValueError('PROCEDURE_EFFECTS_INVALID')
    cap_set = set(caps)
    eff_set = set(effs)

    compiled_nodes: list[dict] = []
    wf_nodes: list[dict] = []
    for raw_node, spec_node in zip(raw_nodes, catalog):
        if raw_node.get('owner') != spec_node['owner'] or raw_node.get('mutating') != spec_node['mutating']:
            raise ValueError(f"PROCEDURE_NODE_CONTRACT_MISMATCH: {spec_node['id']}")
        if tuple(raw_node.get('depends_on') or ()) != spec_node['depends_on']:
            raise ValueError(f"PROCEDURE_NODE_DEPS_MISMATCH: {spec_node['id']}")
        reqs = tuple(raw_node.get('requires') or ())
        node_effs = tuple(raw_node.get('effects') or ())
        missing_caps = [c for c in reqs if c not in cap_set]
        if missing_caps:
            raise ValueError(f"PROCEDURE_CAPABILITY_MISSING: {spec_node['id']}: {', '.join(missing_caps)}")
        bad_effs = [e for e in node_effs if e not in eff_set]
        if bad_effs:
            raise ValueError(f"PROCEDURE_EFFECT_NOT_ALLOWED: {spec_node['id']}: {', '.join(bad_effs)}")
        compiled_nodes.append({
            'id': spec_node['id'],
            'phase': spec_node['phase'],
            'title': str(raw_node.get('title') or spec_node['title']),
            'owner': spec_node['owner'],
            'kind': spec_node['kind'],
            'mutating': spec_node['mutating'],
            'requires': list(reqs),
            'effects': list(node_effs),
            'depends_on': list(spec_node['depends_on']),
        })
        wf_nodes.append({
            'id': spec_node['id'],
            'operator_ref': OPERATOR_REF,
            'depends_on': list(spec_node['depends_on']),
        })

    wf_plan = compile_workflow(wf_nodes, revision=rev)
    return {
        'schema': COMPILED_SCHEMA,
        'mode': mode,
        'authority': 'NONE',
        'effects_authorized': False,
        'procedure_id': pid,
        'spec_sha256': recipe.get('spec_sha256'),
        'title': recipe.get('title', pid),
        'revision': rev,
        'budgets': deepcopy(budgets),
        'execution_order': [n['id'] for n in wf_plan['nodes']],
        'nodes': compiled_nodes,
        'workflow_plan': wf_plan,
        'deterministic_nodes': [n['id'] for n in compiled_nodes if n['owner'] == 'host'],
        'model_nodes': [n['id'] for n in compiled_nodes if n['owner'] == 'model'],
        'mutating_nodes': [n['id'] for n in compiled_nodes if n['mutating']],
    }


def render_compiled_procedure(compiled: dict) -> str:
    """Render a compiled procedure as plain text."""
    b = compiled['budgets']
    mode = compiled.get('mode', DEFAULT_MODE)
    lines = [
        f"Procedure: {compiled['procedure_id']} (revision {compiled['revision']}, mode={mode})",
        f"Title: {compiled.get('title') or compiled['procedure_id']}",
        f"Spec SHA-256: {(compiled.get('spec_sha256') or 'none')[:16]}",
        f"Authority: {compiled['authority']} (effects_authorized={compiled['effects_authorized']})",
        f"Budgets: max_revisions={b['max_revisions']}, max_model_calls={b['max_model_calls']}, "
        f"cmd_timeout_s={b['cmd_timeout_s']}",
        'Steps:',
    ]
    for node in compiled['nodes']:
        deps = ', '.join(node['depends_on']) if node['depends_on'] else 'none'
        tag = 'MUTATING (requires approval)' if node['mutating'] else node['owner']
        lines.append(f"  - {node['id']} [{node['phase']}] ({tag}) <- {deps} - {node['title']}")
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Confinement, runner resolution, template expansion, and fingerprinting
# ---------------------------------------------------------------------------


def _resolve_confined_entrypoint(skill_root: Path | str, entrypoint: str) -> Path:
    """Resolve `entrypoint` strictly inside `skill_root` without escaping via symlinks or traversal."""
    if not _is_safe_rel_path(entrypoint):
        raise ValueError('PROCEDURE_ENTRYPOINT_INVALID')
    root = Path(skill_root).resolve()
    if not root.is_dir():
        raise ValueError(f'PROCEDURE_SKILL_ROOT_MISSING: {root}')
    candidate = root / Path(entrypoint)
    # Walk path components to reject symlinks escaping skill_root.
    cur = root
    for part in Path(entrypoint).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f'PROCEDURE_ENTRYPOINT_SYMLINK_REFUSED: {entrypoint}')
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError(f'PROCEDURE_ENTRYPOINT_MISSING: {resolved}')
    return resolved


def _resolve_confined_venv_python(skill_root: Path | str, venv_rel: str) -> str:
    """Resolve a confined Python executable inside `<skill_root>/<venv_rel>` without escaping via links/junctions."""
    from . import skill_bundles as _bundles
    if not _is_safe_rel_path(venv_rel):
        raise ValueError('PROCEDURE_VENV_INVALID')
    root = Path(skill_root).resolve()
    if not root.is_dir():
        raise ValueError(f'PROCEDURE_SKILL_ROOT_MISSING: {root}')
    cur = root
    for part in Path(venv_rel).parts:
        cur = cur / part
        if not os.path.lexists(cur):
            raise ValueError(f'PROCEDURE_VENV_MISSING: {cur}')
        if _bundles._is_link_or_reparse(cur):
            raise ValueError(f'PROCEDURE_VENV_SYMLINK_REFUSED: {venv_rel}')
    venv_dir = cur.resolve()
    if not venv_dir.is_relative_to(root) or not venv_dir.is_dir():
        raise ValueError(f'PROCEDURE_VENV_MISSING: {venv_dir}')
    candidates = (
        [venv_dir / 'Scripts' / 'python.exe', venv_dir / 'bin' / 'python', venv_dir / 'bin' / 'python3']
        if os.name == 'nt'
        else [venv_dir / 'bin' / 'python', venv_dir / 'bin' / 'python3', venv_dir / 'Scripts' / 'python.exe']
    )
    for cand in candidates:
        bin_dir = cand.parent
        if not os.path.lexists(bin_dir) or _bundles._is_link_or_reparse(bin_dir):
            continue
        if not os.path.lexists(cand):
            continue
        if _bundles._is_link_or_reparse(cand):
            if os.name == 'nt':
                raise ValueError(f'PROCEDURE_VENV_SYMLINK_REFUSED: {cand}')
            # On POSIX, standard `python3 -m venv` symlinks bin/python to the base Python interpreter;
            # accept a POSIX symlink ONLY if its resolved target is a trusted host Python executable.
            resolved_cand = cand.resolve()
            trusted = {Path(sys.executable).resolve()}
            base_exe = getattr(sys, '_base_executable', None)
            if base_exe:
                trusted.add(Path(base_exe).resolve())
            for name in ('python3', 'python'):
                found = shutil.which(name)
                if found:
                    trusted.add(Path(found).resolve())
            if resolved_cand in trusted and resolved_cand.is_file():
                return str(cand)
            raise ValueError(f'PROCEDURE_VENV_SYMLINK_REFUSED: {cand}')
        resolved_cand = cand.resolve()
        if not resolved_cand.is_relative_to(venv_dir) or not resolved_cand.is_file():
            raise ValueError(f'PROCEDURE_VENV_SYMLINK_REFUSED: {cand}')
        return str(resolved_cand)
    raise ValueError(f'PROCEDURE_VENV_PYTHON_MISSING: no python executable found under {venv_dir}')


def _resolve_confined_python_module(
    skill_root: Path | str,
    module_name: str,
    runtime_source_dirs: list[str],
) -> list[str]:
    """Verify `module_name` exists inside `skill_root`'s declared `runtime_source_dirs` (no links) and return PYTHONPATH roots."""
    from . import skill_bundles as _bundles
    if not isinstance(module_name, str) or not PYTHON_MODULE_RE.fullmatch(module_name):
        raise ValueError('PROCEDURE_MODULE_INVALID')
    root = Path(skill_root).resolve()
    if not root.is_dir():
        raise ValueError(f'PROCEDURE_SKILL_ROOT_MISSING: {root}')

    def _walk_confined(rel_parts: tuple[str, ...]) -> Path | None:
        cur = root
        for part in rel_parts:
            cur = cur / part
            if not os.path.lexists(cur):
                return None
            if _bundles._is_link_or_reparse(cur):
                raise ValueError(f'PROCEDURE_MODULE_SYMLINK_REFUSED: {cur}')
        res = cur.resolve()
        if not res.is_relative_to(root):
            raise ValueError(f'PROCEDURE_MODULE_OUTSIDE_SKILL_ROOT: {cur}')
        return res

    mod_parts = tuple(module_name.split('.'))
    matched_roots: list[str] = []
    extra_roots: list[str] = []

    for sub in runtime_source_dirs:
        if not _is_safe_rel_path(sub):
            raise ValueError(f'PROCEDURE_RUNTIME_SOURCE_DIR_INVALID: {sub}')
        sub_parts = Path(sub).parts
        sub_dir = _walk_confined(sub_parts)
        if sub_dir is None or not sub_dir.is_dir():
            continue
        # `sub` must itself be the import root (e.g. `src` containing `pkg/sub/__main__.py` or `pkg/sub.py`)
        # so every imported parent package and sibling module is covered by `runtime_tree_fingerprint`.
        pkg_main = _walk_confined(sub_parts + mod_parts + ('__main__.py',))
        mod_file = _walk_confined(sub_parts + mod_parts[:-1] + (mod_parts[-1] + '.py',))
        if (pkg_main is not None and pkg_main.is_file()) or (mod_file is not None and mod_file.is_file()):
            matched_roots.append(str(sub_dir))
            continue
        extra_roots.append(str(sub_dir))

    if not matched_roots:
        raise ValueError(
            f'PROCEDURE_MODULE_NOT_IN_SKILL_SOURCES: module {module_name!r} not found under '
            f'runtime_source_dirs={runtime_source_dirs!r} in {root}'
        )
    ordered: list[str] = []
    for p in matched_roots + extra_roots:
        if p not in ordered:
            ordered.append(p)
    return ordered


def _resolve_runner_env(spec: dict, skill_root: Path | str) -> dict[str, str] | None:
    """Return a confined subprocess environment for `python_module` runners (excluding workspace cwd & ambient PYTHONPATH)."""
    validated = validate_procedure_spec(spec)
    runner = validated['runner']
    if runner['runtime'] != 'python_module':
        return None
    source_roots = _resolve_confined_python_module(skill_root, runner['module'], runner['runtime_source_dirs'])
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(source_roots)
    env['PYTHONSAFEPATH'] = '1'
    return env


def _resolve_runner_prefix(
    spec: dict,
    skill_root: Path | str,
    *,
    runtime_bin: str | None = None,
    runner_cmd: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    validated = validate_procedure_spec(spec)
    runner = validated['runner']
    runtime = runner['runtime']
    if runtime == 'python_module':
        module_name = runner['module']
        _resolve_confined_python_module(skill_root, module_name, runner['runtime_source_dirs'])
        if runner_cmd is not None:
            if not isinstance(runner_cmd, (list, tuple)) or not runner_cmd or any(not isinstance(x, str) or not x for x in runner_cmd):
                raise ValueError('PROCEDURE_RUNNER_CMD_INVALID')
            return [*runner_cmd, '-m', module_name]
        if runtime_bin:
            exe = runtime_bin
        elif runner.get('venv'):
            exe = _resolve_confined_venv_python(skill_root, runner['venv'])
        else:
            exe = sys.executable
        return [exe, '-B', '-P', '-m', module_name]

    entry = _resolve_confined_entrypoint(skill_root, runner['entrypoint'])
    if runner_cmd is not None:
        if not isinstance(runner_cmd, (list, tuple)) or not runner_cmd or any(not isinstance(x, str) or not x for x in runner_cmd):
            raise ValueError('PROCEDURE_RUNNER_CMD_INVALID')
        return [*runner_cmd, str(entry)]
    if runtime == 'node':
        exe = runtime_bin or shutil.which('node')
        if not exe:
            raise ValueError('PROCEDURE_RUNTIME_MISSING: node executable not found on PATH')
        return [exe, str(entry)]
    if runtime == 'python':
        if runtime_bin:
            exe = runtime_bin
        elif runner.get('venv'):
            exe = _resolve_confined_venv_python(skill_root, runner['venv'])
        else:
            exe = sys.executable
        return [exe, '-B', str(entry)]
    if runtime == 'executable':
        return [str(entry)]
    raise ValueError(f'PROCEDURE_RUNTIME_UNSUPPORTED: {runtime!r}')


def runtime_tree_fingerprint(spec: dict, skill_root: Path | str) -> str:
    """Deterministic SHA-256 over executable sources declared by `spec['runner']` inside `skill_root`."""
    validated = validate_procedure_spec(spec)
    root = Path(skill_root).resolve()
    exts = set(validated['runner']['runtime_source_exts'])
    dirs = validated['runner']['runtime_source_dirs']
    entry_rel = validated['runner'].get('entrypoint')
    h = hashlib.sha256()
    seen: set[str] = set()
    files: list[Path] = []
    if entry_rel:
        entry_file = root / Path(entry_rel)
        if entry_file.is_file() and not entry_file.is_symlink():
            files.append(entry_file)
            seen.add(entry_rel)
    for sub in dirs:
        base = root / Path(sub)
        if not base.is_dir() or base.is_symlink():
            continue
        for p in sorted(base.rglob('*')):
            if not p.is_file() or p.is_symlink():
                continue
            if p.suffix.lower() not in exts or 'node_modules' in p.parts or '__pycache__' in p.parts:
                continue
            rel = p.relative_to(root).as_posix()
            if rel not in seen:
                seen.add(rel)
                files.append(p)
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    for p in files:
        rel = p.relative_to(root).as_posix()
        h.update(rel.encode('utf-8'))
        h.update(b'\0')
        h.update(p.read_bytes())
        h.update(b'\0')
    h.update(f'count={len(files)}'.encode('ascii'))
    return h.hexdigest()


def _resolve_confined_target(
    workspace_root: Path | str,
    target_file: Path | str,
    *,
    allowed_extensions: list[str],
    must_exist: bool = True,
) -> tuple[Path, str]:
    ws = Path(workspace_root).resolve()
    if not ws.is_dir():
        raise ValueError(f'PROCEDURE_WORKSPACE_MISSING: {ws}')
    raw = Path(target_file)
    candidate = raw if raw.is_absolute() else (ws / raw)
    if candidate.is_symlink():
        raise ValueError('PROCEDURE_TARGET_SYMLINK_REFUSED')
    resolved = candidate.resolve()
    if not resolved.is_relative_to(ws):
        raise ValueError('PROCEDURE_TARGET_OUTSIDE_WORKSPACE')
    if must_exist:
        if not resolved.is_file():
            raise ValueError(f'PROCEDURE_TARGET_MISSING: {resolved}')
    elif resolved.exists() and not resolved.is_file():
        raise ValueError(f'PROCEDURE_TARGET_NOT_FILE: {resolved}')
    rel = resolved.relative_to(ws).as_posix()
    # Reject symlinked intermediate directory components inside workspace.
    cur = ws
    for part in resolved.relative_to(ws).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError('PROCEDURE_TARGET_SYMLINK_REFUSED')
    if allowed_extensions:
        low = resolved.name.lower()
        if not any(low.endswith(ext) for ext in allowed_extensions):
            raise ValueError(f"PROCEDURE_TARGET_EXTENSION_INVALID: expected one of {', '.join(allowed_extensions)}")
    return resolved, rel


def _validate_params(spec: dict, params: dict | None) -> dict[str, str]:
    declared = spec['parameters']
    raw = params or {}
    if not isinstance(raw, dict):
        raise ValueError('PROCEDURE_PARAMS_INVALID')
    unknown = set(raw) - set(declared)
    if unknown:
        raise ValueError(f"PROCEDURE_UNKNOWN_PARAMS: {', '.join(sorted(unknown))}")
    cleaned: dict[str, str] = {}
    for pname, pspec in declared.items():
        val = raw.get(pname)
        if val is None or (isinstance(val, str) and not val.strip()):
            if pspec['required']:
                raise ValueError(f'PROCEDURE_PARAM_REQUIRED: {pname}')
            continue
        if not isinstance(val, str):
            val = str(val)
        val = val.strip()
        if len(val) > 512 or any(c in val for c in ('\x00', '\r', '\n')):
            raise ValueError(f'PROCEDURE_PARAM_INVALID: {pname}')
        if pspec['flag_safe'] and val.startswith('-'):
            raise ValueError(f'PROCEDURE_PARAM_FLAG_REFUSED: {pname}')
        cleaned[pname] = val
    return cleaned


def _extract_json_vars(
    stdout: str,
    extract_spec: dict[str, str],
    *,
    cwd: Path,
    confine_roots: tuple[Path, ...],
) -> dict[str, str]:
    """Extract bounded scalar variables from CLI JSON stdout and confine any path-like values to `confine_roots`."""
    if not extract_spec:
        return {}
    text = (stdout or '').strip()
    if not text:
        raise ValueError('PROCEDURE_OBSERVE_JSON_EMPTY')
    try:
        root_obj = json.loads(text)
    except ValueError:
        root_obj = _extract_json_object(text)
    if not isinstance(root_obj, dict):
        raise ValueError('PROCEDURE_OBSERVE_JSON_NOT_OBJECT')
    from . import skill_bundles as _bundles
    resolved_roots = tuple(r.resolve() for r in confine_roots)
    extracted: dict[str, str] = {}
    for var_name, dotted in extract_spec.items():
        cur = root_obj
        for seg in dotted.split('.'):
            if isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
                cur = cur[int(seg)]
            else:
                raise ValueError(f'PROCEDURE_OBSERVE_JSON_PATH_MISSING: {var_name} ({dotted})')
        if isinstance(cur, bool) or cur is None or isinstance(cur, (dict, list)):
            raise ValueError(f'PROCEDURE_OBSERVE_JSON_VALUE_INVALID: {var_name}')
        val = str(cur).strip()
        if not val or len(val) > 512 or any(ch in val for ch in ('\x00', '\r', '\n')):
            raise ValueError(f'PROCEDURE_OBSERVE_JSON_VALUE_INVALID: {var_name}')
        if val.startswith('-'):
            raise ValueError(f'PROCEDURE_OBSERVE_JSON_FLAG_REFUSED: {var_name}')
        if val in ('.', '..') or val.startswith('~'):
            raise ValueError(f'PROCEDURE_OBSERVE_JSON_PATH_OUTSIDE_CONFINEMENT: {var_name}')
        is_path_shaped = ('/' in val or '\\' in val or bool(_WIN_DRIVE_RE.match(val)))
        bare_cand = None if is_path_shaped else (cwd / val)
        if is_path_shaped or (bare_cand is not None and os.path.lexists(bare_cand)):
            raw_p = Path(val)
            cand = raw_p if raw_p.is_absolute() else (cwd / raw_p)
            if os.path.lexists(cand) and _bundles._is_link_or_reparse(cand):
                raise ValueError(f'PROCEDURE_OBSERVE_JSON_PATH_OUTSIDE_CONFINEMENT: {var_name}')
            res = cand.resolve()
            if not any(res.is_relative_to(r) for r in resolved_roots):
                raise ValueError(f'PROCEDURE_OBSERVE_JSON_PATH_OUTSIDE_CONFINEMENT: {var_name}')
        extracted[var_name] = val
    return extracted


def _expand_argv(
    template: list[str],
    *,
    mapping: dict[str, str],
    params: dict[str, str],
    observed: dict[str, str] | None = None,
    payload_flags: list[str] | None = None,
) -> list[str]:
    obs = observed or {}
    out: list[str] = []
    for tok in template:
        if tok == '{payload_flags}':
            if payload_flags is None:
                raise ValueError('PROCEDURE_PAYLOAD_FLAGS_UNBOUND')
            out.extend(payload_flags)
            continue

        def repl(match: re.Match) -> str:
            key = match.group(1)
            if key.startswith('param:'):
                pname = key.split(':', 1)[1]
                if pname not in params:
                    raise ValueError(f'PROCEDURE_PARAM_REQUIRED: {pname}')
                return params[pname]
            if key.startswith('observed:'):
                oname = key.split(':', 1)[1]
                if oname not in obs:
                    raise ValueError(f'PROCEDURE_OBSERVED_VAR_UNBOUND: {oname}')
                return obs[oname]
            if key not in mapping:
                raise ValueError(f'PROCEDURE_PLACEHOLDER_UNBOUND: {key}')
            return mapping[key]
        out.append(PLACEHOLDER_RE.sub(repl, tok))
    return out


def _verify_single_file_dry_diff(
    dry_stdout: str,
    target_path: Path,
    *,
    header: str,
    line_pattern: str,
    target_text: str | None = None,
) -> str | None:
    """Confirm dry-run diff output modifies ONLY `target_path` (blocks cross-file include/import mutations)."""
    lines = dry_stdout.splitlines()
    try:
        start_idx = next(i for i, ln in enumerate(lines) if ln.strip() == header)
    except StopIteration:
        return f'PROCEDURE_DRY_DIFF_HEADER_MISSING: expected {header!r}'
    pat = re.compile(line_pattern)
    expected_name = target_path.name.lower()
    expected_posix = target_path.as_posix().lower()
    found_any = False
    for ln in lines[start_idx + 1:]:
        if not ln.startswith(' '):
            break
        m = pat.match(ln)
        if not m:
            continue
        found_any = True
        touched = m.group(1).strip().replace('\\', '/').lower()
        if touched != expected_name and not expected_posix.endswith('/' + touched) and touched != expected_posix:
            return f'PROCEDURE_CROSS_FILE_EDIT_REFUSED: dry-run would mutate {m.group(1).strip()!r}, not {target_path.name!r}'
    if not found_any:
        return 'PROCEDURE_DRY_DIFF_EMPTY: no target file hunk found under diff header'
    return None


def _run_cli(
    prefix: list[str],
    args: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    env: dict[str, str] | None = None,
) -> dict:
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
        'stdout': proc.stdout or '',
        'stderr': proc.stderr or '',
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
    current_spec_sha256: str | None = None,
) -> str:
    """Pure, inert status check comparing current skill revision & spec digest against recorded probe receipt."""
    if not isinstance(verification, dict) or not verification.get('status'):
        return 'UNVERIFIED'
    rec_head = verification.get('origin_git_head')
    rec_snap = verification.get('snapshot_id')
    rec_spec = verification.get('spec_sha256')
    head_changed = bool(origin_git_head and rec_head and origin_git_head != rec_head)
    head_appeared_or_lost = (origin_git_head is None) != (rec_head is None)
    snap_changed = bool(snapshot_id and rec_snap and snapshot_id != rec_snap)
    spec_changed = bool(current_spec_sha256 and rec_spec != current_spec_sha256)
    if head_changed or head_appeared_or_lost or snap_changed or spec_changed:
        return 'UNVERIFIED_AFTER_UPDATE'
    if verification.get('status') == 'COMPATIBLE':
        return 'VERIFIED'
    return 'INCOMPATIBLE'


def probe_procedure_contract(
    spec: dict,
    skill_root: Path | str,
    *,
    origin_git_head: str | None = None,
    snapshot_id: str | None = None,
    runtime_bin: str | None = None,
    runner_cmd: list[str] | tuple[str, ...] | None = None,
    timeout_s: float = 30.0,
) -> dict:
    """Run the spec's deterministic CLI contract probe in an isolated temp directory (0 LLM tokens, 0 project writes)."""
    validated = validate_procedure_spec(spec)
    mode = validated.get('mode', DEFAULT_MODE)
    is_read_only = mode == 'read_only_investigation'
    pid = validated['procedure_id']
    s_sha = spec_sha256(validated)
    probe_spec = validated['contract_probe']
    steps_total = len(probe_spec['steps'])
    steps: list[dict] = []
    failed_step: str | None = None
    failure_detail = ''
    try:
        prefix = _resolve_runner_prefix(validated, skill_root, runtime_bin=runtime_bin, runner_cmd=runner_cmd)
        runner_env = _resolve_runner_env(validated, skill_root)
    except ValueError as exc:
        return {
            'schema': PROBE_SCHEMA,
            'procedure_id': pid,
            'spec_sha256': s_sha,
            'status': 'INCOMPATIBLE',
            'origin_path': str(Path(skill_root)),
            'origin_git_head': origin_git_head,
            'snapshot_id': snapshot_id,
            'runtime_tree_sha256': None,
            'verified_at': _now_iso(),
            'failed_step': 'entrypoint',
            'detail': str(exc),
            'steps_passed': 0,
            'steps_total': steps_total,
            'steps': [],
        }

    rt_tree_sha = runtime_tree_fingerprint(validated, skill_root)
    diff_header = validated['target']['single_file_diff_header']
    diff_pat = validated['target']['single_file_diff_line_pattern']
    plan_spec = validated['steps']['plan']
    probe_payload_flags: list[str] | None = None
    if plan_spec['payload_format'] == 'cli_flags':
        _, probe_payload_flags = _validate_cli_flags_payload(
            json.loads(probe_spec['payload_content']),
            allowed_flags=plan_spec['allowed_flags'],
            max_items=plan_spec['max_payload_items'],
        )

    is_read_only = validated.get('mode', DEFAULT_MODE) == 'read_only_investigation'
    with tempfile.TemporaryDirectory(prefix='tare-skill-probe-') as tmp_str:
        tmp = Path(tmp_str)
        work_dir = tmp / 'work'
        work_dir.mkdir(parents=True, exist_ok=True)
        if is_read_only:
            # Stage read-only fixture in a dedicated input subdir so work_dir / payload / out_file stay strictly outside fixture.parent.
            input_dir = tmp / 'input'
            payload_dir = tmp / 'payload'
            out_dir = tmp / 'out'
            input_dir.mkdir(parents=True, exist_ok=True)
            payload_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            fixture = input_dir / probe_spec['fixture_filename']
            payload_file = payload_dir / probe_spec['payload_filename']
        else:
            out_dir = tmp
            fixture = tmp / probe_spec['fixture_filename']
            payload_file = tmp / probe_spec['payload_filename']
        if 'fixture_content_base64' in probe_spec:
            fixture.write_bytes(base64.b64decode(probe_spec['fixture_content_base64']))
        else:
            fixture.write_text(probe_spec['fixture_content'], encoding='utf-8')
        payload_file.write_text(probe_spec['payload_content'], encoding='utf-8')
        probe_observed: dict[str, str] = {}

        for pstep in probe_spec['steps']:
            if failed_step is not None:
                break
            sname = pstep['name']
            before_sha = _sha256_file(fixture)
            out_path = (out_dir / pstep['out_filename']) if pstep.get('out_filename') else None
            mapping = {'fixture_file': str(fixture), 'payload_file': str(payload_file), 'work_dir': str(work_dir)}
            if out_path is not None:
                mapping['out_file'] = str(out_path)
            try:
                argv = _expand_argv(
                    pstep['argv'],
                    mapping=mapping,
                    params={},
                    observed=probe_observed,
                    payload_flags=probe_payload_flags,
                )
            except ValueError as exc:
                steps.append({'name': sname, 'ok': False, 'returncode': None, 'duration_ms': 0, 'detail': str(exc)[:400]})
                failed_step = sname
                failure_detail = str(exc)[:400]
                break
            try:
                res = _run_cli(prefix, argv, cwd=(work_dir if is_read_only else tmp), timeout_s=timeout_s, env=runner_env)
            except (OSError, subprocess.SubprocessError) as exc:
                steps.append({'name': sname, 'ok': False, 'returncode': None, 'duration_ms': 0, 'detail': str(exc)[:400]})
                failed_step = sname
                failure_detail = str(exc)[:400]
                break

            try:
                after_sha = _sha256_file(fixture)
            except OSError:
                after_sha = None
            ok = True
            detail = 'ok'
            if res['returncode'] != pstep['expect_rc']:
                ok = False
                detail = (res['stderr'] or res['stdout'] or f"expected rc={pstep['expect_rc']}, got {res['returncode']}")
            if ok and pstep['expect_stdout_contains'] and pstep['expect_stdout_contains'] not in res['stdout']:
                ok = False
                detail = f"stdout missing expected substring {pstep['expect_stdout_contains']!r}"
            if ok and (pstep['expect_unchanged_fixture'] or is_read_only) and after_sha != before_sha:
                ok = False
                detail = 'read-only probe step mutated or deleted fixture' if is_read_only else 'dry-run step mutated or deleted fixture'
            if ok and pstep['expect_changed_fixture'] and after_sha == before_sha:
                ok = False
                detail = 'apply step exited 0 without modifying fixture'
            if ok and pstep['verify_single_file_diff'] and diff_header and diff_pat:
                err = _verify_single_file_dry_diff(res['stdout'], fixture, header=diff_header, line_pattern=diff_pat)
                if err is not None:
                    ok = False
                    detail = err
            if ok and out_path is not None:
                if not out_path.is_file():
                    ok = False
                    detail = f'expected output file {out_path.name} was not created'
                elif pstep['expect_out_magic_hex']:
                    expected_bytes = bytes.fromhex(pstep['expect_out_magic_hex'])
                    if not out_path.read_bytes().startswith(expected_bytes):
                        ok = False
                        detail = f'output file {out_path.name} magic header mismatch'
            if ok and pstep.get('extract_json'):
                extract_src = res['stdout']
                if out_path is not None and out_path.is_file():
                    try:
                        out_txt = out_path.read_text(encoding='utf-8', errors='replace')
                        if out_txt.strip():
                            extract_src = out_txt
                    except OSError:
                        pass
                try:
                    extracted = _extract_json_vars(
                        extract_src, pstep['extract_json'], cwd=(work_dir if is_read_only else tmp), confine_roots=(tmp,),
                    )
                    probe_observed.update(extracted)
                except ValueError as exc:
                    ok = False
                    detail = str(exc)

            steps.append({
                'name': sname,
                'ok': ok,
                'returncode': res['returncode'],
                'duration_ms': res['duration_ms'],
                'detail': detail[:400],
            })
            if not ok:
                failed_step = sname
                failure_detail = detail[:400]

    passed = sum(1 for s in steps if s['ok'])
    return {
        'schema': PROBE_SCHEMA,
        'procedure_id': pid,
        'spec_sha256': s_sha,
        'status': 'COMPATIBLE' if failed_step is None and passed == steps_total else 'INCOMPATIBLE',
        'origin_path': str(Path(skill_root).resolve()),
        'origin_git_head': origin_git_head,
        'snapshot_id': snapshot_id,
        'runtime_tree_sha256': rt_tree_sha,
        'verified_at': _now_iso(),
        'failed_step': failed_step,
        'detail': f'all {steps_total} CLI contract checks passed' if failed_step is None else failure_detail,
        'steps_passed': passed,
        'steps_total': steps_total,
        'steps': steps,
    }


# ---------------------------------------------------------------------------
# Proposal / verdict validation (pass-through payload — zero tool-schema duplication)
# ---------------------------------------------------------------------------


def _validate_proposal(proposal: dict, *, plan_spec: dict, mode: str = DEFAULT_MODE) -> dict:
    if not isinstance(proposal, dict):
        raise ValueError('PROCEDURE_PROPOSAL_INVALID')
    action = proposal.get('action')
    if action == 'escalate':
        reason = proposal.get('reason')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('PROCEDURE_ESCALATE_REASON_REQUIRED')
        return {'action': 'escalate', 'reason': reason.strip()[:500]}
    if mode == 'read_only_investigation':
        if action == 'finish':
            summary = proposal.get('summary')
            if not isinstance(summary, str) or not summary.strip():
                raise ValueError('PROCEDURE_FINISH_SUMMARY_REQUIRED')
            return {'action': 'finish', 'summary': summary.strip()[:2000]}
        if action not in ('query', 'execute'):
            raise ValueError('PROCEDURE_PROPOSAL_ACTION_INVALID')
        norm_action = 'query'
    else:
        if action != 'edit':
            raise ValueError('PROCEDURE_PROPOSAL_ACTION_INVALID')
        norm_action = 'edit'

    pfield = plan_spec['payload_field']
    ptype = plan_spec['payload_type']
    pformat = plan_spec.get('payload_format', 'json_file')
    payload = proposal.get(pfield)
    if pformat == 'cli_flags':
        payload, _ = _validate_cli_flags_payload(
            payload,
            allowed_flags=plan_spec['allowed_flags'],
            max_items=plan_spec['max_payload_items'],
        )
    elif ptype == 'list':
        if not isinstance(payload, list) or not payload or len(payload) > plan_spec['max_payload_items']:
            raise ValueError('PROCEDURE_PAYLOAD_INVALID')
        if any(not isinstance(item, dict) or not item for item in payload):
            raise ValueError('PROCEDURE_PAYLOAD_ITEMS_INVALID')
    else:
        if not isinstance(payload, dict) or not payload:
            raise ValueError('PROCEDURE_PAYLOAD_INVALID')
    encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    if len(encoded) > plan_spec['max_payload_bytes']:
        raise ValueError('PROCEDURE_PAYLOAD_TOO_LARGE')

    crops: list[list[int]] = []
    raw_crops = proposal.get('crops') or []
    if plan_spec['supports_crops']:
        if not isinstance(raw_crops, list) or len(raw_crops) > MAX_CROPS_PER_REVISION:
            raise ValueError('PROCEDURE_CROPS_INVALID')
        for crop in raw_crops:
            if (
                not isinstance(crop, (list, tuple))
                or len(crop) != 4
                or any(type(v) is not int for v in crop)
                or crop[0] < 0 or crop[1] < 0 or crop[2] <= 0 or crop[3] <= 0
            ):
                raise ValueError('PROCEDURE_CROP_RECT_INVALID')
            crops.append(list(crop))

    allow_ids: list[str] = []
    raw_allow = proposal.get('allow') or []
    if plan_spec['supports_allow']:
        if not isinstance(raw_allow, list) or len(raw_allow) > MAX_ALLOW_IDS:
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
        'action': norm_action,
        'payload': deepcopy(payload),
        'crops': crops,
        'allow': allow_ids,
        'rationale': rationale.strip()[:800],
    }


def _validate_review_verdict(verdict: dict, *, check_rc: int | None, require_zero_check: bool) -> dict:
    if not isinstance(verdict, dict):
        raise ValueError('PROCEDURE_VERDICT_INVALID')
    action = verdict.get('action')
    if action == 'accept':
        allow_warn = bool(verdict.get('accept_with_warnings', False))
        if require_zero_check and check_rc is not None and check_rc != 0 and not allow_warn:
            raise ValueError('PROCEDURE_ACCEPT_REFUSED_CHECK_WARNINGS')
        summary = verdict.get('summary', '')
        if not isinstance(summary, str):
            raise ValueError('PROCEDURE_SUMMARY_INVALID')
        return {'action': 'accept', 'summary': summary.strip()[:2000], 'accept_with_warnings': allow_warn}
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
    """Explicitly reconcile any UNKNOWN node (`apply` or `dry_run`), never blind-retrying."""
    if resolution not in ('rollback', 'accept_disk'):
        raise ValueError('PROCEDURE_RECONCILIATION_INVALID')
    rd = Path(run_dir).resolve()
    state = load_procedure_state(rd)
    obs = state['observations']
    unknown_nodes = [nid for nid, rec in obs.items() if isinstance(rec, dict) and rec.get('state') == 'UNKNOWN']
    if not unknown_nodes:
        raise ValueError('PROCEDURE_NOT_UNKNOWN')
    target_path, _ = _resolve_confined_target(
        Path(state['workspace_root']),
        state['target_file'],
        allowed_extensions=[],
        must_exist=(resolution != 'rollback'),
    )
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
        state['reconciliation'] = {
            'resolution': 'rollback',
            'nodes': unknown_nodes,
            'at': _now_iso(),
            'restored_sha256': latest_snap['sha256'],
        }
    else:
        if unknown_nodes != ['apply']:
            raise ValueError('PROCEDURE_ACCEPT_DISK_ONLY_FOR_APPLY')
        apply_extract_keys = set(state.get('apply_extract_keys') or ())
        observe_extract_keys = set(state.get('observe_extract_keys') or ())
        if apply_extract_keys and not apply_extract_keys.issubset(observe_extract_keys):
            raise ValueError(
                'PROCEDURE_ACCEPT_DISK_UNRECOVERABLE_VARS: apply.extract_json variables '
                f'{sorted(apply_extract_keys - observe_extract_keys)!r} cannot be reconstructed from disk; '
                'reconcile with resolution="rollback" instead'
            )
        disk_sha = _sha256_file(target_path)
        if snaps:
            snaps[-1]['post_sha256'] = disk_sha
        if apply_extract_keys:
            rnd = state.setdefault('current_round', {})
            rnd.pop('apply_extracted_vars', None)
            rnd['needs_post_apply_reobserve'] = True
        obs['apply'] = {'state': 'SUCCEEDED', 'ready': False}
        state['status'] = 'RUNNING'
        state['reconciliation'] = {
            'resolution': 'accept_disk',
            'nodes': unknown_nodes,
            'at': _now_iso(),
            'accepted_sha256': disk_sha,
        }
    _save_state(rd, state)
    return state


def run_procedure(
    spec: dict,
    *,
    workspace_root: Path | str,
    target_file: Path | str,
    prompt: str,
    skill_root: Path | str,
    run_dir: Path | str,
    plan_fn: Callable[[dict], dict],
    review_fn: Callable[[dict], dict],
    params: dict[str, str] | None = None,
    allow_write: bool = False,
    max_revisions: int | None = None,
    contract_status: str | None = None,
    skill_origin_git_head: str | None = None,
    skill_snapshot_id: str | None = None,
    runtime_bin: str | None = None,
    runner_cmd: list[str] | tuple[str, ...] | None = None,
    cmd_timeout_s: float | None = None,
    resume: bool = False,
    route_name: str | None = None,
    model_name: str | None = None,
) -> dict:
    """Execute or resume a declarative skill procedure driven exclusively by workflow_reducer."""
    validated = validate_procedure_spec(spec)
    mode = validated.get('mode', DEFAULT_MODE)
    is_read_only = mode == 'read_only_investigation'
    pid = validated['procedure_id']
    s_sha = spec_sha256(validated)
    if contract_status == 'INCOMPATIBLE':
        raise ValueError('PROCEDURE_CONTRACT_BROKEN')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('PROCEDURE_PROMPT_INVALID')

    clean_params = _validate_params(validated, params)
    rd = Path(run_dir).resolve()
    ws_resolved = Path(workspace_root).resolve()
    if rd.is_relative_to(ws_resolved):
        raise ValueError('PROCEDURE_RUN_DIR_INSIDE_WORKSPACE')
    target_path, rel_target = _resolve_confined_target(
        ws_resolved, target_file, allowed_extensions=validated['target']['allowed_extensions'],
    )
    prefix = _resolve_runner_prefix(validated, skill_root, runtime_bin=runtime_bin, runner_cmd=runner_cmd)
    runner_env = _resolve_runner_env(validated, skill_root)
    live_rt_sha = runtime_tree_fingerprint(validated, skill_root)
    eff_timeout = validated['budgets']['cmd_timeout_s'] if cmd_timeout_s is None else float(cmd_timeout_s)

    t_start = time.monotonic()
    state_file = rd / 'procedure_state.json'

    if not resume and rd.exists() and any(rd.iterdir()):
        raise ValueError('PROCEDURE_RUN_DIR_ALREADY_EXISTS')
    rd.mkdir(parents=True, exist_ok=True)

    if resume and state_file.is_file():
        state = load_procedure_state(rd)
        if (
            state['procedure_id'] != pid
            or state['workspace_root'] != str(ws_resolved)
            or state['target_file'] != rel_target
            or state.get('params') != clean_params
        ):
            raise ValueError('PROCEDURE_RESUME_TARGET_MISMATCH')
        if (
            state.get('spec_sha256') != s_sha
            or state.get('skill_origin_path') != str(Path(skill_root).resolve())
            or state.get('skill_snapshot_id') != skill_snapshot_id
            or state.get('skill_origin_git_head') != skill_origin_git_head
            or state.get('runtime_tree_sha256') != live_rt_sha
        ):
            raise ValueError('PROCEDURE_RESUME_SKILL_MISMATCH')
        compiled = state['compiled_recipe']
        if not is_read_only and state['observations'].get('apply', {}).get('state') == 'PENDING':
            state['observations']['apply']['ready'] = bool(allow_write)
            if not allow_write:
                state['observations']['apply']['reason'] = 'workspace-edit-approved required'
            else:
                state['observations']['apply'].pop('reason', None)
    else:
        raw_recipe = procedure_recipe(validated, revision=1, max_revisions=max_revisions)
        compiled = compile_procedure(
            raw_recipe,
            capabilities=procedure_capabilities(mode),
            allowed_effects=procedure_effects(mode),
        )
        state = {
            'schema': RUN_SCHEMA,
            'mode': mode,
            'procedure_id': pid,
            'spec_sha256': s_sha,
            'compiled_recipe': compiled,
            'workspace_root': str(ws_resolved),
            'target_file': rel_target,
            'params': clean_params,
            'prompt': prompt.strip(),
            'skill_origin_path': str(Path(skill_root).resolve()),
            'skill_origin_git_head': skill_origin_git_head,
            'skill_snapshot_id': skill_snapshot_id,
            'runtime_tree_sha256': live_rt_sha,
            'observe_extract_keys': sorted((validated['steps']['observe'].get('extract_json') or {}).keys()),
            'apply_extract_keys': sorted(((validated['steps'].get('apply') or {}).get('extract_json') or {}).keys()),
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
                'observe_output': '',
                'baseline_artifact': None,
                'prior_feedback': None,
                'prior_findings': [],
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
    steps_spec = validated['steps']

    def _record_timing(step_name: str, ms: int) -> None:
        timings = state['metrics']['step_timings_ms']
        timings[step_name] = timings.get(step_name, 0) + int(ms)

    def _runtime_drifted() -> bool:
        try:
            runner = validated['runner']
            if runner.get('entrypoint'):
                _resolve_confined_entrypoint(skill_root, runner['entrypoint'])
            if runner.get('runtime') == 'python_module':
                _resolve_confined_python_module(skill_root, runner['module'], runner['runtime_source_dirs'])
            if runner.get('venv'):
                _resolve_confined_venv_python(skill_root, runner['venv'])
            return runtime_tree_fingerprint(validated, skill_root) != state['runtime_tree_sha256']
        except ValueError:
            return True

    work_dir = rd / 'work'
    work_dir.mkdir(parents=True, exist_ok=True)

    def _current_observed_vars() -> dict[str, str]:
        obs = dict(state['context'].get('observed_vars') or {})
        obs.update(state['current_round'].get('observed_vars') or {})
        return obs

    def _payload_flags_for_round(rnd: dict) -> list[str] | None:
        if steps_spec['plan'].get('payload_format') != 'cli_flags':
            return None
        raw_items = json.loads(Path(rnd['payload_path']).read_text(encoding='utf-8'))
        _, flat = _validate_cli_flags_payload(
            raw_items,
            allowed_flags=steps_spec['plan']['allowed_flags'],
            max_items=steps_spec['plan']['max_payload_items'],
        )
        return flat

    def _target_intact() -> bool:
        if not is_read_only or not state.get('baseline_snapshot'):
            return True
        try:
            return target_path.is_file() and _sha256_file(target_path) == state['baseline_snapshot']['sha256']
        except OSError:
            return False

    def _finish(status: str, *, summary: str = '', escalate_reason: str | None = None, blocked_reason: str | None = None) -> dict:
        target_unchanged: bool | None = None
        if is_read_only and state.get('baseline_snapshot'):
            target_unchanged = _target_intact()
            if status == 'ACCEPTED' and not target_unchanged:
                status = 'FAILED'
                blocked_reason = 'PROCEDURE_READ_ONLY_TARGET_MUTATED: target modified or deleted before completion'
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
            'mode': mode,
            'procedure_id': pid,
            'spec_sha256': s_sha,
            'status': state['status'],
            'workspace_root': state['workspace_root'],
            'target_file': state['target_file'],
            **({'target_verified_unchanged': target_unchanged} if is_read_only else {}),
            'params': dict(state.get('params') or {}),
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
                'baseline_artifact': state['context'].get('baseline_artifact'),
                'before_artifact': state['current_round'].get('before_artifact'),
                'after_artifact': state['current_round'].get('after_artifact'),
                'crop_artifacts': list(state['current_round'].get('crop_artifacts') or ()),
                'payload_path': state['current_round'].get('payload_path'),
                **({'execute_artifact': state['current_round'].get('execute_artifact')} if is_read_only else {}),
            },
            'dry_output': state['current_round'].get('dry_output', ''),
            **({'execute_output': state['current_round'].get('execute_output', '')} if is_read_only else {}),
            'awaiting_write_approval': (
                not is_read_only
                and state['status'] == 'BLOCKED'
                and state['observations'].get('dry_run', {}).get('state') == 'SUCCEEDED'
                and state['observations'].get('apply', {}).get('state') == 'PENDING'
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

    def _reset_for_next_revision(feedback: str, *, keep_observe: bool = True) -> None:
        prev_before = state['current_round'].get('before_artifact') if keep_observe else None
        prev_obs = deepcopy(state['current_round'].get('observed_vars')) if keep_observe else None
        state['revision'] += 1
        state['context']['prior_feedback'] = feedback
        if not keep_observe:
            state['context'].pop('observed_vars', None)
        next_round: dict = {}
        if prev_before:
            next_round['before_artifact'] = prev_before
        if prev_obs:
            next_round['observed_vars'] = prev_obs
        state['current_round'] = next_round
        new_obs = _fresh_observations(compiled, allow_write=allow_write)
        if keep_observe and state['observations']['observe']['state'] == 'SUCCEEDED':
            new_obs['observe'] = deepcopy(state['observations']['observe'])
        state['observations'] = new_obs
        _save_state(rd, state)

    if state['status'] in ('ACCEPTED', 'ESCALATED_TO_FREE_AGENT', 'BUDGET_EXHAUSTED', 'FAILED'):
        return _finish(
            state['status'],
            summary=state.get('final_summary', ''),
            escalate_reason=state.get('escalate_reason'),
            blocked_reason=state.get('blocked_reason'),
        )

    while True:
        decision = reduce_workflow(wf_plan, state['observations'])
        dstatus = decision['status']

        if dstatus == 'NEEDS_RECONCILIATION':
            unk = [
                f'{k}: {v}' for k, v in (decision.get('blocked') or {}).items()
                if state['observations'].get(k, {}).get('state') == 'UNKNOWN'
            ]
            return _finish(
                'NEEDS_RECONCILIATION',
                blocked_reason='; '.join(unk) or 'unknown node requires reconciliation',
            )
        if dstatus == 'COMPLETED':
            return _finish('ACCEPTED', summary=state.get('final_summary', 'Accepted'))
        if dstatus == 'BLOCKED' or not decision.get('next_node'):
            reasons = [f'{k}: {v}' for k, v in (decision.get('blocked') or {}).items()]
            return _finish('BLOCKED', blocked_reason='; '.join(reasons) or 'blocked by reducer')

        node_id = decision['next_node']
        rev = state['revision']

        # 1. observe (deterministic host; preserves immutable baseline_artifact on rev 1!)
        if node_id == 'observe':
            if _runtime_drifted():
                state['observations']['observe'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_RUNTIME_DRIFTED_MID_RUN',
                }
                _save_state(rd, state)
                continue
            t0 = time.monotonic()
            obs_spec = steps_spec['observe']
            if state['baseline_snapshot'] is None:
                if is_read_only:
                    state['baseline_snapshot'] = {
                        'path': None,
                        'sha256': _sha256_file(target_path),
                        'size_bytes': target_path.stat().st_size,
                        'captured_at': _now_iso(),
                    }
                else:
                    snaps_dir = rd / 'snapshots'
                    snaps_dir.mkdir(parents=True, exist_ok=True)
                    raw_bytes = target_path.read_bytes()
                    base_snap_path = snaps_dir / f'baseline{target_path.suffix}'
                    _atomic_write_bytes(base_snap_path, raw_bytes)
                    state['baseline_snapshot'] = {
                        'path': str(base_snap_path),
                        'sha256': _sha256_bytes(raw_bytes),
                        'captured_at': _now_iso(),
                    }

            obs_out_path = (rd / obs_spec['out_filename']) if obs_spec.get('out_filename') else None
            obs_mapping = {'target_file': str(target_path), 'work_dir': str(work_dir)}
            if obs_out_path is not None:
                obs_mapping['out_file'] = str(obs_out_path)
            obs_args = _expand_argv(
                obs_spec['argv'],
                mapping=obs_mapping,
                params=clean_params,
            )
            for opt in obs_spec['optional_args']:
                if opt['when_param'] in clean_params:
                    obs_args.extend(
                        _expand_argv(
                            opt['argv'],
                            mapping=obs_mapping,
                            params=clean_params,
                        )
                    )
            obs_cwd = work_dir if is_read_only else target_path.parent
            obs_res = _run_cli(prefix, obs_args, cwd=obs_cwd, timeout_s=eff_timeout, env=runner_env)
            if is_read_only and not _target_intact():
                state['metrics']['deterministic_steps_run'] += 1
                _record_timing('observe', int((time.monotonic() - t0) * 1000))
                return _finish('FAILED', blocked_reason='PROCEDURE_READ_ONLY_TARGET_MUTATED: observe modified or deleted target')
            if obs_res['returncode'] != 0:
                state['metrics']['deterministic_steps_run'] += 1
                _record_timing('observe', int((time.monotonic() - t0) * 1000))
                state['observations']['observe'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': (obs_res['stderr'] or obs_res['stdout'] or f"observe exited {obs_res['returncode']}")[:300],
                }
                _save_state(rd, state)
                continue

            obs_primary_text = obs_res['stdout']
            if obs_out_path is not None and obs_out_path.is_file():
                try:
                    file_text = obs_out_path.read_text(encoding='utf-8', errors='replace')
                    if file_text.strip():
                        obs_primary_text = file_text
                except OSError:
                    pass

            observed_vars: dict[str, str] = {}
            if obs_spec.get('extract_json'):
                try:
                    observed_vars = _extract_json_vars(
                        obs_primary_text,
                        obs_spec['extract_json'],
                        cwd=obs_cwd,
                        confine_roots=(rd, ws_resolved),
                    )
                except ValueError as exc:
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('observe', int((time.monotonic() - t0) * 1000))
                    state['observations']['observe'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': str(exc)[:300],
                    }
                    _save_state(rd, state)
                    continue
                state['context']['observed_vars'] = dict(observed_vars)
                state['current_round']['observed_vars'] = dict(observed_vars)

            obs_text_parts = [obs_primary_text]
            followup_failed = False
            for fcmd in obs_spec.get('followup_commands') or ():
                f_args = _expand_argv(
                    fcmd['argv'],
                    mapping={'target_file': str(target_path), 'work_dir': str(work_dir)},
                    params=clean_params,
                    observed=observed_vars,
                )
                f_res = _run_cli(prefix, f_args, cwd=obs_cwd, timeout_s=eff_timeout, env=runner_env)
                if is_read_only and not _target_intact():
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('observe', int((time.monotonic() - t0) * 1000))
                    return _finish('FAILED', blocked_reason='PROCEDURE_READ_ONLY_TARGET_MUTATED: observe followup modified or deleted target')
                if f_res['returncode'] != 0:
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('observe', int((time.monotonic() - t0) * 1000))
                    state['observations']['observe'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': (
                            f"observe followup {fcmd['name']} failed: "
                            + (f_res['stderr'] or f_res['stdout'] or f"rc={f_res['returncode']}")
                        )[:300],
                    }
                    _save_state(rd, state)
                    followup_failed = True
                    break
                obs_text_parts.append(f"\n--- {fcmd['name']} ---\n{f_res['stdout']}")
            if followup_failed:
                continue

            cap_spec = obs_spec.get('capture_artifact')
            if cap_spec is not None:
                is_first_baseline = state['context'].get('baseline_artifact') is None
                fname = cap_spec['filename'] if is_first_baseline else cap_spec['rev_filename'].replace('{rev}', str(rev))
                art_path = rd / fname
                cap_args = _expand_argv(
                    cap_spec['argv'],
                    mapping={'target_file': str(target_path), 'artifact_path': str(art_path), 'work_dir': str(work_dir)},
                    params=clean_params,
                    observed=observed_vars,
                )
                cap_res = _run_cli(prefix, cap_args, cwd=obs_cwd, timeout_s=eff_timeout, env=runner_env)
                if is_read_only and not _target_intact():
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('observe', int((time.monotonic() - t0) * 1000))
                    return _finish('FAILED', blocked_reason='PROCEDURE_READ_ONLY_TARGET_MUTATED: capture_artifact modified or deleted target')
                art_ok = cap_res['returncode'] == 0 and art_path.is_file()
                if art_ok and cap_spec['magic_hex']:
                    art_ok = art_path.read_bytes().startswith(bytes.fromhex(cap_spec['magic_hex']))
                if art_ok:
                    if is_first_baseline:
                        state['context']['baseline_artifact'] = str(art_path)
                    state['current_round']['before_artifact'] = str(art_path)
                elif not cap_spec['optional']:
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('observe', int((time.monotonic() - t0) * 1000))
                    state['observations']['observe'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': (cap_res['stderr'] or cap_res['stdout'] or 'baseline artifact capture failed')[:300],
                    }
                    _save_state(rd, state)
                    continue

            state['metrics']['deterministic_steps_run'] += 1
            _record_timing('observe', int((time.monotonic() - t0) * 1000))
            state['context']['observe_output'] = _bound_text('\n'.join(obs_text_parts), MAX_CONTEXT_TEXT_CHARS)
            state['observations']['observe'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 2. plan (model creative/structured planning step)
        if node_id == 'plan':
            if state['model_calls_used'] >= state['max_model_calls']:
                return _finish('BUDGET_EXHAUSTED', blocked_reason='max_model_calls exhausted before plan')
            t0 = time.monotonic()
            plan_req = {
                'mode': mode,
                'procedure_id': pid,
                'revision': rev,
                'max_revisions': state['max_revisions'],
                'target_file': state['target_file'],
                'params': dict(clean_params),
                'prompt': state['prompt'],
                'observe_output': state['context']['observe_output'],
                'baseline_artifact': state['context'].get('baseline_artifact'),
                'before_artifact': state['current_round'].get('before_artifact'),
                'prior_feedback': state['context'].get('prior_feedback'),
                'prior_findings': list(state['context'].get('prior_findings') or ()),
                'plan_spec': deepcopy(steps_spec['plan']),
            }
            try:
                raw_prop = plan_fn(plan_req)
                prop = _validate_proposal(raw_prop, plan_spec=steps_spec['plan'], mode=mode)
            except ValueError as exc:
                state['model_calls_used'] += 1
                state['metrics']['model_calls_plan'] += 1
                _record_timing('plan', int((time.monotonic() - t0) * 1000))
                state['observations']['plan'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)}
                _save_state(rd, state)
                continue
            state['model_calls_used'] += 1
            state['metrics']['model_calls_plan'] += 1
            _record_timing('plan', int((time.monotonic() - t0) * 1000))

            if prop['action'] == 'escalate':
                state['history'].append({'revision': rev, 'stage': 'plan', 'action': 'escalate', 'reason': prop['reason']})
                return _finish('ESCALATED_TO_FREE_AGENT', escalate_reason=prop['reason'])

            if prop['action'] == 'finish':
                state['history'].append({'revision': rev, 'stage': 'plan', 'action': 'finish', 'detail': prop['summary']})
                return _finish('ACCEPTED', summary=prop['summary'])

            payload_path = rd / f'rev_{rev}_payload.json'
            payload_bytes = (json.dumps(prop['payload'], indent=2, ensure_ascii=False) + '\n').encode('utf-8')
            _atomic_write_bytes(payload_path, payload_bytes)
            state['current_round'].update({
                'revision': rev,
                'payload_path': str(payload_path),
                'payload_sha256': _sha256_bytes(payload_bytes),
                'crops': prop['crops'],
                'allow': prop['allow'],
                'rationale': prop['rationale'],
            })
            state['observations']['plan'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 3 (read_only_investigation). execute (host read-only query/recipe + SHA-256 original immutability check)
        if node_id == 'execute':
            if _runtime_drifted():
                state['observations']['execute'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_RUNTIME_DRIFTED_MID_RUN',
                }
                _save_state(rd, state)
                continue
            t0 = time.monotonic()
            rnd = state['current_round']
            exe_spec = steps_spec['execute']
            exe_out_path = (
                rd / exe_spec['out_filename'].replace('{rev}', str(rev))
                if exe_spec.get('out_filename') else None
            )
            exe_mapping = {
                'target_file': str(target_path),
                'payload_file': rnd['payload_path'],
                'work_dir': str(work_dir),
            }
            if exe_out_path is not None:
                exe_mapping['out_file'] = str(exe_out_path)
            try:
                pflags = _payload_flags_for_round(rnd)
                exe_args = _expand_argv(
                    exe_spec['argv'],
                    mapping=exe_mapping,
                    params=clean_params,
                    observed=_current_observed_vars(),
                    payload_flags=pflags,
                )
            except (OSError, ValueError) as exc:
                state['observations']['execute'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)[:300]}
                _save_state(rd, state)
                continue

            if not _target_intact():
                return _finish('FAILED', blocked_reason='PROCEDURE_READ_ONLY_TARGET_MUTATED: target drifted or deleted before execute')

            try:
                exe_res = _run_cli(prefix, exe_args, cwd=work_dir, timeout_s=eff_timeout, env=runner_env)
            except (OSError, subprocess.SubprocessError) as exc:
                state['metrics']['deterministic_steps_run'] += 1
                _record_timing('execute', int((time.monotonic() - t0) * 1000))
                state['observations']['execute'] = {'state': 'FAILED', 'ready': False, 'reason': f'execute failed: {exc}'[:300]}
                _save_state(rd, state)
                continue

            state['metrics']['deterministic_steps_run'] += 1
            state['metrics']['revisions_used'] += 1
            _record_timing('execute', int((time.monotonic() - t0) * 1000))
            if not _target_intact():
                return _finish('FAILED', blocked_reason='PROCEDURE_READ_ONLY_TARGET_MUTATED: execute modified or deleted target')

            out_text = ''
            if exe_out_path is not None and exe_out_path.is_file():
                try:
                    out_text = exe_out_path.read_text(encoding='utf-8', errors='replace').strip()
                except OSError:
                    out_text = ''
                rnd['execute_artifact'] = str(exe_out_path)
            combined = out_text or (exe_res['stdout'] + ('\n' + exe_res['stderr'] if exe_res['stderr'] else '')).strip()
            rnd['execute_rc'] = exe_res['returncode']
            rnd['execute_output'] = _bound_text(combined, MAX_CONTEXT_TEXT_CHARS)

            if exe_res['returncode'] != 0:
                err_msg = (exe_res['stderr'] or combined or f"execute exited {exe_res['returncode']}")[:800]
                state['metrics']['dry_run_refusals'] += 1
                state['history'].append({
                    'revision': rev,
                    'stage': 'execute',
                    'action': 'error',
                    'returncode': exe_res['returncode'],
                    'detail': err_msg[:500],
                })
                if rev < state['max_revisions'] and state['model_calls_used'] < state['max_model_calls']:
                    _reset_for_next_revision(f"read-only execute failed (rc={exe_res['returncode']}): {err_msg}", keep_observe=True)
                    continue
                return _finish('BUDGET_EXHAUSTED', blocked_reason=f"execute failed on revision {rev}: {err_msg[:300]}")

            if exe_spec.get('extract_json'):
                try:
                    exe_vars = _extract_json_vars(
                        combined, exe_spec['extract_json'], cwd=work_dir, confine_roots=(rd, ws_resolved),
                    )
                    merged = _current_observed_vars()
                    merged.update(exe_vars)
                    rnd['observed_vars'] = merged
                except ValueError as exc:
                    state['observations']['execute'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)[:300]}
                    _save_state(rd, state)
                    continue

            state['observations']['execute'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 3. dry_run (deterministic non-mutating validation + confinement check)
        if node_id == 'dry_run':
            if _runtime_drifted():
                state['observations']['dry_run'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_RUNTIME_DRIFTED_MID_RUN',
                }
                _save_state(rd, state)
                continue
            t0 = time.monotonic()
            rnd = state['current_round']
            dry_spec = steps_spec['dry_run']
            try:
                pflags = _payload_flags_for_round(rnd)
                dry_args = _expand_argv(
                    dry_spec['argv'],
                    mapping={'target_file': str(target_path), 'payload_file': rnd['payload_path'], 'work_dir': str(work_dir)},
                    params=clean_params,
                    observed=_current_observed_vars(),
                    payload_flags=pflags,
                )
            except (OSError, ValueError) as exc:
                state['observations']['dry_run'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)[:300]}
                _save_state(rd, state)
                continue
            if rnd.get('allow') and dry_spec.get('allow_flag'):
                dry_args.extend([dry_spec['allow_flag'], ','.join(rnd['allow'])])

            pre_dry_bytes = target_path.read_bytes()
            pre_dry_sha = _sha256_bytes(pre_dry_bytes)
            snaps_dir = rd / 'snapshots'
            snaps_dir.mkdir(parents=True, exist_ok=True)
            pre_dry_snap = snaps_dir / f'rev_{rev}_pre_dry{target_path.suffix}'
            _atomic_write_bytes(pre_dry_snap, pre_dry_bytes)
            state['snapshots'].append({
                'revision': rev,
                'stage': 'dry_run',
                'path': str(pre_dry_snap),
                'sha256': pre_dry_sha,
                'captured_at': _now_iso(),
            })
            # Persist UNKNOWN before invoking CLI so a mid-dry-run crash forces explicit reconciliation.
            state['observations']['dry_run'] = {'state': 'UNKNOWN', 'ready': False, 'reason': 'dry_run in progress'}
            _save_state(rd, state)

            try:
                dry_res = _run_cli(prefix, dry_args, cwd=target_path.parent, timeout_s=eff_timeout, env=runner_env)
            except (OSError, subprocess.SubprocessError) as exc:
                state['metrics']['deterministic_steps_run'] += 1
                _record_timing('dry_run', int((time.monotonic() - t0) * 1000))
                state['observations']['dry_run'] = {'state': 'UNKNOWN', 'ready': False, 'reason': f'dry_run interrupted: {exc}'}
                _save_state(rd, state)
                continue

            post_dry_sha = _sha256_file(target_path)
            state['metrics']['deterministic_steps_run'] += 1
            _record_timing('dry_run', int((time.monotonic() - t0) * 1000))
            if dry_spec['require_unchanged_target'] and post_dry_sha != pre_dry_sha:
                state['observations']['dry_run'] = {
                    'state': 'UNKNOWN',
                    'ready': False,
                    'reason': 'dry_run unexpectedly modified target file on disk',
                }
                _save_state(rd, state)
                continue

            combined = (dry_res['stdout'] + ('\n' + dry_res['stderr'] if dry_res['stderr'] else '')).strip()
            rnd['dry_rc'] = dry_res['returncode']
            rnd['dry_output'] = _bound_text(combined, MAX_OUTPUT_CHARS)

            confinement_err = None
            if dry_res['returncode'] == 0 and dry_spec['verify_single_file_diff']:
                confinement_err = _verify_single_file_dry_diff(
                    dry_res['stdout'],
                    target_path,
                    header=validated['target']['single_file_diff_header'],
                    line_pattern=validated['target']['single_file_diff_line_pattern'],
                )

            if dry_res['returncode'] != 0 or confinement_err is not None:
                err_msg = confinement_err or combined or f"dry_run exited {dry_res['returncode']}"
                state['metrics']['dry_run_refusals'] += 1
                state['history'].append({
                    'revision': rev,
                    'stage': 'dry_run',
                    'action': 'refused',
                    'returncode': dry_res['returncode'],
                    'detail': err_msg[:500],
                })
                if rev < state['max_revisions'] and state['model_calls_used'] < state['max_model_calls']:
                    _reset_for_next_revision(f"dry_run refused payload: {err_msg[:800]}", keep_observe=True)
                    continue
                return _finish('BUDGET_EXHAUSTED', blocked_reason=f"dry_run failed on revision {rev}: {err_msg[:300]}")

            rnd['dry_target_sha256'] = pre_dry_sha
            state['observations']['dry_run'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 4. apply (mutating host step; write-ahead UNKNOWN durability + pinned digests)
        if node_id == 'apply':
            if not allow_write:
                state['observations']['apply'] = {'state': 'PENDING', 'ready': False, 'reason': 'workspace-edit-approved required'}
                _save_state(rd, state)
                continue
            if _runtime_drifted():
                state['observations']['apply'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_RUNTIME_DRIFTED_MID_RUN',
                }
                _save_state(rd, state)
                continue
            t0 = time.monotonic()
            rnd = state['current_round']
            payload_file = Path(rnd['payload_path'])
            if not payload_file.is_file() or _sha256_file(payload_file) != rnd.get('payload_sha256'):
                state['observations']['apply'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_PAYLOAD_MODIFIED_AFTER_DRY_RUN',
                }
                _save_state(rd, state)
                continue
            pre_bytes = target_path.read_bytes()
            pre_sha = _sha256_bytes(pre_bytes)
            if rnd.get('dry_target_sha256') and pre_sha != rnd['dry_target_sha256']:
                state['observations']['apply'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_TARGET_DRIFTED_AFTER_DRY_RUN',
                }
                _save_state(rd, state)
                continue

            snaps_dir = rd / 'snapshots'
            snaps_dir.mkdir(parents=True, exist_ok=True)
            snap_path = snaps_dir / f'rev_{rev}_pre{target_path.suffix}'
            _atomic_write_bytes(snap_path, pre_bytes)
            snap_rec = {
                'revision': rev,
                'stage': 'apply',
                'path': str(snap_path),
                'sha256': pre_sha,
                'captured_at': _now_iso(),
            }
            state['snapshots'].append(snap_rec)
            # Persist UNKNOWN before invoking mutating CLI so a crash never triggers blind retry.
            state['observations']['apply'] = {'state': 'UNKNOWN', 'ready': False, 'reason': 'apply in progress'}
            _save_state(rd, state)

            app_spec = steps_spec['apply']
            try:
                pflags = _payload_flags_for_round(rnd)
                app_args = _expand_argv(
                    app_spec['argv'],
                    mapping={'target_file': str(target_path), 'payload_file': str(payload_file), 'work_dir': str(work_dir)},
                    params=clean_params,
                    observed=_current_observed_vars(),
                    payload_flags=pflags,
                )
            except (OSError, ValueError) as exc:
                state['observations']['apply'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)[:300]}
                _save_state(rd, state)
                continue
            if rnd.get('allow') and app_spec.get('allow_flag'):
                app_args.extend([app_spec['allow_flag'], ','.join(rnd['allow'])])

            try:
                app_res = _run_cli(prefix, app_args, cwd=target_path.parent, timeout_s=eff_timeout, env=runner_env)
            except (OSError, subprocess.SubprocessError) as exc:
                state['metrics']['deterministic_steps_run'] += 1
                _record_timing('apply', int((time.monotonic() - t0) * 1000))
                state['observations']['apply'] = {'state': 'UNKNOWN', 'ready': False, 'reason': f'apply interrupted: {exc}'}
                _save_state(rd, state)
                continue

            state['metrics']['deterministic_steps_run'] += 1
            state['metrics']['revisions_used'] += 1
            _record_timing('apply', int((time.monotonic() - t0) * 1000))
            rnd['apply_rc'] = app_res['returncode']
            rnd['apply_output'] = _bound_text(
                (app_res['stdout'] + ('\n' + app_res['stderr'] if app_res['stderr'] else '')).strip(),
                MAX_OUTPUT_CHARS,
            )

            post_sha = _sha256_file(target_path)
            if app_res['returncode'] != 0:
                if post_sha != pre_sha:
                    try:
                        _atomic_write_bytes(target_path, pre_bytes)
                        state['metrics']['rolled_back'] += 1
                    except OSError as exc:
                        state['observations']['apply'] = {
                            'state': 'UNKNOWN',
                            'ready': False,
                            'reason': f'apply failed and rollback failed: {exc}',
                        }
                        _save_state(rd, state)
                        continue
                state['observations']['apply'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': (rnd['apply_output'] or f"apply exited {app_res['returncode']}")[:300],
                }
                _save_state(rd, state)
                continue

            if app_spec.get('extract_json'):
                try:
                    post_obs = _extract_json_vars(
                        app_res['stdout'],
                        app_spec['extract_json'],
                        cwd=target_path.parent,
                        confine_roots=(rd, ws_resolved),
                    )
                    merged_obs = _current_observed_vars()
                    merged_obs.update(post_obs)
                    rnd['observed_vars'] = merged_obs
                    rnd['apply_extracted_vars'] = dict(post_obs)
                    rnd['needs_post_apply_reobserve'] = False
                except ValueError as exc:
                    if post_sha != pre_sha:
                        try:
                            _atomic_write_bytes(target_path, pre_bytes)
                            state['metrics']['rolled_back'] += 1
                            snap_rec['post_sha256'] = pre_sha
                        except OSError as rb_exc:
                            snap_rec['post_sha256'] = post_sha
                            state['observations']['apply'] = {
                                'state': 'UNKNOWN',
                                'ready': False,
                                'reason': f'apply extract_json failed ({exc}) and rollback failed: {rb_exc}'[:300],
                            }
                            _save_state(rd, state)
                            continue
                    else:
                        snap_rec['post_sha256'] = post_sha
                    state['observations']['apply'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)[:300]}
                    _save_state(rd, state)
                    continue

            snap_rec['post_sha256'] = post_sha
            state['observations']['apply'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 5. verify (deterministic post-edit render + optional crops + optional check)
        if node_id == 'verify':
            if _runtime_drifted():
                state['observations']['verify'] = {
                    'state': 'FAILED',
                    'ready': False,
                    'reason': 'PROCEDURE_RUNTIME_DRIFTED_MID_RUN',
                }
                _save_state(rd, state)
                continue
            t0 = time.monotonic()
            rnd = state['current_round']
            ver_spec = steps_spec['verify']
            app_extract = steps_spec['apply'].get('extract_json') or {}
            need_reobs = bool(
                app_extract
                and (
                    rnd.get('needs_post_apply_reobserve')
                    or (
                        (state.get('reconciliation') or {}).get('resolution') == 'accept_disk'
                        and not rnd.get('apply_extracted_vars')
                    )
                )
            )
            if need_reobs:
                obs_spec = steps_spec['observe']
                obs_extract = obs_spec.get('extract_json') or {}
                if not set(app_extract).issubset(set(obs_extract)):
                    state['observations']['verify'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': 'PROCEDURE_POST_APPLY_VARS_UNRECOVERABLE',
                    }
                    _save_state(rd, state)
                    continue
                reobs_args = _expand_argv(
                    obs_spec['argv'],
                    mapping={'target_file': str(target_path), 'work_dir': str(work_dir)},
                    params=clean_params,
                )
                for opt in obs_spec['optional_args']:
                    if opt['when_param'] in clean_params:
                        reobs_args.extend(
                            _expand_argv(
                                opt['argv'],
                                mapping={'target_file': str(target_path), 'work_dir': str(work_dir)},
                                params=clean_params,
                            )
                        )
                reobs_res = _run_cli(prefix, reobs_args, cwd=target_path.parent, timeout_s=eff_timeout, env=runner_env)
                if reobs_res['returncode'] != 0:
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('verify', int((time.monotonic() - t0) * 1000))
                    state['observations']['verify'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': (
                            're-observe after accept_disk failed: '
                            + (reobs_res['stderr'] or reobs_res['stdout'] or f"rc={reobs_res['returncode']}")
                        )[:300],
                    }
                    _save_state(rd, state)
                    continue
                try:
                    reobs_vars = _extract_json_vars(
                        reobs_res['stdout'],
                        obs_extract,
                        cwd=target_path.parent,
                        confine_roots=(rd, ws_resolved),
                    )
                except ValueError as exc:
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('verify', int((time.monotonic() - t0) * 1000))
                    state['observations']['verify'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': f're-observe extract_json failed after accept_disk: {exc}'[:300],
                    }
                    _save_state(rd, state)
                    continue
                merged_obs = _current_observed_vars()
                merged_obs.update(reobs_vars)
                rnd['observed_vars'] = merged_obs
                rnd['apply_extracted_vars'] = {k: reobs_vars[k] for k in app_extract}
                rnd['needs_post_apply_reobserve'] = False
                _save_state(rd, state)
            cur_obs = _current_observed_vars()
            after_artifact = None
            crop_artifacts: list[str] = []

            render_spec = ver_spec.get('render')
            if render_spec is not None:
                after_path = rd / render_spec['filename'].replace('{rev}', str(rev))
                r_args = _expand_argv(
                    render_spec['argv'],
                    mapping={'target_file': str(target_path), 'artifact_path': str(after_path), 'work_dir': str(work_dir)},
                    params=clean_params,
                    observed=cur_obs,
                )
                r_res = _run_cli(prefix, r_args, cwd=target_path.parent, timeout_s=eff_timeout, env=runner_env)
                r_ok = r_res['returncode'] == 0 and after_path.is_file()
                if r_ok and render_spec['magic_hex']:
                    r_ok = after_path.read_bytes().startswith(bytes.fromhex(render_spec['magic_hex']))
                if not r_ok:
                    state['metrics']['deterministic_steps_run'] += 1
                    _record_timing('verify', int((time.monotonic() - t0) * 1000))
                    state['observations']['verify'] = {
                        'state': 'FAILED',
                        'ready': False,
                        'reason': (r_res['stderr'] or r_res['stdout'] or 'verify render failed')[:300],
                    }
                    _save_state(rd, state)
                    continue
                after_artifact = str(after_path)

            crop_spec = ver_spec.get('crop')
            if crop_spec is not None and rnd.get('crops'):
                for idx, rect in enumerate(rnd['crops']):
                    c_path = rd / crop_spec['filename'].replace('{rev}', str(rev)).replace('{crop_index}', str(idx))
                    c_args = _expand_argv(
                        crop_spec['argv'],
                        mapping={
                            'target_file': str(target_path),
                            'artifact_path': str(c_path),
                            'crop_rect': ','.join(str(v) for v in rect),
                            'work_dir': str(work_dir),
                        },
                        params=clean_params,
                        observed=cur_obs,
                    )
                    c_res = _run_cli(prefix, c_args, cwd=target_path.parent, timeout_s=eff_timeout, env=runner_env)
                    if c_res['returncode'] == 0 and c_path.is_file():
                        crop_artifacts.append(str(c_path))

            check_rc = None
            check_output = ''
            check_spec = ver_spec.get('check')
            if check_spec is not None:
                chk_args = _expand_argv(
                    check_spec['argv'],
                    mapping={'target_file': str(target_path), 'work_dir': str(work_dir)},
                    params=clean_params,
                    observed=cur_obs,
                )
                chk_res = _run_cli(prefix, chk_args, cwd=target_path.parent, timeout_s=eff_timeout, env=runner_env)
                check_rc = chk_res['returncode']
                check_output = _bound_text(
                    (chk_res['stdout'] + ('\n' + chk_res['stderr'] if chk_res['stderr'] else '')).strip(),
                    MAX_OUTPUT_CHARS,
                )

            state['metrics']['deterministic_steps_run'] += 1
            _record_timing('verify', int((time.monotonic() - t0) * 1000))
            rnd['after_artifact'] = after_artifact
            rnd['crop_artifacts'] = crop_artifacts
            rnd['check_rc'] = check_rc
            rnd['check_output'] = check_output
            state['observations']['verify'] = {'state': 'SUCCEEDED', 'ready': False}
            _save_state(rd, state)
            continue

        # 6 (or 4 in read_only_investigation). review (model critique & intervention gate)
        if node_id == 'review':
            if state['model_calls_used'] >= state['max_model_calls']:
                return _finish('BUDGET_EXHAUSTED', blocked_reason='max_model_calls exhausted before review')
            t0 = time.monotonic()
            rnd = state['current_round']
            ver_step = steps_spec.get('verify') or {}
            check_spec = ver_step.get('check')
            req_zero = bool(check_spec['require_zero_for_accept']) if check_spec else False
            rev_req = {
                'mode': mode,
                'procedure_id': pid,
                'revision': rev,
                'max_revisions': state['max_revisions'],
                'target_file': state['target_file'],
                'params': dict(clean_params),
                'prompt': state['prompt'],
                'observe_output': state['context'].get('observe_output', ''),
                'baseline_artifact': state['context'].get('baseline_artifact'),
                'before_artifact': rnd.get('before_artifact'),
                'after_artifact': rnd.get('after_artifact'),
                'crop_artifacts': list(rnd.get('crop_artifacts') or ()),
                'dry_output': rnd.get('dry_output', ''),
                'apply_output': rnd.get('apply_output', ''),
                'execute_output': rnd.get('execute_output', ''),
                'execute_artifact': rnd.get('execute_artifact'),
                'prior_findings': list(state['context'].get('prior_findings') or ()),
                'check_rc': rnd.get('check_rc'),
                'check_output': rnd.get('check_output', ''),
                'review_spec': deepcopy(steps_spec['review']),
                'multimodal': bool(
                    (steps_spec['observe'].get('capture_artifact') or {}).get('multimodal')
                    or (ver_step.get('render') or {}).get('multimodal')
                ),
            }
            try:
                raw_verdict = review_fn(rev_req)
                verdict = _validate_review_verdict(
                    raw_verdict, check_rc=rnd.get('check_rc'), require_zero_check=req_zero,
                )
            except ValueError as exc:
                state['model_calls_used'] += 1
                state['metrics']['model_calls_review'] += 1
                _record_timing('review', int((time.monotonic() - t0) * 1000))
                state['observations']['review'] = {'state': 'FAILED', 'ready': False, 'reason': str(exc)}
                _save_state(rd, state)
                continue
            state['model_calls_used'] += 1
            state['metrics']['model_calls_review'] += 1
            _record_timing('review', int((time.monotonic() - t0) * 1000))

            state['history'].append({
                'revision': rev,
                'stage': 'review',
                'action': verdict['action'],
                'check_rc': rnd.get('check_rc'),
                'after_artifact': rnd.get('after_artifact'),
                'detail': verdict.get('summary') or verdict.get('feedback') or verdict.get('reason') or '',
            })

            if verdict['action'] == 'accept':
                state['observations']['review'] = {'state': 'SUCCEEDED', 'ready': False}
                state['final_summary'] = verdict['summary']
                _save_state(rd, state)
                continue

            if verdict['action'] == 'escalate':
                if not is_read_only and not verdict['keep_edits'] and state['baseline_snapshot']:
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

            if not is_read_only and verdict['rollback_before_refine'] and state['snapshots']:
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
            if is_read_only and rnd.get('execute_output'):
                findings = list(state['context'].get('prior_findings') or ())
                findings.append(f"[Round {rev}] {_bound_text(rnd['execute_output'], 4000)}")
                state['context']['prior_findings'] = findings[-3:]
            if rev < state['max_revisions'] and state['model_calls_used'] < state['max_model_calls']:
                _reset_for_next_revision(verdict['feedback'], keep_observe=is_read_only)
                continue
            return _finish(
                'BUDGET_EXHAUSTED',
                blocked_reason=f"review requested refine after reaching max_revisions={state['max_revisions']}: {verdict['feedback'][:300]}",
            )

        raise ValueError(f'PROCEDURE_UNEXPECTED_NODE: {node_id}')


# ---------------------------------------------------------------------------
# Live multimodal/text model bridge & managed-skill preflight (100% agnostic)
# ---------------------------------------------------------------------------


def _procedure_system_prompt(procedure_id: str, *, mode: str = DEFAULT_MODE) -> str:
    if mode == 'read_only_investigation':
        return (
            f'You are the planning/review reasoning step inside tare read-only investigative procedure {procedure_id}. '
            'The host executes all deterministic read-only CLI commands (observe, execute) and enforces target immutability; '
            'you never run shell commands or modify target files here. '
            'Return ONLY a single valid JSON object matching the requested schema (no prose outside JSON).'
        )
    return (
        f'You are the planning/review reasoning step inside tare host-controlled procedure {procedure_id}. '
        'The host executes all deterministic CLI commands (observe, dry_run, apply, verify); '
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


def procedure_requires_multimodal(spec: dict) -> bool:
    """Return True when a procedure spec inspects image artifacts (requiring multimodal CLI endpoints)."""
    if not isinstance(spec, dict):
        return True
    if spec.get('mode', DEFAULT_MODE) != 'read_only_investigation':
        return True
    steps = spec.get('steps') or {}
    if not isinstance(steps, dict):
        return True
    obs = steps.get('observe') or {}
    rev = steps.get('review') or {}
    if isinstance(obs, dict) and (obs.get('capture_artifact') is not None or obs.get('artifact_filename')):
        return True
    if isinstance(rev, dict) and rev.get('multimodal'):
        return True
    return False


def _endpoint_supported(endpoint, *, require_multimodal: bool) -> bool:
    if endpoint in _MULTIMODAL_CLI_ENDPOINTS:
        return True
    if not require_multimodal and isinstance(endpoint, str) and endpoint.startswith(('http://', 'https://')):
        return True
    return False


def _meets_procedure_class_floor(dep: dict, floor_rank: int) -> tuple[bool, str]:
    if floor_rank < 0:
        return True, ''
    from . import challenger
    from . import model_signals

    info = model_signals.klass(dep)
    tier = (info or {}).get('class')
    tier_rank = model_signals.ORDER.index(tier) if tier in model_signals.ORDER else -1
    if tier_rank >= floor_rank:
        return True, tier or ''
    # Match tare auto's first floor: unclassed local routes are admitted at 'cheap' (rank 0),
    # while still failing closed for 'middling' and 'frontier'.
    if floor_rank == 0 and tier is None and challenger.local(dep):
        return True, 'local'
    return False, tier or 'unknown'


def resolve_procedure_deployment(
    *,
    route: str | None = None,
    min_model_class: str | None = None,
    role: str = 'implementer',
    require_multimodal: bool = True,
) -> tuple[str, dict]:
    """Resolve an admitted deployment via tare's existing routing policy and min_model_class floor.

    Multimodal edit/visual procedures require a multimodal CLI endpoint (`cli://codex`, `cli://claude`,
    or `cli://agy`). Text-only `read_only_investigation` procedures (`require_multimodal=False`) also
    accept HTTP(S) deployments such as local model gateways.
    """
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
        if not _endpoint_supported(endpoint, require_multimodal=require_multimodal):
            need = (
                'a multimodal CLI route (cli://codex, cli://claude, or cli://agy)'
                if require_multimodal
                else 'a CLI (cli://codex, cli://claude, cli://agy) or HTTP(S) route'
            )
            raise ValueError(
                f'PROCEDURE_ROUTE_UNSUPPORTED_ENDPOINT: {route} uses {endpoint!r}; requires {need}'
            )
        ok_floor, tier_label = _meets_procedure_class_floor(dep, floor_rank)
        if not ok_floor:
            raise ValueError(
                f'PROCEDURE_ROUTE_BELOW_MIN_MODEL_CLASS: {route} has tier={tier_label} '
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
        if not _endpoint_supported(endpoint, require_multimodal=require_multimodal):
            failures.append(f'{name}: endpoint={endpoint}')
            continue
        ok_floor, tier_label = _meets_procedure_class_floor(dep, floor_rank)
        if not ok_floor:
            failures.append(f'{name}: tier={tier_label} < {min_model_class}')
            continue
        try:
            admit(dep, role)
        except ValueError as exc:
            failures.append(f'{name}: {exc}')
            continue
        return name, dep
    empty_msg = 'no eligible multimodal CLI routes configured' if require_multimodal else 'no eligible procedure routes configured'
    detail = '; '.join(failures[:5]) if failures else empty_msg
    raise ValueError(f'PROCEDURE_NO_ELIGIBLE_ROUTE: {detail}')


def _build_plan_prompt(req: dict) -> str:
    pspec = req['plan_spec']
    mode = req.get('mode', DEFAULT_MODE)
    pfield = pspec['payload_field']
    param_line = ', '.join(f'{k}={v}' for k, v in sorted((req.get('params') or {}).items()))
    parts = [
        f"Procedure: {req['procedure_id']} (mode={mode}) | Target: {req['target_file']}"
        + (f' ({param_line})' if param_line else '')
        + f" (revision {req['revision']} of {req['max_revisions']}).",
        f"User request:\n{req['prompt']}",
        f"Host observe output:\n{_bound_text(req.get('observe_output', ''), 12000)}",
    ]
    if req.get('prior_findings'):
        parts.append('Prior investigation round output:\n' + '\n\n'.join(req['prior_findings']))
    if req.get('prior_feedback'):
        parts.append(f"Feedback from previous attempt:\n{_bound_text(req['prior_feedback'], 4000)}")
    if req.get('before_artifact') or req.get('baseline_artifact'):
        parts.append('Attached image(s) show the current observed state before this round.')
    extra_keys = []
    if pspec.get('supports_crops'):
        extra_keys.append('"crops":[[x,y,w,h]]')
    if pspec.get('supports_allow'):
        extra_keys.append('"allow":[]')
    extra_suffix = (',' + ','.join(extra_keys)) if extra_keys else ''
    if pspec.get('payload_format') == 'cli_flags':
        flag_lines = '\n'.join(
            f"  - {flag} (arity={info['arity']}): {info.get('description') or ''}"
            for flag, info in sorted((pspec.get('allowed_flags') or {}).items())
        )
        sample_val = '[{"flag":"--flag","args":["..."]}]'
        guidance_prefix = f"Allowed CLI flags:\n{flag_lines}\n\n"
    else:
        sample_val = '[...]' if pspec.get('payload_type') == 'list' else '{...}'
        guidance_prefix = ''
    if mode == 'read_only_investigation':
        parts.append(
            f"{guidance_prefix}Skill-specific planning guidance:\n{pspec['instructions']}\n\n"
            'Respond with ONLY one JSON object:\n'
            f'Option A (run bounded read-only query/recipe): {{"action":"query","{pfield}":{sample_val},"rationale":"short reason"}}\n'
            'Option B (if the host observe output already completely answers the user request with grounded facts): '
            '{"action":"finish","summary":"grounded final answer citing observed facts and limits"}\n'
            'Option C (if the request falls outside this read-only procedure): '
            '{"action":"escalate","reason":"why free-agent investigation is needed"}'
        )
    else:
        parts.append(
            f"{guidance_prefix}Skill-specific planning guidance:\n{pspec['instructions']}\n\n"
            'Respond with ONLY one JSON object:\n'
            f'Option A (structured edit): {{"action":"edit","{pfield}":{sample_val}{extra_suffix},"rationale":"short reason"}}\n'
            'Option B (if the request falls outside this procedure and requires free editing): '
            '{"action":"escalate","reason":"why free editing is needed"}'
        )
    return '\n\n'.join(parts)


def _build_review_prompt(req: dict) -> str:
    rspec = req['review_spec']
    mode = req.get('mode', DEFAULT_MODE)
    param_line = ', '.join(f'{k}={v}' for k, v in sorted((req.get('params') or {}).items()))
    if mode == 'read_only_investigation':
        parts = [
            f"Review read-only investigation round {req['revision']} of {req['max_revisions']} for {req['procedure_id']} on {req['target_file']}"
            + (f' ({param_line})' if param_line else '') + '.',
            f"Original user request:\n{req['prompt']}",
            f"Host execute output:\n{_bound_text(req.get('execute_output') or '', 16000)}",
        ]
        if req.get('prior_findings'):
            parts.append('Prior investigation round output:\n' + '\n\n'.join(req['prior_findings']))
        parts.append(
            f"Skill-specific review guidance:\n{rspec['instructions']}\n\n"
            'Respond with ONLY one JSON object:\n'
            '- Accept (when the grounded evidence answers the request or honestly documents concrete limits/unknowns): '
            '{"action":"accept","summary":"grounded findings citing observed facts, limits, and unknowns"}\n'
            '- Refine via one more bounded query round: '
            '{"action":"refine","feedback":"exact follow-up query or target needed"}\n'
            '- Escalate to free-agent investigation: '
            '{"action":"escalate","reason":"why free-agent tooling is needed"}'
        )
        return '\n\n'.join(parts)

    parts = [
        f"Review revision {req['revision']} of {req['max_revisions']} for {req['procedure_id']} on {req['target_file']}"
        + (f' ({param_line})' if param_line else '') + '.',
        f"Original user request:\n{req['prompt']}",
        f"Dry-run / apply output:\n{_bound_text(req.get('dry_output') or req.get('apply_output') or '', 4000)}",
    ]
    if req.get('check_rc') is not None:
        parts.append(
            f"Deterministic check exit code: {req.get('check_rc')}\n"
            f"Check output:\n{_bound_text(req.get('check_output') or '', 4000)}"
        )
    if req.get('multimodal'):
        parts.append(
            'Attached images: original baseline first, then the updated after-edit render '
            '(followed by any requested zoomed verification crops).'
        )
    parts.append(
        f"Skill-specific review guidance:\n{rspec['instructions']}\n\n"
        'Respond with ONLY one JSON object:\n'
        '- Accept (only valid when check passed or no check is required and result matches request): '
        '{"action":"accept","summary":"what you verified"}\n'
        '- Refine via another pass: '
        '{"action":"refine","feedback":"exact adjustment needed","rollback_before_refine":false}\n'
        '- Escalate to free editing: '
        '{"action":"escalate","reason":"why direct editing is needed","keep_edits":true}'
    )
    return '\n\n'.join(parts)


def make_model_hooks(
    deployment: dict,
    *,
    procedure_id: str,
    role: str = 'implementer',
    timeout_s: int = 240,
    see_fn: Callable | None = None,
) -> tuple[Callable[[dict], dict], Callable[[dict], dict]]:
    """Build live plan_fn and review_fn callbacks backed by turn_engine.see() or tool-free HTTP generate_text()."""
    if see_fn is None:
        endpoint = (deployment.get('native_profile') or {}).get('endpoint')
        if isinstance(endpoint, str) and endpoint.startswith(('http://', 'https://')):
            def _http_text_see(dep, prompt, imgs, *, timeout=timeout_s, system='', role=role):
                if imgs:
                    raise ValueError(
                        'PROCEDURE_ROUTE_UNSUPPORTED_MULTIMODAL: HTTP text route cannot inspect image artifacts'
                    )
                from .execution_scope import admit
                from .native_generation import generate_text, vault_secret
                from .provider_spend import record_receipt

                admit(dep, role)
                model_id = (dep.get('native_profile') or {}).get('model')
                if not model_id:
                    raise ValueError('PROCEDURE_MODEL_MISSING: deployment is missing native_profile.model')
                ok, answer, receipt = generate_text(
                    dep,
                    model_id,
                    prompt,
                    timeout,
                    system=system,
                    credential_resolver=vault_secret,
                )
                record_receipt(dep, receipt)
                if not ok:
                    failure = (receipt or {}).get('failure_class') if isinstance(receipt, dict) else None
                    raise RuntimeError(f'HTTP text generation failed: {failure or "UNKNOWN"}')
                return answer

            see_fn = _http_text_see
        else:
            from . import turn_engine
            see_fn = turn_engine.see

    def _collect_existing(*candidates) -> list[Path]:
        out: list[Path] = []
        seen: set[str] = set()
        for p in candidates:
            if p and isinstance(p, str) and p not in seen and Path(p).is_file():
                seen.add(p)
                out.append(Path(p))
        return out

    def plan_fn(req: dict) -> dict:
        sys_p = _procedure_system_prompt(procedure_id, mode=req.get('mode', DEFAULT_MODE))
        imgs = _collect_existing(req.get('before_artifact') or req.get('baseline_artifact'))
        try:
            raw = see_fn(deployment, _build_plan_prompt(req), imgs, timeout=timeout_s, system=sys_p, role=role)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            raise ValueError(f'PROCEDURE_MODEL_CALL_FAILED: {exc}') from exc
        return _extract_json_object(raw)

    def review_fn(req: dict) -> dict:
        sys_p = _procedure_system_prompt(procedure_id, mode=req.get('mode', DEFAULT_MODE))
        imgs = (
            _collect_existing(req.get('baseline_artifact'), req.get('after_artifact'), *(req.get('crop_artifacts') or ()))
            if req.get('multimodal') else []
        )
        try:
            raw = see_fn(deployment, _build_review_prompt(req), imgs, timeout=timeout_s, system=sys_p, role=role)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            raise ValueError(f'PROCEDURE_MODEL_CALL_FAILED: {exc}') from exc
        return _extract_json_object(raw)

    return plan_fn, review_fn


def resolve_managed_skill_for_procedure(
    skill_id: str,
    procedure_id: str,
    *,
    verify_contract: bool = False,
    storage_root=None,
    runtime_bin: str | None = None,
    runner_cmd=None,
) -> dict:
    """Resolve a managed skill's origin and local procedure spec with fail-closed drift + contract checks."""
    from . import managed_skills as managed
    from . import skill_bundles as bundles

    spec = load_procedure_spec(skill_id, procedure_id, storage_root=storage_root)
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
            runtime_bin=runtime_bin,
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
    entry_rel = spec['runner'].get('entrypoint')
    live_entry = _resolve_confined_entrypoint(origin_path, entry_rel) if entry_rel else None
    try:
        snap_manifest = bundles.load_snapshot(
            origin['bundle_id'], origin['snapshot_id'], storage_root=storage_root, verify=True,
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f'PROCEDURE_SKILL_SNAPSHOT_INVALID: {exc}') from exc
    if entry_rel and live_entry is not None:
        entry_digest = next(
            (fentry.get('sha256') for fentry in (snap_manifest.get('files') or ()) if fentry.get('path') == entry_rel),
            None,
        )
        if entry_digest is not None and _sha256_file(live_entry) != entry_digest:
            raise ValueError(
                f'PROCEDURE_SKILL_ORIGIN_DRIFT: live {entry_rel} for {skill_id!r} does not match adopted snapshot '
                f'{origin["snapshot_id"][:8]}; run `tare skills update {skill_id} --from-origin --verify-procedure` first'
            )
    ver = proc_info.get('contract_verification') or {}
    recorded_tree_sha = ver.get('runtime_tree_sha256')
    live_tree_sha = runtime_tree_fingerprint(spec, origin_path)
    if not recorded_tree_sha or live_tree_sha != recorded_tree_sha:
        raise ValueError(
            f'PROCEDURE_SKILL_ORIGIN_DRIFT: live executable sources for {skill_id!r} '
            f'do not match verified probe receipt; run `tare skills procedure {skill_id} --verify` first'
        )
    if ver.get('spec_sha256') != spec_sha256(spec):
        raise ValueError(
            f'PROCEDURE_SPEC_DRIFT: local procedure spec {procedure_id!r} changed since verification; '
            f'run `tare skills procedure {skill_id} --verify` first'
        )
    return {
        'skill_id': skill_id,
        'skill_root': origin_path,
        'origin_git_head': origin.get('origin_git_head'),
        'snapshot_id': origin.get('snapshot_id'),
        'contract_status': cstatus,
        'min_model_class': view.get('min_model_class'),
        'spec': spec,
    }


def render_procedure_receipt(receipt: dict) -> str:
    """Render a procedure receipt as concise plain ASCII text."""
    param_line = ', '.join(f'{k}={v}' for k, v in sorted((receipt.get('params') or {}).items()))
    lines = [
        f"Procedure: {receipt['procedure_id']}  Status: {receipt['status']}",
        f"Target: {receipt['target_file']}" + (f' ({param_line})' if param_line else ''),
    ]
    if receipt.get('route_name') or receipt.get('model_name'):
        lines.append(f"Route: {receipt.get('route_name') or '?'}  Model: {receipt.get('model_name') or '?'}")
    lines.append(
        f"Usage: revisions={receipt['revisions_used']}/{receipt['max_revisions']}, "
        f"model_calls={receipt['model_calls_used']}/{receipt['max_model_calls']} "
        f"(plan={receipt['model_calls_plan']}, review={receipt['model_calls_review']}), "
        f"deterministic_steps={receipt['deterministic_steps_run']}, wall={receipt['wall_ms']} ms"
    )
    if receipt.get('mode') == 'read_only_investigation':
        lines.append(f"Mode: read_only_investigation (target_verified_unchanged={receipt.get('target_verified_unchanged')})")
    if receipt.get('check_rc') is not None:
        lines.append(f"Check: rc={receipt['check_rc']}")
    if receipt.get('final_summary'):
        lines.append(f"Summary: {receipt['final_summary']}")
    if receipt.get('escalate_reason'):
        lines.append(f"Escalated to free agent: {receipt['escalate_reason']}")
    if receipt.get('blocked_reason'):
        lines.append(f"Blocked: {receipt['blocked_reason']}")
    if receipt.get('awaiting_write_approval'):
        if receipt.get('dry_output'):
            lines.append('\nDry-run preview:\n' + _bound_text(receipt['dry_output'], 2000))
        lines.append('\nRe-run with --resume --approve-write to apply these verified changes.')
    if receipt['status'] == 'NEEDS_RECONCILIATION':
        lines.append(
            '\nRun `tare workflow reconcile-procedure --run-dir <DIR> --resolution rollback --approve-write` '
            'or `--resolution accept_disk` before resuming.'
        )
    arts = receipt.get('artifacts') or {}
    for k in ('baseline_artifact', 'after_artifact', 'execute_artifact', 'state_path'):
        if arts.get(k):
            lines.append(f'Artifact {k}: {arts[k]}')
    return '\n'.join(lines)
