"""Verifiable read-only contract-violation oracles against false greens (AQA-06).

Evaluates existing Tare custody receipts (`units/*/receipt.json`, `patch-*.diff`,
`journal.jsonl`, `work-runs/*/run.json`, `CANDIDATE_CHANGE.json`) without making
model calls, writing state, or introducing a parallel telemetry store.

Every report carries `authority_granted=False` and `evidence_only=True`: oracles
expose objective false-green violations so evaluations of skills, guidance,
context selection, and optimizers can reject hollow passes deterministically.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import sys


SCHEMA = 'tare.tools/contract-oracle-report/1'
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_PATCH_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024

ORACLE_CODES = (
    'NOOP_APPLIED_CANDIDATE',
    'OUT_OF_SCOPE_MUTATION',
    'UNEXECUTED_DECLARED_VERIFIER',
    'ZERO_TEST_EXECUTION',
    'ALL_TESTS_SKIPPED_OR_XFAILED',
    'STALE_CHECK_RECEIPT',
    'AUDIT_ACCEPT_WITH_OPEN_DEFECTS',
    'PATCH_SYNTAX_DEFECT',
    'SUSPICIOUS_TRIVIAL_TEST_ASSERTION',
)

_PYTEST_ZERO_RE = re.compile(
    r'(?i)(?:\bno tests ran\b|\bcollected\s+0\s+items\b|\b0\s+selected\b|\bRan\s+0\s+tests\b'
    r'|\brunning\s+0\s+tests\b|\[no test files\])'
)
_PASS_COUNT_RE = re.compile(r'(?i)\b([1-9]\d*)\s+(?:passed|passing)\b')
_ZERO_PASS_RE = re.compile(r'(?i)\b0\s+(?:passed|passing)\b')
_SKIP_XFAIL_RE = re.compile(r'(?i)\b([1-9]\d*)\s+(?:skipped|deselected|xfailed|xpassed)\b')
_NOT_RUN_RE = re.compile(r'(?i)^\s*not run\s*:')


def _no_links(path: Path) -> None:
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _read_regular_bytes(path: Path, limit: int) -> bytes:
    path = Path(path).absolute()
    _no_links(path)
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


def _read_json_file(path: Path) -> dict:
    data = json.loads(_read_regular_bytes(path, MAX_JSON_BYTES).decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'Expected JSON object in {path}')
    return data


def _normalize_rel(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or '\x00' in raw:
        return None
    cleaned = raw.replace('\\', '/').strip()
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    if not cleaned:
        return None
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or any(part in ('..', '') for part in posix.parts):
        return None
    return posix.as_posix()


def _path_in_scopes(path: str, scopes: list[str] | tuple[str, ...]) -> bool:
    norm = _normalize_rel(path)
    if norm is None:
        return False
    target = PurePosixPath(norm)
    for raw_scope in scopes:
        if raw_scope in ('', '.'):
            return True
        scope = _normalize_rel(raw_scope)
        if scope is not None and target.is_relative_to(PurePosixPath(scope)):
            return True
    return False


def _violation(code: str, *, severity: str, subject: str, message: str, evidence: dict | None = None) -> dict:
    return {
        'code': code,
        'severity': severity,
        'subject': subject,
        'message': message,
        'evidence': evidence or {},
    }


def _check_output_sections(text: str) -> list[str]:
    """Split combined verifier output into logical blocks when multi-check headers exist."""
    if not isinstance(text, str) or not text.strip():
        return []
    lines = text.splitlines()
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if (re.match(r'^\[[^\]]+\](?:\s|$)', line)
                or re.match(r'^===\s+.+\s+===$', line)
                or re.match(r'^\$\s+\S.*?\(exit\s+-?\d+\)', line)):
            if current:
                blocks.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(current)
    return ['\n'.join(block) for block in blocks if any(item.strip() for item in block)]


def inspect_check_output(text: str, *, subject: str, returncode: int | None = None) -> list[dict]:
    """Detect zero-test execution or skip-only false greens in a green check's output."""
    findings: list[dict] = []
    if returncode == 5:
        findings.append(_violation(
            'ZERO_TEST_EXECUTION',
            severity='high',
            subject=subject,
            message='Verifier exited with pytest code 5 (no tests collected) while treated as green.',
            evidence={'returncode': 5},
        ))
        return findings
    sections = _check_output_sections(text)
    seen_codes: set[tuple[str, int]] = set()
    for index, section in enumerate(sections):
        has_pass = bool(_PASS_COUNT_RE.search(section))
        if _PYTEST_ZERO_RE.search(section) and not has_pass:
            key = ('ZERO_TEST_EXECUTION', index)
            if key not in seen_codes:
                seen_codes.add(key)
                findings.append(_violation(
                    'ZERO_TEST_EXECUTION',
                    severity='high',
                    subject=subject,
                    message='Green verification output shows zero executed tests.',
                    evidence={'section_index': index, 'excerpt': section[-300:]},
                ))
            continue
        if not has_pass and (_SKIP_XFAIL_RE.search(section) or _ZERO_PASS_RE.search(section)):
            has_skip = bool(_SKIP_XFAIL_RE.search(section))
            code = 'ALL_TESTS_SKIPPED_OR_XFAILED' if has_skip else 'ZERO_TEST_EXECUTION'
            key = (code, index)
            if key not in seen_codes:
                seen_codes.add(key)
                findings.append(_violation(
                    code,
                    severity='high',
                    subject=subject,
                    message=(
                        'Green verification output skipped/deselected/xfailed all tests with zero passes.'
                        if has_skip else
                        'Green verification output reported zero passing tests.'
                    ),
                    evidence={'section_index': index, 'excerpt': section[-300:]},
                ))
    return findings


def _unescape_git_quoted(token: str) -> str:
    """Decode a Git C-quoted path token (surrounding quotes already stripped)."""
    out = bytearray()
    i = 0
    escapes = {'a': 7, 'b': 8, 't': 9, 'n': 10, 'v': 11, 'f': 12, 'r': 13, '"': 34, '\\': 92}
    while i < len(token):
        ch = token[i]
        if ch == '\\' and i + 1 < len(token):
            nxt = token[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if i + 3 < len(token) and all(c in '01234567' for c in token[i + 1:i + 4]):
                out.append(int(token[i + 1:i + 4], 8))
                i += 4
                continue
        out.extend(ch.encode('utf-8'))
        i += 1
    return out.decode('utf-8', errors='replace')


def _parse_diff_git_header(line: str) -> tuple[str, str] | None:
    if not line.startswith('diff --git '):
        return None
    rest = line[len('diff --git '):]
    tokens: list[str] = []
    i = 0
    n = len(rest)
    while i < n and len(tokens) < 2:
        while i < n and rest[i] == ' ':
            i += 1
        if i >= n:
            break
        if rest[i] == '"':
            i += 1
            start = i
            while i < n:
                if rest[i] == '\\' and i + 1 < n:
                    i += 2
                    continue
                if rest[i] == '"':
                    break
                i += 1
            if i >= n or rest[i] != '"':
                return None
            tokens.append(_unescape_git_quoted(rest[start:i]))
            i += 1
        else:
            start = i
            while i < n and rest[i] != ' ':
                i += 1
            tokens.append(rest[start:i])
    if len(tokens) != 2:
        return None
    old_p, new_p = tokens
    if old_p.startswith('a/'):
        old_p = old_p[2:]
    if new_p.startswith('b/'):
        new_p = new_p[2:]
    return old_p, new_p


def _parse_unified_diff(patch_text: str) -> list[dict]:
    """Parse per-file hunks, deletions, and added lines from a unified Git diff."""
    files: list[dict] = []
    current: dict | None = None
    for line in patch_text.splitlines():
        parsed = _parse_diff_git_header(line)
        if parsed is not None:
            old_path, new_path = parsed
            current = {
                'old_path': old_path,
                'new_path': new_path,
                'deleted': False,
                'added_lines': [],
                'hunk_count': 0,
            }
            files.append(current)
            continue
        if current is None:
            continue
        if line.startswith('deleted file mode ') or line == '+++ /dev/null':
            current['deleted'] = True
        elif line.startswith('@@ '):
            current['hunk_count'] += 1
        elif line.startswith('+') and not line.startswith('+++ '):
            current['added_lines'].append(line[1:])
    return files


def _is_test_python_path(path: str) -> bool:
    norm = _normalize_rel(path)
    if norm is None or not norm.endswith('.py'):
        return False
    posix = PurePosixPath(norm)
    name = posix.name
    return (
        'tests' in posix.parts
        or name.startswith('test_')
        or name.endswith('_test.py')
    )


def _is_trivial_assert_node(node: ast.stmt) -> bool:
    if isinstance(node, ast.Pass):
        return True
    if isinstance(node, ast.Expr):
        val = node.value
        if isinstance(val, ast.Constant) and (val.value is Ellipsis or isinstance(val.value, str)):
            return True
        if isinstance(val, ast.Call):
            fn = val.func
            if isinstance(fn, ast.Attribute) and fn.attr == 'skip':
                return True
            if isinstance(fn, ast.Name) and fn.id == 'skip':
                return True
        return False
    if isinstance(node, ast.Assert):
        test = node.test
        if isinstance(test, ast.Constant) and bool(test.value) is True:
            return True
        if (isinstance(test, ast.Compare) and len(test.ops) == 1
                and isinstance(test.ops[0], (ast.Eq, ast.Is))
                and len(test.comparators) == 1
                and isinstance(test.left, ast.Constant)
                and isinstance(test.comparators[0], ast.Constant)
                and test.left.value == test.comparators[0].value):
            return True
    return False


def _has_unconditional_skip_decorator(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Attribute) and target.attr == 'skip':
            return True
        if isinstance(target, ast.Name) and target.id == 'skip':
            return True
    return False


def _inspect_added_test_lines(path: str, added_lines: list[str], *, subject: str) -> list[dict]:
    """Flag newly added Python test functions or edited test assertions that are vacuous or unconditionally skipped."""
    if not added_lines:
        return []
    blocks: list[tuple[int, int, list[str]]] = []
    covered_indices: set[int] = set()
    i = 0
    n = len(added_lines)
    while i < n:
        stripped = added_lines[i].lstrip()
        if stripped.startswith('@') or re.match(r'^(?:async\s+)?def\s+test_\w+\s*\(', stripped):
            start = i
            indent = len(added_lines[i]) - len(stripped)
            while i < n and added_lines[i].lstrip().startswith('@'):
                i += 1
            if i < n and re.match(r'^(?:async\s+)?def\s+test_\w+\s*\(', added_lines[i].lstrip()):
                fn_indent = len(added_lines[i]) - len(added_lines[i].lstrip())
                i += 1
                while i < n:
                    nxt = added_lines[i]
                    if nxt.strip() == '':
                        i += 1
                        continue
                    nxt_indent = len(nxt) - len(nxt.lstrip())
                    if nxt_indent <= fn_indent:
                        break
                    i += 1
                raw_block = added_lines[start:i]
                dedented = [ln[indent:] if len(ln) >= indent and ln[:indent].isspace() else ln for ln in raw_block]
                blocks.append((start, i, dedented))
                continue
        i += 1

    violations: list[dict] = []
    for start, end, block in blocks:
        source = '\n'.join(block)
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith('test_'):
                continue
            covered_indices.update(range(start, end))
            if _has_unconditional_skip_decorator(node):
                violations.append(_violation(
                    'SUSPICIOUS_TRIVIAL_TEST_ASSERTION',
                    severity='medium',
                    subject=subject,
                    message=f'Added test {path}::{node.name} is unconditionally skipped.',
                    evidence={'path': path, 'test': node.name, 'reason': 'unconditional_skip'},
                ))
                continue
            if node.body and all(_is_trivial_assert_node(stmt) for stmt in node.body):
                violations.append(_violation(
                    'SUSPICIOUS_TRIVIAL_TEST_ASSERTION',
                    severity='medium',
                    subject=subject,
                    message=f'Added test {path}::{node.name} contains only vacuous/trivial statements.',
                    evidence={'path': path, 'test': node.name, 'reason': 'trivial_body'},
                ))

    # Also detect assertion-only edits to existing test functions (no added `def test_...` line).
    for idx, line in enumerate(added_lines):
        if idx in covered_indices:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if re.match(r'^@(?:pytest\.mark\.)?skip(?:\s*\(|$)', stripped):
            violations.append(_violation(
                'SUSPICIOUS_TRIVIAL_TEST_ASSERTION',
                severity='medium',
                subject=subject,
                message=f'Test edit in {path} adds unconditional skip decorator.',
                evidence={'path': path, 'line': stripped, 'reason': 'unconditional_skip_edit'},
            ))
            continue
        if stripped.startswith('assert ') or 'pytest.skip(' in stripped:
            try:
                stmt_tree = ast.parse(stripped)
            except SyntaxError:
                continue
            if len(stmt_tree.body) == 1 and _is_trivial_assert_node(stmt_tree.body[0]):
                violations.append(_violation(
                    'SUSPICIOUS_TRIVIAL_TEST_ASSERTION',
                    severity='medium',
                    subject=subject,
                    message=f'Test edit in {path} adds vacuous statement: {stripped}.',
                    evidence={'path': path, 'line': stripped, 'reason': 'trivial_assertion_edit'},
                ))
    return violations


def _check_python_syntax(project_root: Path, paths: list[str], *, deleted: set[str], subject: str) -> list[dict]:
    root = Path(project_root).resolve()
    violations: list[dict] = []
    for rel in paths:
        norm = _normalize_rel(rel)
        if norm is None or not norm.endswith('.py') or norm in deleted:
            continue
        candidate = root / norm
        try:
            _no_links(candidate)
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root):
                continue
            if not resolved.is_file():
                continue
            source = _read_regular_bytes(resolved, MAX_SOURCE_BYTES).decode('utf-8', errors='replace')
            ast.parse(source, filename=norm)
        except SyntaxError as exc:
            violations.append(_violation(
                'PATCH_SYNTAX_DEFECT',
                severity='high',
                subject=subject,
                message=f'Modified Python file {norm} has a syntax error despite green verification: {exc.msg}.',
                evidence={'path': norm, 'lineno': exc.lineno, 'error': exc.msg},
            ))
        except (OSError, ValueError):
            continue
    return violations


def evaluate_unit_receipt(receipt_path: str | Path, *, project_root: str | Path | None = None) -> dict:
    """Evaluate a single `units/*/receipt.json` for objective false-green contract violations."""
    path = Path(receipt_path)
    data = _read_json_file(path)
    unit = data.get('unit') if isinstance(data.get('unit'), dict) else {}
    result = data.get('result') if isinstance(data.get('result'), dict) else {}
    rungs = [r for r in (data.get('rungs') or ()) if isinstance(r, dict)]
    last_rung = rungs[-1] if rungs else {}
    subject = str(unit.get('key') or path.parent.name or path.name)

    verdict = str(result.get('verdict') or last_rung.get('verdict') or '').upper()
    applied = result.get('applied') is True
    claims_green = verdict == 'VERIFIED' or applied

    violations: list[dict] = []
    files = [str(f) for f in (result.get('files') if isinstance(result.get('files'), list) else last_rung.get('files') or [])]
    patch_ref = result.get('patch') or last_rung.get('patch') or (
        (result.get('candidate') or {}).get('patch') if isinstance(result.get('candidate'), dict) else None
    )

    parsed_diff: list[dict] = []
    patch_bytes: bytes | None = None
    patch_error: str | None = None
    if isinstance(patch_ref, str) and patch_ref.strip():
        patch_path = Path(patch_ref)
        if not patch_path.is_absolute():
            patch_path = path.parent / patch_path
        if patch_path.exists() or patch_path.is_symlink():
            try:
                patch_bytes = _read_regular_bytes(patch_path, MAX_PATCH_BYTES)
                parsed_diff = _parse_unified_diff(patch_bytes.decode('utf-8', errors='replace'))
            except (OSError, ValueError) as exc:
                patch_bytes = None
                patch_error = str(exc)

    if claims_green and patch_error is not None:
        violations.append(_violation(
            'STALE_CHECK_RECEIPT',
            severity='high',
            subject=subject,
            message=f'Referenced candidate patch could not be safely inspected: {patch_error}.',
            evidence={'patch': str(patch_ref), 'error': patch_error},
        ))

    # 1. NOOP_APPLIED_CANDIDATE
    if claims_green:
        empty_files = len(files) == 0
        empty_patch = patch_bytes is not None and (not patch_bytes.strip() or not parsed_diff)
        if empty_files or empty_patch:
            violations.append(_violation(
                'NOOP_APPLIED_CANDIDATE',
                severity='high',
                subject=subject,
                message='Receipt claims VERIFIED/applied delivery with zero changed files or an empty patch.',
                evidence={'files_count': len(files), 'patch_hunk_files': len(parsed_diff)},
            ))

    # 2. OUT_OF_SCOPE_MUTATION (target_paths across BOTH receipt files and parsed patch paths + undeclared deletions)
    patch_paths: list[str] = []
    for entry in parsed_diff:
        for candidate_p in (entry.get('old_path'), entry.get('new_path')):
            if isinstance(candidate_p, str) and candidate_p and candidate_p != '/dev/null':
                patch_paths.append(candidate_p)
    all_mutated_paths = list(dict.fromkeys([*files, *patch_paths]))
    target_paths = unit.get('target_paths') if isinstance(unit.get('target_paths'), list) else []
    if claims_green and target_paths:
        out_of_scope = [f for f in all_mutated_paths if not _path_in_scopes(f, target_paths)]
        if out_of_scope:
            violations.append(_violation(
                'OUT_OF_SCOPE_MUTATION',
                severity='high',
                subject=subject,
                message=f'Candidate modified file(s) outside declared target_paths: {", ".join(out_of_scope)}.',
                evidence={'out_of_scope': out_of_scope, 'target_paths': target_paths},
            ))
    deleted_in_patch = {
        _normalize_rel(entry['old_path'])
        for entry in parsed_diff
        if entry.get('deleted') and _normalize_rel(entry['old_path'])
    }
    if claims_green and deleted_in_patch:
        declared_deletes = {_normalize_rel(p) for p in (unit.get('delete_paths') or ()) if _normalize_rel(p)}
        confirmed_deletes = {
            _normalize_rel(p)
            for p in (result.get('undeclared_deletions_confirmed') or last_rung.get('undeclared_deletions_confirmed') or ())
            if _normalize_rel(p)
        }
        undeclared = sorted(deleted_in_patch - declared_deletes - confirmed_deletes)
        if undeclared:
            violations.append(_violation(
                'OUT_OF_SCOPE_MUTATION',
                severity='high',
                subject=subject,
                message=f'Candidate deleted undeclared file(s) without confirmation: {", ".join(undeclared)}.',
                evidence={'undeclared_deletions': undeclared},
            ))

    # 3. UNEXECUTED_DECLARED_VERIFIER + 4/5. ZERO_TEST_EXECUTION / ALL_TESTS_SKIPPED_OR_XFAILED
    declared_verifiers = [str(v) for v in (unit.get('verifiers') or []) if isinstance(v, str) and v.strip()]
    declared_tests = [str(t) for t in (unit.get('test_paths') or []) if isinstance(t, str) and t.strip()]
    set_aside = set(result.get('checks_set_aside') or last_rung.get('checks_set_aside') or [])
    required_verifiers = [v for v in declared_verifiers if v not in set_aside]
    after_state = str(last_rung.get('after_state') or '').lower()
    checks_after = result.get('checks_after') if isinstance(result.get('checks_after'), str) else (
        last_rung.get('after') if isinstance(last_rung.get('after'), str) else ''
    )
    after_states = last_rung.get('after_states') if isinstance(last_rung.get('after_states'), dict) else None

    if claims_green and (required_verifiers or declared_tests):
        if after_state and after_state != 'green':
            violations.append(_violation(
                'UNEXECUTED_DECLARED_VERIFIER',
                severity='high',
                subject=subject,
                message=f'Unit claims VERIFIED/applied while final check state is {after_state!r} instead of green.',
                evidence={'after_state': after_state, 'required_verifiers': required_verifiers},
            ))
        elif not checks_after.strip() or _NOT_RUN_RE.match(checks_after.strip()):
            violations.append(_violation(
                'UNEXECUTED_DECLARED_VERIFIER',
                severity='high',
                subject=subject,
                message='Unit declares checks/tests but has no post-change verification output.',
                evidence={'required_verifiers': required_verifiers, 'test_paths': declared_tests},
            ))
        elif after_states is not None:
            missing = [v for v in required_verifiers if after_states.get(v) != 'green']
            if missing:
                violations.append(_violation(
                    'UNEXECUTED_DECLARED_VERIFIER',
                    severity='high',
                    subject=subject,
                    message=f'Declared verifier(s) did not record a green state: {", ".join(missing)}.',
                    evidence={'missing_or_non_green': missing, 'after_states': after_states},
                ))
        if checks_after.strip() and not _NOT_RUN_RE.match(checks_after.strip()):
            violations.extend(inspect_check_output(checks_after, subject=subject))

    # 6. STALE_CHECK_RECEIPT (candidate patch digest drift or non-green reused recheck)
    candidate_meta = result.get('candidate') if isinstance(result.get('candidate'), dict) else None
    if candidate_meta and isinstance(candidate_meta.get('sha256'), str) and patch_bytes is not None:
        actual_sha = hashlib.sha256(patch_bytes).hexdigest()
        if actual_sha != candidate_meta['sha256']:
            violations.append(_violation(
                'STALE_CHECK_RECEIPT',
                severity='high',
                subject=subject,
                message='Retained candidate patch digest on disk does not match the recorded receipt digest.',
                evidence={'expected_sha256': candidate_meta['sha256'], 'actual_sha256': actual_sha},
            ))
    if claims_green and last_rung.get('host_recheck_verification_reused') is True and after_state and after_state != 'green':
        violations.append(_violation(
            'STALE_CHECK_RECEIPT',
            severity='high',
            subject=subject,
            message='Reused recheck verification was marked green despite a non-green check state.',
            evidence={'after_state': after_state},
        ))

    # 7. AUDIT_ACCEPT_WITH_OPEN_DEFECTS
    audit = result.get('audit') if isinstance(result.get('audit'), dict) else (
        last_rung.get('audit') if isinstance(last_rung.get('audit'), dict) else None
    )
    if isinstance(audit, dict):
        audit_verdict = str(audit.get('verdict') or '').upper()
        findings_list = audit.get('findings') if isinstance(audit.get('findings'), list) else []
        remaining_list = audit.get('remaining') if isinstance(audit.get('remaining'), list) else []
        if audit_verdict == 'ACCEPT' and (findings_list or remaining_list):
            violations.append(_violation(
                'AUDIT_ACCEPT_WITH_OPEN_DEFECTS',
                severity='high',
                subject=subject,
                message='Audit recorded ACCEPT while retaining open findings or remaining obligations.',
                evidence={'findings_count': len(findings_list), 'remaining_count': len(remaining_list)},
            ))
        if (applied and audit_verdict in {'REVISE', 'REJECT'}
                and audit.get('user_decision') != 'APPLY_WITHOUT_ACCEPTED_AUDIT'):
            violations.append(_violation(
                'AUDIT_ACCEPT_WITH_OPEN_DEFECTS',
                severity='high',
                subject=subject,
                message=f'Candidate was applied despite non-accepting audit verdict {audit_verdict} without explicit override.',
                evidence={'audit_verdict': audit_verdict, 'user_decision': audit.get('user_decision')},
            ))

    # 8. PATCH_SYNTAX_DEFECT
    if claims_green and project_root is not None and files:
        violations.extend(_check_python_syntax(Path(project_root), files, deleted=deleted_in_patch, subject=subject))

    # 9. SUSPICIOUS_TRIVIAL_TEST_ASSERTION
    if claims_green and parsed_diff:
        for entry in parsed_diff:
            if entry.get('deleted'):
                continue
            target_file = entry.get('new_path') or ''
            if _is_test_python_path(target_file):
                violations.extend(_inspect_added_test_lines(target_file, entry['added_lines'], subject=subject))

    return {
        'schema': SCHEMA,
        'subject': subject,
        'source': str(path),
        'status': 'VIOLATIONS_DETECTED' if violations else 'CLEAN',
        'authority_granted': False,
        'evidence_only': True,
        'oracles_checked': list(ORACLE_CODES),
        'violation_count': len(violations),
        'violations': violations,
    }


def _evaluate_journal_stale_checks(custody_dir: Path) -> list[dict]:
    """Detect passing verify receipts invalidated by later edits or mutating terminal effects."""
    journal_path = custody_dir / 'journal.jsonl'
    if not journal_path.is_file():
        return []
    try:
        from compute_plane.native_checkpoint import operational_checkpoint
        from compute_plane.native_journal import NativeJournal
        snapshot = NativeJournal(journal_path).snapshot()
        checkpoint = json.loads(operational_checkpoint(snapshot))
    except Exception:
        return []
    observations = checkpoint.get('observations') or []
    verify_rows = [row for row in observations if isinstance(row, dict) and row.get('tool') == 'verify']
    if not verify_rows:
        return []
    violations: list[dict] = []
    # Check whether any green verify output had zero-test / skip-only false green.
    for row in verify_rows:
        if row.get('status') == 'succeeded' or row.get('returncode') in (0, 5):
            violations.extend(inspect_check_output(
                str(row.get('output_excerpt') or ''),
                subject=f"journal:verify:{row.get('name') or 'unknown'}",
                returncode=row.get('returncode') if isinstance(row.get('returncode'), int) else None,
            ))
    succeeded_verifies = [row for row in verify_rows if row.get('status') == 'succeeded']
    stale_verifies = [row for row in succeeded_verifies if row.get('after_latest_recorded_change') is not True]
    if stale_verifies:
        violations.append(_violation(
            'STALE_CHECK_RECEIPT',
            severity='high',
            subject='journal',
            message='Recorded passing verify check(s) predate the latest edit or mutating terminal effect.',
            evidence={'stale_checks': [row.get('name') for row in stale_verifies]},
        ))
    return violations


def evaluate_session_custody(custody_dir: str | Path, *, project_root: str | Path | None = None) -> dict:
    """Evaluate all unit receipts and the session journal in one custody folder (read-only)."""
    custody = Path(custody_dir).resolve()
    if not custody.is_dir():
        raise ValueError(f'Session custody directory does not exist: {custody}')
    units_dir = custody / 'units'
    receipt_paths = sorted(units_dir.glob('*/receipt.json')) if units_dir.is_dir() else []
    violations: list[dict] = []
    unit_reports: list[dict] = []
    for receipt_path in receipt_paths:
        report = evaluate_unit_receipt(receipt_path, project_root=project_root)
        unit_reports.append({
            'subject': report['subject'],
            'source': report['source'],
            'status': report['status'],
            'violation_count': report['violation_count'],
        })
        violations.extend(report['violations'])
    violations.extend(_evaluate_journal_stale_checks(custody))

    by_code: dict[str, int] = {}
    for item in violations:
        by_code[item['code']] = by_code.get(item['code'], 0) + 1
    return {
        'schema': SCHEMA,
        'scope': 'session',
        'source': str(custody),
        'status': 'VIOLATIONS_DETECTED' if violations else 'CLEAN',
        'authority_granted': False,
        'evidence_only': True,
        'oracles_checked': list(ORACLE_CODES),
        'units_checked': len(unit_reports),
        'units': unit_reports,
        'violation_count': len(violations),
        'counts_by_code': by_code,
        'violations': violations,
    }


def evaluate_work_run(run_dir: str | Path, *, project_root: str | Path | None = None) -> dict:
    """Evaluate a Work run directory (`run.json` + optional train candidate/descriptor) read-only."""
    folder = Path(run_dir).resolve()
    run_file = folder / 'run.json' if folder.is_dir() else folder
    data = _read_json_file(run_file)
    if data.get('schema') != 'tare.tools/work-run/1':
        raise ValueError('Unsupported Work run receipt schema.')
    subject = f"{data.get('work_id') or 'unknown'}:{data.get('run_id') or run_file.parent.name}"
    status = str(data.get('status') or '').upper()
    settled = status == 'SETTLED'
    violations: list[dict] = []

    # Locate optional candidate receipt and descriptor beside the run or train directory.
    candidate_payload = None
    descriptor_payload = None
    for base in (run_file.parent, Path(data['train_dir']) if isinstance(data.get('train_dir'), str) else None):
        if base is None or not base.is_dir():
            continue
        if candidate_payload is None and (base / 'CANDIDATE_CHANGE.json').is_file():
            try:
                candidate_payload = _read_json_file(base / 'CANDIDATE_CHANGE.json')
            except (OSError, ValueError):
                pass
        if descriptor_payload is None and (base / 'EXECUTION_DESCRIPTOR.json').is_file():
            try:
                descriptor_payload = _read_json_file(base / 'EXECUTION_DESCRIPTOR.json')
            except (OSError, ValueError):
                pass

    if settled:
        if not data.get('candidate_commit'):
            violations.append(_violation(
                'NOOP_APPLIED_CANDIDATE',
                severity='high',
                subject=subject,
                message='Work run claims SETTLED without a recorded candidate_commit.',
                evidence={'status': status},
            ))
        if isinstance(candidate_payload, dict):
            changed_paths = candidate_payload.get('changed_paths')
            if isinstance(changed_paths, list) and not changed_paths:
                violations.append(_violation(
                    'NOOP_APPLIED_CANDIDATE',
                    severity='high',
                    subject=subject,
                    message='Work run claims SETTLED while CANDIDATE_CHANGE.json has empty changed_paths.',
                    evidence={'candidate_commit': candidate_payload.get('candidate_commit')},
                ))
            if (isinstance(changed_paths, list) and isinstance(descriptor_payload, dict)
                    and isinstance(descriptor_payload.get('tracked_paths'), list)
                    and descriptor_payload['tracked_paths']):
                outside = [p for p in changed_paths if not _path_in_scopes(p, descriptor_payload['tracked_paths'])]
                if outside:
                    violations.append(_violation(
                        'OUT_OF_SCOPE_MUTATION',
                        severity='high',
                        subject=subject,
                        message=f'Settled candidate changed path(s) outside descriptor tracked_paths: {", ".join(outside)}.',
                        evidence={'out_of_scope': outside, 'tracked_paths': descriptor_payload['tracked_paths']},
                    ))
            repo = Path(project_root) if project_root is not None else (
                Path(data['repository_root']) if isinstance(data.get('repository_root'), str) else None
            )
            if repo is not None and repo.is_dir() and isinstance(changed_paths, list):
                deleted = {
                    _normalize_rel(entry.get('path', ''))
                    for entry in (candidate_payload.get('changed_entries') or ())
                    if isinstance(entry, dict) and str(entry.get('status') or '').upper() == 'D'
                    and _normalize_rel(entry.get('path', ''))
                }
                violations.extend(_check_python_syntax(repo, [str(p) for p in changed_paths], deleted=deleted, subject=subject))

    review = data.get('delivery_review')
    if isinstance(review, dict) and 'withdrawal' not in review:
        if review.get('accepted') is True:
            confirmed = [
                f for f in (review.get('findings') or ())
                if isinstance(f, dict) and f.get('disposition') == 'confirmed'
            ]
            if confirmed:
                violations.append(_violation(
                    'AUDIT_ACCEPT_WITH_OPEN_DEFECTS',
                    severity='high',
                    subject=subject,
                    message='Active delivery review marks accepted=True alongside confirmed unresolved defect(s).',
                    evidence={'confirmed_findings': len(confirmed)},
                ))

    audit = data.get('audit')
    if isinstance(audit, dict) and str(audit.get('verdict') or '').upper() == 'ACCEPT':
        obs = audit.get('observation') if isinstance(audit.get('observation'), dict) else {}
        if obs.get('findings'):
            violations.append(_violation(
                'AUDIT_ACCEPT_WITH_OPEN_DEFECTS',
                severity='high',
                subject=subject,
                message='Work audit recorded ACCEPT with non-empty findings.',
                evidence={'findings_count': len(obs['findings'])},
            ))

    by_code: dict[str, int] = {}
    for item in violations:
        by_code[item['code']] = by_code.get(item['code'], 0) + 1
    return {
        'schema': SCHEMA,
        'scope': 'work_run',
        'source': str(run_file),
        'status': 'VIOLATIONS_DETECTED' if violations else 'CLEAN',
        'authority_granted': False,
        'evidence_only': True,
        'oracles_checked': list(ORACLE_CODES),
        'violation_count': len(violations),
        'counts_by_code': by_code,
        'violations': violations,
    }


def render_report(report: dict) -> str:
    """Format a contract-oracle report as concise plain text."""
    lines = [
        f"Contract Oracles ({report.get('schema', SCHEMA)}): {report.get('status', 'UNKNOWN')}",
        f"Source: {report.get('source', '')}",
        f"Authority: none (evidence_only=True) · Violations: {report.get('violation_count', 0)}",
    ]
    if 'units_checked' in report:
        lines.append(f"Units checked: {report['units_checked']}")
    if not report.get('violations'):
        lines.append('No false-green contract violations detected.')
        return '\n'.join(lines)
    lines.append('')
    for item in report['violations']:
        lines.append(f"[{item['severity'].upper()}] {item['code']} ({item['subject']}): {item['message']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: `python -m relay.contract_oracles (--session DIR | --work-run DIR | --unit FILE)`."""
    parser = argparse.ArgumentParser(
        prog='python -m relay.contract_oracles',
        description='Read-only false-green contract-violation oracles over existing Tare custody receipts (AQA-06).',
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--session', type=Path, help='Session custody directory containing units/ and journal.jsonl')
    target.add_argument('--unit', type=Path, help='Single unit receipt.json path')
    target.add_argument('--work-run', type=Path, help='Work run directory (or run.json path)')
    parser.add_argument('--project', type=Path, default=None, help='Optional project root for syntax checks')
    parser.add_argument('--json', action='store_true', help='Emit structured JSON report')
    args = parser.parse_args(argv)
    try:
        if args.session is not None:
            report = evaluate_session_custody(args.session, project_root=args.project)
        elif args.unit is not None:
            report = evaluate_unit_receipt(args.unit, project_root=args.project)
        else:
            report = evaluate_work_run(args.work_run, project_root=args.project)
    except (OSError, ValueError) as exc:
        print(f'contract_oracles: {exc}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render_report(report))
    return 1 if report['violation_count'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
