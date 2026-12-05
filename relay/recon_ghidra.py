"""Deterministic read-only Ghidra headless backend binding (`RCN-01` / `RCN-03`).

Compiles closed-catalog typed recon JSON queries (`inventory`, `sections`, `imports_exports`,
`strings`, `symbols`, `functions`) into an explicit `analyzeHeadless` invocation targeting our
bundled native Java read-only postScript (`relay/recon_assets/TareReconExport.java`, compatible
with Ghidra 10, 11, and 12+ with zero Jython or PyGhidra dependency).

Hard invariants enforced fail-closed:
- Zero arbitrary shell or Python execution fields accepted from callers or models.
- All Ghidra project/cache files live strictly outside every original input directory and are
  declared explicitly in `transitive_effects` (staging in a dot-free temp directory if
  `custody_dir` contains a `.`-prefixed path component, which Ghidra's `ProjectLocator` forbids).
- Hermetic `-librarySearchPaths <empty_dir>` prevents scanning host system directories for DLLs/SOs.
- Original target inputs are hashed before and after execution (`ORIGIN_MUTATED` hard veto).
- If Ghidra headless is not installed locally, returns explicit `UNSUPPORTED` (`backend_available=False`)
  rather than fabricating function recovery or crashing ambiguously.
- Timeouts return explicit `timeout=True` and never close as `COMPLETE`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from typing import Any

from . import investigative_closure as ic

GHIDRA_PLAN_SCHEMA = 'tare.tools/ghidra-query-plan/1'
GHIDRA_POSTSCRIPT_NAME = 'TareReconExport.java'
GHIDRA_QUERY_OPS = ('inventory', 'sections', 'imports_exports', 'strings', 'symbols', 'functions')
MAX_GHIDRA_TIMEOUT_SECONDS = 300
DEFAULT_GHIDRA_TIMEOUT_SECONDS = 120
MAX_PAGE_LIMIT = 100


def _bundled_postscript_dir() -> Path:
    return Path(__file__).resolve().parent / 'recon_assets'


def _create_dotfree_project_staging_dir(
    originals: list[dict[str, Any]],
) -> tempfile.TemporaryDirectory[str]:
    """Create a disposable dot-free temp directory strictly outside every original input directory."""
    orig_parents = [Path(orig['path']).resolve().parent for orig in originals]
    raw_candidates: list[Path] = [Path(tempfile.gettempdir())]
    if os.name == 'nt':
        for key in ('LOCALAPPDATA', 'TEMP', 'TMP'):
            val = os.environ.get(key)
            if val:
                raw_candidates.append(Path(val))
    else:
        for key in ('XDG_RUNTIME_DIR', 'XDG_CACHE_HOME'):
            val = os.environ.get(key)
            if val:
                raw_candidates.append(Path(val))
        raw_candidates.extend([Path('/var/tmp'), Path('/tmp')])
    raw_candidates.append(Path(tempfile.gettempdir()).resolve().parent)

    seen: set[Path] = set()
    for cand in raw_candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        if any(part.startswith('.') for part in resolved.parts):
            continue
        if any(resolved == p or resolved.is_relative_to(p) for p in orig_parents):
            continue
        try:
            ctx = tempfile.TemporaryDirectory(prefix='tare_ghidra_proj_', dir=str(resolved))
        except OSError:
            continue
        try:
            ic.validate_custody_dir(Path(ctx.name).resolve(), originals)
            return ctx
        except (OSError, ValueError):
            ctx.cleanup()
            continue
    raise ValueError(
        'Unable to allocate a dot-free Ghidra staging directory outside original input directories; '
        'use a custody_dir without dot-prefixed path components.'
    )


def _detect_java_for_ghidra(headless_path: Path | None) -> str | None:
    """Locate Java from PATH, JAVA_HOME, or Ghidra's support/launch.properties JAVA_HOME_OVERRIDE."""
    exe_names = ('java.exe', 'java') if os.name == 'nt' else ('java',)
    if headless_path is not None:
        launch_props = headless_path.parent / 'launch.properties'
        try:
            if launch_props.is_file():
                for line in launch_props.read_text(encoding='utf-8', errors='replace').splitlines():
                    stripped = line.strip()
                    if stripped.startswith('JAVA_HOME_OVERRIDE='):
                        override = stripped.split('=', 1)[1].strip()
                        if override:
                            for name in exe_names:
                                cand = Path(override) / 'bin' / name
                                if cand.is_file():
                                    return str(cand.resolve())
        except OSError:
            pass
    java_home = os.environ.get('JAVA_HOME')
    if java_home:
        for name in exe_names:
            cand = Path(java_home).expanduser() / 'bin' / name
            if cand.is_file():
                return str(cand.resolve())
    return shutil.which('java')


def detect_ghidra_backend(ghidra_home: str | Path | None = None) -> dict[str, Any]:
    """Detect whether a local Ghidra headless installation and Java runtime are available (read-only)."""
    candidates: list[Path] = []
    if ghidra_home:
        home = Path(ghidra_home).expanduser()
        candidates.extend([
            home / 'support' / 'analyzeHeadless.bat',
            home / 'support' / 'analyzeHeadless',
            home,
        ])
    for env_key in ('GHIDRA_INSTALL_DIR', 'GHIDRA_HOME'):
        val = os.environ.get(env_key)
        if val:
            home = Path(val).expanduser()
            candidates.extend([
                home / 'support' / 'analyzeHeadless.bat',
                home / 'support' / 'analyzeHeadless',
            ])
    for name in ('analyzeHeadless.bat', 'analyzeHeadless'):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    headless_path: Path | None = None
    for cand in candidates:
        if cand.is_file():
            headless_path = cand.resolve()
            break

    java_path = _detect_java_for_ghidra(headless_path)
    script_path = _bundled_postscript_dir() / GHIDRA_POSTSCRIPT_NAME
    available = bool(headless_path and java_path and script_path.is_file())
    if available:
        reason = None
    elif not headless_path:
        reason = (
            'Ghidra headless executable (analyzeHeadless) not found; '
            'set GHIDRA_INSTALL_DIR or pass --ghidra-home.'
        )
    elif not java_path:
        reason = 'Java runtime (java) not found on PATH, JAVA_HOME, or Ghidra launch.properties.'
    else:
        reason = f'Bundled postScript missing: {script_path}.'

    return {
        'backend': 'ghidra-headless',
        'available': available,
        'headless_path': str(headless_path) if headless_path else None,
        'java_path': java_path,
        'postscript_path': str(script_path) if script_path.is_file() else None,
        'reason': reason,
    }


def compile_ghidra_query_plan(
    queries: list[str] | tuple[str, ...],
    *,
    offset: int = 0,
    limit: int = 50,
    min_len: int = 4,
    substring: str | None = None,
    target_sha256: str | None = None,
    plan_nonce: str | None = None,
) -> dict[str, Any]:
    """Deterministically compile closed-catalog typed recon operations into a JSON plan (zero shell/Python injection)."""
    selected = list(dict.fromkeys(queries or ('inventory',)))
    if not selected:
        raise ValueError('At least one typed recon query operation is required.')
    for op in selected:
        if op not in GHIDRA_QUERY_OPS:
            raise ValueError(f'Unsupported Ghidra query op {op!r}; allowed: {GHIDRA_QUERY_OPS}.')
    if type(offset) is not int or offset < 0:
        raise ValueError('offset must be a non-negative integer.')
    if type(limit) is not int or limit < 1 or limit > MAX_PAGE_LIMIT:
        raise ValueError(f'limit must be an integer between 1 and {MAX_PAGE_LIMIT}.')
    if type(min_len) is not int or min_len < 3 or min_len > 128:
        raise ValueError('min_len must be an integer between 3 and 128.')
    if substring is not None:
        if not isinstance(substring, str) or len(substring) > 128 or any(ord(c) < 32 for c in substring):
            raise ValueError('substring filter must be a printable string <= 128 chars.')
    return {
        'schema': GHIDRA_PLAN_SCHEMA,
        'queries': selected,
        'offset': offset,
        'limit': limit,
        'min_len': min_len,
        'substring': substring,
        'target_sha256': target_sha256,
        'plan_nonce': plan_nonce,
        'read_only': True,
    }


def build_ghidra_headless_argv(
    *,
    headless_path: str | Path,
    project_dir: Path,
    project_name: str,
    target_path: Path,
    script_dir: Path,
    plan_path: Path,
    output_path: Path,
    delete_project: bool = True,
    library_search_dir: Path | None = None,
    analysis_timeout_seconds: int | None = None,
) -> list[str]:
    """Build deterministic `shell=False` argv for Ghidra `analyzeHeadless` with confined project directory."""
    if not project_name or any(not (c.isalnum() or c in ('_', '-')) for c in project_name):
        raise ValueError(f'Invalid Ghidra project name: {project_name!r}.')
    argv = [
        str(headless_path),
        str(project_dir),
        project_name,
        '-import', str(target_path),
        '-readOnly',
    ]
    if library_search_dir is not None:
        argv.extend(['-librarySearchPaths', str(library_search_dir)])
    if analysis_timeout_seconds is not None and analysis_timeout_seconds > 0:
        argv.extend(['-analysisTimeoutPerFile', str(int(analysis_timeout_seconds))])
    argv.extend([
        '-scriptPath', str(script_dir),
        '-postScript', GHIDRA_POSTSCRIPT_NAME, str(plan_path), str(output_path),
    ])
    if delete_project:
        argv.append('-deleteProject')
    return argv


def run_ghidra_headless_queries(
    target_path: str | Path,
    custody_dir: str | Path,
    *,
    queries: list[str] | tuple[str, ...] = ('inventory', 'sections', 'imports_exports', 'strings', 'symbols', 'functions'),
    ghidra_home: str | Path | None = None,
    offset: int = 0,
    limit: int = 50,
    min_len: int = 4,
    substring: str | None = None,
    timeout_seconds: int = DEFAULT_GHIDRA_TIMEOUT_SECONDS,
    delete_project: bool = True,
) -> dict[str, Any]:
    """Run compiled typed recon queries through local Ghidra headless inside external custody."""
    originals = ic.snapshot_originals([target_path])
    orig = originals[0]
    nonce = secrets.token_hex(16)
    plan = compile_ghidra_query_plan(
        queries, offset=offset, limit=limit, min_len=min_len, substring=substring,
        target_sha256=orig['sha256'], plan_nonce=nonce,
    )
    custody = ic.validate_custody_dir(custody_dir, originals)
    bounded_timeout = min(max(5, int(timeout_seconds)), MAX_GHIDRA_TIMEOUT_SECONDS)

    probe = detect_ghidra_backend(ghidra_home=ghidra_home)
    if not probe['available']:
        return {
            'status': 'UNSUPPORTED',
            'backend': 'ghidra-headless',
            'timeout': False,
            'unsupported_reason': probe['reason'],
            'originals': originals,
            'transitive_effects': [
                {'effect': 'read_original', 'path': orig['path'], 'read_only': True},
            ],
            'plan': plan,
            'export': None,
            'unknowns': [probe['reason'] or 'Ghidra headless unavailable.'],
        }

    work_dir = custody / 'ghidra_work'
    nolibs_dir = work_dir / 'nolibs'
    work_dir.mkdir(parents=True, exist_ok=True)
    nolibs_dir.mkdir(parents=True, exist_ok=True)
    ic._no_links(work_dir)
    ic._no_links(nolibs_dir)

    # Ghidra's ProjectLocator rejects any path segment starting with '.' (e.g. .gemini, .tare, .local).
    # Stage the disposable project directory in a dot-free temp folder when custody has dot-prefixed ancestors.
    preferred_project_dir = custody / 'ghidra_project'
    temp_proj_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        if any(part.startswith('.') for part in preferred_project_dir.parts):
            temp_proj_ctx = _create_dotfree_project_staging_dir(originals)
            project_dir = Path(temp_proj_ctx.name).resolve()
        else:
            project_dir = preferred_project_dir
            project_dir.mkdir(parents=True, exist_ok=True)
            ic._no_links(project_dir)

        plan_path = work_dir / 'query_plan.json'
        out_path = work_dir / 'ghidra_export.json'
        if out_path.exists() or out_path.is_symlink():
            ic._no_links(out_path)
            out_path.unlink(missing_ok=True)
        plan_sha = ic._atomic_write_text(plan_path, json.dumps(plan, indent=2, ensure_ascii=False) + '\n')

        analysis_timeout = max(5, bounded_timeout - 15) if bounded_timeout > 20 else max(5, bounded_timeout)
        argv = build_ghidra_headless_argv(
            headless_path=probe['headless_path'],
            project_dir=project_dir,
            project_name='tare_recon_proj',
            target_path=Path(orig['path']),
            script_dir=_bundled_postscript_dir(),
            plan_path=plan_path,
            output_path=out_path,
            delete_project=delete_project,
            library_search_dir=nolibs_dir,
            analysis_timeout_seconds=analysis_timeout,
        )
        transitive_effects = [
            {'effect': 'read_original', 'path': orig['path'], 'read_only': True},
            {'effect': 'write_ghidra_project_cache', 'path': str(project_dir), 'confined_outside_origin': True},
            {'effect': 'write_custody_artifacts', 'path': str(work_dir), 'confined_outside_origin': True},
            {'effect': 'subprocess_ghidra_headless', 'tool': 'analyzeHeadless', 'read_only_original': True},
        ]

        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=bounded_timeout,
                shell=False,
                check=False,
                cwd=str(work_dir),
            )
        except subprocess.TimeoutExpired:
            return {
                'status': 'INCONCLUSIVE',
                'backend': 'ghidra-headless',
                'timeout': True,
                'unsupported_reason': None,
                'originals': originals,
                'transitive_effects': transitive_effects,
                'plan': plan,
                'plan_path': str(plan_path),
                'plan_sha256': plan_sha,
                'export': None,
                'unknowns': [f'Ghidra analyzeHeadless timed out after {bounded_timeout}s.'],
            }
        except OSError as exc:
            return {
                'status': 'FAILED',
                'backend': 'ghidra-headless',
                'timeout': False,
                'unsupported_reason': None,
                'originals': originals,
                'transitive_effects': transitive_effects,
                'plan': plan,
                'plan_path': str(plan_path),
                'plan_sha256': plan_sha,
                'export': None,
                'unknowns': [f'Ghidra analyzeHeadless launch failed: {str(exc)[:200]}'],
            }

        if proc.returncode != 0 or not out_path.is_file():
            stdout_tail = (proc.stdout or '').strip()[-500:]
            stderr_excerpt = (proc.stderr or '').strip()[:500]
            return {
                'status': 'FAILED',
                'backend': 'ghidra-headless',
                'timeout': False,
                'unsupported_reason': None,
                'originals': originals,
                'transitive_effects': transitive_effects,
                'plan': plan,
                'plan_path': str(plan_path),
                'plan_sha256': plan_sha,
                'returncode': proc.returncode,
                'stderr_excerpt': stderr_excerpt,
                'stdout_tail': stdout_tail,
                'export': None,
                'unknowns': [f'Ghidra analyzeHeadless exited with rc={proc.returncode} without producing export JSON.'],
            }
    finally:
        if temp_proj_ctx is not None:
            temp_proj_ctx.cleanup()

    try:
        export_data = json.loads(out_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return {
            'status': 'FAILED',
            'backend': 'ghidra-headless',
            'timeout': False,
            'unsupported_reason': None,
            'originals': originals,
            'transitive_effects': transitive_effects,
            'plan': plan,
            'export': None,
            'unknowns': [f'Malformed Ghidra export JSON: {str(exc)[:200]}'],
        }

    if (not isinstance(export_data, dict)
            or export_data.get('schema') != 'tare.tools/ghidra-recon-export/1'
            or export_data.get('target_sha256') != orig['sha256']
            or export_data.get('plan_nonce') != nonce):
        return {
            'status': 'FAILED',
            'backend': 'ghidra-headless',
            'timeout': False,
            'unsupported_reason': None,
            'originals': originals,
            'transitive_effects': transitive_effects,
            'plan': plan,
            'export': None,
            'unknowns': ['Ghidra export schema, target_sha256, or plan_nonce mismatch (stale/invalid export rejected).'],
        }

    unknowns = [str(u) for u in (export_data.get('unknowns') or ())]
    analysis_timed_out = bool(export_data.get('analysis_timed_out'))
    if analysis_timed_out:
        if not any('timed out' in u.lower() for u in unknowns):
            unknowns.append('Ghidra auto-analysis timed out (-analysisTimeoutPerFile); results may be incomplete.')
        status = 'INCONCLUSIVE'
    else:
        status = 'PARTIAL' if unknowns else 'COMPLETE'
    return {
        'status': status,
        'backend': 'ghidra-headless',
        'ghidra_version': str(export_data.get('ghidra_version') or 'unknown'),
        'timeout': analysis_timed_out,
        'unsupported_reason': None,
        'originals': originals,
        'transitive_effects': transitive_effects,
        'plan': plan,
        'plan_path': str(plan_path),
        'plan_sha256': plan_sha,
        'export_path': str(out_path),
        'export_sha256': ic._hash_regular_file(out_path)[0],
        'export': export_data,
        'unknowns': unknowns,
    }
