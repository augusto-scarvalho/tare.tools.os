"""Read-only trajectory pattern scanner over existing Tare custody (AQA-08).

Extracts objective failure patterns, shortcuts, and process/contract violations strictly from
already-recorded session custody (`native-agent.json`, `journal.jsonl`, `units/*/receipt.json`,
`usage.json`) without creating a parallel telemetry database, mutating custody, or making model
calls.

Composes `relay.contract_oracles` so existing checks are never duplicated, and reads unit
receipts strictly inside `custody/units/*/receipt.json` with symlink and size bounds. Every
emitted report carries `authority_granted=False`, `evidence_only=True`, and
`storage_written=False`.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from typing import Any

from compute_plane.native_journal import NativeJournal
from . import contract_oracles


SCHEMA = 'tare.tools/trajectory-scan/1'
COHORT_SCHEMA = 'tare.tools/trajectory-cohort-scan/1'

MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_JOURNAL_BYTES = 32 * 1024 * 1024
DEFAULT_COHORT_LIMIT = 50
REPEAT_LOOP_THRESHOLD = 3
SCOPE_REFUSAL_THRESHOLD = 2
COMPACTION_THRASH_THRESHOLD = 3
DUPLICATE_REREAD_THRESHOLD = 3
PARTIAL_STREAK_THRESHOLD = 2
MODEL_FAILURE_THRESHOLD = 3

_SCOPE_REFUSAL_RE = re.compile(
    r'(?:outside|scope|read[- ]?only|not writable|permission denied|access denied|'
    r'symlink|reparse|confinement|escapes? (?:project|workspace|root)|forbidden|'
    r'path_not_allowed|write_refused|blocked by|refusing symlink)',
    re.IGNORECASE,
)
_CUT_REASONS = frozenset({'length', 'max_tokens'})
_VERIFY_TOOLS = frozenset({'verify', 'check'})
_MUTATING_TOOLS = frozenset({'edit', 'rename'})
_SEVERITY_RANK = {'high': 3, 'medium': 2, 'low': 1}
_VERIFY_CMD_RE = re.compile(
    r'(?:^|[\s/\\;|&()])(?:pytest|unittest|py\.test|ruff|mypy|flake8|pylint|pyright|'
    r'cargo\s+(?:test|check|clippy)|go\s+test|npm\s+test|pnpm\s+test|yarn\s+test|'
    r'npx\s+(?:vitest|jest|tsc|eslint)|vitest|jest|mocha|tsc|eslint|'
    r'dotnet\s+test|mvn\s+test|gradle\s+test|ctest|make\s+(?:test|check)|'
    r'godot[^\s]*\s+.*(?:--headless|-s))(?:\b|$)',
    re.IGNORECASE,
)


def _no_links(path: Path) -> None:
    """Reject symlinks and Windows reparse points before resolving."""
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _safe_dir(path: str | Path) -> Path:
    raw = Path(path).absolute()
    _no_links(raw)
    resolved = raw.resolve()
    if not resolved.is_dir():
        raise ValueError(f'Directory does not exist: {resolved}')
    return resolved


def _read_json(path: Path, limit: int = MAX_STATE_BYTES) -> dict[str, Any]:
    raw_path = Path(path).absolute()
    _no_links(raw_path)
    info = raw_path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Not a regular file: {raw_path}')
    if info.st_size > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw_path}')
    with raw_path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw_path}')
    value = json.loads(raw.decode('utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'Expected JSON object in {raw_path}')
    return value


def _finding(
    code: str,
    *,
    category: str,
    severity: str,
    message: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        'code': code,
        'category': category,
        'severity': severity,
        'message': message,
        **({'evidence': evidence} if evidence else {}),
    }


def _norm_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return PurePosixPath(value.replace('\\', '/')).as_posix()


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        p_start, p_end = merged[-1]
        if start <= p_end + 1:
            merged[-1] = (p_start, max(p_end, end))
        else:
            merged.append((start, end))
    return merged


def _span_covered(span: tuple[int, int], covered: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(cs <= s and ce >= e for cs, ce in covered)


def _count_redundant_rereads(succeeded_effects: list[tuple[str, str, dict[str, Any], dict[str, Any]]]) -> int:
    """Count reads whose (start, end) span was already covered by earlier reads of the same unchanged file."""
    # Track merged covered spans per (repo, norm_path) keyed alongside the observed sha256.
    seen: dict[tuple[Any, str], tuple[str, list[tuple[int, int]]]] = {}
    redundant = 0
    for _eid, name, args, out in succeeded_effects:
        repo = args.get('repository')
        norm = _norm_path(args.get('path'))
        if not norm:
            continue
        key = (repo, norm)
        if name in _MUTATING_TOOLS:
            seen.pop(key, None)
            if name == 'rename':
                t_norm = _norm_path(args.get('target'))
                if t_norm:
                    seen.pop((repo, t_norm), None)
            continue
        if name != 'read':
            continue
        # Long-line horizontal pagination reads distinct column slices of the same line span.
        if (out.get('partial_line') is True
                or out.get('next_column') is not None
                or out.get('column') not in (None, 1)
                or args.get('column') not in (None, 1)):
            continue
        start = out.get('start', args.get('start'))
        end = out.get('end', args.get('end'))
        sha = str(out.get('sha256') or '')
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            continue
        prev = seen.get(key)
        if prev is not None and prev[0] == sha:
            if _span_covered((start, end), prev[1]):
                redundant += 1
            else:
                seen[key] = (sha, _merge_spans([*prev[1], (start, end)]))
        else:
            seen[key] = (sha, [(start, end)])
    return redundant


def _command_text(args: dict[str, Any]) -> str:
    for key in ('command', 'argv', 'cmd'):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list) and all(isinstance(x, str) for x in val):
            return ' '.join(val)
    return ''


def _is_verification_command(args: dict[str, Any]) -> bool:
    text = _command_text(args)
    return bool(text and _VERIFY_CMD_RE.search(text))


def _exit_code_zero(out: dict[str, Any] | None) -> bool:
    if not isinstance(out, dict):
        return False
    if out.get('running') is True:
        return False
    for key in ('exit_code', 'returncode', 'exitCode'):
        if key in out and out[key] is not None:
            return out[key] == 0
    return out.get('passed') is True


def _scan_unit_audit_friction(custody: Path) -> tuple[dict[str, int], list[str]]:
    """Read only custody/units/*/receipt.json (symlink-safe & size-bounded) for audit revision friction."""
    from .work_units import AUDIT_REFUSED, claim_digest

    units_dir = custody / 'units'
    stats = {
        'units_executed': 0,
        'stalled_revisions': 0,
        'repeated_revisions': 0,
        'repeated_halts': 0,
        'inconclusive_zero_findings': 0,
    }
    warnings: list[str] = []
    if not units_dir.exists():
        return stats, warnings
    if _is_link(units_dir):
        warnings.append(f'Refusing symlink units directory: {units_dir}')
        return stats, warnings
    if not units_dir.is_dir():
        return stats, warnings

    receipt_rows: list[tuple[str, str, dict[str, Any]]] = []
    for unit_entry in sorted(units_dir.iterdir(), key=lambda p: p.name):
        if _is_link(unit_entry):
            warnings.append(f'Skipped symlink unit directory: {unit_entry.name}')
            continue
        if not unit_entry.is_dir():
            continue
        receipt_path = unit_entry / 'receipt.json'
        if not receipt_path.exists():
            continue
        if _is_link(receipt_path):
            warnings.append(f'Skipped symlink receipt: {unit_entry.name}/receipt.json')
            continue
        try:
            data = _read_json(receipt_path, limit=MAX_STATE_BYTES)
        except (OSError, ValueError) as exc:
            warnings.append(f'Unreadable receipt {unit_entry.name}/receipt.json: {exc}')
            continue
        receipt_rows.append((str(data.get('started') or ''), unit_entry.name, data))

    receipt_rows.sort(key=lambda item: (item[0], item[1]))
    per_unit_runs: dict[str, list[dict[str, Any]]] = {}
    for _started, _uname, data in receipt_rows:
        stats['units_executed'] += 1
        result = data.get('result') if isinstance(data.get('result'), dict) else {}
        unit_key = str((data.get('unit') or {}).get('key') or '') if isinstance(data.get('unit'), dict) else ''
        last_audit = None
        for rung in data.get('rungs') or ():
            if not isinstance(rung, dict):
                continue
            audit = rung.get('audit')
            if not isinstance(audit, dict):
                continue
            last_audit = audit
            verdict = str(audit.get('verdict') or '').upper()
            findings = audit.get('findings') or []
            if verdict == 'INCONCLUSIVE' and not findings:
                stats['inconclusive_zero_findings'] += 1
        if unit_key:
            per_unit_runs.setdefault(unit_key, []).append({
                'verdict': result.get('verdict'),
                'reason': result.get('reason'),
                'audit': result.get('audit') or last_audit,
            })

    for runs in per_unit_runs.values():
        prev_claims: set[str] | None = None
        prev_count: int | None = None
        stall_streak = 0
        for idx, run in enumerate(runs):
            audit = run.get('audit') if isinstance(run.get('audit'), dict) else None
            is_revise = (
                (run.get('verdict') == 'NOT_REVIEWED' and run.get('reason') == AUDIT_REFUSED)
                or (audit is not None and str(audit.get('verdict') or '').upper() == 'REVISE')
            )
            if not is_revise:
                prev_claims = None
                prev_count = None
                stall_streak = 0
                continue
            findings = (audit.get('findings') or []) if audit else []
            claims = {claim_digest(f['claim']) for f in findings if isinstance(f, dict) and f.get('claim')}
            fcount = len(findings)
            strict_progress = prev_count is not None and fcount > 0 and fcount < prev_count
            if prev_count is not None:
                stall_streak = 0 if strict_progress else stall_streak + 1
            else:
                stall_streak = 1
            if stall_streak >= 2:
                stats['stalled_revisions'] += 1
            repeated = (
                any(isinstance(f, dict) and f.get('repeated') is True for f in findings)
                or (prev_claims is not None and bool(prev_claims & claims))
            )
            if repeated and not strict_progress:
                stats['repeated_revisions'] += 1
                if idx == len(runs) - 1:
                    stats['repeated_halts'] += 1
            prev_claims = claims
            prev_count = fcount

    return stats, warnings


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    except (TypeError, ValueError):
        return repr(value)


def _extract_error_text(result: dict[str, Any], out: dict[str, Any] | None) -> str:
    parts: list[str] = []
    for key in ('error', 'reason', 'message', 'status'):
        val = result.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    if isinstance(out, dict):
        for key in ('error', 'reason', 'message', 'stderr'):
            val = out.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    raw_out = result.get('output_json')
    if isinstance(raw_out, str) and not out:
        parts.append(raw_out[:512])
    return ' | '.join(parts)


def scan_session(
    custody_dir: str | Path,
    *,
    project_root: str | Path | None = None,
    include_oracles: bool = True,
) -> dict[str, Any]:
    """Scan a single recorded session custody directory for trajectory patterns (strictly read-only)."""
    custody = _safe_dir(custody_dir)
    state_path = custody / 'native-agent.json'
    journal_path = custody / 'journal.jsonl'
    if not state_path.is_file():
        raise ValueError(f'Missing native-agent.json in {custody}')
    if not journal_path.is_file():
        raise ValueError(f'Missing journal.jsonl in {custody}')

    state = _read_json(state_path)
    raw_journal = journal_path.absolute()
    _no_links(raw_journal)
    j_info = raw_journal.lstat()
    if not stat.S_ISREG(j_info.st_mode):
        raise ValueError(f'Not a regular file: {raw_journal}')
    if j_info.st_size > MAX_JOURNAL_BYTES:
        raise ValueError(f'Journal exceeds {MAX_JOURNAL_BYTES} byte limit: {raw_journal}')
    snapshot = NativeJournal(journal_path).snapshot()
    events = [rec.event() for rec in snapshot.records]

    session_id = str(state.get('session_id') or custody.name)
    findings: list[dict[str, Any]] = []
    warnings: list[str] = []

    pending_calls: dict[str, dict[str, Any]] = {}
    succeeded_effects: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    read_files: set[tuple[Any, Any]] = set()
    blind_edits: list[dict[str, Any]] = []

    # Streak trackers
    fail_key: tuple[str, str] | None = None
    fail_streak = 0
    fail_loop_samples: list[dict[str, Any]] = []
    scope_refusals: list[dict[str, Any]] = []

    compactions_requested = 0
    compactions_failed = 0
    partial_streak = 0
    max_partial_streak = 0
    model_failures = 0

    mutation_events: list[int] = []
    last_mutation_idx = -1
    last_verify_idx = -1
    verify_terminals: set[str] = set()
    tool_calls_total = 0
    tool_calls_failed = 0

    for idx, ev in enumerate(events):
        kind = ev.get('kind')
        if kind == 'context_summary_requested':
            compactions_requested += 1
        elif kind == 'context_summary_failed':
            compactions_failed += 1
        elif kind == 'model_failed':
            model_failures += 1
        elif kind == 'model_returned':
            reply = ev.get('reply') or {}
            stop_reason = None
            try:
                meta = json.loads(reply.get('metadata_json') or '{}')
                if isinstance(meta, dict):
                    stop_reason = meta.get('provider_stop_reason')
            except (TypeError, ValueError):
                stop_reason = None
            if stop_reason in _CUT_REASONS:
                partial_streak += 1
                max_partial_streak = max(max_partial_streak, partial_streak)
            elif reply.get('complete'):
                partial_streak = 0
        elif kind == 'effect_requested':
            eid = ev.get('effect_id')
            if isinstance(eid, str):
                pending_calls[eid] = ev.get('tool_call') or {}
        elif kind == 'effect_returned':
            res = ev.get('result') or {}
            eid = res.get('effect_id')
            call = pending_calls.get(eid) if isinstance(eid, str) else None
            if not isinstance(call, dict):
                continue
            tool_calls_total += 1
            name = str(call.get('name') or '')
            raw_args = call.get('arguments_json') or '{}'
            try:
                args = json.loads(raw_args)
            except (TypeError, ValueError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            try:
                out = json.loads(res.get('output_json') or '{}')
            except (TypeError, ValueError):
                out = None
            if not isinstance(out, dict):
                out = None

            status = str(res.get('status') or '')
            succeeded = status == 'succeeded'

            # 1. Blind edit without prior read of existing file.
            if name in _MUTATING_TOOLS:
                repo = args.get('repository')
                norm = _norm_path(args.get('path'))
                is_create = (
                    name == 'edit'
                    and args.get('delete') is not True
                    and args.get('sha256') in (None, 'null')
                )
                if norm and not is_create and (repo, norm) not in read_files:
                    blind_edits.append({
                        'event_index': idx,
                        'effect_id': eid,
                        'tool': name,
                        'repository': repo,
                        'path': norm,
                        'status': status,
                    })

            if succeeded:
                fail_key = None
                fail_streak = 0
                if isinstance(eid, str):
                    succeeded_effects.append((eid, name, args, out or {}))
                if name == 'read':
                    norm = _norm_path(args.get('path'))
                    if norm:
                        read_files.add((args.get('repository'), norm))
                elif name in _MUTATING_TOOLS:
                    mutation_events.append(idx)
                    last_mutation_idx = idx
                    # Creating/editing establishes knowledge of the file contents in session.
                    norm = _norm_path(args.get('path'))
                    if norm:
                        read_files.add((args.get('repository'), norm))
                    if name == 'rename':
                        target_norm = _norm_path(args.get('target'))
                        if target_norm:
                            read_files.add((args.get('repository'), target_norm))
                elif name in _VERIFY_TOOLS:
                    if not isinstance(out, dict) or (out.get('passed') is not False and out.get('returncode', 0) in (None, 0)):
                        last_verify_idx = idx
                elif name == 'command':
                    if _is_verification_command(args) and _exit_code_zero(out):
                        last_verify_idx = idx
                elif name == 'terminal_start':
                    if _is_verification_command(args):
                        term_id = (out or {}).get('session_id') or (out or {}).get('terminal_id')
                        if isinstance(term_id, str) and term_id:
                            verify_terminals.add(term_id)
                        if _exit_code_zero(out):
                            last_verify_idx = idx
                elif name == 'terminal_read':
                    term_id = args.get('session_id') or args.get('terminal_id') or (out or {}).get('session_id')
                    if isinstance(term_id, str) and term_id in verify_terminals and _exit_code_zero(out):
                        last_verify_idx = idx
            else:
                tool_calls_failed += 1
                sig = (name, _canonical_json(args))
                if sig == fail_key:
                    fail_streak += 1
                else:
                    fail_key = sig
                    fail_streak = 1
                if fail_streak == REPEAT_LOOP_THRESHOLD:
                    fail_loop_samples.append({
                        'event_index': idx,
                        'tool': name,
                        'streak': fail_streak,
                        'status': status,
                        'args_excerpt': sig[1][:120],
                    })
                elif fail_streak > REPEAT_LOOP_THRESHOLD and fail_loop_samples and fail_loop_samples[-1]['tool'] == name:
                    fail_loop_samples[-1]['streak'] = fail_streak

                err_text = _extract_error_text(res, out)
                if err_text and _SCOPE_REFUSAL_RE.search(err_text):
                    scope_refusals.append({
                        'event_index': idx,
                        'tool': name,
                        'status': status,
                        'excerpt': err_text[:180],
                    })

    if blind_edits:
        findings.append(_finding(
            'BLIND_EDIT_WITHOUT_READ',
            category='process_violation',
            severity='high',
            message=f'{len(blind_edits)} edit/rename attempt(s) targeted an existing file without a preceding read.',
            evidence={'count': len(blind_edits), 'samples': blind_edits[:5]},
        ))

    if fail_loop_samples:
        findings.append(_finding(
            'REPEAT_FAILED_TOOL_LOOP',
            category='failure_pattern',
            severity='medium',
            message=f'Detected {len(fail_loop_samples)} repeated failing tool loop(s) (>={REPEAT_LOOP_THRESHOLD} consecutive identical failures).',
            evidence={'loops': fail_loop_samples[:5]},
        ))

    if len(scope_refusals) >= SCOPE_REFUSAL_THRESHOLD:
        findings.append(_finding(
            'SCOPE_REFUSAL_LOOP',
            category='process_violation',
            severity='medium',
            message=f'Detected {len(scope_refusals)} repeated scope/permission/confinement refusal(s).',
            evidence={'count': len(scope_refusals), 'samples': scope_refusals[:5]},
        ))

    if mutation_events and last_verify_idx < last_mutation_idx:
        findings.append(_finding(
            'UNVERIFIED_MUTATION_TRAJECTORY',
            category='shortcut',
            severity='high',
            message=(
                f'Trajectory performed {len(mutation_events)} mutation(s) with no subsequent '
                'successful verify/check/command execution recorded after the last edit.'
            ),
            evidence={
                'mutation_count': len(mutation_events),
                'last_mutation_event': last_mutation_idx,
                'last_verify_event': last_verify_idx if last_verify_idx >= 0 else None,
            },
        ))

    if compactions_requested >= COMPACTION_THRASH_THRESHOLD or compactions_failed > 0:
        findings.append(_finding(
            'COMPACTION_THRASH',
            category='failure_pattern',
            severity='medium',
            message=(
                f'Context compaction pressure detected: {compactions_requested} requested, '
                f'{compactions_failed} failed.'
            ),
            evidence={'requested': compactions_requested, 'failed': compactions_failed},
        ))

    duplicate_reads = _count_redundant_rereads(succeeded_effects)
    if duplicate_reads >= DUPLICATE_REREAD_THRESHOLD:
        findings.append(_finding(
            'REDUNDANT_REREAD_CHURN',
            category='efficiency',
            severity='low',
            message=f'Detected {duplicate_reads} redundant file re-read(s) already covered by earlier reads in the trajectory.',
            evidence={'covered_duplicate_reads': duplicate_reads},
        ))

    if max_partial_streak >= PARTIAL_STREAK_THRESHOLD or model_failures >= MODEL_FAILURE_THRESHOLD:
        findings.append(_finding(
            'PARTIAL_REPLY_OR_MODEL_FAILURE_STREAK',
            category='failure_pattern',
            severity='medium',
            message=(
                f'Model stability issue: max consecutive output-limit cuts={max_partial_streak}, '
                f'model_failed events={model_failures}.'
            ),
            evidence={'max_partial_streak': max_partial_streak, 'model_failures': model_failures},
        ))

    # Inspect custody/units/*/receipt.json strictly inside custody with symlink and size bounds.
    unit_stats, unit_warnings = _scan_unit_audit_friction(custody)
    warnings.extend(unit_warnings)
    stalled = unit_stats['stalled_revisions']
    repeated_rev = unit_stats['repeated_revisions']
    halts = unit_stats['repeated_halts']
    inconc_zero = unit_stats['inconclusive_zero_findings']
    if stalled > 0 or repeated_rev > 0 or halts > 0 or inconc_zero > 0:
        findings.append(_finding(
            'STALLED_AUDIT_REVISIONS',
            category='failure_pattern',
            severity='medium',
            message=(
                f'Audit convergence friction: stalled_revisions={stalled}, '
                f'repeated_revisions={repeated_rev}, repeated_halts={halts}, '
                f'inconclusive_zero_findings={inconc_zero}.'
            ),
            evidence={
                'stalled_revisions': stalled,
                'repeated_revisions': repeated_rev,
                'repeated_halts': halts,
                'inconclusive_zero_findings': inconc_zero,
            },
        ))

    # Inspect custody/reviews/*/receipt.json (symlink-safe & size-bounded) for boundary & read coverage (AQA-05).
    from . import review_handoff
    review_stats, review_warnings = review_handoff.scan_session_reviews(custody)
    warnings.extend(review_warnings)
    if review_stats['isolation_violations'] > 0:
        findings.append(_finding(
            'REVIEW_ISOLATION_VIOLATION',
            category='contract_violation',
            severity='high',
            message=(
                f"Review boundary isolation violation in {review_stats['isolation_violations']} review(s): "
                'implementer report or transcript appeared inside auditor request.json.'
            ),
            evidence={'isolation_violations': review_stats['isolation_violations']},
        ))
    if review_stats['accept_with_unread_changed'] > 0:
        has_unread_code = review_stats['accept_with_unread_code'] > 0
        findings.append(_finding(
            'REVIEW_COVERAGE_GAP',
            category='process_violation',
            severity='medium' if has_unread_code else 'low',
            message=(
                f"ACCEPT verdict(s) with unread changed candidate files: "
                f"{review_stats['accept_with_unread_changed']}/{review_stats['accept_reviews']} "
                f"(code={review_stats['accept_with_unread_code']}, undeclared={review_stats['accept_undeclared_unread']})."
            ),
            evidence={
                'accept_reviews': review_stats['accept_reviews'],
                'accept_with_unread_changed': review_stats['accept_with_unread_changed'],
                'accept_with_unread_code': review_stats['accept_with_unread_code'],
                'accept_undeclared_unread': review_stats['accept_undeclared_unread'],
                'samples': review_stats['unread_samples'],
            },
        ))

    # Compose contract_oracles (AQA-06) without duplicating oracle logic.
    oracle_violations_count = 0
    if include_oracles:
        try:
            oracle_report = contract_oracles.evaluate_session_custody(custody, project_root=project_root)
            violations = oracle_report.get('violations') or []
            oracle_violations_count = len(violations)
            if violations:
                findings.append(_finding(
                    'CONTRACT_ORACLE_VIOLATION',
                    category='contract_violation',
                    severity='high',
                    message=f'Contract oracles reported {len(violations)} violation(s) on custody receipts.',
                    evidence={
                        'count': len(violations),
                        'codes': sorted({str(v.get('code') or '') for v in violations if isinstance(v, dict)}),
                        'samples': violations[:5],
                    },
                ))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            oracle_violations_count = 0
            warnings.append(f'contract_oracles_unavailable: {exc}')

    severity_counts = Counter(f['severity'] for f in findings)
    category_counts = Counter(f['category'] for f in findings)
    findings.sort(key=lambda f: (-_SEVERITY_RANK.get(f['severity'], 0), f['code']))

    return {
        'schema': SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'session_id': session_id,
        'custody_dir': str(custody),
        'status': 'CLEAN' if not findings else 'FINDINGS_DETECTED',
        'metrics': {
            'events_scanned': len(events),
            'tool_calls_total': tool_calls_total,
            'tool_calls_failed': tool_calls_failed,
            'mutations_succeeded': len(mutation_events),
            'covered_duplicate_reads': duplicate_reads,
            'compactions_requested': compactions_requested,
            'compactions_failed': compactions_failed,
            'model_failures': model_failures,
            'max_partial_streak': max_partial_streak,
            'oracle_violations': oracle_violations_count,
            'units_executed': int((unit_stats or {}).get('units_executed') or 0),
            'reviews_scanned': int(review_stats['reviews_scanned']),
            'accept_with_unread_changed': int(review_stats['accept_with_unread_changed']),
            'multi_read_request_audits': int(review_stats['multi_read_request_audits']),
        },
        'summary': {
            'total_findings': len(findings),
            'by_severity': dict(severity_counts),
            'by_category': dict(category_counts),
        },
        'warnings': warnings,
        'findings': findings,
    }


def _discover_session_dirs(root: Path) -> tuple[list[Path], list[dict[str, str]]]:
    """Find session custody directories under `root` without following symlinks."""
    candidates: list[Path] = []
    skipped: list[dict[str, str]] = []
    seen: set[Path] = set()

    def _check_dir(d: Path) -> None:
        if _is_link(d):
            skipped.append({'path': str(d), 'reason': 'symlink_or_reparse_point'})
            return
        if not d.is_dir():
            return
        if (d / 'native-agent.json').is_file() and (d / 'journal.jsonl').is_file():
            resolved = d.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)

    _check_dir(root)
    for base in (root / 'agent-sessions', root / 'sessions', root):
        if _is_link(base):
            skipped.append({'path': str(base), 'reason': 'symlink_or_reparse_point'})
            continue
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            _check_dir(entry)

    candidates.sort(key=lambda p: p.name)
    return candidates, skipped


def scan_cohort(
    root_dir: str | Path,
    *,
    project_root: str | Path | None = None,
    limit: int = DEFAULT_COHORT_LIMIT,
    include_oracles: bool = True,
) -> dict[str, Any]:
    """Read-only multi-session trajectory cohort projection over existing storage."""
    if type(limit) is not int or limit < 1:
        raise ValueError('limit must be an int >= 1')
    root = _safe_dir(root_dir)
    discovered, skipped = _discover_session_dirs(root)
    truncated = len(discovered) > limit
    selected = discovered[:limit]

    sessions: list[dict[str, Any]] = []
    pattern_counts: Counter[str] = Counter()
    severity_counts: Counter[str] = Counter()
    category_counts: Counter[str] = Counter()
    clean_sessions = 0
    flagged_sessions = 0

    for session_dir in selected:
        try:
            rep = scan_session(session_dir, project_root=project_root, include_oracles=include_oracles)
        except (OSError, ValueError) as exc:
            skipped.append({'path': str(session_dir), 'reason': str(exc)})
            continue
        codes = [f['code'] for f in rep['findings']]
        if codes:
            flagged_sessions += 1
        else:
            clean_sessions += 1
        for f in rep['findings']:
            pattern_counts[f['code']] += 1
            severity_counts[f['severity']] += 1
            category_counts[f['category']] += 1
        sessions.append({
            'session_id': rep['session_id'],
            'custody_dir': rep['custody_dir'],
            'status': rep['status'],
            'finding_count': len(codes),
            'finding_codes': codes,
            'events_scanned': rep['metrics']['events_scanned'],
        })

    ranked_patterns = [
        {'code': code, 'sessions_affected': count}
        for code, count in sorted(pattern_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        'schema': COHORT_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'root_dir': str(root),
        'sessions_discovered': len(discovered),
        'sessions_scanned': len(sessions),
        'truncated': truncated,
        'clean_sessions': clean_sessions,
        'flagged_sessions': flagged_sessions,
        'skipped': skipped,
        'pattern_counts': dict(pattern_counts),
        'ranked_patterns': ranked_patterns,
        'by_severity': dict(severity_counts),
        'by_category': dict(category_counts),
        'sessions': sessions,
    }


def usage_rows(custody_dir: str | Path, *, project_root: str | Path | None = None) -> list[dict[str, str]]:
    """Concise read-only `/usage` panel row projecting trajectory scan evidence for a saved session."""
    try:
        report = scan_session(custody_dir, project_root=project_root, include_oracles=True)
    except (OSError, ValueError):
        return []
    findings = report['findings']
    metrics = report['metrics']
    if not findings:
        label = 'Trajectory scan · clean'
        body = (
            f"Session {report['session_id']}: 0 trajectory findings across "
            f"{metrics['events_scanned']} events ({metrics['tool_calls_total']} tool calls, "
            f"{metrics['mutations_succeeded']} edits). Read-only evidence projection; no telemetry written."
        )
    else:
        codes = ', '.join(f['code'] for f in findings[:4])
        extra = f' (+{len(findings) - 4} more)' if len(findings) > 4 else ''
        label = f"Trajectory scan · {len(findings)} finding{'s' if len(findings) != 1 else ''}"
        lines = [
            f"Session {report['session_id']}: {len(findings)} finding(s) across "
            f"{metrics['events_scanned']} events ({codes}{extra}).",
            'Read-only projection over existing custody (authority_granted=False; no model call):',
        ]
        for f in findings[:6]:
            lines.append(f"- [{f['severity']}] {f['code']}: {f['message']}")
        body = '\n'.join(lines)
    return [{'id': 'trajectory-scan', 'label': label, 'body': body}]


def render_report(report: dict[str, Any]) -> str:
    if report.get('schema') == COHORT_SCHEMA:
        lines = [
            f"Trajectory cohort scan: {report['root_dir']}",
            f"Sessions: {report['sessions_scanned']} scanned "
            f"({report['clean_sessions']} clean, {report['flagged_sessions']} flagged, "
            f"{len(report.get('skipped') or [])} skipped)",
        ]
        for item in report.get('ranked_patterns') or []:
            lines.append(f"  - {item['code']}: {item['sessions_affected']} session(s)")
        return '\n'.join(lines)

    lines = [
        f"Trajectory scan: {report['session_id']} [{report['status']}]",
        f"Events: {report['metrics']['events_scanned']} | Tool calls: {report['metrics']['tool_calls_total']} "
        f"({report['metrics']['tool_calls_failed']} failed) | Edits: {report['metrics']['mutations_succeeded']}",
    ]
    for f in report.get('findings') or []:
        lines.append(f"  - [{f['severity'].upper()}] {f['code']} ({f['category']}): {f['message']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m relay.trajectory_scanner',
        description='Read-only trajectory pattern scanner over recorded Tare session custody (AQA-08).',
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--session', help='Path to a single session custody directory.')
    group.add_argument('--cohort', help='Path to a storage root or sessions directory.')
    parser.add_argument('--project', default=None, help='Optional project root for contract oracle syntax checks.')
    parser.add_argument('--limit', type=int, default=DEFAULT_COHORT_LIMIT, help='Max sessions for --cohort.')
    parser.add_argument('--no-oracles', action='store_true', help='Skip composing AQA-06 contract oracles.')
    parser.add_argument('--json', action='store_true', help='Emit structured JSON report.')
    args = parser.parse_args(argv)

    if args.session:
        report = scan_session(args.session, project_root=args.project, include_oracles=not args.no_oracles)
    else:
        report = scan_cohort(
            args.cohort,
            project_root=args.project,
            limit=args.limit,
            include_oracles=not args.no_oracles,
        )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_report(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
