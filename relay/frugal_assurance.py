"""Read-only Frugal Assurance marginal-value accounting over existing custody receipts (AQA-03 / DEC-04).

Measures audit yield, inconclusive-zero-finding friction, revision progress vs stalls, model escalations,
and finite closure from complete chronological unit receipts and usage journals without skipping mandatory
gates or creating a parallel telemetry store.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path


SCHEMA = 'tare.tools/frugal-assurance/1'


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _receipt_rows(custody: Path):
    """Load all units/*/receipt.json sorted chronologically by (started, path)."""
    units_dir = custody / 'units'
    if not units_dir.is_dir():
        return []
    loaded = []
    for receipt_path in sorted(units_dir.glob('*/receipt.json')):
        data = _read_json(receipt_path)
        if not isinstance(data, dict):
            continue
        started = data.get('started')
        ts = float(started) if type(started) in (int, float) else 0.0
        loaded.append((ts, str(receipt_path), data))
    loaded.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in loaded]


def _unit_audit_and_closure_stats(custody: Path):
    """Compute both audit totals and untruncated per-unit revision closure stats from complete receipts,
    falling back to work.json only for units that have no receipt files on disk."""
    from .work_units import AUDIT_REFUSED, LEDGER, MAX_PROGRESSING_REFUSALS, claim_digest

    receipts = _receipt_rows(custody)
    stats = {
        'units_executed': 0,
        'units_applied': 0,
        'audits_total': 0,
        'accepted': 0,
        'revised': 0,
        'inconclusive': 0,
        'inconclusive_zero_findings': 0,
        'confirmed_defects_total': 0,
        'escalations_triggered': 0,
        'audit_sessions': [],
    }
    per_unit_runs: dict[str, list[dict]] = {}
    for data in receipts:
        stats['units_executed'] += 1
        result = data.get('result') or {}
        if result.get('applied') is True:
            stats['units_applied'] += 1
        if data.get('audit_escalated'):
            stats['escalations_triggered'] += 1
        unit_key = str((data.get('unit') or {}).get('key') or '')
        last_audit = None
        for rung in data.get('rungs') or ():
            if not isinstance(rung, dict):
                continue
            audit = rung.get('audit')
            if not isinstance(audit, dict):
                continue
            last_audit = audit
            stats['audits_total'] += 1
            verdict = str(audit.get('verdict') or '').upper()
            findings = audit.get('findings') or []
            if verdict == 'ACCEPT':
                stats['accepted'] += 1
            elif verdict == 'REVISE':
                stats['revised'] += 1
                stats['confirmed_defects_total'] += len(findings)
            elif verdict == 'INCONCLUSIVE':
                stats['inconclusive'] += 1
                if not findings:
                    stats['inconclusive_zero_findings'] += 1
            session = audit.get('session')
            if isinstance(session, str) and session:
                stats['audit_sessions'].append(Path(session))
        if unit_key:
            per_unit_runs.setdefault(unit_key, []).append({
                'verdict': result.get('verdict'),
                'reason': result.get('reason'),
                'audit': result.get('audit') or last_audit,
            })

    progressed = 0
    stalled = 0
    repeated_revisions = 0
    repeated_halts = 0
    max_refusals = 0

    for runs in per_unit_runs.values():
        prev_claims: set[str] | None = None
        prev_count: int | None = None
        streak = 0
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
                streak = 0
                stall_streak = 0
                continue
            findings = (audit.get('findings') or []) if audit else []
            claims = {claim_digest(f['claim']) for f in findings if isinstance(f, dict) and f.get('claim')}
            fcount = len(findings)
            streak += 1
            if streak > max_refusals:
                max_refusals = streak
            strict_progress = prev_count is not None and fcount > 0 and fcount < prev_count
            if prev_count is not None:
                if strict_progress:
                    progressed += 1
                    stall_streak = 0
                else:
                    stall_streak += 1
            else:
                stall_streak = 1
            if stall_streak >= 2:
                stalled += 1
            repeated = (
                any(isinstance(f, dict) and f.get('repeated') is True for f in findings)
                or (prev_claims is not None and bool(prev_claims & claims))
            )
            if repeated and not strict_progress:
                repeated_revisions += 1
                # Count an effective halt only when the unit stopped here without escalating/continuing.
                if idx == len(runs) - 1:
                    repeated_halts += 1
            prev_claims = claims
            prev_count = fcount

    # Fallback to work.json only for units that have ledger history without receipt files on disk.
    ledger = _read_json(custody / LEDGER)
    if isinstance(ledger, dict):
        for unit_key, entry in (ledger.get('units') or {}).items():
            if unit_key in per_unit_runs or not isinstance(entry, dict):
                continue
            history = [r for r in (entry.get('history') or ()) if isinstance(r, dict)]
            for idx, run in enumerate(history):
                if run.get('progressed') is True:
                    progressed += 1
                if (run.get('stalled_revisions') or 0) >= 2:
                    stalled += 1
                if run.get('repeated') is True and not run.get('progressed'):
                    repeated_revisions += 1
                    if idx == len(history) - 1 and entry.get('state') != 'APPLIED':
                        repeated_halts += 1
                ref = run.get('refusals')
                if isinstance(ref, int) and ref > max_refusals:
                    max_refusals = ref

    stats.update({
        'progressed_revisions': progressed,
        'stalled_revisions': stalled,
        'repeated_revisions': repeated_revisions,
        'repeated_halts': repeated_halts,
        'max_consecutive_refusals': max_refusals,
        'finite_closure_ok': max_refusals <= MAX_PROGRESSING_REFUSALS,
    })
    return stats


def _audit_usage_totals(session_dirs: list[Path]):
    """Sum observed calls, operation time, and USD across recorded audit session usage.json files."""
    calls = 0
    op_ms = 0.0
    usd = Decimal(0)
    unpriced = 0
    observed = 0
    for sdir in session_dirs:
        usage = _read_json(sdir / 'usage.json')
        if not isinstance(usage, dict):
            continue
        observed += 1
        active = [c for c in (usage.get('calls') or ()) if isinstance(c, dict) and c.get('execution') != 'not_started']
        calls += len(active)
        ms = (usage.get('timing') or {}).get('observed_operation_ms')
        if type(ms) in (int, float) and ms >= 0:
            op_ms += float(ms)
        known_usd = (usage.get('known_cost_by_currency') or {}).get('USD')
        if known_usd is not None:
            try:
                usd += Decimal(str(known_usd))
            except InvalidOperation:
                pass
        u = usage.get('unpriced_or_partial_calls')
        if isinstance(u, int) and u > 0:
            unpriced += u
    return {
        'audit_usage_sessions_observed': observed,
        'audit_calls': calls,
        'audit_operation_ms': round(op_ms, 2),
        'audit_usd': str(usd),
        'audit_unpriced_calls': unpriced,
    }


def summarize_custody(custody: str | Path) -> dict:
    """Return a Frugal Assurance summary dict for a single custody directory (read-only, zero inference)."""
    root = Path(custody)
    unit_stats = _unit_audit_and_closure_stats(root)
    audit_sessions = unit_stats.pop('audit_sessions')
    usage = _audit_usage_totals(audit_sessions)
    executed = unit_stats['units_executed']
    yield_rate = round(unit_stats['units_applied'] / executed, 4) if executed else None
    return {
        'schema': SCHEMA,
        'custody': str(root),
        **unit_stats,
        'yield_rate': yield_rate,
        **usage,
        'gates_skipped': 0,
    }


def summarize_storage(storage: str | Path | None = None, *, limit: int = 20) -> dict:
    """Aggregate Frugal Assurance metrics across the most recent agent sessions under `storage`."""
    if storage is None:
        from .native_installation import storage_root
        root = storage_root()
    else:
        root = Path(storage)
    sessions_root = root / 'agent-sessions'
    dirs = []
    if sessions_root.is_dir():
        candidates = [p for p in sessions_root.iterdir() if p.is_dir() and (p / 'units').is_dir()]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        dirs = candidates[:max(0, int(limit))]
    per_session = [summarize_custody(d) for d in dirs]
    sum_keys = (
        'units_executed', 'units_applied', 'audits_total', 'accepted', 'revised',
        'inconclusive', 'inconclusive_zero_findings', 'confirmed_defects_total',
        'escalations_triggered', 'progressed_revisions', 'stalled_revisions',
        'repeated_revisions', 'repeated_halts', 'audit_usage_sessions_observed', 'audit_calls', 'audit_unpriced_calls',
    )
    totals = {k: sum(s[k] for s in per_session) for k in sum_keys}
    total_ms = round(sum(s['audit_operation_ms'] for s in per_session), 2)
    total_usd = str(sum((Decimal(s['audit_usd']) for s in per_session), Decimal(0)))
    executed = totals['units_executed']
    return {
        'schema': SCHEMA,
        'sessions_examined': len(per_session),
        **totals,
        'yield_rate': round(totals['units_applied'] / executed, 4) if executed else None,
        'audit_operation_ms': total_ms,
        'audit_usd': total_usd,
        'finite_closure_ok': all(s['finite_closure_ok'] for s in per_session),
        'gates_skipped': 0,
    }
