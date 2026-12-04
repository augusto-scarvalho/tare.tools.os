"""Pure, versioned multi-operator Workflow IR v2 validation and compilation.

No execution, persistence, subprocess, network, or Backlog Graph I/O lives here.
`tare.tools/workflow-ir/1` (`relay/workflow_ir.py`) remains untouched; this module
validates standalone `tare.tools/workflow-ir/2` plans and adapts them to
`workflow_reducer.reduce_workflow()` for scheduling decisions.

Errors have stable `WORKFLOW_V2_*` prefixes.
"""
from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
import ntpath
from pathlib import PurePosixPath
import re
from typing import Any

from .workflow_ir import OPERATOR_REF as V1_OPERATOR_REF, compile_workflow as compile_workflow_v1

SCHEMA = 'tare.tools/workflow-ir/2'

OP_WORK = 'work.execute/v1'
OP_SKILL = 'skill.procedure/v1'
OP_COMMAND = 'command.run/v1'
OP_MEDIA = 'media.generate/v1'
OP_HUMAN = 'human.gate/v1'

OPERATORS = frozenset({OP_WORK, OP_SKILL, OP_COMMAND, OP_MEDIA, OP_HUMAN})
EXCLUSIVE_RESOURCE_PREFIXES = ('workspace_write', 'gpu:')
SHARED_RESOURCES = frozenset({'cpu', 'wait'})

MAX_NODES = 128
MAX_PARAMS = 32
MAX_OUTPUTS = 16
MAX_ARGV = 64
MAX_ENV_VARS = 32
MAX_CHOICES = 16
MAX_REVIEW_ARTIFACTS = 16
MAX_OVERRIDES = 64
MAX_INPUT_ARTIFACTS = 16
MAX_PLAN_BYTES = 256 * 1024
MAX_PROMPT_CHARS = 8192
MAX_TIMEOUT_S = 3600.0
DEFAULT_COMMAND_TIMEOUT_S = 120.0
DEFAULT_MEDIA_TIMEOUT_S = 600.0

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_PARAM_NAME_RE = re.compile(r'^[a-z][a-z0-9_]{0,31}$')
_ARTIFACT_NAME_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
_ENV_NAME_RE = re.compile(r'^[A-Z_][A-Z0-9_]{0,63}$')
_RESOURCE_RE = re.compile(r'^(?:cpu|workspace_write|wait|gpu:[a-z0-9][a-z0-9._-]{0,31})$')
_PROCEDURE_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,47}/v[1-9][0-9]*$')
_OVERRIDE_KEY_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}\.inputs\.[A-Za-z0-9_.-]{1,64}$')
_PLACEHOLDER_RE = re.compile(r'\{([^{}]+)\}')
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')

_FORBIDDEN_ENV = frozenset({
    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'DYLD_INSERT_LIBRARIES', 'DYLD_LIBRARY_PATH',
    'PYTHONSTARTUP', 'PYTHONPATH', 'NODE_OPTIONS', 'BASH_ENV', 'ENV', 'IFS',
})
_PARAM_TYPES = frozenset({'string', 'int', 'float', 'bool'})
_COMMAND_RUNTIMES = frozenset({'executable', 'python', 'node'})
_MEDIA_BACKENDS = frozenset({'comfyui'})
_MEDIA_MODES = frozenset({'preset', 'workflow'})

_PLAN_REQUIRED = frozenset({'schema', 'id', 'revision', 'nodes'})
_PLAN_OPTIONAL = frozenset({'title', 'description', 'params'})
_NODE_REQUIRED = frozenset({'id', 'operator_ref', 'depends_on', 'spec'})
_NODE_OPTIONAL = frozenset({'title', 'outputs', 'resource_class'})


def is_exclusive_resource(resource_class: str) -> bool:
    return resource_class == 'workspace_write' or resource_class.startswith('gpu:')


def _nonempty_str(value: Any, *, max_len: int = 1024) -> bool:
    return (isinstance(value, str) and bool(value.strip())
            and len(value) <= max_len and '\x00' not in value)


def validate_relative_path(value: Any, *, code: str = 'WORKFLOW_V2_PATH_INVALID',
                           allow_dot: bool = False) -> str:
    """Validate a clean relative path without traversal, drive letters, or NUL."""
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise ValueError(code)
    cleaned = value.strip().replace('\\', '/')
    if cleaned == '.':
        if allow_dot:
            return '.'
        raise ValueError(code)
    if (cleaned.startswith('/') or cleaned.startswith('~')
            or _WIN_DRIVE_RE.match(cleaned) or ntpath.isabs(value)):
        raise ValueError(code)
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in ('', '.', '..') for part in parts):
        raise ValueError(code)
    return '/'.join(parts)


def _extract_placeholders(text: str) -> list[str]:
    if not isinstance(text, str):
        return []
    # Reject unmatched braces so malformed templates never silently pass through.
    stripped = _PLACEHOLDER_RE.sub('', text)
    if '{' in stripped or '}' in stripped:
        raise ValueError('WORKFLOW_V2_PLACEHOLDER_INVALID: unmatched brace')
    return _PLACEHOLDER_RE.findall(text)


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _walk_strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _walk_strings(item)


def _validate_param_value_type(value: Any, ptype: str, name: str) -> Any:
    if ptype == 'string':
        if not isinstance(value, str) or '\x00' in value or len(value) > MAX_PROMPT_CHARS:
            raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects string')
        return value
    if ptype == 'int':
        if type(value) is not int:
            raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects int')
        return value
    if ptype == 'float':
        if type(value) not in (int, float) or value != value or abs(value) == float('inf'):
            raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects finite float')
        return float(value)
    if ptype == 'bool':
        if type(value) is not bool:
            raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects bool')
        return value
    raise ValueError(f'WORKFLOW_V2_PARAM_TYPE_INVALID: {name}')


def coerce_cli_param(raw: str, ptype: str, name: str) -> Any:
    """Coerce a CLI `--param key=value` string into the declared parameter type."""
    if not isinstance(raw, str) or '\x00' in raw:
        raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name}')
    if ptype == 'string':
        return _validate_param_value_type(raw, 'string', name)
    if ptype == 'int':
        try:
            return int(raw, 10)
        except ValueError as exc:
            raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects int') from exc
    if ptype == 'float':
        try:
            parsed = float(raw)
        except ValueError as exc:
            raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects float') from exc
        return _validate_param_value_type(parsed, 'float', name)
    if ptype == 'bool':
        low = raw.strip().lower()
        if low in ('true', '1', 'yes'):
            return True
        if low in ('false', '0', 'no'):
            return False
        raise ValueError(f'WORKFLOW_V2_PARAM_VALUE_INVALID: {name} expects bool (true/false)')
    raise ValueError(f'WORKFLOW_V2_PARAM_TYPE_INVALID: {name}')


def resolve_params(compiled_plan: dict[str, Any], supplied: Mapping[str, Any] | None = None,
                   *, from_cli: bool = False) -> dict[str, Any]:
    """Validate and materialize runtime parameter values against a compiled plan."""
    declared = compiled_plan.get('params') or {}
    supplied = dict(supplied or {})
    unknown = sorted(set(supplied) - set(declared))
    if unknown:
        raise ValueError('WORKFLOW_V2_PARAM_UNKNOWN: ' + ', '.join(unknown))
    resolved: dict[str, Any] = {}
    for name, meta in declared.items():
        ptype = meta['type']
        if name in supplied:
            val = supplied[name]
            resolved[name] = (coerce_cli_param(val, ptype, name)
                              if (from_cli and isinstance(val, str))
                              else _validate_param_value_type(val, ptype, name))
        elif 'default' in meta:
            resolved[name] = deepcopy(meta['default'])
        elif meta.get('required', True):
            raise ValueError('WORKFLOW_V2_PARAM_REQUIRED: ' + name)
    return resolved


def _validate_params_decl(params: Any) -> dict[str, dict[str, Any]]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError('WORKFLOW_V2_PARAMS_INVALID')
    if len(params) > MAX_PARAMS:
        raise ValueError('WORKFLOW_V2_TOO_LARGE: params')
    out: dict[str, dict[str, Any]] = {}
    for name, meta in params.items():
        if not isinstance(name, str) or not _PARAM_NAME_RE.match(name):
            raise ValueError('WORKFLOW_V2_PARAM_NAME_INVALID: ' + str(name))
        if not isinstance(meta, dict):
            raise ValueError('WORKFLOW_V2_PARAM_DECL_INVALID: ' + name)
        extra = set(meta) - {'type', 'required', 'default', 'description'}
        if extra or 'type' not in meta:
            raise ValueError('WORKFLOW_V2_PARAM_DECL_INVALID: ' + name)
        ptype = meta['type']
        if ptype not in _PARAM_TYPES:
            raise ValueError('WORKFLOW_V2_PARAM_TYPE_INVALID: ' + name)
        required = meta.get('required', 'default' not in meta)
        if type(required) is not bool:
            raise ValueError('WORKFLOW_V2_PARAM_DECL_INVALID: ' + name)
        entry: dict[str, Any] = {'type': ptype, 'required': required}
        if 'default' in meta:
            entry['default'] = _validate_param_value_type(meta['default'], ptype, name)
        if 'description' in meta:
            if not _nonempty_str(meta['description'], max_len=512):
                raise ValueError('WORKFLOW_V2_PARAM_DECL_INVALID: ' + name)
            entry['description'] = meta['description'].strip()
        out[name] = entry
    return out


def _validate_outputs_decl(outputs: Any, node_id: str) -> dict[str, dict[str, str]]:
    if outputs is None:
        return {}
    if not isinstance(outputs, dict):
        raise ValueError('WORKFLOW_V2_OUTPUTS_INVALID: ' + node_id)
    if len(outputs) > MAX_OUTPUTS:
        raise ValueError('WORKFLOW_V2_TOO_LARGE: outputs ' + node_id)
    cleaned: dict[str, dict[str, str]] = {}
    for name, entry in outputs.items():
        if not isinstance(name, str) or not _ARTIFACT_NAME_RE.match(name):
            raise ValueError(f'WORKFLOW_V2_OUTPUT_NAME_INVALID: {node_id}.{name}')
        if not isinstance(entry, dict) or set(entry) != {'path', 'scope'}:
            raise ValueError(f'WORKFLOW_V2_OUTPUT_INVALID: {node_id}.{name}')
        scope = entry['scope']
        if scope not in ('run', 'workspace'):
            raise ValueError(f'WORKFLOW_V2_OUTPUT_SCOPE_INVALID: {node_id}.{name}')
        raw_path = entry['path']
        # Allow {param:...} inside output path segments while rejecting traversal/abs.
        if not _nonempty_str(raw_path, max_len=256):
            raise ValueError(f'WORKFLOW_V2_OUTPUT_PATH_INVALID: {node_id}.{name}')
        _extract_placeholders(raw_path)
        sanitized = _PLACEHOLDER_RE.sub('placeholder', raw_path)
        validate_relative_path(sanitized, code=f'WORKFLOW_V2_OUTPUT_PATH_INVALID: {node_id}.{name}')
        cleaned[name] = {'path': raw_path.strip().replace('\\', '/'), 'scope': scope}
    return cleaned


def _validate_timeout(value: Any, *, default: float, node_id: str) -> float:
    if value is None:
        return default
    if type(value) not in (int, float) or value != value or value < 1 or value > MAX_TIMEOUT_S:
        raise ValueError('WORKFLOW_V2_TIMEOUT_INVALID: ' + node_id)
    return float(value)


def _validate_command_spec(spec: dict[str, Any], outputs: dict[str, dict[str, str]],
                           node_id: str) -> tuple[dict[str, Any], str]:
    allowed = {'argv', 'runtime', 'venv', 'cwd', 'mutating', 'sandbox', 'timeout_seconds', 'env'}
    if not set(spec) <= allowed or 'argv' not in spec:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    argv = spec['argv']
    if (not isinstance(argv, list) or not argv or len(argv) > MAX_ARGV
            or any(not isinstance(a, str) or '\x00' in a or len(a) > MAX_PROMPT_CHARS for a in argv)
            or not argv[0].strip()):
        raise ValueError('WORKFLOW_V2_COMMAND_ARGV_INVALID: ' + node_id)
    runtime = spec.get('runtime', 'executable')
    if runtime not in _COMMAND_RUNTIMES:
        raise ValueError('WORKFLOW_V2_COMMAND_RUNTIME_INVALID: ' + node_id)
    venv = spec.get('venv')
    if venv is not None:
        if runtime != 'python':
            raise ValueError('WORKFLOW_V2_COMMAND_VENV_REQUIRES_PYTHON: ' + node_id)
        venv = validate_relative_path(venv, code='WORKFLOW_V2_COMMAND_VENV_INVALID: ' + node_id)
    cwd = spec.get('cwd', '{workspace}')
    if not _nonempty_str(cwd, max_len=256):
        raise ValueError('WORKFLOW_V2_COMMAND_CWD_INVALID: ' + node_id)
    if cwd not in ('{workspace}', '{run_dir}', '{node_dir}'):
        cwd = validate_relative_path(cwd, code='WORKFLOW_V2_COMMAND_CWD_INVALID: ' + node_id, allow_dot=True)
    mutating = spec.get('mutating', False)
    sandbox = spec.get('sandbox', False)
    if type(mutating) is not bool or type(sandbox) is not bool:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    if any(out['scope'] == 'workspace' for out in outputs.values()) and not mutating:
        raise ValueError('WORKFLOW_V2_UNDECLARED_WORKSPACE_WRITE: ' + node_id)
    timeout_s = _validate_timeout(spec.get('timeout_seconds'), default=DEFAULT_COMMAND_TIMEOUT_S, node_id=node_id)
    env = spec.get('env', {})
    if not isinstance(env, dict) or len(env) > MAX_ENV_VARS:
        raise ValueError('WORKFLOW_V2_COMMAND_ENV_INVALID: ' + node_id)
    clean_env: dict[str, str] = {}
    for k, v in env.items():
        if (not isinstance(k, str) or not _ENV_NAME_RE.match(k) or k in _FORBIDDEN_ENV
                or not isinstance(v, str) or '\x00' in v or len(v) > 2048):
            raise ValueError(f'WORKFLOW_V2_COMMAND_ENV_INVALID: {node_id}.{k}')
        clean_env[k] = v
    normalized = {
        'runtime': runtime,
        'argv': list(argv),
        'cwd': cwd,
        'mutating': mutating,
        'sandbox': sandbox,
        'timeout_seconds': timeout_s,
        'env': clean_env,
        **({'venv': venv} if venv is not None else {}),
    }
    default_resource = 'workspace_write' if mutating else 'cpu'
    return normalized, default_resource


def _validate_human_spec(spec: dict[str, Any], outputs: dict[str, dict[str, str]],
                         node_id: str) -> tuple[dict[str, Any], str]:
    if outputs:
        raise ValueError('WORKFLOW_V2_HUMAN_OUTPUTS_FORBIDDEN: ' + node_id)
    allowed = {'prompt', 'review_artifacts', 'choices'}
    if not set(spec) <= allowed or 'prompt' not in spec:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    prompt = spec['prompt']
    if not _nonempty_str(prompt, max_len=MAX_PROMPT_CHARS):
        raise ValueError('WORKFLOW_V2_HUMAN_PROMPT_INVALID: ' + node_id)
    review_artifacts = spec.get('review_artifacts', [])
    if (not isinstance(review_artifacts, list) or len(review_artifacts) > MAX_REVIEW_ARTIFACTS
            or any(not _nonempty_str(r, max_len=256) for r in review_artifacts)):
        raise ValueError('WORKFLOW_V2_HUMAN_REVIEW_INVALID: ' + node_id)
    for ref in review_artifacts:
        ph = _extract_placeholders(ref)
        if len(ph) != 1 or ref != '{' + ph[0] + '}' or not ph[0].startswith('artifact:'):
            raise ValueError('WORKFLOW_V2_HUMAN_REVIEW_INVALID: ' + node_id)
    choices = spec.get('choices')
    clean_choices: dict[str, str] | None = None
    if choices is not None:
        if not isinstance(choices, dict) or not choices or len(choices) > MAX_CHOICES:
            raise ValueError('WORKFLOW_V2_HUMAN_CHOICES_INVALID: ' + node_id)
        clean_choices = {}
        for cid, ref in choices.items():
            if not isinstance(cid, str) or not _SLUG_RE.match(cid):
                raise ValueError(f'WORKFLOW_V2_HUMAN_CHOICE_INVALID: {node_id}.{cid}')
            if not _nonempty_str(ref, max_len=256):
                raise ValueError(f'WORKFLOW_V2_HUMAN_CHOICE_INVALID: {node_id}.{cid}')
            ph = _extract_placeholders(ref)
            if len(ph) != 1 or ref != '{' + ph[0] + '}' or not ph[0].startswith('artifact:'):
                raise ValueError(f'WORKFLOW_V2_HUMAN_CHOICE_INVALID: {node_id}.{cid}')
            clean_choices[cid] = ref
    normalized: dict[str, Any] = {
        'prompt': prompt.strip(),
        'review_artifacts': list(review_artifacts),
    }
    if clean_choices is not None:
        normalized['choices'] = clean_choices
    return normalized, 'wait'


def _validate_work_spec(spec: dict[str, Any], outputs: dict[str, dict[str, str]],
                        node_id: str) -> tuple[dict[str, Any], str]:
    allowed = {'work_id', 'graph_path', 'native_deployment', 'wait_before_implement', 'unlimited', 'limits'}
    if not set(spec) <= allowed or 'work_id' not in spec:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    work_id = spec['work_id']
    if not _nonempty_str(work_id, max_len=128):
        raise ValueError('WORKFLOW_V2_WORK_ID_INVALID: ' + node_id)
    normalized: dict[str, Any] = {'work_id': work_id.strip()}
    if 'graph_path' in spec and spec['graph_path'] is not None:
        normalized['graph_path'] = validate_relative_path(
            spec['graph_path'], code='WORKFLOW_V2_WORK_GRAPH_INVALID: ' + node_id)
    if 'native_deployment' in spec and spec['native_deployment'] is not None:
        if not _nonempty_str(spec['native_deployment'], max_len=128):
            raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
        normalized['native_deployment'] = spec['native_deployment'].strip()
    if 'wait_before_implement' in spec and spec['wait_before_implement'] is not None:
        if not _nonempty_str(spec['wait_before_implement'], max_len=512):
            raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
        normalized['wait_before_implement'] = spec['wait_before_implement'].strip()
    unlimited = spec.get('unlimited', False)
    if type(unlimited) is not bool:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    normalized['unlimited'] = unlimited
    if 'limits' in spec and spec['limits'] is not None:
        if not isinstance(spec['limits'], dict):
            raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
        normalized['limits'] = deepcopy(spec['limits'])
    return normalized, 'workspace_write'


def _validate_skill_spec(spec: dict[str, Any], outputs: dict[str, dict[str, str]],
                         node_id: str) -> tuple[dict[str, Any], str]:
    allowed = {'procedure_id', 'skill', 'spec_file', 'skill_root', 'target', 'prompt',
               'params', 'route', 'max_revisions', 'mutating', 'verify_contract'}
    if not set(spec) <= allowed:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    for req in ('procedure_id', 'target', 'prompt'):
        if req not in spec:
            raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    pid = spec['procedure_id']
    if not isinstance(pid, str) or not _PROCEDURE_ID_RE.match(pid):
        raise ValueError('WORKFLOW_V2_SKILL_PROCEDURE_ID_INVALID: ' + node_id)
    has_skill = 'skill' in spec and spec['skill'] is not None
    has_spec_file = 'spec_file' in spec and spec['spec_file'] is not None
    if has_skill == has_spec_file:
        raise ValueError('WORKFLOW_V2_SKILL_SOURCE_INVALID: ' + node_id)
    if has_spec_file and not spec.get('skill_root'):
        raise ValueError('WORKFLOW_V2_SKILL_ROOT_REQUIRED: ' + node_id)
    if has_skill and spec.get('skill_root') is not None:
        raise ValueError('WORKFLOW_V2_SKILL_SOURCE_CONFLICT: ' + node_id)
    target = spec['target']
    if not _nonempty_str(target, max_len=256):
        raise ValueError('WORKFLOW_V2_SKILL_TARGET_INVALID: ' + node_id)
    _extract_placeholders(target)
    validate_relative_path(_PLACEHOLDER_RE.sub('placeholder', target),
                           code='WORKFLOW_V2_SKILL_TARGET_INVALID: ' + node_id)
    prompt = spec['prompt']
    if not _nonempty_str(prompt, max_len=MAX_PROMPT_CHARS):
        raise ValueError('WORKFLOW_V2_SKILL_PROMPT_INVALID: ' + node_id)
    mutating = spec.get('mutating', False)
    verify_contract = spec.get('verify_contract', False)
    if type(mutating) is not bool or type(verify_contract) is not bool:
        raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
    if any(out['scope'] == 'workspace' for out in outputs.values()) and not mutating:
        raise ValueError('WORKFLOW_V2_UNDECLARED_WORKSPACE_WRITE: ' + node_id)
    proc_params = spec.get('params', {})
    if (not isinstance(proc_params, dict) or len(proc_params) > MAX_PARAMS
            or any(not isinstance(k, str) or not _PARAM_NAME_RE.match(k)
                   or not isinstance(v, str) or '\x00' in v
                   for k, v in proc_params.items())):
        raise ValueError('WORKFLOW_V2_SKILL_PARAMS_INVALID: ' + node_id)
    normalized: dict[str, Any] = {
        'procedure_id': pid,
        'target': target.strip().replace('\\', '/'),
        'prompt': prompt.strip(),
        'params': dict(proc_params),
        'mutating': mutating,
        'verify_contract': verify_contract,
    }
    if has_skill:
        if not _nonempty_str(spec['skill'], max_len=128):
            raise ValueError('WORKFLOW_V2_SKILL_SOURCE_INVALID: ' + node_id)
        normalized['skill'] = spec['skill'].strip()
    else:
        normalized['spec_file'] = validate_relative_path(
            spec['spec_file'], code='WORKFLOW_V2_SKILL_SPEC_INVALID: ' + node_id)
        normalized['skill_root'] = validate_relative_path(
            spec['skill_root'], code='WORKFLOW_V2_SKILL_ROOT_INVALID: ' + node_id, allow_dot=True)
    if spec.get('route') is not None:
        if not _nonempty_str(spec['route'], max_len=128):
            raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + node_id)
        normalized['route'] = spec['route'].strip()
    if spec.get('max_revisions') is not None:
        mr = spec['max_revisions']
        if type(mr) is not int or not (1 <= mr <= 5):
            raise ValueError('WORKFLOW_V2_SKILL_REVISIONS_INVALID: ' + node_id)
        normalized['max_revisions'] = mr
    default_resource = 'workspace_write' if mutating else 'cpu'
    return normalized, default_resource


def _validate_media_spec(spec: dict[str, Any], outputs: dict[str, dict[str, str]],
                         node_id: str) -> tuple[dict[str, Any], str]:
    if any(out['scope'] == 'workspace' for out in outputs.values()):
        raise ValueError('WORKFLOW_V2_MEDIA_WORKSPACE_OUTPUT_FORBIDDEN: ' + node_id)
    for out_name in outputs:
        if re.fullmatch(r'image_[0-9]+', out_name):
            raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_NAME_RESERVED: {node_id}.{out_name}')
    backend = spec.get('backend')
    mode = spec.get('mode')
    if backend not in _MEDIA_BACKENDS or mode not in _MEDIA_MODES:
        raise ValueError('WORKFLOW_V2_MEDIA_BACKEND_OR_MODE_INVALID: ' + node_id)
    gateway = spec.get('gateway', 'default')
    if not isinstance(gateway, str) or not _SLUG_RE.match(gateway) or len(gateway) > 32:
        raise ValueError('WORKFLOW_V2_MEDIA_GATEWAY_INVALID: ' + node_id)
    timeout_s = _validate_timeout(spec.get('timeout_seconds'), default=DEFAULT_MEDIA_TIMEOUT_S, node_id=node_id)
    expected_outputs = spec.get('expected_outputs', 1)
    if type(expected_outputs) is not int or not (1 <= expected_outputs <= MAX_OUTPUTS):
        raise ValueError('WORKFLOW_V2_MEDIA_OUTPUTS_INVALID: ' + node_id)
    if len(outputs) > expected_outputs:
        raise ValueError('WORKFLOW_V2_MEDIA_OUTPUTS_MISMATCH: ' + node_id)
    normalized: dict[str, Any] = {
        'backend': backend,
        'mode': mode,
        'gateway': gateway,
        'timeout_seconds': timeout_s,
        'expected_outputs': expected_outputs,
    }
    if mode == 'preset':
        allowed = {'backend', 'mode', 'gateway', 'timeout_seconds', 'expected_outputs',
                   'model', 'prompt', 'negative_prompt', 'width', 'height', 'steps', 'seed'}
        if not set(spec) <= allowed or 'model' not in spec or 'prompt' not in spec:
            raise ValueError('WORKFLOW_V2_MEDIA_PRESET_INVALID: ' + node_id)
        if not _nonempty_str(spec['model'], max_len=128) or not _nonempty_str(spec['prompt'], max_len=MAX_PROMPT_CHARS):
            raise ValueError('WORKFLOW_V2_MEDIA_PRESET_INVALID: ' + node_id)
        normalized['model'] = spec['model'].strip()
        normalized['prompt'] = spec['prompt']
        if 'negative_prompt' in spec:
            if not isinstance(spec['negative_prompt'], str) or '\x00' in spec['negative_prompt']:
                raise ValueError('WORKFLOW_V2_MEDIA_PRESET_INVALID: ' + node_id)
            normalized['negative_prompt'] = spec['negative_prompt']
        for int_key in ('width', 'height', 'steps', 'seed'):
            if int_key in spec and spec[int_key] is not None:
                val = spec[int_key]
                if isinstance(val, str):
                    ph = _extract_placeholders(val)
                    if len(ph) != 1 or val != '{' + ph[0] + '}' or not ph[0].startswith('param:'):
                        raise ValueError(f'WORKFLOW_V2_MEDIA_PRESET_INVALID: {node_id}.{int_key}')
                    normalized[int_key] = val
                elif type(val) is int and val >= 0:
                    normalized[int_key] = val
                else:
                    raise ValueError(f'WORKFLOW_V2_MEDIA_PRESET_INVALID: {node_id}.{int_key}')
    else:
        allowed = {'backend', 'mode', 'gateway', 'timeout_seconds', 'expected_outputs',
                   'workflow_file', 'overrides', 'input_artifacts'}
        if not set(spec) <= allowed or 'workflow_file' not in spec:
            raise ValueError('WORKFLOW_V2_MEDIA_WORKFLOW_INVALID: ' + node_id)
        normalized['workflow_file'] = validate_relative_path(
            spec['workflow_file'], code='WORKFLOW_V2_MEDIA_WORKFLOW_FILE_INVALID: ' + node_id)
        input_artifacts = spec.get('input_artifacts', {})
        if not isinstance(input_artifacts, dict) or len(input_artifacts) > MAX_INPUT_ARTIFACTS:
            raise ValueError('WORKFLOW_V2_MEDIA_INPUTS_INVALID: ' + node_id)
        clean_inputs: dict[str, str] = {}
        for k, v in input_artifacts.items():
            if not isinstance(k, str) or not _ARTIFACT_NAME_RE.match(k) or not _nonempty_str(v, max_len=256):
                raise ValueError(f'WORKFLOW_V2_MEDIA_INPUT_INVALID: {node_id}.{k}')
            ph = _extract_placeholders(v)
            if ph:
                if len(ph) != 1 or v != '{' + ph[0] + '}' or not ph[0].startswith('artifact:'):
                    raise ValueError(f'WORKFLOW_V2_MEDIA_INPUT_INVALID: {node_id}.{k}')
                clean_inputs[k] = v
            else:
                clean_inputs[k] = validate_relative_path(v, code=f'WORKFLOW_V2_MEDIA_INPUT_INVALID: {node_id}.{k}')
        normalized['input_artifacts'] = clean_inputs
        overrides = spec.get('overrides', {})
        if not isinstance(overrides, dict) or len(overrides) > MAX_OVERRIDES:
            raise ValueError('WORKFLOW_V2_MEDIA_OVERRIDES_INVALID: ' + node_id)
        clean_overrides: dict[str, Any] = {}
        for k, v in overrides.items():
            if not isinstance(k, str) or not _OVERRIDE_KEY_RE.match(k):
                raise ValueError(f'WORKFLOW_V2_MEDIA_OVERRIDE_KEY_INVALID: {node_id}.{k}')
            if type(v) not in (str, int, float, bool):
                raise ValueError(f'WORKFLOW_V2_MEDIA_OVERRIDE_VALUE_INVALID: {node_id}.{k}')
            if isinstance(v, str) and '\x00' in v:
                raise ValueError(f'WORKFLOW_V2_MEDIA_OVERRIDE_VALUE_INVALID: {node_id}.{k}')
            clean_overrides[k] = v
        normalized['overrides'] = clean_overrides
    return normalized, 'gpu:' + gateway


def produced_artifacts(node: dict[str, Any]) -> set[str]:
    """Return all artifact names a compiled node guarantees/exposes to dependents."""
    names = set((node.get('outputs') or {}).keys())
    op = node['operator_ref']
    spec = node['spec']
    if op == OP_HUMAN and spec.get('choices'):
        names.add('selected')
    elif op == OP_SKILL:
        names.update({'target', 'artifact'})
    elif op == OP_MEDIA:
        for i in range(spec.get('expected_outputs', 1)):
            names.add(f'image_{i}')
    return names


def _ancestors_map(nodes: list[dict[str, Any]]) -> dict[str, set[str]]:
    by_id = {n['id']: n for n in nodes}
    memo: dict[str, set[str]] = {}

    def visit(nid: str) -> set[str]:
        if nid in memo:
            return memo[nid]
        anc: set[str] = set()
        for dep in by_id[nid]['depends_on']:
            anc.add(dep)
            anc.update(visit(dep))
        memo[nid] = anc
        return anc

    for n in nodes:
        visit(n['id'])
    return memo


def _validate_placeholders_for_node(node: dict[str, Any], *, params_decl: dict[str, Any],
                                    ancestors: set[str], producers: dict[str, set[str]]) -> None:
    nid = node['id']
    op = node['operator_ref']
    spec = node['spec']
    uploaded_names = set((spec.get('input_artifacts') or {}).keys()) if op == OP_MEDIA else set()

    for out_name, out_entry in (node.get('outputs') or {}).items():
        for token in _extract_placeholders(out_entry['path']):
            if not token.startswith('param:'):
                raise ValueError(f'WORKFLOW_V2_OUTPUT_PLACEHOLDER_INVALID: {nid}.{out_name} -> {{{token}}}')
            pname = token[len('param:'):]
            if pname not in params_decl:
                raise ValueError(f'WORKFLOW_V2_PARAM_UNDECLARED: {nid} -> {pname}')

    for text in _walk_strings(spec):
        for token in _extract_placeholders(text):
            if token in ('workspace', 'run_dir', 'node_dir'):
                if op != OP_COMMAND:
                    raise ValueError(f'WORKFLOW_V2_PLACEHOLDER_FORBIDDEN: {nid} {{{token}}}')
                continue
            if token.startswith('param:'):
                pname = token[len('param:'):]
                if pname not in params_decl:
                    raise ValueError(f'WORKFLOW_V2_PARAM_UNDECLARED: {nid} -> {pname}')
                continue
            if token.startswith('artifact:'):
                ref = token[len('artifact:'):]
                if '.' not in ref:
                    raise ValueError(f'WORKFLOW_V2_ARTIFACT_REF_INVALID: {nid} -> {ref}')
                src_node, art_name = ref.split('.', 1)
                if src_node not in ancestors:
                    raise ValueError(f'WORKFLOW_V2_ARTIFACT_NOT_ANCESTOR: {nid} -> {src_node}.{art_name}')
                if art_name not in producers.get(src_node, set()):
                    raise ValueError(f'WORKFLOW_V2_ARTIFACT_UNKNOWN: {nid} -> {src_node}.{art_name}')
                continue
            if token.startswith('uploaded:'):
                uname = token[len('uploaded:'):]
                if op != OP_MEDIA or uname not in uploaded_names:
                    raise ValueError(f'WORKFLOW_V2_UPLOADED_UNDECLARED: {nid} -> {uname}')
                continue
            raise ValueError(f'WORKFLOW_V2_PLACEHOLDER_UNKNOWN: {nid} -> {{{token}}}')

    if op == OP_MEDIA and spec.get('mode') == 'preset':
        for int_key in ('width', 'height', 'steps', 'seed'):
            val = spec.get(int_key)
            if isinstance(val, str):
                pname = _extract_placeholders(val)[0][len('param:'):]
                if params_decl[pname]['type'] != 'int':
                    raise ValueError(f'WORKFLOW_V2_MEDIA_PRESET_PARAM_TYPE_INVALID: {nid}.{int_key} -> {pname}')


def compile_workflow_v2(plan: dict[str, Any]) -> dict[str, Any]:
    """Validate and return an independently owned canonical `tare.tools/workflow-ir/2` plan."""
    if not isinstance(plan, dict):
        raise ValueError('WORKFLOW_V2_PLAN_INVALID')
    keys = set(plan)
    if not (_PLAN_REQUIRED <= keys) or (keys - _PLAN_REQUIRED - _PLAN_OPTIONAL):
        raise ValueError('WORKFLOW_V2_PLAN_FIELDS_INVALID')
    if plan['schema'] != SCHEMA:
        raise ValueError('WORKFLOW_V2_SCHEMA_UNSUPPORTED')
    wf_id = plan['id']
    if not isinstance(wf_id, str) or not _SLUG_RE.match(wf_id):
        raise ValueError('WORKFLOW_V2_ID_INVALID')
    rev = plan['revision']
    if type(rev) is not int or rev < 1:
        raise ValueError('WORKFLOW_V2_REVISION_INVALID')
    params_decl = _validate_params_decl(plan.get('params'))

    raw_nodes = plan['nodes']
    if not isinstance(raw_nodes, list):
        raise ValueError('WORKFLOW_V2_NODES_INVALID')
    if len(raw_nodes) > MAX_NODES:
        raise ValueError('WORKFLOW_V2_TOO_LARGE')

    compiled_nodes: list[dict[str, Any]] = []
    v1_skeleton: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw in raw_nodes:
        if not isinstance(raw, dict):
            raise ValueError('WORKFLOW_V2_NODE_INVALID')
        nkeys = set(raw)
        if not (_NODE_REQUIRED <= nkeys) or (nkeys - _NODE_REQUIRED - _NODE_OPTIONAL):
            raise ValueError('WORKFLOW_V2_NODE_FIELDS_INVALID')
        nid = raw['id']
        if not isinstance(nid, str) or not _SLUG_RE.match(nid):
            raise ValueError('WORKFLOW_V2_NODE_ID_INVALID: ' + str(nid))
        if nid in seen_ids:
            raise ValueError('WORKFLOW_V2_DUPLICATE_NODE_ID: ' + nid)
        seen_ids.add(nid)
        op = raw['operator_ref']
        if not isinstance(op, str) or op not in OPERATORS:
            raise ValueError('WORKFLOW_V2_UNSUPPORTED_OPERATOR: ' + nid)
        deps = raw['depends_on']
        if (not isinstance(deps, list) or len(deps) > MAX_NODES
                or any(not isinstance(d, str) or not _SLUG_RE.match(d) for d in deps)):
            raise ValueError('WORKFLOW_V2_DEPENDENCIES_INVALID: ' + nid)
        if len(set(deps)) != len(deps):
            raise ValueError('WORKFLOW_V2_DUPLICATE_DEPENDENCY: ' + nid)
        spec = raw['spec']
        if not isinstance(spec, dict):
            raise ValueError('WORKFLOW_V2_SPEC_INVALID: ' + nid)
        outputs = _validate_outputs_decl(raw.get('outputs'), nid)

        if op == OP_COMMAND:
            norm_spec, default_res = _validate_command_spec(spec, outputs, nid)
        elif op == OP_HUMAN:
            norm_spec, default_res = _validate_human_spec(spec, outputs, nid)
        elif op == OP_WORK:
            norm_spec, default_res = _validate_work_spec(spec, outputs, nid)
        elif op == OP_SKILL:
            norm_spec, default_res = _validate_skill_spec(spec, outputs, nid)
        else:
            norm_spec, default_res = _validate_media_spec(spec, outputs, nid)

        resource_class = raw.get('resource_class', default_res)
        if not isinstance(resource_class, str) or not _RESOURCE_RE.match(resource_class):
            raise ValueError('WORKFLOW_V2_RESOURCE_CLASS_INVALID: ' + nid)
        # Never allow a mutating workspace node to downgrade to a shared class.
        if default_res == 'workspace_write' and resource_class != 'workspace_write':
            raise ValueError('WORKFLOW_V2_RESOURCE_CLASS_UNSAFE: ' + nid)
        if op == OP_MEDIA and not resource_class.startswith('gpu:'):
            raise ValueError('WORKFLOW_V2_RESOURCE_CLASS_UNSAFE: ' + nid)

        node_entry: dict[str, Any] = {
            'id': nid,
            'operator_ref': op,
            'depends_on': list(deps),
            'resource_class': resource_class,
            'spec': norm_spec,
            'outputs': outputs,
        }
        if 'title' in raw and raw['title'] is not None:
            if not _nonempty_str(raw['title'], max_len=256):
                raise ValueError('WORKFLOW_V2_NODE_TITLE_INVALID: ' + nid)
            node_entry['title'] = raw['title'].strip()
        compiled_nodes.append(node_entry)
        v1_skeleton.append({'id': nid, 'operator_ref': V1_OPERATOR_REF, 'depends_on': list(deps)})

    # Reuse workflow-ir/1 DAG validator for missing dependencies & cycle checks.
    try:
        compile_workflow_v1(v1_skeleton, revision=rev)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith('WORKFLOW_DEPENDENCY_ABSENT'):
            raise ValueError(msg.replace('WORKFLOW_', 'WORKFLOW_V2_', 1)) from exc
        if msg.startswith('WORKFLOW_DEPENDENCY_CYCLE'):
            raise ValueError('WORKFLOW_V2_DEPENDENCY_CYCLE') from exc
        raise ValueError('WORKFLOW_V2_DAG_INVALID: ' + msg) from exc

    ancestors = _ancestors_map(compiled_nodes)
    producers = {n['id']: produced_artifacts(n) for n in compiled_nodes}
    for node in compiled_nodes:
        _validate_placeholders_for_node(
            node, params_decl=params_decl, ancestors=ancestors[node['id']], producers=producers
        )

    out: dict[str, Any] = {
        'schema': SCHEMA,
        'id': wf_id,
        'revision': rev,
        'params': params_decl,
        'nodes': compiled_nodes,
    }
    if 'title' in plan and plan['title'] is not None:
        if not _nonempty_str(plan['title'], max_len=256):
            raise ValueError('WORKFLOW_V2_TITLE_INVALID')
        out['title'] = plan['title'].strip()
    if 'description' in plan and plan['description'] is not None:
        if not _nonempty_str(plan['description'], max_len=2048):
            raise ValueError('WORKFLOW_V2_DESCRIPTION_INVALID')
        out['description'] = plan['description'].strip()
    return out


def validate_workflow_v2(plan: dict[str, Any]) -> dict[str, Any]:
    """Validate a frozen v2 plan without mutating it."""
    compile_workflow_v2(plan)
    return plan


def to_reducer_plan(compiled: dict[str, Any]) -> dict[str, Any]:
    """Project a validated v2 plan onto the frozen v1 DAG shape for `reduce_workflow()`."""
    return compile_workflow_v1(
        [{'id': n['id'], 'operator_ref': V1_OPERATOR_REF, 'depends_on': list(n['depends_on'])}
         for n in compiled['nodes']],
        revision=compiled['revision'],
    )


def descendants_of(compiled: dict[str, Any], node_id: str) -> set[str]:
    """Return transitive downstream node IDs depending on `node_id` (excluding `node_id`)."""
    children: dict[str, list[str]] = {n['id']: [] for n in compiled['nodes']}
    if node_id not in children:
        raise ValueError('WORKFLOW_V2_NODE_UNKNOWN: ' + node_id)
    for n in compiled['nodes']:
        for dep in n['depends_on']:
            children[dep].append(n['id'])
    visited: set[str] = set()
    stack = list(children[node_id])
    while stack:
        cur = stack.pop()
        if cur not in visited:
            visited.add(cur)
            stack.extend(children[cur])
    return visited


def referenced_params(node: dict[str, Any]) -> set[str]:
    """Return declared parameter names referenced via `{param:<name>}` in `node['spec']` or `node['outputs']`."""
    used: set[str] = set()
    for section in (node.get('spec') or {}, node.get('outputs') or {}):
        for text in _walk_strings(section):
            for token in _extract_placeholders(text):
                if token.startswith('param:'):
                    used.add(token[6:])
    return used


def render_compiled_v2(compiled: dict[str, Any]) -> str:
    """Render a compiled `tare.tools/workflow-ir/2` plan as plain text (read-only)."""
    checked = compile_workflow_v2(compiled)
    header = f"Workflow v2: {checked['id']} (rev {checked['revision']})"
    if checked.get('title'):
        header += f" — {checked['title']}"
    lines = [header]
    if checked['params']:
        pdesc = ', '.join(
            f"{k}:{v['type']}" + (f"={v['default']!r}" if 'default' in v else ('*' if v['required'] else ''))
            for k, v in checked['params'].items()
        )
        lines.append('Params: ' + pdesc)
    else:
        lines.append('Params: none')
    lines.append(f"Nodes ({len(checked['nodes'])}):")
    for idx, node in enumerate(checked['nodes'], 1):
        deps = ', '.join(node['depends_on']) if node['depends_on'] else 'none'
        outs = ', '.join(sorted(produced_artifacts(node))) or 'none'
        lines.append(
            f"  {idx}. {node['id']} [{node['operator_ref']}] "
            f"resource={node['resource_class']} depends_on=[{deps}] outputs=[{outs}]"
        )
    return '\n'.join(lines)
