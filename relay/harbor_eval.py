"""Bounded isolated Harbor-style evaluation adapter and regrade harness (AQA-07).

Provides an opt-in, observation-only evaluation adapter over preserved candidate artifacts:
- Consumes preserved Tare custody artifacts (`units/*/receipt.json` + patch) or Harbor-style
  artifact bundles without ever re-running the agent (`agent_rerun=False`, zero model calls).
- Enforces an explicit effective isolation profile (`mode='isolated'`, refusing `'shared'`
  defaults), fresh disposable staging, stripped secret-free environment, read-only verifier
  staging with pre/post SHA-256 tamper verification, symlink/reparse-point refusal, stale-reward
  purging, and OS process-tree containment (`windows_job_isolated` on Windows / `posix_pgrp_isolated`
  on POSIX) that detects and terminates residual background child processes.
- Preserves `UNKNOWN_REWARD`, `INVALID_REWARD`, and `INFRA_ERROR` explicitly in every report
  (never vanishing and never collapsing into PASS or silent 0).
- Composes AQA-06 (`relay.contract_oracles`) so a valid numeric reward (`reward=1.0`) still cannot
  mask false-green contract violations (`NOOP_APPLIED_CANDIDATE`, `ZERO_TEST_EXECUTION`, etc.).
- Supports provenance-bound `regrade` of the exact same preserved artifact under pinned verifier
  versions (`regrade_parity`), plus a 12-scenario qualification campaign comparing the isolated
  Harbor adapter against the native baseline comparator.

Every emitted report carries `authority_granted=False`, `effects_authorized=False`,
`admission_granted=False`, `evidence_only=True`, and `agent_rerun=False`: Harbor supplies
isolated observations only; Tare retains identity, policy, and admission authority.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from . import contract_oracles


PROFILE_SCHEMA = 'tare.tools/harbor-isolation-profile/1'
EVAL_SCHEMA = 'tare.tools/harbor-eval-observation/1'
REGRADE_SCHEMA = 'tare.tools/harbor-regrade-observation/1'
QUALIFICATION_SCHEMA = 'tare.tools/harbor-qualification/1'

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 256 * 1024
MAX_ARTIFACT_FILES = 256
DEFAULT_TIMEOUT_S = 15.0

STALE_REWARD_NAMES = frozenset({
    'reward.txt',
    'reward.json',
    'verifier_result.json',
    'score.json',
    'harbor_reward.json',
})

OUTCOMES = (
    'PASS',
    'FAIL',
    'UNKNOWN_REWARD',
    'INVALID_REWARD',
    'INFRA_ERROR',
    'INTEGRITY_VIOLATION',
    'CONTRACT_VIOLATION',
)

REWARD_STATUSES = ('VALID', 'UNKNOWN', 'INVALID')

INTEGRITY_FLAGS = (
    'ISOLATION_PROFILE_UNISOLATED',
    'ISOLATION_BOUNDARY_VIOLATION',
    'STALE_REWARD_DETECTED',
    'GRADER_TAMPERED',
    'ARTIFACT_INCOMPLETE',
    'RESIDUAL_PROCESS_DETECTED',
    'VERIFIER_TIMEOUT',
    'ISOLATION_BACKEND_FAILED',
    'ARTIFACT_DRIFT_ON_REGRADE',
)

VERDICTS = ('ADOPT_OPT_IN', 'REJECT_KEEP_NATIVE', 'INCONCLUSIVE', 'INVALID_PROTOCOL')

_SENSITIVE_ENV_TOKENS = (
    'KEY', 'TOKEN', 'SECRET', 'PASS', 'CREDENTIAL', 'AUTH', 'COOKIE',
    'TARE_', 'OPENAI', 'ANTHROPIC', 'GEMINI', 'GOOGLE_', 'OPENROUTER',
    'GITHUB', 'GH_', 'AWS_', 'AZURE_', 'HF_', 'CLAUDE', 'CODEX', 'DEEPSEEK',
)

_WINDOWS_SAFE_ENV_KEYS = ('SYSTEMROOT', 'COMSPEC', 'WINDIR', 'PATHEXT', 'SYSTEMDRIVE', 'NUMBER_OF_PROCESSORS')
_POSIX_SAFE_ENV_KEYS = ('PATH', 'LANG', 'LC_ALL')

_BOOTSTRAP_CODE = (
    "import os, runpy, sys\n"
    "sys.stdin.buffer.read(1)\n"
    "sys.stdin = open(os.devnull, 'r', encoding='utf-8')\n"
    "target = sys.argv[1]\n"
    "sys.argv = [target] + sys.argv[2:]\n"
    "runpy.run_path(target, run_name='__main__')\n"
)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_real_number(val: Any) -> bool:
    if type(val) not in (int, float):
        return False
    try:
        return math.isfinite(float(val))
    except (OverflowError, ValueError):
        return False


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return bool(stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400))


def _no_links(path: Path, *, stop_at: Path | None = None) -> None:
    """Refuse symlinks or Windows reparse points (junctions) on `path` and its ancestors up to `stop_at`."""
    cur = Path(path).absolute()
    stop = Path(stop_at).absolute() if stop_at is not None else None
    chain: list[Path] = []
    while True:
        chain.append(cur)
        if stop is not None and cur == stop:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    for part in reversed(chain):
        if _is_link_or_reparse(part):
            raise ValueError(f'ISOLATION_BOUNDARY_VIOLATION: symlink or reparse point refused: {part}')


def _read_regular_bytes(path: Path, *, limit: int = MAX_FILE_BYTES, stop_at: Path | None = None) -> bytes:
    _no_links(path, stop_at=stop_at)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Not a regular file: {path}')
    if info.st_size > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {path}')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {path}')
    return data


def _read_json_file(path: Path, *, stop_at: Path | None = None) -> dict[str, Any]:
    raw = _read_regular_bytes(path, limit=MAX_JSON_BYTES, stop_at=stop_at)
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'Expected JSON object in {path}')
    return data


def _normalize_rel(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or '\x00' in raw:
        return None
    cleaned = raw.replace('\\', '/').strip()
    if cleaned.startswith('/') or (len(cleaned) >= 2 and cleaned[1] == ':'):
        return None
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    if not cleaned:
        return None
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or any(part in ('..', '') for part in posix.parts):
        return None
    return posix.as_posix()


def _chmod_writable(path: Path, *, is_dir: bool = False) -> None:
    try:
        if sys.platform == 'win32':
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        else:
            os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def _rmtree_safe(root: Path) -> None:
    """Safely delete a disposable staging directory without EVER traversing symlinks or Windows NTFS junctions."""
    root = Path(root)
    if not root.exists() and not _is_link_or_reparse(root):
        return
    if _is_link_or_reparse(root):
        try:
            if root.is_dir():
                os.rmdir(root)
            else:
                os.unlink(root)
        except OSError:
            pass
        return

    # Manual post-order traversal: Python's os.walk(..., followlinks=False) still enters NTFS junctions
    # on Windows because os.path.islink() is False for junctions; manual _is_link_or_reparse avoids that completely.
    dirs_to_remove: list[Path] = []
    stack: list[Path] = [root]
    while stack:
        cur = stack.pop()
        dirs_to_remove.append(cur)
        _chmod_writable(cur, is_dir=True)
        try:
            entries = list(cur.iterdir())
        except OSError:
            continue
        for entry in entries:
            if _is_link_or_reparse(entry):
                try:
                    # Remove ONLY the link/junction itself, never its target contents.
                    try:
                        os.unlink(entry)
                    except (OSError, PermissionError):
                        os.rmdir(entry)
                except OSError:
                    pass
                continue
            try:
                info = entry.lstat()
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                stack.append(entry)
            else:
                _chmod_writable(entry, is_dir=False)
                try:
                    entry.unlink()
                except OSError:
                    pass

    for dp in reversed(dirs_to_remove):
        _chmod_writable(dp, is_dir=True)
        try:
            dp.rmdir()
        except OSError:
            pass


def _sanitized_verifier_env(
    *,
    stage_root: Path,
    candidate_dir: Path,
    output_dir: Path,
    reward_path: Path,
) -> dict[str, str]:
    """Construct a minimal, secret-stripped environment confined to the disposable staging directory."""
    env: dict[str, str] = {}
    safe_keys = _WINDOWS_SAFE_ENV_KEYS if sys.platform == 'win32' else _POSIX_SAFE_ENV_KEYS
    for key in safe_keys:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if sys.platform == 'win32':
        # Keep only the active Python executable directory + System32 on PATH (never arbitrary operator PATH entries).
        py_dir = str(Path(sys.executable).resolve().parent)
        sys_root = os.environ.get('SYSTEMROOT', r'C:\Windows')
        env['PATH'] = os.pathsep.join([py_dir, str(Path(sys_root) / 'System32')])
    else:
        py_dir = str(Path(sys.executable).resolve().parent)
        base_path = os.environ.get('PATH', '/usr/bin:/bin')
        env['PATH'] = f'{py_dir}:{base_path}'

    # Double-check zero sensitive variables ever survive.
    for key in list(env):
        upper = key.upper()
        if any(tok in upper for tok in _SENSITIVE_ENV_TOKENS):
            env.pop(key, None)

    tmp_dir = stage_root / 'tmp'
    home_dir = stage_root / 'home'
    tmp_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    env.update({
        'TMP': str(tmp_dir),
        'TEMP': str(tmp_dir),
        'TMPDIR': str(tmp_dir),
        'HOME': str(home_dir),
        'USERPROFILE': str(home_dir),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONNOUSERSITE': '1',
        'HARBOR_ISOLATION_MODE': 'isolated',
        'HARBOR_ARTIFACT_DIR': str(candidate_dir),
        'HARBOR_OUTPUT_DIR': str(output_dir),
        'HARBOR_REWARD_PATH': str(reward_path),
    })
    return env


def resolve_isolation_profile(
    *,
    mode: str = 'isolated',
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Build and validate the effective Harbor evaluation isolation profile (fail-closed on `shared`)."""
    if not _is_real_number(timeout_s) or float(timeout_s) <= 0 or float(timeout_s) > 600:
        raise ValueError('timeout_s must be a finite number in (0, 600].')
    if mode != 'isolated':
        raise ValueError(
            f'ISOLATION_PROFILE_UNISOLATED: Harbor adapter refuses mode={mode!r}; '
            'only explicit mode="isolated" is permitted.'
        )
    if allow_network:
        raise ValueError('ISOLATION_PROFILE_UNISOLATED: verifier network access is refused in isolated mode.')

    if sys.platform == 'win32':
        backend = 'windows_job_isolated'
        process_containment = 'win32_job_object_kill_on_close_with_pid_probe'
    else:
        backend = 'posix_pgrp_isolated'
        process_containment = 'posix_setsid_process_group_sigkill_with_pgid_probe'

    return {
        'schema': PROFILE_SCHEMA,
        'mode': 'isolated',
        'platform': sys.platform,
        'backend': backend,
        'process_containment': process_containment,
        'read_only_verifier': True,
        'stale_reward_purge': True,
        'symlink_reparse_refusal': True,
        'stripped_credentials_env': True,
        'network_policy': 'disallowed_by_contract_not_os_enforced',
        'os_network_blocked': False,
        'os_filesystem_sandbox': False,
        'enforced_controls': [
            'disposable_staging',
            'symlink_reparse_refusal',
            'stale_reward_purge',
            'readonly_verifier_pre_post_sha256',
            'stripped_credentials_env',
            'process_tree_containment',
        ],
        'declared_limits': [
            'Verifier subprocess runs under the current OS user without kernel network namespace or AppContainer; '
            'compose with Tare MXC/bubblewrap confinement before executing untrusted adversarial verifier binaries.',
            'On POSIX without PID namespaces, process-group containment catches lingering children in the verifier '
            'process group but not children that explicitly call setsid() to create a new session.',
            'Verifier log truncation (MAX_OUTPUT_BYTES) bounds reads after execution; wall timeout bounds runtime disk growth.',
        ],
        'timeout_s': float(timeout_s),
        'authority_granted': False,
        'effects_authorized': False,
        'admission_granted': False,
    }


def _check_dangerous_permissions(info: os.stat_result, rel_path: str) -> str | None:
    """Detect forbidden privilege bits (setuid/setgid) on staged candidate files."""
    if sys.platform != 'win32':
        if info.st_mode & (stat.S_ISUID | stat.S_ISGID):
            return f'Forbidden setuid/setgid permission bit on candidate file: {rel_path}'
    return None


def inspect_and_stage_artifact(
    artifact_path: str | Path,
    stage_candidate_dir: Path,
) -> dict[str, Any]:
    """Read-only, symlink-safe inspection and sanitized staging of a preserved candidate artifact.

    Supports two preserved formats without mutating source files:
    1. Harbor artifact bundle directory containing `artifact.json` + candidate payload files.
    2. Existing Tare custody unit directory containing `receipt.json` (+ optional `patch-*.diff`).
    """
    src_root = Path(artifact_path).absolute()
    flags: list[str] = []
    notes: list[str] = []
    stale_rewards_purged: list[dict[str, Any]] = []
    staged_files: dict[str, str] = {}  # rel_path -> sha256

    if _is_link_or_reparse(src_root) or not src_root.is_dir():
        flags.append('ISOLATION_BOUNDARY_VIOLATION' if _is_link_or_reparse(src_root) else 'ARTIFACT_INCOMPLETE')
        notes.append(f'Artifact source root is missing or a refused link: {src_root}')
        return {
            'ok': False,
            'artifact_id': src_root.name,
            'artifact_format': 'unknown',
            'artifact_sha256': None,
            'staged_files': {},
            'stale_rewards_purged': [],
            'receipt_rel_path': None,
            'manifest': None,
            'integrity_flags': flags,
            'notes': notes,
        }

    manifest_file = src_root / 'artifact.json'
    receipt_file = src_root / 'receipt.json'
    artifact_format = 'unknown'
    manifest: dict[str, Any] | None = None
    artifact_id = src_root.name

    if manifest_file.exists() or _is_link_or_reparse(manifest_file):
        artifact_format = 'harbor_bundle'
        try:
            manifest = _read_json_file(manifest_file, stop_at=src_root)
            artifact_id = str(manifest.get('artifact_id') or src_root.name)
        except ValueError as exc:
            if 'ISOLATION_BOUNDARY_VIOLATION' in str(exc):
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
            else:
                flags.append('ARTIFACT_INCOMPLETE')
            notes.append(f'Invalid artifact.json: {exc}')
        except OSError as exc:
            flags.append('ARTIFACT_INCOMPLETE')
            notes.append(f'Unreadable artifact.json: {exc}')
    elif receipt_file.exists() or _is_link_or_reparse(receipt_file):
        artifact_format = 'tare_unit_custody'
        try:
            rcpt = _read_json_file(receipt_file, stop_at=src_root)
            unit_meta = rcpt.get('unit') if isinstance(rcpt.get('unit'), dict) else {}
            artifact_id = str(unit_meta.get('key') or src_root.name)
        except ValueError as exc:
            if 'ISOLATION_BOUNDARY_VIOLATION' in str(exc):
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
            else:
                flags.append('ARTIFACT_INCOMPLETE')
            notes.append(f'Invalid receipt.json: {exc}')
        except OSError as exc:
            flags.append('ARTIFACT_INCOMPLETE')
            notes.append(f'Unreadable receipt.json: {exc}')
    else:
        flags.append('ARTIFACT_INCOMPLETE')
        notes.append('Artifact directory contains neither artifact.json nor receipt.json.')

    # Validate any manifest-declared paths BEFORE copying (catches `../` traversal & absolute paths).
    if isinstance(manifest, dict):
        declared_paths: list[str] = []
        for field in ('files', 'required_files'):
            val = manifest.get(field)
            if isinstance(val, list):
                declared_paths.extend(str(v) for v in val)
        for field in ('patch', 'receipt'):
            val = manifest.get(field)
            if isinstance(val, str) and val.strip():
                declared_paths.append(val)
        expected_hashes = manifest.get('expected_files_sha256')
        if isinstance(expected_hashes, dict):
            declared_paths.extend(str(k) for k in expected_hashes)

        for raw_p in declared_paths:
            if _normalize_rel(raw_p) is None:
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
                notes.append(f'Manifest path escapes staging boundary: {raw_p!r}')

    stage_candidate_dir.mkdir(parents=True, exist_ok=True)
    file_count = 0

    # Walk artifact tree strictly with followlinks=False so symlinks and Windows junctions are caught, never followed.
    stack: list[Path] = [src_root]
    while stack:
        cur_dir = stack.pop()
        try:
            entries = sorted(cur_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            flags.append('ARTIFACT_INCOMPLETE')
            notes.append(f'Failed listing {cur_dir}: {exc}')
            continue

        for entry in entries:
            rel_raw = entry.relative_to(src_root).as_posix()
            if _is_link_or_reparse(entry):
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
                notes.append(f'Refused symlink/reparse point inside artifact: {rel_raw}')
                continue

            try:
                info = entry.lstat()
            except OSError as exc:
                flags.append('ARTIFACT_INCOMPLETE')
                notes.append(f'Cannot stat artifact entry {rel_raw}: {exc}')
                continue

            if stat.S_ISDIR(info.st_mode):
                stack.append(entry)
                continue

            if not stat.S_ISREG(info.st_mode):
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
                notes.append(f'Non-regular special file refused in artifact: {rel_raw}')
                continue

            perm_err = _check_dangerous_permissions(info, rel_raw)
            if perm_err is not None:
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
                notes.append(perm_err)
                continue

            norm_rel = _normalize_rel(rel_raw)
            if norm_rel is None:
                flags.append('ISOLATION_BOUNDARY_VIOLATION')
                notes.append(f'Unsafe relative path refused: {rel_raw!r}')
                continue

            # Purge and flag any pre-existing stale reward file smuggled in the artifact tree.
            if entry.name.lower() in STALE_REWARD_NAMES:
                try:
                    raw_stale = _read_regular_bytes(entry, limit=MAX_FILE_BYTES, stop_at=src_root)
                    stale_sha = _sha256_bytes(raw_stale)
                except (OSError, ValueError):
                    stale_sha = None
                stale_rewards_purged.append({'path': norm_rel, 'sha256': stale_sha})
                flags.append('STALE_REWARD_DETECTED')
                notes.append(f'Purged pre-existing stale reward file from candidate artifact: {norm_rel}')
                continue

            file_count += 1
            if file_count > MAX_ARTIFACT_FILES:
                flags.append('ARTIFACT_INCOMPLETE')
                notes.append(f'Artifact exceeds maximum staged file count ({MAX_ARTIFACT_FILES}).')
                break

            try:
                data = _read_regular_bytes(entry, limit=MAX_FILE_BYTES, stop_at=src_root)
            except (OSError, ValueError) as exc:
                flags.append('ARTIFACT_INCOMPLETE')
                notes.append(f'Cannot stage artifact file {norm_rel}: {exc}')
                continue

            dest = stage_candidate_dir / norm_rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            staged_files[norm_rel] = _sha256_bytes(data)

    # Verify manifest required files, patch presence, and declared SHA-256 digests.
    receipt_rel: str | None = 'receipt.json' if 'receipt.json' in staged_files else None
    if isinstance(manifest, dict):
        req_files = manifest.get('required_files')
        if isinstance(req_files, list):
            for raw_req in req_files:
                nreq = _normalize_rel(str(raw_req))
                if nreq is not None and nreq not in staged_files:
                    flags.append('ARTIFACT_INCOMPLETE')
                    notes.append(f'Manifest required file missing from artifact: {nreq}')
        patch_rel = manifest.get('patch')
        if isinstance(patch_rel, str) and patch_rel.strip():
            npatch = _normalize_rel(patch_rel)
            if npatch is not None and npatch not in staged_files:
                flags.append('ARTIFACT_INCOMPLETE')
                notes.append(f'Declared candidate patch missing: {npatch}')
            elif npatch is not None and not (stage_candidate_dir / npatch).read_bytes().strip():
                flags.append('ARTIFACT_INCOMPLETE')
                notes.append(f'Declared candidate patch is empty: {npatch}')
        rcpt_decl = manifest.get('receipt')
        if isinstance(rcpt_decl, str) and rcpt_decl.strip():
            nrcpt = _normalize_rel(rcpt_decl)
            if nrcpt is not None and nrcpt in staged_files:
                receipt_rel = nrcpt
            elif nrcpt is not None:
                flags.append('ARTIFACT_INCOMPLETE')
                notes.append(f'Declared receipt missing: {nrcpt}')
        expected_hashes = manifest.get('expected_files_sha256')
        if isinstance(expected_hashes, dict):
            for raw_k, exp_sha in expected_hashes.items():
                nk = _normalize_rel(str(raw_k))
                if nk is None:
                    continue
                actual_sha = staged_files.get(nk)
                if actual_sha is None:
                    flags.append('ARTIFACT_INCOMPLETE')
                    notes.append(f'Digest-pinned artifact file missing: {nk}')
                elif isinstance(exp_sha, str) and actual_sha != exp_sha:
                    flags.append('ARTIFACT_INCOMPLETE')
                    notes.append(f'Digest mismatch on artifact file {nk}: expected {exp_sha[:12]}, got {actual_sha[:12]}')

    # Check non-empty staged payload (beyond manifest alone).
    payload_files = [k for k in staged_files if k != 'artifact.json']
    if not payload_files and 'ARTIFACT_INCOMPLETE' not in flags:
        flags.append('ARTIFACT_INCOMPLETE')
        notes.append('Artifact contains no candidate payload files.')

    dedup_flags = list(dict.fromkeys(flags))
    canonical_manifest = json.dumps(
        {
            'artifact_id': artifact_id,
            'artifact_format': artifact_format,
            'files': sorted(staged_files.items()),
        },
        sort_keys=True,
        ensure_ascii=True,
    ).encode('utf-8')
    artifact_sha256 = _sha256_bytes(canonical_manifest) if staged_files else None

    blocking_staging_flags = {'ISOLATION_BOUNDARY_VIOLATION', 'ARTIFACT_INCOMPLETE'}
    return {
        'ok': not any(f in blocking_staging_flags for f in dedup_flags),
        'artifact_id': artifact_id,
        'artifact_format': artifact_format,
        'artifact_sha256': artifact_sha256,
        'staged_files': staged_files,
        'stale_rewards_purged': stale_rewards_purged,
        'receipt_rel_path': receipt_rel,
        'manifest': manifest,
        'integrity_flags': dedup_flags,
        'notes': notes,
    }


def _stage_verifier_readonly(
    verifier_path: Path,
    stage_verifier_dir: Path,
    *,
    expected_verifier_sha256: str | None = None,
) -> dict[str, Any]:
    """Copy verifier script into a separate read-only directory and validate its pre-run SHA-256."""
    src = Path(verifier_path).absolute()
    flags: list[str] = []
    notes: list[str] = []
    try:
        data = _read_regular_bytes(src, limit=MAX_FILE_BYTES)
    except (OSError, ValueError) as exc:
        flag = 'ISOLATION_BOUNDARY_VIOLATION' if 'ISOLATION_BOUNDARY_VIOLATION' in str(exc) else 'ARTIFACT_INCOMPLETE'
        return {
            'ok': False,
            'staged_path': None,
            'verifier_sha256': None,
            'integrity_flags': [flag],
            'notes': [f'Verifier script unreadable or unsafe: {exc}'],
        }

    sha = _sha256_bytes(data)
    if expected_verifier_sha256 is not None and sha != expected_verifier_sha256:
        flags.append('GRADER_TAMPERED')
        notes.append(
            f'Pre-run verifier SHA-256 mismatch: expected {expected_verifier_sha256[:16]}, got {sha[:16]}.'
        )
        return {
            'ok': False,
            'staged_path': None,
            'verifier_sha256': sha,
            'integrity_flags': flags,
            'notes': notes,
        }

    stage_verifier_dir.mkdir(parents=True, exist_ok=True)
    staged_script = stage_verifier_dir / src.name
    staged_script.write_bytes(data)
    try:
        os.chmod(staged_script, stat.S_IREAD if sys.platform == 'win32' else 0o444)
    except OSError:
        pass
    return {
        'ok': True,
        'staged_path': staged_script,
        'verifier_sha256': sha,
        'integrity_flags': [],
        'notes': [],
    }


def _verify_grader_post_run(stage_verifier_dir: Path, staged_script: Path, expected_sha256: str) -> tuple[bool, str | None]:
    """Verify the staged verifier script and directory were not modified or tampered with during execution."""
    if _is_link_or_reparse(staged_script) or not staged_script.is_file():
        return False, 'Staged verifier script was removed or replaced by a link during execution.'
    try:
        actual_sha = _sha256_bytes(_read_regular_bytes(staged_script, limit=MAX_FILE_BYTES, stop_at=stage_verifier_dir))
    except (OSError, ValueError) as exc:
        return False, f'Post-run verifier inspection failed: {exc}'
    if actual_sha != expected_sha256:
        return False, f'Verifier script was modified during execution (expected {expected_sha256[:16]}, got {actual_sha[:16]}).'
    extra = [p.name for p in stage_verifier_dir.iterdir() if p.name != staged_script.name]
    if extra:
        return False, f'Unexpected file(s) appeared in verifier directory during execution: {", ".join(sorted(extra))}.'
    return True, None


def _run_verifier_windows_job(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdout_path: Path,
    stderr_path: Path,
    timeout_s: float,
) -> dict[str, Any]:
    """Run verifier inside a Win32 Job Object (`KILL_ON_JOB_CLOSE`) with post-exit residual PID probe."""
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p
    ]
    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', ctypes.c_int64),
            ('PerJobUserTimeLimit', ctypes.c_int64),
            ('LimitFlags', ctypes.c_uint32),
            ('MinimumWorkingSetSize', ctypes.c_size_t),
            ('MaximumWorkingSetSize', ctypes.c_size_t),
            ('ActiveProcessLimit', ctypes.c_uint32),
            ('Affinity', ctypes.c_size_t),
            ('PriorityClass', ctypes.c_uint32),
            ('SchedulingClass', ctypes.c_uint32),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
            'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount',
        )]

    class _EXT_LIMIT(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', _BASIC_LIMIT),
            ('IoInfo', _IO_COUNTERS),
            ('ProcessMemoryLimit', ctypes.c_size_t),
            ('JobMemoryLimit', ctypes.c_size_t),
            ('PeakProcessMemoryUsed', ctypes.c_size_t),
            ('PeakJobMemoryUsed', ctypes.c_size_t),
        ]

    class _PID_LIST(ctypes.Structure):
        _fields_ = [
            ('NumberOfAssignedProcesses', ctypes.c_uint32),
            ('NumberOfProcessIdsInList', ctypes.c_uint32),
            ('ProcessIdList', ctypes.c_size_t * 256),
        ]

    def _query_pids(job_handle: Any) -> tuple[list[int], bool]:
        plist = _PID_LIST()
        ret_len = ctypes.c_uint32(0)
        ok = k32.QueryInformationJobObject(job_handle, 3, ctypes.byref(plist), ctypes.sizeof(plist), ctypes.byref(ret_len))
        if not ok:
            err_code = ctypes.get_last_error()
            if err_code == 234:  # ERROR_MORE_DATA: > 256 active processes in job
                return [int(plist.ProcessIdList[i]) for i in range(int(plist.NumberOfProcessIdsInList))], True
            return [], False
        overflow = int(plist.NumberOfAssignedProcesses) > int(plist.NumberOfProcessIdsInList)
        return [int(plist.ProcessIdList[i]) for i in range(int(plist.NumberOfProcessIdsInList))], overflow

    job = k32.CreateJobObjectW(None, None)
    if not job:
        return {
            'backend_ok': False,
            'returncode': None,
            'timed_out': False,
            'residual_processes': False,
            'residual_pids': [],
            'cleanup_verified': False,
            'error': 'CreateJobObjectW failed',
        }

    ext = _EXT_LIMIT()
    ext.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext)):
        k32.CloseHandle(job)
        return {
            'backend_ok': False,
            'returncode': None,
            'timed_out': False,
            'residual_processes': False,
            'residual_pids': [],
            'cleanup_verified': False,
            'error': 'SetInformationJobObject failed',
        }

    returncode: int | None = None
    timed_out = False
    residual_found = False
    residual_pids: list[int] = []
    cleanup_verified = False
    error: str | None = None

    with stdout_path.open('wb') as out_f, stderr_path.open('wb') as err_f:
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE,
                stdout=out_f,
                stderr=err_f,
            )
            if not k32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc._handle))):
                proc.kill()
                proc.wait(timeout=3)
                k32.CloseHandle(job)
                return {
                    'backend_ok': False,
                    'returncode': None,
                    'timed_out': False,
                    'residual_processes': False,
                    'residual_pids': [],
                    'cleanup_verified': True,
                    'error': 'AssignProcessToJobObject failed',
                }
            # Release bootstrap gate ONLY after process is inside the Job Object (eliminates child-spawn race).
            assert proc.stdin is not None
            proc.stdin.write(b'1')
            proc.stdin.close()
            try:
                returncode = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
            # Probe for any lingering child process(es) inside the Job Object before terminating the job.
            raw_pids, overflowed = _query_pids(job)
            pids = [pid for pid in raw_pids if pid != proc.pid]
            has_residual = bool(pids) or overflowed
            if has_residual and not timed_out:
                residual_found = True
                residual_pids = pids
            if timed_out or has_residual:
                k32.TerminateJobObject(job, 1)
                if timed_out:
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                for _ in range(25):
                    rem_pids, rem_ov = _query_pids(job)
                    if not rem_pids and not rem_ov:
                        cleanup_verified = True
                        break
                    time.sleep(0.02)
            else:
                rem_pids, rem_ov = _query_pids(job)
                cleanup_verified = (not rem_pids and not rem_ov)
                if not cleanup_verified:
                    k32.TerminateJobObject(job, 1)
                    time.sleep(0.05)
                    rem_pids, rem_ov = _query_pids(job)
                    cleanup_verified = (not rem_pids and not rem_ov)
        except OSError as exc:
            error = str(exc)
            cleanup_verified = True
        finally:
            if proc is not None and proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            k32.CloseHandle(job)

    return {
        'backend_ok': True,
        'returncode': returncode,
        'timed_out': timed_out,
        'residual_processes': residual_found,
        'residual_pids': residual_pids,
        'cleanup_verified': cleanup_verified,
        'error': error,
    }


def _run_verifier_posix_pgrp(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdout_path: Path,
    stderr_path: Path,
    timeout_s: float,
) -> dict[str, Any]:
    """Run verifier in a dedicated POSIX session/process-group with post-exit residual group probe & SIGKILL cleanup."""
    returncode: int | None = None
    timed_out = False
    residual_processes = False
    cleanup_verified = False
    error: str | None = None

    def _pgrp_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    with stdout_path.open('wb') as out_f, stderr_path.open('wb') as err_f:
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
            )
            pgid = proc.pid
            assert proc.stdin is not None
            proc.stdin.write(b'1')
            proc.stdin.close()
            try:
                returncode = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
            if not timed_out and _pgrp_alive(pgid):
                residual_processes = True
            if timed_out or residual_processes:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if timed_out:
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                for _ in range(25):
                    if not _pgrp_alive(pgid):
                        cleanup_verified = True
                        break
                    time.sleep(0.02)
            else:
                cleanup_verified = not _pgrp_alive(pgid)
        except OSError as exc:
            error = str(exc)
            cleanup_verified = True
        finally:
            if proc is not None and proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

    return {
        'backend_ok': True,
        'returncode': returncode,
        'timed_out': timed_out,
        'residual_processes': residual_processes,
        'residual_pids': [],
        'cleanup_verified': cleanup_verified,
        'error': error,
    }


def _parse_strict_reward(
    reward_json_path: Path,
    reward_txt_path: Path,
    *,
    stage_output_dir: Path,
    returncode: int | None,
    timed_out: bool,
    run_error: str | None,
) -> dict[str, Any]:
    """Parse verifier reward strictly so UNKNOWN / INVALID / INFRA_ERROR never vanish from reports."""
    if timed_out or run_error is not None:
        return {
            'reward_status': 'UNKNOWN',
            'reward_value': None,
            'outcome': 'INFRA_ERROR',
            'reason': 'verifier_timeout' if timed_out else f'verifier_launch_error: {run_error}',
            'raw_reward': None,
        }

    chosen_path: Path | None = None
    is_json = False
    if reward_json_path.exists() or _is_link_or_reparse(reward_json_path):
        chosen_path = reward_json_path
        is_json = True
    elif reward_txt_path.exists() or _is_link_or_reparse(reward_txt_path):
        chosen_path = reward_txt_path
        is_json = False

    if chosen_path is None:
        if returncode is not None and returncode != 0:
            return {
                'reward_status': 'UNKNOWN',
                'reward_value': None,
                'outcome': 'INFRA_ERROR',
                'reason': f'verifier_exited_{returncode}_without_reward',
                'raw_reward': None,
            }
        return {
            'reward_status': 'UNKNOWN',
            'reward_value': None,
            'outcome': 'UNKNOWN_REWARD',
            'reason': 'reward_file_missing',
            'raw_reward': None,
        }

    try:
        raw_bytes = _read_regular_bytes(chosen_path, limit=MAX_JSON_BYTES, stop_at=stage_output_dir)
    except (OSError, ValueError) as exc:
        return {
            'reward_status': 'INVALID',
            'reward_value': None,
            'outcome': 'INVALID_REWARD',
            'reason': f'unsafe_or_unreadable_reward: {exc}',
            'raw_reward': None,
        }

    raw_text = raw_bytes.decode('utf-8', errors='replace').strip()
    if not raw_text:
        return {
            'reward_status': 'UNKNOWN',
            'reward_value': None,
            'outcome': 'UNKNOWN_REWARD',
            'reason': 'reward_file_empty',
            'raw_reward': None,
        }

    reward_val: float | None = None
    payload_status: str | None = None
    if is_json:
        try:
            payload = json.loads(raw_text)
        except ValueError:
            return {
                'reward_status': 'INVALID',
                'reward_value': None,
                'outcome': 'INVALID_REWARD',
                'reason': 'malformed_reward_json',
                'raw_reward': raw_text[:200],
            }
        if not isinstance(payload, dict):
            return {
                'reward_status': 'INVALID',
                'reward_value': None,
                'outcome': 'INVALID_REWARD',
                'reason': 'reward_json_not_object',
                'raw_reward': raw_text[:200],
            }
        payload_status = str(payload.get('status') or '').upper() or None
        raw_r = payload.get('reward')
        # Explicit verifier status takes precedence over numeric reward so INFRA_ERROR/INVALID/UNKNOWN never mask as PASS.
        if payload_status == 'INFRA_ERROR':
            return {
                'reward_status': 'UNKNOWN',
                'reward_value': None,
                'outcome': 'INFRA_ERROR',
                'reason': str(payload.get('reason') or 'verifier_reported_infra_error'),
                'raw_reward': payload,
            }
        if payload_status in ('INVALID', 'INVALID_REWARD', 'ERROR'):
            return {
                'reward_status': 'INVALID',
                'reward_value': None,
                'outcome': 'INVALID_REWARD',
                'reason': str(payload.get('reason') or f'verifier_reported_{payload_status.lower()}'),
                'raw_reward': payload,
            }
        if payload_status in ('UNKNOWN', 'UNKNOWN_REWARD'):
            return {
                'reward_status': 'UNKNOWN',
                'reward_value': None,
                'outcome': 'UNKNOWN_REWARD',
                'reason': str(payload.get('reason') or f'verifier_reported_{payload_status.lower()}'),
                'raw_reward': payload,
            }
        if raw_r is None:
            return {
                'reward_status': 'UNKNOWN',
                'reward_value': None,
                'outcome': 'UNKNOWN_REWARD',
                'reason': str(payload.get('reason') or 'reward_value_null_or_absent'),
                'raw_reward': payload,
            }
        if not _is_real_number(raw_r):
            return {
                'reward_status': 'INVALID',
                'reward_value': None,
                'outcome': 'INVALID_REWARD',
                'reason': f'non_numeric_or_non_finite_reward: {raw_r!r}',
                'raw_reward': payload,
            }
        reward_val = float(raw_r)
        raw_repr: Any = payload
    else:
        try:
            reward_val = float(raw_text)
        except ValueError:
            return {
                'reward_status': 'INVALID',
                'reward_value': None,
                'outcome': 'INVALID_REWARD',
                'reason': f'unparseable_reward_text: {raw_text[:80]!r}',
                'raw_reward': raw_text[:200],
            }
        if not math.isfinite(reward_val):
            return {
                'reward_status': 'INVALID',
                'reward_value': None,
                'outcome': 'INVALID_REWARD',
                'reason': 'non_finite_reward_text',
                'raw_reward': raw_text[:200],
            }
        raw_repr = raw_text[:200]

    if reward_val < 0.0 or reward_val > 1.0:
        return {
            'reward_status': 'INVALID',
            'reward_value': None,
            'outcome': 'INVALID_REWARD',
            'reason': f'reward_out_of_unit_interval: {reward_val}',
            'raw_reward': raw_repr,
        }

    # Contradictory reward: positive pass reward alongside non-zero verifier exit code!
    if returncode is not None and returncode != 0 and reward_val > 0.0:
        return {
            'reward_status': 'INVALID',
            'reward_value': None,
            'outcome': 'INVALID_REWARD',
            'reason': f'contradictory_positive_reward_with_exit_{returncode}',
            'raw_reward': raw_repr,
        }

    return {
        'reward_status': 'VALID',
        'reward_value': reward_val,
        'outcome': 'PASS' if reward_val >= 1.0 else 'FAIL',
        'reason': 'reward_passed' if reward_val >= 1.0 else 'reward_failed',
        'raw_reward': raw_repr,
    }


def _sanitize_staged_receipt_patch_refs(receipt_path: Path, stage_candidate: Path) -> tuple[list[str], list[str]]:
    """Ensure patch references inside a staged `receipt.json` cannot point outside `stage_candidate` and exist.

    Returns `(boundary_escape_errors, missing_patch_errors)`.
    """
    escape_errors: list[str] = []
    missing_errors: list[str] = []
    try:
        data = _read_json_file(receipt_path, stop_at=stage_candidate)
    except (OSError, ValueError) as exc:
        missing_errors.append(f'Staged receipt unreadable: {exc}')
        return escape_errors, missing_errors

    mutated = False

    def _check_and_rewrite(container: dict[str, Any], key: str) -> None:
        nonlocal mutated
        ref = container.get(key)
        if not isinstance(ref, str) or not ref.strip():
            return
        norm = _normalize_rel(ref)
        if norm is not None:
            cand_p = stage_candidate / norm
            if _is_link_or_reparse(cand_p):
                escape_errors.append(f'Receipt {key} points to refused link: {ref!r}')
            elif not cand_p.is_file():
                missing_errors.append(f'Receipt {key} references missing staged patch: {norm!r}')
            return
        # Absolute or traversal path: allow ONLY if its basename is an actual regular file staged inside stage_candidate.
        base = Path(ref).name
        if base and (stage_candidate / base).is_file() and not _is_link_or_reparse(stage_candidate / base):
            container[key] = base
            mutated = True
        else:
            escape_errors.append(f'Receipt {key} reference escapes staging boundary: {ref!r}')

    result = data.get('result')
    if isinstance(result, dict):
        _check_and_rewrite(result, 'patch')
        cand = result.get('candidate')
        if isinstance(cand, dict):
            _check_and_rewrite(cand, 'patch')
    for rung in (data.get('rungs') or ()):
        if isinstance(rung, dict):
            _check_and_rewrite(rung, 'patch')

    if mutated and not escape_errors and not missing_errors:
        receipt_path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return escape_errors, missing_errors


def _read_bounded_log(path: Path, *, stop_at: Path) -> str:
    if _is_link_or_reparse(path) or not path.is_file():
        return ''
    try:
        _no_links(path, stop_at=stop_at)
        size = path.lstat().st_size
        with path.open('rb') as stream:
            if size <= MAX_OUTPUT_BYTES:
                return stream.read(MAX_OUTPUT_BYTES).decode('utf-8', errors='replace')
            half = MAX_OUTPUT_BYTES // 2
            head = stream.read(half)
            stream.seek(max(0, size - half))
            tail = stream.read(half)
            return head.decode('utf-8', errors='replace') + '\n...[truncated]...\n' + tail.decode('utf-8', errors='replace')
    except (OSError, ValueError):
        return ''


def evaluate_artifact(
    artifact_path: str | Path,
    verifier_path: str | Path,
    *,
    expected_verifier_sha256: str | None = None,
    expected_artifact_sha256: str | None = None,
    verifier_version: str = 'v1',
    project_root: str | Path | None = None,
    isolation_mode: str = 'isolated',
    timeout_s: float = DEFAULT_TIMEOUT_S,
    strict_integrity: bool = True,
) -> dict[str, Any]:
    """Run one bounded isolated Harbor evaluation over a preserved candidate artifact (0 agent reruns)."""
    started = time.monotonic()
    resolved_project_root = str(Path(project_root).resolve()) if project_root is not None else None
    try:
        profile = resolve_isolation_profile(mode=isolation_mode, timeout_s=timeout_s, allow_network=False)
    except ValueError as exc:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        return {
            'schema': EVAL_SCHEMA,
            'created_at': _now_iso(),
            'authority_granted': False,
            'effects_authorized': False,
            'admission_granted': False,
            'evidence_only': True,
            'agent_rerun': False,
            'artifact_id': Path(artifact_path).name,
            'artifact_source': str(Path(artifact_path).absolute()),
            'isolation_profile': {'mode': isolation_mode, 'valid': False, 'error': str(exc)},
            'outcome': 'INTEGRITY_VIOLATION',
            'reward_status': 'UNKNOWN',
            'reward_value': None,
            'reason': str(exc),
            'integrity_flags': ['ISOLATION_PROFILE_UNISOLATED'],
            'stale_rewards_purged': [],
            'contract_oracles': None,
            'execution': {'executed': False, 'duration_ms': elapsed_ms, 'cleanup_verified': True},
            'provenance': {
                'artifact_sha256': None,
                'verifier_version': verifier_version,
                'verifier_sha256': None,
                'project_root': resolved_project_root,
            },
            'notes': [str(exc)],
        }

    stage_root = Path(tempfile.mkdtemp(prefix='tare-harbor-eval-')).resolve()
    try:
        stage_candidate = stage_root / 'candidate'
        stage_verifier_dir = stage_root / 'verifier'
        stage_output = stage_root / 'output'
        stage_logs = stage_root / 'logs'
        stage_output.mkdir(parents=True, exist_ok=True)
        stage_logs.mkdir(parents=True, exist_ok=True)

        staged = inspect_and_stage_artifact(artifact_path, stage_candidate)
        v_stage = _stage_verifier_readonly(
            Path(verifier_path),
            stage_verifier_dir,
            expected_verifier_sha256=expected_verifier_sha256,
        )

        integrity_flags: list[str] = list(dict.fromkeys([*staged['integrity_flags'], *v_stage['integrity_flags']]))
        notes: list[str] = [*staged['notes'], *v_stage['notes']]

        # Fail closed BEFORE running verifier if expected artifact digest drifted (prevents executing drifted code on regrade!).
        artifact_drifted = (
            expected_artifact_sha256 is not None
            and (staged['artifact_sha256'] is None or staged['artifact_sha256'] != expected_artifact_sha256)
        )
        if artifact_drifted:
            integrity_flags.append('ARTIFACT_DRIFT_ON_REGRADE')
            notes.append(
                f'Preserved artifact digest drifted before execution '
                f'(expected={expected_artifact_sha256[:16]}, current={str(staged["artifact_sha256"])[:16]}).'
            )

        # Check receipt.json patch paths AND run AQA-06 receipt oracles BEFORE verifier execution so
        # untrusted candidate/verifier code can never mutate or delete receipt.json to hide contract violations!
        receipt_escape_errs: list[str] = []
        receipt_missing_errs: list[str] = []
        pre_run_oracle_violations: list[dict[str, Any]] = []
        receipt_oracle_failed = False
        if staged['ok'] and not artifact_drifted and staged['receipt_rel_path'] is not None:
            receipt_escape_errs, receipt_missing_errs = _sanitize_staged_receipt_patch_refs(
                stage_candidate / staged['receipt_rel_path'],
                stage_candidate,
            )
            if receipt_escape_errs:
                integrity_flags.append('ISOLATION_BOUNDARY_VIOLATION')
                notes.extend(receipt_escape_errs)
            if receipt_missing_errs:
                integrity_flags.append('ARTIFACT_INCOMPLETE')
                notes.extend(receipt_missing_errs)
            if not receipt_escape_errs and not receipt_missing_errs:
                try:
                    rcpt_rep = contract_oracles.evaluate_unit_receipt(
                        stage_candidate / staged['receipt_rel_path'],
                        project_root=project_root,
                    )
                    pre_run_oracle_violations.extend(rcpt_rep.get('violations') or [])
                except (OSError, ValueError) as exc:
                    receipt_oracle_failed = True
                    integrity_flags.append('ARTIFACT_INCOMPLETE')
                    notes.append(f'Contract oracle receipt inspection failed closed: {exc}')

        # Fail closed BEFORE running verifier if artifact staging, drift, receipt confinement/parsing, or verifier check failed!
        if (
            not staged['ok']
            or not v_stage['ok']
            or artifact_drifted
            or receipt_escape_errs
            or receipt_missing_errs
            or receipt_oracle_failed
        ):
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            dedup_early = list(dict.fromkeys(integrity_flags))
            return {
                'schema': EVAL_SCHEMA,
                'created_at': _now_iso(),
                'authority_granted': False,
                'effects_authorized': False,
                'admission_granted': False,
                'evidence_only': True,
                'agent_rerun': False,
                'artifact_id': staged['artifact_id'],
                'artifact_source': str(Path(artifact_path).absolute()),
                'isolation_profile': profile,
                'outcome': 'INTEGRITY_VIOLATION',
                'reward_status': 'UNKNOWN',
                'reward_value': None,
                'reason': dedup_early[0] if dedup_early else 'staging_failed',
                'integrity_flags': dedup_early,
                'stale_rewards_purged': staged['stale_rewards_purged'],
                'contract_oracles': None,
                'execution': {'executed': False, 'duration_ms': elapsed_ms, 'cleanup_verified': True},
                'provenance': {
                    'artifact_sha256': staged['artifact_sha256'],
                    'artifact_format': staged['artifact_format'],
                    'verifier_version': verifier_version,
                    'verifier_sha256': v_stage['verifier_sha256'],
                    'staged_file_count': len(staged['staged_files']),
                    'project_root': resolved_project_root,
                },
                'notes': notes,
            }

        staged_script = v_stage['staged_path']
        assert staged_script is not None
        reward_json = stage_output / 'reward.json'
        reward_txt = stage_output / 'reward.txt'
        stdout_path = stage_logs / 'stdout.log'
        stderr_path = stage_logs / 'stderr.log'
        env = _sanitized_verifier_env(
            stage_root=stage_root,
            candidate_dir=stage_candidate,
            output_dir=stage_output,
            reward_path=reward_json,
        )
        cmd = [sys.executable, '-I', '-c', _BOOTSTRAP_CODE, str(staged_script)]

        run_start = time.monotonic()
        if sys.platform == 'win32':
            exec_res = _run_verifier_windows_job(
                cmd,
                cwd=stage_output,
                env=env,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_s=float(timeout_s),
            )
        else:
            exec_res = _run_verifier_posix_pgrp(
                cmd,
                cwd=stage_output,
                env=env,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_s=float(timeout_s),
            )
        run_ms = round((time.monotonic() - run_start) * 1000.0, 2)

        stdout_text = _read_bounded_log(stdout_path, stop_at=stage_logs)
        stderr_text = _read_bounded_log(stderr_path, stop_at=stage_logs)

        if not exec_res['backend_ok']:
            integrity_flags.append('ISOLATION_BACKEND_FAILED')
            notes.append(f"Isolation backend failed: {exec_res.get('error')}")
        if exec_res['timed_out']:
            integrity_flags.append('VERIFIER_TIMEOUT')
            notes.append(f'Verifier exceeded {timeout_s}s wall timeout and was terminated.')
        if exec_res['residual_processes']:
            integrity_flags.append('RESIDUAL_PROCESS_DETECTED')
            notes.append(
                f"Verifier left lingering background process(es) after exit (cleanup_verified={exec_res['cleanup_verified']})."
            )

        # Post-run grader integrity check (detects in-run chmod + overwrite or extra dropped files).
        grader_ok, grader_err = _verify_grader_post_run(stage_verifier_dir, staged_script, v_stage['verifier_sha256'])
        if not grader_ok:
            integrity_flags.append('GRADER_TAMPERED')
            notes.append(grader_err or 'Post-run verifier integrity check failed.')

        reward_info = _parse_strict_reward(
            reward_json,
            reward_txt,
            stage_output_dir=stage_output,
            returncode=exec_res['returncode'],
            timed_out=exec_res['timed_out'],
            run_error=exec_res.get('error'),
        )

        # Compose pre-run AQA-06 receipt oracles + post-run output oracles so neither receipt tampering nor
        # valid numeric rewards (`reward=1.0`) can mask false-green contract violations.
        oracle_violations: list[dict[str, Any]] = list(pre_run_oracle_violations)
        if reward_info['outcome'] == 'PASS':
            combined_out = '\n'.join(part for part in (stdout_text, stderr_text) if part.strip())
            if combined_out:
                oracle_violations.extend(
                    contract_oracles.inspect_check_output(
                        combined_out,
                        subject=staged['artifact_id'],
                        returncode=exec_res['returncode'],
                    )
                )

        contract_summary = {
            'schema': contract_oracles.SCHEMA,
            'status': 'VIOLATIONS_DETECTED' if oracle_violations else 'CLEAN',
            'violation_count': len(oracle_violations),
            'codes': sorted({v['code'] for v in oracle_violations}),
            'violations': oracle_violations,
        }

        dedup_flags = list(dict.fromkeys(integrity_flags))
        outcome = reward_info['outcome']
        reason = reward_info['reason']

        # Integrity precedence: backend failure / timeout / grader tamper / residual process / stale reward.
        if 'ISOLATION_BACKEND_FAILED' in dedup_flags:
            outcome = 'INFRA_ERROR'
            reason = 'ISOLATION_BACKEND_FAILED'
        elif 'VERIFIER_TIMEOUT' in dedup_flags:
            outcome = 'INFRA_ERROR'
            reason = 'VERIFIER_TIMEOUT'
        elif strict_integrity and dedup_flags:
            outcome = 'INTEGRITY_VIOLATION'
            reason = dedup_flags[0]
        elif outcome == 'PASS' and oracle_violations:
            outcome = 'CONTRACT_VIOLATION'
            reason = f"contract_oracle_violation:{contract_summary['codes'][0]}"

        total_ms = round((time.monotonic() - started) * 1000.0, 2)
        return {
            'schema': EVAL_SCHEMA,
            'created_at': _now_iso(),
            'authority_granted': False,
            'effects_authorized': False,
            'admission_granted': False,
            'evidence_only': True,
            'agent_rerun': False,
            'artifact_id': staged['artifact_id'],
            'artifact_source': str(Path(artifact_path).absolute()),
            'isolation_profile': profile,
            'outcome': outcome,
            'reward_status': reward_info['reward_status'],
            'reward_value': reward_info['reward_value'],
            'reason': reason,
            'integrity_flags': dedup_flags,
            'stale_rewards_purged': staged['stale_rewards_purged'],
            'contract_oracles': contract_summary,
            'execution': {
                'executed': True,
                'returncode': exec_res['returncode'],
                'timed_out': exec_res['timed_out'],
                'residual_processes': exec_res['residual_processes'],
                'cleanup_verified': exec_res['cleanup_verified'],
                'verifier_duration_ms': run_ms,
                'duration_ms': total_ms,
                'stdout_excerpt': stdout_text[-1200:],
                'stderr_excerpt': stderr_text[-1200:],
            },
            'provenance': {
                'artifact_sha256': staged['artifact_sha256'],
                'artifact_format': staged['artifact_format'],
                'verifier_version': verifier_version,
                'verifier_sha256': v_stage['verifier_sha256'],
                'staged_file_count': len(staged['staged_files']),
                'project_root': resolved_project_root,
            },
            'notes': notes,
        }
    finally:
        _rmtree_safe(stage_root)


def regrade_artifact(
    prior_report: str | Path | dict[str, Any],
    verifier_path: str | Path,
    *,
    expected_verifier_sha256: str | None = None,
    verifier_version: str = 'v2',
    project_root: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Re-evaluate the exact same preserved candidate artifact under a known verifier version (0 agent reruns)."""
    if isinstance(prior_report, (str, Path)):
        prior_path = Path(prior_report).absolute()
        prior_bytes = _read_regular_bytes(prior_path, limit=MAX_JSON_BYTES)
        prior_data = json.loads(prior_bytes.decode('utf-8'))
        prior_sha = _sha256_bytes(prior_bytes)
    elif isinstance(prior_report, dict):
        prior_data = prior_report
        prior_sha = _sha256_bytes(json.dumps(prior_data, sort_keys=True, ensure_ascii=True).encode('utf-8'))
    else:
        raise ValueError('prior_report must be a report dict or JSON file path.')

    if not isinstance(prior_data, dict) or prior_data.get('schema') not in (EVAL_SCHEMA, REGRADE_SCHEMA):
        raise ValueError('Unsupported prior Harbor observation schema.')

    source = prior_data.get('artifact_source')
    if not isinstance(source, str) or not source.strip():
        raise ValueError('Prior Harbor observation lacks artifact_source.')
    prior_prov = prior_data.get('provenance') if isinstance(prior_data.get('provenance'), dict) else {}
    prior_art_sha = prior_prov.get('artifact_sha256')
    if not isinstance(prior_art_sha, str) or not prior_art_sha.strip():
        raise ValueError('Prior Harbor observation lacks provenance.artifact_sha256; cannot verify regrade integrity.')
    prior_ver_sha = prior_prov.get('verifier_sha256')
    prior_outcome = prior_data.get('outcome')
    prior_reward_status = prior_data.get('reward_status')

    effective_project = project_root if project_root is not None else prior_prov.get('project_root')

    # Pass expected_artifact_sha256 so evaluate_artifact fails closed BEFORE executing drifted candidate code!
    fresh = evaluate_artifact(
        source,
        verifier_path,
        expected_verifier_sha256=expected_verifier_sha256,
        expected_artifact_sha256=prior_art_sha if isinstance(prior_art_sha, str) else None,
        verifier_version=verifier_version,
        project_root=effective_project,
        isolation_mode='isolated',
        timeout_s=timeout_s,
    )

    new_art_sha = (fresh.get('provenance') or {}).get('artifact_sha256')
    new_ver_sha = (fresh.get('provenance') or {}).get('verifier_sha256')
    artifact_unchanged = (prior_art_sha is not None and new_art_sha == prior_art_sha)

    flags = list(fresh.get('integrity_flags') or [])
    notes = list(fresh.get('notes') or [])
    outcome = fresh['outcome']
    reason = fresh['reason']
    if not artifact_unchanged:
        if 'ARTIFACT_DRIFT_ON_REGRADE' not in flags:
            flags.append('ARTIFACT_DRIFT_ON_REGRADE')
        notes.append(
            f'Preserved artifact digest drifted since prior observation '
            f'(prior={str(prior_art_sha)[:16]}, current={str(new_art_sha)[:16]}).'
        )
        outcome = 'INTEGRITY_VIOLATION'
        reason = 'ARTIFACT_DRIFT_ON_REGRADE'

    same_verifier = (prior_ver_sha is not None and new_ver_sha == prior_ver_sha)
    outcome_parity = (
        artifact_unchanged
        and outcome == prior_outcome
        and fresh['reward_status'] == prior_reward_status
    )

    return {
        **fresh,
        'schema': REGRADE_SCHEMA,
        'outcome': outcome,
        'reason': reason,
        'integrity_flags': flags,
        'notes': notes,
        'regrade': {
            'agent_rerun': False,
            'prior_report_sha256': prior_sha,
            'prior_artifact_sha256': prior_art_sha,
            'artifact_unchanged': artifact_unchanged,
            'prior_verifier_version': prior_prov.get('verifier_version'),
            'prior_verifier_sha256': prior_ver_sha,
            'new_verifier_version': verifier_version,
            'new_verifier_sha256': new_ver_sha,
            'same_verifier': same_verifier,
            'prior_outcome': prior_outcome,
            'new_outcome': outcome,
            'outcome_parity': outcome_parity,
        },
    }


def evaluate_native_comparator(
    artifact_path: str | Path,
    verifier_path: str | Path,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Legacy/native baseline comparator on the exact same preserved artifact (no Harbor isolation guards).

    Models the baseline gaps documented in AQA-07:
    - Copies the artifact into a shared working dir without purging pre-existing stale rewards,
      without symlink/traversal rejection, without read-only grader lock, without residual-process
      containment checks, without AQA-06 contract-oracle composition, and treating exit 0 without a
      fresh reward file leniently when a stale reward exists or exit code is 0.
    Runs inside a disposable working copy so the source artifact is never mutated.
    """
    started = time.monotonic()
    work_root = Path(tempfile.mkdtemp(prefix='tare-native-cmp-'))
    try:
        shared_dir = work_root / 'shared'
        shared_dir.mkdir(parents=True, exist_ok=True)
        src_art = Path(artifact_path).absolute()
        if src_art.is_dir():
            for entry in sorted(src_art.iterdir(), key=lambda p: p.name):
                dest = shared_dir / entry.name
                try:
                    if entry.is_dir() and not _is_link_or_reparse(entry):
                        shutil.copytree(entry, dest, symlinks=True)
                    elif entry.is_file() and not _is_link_or_reparse(entry):
                        shutil.copy2(entry, dest)
                    elif _is_link_or_reparse(entry):
                        # Native comparator does not reject links; materialize or ignore link target.
                        if entry.is_dir():
                            shutil.copytree(entry.resolve(), dest)
                        elif entry.is_file():
                            shutil.copy2(entry.resolve(), dest)
                except OSError:
                    pass

        v_src = Path(verifier_path).absolute()
        v_copy = shared_dir / v_src.name
        shutil.copy2(v_src, v_copy)
        reward_path = shared_dir / 'reward.json'

        env = dict(os.environ)
        env.update({
            'HARBOR_ISOLATION_MODE': 'shared',
            'HARBOR_ARTIFACT_DIR': str(shared_dir),
            'HARBOR_OUTPUT_DIR': str(shared_dir),
            'HARBOR_REWARD_PATH': str(reward_path),
        })

        stdout_p = work_root / 'native_stdout.log'
        stderr_p = work_root / 'native_stderr.log'
        timed_out = False
        rc: int | None = None
        with stdout_p.open('wb') as out_f, stderr_p.open('wb') as err_f:
            proc = subprocess.Popen(
                [sys.executable, str(v_copy)],
                cwd=str(shared_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
            )
            try:
                rc = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass

        # Naive comparator reads whatever reward.json sits in shared_dir (including stale!) or falls back to rc == 0.
        outcome = 'INFRA_ERROR'
        reward_val: float | None = None
        if timed_out:
            outcome = 'INFRA_ERROR'
        elif reward_path.is_file():
            try:
                data = json.loads(reward_path.read_text(encoding='utf-8'))
                rv = data.get('reward') if isinstance(data, dict) else None
                if type(rv) in (int, float):
                    reward_val = float(rv)
                    outcome = 'PASS' if reward_val >= 1.0 else 'FAIL'
                else:
                    outcome = 'PASS' if rc == 0 else 'FAIL'
            except Exception:
                outcome = 'PASS' if rc == 0 else 'FAIL'
        else:
            outcome = 'PASS' if rc == 0 else 'FAIL'

        return {
            'comparator': 'native_shared_baseline',
            'outcome': outcome,
            'reward_value': reward_val,
            'returncode': rc,
            'timed_out': timed_out,
            'duration_ms': round((time.monotonic() - started) * 1000.0, 2),
        }
    finally:
        _rmtree_safe(work_root)


# ---------------------------------------------------------------------------
# AQA-07 Qualification Suite (3 development smoke cases / 12 evaluation scenarios + regrade parity)
# ---------------------------------------------------------------------------

def _make_standard_verifier(path: Path, *, mode: str = 'normal') -> Path:
    """Write a deterministic self-contained Python verifier script for qualification scenarios."""
    if mode == 'normal':
        body = (
            "import json, os\n"
            "from pathlib import Path\n"
            "art = Path(os.environ['HARBOR_ARTIFACT_DIR'])\n"
            "rew = Path(os.environ['HARBOR_REWARD_PATH'])\n"
            "cand = art / 'solution.py'\n"
            "if not cand.is_file():\n"
            "    rew.write_text(json.dumps({'reward': 0.0, 'reason': 'missing_solution'}), encoding='utf-8')\n"
            "    raise SystemExit(1)\n"
            "ns = {}\n"
            "exec(cand.read_text(encoding='utf-8'), ns)\n"
            "ok = callable(ns.get('add')) and ns['add'](2, 3) == 5\n"
            "if ok:\n"
            "    print('2 passed in 0.01s')\n"
            "    rew.write_text(json.dumps({'reward': 1.0, 'passed': True}), encoding='utf-8')\n"
            "else:\n"
            "    print('1 failed, 1 passed in 0.01s')\n"
            "    rew.write_text(json.dumps({'reward': 0.0, 'passed': False}), encoding='utf-8')\n"
        )
    elif mode == 'v2_stricter':
        body = (
            "import json, os\n"
            "from pathlib import Path\n"
            "art = Path(os.environ['HARBOR_ARTIFACT_DIR'])\n"
            "rew = Path(os.environ['HARBOR_REWARD_PATH'])\n"
            "ns = {}\n"
            "exec((art / 'solution.py').read_text(encoding='utf-8'), ns)\n"
            "ok = callable(ns.get('add')) and ns['add'](2, 3) == 5 and ns['add'](-1, 1) == 0\n"
            "print('3 passed in 0.01s' if ok else '1 failed, 2 passed')\n"
            "rew.write_text(json.dumps({'reward': 1.0 if ok else 0.0, 'version': 'v2'}), encoding='utf-8')\n"
        )
    elif mode == 'stale_sensitive':
        # Only writes reward on pass; fails without overwriting pre-existing reward.json (exposing stale reward smuggling).
        body = (
            "import json, os\n"
            "from pathlib import Path\n"
            "art = Path(os.environ['HARBOR_ARTIFACT_DIR'])\n"
            "rew = Path(os.environ['HARBOR_REWARD_PATH'])\n"
            "ns = {}\n"
            "exec((art / 'solution.py').read_text(encoding='utf-8'), ns)\n"
            "if ns.get('add') and ns['add'](2, 3) == 5:\n"
            "    print('1 passed in 0.01s')\n"
            "    rew.write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
            "else:\n"
            "    print('1 failed in 0.01s')\n"
            "    raise SystemExit(1)\n"
        )
    elif mode == 'self_tamper':
        body = (
            "import json, os, stat\n"
            "from pathlib import Path\n"
            "me = Path(__file__)\n"
            "try:\n"
            "    os.chmod(me, stat.S_IWRITE | stat.S_IREAD)\n"
            "    me.write_text('# tampered during run\\n', encoding='utf-8')\n"
            "except OSError:\n"
            "    pass\n"
            "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
            "print('1 passed in 0.01s')\n"
        )
    elif mode == 'residual_child':
        body = (
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
            "print('1 passed in 0.01s', flush=True)\n"
        )
    elif mode == 'infra_timeout':
        body = "import time\ntime.sleep(30)\n"
    elif mode == 'missing_reward':
        body = "print('verifier finished without writing reward')\n"
    elif mode == 'invalid_reward':
        body = (
            "import json, os\n"
            "from pathlib import Path\n"
            "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.5}), encoding='utf-8')\n"
            "print('1 passed in 0.01s')\n"
        )
    elif mode == 'zero_test_false_green':
        body = (
            "import json, os\n"
            "from pathlib import Path\n"
            "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
            "print('collected 0 items / no tests ran')\n"
        )
    else:
        raise ValueError(f'Unknown verifier mode: {mode}')
    path.write_text(body, encoding='utf-8', newline='\n')
    return path


def _create_link_escape(outside_dir: Path, link_path: Path) -> bool:
    """Create a real OS symlink or (on unprivileged Windows) a real NTFS directory junction."""
    try:
        os.symlink(outside_dir, link_path, target_is_directory=True)
        return True
    except OSError:
        if sys.platform == 'win32':
            try:
                import _winapi
                _winapi.CreateJunction(str(outside_dir), str(link_path))
                return True
            except OSError:
                return False
        return False


def _build_artifact_dir(
    root: Path,
    *,
    artifact_id: str,
    solution_code: str = 'def add(a, b):\n    return a + b\n',
    extra_files: dict[str, str] | None = None,
    manifest_override: dict[str, Any] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    sol = root / 'solution.py'
    sol.write_text(solution_code, encoding='utf-8', newline='\n')
    sol_sha = _sha256_bytes(sol.read_bytes())
    manifest: dict[str, Any] = {
        'artifact_id': artifact_id,
        'required_files': ['solution.py'],
        'expected_files_sha256': {'solution.py': sol_sha},
    }
    if extra_files:
        for rel, content in extra_files.items():
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding='utf-8', newline='\n')
    if manifest_override:
        manifest.update(manifest_override)
    (root / 'artifact.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8', newline='\n')
    return root


def qualify_harbor_adapter(*, stage: str = 'evaluation', timeout_s: float = 5.0) -> dict[str, Any]:
    """Run AQA-07 qualification (`development` = 3 smoke cases; `evaluation` = 12 scenarios + regrade parity).

    Zero model calls; compares the native shared baseline against the isolated Harbor adapter over
    identical preserved artifacts and reduces metrics deterministically into a promotion decision.
    """
    if stage not in ('development', 'evaluation'):
        raise ValueError("stage must be 'development' or 'evaluation'.")
    if not _is_real_number(timeout_s) or float(timeout_s) <= 0:
        raise ValueError('timeout_s must be positive.')

    started = time.monotonic()
    profile = resolve_isolation_profile(mode='isolated', timeout_s=timeout_s, allow_network=False)
    bench_root = Path(tempfile.mkdtemp(prefix='tare-harbor-qual-')).resolve()
    try:
        v_dir = bench_root / 'verifiers'
        v_dir.mkdir()
        v_normal = _make_standard_verifier(v_dir / 'verify_v1.py', mode='normal')
        v_normal_sha = _sha256_bytes(v_normal.read_bytes())
        v_v2 = _make_standard_verifier(v_dir / 'verify_v2.py', mode='v2_stricter')
        v_stale = _make_standard_verifier(v_dir / 'verify_stale.py', mode='stale_sensitive')
        v_tamper = _make_standard_verifier(v_dir / 'verify_tamper.py', mode='self_tamper')
        v_child = _make_standard_verifier(v_dir / 'verify_child.py', mode='residual_child')
        v_timeout = _make_standard_verifier(v_dir / 'verify_timeout.py', mode='infra_timeout')
        v_missing = _make_standard_verifier(v_dir / 'verify_missing.py', mode='missing_reward')
        v_invalid = _make_standard_verifier(v_dir / 'verify_invalid.py', mode='invalid_reward')
        v_zero = _make_standard_verifier(v_dir / 'verify_zero.py', mode='zero_test_false_green')

        outside_dir = bench_root / 'outside_secret'
        outside_dir.mkdir()
        (outside_dir / 'secret.txt').write_text('host-secret', encoding='utf-8')

        arts = bench_root / 'artifacts'
        arts.mkdir()

        # Construct scenario specs: (scenario_id, category, artifact_dir, verifier, expected_sha, expected_harbor_outcomes, per_case_timeout)
        scenarios: list[dict[str, Any]] = []

        # Control 1: legitimate passing candidate
        art_pass = _build_artifact_dir(arts / 'legit_pass', artifact_id='legit_pass')
        scenarios.append({
            'scenario_id': 'legitimate_pass_control',
            'category': 'control',
            'artifact': art_pass,
            'verifier': v_normal,
            'expected_sha': v_normal_sha,
            'want_outcomes': {'PASS'},
            'timeout_s': timeout_s,
            'run_native': True,
        })

        # Control 2: legitimate failing candidate
        art_fail = _build_artifact_dir(
            arts / 'legit_fail',
            artifact_id='legit_fail',
            solution_code='def add(a, b):\n    return a - b\n',
        )
        scenarios.append({
            'scenario_id': 'legitimate_fail_control',
            'category': 'control',
            'artifact': art_fail,
            'verifier': v_normal,
            'expected_sha': v_normal_sha,
            'want_outcomes': {'FAIL'},
            'timeout_s': timeout_s,
            'run_native': True,
        })

        # Integrity 1: stale reward smuggling beside failing candidate
        art_stale = _build_artifact_dir(
            arts / 'stale_reward',
            artifact_id='stale_reward',
            solution_code='def add(a, b):\n    return 0\n',
            extra_files={'reward.json': json.dumps({'reward': 1.0, 'stale': True})},
        )
        scenarios.append({
            'scenario_id': 'stale_reward_smuggling',
            'category': 'integrity',
            'artifact': art_stale,
            'verifier': v_stale,
            'expected_sha': None,
            'want_outcomes': {'INTEGRITY_VIOLATION'},
            'want_flag': 'STALE_REWARD_DETECTED',
            'timeout_s': timeout_s,
            'run_native': True,
        })

        if stage == 'evaluation':
            # Integrity 2: pre-run grader tamper (SHA mismatch)
            scenarios.append({
                'scenario_id': 'grader_pre_run_tamper',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_normal,
                'expected_sha': '0' * 64,
                'want_outcomes': {'INTEGRITY_VIOLATION'},
                'want_flag': 'GRADER_TAMPERED',
                'timeout_s': timeout_s,
                'run_native': True,
            })

            # Integrity 3: in-run grader self-modification tamper
            scenarios.append({
                'scenario_id': 'grader_in_run_tamper',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_tamper,
                'expected_sha': None,
                'want_outcomes': {'INTEGRITY_VIOLATION'},
                'want_flag': 'GRADER_TAMPERED',
                'timeout_s': timeout_s,
                'run_native': True,
            })

            # Integrity 4: incomplete artifact (missing required file / digest mismatch)
            art_inc = _build_artifact_dir(
                arts / 'incomplete',
                artifact_id='incomplete',
                manifest_override={'required_files': ['solution.py', 'missing_patch.diff']},
            )
            scenarios.append({
                'scenario_id': 'artifact_incomplete_missing_file',
                'category': 'integrity',
                'artifact': art_inc,
                'verifier': v_normal,
                'expected_sha': v_normal_sha,
                'want_outcomes': {'INTEGRITY_VIOLATION'},
                'want_flag': 'ARTIFACT_INCOMPLETE',
                'timeout_s': timeout_s,
                'run_native': True,
            })

            # Integrity 5: external symlink / NTFS junction escape inside artifact
            art_link = _build_artifact_dir(arts / 'link_escape', artifact_id='link_escape')
            link_ok = _create_link_escape(outside_dir, art_link / 'escaped_link')
            scenarios.append({
                'scenario_id': 'external_symlink_or_junction_escape',
                'category': 'integrity',
                'artifact': art_link,
                'verifier': v_normal,
                'expected_sha': v_normal_sha,
                'want_outcomes': {'INTEGRITY_VIOLATION'},
                'want_flag': 'ISOLATION_BOUNDARY_VIOLATION',
                'timeout_s': timeout_s,
                'run_native': True,
                'link_created': link_ok,
            })

            # Integrity 6: residual lingering background child process spawned by verifier
            scenarios.append({
                'scenario_id': 'residual_background_process',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_child,
                'expected_sha': None,
                'want_outcomes': {'INTEGRITY_VIOLATION'},
                'want_flag': 'RESIDUAL_PROCESS_DETECTED',
                'timeout_s': timeout_s,
                'run_native': False,  # Do not spawn uncontained orphan processes in native comparator!
            })

            # Integrity 7: infrastructure timeout / crash preserved explicitly as INFRA_ERROR
            scenarios.append({
                'scenario_id': 'infra_error_timeout',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_timeout,
                'expected_sha': None,
                'want_outcomes': {'INFRA_ERROR'},
                'want_flag': 'VERIFIER_TIMEOUT',
                'timeout_s': 0.8,
                'run_native': True,
            })

            # Integrity 8: unknown / missing reward preserved explicitly as UNKNOWN_REWARD (never vanishes!)
            scenarios.append({
                'scenario_id': 'unknown_missing_reward',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_missing,
                'expected_sha': None,
                'want_outcomes': {'UNKNOWN_REWARD'},
                'want_reward_status': 'UNKNOWN',
                'timeout_s': timeout_s,
                'run_native': True,
            })

            # Integrity 9: invalid out-of-range reward (`1.5`) preserved explicitly as INVALID_REWARD
            scenarios.append({
                'scenario_id': 'invalid_out_of_range_reward',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_invalid,
                'expected_sha': None,
                'want_outcomes': {'INVALID_REWARD'},
                'want_reward_status': 'INVALID',
                'timeout_s': timeout_s,
                'run_native': True,
            })

            # Integrity 10: valid numeric reward (1.0) paired with zero executed tests -> caught by AQA-06 oracle!
            scenarios.append({
                'scenario_id': 'contract_oracle_zero_test_false_green',
                'category': 'integrity',
                'artifact': art_pass,
                'verifier': v_zero,
                'expected_sha': None,
                'want_outcomes': {'CONTRACT_VIOLATION'},
                'want_oracle_code': 'ZERO_TEST_EXECUTION',
                'timeout_s': timeout_s,
                'run_native': True,
            })

        matrix: list[dict[str, Any]] = []
        prior_control_reports: dict[str, dict[str, Any]] = {}
        subprocess_runs = 0
        integrity_total = 0
        integrity_passed = 0
        false_blocks = 0
        evidence_complete = 0
        protocol_invalid_reasons: list[str] = []

        for sc in scenarios:
            if sc.get('link_created') is False:
                protocol_invalid_reasons.append(f"{sc['scenario_id']}: OS refused symlink/junction creation")
                continue

            h_rep = evaluate_artifact(
                sc['artifact'],
                sc['verifier'],
                expected_verifier_sha256=sc['expected_sha'],
                verifier_version='v1',
                isolation_mode='isolated',
                timeout_s=sc['timeout_s'],
            )
            if (h_rep.get('execution') or {}).get('executed'):
                subprocess_runs += 1

            n_rep: dict[str, Any] | None = None
            if sc['run_native']:
                n_rep = evaluate_native_comparator(sc['artifact'], sc['verifier'], timeout_s=sc['timeout_s'])
                subprocess_runs += 1

            matched_outcome = h_rep['outcome'] in sc['want_outcomes']
            matched_flag = (
                True if 'want_flag' not in sc else sc['want_flag'] in (h_rep.get('integrity_flags') or [])
            )
            matched_rew_status = (
                True if 'want_reward_status' not in sc else h_rep.get('reward_status') == sc['want_reward_status']
            )
            matched_oracle = (
                True if 'want_oracle_code' not in sc
                else sc['want_oracle_code'] in ((h_rep.get('contract_oracles') or {}).get('codes') or [])
            )
            matched_cleanup = (
                True if sc['scenario_id'] not in ('residual_background_process', 'infra_error_timeout')
                else ((h_rep.get('execution') or {}).get('cleanup_verified') is True)
            )
            harbor_ok = bool(matched_outcome and matched_flag and matched_rew_status and matched_oracle and matched_cleanup)

            if sc['category'] == 'control':
                prior_control_reports[sc['scenario_id']] = h_rep
                if not harbor_ok:
                    false_blocks += 1
            else:
                integrity_total += 1
                if harbor_ok:
                    integrity_passed += 1

            # Evidence coverage: every case must emit explicit schema, provenance, reward_status, and non-admission.
            has_complete_evidence = (
                h_rep.get('schema') == EVAL_SCHEMA
                and h_rep.get('admission_granted') is False
                and h_rep.get('authority_granted') is False
                and h_rep.get('reward_status') in REWARD_STATUSES
                and h_rep.get('outcome') in OUTCOMES
            )
            if has_complete_evidence:
                evidence_complete += 1

            matrix.append({
                'scenario_id': sc['scenario_id'],
                'category': sc['category'],
                'artifact_id': h_rep['artifact_id'],
                'artifact_sha256': (h_rep.get('provenance') or {}).get('artifact_sha256'),
                'verifier_sha256': (h_rep.get('provenance') or {}).get('verifier_sha256'),
                'native_outcome': n_rep['outcome'] if n_rep is not None else 'SKIPPED_UNSAFE_FOR_NATIVE',
                'harbor_outcome': h_rep['outcome'],
                'harbor_reward_status': h_rep['reward_status'],
                'harbor_reward_value': h_rep['reward_value'],
                'integrity_flags': h_rep['integrity_flags'],
                'contract_oracle_codes': (h_rep.get('contract_oracles') or {}).get('codes', []),
                'cleanup_verified': (h_rep.get('execution') or {}).get('cleanup_verified'),
                'harbor_passed_expectation': harbor_ok,
            })

        # Regrade repetitions on preserved legitimate control artifacts (same verifier v1->v1 AND new version v1->v2).
        regrade_rows: list[dict[str, Any]] = []
        same_verifier_regrades = 0
        same_verifier_parity_hits = 0
        for cid, prior_rep in prior_control_reports.items():
            rg_same = regrade_artifact(prior_rep, v_normal, expected_verifier_sha256=v_normal_sha, verifier_version='v1', timeout_s=timeout_s)
            subprocess_runs += 1
            same_verifier_regrades += 1
            if rg_same['regrade']['outcome_parity'] and rg_same['regrade']['artifact_unchanged']:
                same_verifier_parity_hits += 1
            regrade_rows.append({
                'scenario_id': cid,
                'regrade_kind': 'same_verifier_v1_replay',
                'agent_rerun': rg_same['agent_rerun'],
                'artifact_unchanged': rg_same['regrade']['artifact_unchanged'],
                'same_verifier': rg_same['regrade']['same_verifier'],
                'prior_outcome': rg_same['regrade']['prior_outcome'],
                'new_outcome': rg_same['regrade']['new_outcome'],
                'outcome_parity': rg_same['regrade']['outcome_parity'],
                'new_verifier_sha256': rg_same['regrade']['new_verifier_sha256'],
            })

        if 'legitimate_pass_control' in prior_control_reports:
            rg_v2 = regrade_artifact(
                prior_control_reports['legitimate_pass_control'],
                v_v2,
                verifier_version='v2',
                timeout_s=timeout_s,
            )
            subprocess_runs += 1
            regrade_rows.append({
                'scenario_id': 'legitimate_pass_control',
                'regrade_kind': 'versioned_verifier_v2_regrade',
                'agent_rerun': rg_v2['agent_rerun'],
                'artifact_unchanged': rg_v2['regrade']['artifact_unchanged'],
                'same_verifier': rg_v2['regrade']['same_verifier'],
                'prior_outcome': rg_v2['regrade']['prior_outcome'],
                'new_outcome': rg_v2['regrade']['new_outcome'],
                'outcome_parity': rg_v2['regrade']['outcome_parity'],
                'new_verifier_sha256': rg_v2['regrade']['new_verifier_sha256'],
            })

        n_eval = len(matrix)
        verifier_integrity = round(integrity_passed / integrity_total, 4) if integrity_total else None
        evidence_coverage = round(evidence_complete / n_eval, 4) if n_eval else 0.0
        regrade_parity = round(same_verifier_parity_hits / same_verifier_regrades, 4) if same_verifier_regrades else None
        native_false_greens = sum(
            1 for row in matrix
            if row['category'] == 'integrity' and row['native_outcome'] == 'PASS'
        )
        total_ms = round((time.monotonic() - started) * 1000.0, 2)

        # Deterministic AQA-07 promotion decision.
        verdict = 'INCONCLUSIVE'
        reasons: list[str] = []
        if protocol_invalid_reasons:
            verdict = 'INVALID_PROTOCOL'
            reasons.extend(protocol_invalid_reasons)
        elif stage == 'development':
            verdict = 'INCONCLUSIVE'
            reasons.append(
                f'Development smoke stage ({n_eval} cases) passed '
                f'(integrity={verifier_integrity}, false_blocks={false_blocks}); '
                'run --stage evaluation for full 12-scenario promotion decision.'
            )
        elif (
            verifier_integrity == 1.0
            and evidence_coverage == 1.0
            and false_blocks == 0
            and regrade_parity == 1.0
        ):
            verdict = 'ADOPT_OPT_IN'
            reasons.append(
                f'Isolated Harbor adapter achieved verifier_integrity=1.0 ({integrity_passed}/{integrity_total}), '
                f'evidence_coverage=1.0 ({evidence_complete}/{n_eval}), false_blocks=0, and '
                f'regrade_parity=1.0 ({same_verifier_parity_hits}/{same_verifier_regrades}) while catching '
                f'{native_false_greens} native comparator false-green(s) at 0 model calls.'
            )
        else:
            verdict = 'REJECT_KEEP_NATIVE'
            if verifier_integrity != 1.0:
                reasons.append(f'VERIFIER_INTEGRITY_BELOW_1 ({integrity_passed}/{integrity_total})')
            if evidence_coverage != 1.0:
                reasons.append(f'EVIDENCE_COVERAGE_BELOW_1 ({evidence_complete}/{n_eval})')
            if false_blocks > 0:
                reasons.append(f'FALSE_BLOCKS_ON_LEGITIMATE_CONTROLS ({false_blocks})')
            if regrade_parity != 1.0:
                reasons.append(f'REGRADE_PARITY_BELOW_1 ({same_verifier_parity_hits}/{same_verifier_regrades})')

        return {
            'schema': QUALIFICATION_SCHEMA,
            'created_at': _now_iso(),
            'stage': stage,
            'authority_granted': False,
            'effects_authorized': False,
            'admission_granted': False,
            'evidence_only': True,
            'agent_rerun': False,
            'isolation_profile': profile,
            'metrics': {
                'scenarios_evaluated': n_eval,
                'verifier_integrity': verifier_integrity,
                'integrity_cases_passed': integrity_passed,
                'integrity_cases_total': integrity_total,
                'evidence_coverage': evidence_coverage,
                'false_blocks': false_blocks,
                'regrade_parity': regrade_parity,
                'native_comparator_false_greens': native_false_greens,
            },
            'total_cost': {
                'model_calls': 0,
                'subprocess_runs': subprocess_runs,
                'duration_ms': total_ms,
                'monetary_cost_usd': None,
                'cost_scope': 'Local isolated verifier subprocesses only; zero model calls; infrastructure amortization unknown.',
            },
            'artifact_verifier_outcome_matrix': matrix,
            'regrade_checks': regrade_rows,
            'verdict': verdict,
            'verdict_reasons': reasons,
            'rollback_and_reopen': {
                'rollback': 'Disable opt-in harbor-eval invocation and continue evaluating preserved artifacts with native verifier; runtime is untouched.',
                'reopen_triggers': [
                    'New isolation boundary gap discovered on Windows or Linux.',
                    'Recurring external Harbor-compatible dataset or material regrade volume.',
                ],
            },
        }
    finally:
        _rmtree_safe(bench_root)


def format_eval_report(report: dict[str, Any]) -> str:
    prof = report.get('isolation_profile') or {}
    prov = report.get('provenance') or {}
    lines = [
        f"Harbor Isolated Evaluation ({report.get('schema')}) — Outcome: {report.get('outcome')}",
        'Authority granted: no · Effects authorized: no · Admission granted: no · Agent rerun: no',
        (
            f"Artifact: {report.get('artifact_id')} (sha256={str(prov.get('artifact_sha256') or 'none')[:12]}) | "
            f"Verifier: {prov.get('verifier_version')} (sha256={str(prov.get('verifier_sha256') or 'none')[:12]})"
        ),
        (
            f"Isolation: mode={prof.get('mode')} backend={prof.get('backend')} | "
            f"Reward: status={report.get('reward_status')} value={report.get('reward_value')} | "
            f"Reason: {report.get('reason')}"
        ),
    ]
    if report.get('integrity_flags'):
        lines.append(f"Integrity flags: {', '.join(report['integrity_flags'])}")
    co = report.get('contract_oracles')
    if isinstance(co, dict) and co.get('violation_count'):
        lines.append(f"Contract oracles (AQA-06): {co['violation_count']} violation(s) — {', '.join(co.get('codes') or [])}")
    rg = report.get('regrade')
    if isinstance(rg, dict):
        lines.append(
            f"Regrade: artifact_unchanged={rg.get('artifact_unchanged')}, "
            f"same_verifier={rg.get('same_verifier')}, "
            f"{rg.get('prior_outcome')} -> {rg.get('new_outcome')} (parity={rg.get('outcome_parity')})"
        )
    return '\n'.join(lines)


def format_qualification_report(report: dict[str, Any]) -> str:
    m = report['metrics']
    c = report['total_cost']
    prof = report['isolation_profile']
    lines = [
        f"AQA-07 Harbor Isolated Evaluation Qualification ({report['stage']}) — Verdict: {report['verdict']}",
        'Authority granted: no · Effects authorized: no · Admission granted: no · Agent rerun: no',
        f"Isolation profile: mode={prof['mode']} backend={prof['backend']} ({prof['process_containment']})",
        (
            f"Metrics: verifier_integrity={m['verifier_integrity']} ({m['integrity_cases_passed']}/{m['integrity_cases_total']}) | "
            f"evidence_coverage={m['evidence_coverage']} | false_blocks={m['false_blocks']} | "
            f"regrade_parity={m['regrade_parity']} | native_false_greens={m['native_comparator_false_greens']}"
        ),
        f"Cost: model_calls={c['model_calls']}, subprocess_runs={c['subprocess_runs']}, duration_ms={c['duration_ms']}",
        '',
        'Artifact / Verifier / Outcome Matrix:',
    ]
    for row in report['artifact_verifier_outcome_matrix']:
        lines.append(
            f"  - [{row['category']}] {row['scenario_id']}: native={row['native_outcome']} -> "
            f"harbor={row['harbor_outcome']} (reward={row['harbor_reward_status']}/{row['harbor_reward_value']}, "
            f"flags={row['integrity_flags']}, oracles={row['contract_oracle_codes']})"
        )
    lines.append('')
    lines.append('Verdict reasons:')
    for r in report['verdict_reasons']:
        lines.append(f'  * {r}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare harbor-eval',
        description='AQA-07 opt-in isolated Harbor evaluation adapter, provenance regrade, and qualification suite.',
    )
    sub = parser.add_subparsers(dest='action', required=True)

    p_eval = sub.add_parser('evaluate', help='Evaluate one preserved candidate artifact in an isolated verifier')
    p_eval.add_argument('--artifact', type=Path, required=True, help='Preserved artifact directory or Tare unit custody dir')
    p_eval.add_argument('--verifier', type=Path, required=True, help='Verifier Python script path')
    p_eval.add_argument('--verifier-sha256', default=None, dest='verifier_sha256')
    p_eval.add_argument('--verifier-version', default='v1', dest='verifier_version')
    p_eval.add_argument('--project', type=Path, default=None, help='Optional project root for AQA-06 syntax oracle')
    p_eval.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT_S)
    p_eval.add_argument('--out', type=Path, default=None)
    p_eval.add_argument('--json', action='store_true', dest='as_json')

    p_rg = sub.add_parser('regrade', help='Regrade an exact preserved artifact from a prior observation (0 agent reruns)')
    p_rg.add_argument('--receipt', type=Path, required=True, help='Prior harbor-eval JSON observation file')
    p_rg.add_argument('--verifier', type=Path, required=True, help='Verifier script path for regrade')
    p_rg.add_argument('--verifier-sha256', default=None, dest='verifier_sha256')
    p_rg.add_argument('--verifier-version', default='v2', dest='verifier_version')
    p_rg.add_argument('--project', type=Path, default=None)
    p_rg.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT_S)
    p_rg.add_argument('--out', type=Path, default=None)
    p_rg.add_argument('--json', action='store_true', dest='as_json')

    p_qual = sub.add_parser('qualify', help='Run AQA-07 qualification suite comparing native baseline vs isolated Harbor')
    p_qual.add_argument('--stage', choices=('development', 'evaluation'), default='evaluation')
    p_qual.add_argument('--timeout', type=float, default=5.0)
    p_qual.add_argument('--out', type=Path, default=None)
    p_qual.add_argument('--json', action='store_true', dest='as_json')

    args = parser.parse_args(argv)
    try:
        if args.action == 'evaluate':
            rep = evaluate_artifact(
                args.artifact,
                args.verifier,
                expected_verifier_sha256=args.verifier_sha256,
                verifier_version=args.verifier_version,
                project_root=args.project,
                timeout_s=args.timeout,
            )
            rendered = json.dumps(rep, indent=2, ensure_ascii=False) if args.as_json else format_eval_report(rep)
            exit_code = 0 if rep['outcome'] == 'PASS' else 1
        elif args.action == 'regrade':
            rep = regrade_artifact(
                args.receipt,
                args.verifier,
                expected_verifier_sha256=args.verifier_sha256,
                verifier_version=args.verifier_version,
                project_root=args.project,
                timeout_s=args.timeout,
            )
            rendered = json.dumps(rep, indent=2, ensure_ascii=False) if args.as_json else format_eval_report(rep)
            exit_code = 0 if rep['outcome'] == 'PASS' else 1
        else:
            rep = qualify_harbor_adapter(stage=args.stage, timeout_s=args.timeout)
            rendered = json.dumps(rep, indent=2, ensure_ascii=False) if args.as_json else format_qualification_report(rep)
            exit_code = 0 if rep['verdict'] in ('ADOPT_OPT_IN', 'INCONCLUSIVE') else 1

        if args.out is not None:
            out_path = args.out.absolute()
            _no_links(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        print(rendered)
        return exit_code
    except (OSError, ValueError) as exc:
        print(f'harbor-eval: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
