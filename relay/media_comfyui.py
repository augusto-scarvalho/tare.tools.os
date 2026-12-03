"""Durable ComfyUI media backend for Workflow IR v2 `media.generate/v1` (SPEC-OS-WORKFLOW-IR-V2-001).

Talks directly to the coordinated tare-node HTTP gateway (`/v1/images/inputs`,
`/v1/images/jobs`, `/v1/images/jobs/{id}`, `/v1/images/jobs/{id}/outputs/{index}`)
so image generation shares the GPU lease cleanly with local text models.

Durability & security invariants:
- Per-epoch custody directory (`node_dir/media-e<epoch>/media_job.json`) prevents
  re-submission collisions while preserving crash recovery across `--resume`.
- Write-ahead `media_job.json` records `SUBMITTING` before POSTing `/v1/images/jobs`
  and `SUBMITTED` + `job_id` immediately upon acknowledgement.
- Uncertain transport errors, 503 `uncertain_submission`, poll timeouts, and
  backend-restart `UNKNOWN` history all fail closed as `UNKNOWN` (never blind retry).
- Input images (`img2img` / ControlNet / IP-Adapter) are confined, magic-byte
  checked, and uploaded via `POST /v1/images/inputs`; downloaded outputs stay
  confined to `node_dir` with verified MIME, magic bytes, and SHA-256 digests.
- Gateway Bearer tokens are read from env/vault at request time and never written
  to state files, receipts, or error strings.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
import uuid

from compute_plane.native_journal import regular, save_json
from graph_backlog.jsonutil import sha256_canonical

from .workflow_ir_v2 import validate_relative_path

MEDIA_JOB_SCHEMA = 'tare.tools/workflow-media-job/1'
MEDIA_JOB_FILE = 'media_job.json'
MAX_WORKFLOW_JSON_BYTES = 512 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024
DEFAULT_POLL_INTERVAL_S = 1.0
HTTP_TIMEOUT_S = 30.0

_EXT_TO_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
}
_MIME_TO_EXT = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/webp': '.webp',
}
_PLACEHOLDER_RE = re.compile(r'\{([^{}]+)\}')
_SAFE_TOKEN_RE = re.compile(r'\A[\x21-\x7e]{1,4096}\Z')


class _DownloadIncompleteError(RuntimeError):
    """Raised when an image download terminates before Content-Length or hits a transport drop."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_origin(value: str) -> str:
    parsed = urllib_parse.urlsplit(value.strip()) if isinstance(value, str) else None
    if (not parsed or parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username or parsed.password or parsed.path not in ('', '/')
            or parsed.query or parsed.fragment):
        raise ValueError('WORKFLOW_V2_MEDIA_GATEWAY_INVALID: origin must be scheme://host[:port]')
    return value.strip().rstrip('/')


def resolve_gateway_origin(gateway_name: str) -> str:
    """Resolve a workflow gateway slug to an explicit validated HTTP origin."""
    if gateway_name == 'default':
        from .native_catalog import local_gateway
        return _validate_origin(local_gateway())

    env_key = 'TARE_MEDIA_GATEWAY_' + re.sub(r'[^A-Z0-9]+', '_', gateway_name.upper()).strip('_')
    env_val = os.environ.get(env_key)
    if env_val:
        return _validate_origin(env_val)

    try:
        from . import environment
        env_doc = environment.read()
        for gw in ((env_doc.get('local_models') or {}).get('gateways') or []):
            origin = gw.get('origin') if isinstance(gw, dict) else None
            if isinstance(origin, str) and origin.strip():
                host = urllib_parse.urlsplit(origin.strip()).hostname
                if host == gateway_name:
                    return _validate_origin(origin)
    except (OSError, ValueError):
        pass

    raise ValueError(
        f'WORKFLOW_V2_MEDIA_GATEWAY_UNKNOWN: {gateway_name!r} '
        f'(set {env_key} or use gateway="default")'
    )


def _gateway_token() -> str | None:
    token = os.environ.get('TARE_GPU_TOKEN')
    if token:
        return token
    try:
        from .native_generation import vault_secret
        return vault_secret('TARE_GPU_TOKEN')
    except Exception:
        return None


def _auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    token = _gateway_token()
    if token is not None and token != '':
        if not isinstance(token, str) or not _SAFE_TOKEN_RE.match(token):
            raise ValueError('WORKFLOW_V2_MEDIA_TOKEN_INVALID: TARE_GPU_TOKEN contains invalid header characters')
        headers['Authorization'] = 'Bearer ' + token
    return headers


def _verify_image_magic(content: bytes, mime_type: str) -> None:
    if mime_type == 'image/png':
        if not content.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('WORKFLOW_V2_MEDIA_IMAGE_MAGIC_INVALID: expected PNG')
    elif mime_type == 'image/jpeg':
        if not content.startswith(b'\xff\xd8\xff'):
            raise ValueError('WORKFLOW_V2_MEDIA_IMAGE_MAGIC_INVALID: expected JPEG')
    elif mime_type == 'image/webp':
        if len(content) < 12 or content[:4] != b'RIFF' or content[8:12] != b'WEBP':
            raise ValueError('WORKFLOW_V2_MEDIA_IMAGE_MAGIC_INVALID: expected WebP')
    else:
        raise ValueError(f'WORKFLOW_V2_MEDIA_MIME_UNSUPPORTED: {mime_type!r}')


def _is_canonical_uuid(value: Any) -> bool:
    if type(value) is not str:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _http_json(url: str, *, method: str = 'GET', body: bytes | None = None,
               headers: dict[str, str] | None = None, timeout: float = HTTP_TIMEOUT_S,
               max_bytes: int = 2 * 1024 * 1024) -> tuple[int, dict[str, Any]]:
    req = urllib_request.Request(url, data=body, headers=_auth_headers(headers), method=method)
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError('WORKFLOW_V2_MEDIA_RESPONSE_TOO_LARGE')
            data = json.loads(raw.decode('utf-8')) if raw else {}
            if not isinstance(data, dict):
                raise ValueError('WORKFLOW_V2_MEDIA_RESPONSE_INVALID')
            return resp.status, data
    except urllib_error.HTTPError as exc:
        with exc:
            raw = exc.read(65536)
        try:
            data = json.loads(raw.decode('utf-8')) if raw else {}
        except (ValueError, UnicodeError):
            data = {'error': {'message': f'HTTP {exc.code}'}}
        if not isinstance(data, dict):
            data = {'error': {'message': f'HTTP {exc.code}'}}
        return exc.code, data


def _http_binary(url: str, *, timeout: float = HTTP_TIMEOUT_S) -> tuple[int, bytes, str]:
    req = urllib_request.Request(url, headers=_auth_headers({'Accept': 'image/*'}), method='GET')
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            declared_raw = resp.headers.get('Content-Length')
            declared_len: int | None = None
            if declared_raw is not None:
                try:
                    declared_len = int(declared_raw.strip())
                except ValueError as exc:
                    raise _DownloadIncompleteError('invalid Content-Length header') from exc
                if declared_len < 0 or declared_len > MAX_IMAGE_BYTES:
                    raise ValueError('WORKFLOW_V2_MEDIA_OUTPUT_TOO_LARGE')
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(min(65536, MAX_IMAGE_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise ValueError('WORKFLOW_V2_MEDIA_OUTPUT_TOO_LARGE')
            raw = b''.join(chunks)
            if declared_len is not None and len(raw) != declared_len:
                raise _DownloadIncompleteError(
                    f'truncated image body: received {len(raw)} of {declared_len} bytes'
                )
            ctype = (resp.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            return resp.status, raw, ctype
    except urllib_error.HTTPError as exc:
        with exc:
            exc.read(4096)
        return exc.code, b'', ''
    except (urllib_error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise _DownloadIncompleteError(f'output download transport failed: {exc}') from exc


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise ValueError('WORKFLOW_V2_OUTPUT_SYMLINK: ' + path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f'.{path.name}.{uuid.uuid4().hex[:8]}.tmp'
    try:
        with tmp.open('wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _resolve_typed_value(raw: Any, *, state: dict[str, Any], uploaded: dict[str, dict[str, Any]]) -> Any:
    """Substitute placeholders while preserving native int/float/bool types for single `{param:...}`."""
    if not isinstance(raw, str):
        return raw
    matches = _PLACEHOLDER_RE.findall(raw)
    if len(matches) == 1 and raw == '{' + matches[0] + '}':
        tok = matches[0]
        if tok.startswith('param:'):
            pname = tok[len('param:'):]
            if pname not in state['params']:
                raise ValueError('WORKFLOW_V2_PARAM_MISSING: ' + pname)
            return state['params'][pname]
        if tok.startswith('uploaded:'):
            uname = tok[len('uploaded:'):]
            if uname not in uploaded:
                raise ValueError('WORKFLOW_V2_UPLOADED_UNDECLARED: ' + uname)
            info = uploaded[uname]
            sub = info.get('subfolder') or ''
            return f"{sub}/{info['name']}" if sub else info['name']

    from . import workflow_engine as eng

    def replace(m: re.Match[str]) -> str:
        tok = m.group(1)
        if tok.startswith('param:'):
            pname = tok[len('param:'):]
            if pname not in state['params']:
                raise ValueError('WORKFLOW_V2_PARAM_MISSING: ' + pname)
            val = state['params'][pname]
            return ('true' if val else 'false') if type(val) is bool else str(val)
        if tok.startswith('artifact:'):
            art = eng._resolve_artifact_ref(state, tok, verify_disk=True)
            return str(art['path'])
        if tok.startswith('uploaded:'):
            uname = tok[len('uploaded:'):]
            if uname not in uploaded:
                raise ValueError('WORKFLOW_V2_UPLOADED_UNDECLARED: ' + uname)
            info = uploaded[uname]
            sub = info.get('subfolder') or ''
            return f"{sub}/{info['name']}" if sub else info['name']
        raise ValueError('WORKFLOW_V2_PLACEHOLDER_UNKNOWN: ' + tok)

    out = _PLACEHOLDER_RE.sub(replace, raw)
    if '\x00' in out:
        raise ValueError('WORKFLOW_V2_SUBSTITUTION_INVALID')
    return out


def _upload_inputs(origin: str, spec: dict[str, Any], *, state: dict[str, Any],
                   workspace: Path) -> dict[str, dict[str, Any]]:
    from . import workflow_engine as eng

    uploaded: dict[str, dict[str, Any]] = {}
    for input_name, ref in (spec.get('input_artifacts') or {}).items():
        if ref.startswith('{artifact:') and ref.endswith('}'):
            art = eng._resolve_artifact_ref(state, ref[1:-1], verify_disk=True)
            src_path = Path(art['path'])
            src_sha = art['sha256']
        else:
            src_path = eng._confined_path(workspace, ref, code='WORKFLOW_V2_MEDIA_INPUT_INVALID')
            if src_path.is_symlink() or not src_path.is_file():
                raise ValueError(f'WORKFLOW_V2_MEDIA_INPUT_MISSING: {input_name} ({ref})')
            src_sha, _ = eng._sha256_file(src_path)

        ext = src_path.suffix.lower()
        mime = _EXT_TO_MIME.get(ext)
        if not mime:
            raise ValueError(f'WORKFLOW_V2_MEDIA_INPUT_EXT_UNSUPPORTED: {input_name} ({ext})')
        raw = src_path.read_bytes()
        if not raw or len(raw) > MAX_IMAGE_BYTES:
            raise ValueError(f'WORKFLOW_V2_MEDIA_INPUT_SIZE_INVALID: {input_name}')
        _verify_image_magic(raw, mime)

        try:
            code, resp = _http_json(
                f'{origin}/v1/images/inputs',
                method='POST',
                body=raw,
                headers={
                    'Content-Type': mime,
                    'Accept': 'application/json',
                    'X-Tare-Filename': src_path.name,
                },
                timeout=HTTP_TIMEOUT_S,
            )
        except (urllib_error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise ValueError(f'WORKFLOW_V2_MEDIA_UPLOAD_UNREACHABLE: {exc}') from exc
        if code != 200:
            err_msg = ((resp.get('error') or {}).get('message')
                       if isinstance(resp.get('error'), dict) else str(resp))
            raise ValueError(f'WORKFLOW_V2_MEDIA_UPLOAD_FAILED ({code}): {err_msg}')
        remote_name = resp.get('name')
        remote_sub = resp.get('subfolder') or ''
        if not isinstance(remote_name, str) or not remote_name.strip() or '/' in remote_name or '\\' in remote_name or '..' in remote_name:
            raise ValueError('WORKFLOW_V2_MEDIA_UPLOAD_RESPONSE_INVALID')
        if not isinstance(remote_sub, str) or '..' in remote_sub:
            raise ValueError('WORKFLOW_V2_MEDIA_UPLOAD_RESPONSE_INVALID')
        uploaded[input_name] = {
            'name': remote_name,
            'subfolder': remote_sub,
            'mime_type': mime,
            'source_sha256': src_sha,
            'size_bytes': len(raw),
        }
    return uploaded


def _build_submission_payload(spec: dict[str, Any], *, state: dict[str, Any], workspace: Path,
                              uploaded: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], str | None]:
    from . import workflow_engine as eng

    if spec['mode'] == 'preset':
        payload: dict[str, Any] = {
            'model': spec['model'],
            'prompt': str(_resolve_typed_value(spec['prompt'], state=state, uploaded=uploaded)),
        }
        if 'negative_prompt' in spec:
            payload['negative_prompt'] = str(_resolve_typed_value(spec['negative_prompt'], state=state, uploaded=uploaded))
        for int_key in ('width', 'height', 'steps', 'seed'):
            if int_key in spec and spec[int_key] is not None:
                val = _resolve_typed_value(spec[int_key], state=state, uploaded=uploaded)
                if type(val) is not int or val < 0:
                    raise ValueError(f'WORKFLOW_V2_MEDIA_PRESET_INVALID: {int_key}')
                payload[int_key] = val
        return payload, None

    wf_path = eng._confined_path(workspace, spec['workflow_file'], code='WORKFLOW_V2_MEDIA_WORKFLOW_FILE_INVALID')
    if wf_path.is_symlink() or not wf_path.is_file():
        raise ValueError('WORKFLOW_V2_MEDIA_WORKFLOW_FILE_MISSING: ' + spec['workflow_file'])
    raw = wf_path.read_bytes()
    if len(raw) > MAX_WORKFLOW_JSON_BYTES:
        raise ValueError('WORKFLOW_V2_MEDIA_WORKFLOW_TOO_LARGE')
    try:
        workflow = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('WORKFLOW_V2_MEDIA_WORKFLOW_JSON_INVALID') from exc
    if not isinstance(workflow, dict) or not workflow:
        raise ValueError('WORKFLOW_V2_MEDIA_WORKFLOW_JSON_INVALID')
    wf_sha = hashlib.sha256(raw).hexdigest()

    patched = deepcopy(workflow)
    for key, raw_val in (spec.get('overrides') or {}).items():
        node_key, field = key.split('.inputs.', 1)
        target_node = patched.get(node_key)
        if not isinstance(target_node, dict) or not isinstance(target_node.get('inputs'), dict):
            raise ValueError(f'WORKFLOW_V2_MEDIA_OVERRIDE_TARGET_MISSING: {key}')
        target_node['inputs'][field] = _resolve_typed_value(raw_val, state=state, uploaded=uploaded)

    return {'model': 'comfyui', 'workflow': patched}, wf_sha


def _validate_declared_outputs(node: dict[str, Any], expected_outputs: int) -> list[tuple[str, dict[str, Any]]]:
    declared_outputs = list((node.get('outputs') or {}).items())
    if len(declared_outputs) > expected_outputs:
        raise ValueError('WORKFLOW_V2_MEDIA_OUTPUTS_MISMATCH: declared outputs exceed expected_outputs')
    for out_name, _ in declared_outputs:
        if isinstance(out_name, str) and re.fullmatch(r'image_[0-9]+', out_name):
            raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_NAME_RESERVED: {out_name} collides with auto output names')
    return declared_outputs


def _download_outputs(origin: str, job_id: str, outputs_meta: list[dict[str, Any]], *,
                      expected_outputs: int, node: dict[str, Any], node_dir: Path,
                      state: dict[str, Any], media_dir: Path) -> dict[str, dict[str, Any]]:
    from . import workflow_engine as eng

    if len(outputs_meta) < expected_outputs:
        raise ValueError(
            f'WORKFLOW_V2_MEDIA_OUTPUT_COUNT_SHORT: expected {expected_outputs}, got {len(outputs_meta)}'
        )
    declared_outputs = _validate_declared_outputs(node, expected_outputs)

    media_dir_res = media_dir.resolve()
    fetched: list[tuple[int, bytes, str, str, Path]] = []
    for idx in range(expected_outputs):
        code, content, ctype = _http_binary(f'{origin}/v1/images/jobs/{job_id}/outputs/{idx}')
        if code != 200 or not content:
            raise _DownloadIncompleteError(f'output fetch failed: index={idx} http={code}')
        if ctype not in _MIME_TO_EXT:
            raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_MIME_INVALID: {ctype!r}')
        _verify_image_magic(content, ctype)
        ext = _MIME_TO_EXT[ctype]
        rel = f'image_{idx}{ext}'
        dest = eng._confined_path(node_dir, rel, code='WORKFLOW_V2_OUTPUT_PATH_INVALID')
        fetched.append((idx, content, ctype, rel, dest.resolve()))

    # Pre-validate all alias paths against generated image paths, each other (including
    # ancestor/descendant path conflicts), and media_dir before writing any file.
    def _paths_conflict(a: Path, b: Path) -> bool:
        return a == b or a.is_relative_to(b) or b.is_relative_to(a)

    alias_plan: dict[int, tuple[str, str, Path]] = {}
    seen_aliases: list[Path] = []
    for idx, (out_name, decl) in enumerate(declared_outputs):
        interp_path = str(_resolve_typed_value(decl['path'], state=state, uploaded={}))
        alias_rel = validate_relative_path(interp_path, code='WORKFLOW_V2_OUTPUT_PATH_INVALID')
        alias_dest = eng._confined_path(node_dir, alias_rel, code='WORKFLOW_V2_OUTPUT_PATH_INVALID').resolve()
        if _paths_conflict(alias_dest, media_dir_res):
            raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_COLLISION: {out_name} overlaps media journal dir')
        if any(_paths_conflict(alias_dest, prev) for prev in seen_aliases):
            raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_COLLISION: conflicting alias path {alias_rel}')
        for g_idx, _, _, _, g_dest in fetched:
            if g_idx != idx and _paths_conflict(alias_dest, g_dest):
                raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_COLLISION: {out_name} conflicts with generated output {g_idx}')
            if g_idx == idx and alias_dest != g_dest and _paths_conflict(alias_dest, g_dest):
                raise ValueError(f'WORKFLOW_V2_MEDIA_OUTPUT_COLLISION: {out_name} conflicts with generated output {g_idx}')
        seen_aliases.append(alias_dest)
        alias_plan[idx] = (out_name, alias_rel, alias_dest)

    artifacts: dict[str, dict[str, Any]] = {}
    for idx, content, ctype, rel, dest in fetched:
        _atomic_write_bytes(dest, content)
        digest = hashlib.sha256(content).hexdigest()
        artifacts[f'image_{idx}'] = {
            'path': str(dest),
            'rel_path': rel,
            'scope': 'run',
            'sha256': digest,
            'size_bytes': len(content),
            'mime_type': ctype,
        }
        if idx in alias_plan:
            out_name, alias_rel, alias_dest = alias_plan[idx]
            if alias_dest != dest:
                _atomic_write_bytes(alias_dest, content)
            artifacts[out_name] = {
                'path': str(alias_dest),
                'rel_path': alias_rel,
                'scope': 'run',
                'sha256': digest,
                'size_bytes': len(content),
                'mime_type': ctype,
            }
    return artifacts


def observe_interrupted_media(state: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    """Inspect current epoch's `media_job.json` before classifying an interrupted media node as UNKNOWN."""
    nid = node['id']
    ns = state['nodes'][nid]
    epoch = int(ns.get('revision_epoch', 1))
    run_dir = Path(state['run_dir']).resolve()
    job_path = run_dir / 'nodes' / nid / f'media-e{epoch}' / MEDIA_JOB_FILE
    if job_path.is_symlink() or not job_path.is_file():
        return {'state': 'UNKNOWN', 'reason': 'prior media attempt interrupted without job record'}
    try:
        raw = job_path.read_bytes()
        if len(raw) > 512 * 1024:
            return {'state': 'UNKNOWN', 'reason': 'media job record exceeds size limit'}
        rec = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeError):
        return {'state': 'UNKNOWN', 'reason': 'unreadable media job record after interruption'}
    if not isinstance(rec, dict) or rec.get('schema') != MEDIA_JOB_SCHEMA:
        return {'state': 'UNKNOWN', 'reason': 'invalid media job record'}
    job_id = rec.get('job_id')
    if rec.get('status') in ('SUBMITTED', 'COMPLETED') and _is_canonical_uuid(job_id):
        return {'state': 'RECOVERABLE', 'reason': f'comfyui job {job_id} recoverable via status poll'}
    return {'state': 'UNKNOWN', 'reason': f"media job interrupted in {rec.get('status') or 'unknown'} state"}


def run_media_node(*, node: dict[str, Any], state: dict[str, Any], workspace_root: Path,
                   run_dir: Path, node_dir: Path, attempt_dir: Path, resume: bool = False,
                   poll_interval_s: float | None = None,
                   sleep_fn: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Execute or recover one `media.generate/v1` (ComfyUI) node with write-ahead `job_id` durability."""
    spec = node['spec']
    if spec.get('backend') != 'comfyui':
        raise ValueError('WORKFLOW_V2_MEDIA_BACKEND_UNSUPPORTED: ' + str(spec.get('backend')))
    interval_s = DEFAULT_POLL_INTERVAL_S if poll_interval_s is None else float(poll_interval_s)

    epoch = int(state['nodes'][node['id']].get('revision_epoch', 1))
    media_dir = node_dir / f'media-e{epoch}'
    media_dir.mkdir(parents=True, exist_ok=True)
    job_file = regular(media_dir / MEDIA_JOB_FILE)

    expected_outputs = int(spec.get('expected_outputs', 1))
    timeout_s = float(spec.get('timeout_seconds', 600.0))
    _validate_declared_outputs(node, expected_outputs)

    if resume and job_file.is_file():
        rec = json.loads(job_file.read_text(encoding='utf-8'))
        if not isinstance(rec, dict) or rec.get('schema') != MEDIA_JOB_SCHEMA:
            return {'status': 'UNKNOWN', 'reason': 'COMFYUI_JOB_RECORD_INVALID', 'receipt': None, 'artifacts': {}}
        job_id = rec.get('job_id')
        origin = _validate_origin(rec['gateway_origin'])
        if not _is_canonical_uuid(job_id):
            return {
                'status': 'UNKNOWN',
                'reason': 'COMFYUI_SUBMISSION_INTERRUPTED_WITHOUT_JOB_ID',
                'receipt': rec,
                'artifacts': {},
            }
    else:
        if job_file.is_file():
            raise ValueError('WORKFLOW_V2_MEDIA_DIR_OCCUPIED: use resume or retry-node')
        origin = resolve_gateway_origin(spec.get('gateway', 'default'))
        uploaded = _upload_inputs(origin, spec, state=state, workspace=workspace_root) if spec['mode'] == 'workflow' else {}
        payload, wf_sha = _build_submission_payload(spec, state=state, workspace=workspace_root, uploaded=uploaded)

        rec: dict[str, Any] = {
            'schema': MEDIA_JOB_SCHEMA,
            'node_id': node['id'],
            'revision_epoch': epoch,
            'gateway': spec.get('gateway', 'default'),
            'gateway_origin': origin,
            'mode': spec['mode'],
            'workflow_file_sha256': wf_sha,
            'uploaded_inputs': uploaded,
            'request_sha256': sha256_canonical(payload),
            'job_id': None,
            'status': 'SUBMITTING',
            'submitted_at': _now(),
            'updated_at': _now(),
        }
        # Validate gateway credentials before persisting SUBMITTING so invalid tokens fail cleanly without UNKNOWN.
        _auth_headers()
        save_json(job_file, rec)

        try:
            code, resp = _http_json(
                f'{origin}/v1/images/jobs',
                method='POST',
                body=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                timeout=HTTP_TIMEOUT_S,
            )
        except (urllib_error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
            rec['status'] = 'UNKNOWN'
            rec['updated_at'] = _now()
            rec['error'] = f'submission response uncertain: {type(exc).__name__}'
            save_json(job_file, rec)
            return {
                'status': 'UNKNOWN',
                'reason': f'COMFYUI_SUBMISSION_UNCERTAIN: {type(exc).__name__}',
                'receipt': rec,
                'artifacts': {},
            }

        if code == 200 and _is_canonical_uuid(resp.get('id')):
            job_id = resp['id']
            rec['job_id'] = job_id
            rec['status'] = 'SUBMITTED'
            rec['updated_at'] = _now()
            save_json(job_file, rec)
        else:
            err = resp.get('error') if isinstance(resp.get('error'), dict) else {}
            err_type = err.get('type') or ''
            err_msg = err.get('message') or f'HTTP {code}'
            if err_type == 'uncertain_submission':
                attempted = err.get('job_id')
                rec['job_id'] = attempted if _is_canonical_uuid(attempted) else None
                rec['status'] = 'UNKNOWN'
                rec['error'] = err_msg
                rec['updated_at'] = _now()
                save_json(job_file, rec)
                return {
                    'status': 'UNKNOWN',
                    'reason': f'COMFYUI_UNCERTAIN_SUBMISSION: job_id={rec["job_id"]}',
                    'receipt': rec,
                    'artifacts': {},
                }
            # Definitive non-submitted refusals (4xx, gpu_reserved, gpu_coordination_error).
            if 400 <= code < 500 or err_type in ('gpu_reserved', 'gpu_coordination_error'):
                rec['status'] = 'FAILED'
                rec['error'] = err_msg
                rec['updated_at'] = _now()
                save_json(job_file, rec)
                return {
                    'status': 'FAILED',
                    'reason': f'COMFYUI_SUBMISSION_REFUSED ({code} {err_type}): {err_msg}',
                    'receipt': rec,
                    'artifacts': {},
                }
            # Any other 5xx / malformed response leaves submission uncertain -> UNKNOWN.
            rec['status'] = 'UNKNOWN'
            rec['error'] = err_msg
            rec['updated_at'] = _now()
            save_json(job_file, rec)
            return {
                'status': 'UNKNOWN',
                'reason': f'COMFYUI_SUBMISSION_UNCERTAIN ({code}): {err_msg}',
                'receipt': rec,
                'artifacts': {},
            }

    # Validate gateway credentials before polling as well.
    _auth_headers()

    # Poll GET /v1/images/jobs/{job_id} until terminal or deadline.
    deadline = time.monotonic() + timeout_s
    last_status = 'QUEUED'
    while True:
        try:
            code, st = _http_json(
                f'{origin}/v1/images/jobs/{job_id}',
                method='GET',
                headers={'Accept': 'application/json'},
                timeout=min(HTTP_TIMEOUT_S, max(5.0, deadline - time.monotonic())),
            )
        except (urllib_error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
            if time.monotonic() >= deadline:
                rec['status'] = 'UNKNOWN'
                rec['error'] = f'poll timeout after {type(exc).__name__}'
                rec['updated_at'] = _now()
                save_json(job_file, rec)
                return {
                    'status': 'UNKNOWN',
                    'reason': f'COMFYUI_POLL_TIMEOUT: job_id={job_id} ({type(exc).__name__})',
                    'receipt': rec,
                    'artifacts': {},
                }
            sleep_fn(min(interval_s, max(0.0, deadline - time.monotonic())))
            continue

        if code != 200:
            if time.monotonic() >= deadline:
                rec['status'] = 'UNKNOWN'
                rec['error'] = f'status query HTTP {code}'
                rec['updated_at'] = _now()
                save_json(job_file, rec)
                return {
                    'status': 'UNKNOWN',
                    'reason': f'COMFYUI_STATUS_ERROR ({code}): job_id={job_id}',
                    'receipt': rec,
                    'artifacts': {},
                }
            sleep_fn(min(interval_s, max(0.0, deadline - time.monotonic())))
            continue

        jstatus = st.get('status')
        last_status = str(jstatus)
        if jstatus in ('QUEUED', 'RUNNING'):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                rec['status'] = 'UNKNOWN'
                rec['error'] = f'poll deadline exceeded while {jstatus}'
                rec['updated_at'] = _now()
                save_json(job_file, rec)
                return {
                    'status': 'UNKNOWN',
                    'reason': f'COMFYUI_POLL_TIMEOUT: job_id={job_id} (last={jstatus})',
                    'receipt': rec,
                    'artifacts': {},
                }
            sleep_fn(min(interval_s, remaining))
            continue

        if jstatus == 'COMPLETED':
            outputs_meta = st.get('outputs') if isinstance(st.get('outputs'), list) else []
            try:
                artifacts = _download_outputs(
                    origin, job_id, outputs_meta,
                    expected_outputs=expected_outputs, node=node, node_dir=node_dir,
                    state=state, media_dir=media_dir,
                )
            except _DownloadIncompleteError as exc:
                rec['status'] = 'UNKNOWN'
                rec['error'] = str(exc)
                rec['updated_at'] = _now()
                save_json(job_file, rec)
                return {
                    'status': 'UNKNOWN',
                    'reason': f'COMFYUI_OUTPUT_INCOMPLETE: job_id={job_id} ({exc})',
                    'receipt': rec,
                    'artifacts': {},
                }
            rec['status'] = 'COMPLETED'
            rec['output_count'] = len(outputs_meta)
            rec['updated_at'] = _now()
            save_json(job_file, rec)
            return {
                'status': 'SUCCEEDED',
                'reason': None,
                'receipt': rec,
                'artifacts': artifacts,
            }

        if jstatus == 'FAILED':
            rec['status'] = 'FAILED'
            rec['error'] = ((st.get('error') or {}).get('message')
                            if isinstance(st.get('error'), dict) else 'Execution failed on ComfyUI')
            rec['updated_at'] = _now()
            save_json(job_file, rec)
            return {
                'status': 'FAILED',
                'reason': f'COMFYUI_JOB_FAILED: job_id={job_id}',
                'receipt': rec,
                'artifacts': {},
            }

        if jstatus == 'CANCELLED':
            rec['status'] = 'CANCELLED'
            rec['updated_at'] = _now()
            save_json(job_file, rec)
            return {
                'status': 'CANCELLED',
                'reason': f'COMFYUI_JOB_CANCELLED: job_id={job_id}',
                'receipt': rec,
                'artifacts': {},
            }

        # UNKNOWN (e.g., missing history after ComfyUI restart) or unrecognized status -> fail closed.
        rec['status'] = 'UNKNOWN'
        rec['error'] = f'backend reported {last_status}'
        rec['updated_at'] = _now()
        save_json(job_file, rec)
        return {
            'status': 'UNKNOWN',
            'reason': f'COMFYUI_JOB_UNKNOWN: job_id={job_id} (status={last_status})',
            'receipt': rec,
            'artifacts': {},
        }
