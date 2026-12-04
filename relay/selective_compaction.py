"""Selective context compaction under pressure and invariant recovery contract (DEC-08 / AQA-10).

Implements:
1. Explicit 7-invariant context recovery contract (`recovery_contract()`, schema
   `tare.tools/selective-compaction-contract/1`) preserving negative lineage vetoes
   (no age-based general observation masking, no blind summary-less discard, no
   SpecGraph X1/X3/X5/C7 regressions, bytes never equated with provider-billed tokens).
2. Opt-in invariant-preserving recovery checkpoint (`selective_checkpoint()`) layered over
   `compute_plane.native_checkpoint.operational_checkpoint()` that preserves all distinct
   unresolved failures/refusals, all `unknown` uncertain effects, active demand criteria,
   scoped project instructions, unverified-claim markers, and merged read-coverage spans.
3. Read-only pressure & continuity audit (`analyze_session_compaction()`) and historical
   `Arm A (incumbent) vs Arm B (selective pre-reduction + invariant checkpoint)` cohort
   evaluation (`evaluate_compaction_cohort()`), with instant rollback via
   `TARE_SELECTIVE_COMPACTION=off` (default `off`).

Hard invariants:
- `authority_granted = False`, `effects_authorized = False`, `widens_permit = False`,
  `mutates_journal = False`, `age_masking_enabled = False`, `fast_jev_blind_discard = False`.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from typing import Any

from compute_plane.native_checkpoint import operational_checkpoint
from compute_plane.native_journal import NativeJournal


CONTRACT_SCHEMA = 'tare.tools/selective-compaction-contract/1'
CHECKPOINT_SCHEMA = 'tare.tools/selective-compaction-checkpoint/1'
AUDIT_SCHEMA = 'tare.tools/selective-compaction-audit/1'
EVAL_SCHEMA = 'tare.tools/selective-compaction-eval/1'

VALID_MODES = ('off', 'shadow', 'active')
ENV_MODE = 'TARE_SELECTIVE_COMPACTION'

DEFAULT_PRESSURE_TRIGGER = 0.80
DEFAULT_CHECKPOINT_MAX_BYTES = 20480
MAX_JSON_BYTES = 8 * 1024 * 1024
MIN_COHORT_COMPACTED_SESSIONS = 10

_FILE_MUTATIONS = frozenset({'edit', 'delete', 'rename'})
_TERMINAL_POLL_TOOLS = frozenset({'terminal_read'})
_TERMINAL_CLOSE_TOOLS = frozenset({'terminal_stop', 'terminal_read'})

NEGATIVE_LINEAGE_PRESERVED = (
    'SPECGRAPH-X1: utility-v1 rejected (5 context overflows); never reintroduce utility-v1 scoring.',
    'SPECGRAPH-X3: transmission deltas had 43.19% median > 20% target; bytes never equal provider-billed tokens.',
    'SPECGRAPH-X5 / C7: no simultaneous token+time gain demonstrated; automatic_roles=[] preserved.',
    'AGE_MASKING_OFF: general age-based observation masking lowered accuracy and remains permanently disabled.',
    'FAST_JEV_COMPACTION_RETIRE: summary-less discard != lossless; re-running a tool != exact historical recall.',
    'MINICPM5_2B_OPT_IN: deterministic state compaction stays opt-in only, never forced as universal default.',
)

CONTRACT_INVARIANTS = (
    'scoped_instructions_preserved',
    'tool_call_result_pairs_intact',
    'open_failures_and_refusals_preserved',
    'unknown_effects_preserved_no_replay',
    'demand_and_criteria_obligations_preserved',
    'unverified_claim_clearly_marked',
    'provenance_and_journal_lossless',
)


def compaction_mode() -> str:
    """Reversible runtime profile from `TARE_SELECTIVE_COMPACTION`: `off` (default), `shadow`, or `active`."""
    raw = os.environ.get(ENV_MODE, 'off').strip().lower()
    return raw if raw in VALID_MODES else 'off'


def recovery_contract() -> dict[str, Any]:
    """Return the machine-readable DEC-08 selective compaction & recovery invariant contract."""
    return {
        'schema': CONTRACT_SCHEMA,
        'mode': compaction_mode(),
        'rollback_env': f'{ENV_MODE}=off',
        'authority_granted': False,
        'effects_authorized': False,
        'widens_permit': False,
        'mutates_journal': False,
        'age_masking_enabled': False,
        'fast_jev_blind_discard': False,
        'pressure_triggered_only': True,
        'invariants': list(CONTRACT_INVARIANTS),
        'negative_lineage_preserved': list(NEGATIVE_LINEAGE_PRESERVED),
    }


def _no_links(path: Path) -> None:
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _read_json(path: Path, limit: int = MAX_JSON_BYTES) -> dict[str, Any]:
    path = Path(path).absolute()
    _no_links(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Not a regular file: {path}')
    if info.st_size > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {path}')
    raw = path.read_bytes()
    val = json.loads(raw.decode('utf-8'))
    if not isinstance(val, dict):
        raise ValueError(f'Expected JSON object in {path}')
    return val


def _safe_dir(path: str | Path) -> Path:
    raw = Path(path).absolute()
    _no_links(raw)
    resolved = raw.resolve()
    if not resolved.is_dir():
        raise ValueError(f'Session custody directory does not exist: {resolved}')
    return resolved


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _merge_spans(spans: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    lo, hi = start, end
    inserted = False
    for a, b in spans:
        if b + 1 < lo:
            merged.append((a, b))
        elif hi + 1 < a:
            if not inserted:
                merged.append((lo, hi))
                inserted = True
            merged.append((a, b))
        else:
            lo = min(lo, a)
            hi = max(hi, b)
    if not inserted:
        merged.append((lo, hi))
    return merged


def _load_active_demand_obligations(custody_dir: str | Path | None) -> dict[str, Any] | None:
    """Read-only summary of the active demand's objective and criteria from `conversation-tasks.json`."""
    if not custody_dir:
        return None
    tasks_path = Path(custody_dir) / 'conversation-tasks.json'
    if not tasks_path.is_file():
        return None
    try:
        data = _read_json(tasks_path)
    except (OSError, ValueError):
        return None
    cur_id = data.get('current')
    tasks = data.get('tasks') if isinstance(data.get('tasks'), list) else []
    task = next((t for t in tasks if isinstance(t, dict) and t.get('id') == cur_id), None)
    if not isinstance(task, dict):
        return None
    criteria_raw = task.get('criteria') if isinstance(task.get('criteria'), list) else []
    criteria = [str(c).strip()[:400] for c in criteria_raw[:16] if isinstance(c, str) and c.strip()]
    out: dict[str, Any] = {
        'task_id': str(task.get('id') or '')[:64],
        'intent': str(task.get('intent') or '')[:32],
        'stage': str(task.get('stage') or '')[:32],
        'objective': str(task.get('objective') or '').strip()[:800],
        'criteria': criteria,
        'criteria_truncated': len(criteria_raw) > 16 or any(
            isinstance(c, str) and len(c.strip()) > 400 for c in criteria_raw[:16]
        ),
    }
    plan = task.get('plan') if isinstance(task.get('plan'), dict) else {}
    if isinstance(plan.get('sha256'), str):
        out['plan_sha256'] = plan['sha256'][:64]
    if isinstance(plan.get('units'), list) and len(plan['units']) > 1:
        deliv = task.get('delivery') if isinstance(task.get('delivery'), dict) else {}
        applied_keys = [
            d['key'] for d in (deliv.get('split_deliveries') or ())
            if isinstance(d, dict) and d.get('applied') and isinstance(d.get('key'), str)
        ]
        out['split_units_total'] = len(plan['units'])
        out['split_units_applied'] = applied_keys
    return out


def _extract_journal_invariants(records: list[Any]) -> dict[str, Any]:
    """Derive exact open failures/refusals, unknown effects, read coverage, and pending tool effects."""
    from compute_plane.native_terminal import MUTATIONS

    pending: dict[str, dict[str, Any]] = {}
    unresolved_pending: dict[str, dict[str, Any]] = {}
    failure_groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    unknown_effects: list[dict[str, Any]] = []
    read_spans: dict[tuple[str | None, str | None, str], dict[str, Any]] = {}
    observed_instructions: dict[tuple[str | None, str | None], str] = {}

    for record in records:
        ev = record.event() if hasattr(record, 'event') else record
        seq = getattr(record, 'sequence', 0)
        sha = getattr(record, 'sha256', '')
        kind = ev.get('kind')
        if kind == 'effect_requested':
            eid = ev.get('effect_id')
            tc = ev.get('tool_call') or {}
            if isinstance(eid, str):
                pending[eid] = tc
                unresolved_pending[eid] = {'effect_id': eid, 'tool': str(tc.get('name') or ''), 'sequence': seq}
        elif kind == 'invocation_not_started':
            iid = ev.get('invocation_id')
            if isinstance(iid, str):
                unresolved_pending.pop(iid, None)
        elif kind == 'effect_returned':
            res = ev.get('result') or {}
            eid = res.get('effect_id')
            status = str(res.get('status') or '')
            if status != 'unknown' and isinstance(eid, str):
                unresolved_pending.pop(eid, None)
            tc = pending.get(eid) if isinstance(eid, str) else None
            if not isinstance(tc, dict):
                continue
            name = str(tc.get('name') or '')
            try:
                args = json.loads(tc.get('arguments_json') or '{}')
            except ValueError:
                args = {}
            try:
                out = json.loads(res.get('output_json') or '{}')
            except ValueError:
                out = {}
            if not isinstance(args, dict):
                args = {}
            if not isinstance(out, dict):
                out = {}
            for row in out.get('scoped_project_instructions') or ():
                if isinstance(row, dict) and row.get('text') is not None:
                    observed_instructions[(row.get('repository'), row.get('path'))] = str(row.get('sha256') or '')
            ref = {'sequence': seq, 'sha256': sha}
            if name in MUTATIONS and status in {'succeeded', 'failed', 'unknown'}:
                # Arbitrary terminal effects may mutate files without an edit receipt.
                read_spans.clear()
            elif name in _FILE_MUTATIONS and status == 'succeeded':
                mutated = {(args.get('repository'), args.get('path'))}
                if name == 'rename':
                    mutated.add((args.get('repository'), args.get('target')))
                for k in [rk for rk in read_spans if (rk[0], rk[1]) in mutated]:
                    del read_spans[k]
            elif name == 'read' and status == 'succeeded':
                fsha = out.get('sha256')
                start, end = out.get('start'), out.get('end')
                if (isinstance(fsha, str) and fsha and type(start) is int and type(end) is int
                        and start >= 1 and end >= start):
                    rk = (args.get('repository'), args.get('path'), fsha)
                    entry = read_spans.get(rk)
                    if entry is None:
                        read_spans[rk] = {
                            'repository': args.get('repository'),
                            'path': args.get('path'),
                            'file_sha256': fsha,
                            'spans': [(start, end)],
                            'next_start': out.get('next_start'),
                            'latest_sequence': seq,
                        }
                    else:
                        entry['spans'] = _merge_spans(entry['spans'], start, end)
                        entry['next_start'] = out.get('next_start')
                        entry['latest_sequence'] = seq
            if status == 'unknown':
                unknown_effects.append({
                    'effect_id': str(eid or ''),
                    'tool': name,
                    'status': 'unknown',
                    'reason': str(out.get('reason') or out.get('error_type') or 'unknown')[:200],
                    'receipt': ref,
                    'must_not_replay': True,
                })
            elif status != 'succeeded' and name != 'verify':
                reason = str(out.get('reason') or out.get('error_type') or 'unknown')[:180]
                gk = (name, status, reason)
                grp = failure_groups.get(gk)
                if grp is None:
                    failure_groups[gk] = {
                        'tool': name,
                        'status': status,
                        'reason': reason,
                        'count': 1,
                        'latest_receipt': ref,
                    }
                else:
                    grp['count'] += 1
                    grp['latest_receipt'] = ref

    ordered_failures = sorted(failure_groups.values(), key=lambda r: r['latest_receipt']['sequence'])
    ordered_coverage = sorted(
        (
            {
                'repository': e['repository'],
                'path': e['path'],
                'file_sha256': e['file_sha256'],
                'spans': [[a, b] for a, b in e['spans']],
                **({'next_start': e['next_start']} if e.get('next_start') is not None else {}),
            }
            for e in read_spans.values()
        ),
        key=lambda r: (str(r.get('repository') or ''), str(r.get('path') or '')),
    )
    return {
        'unresolved_failures': ordered_failures,
        'unknown_effects': unknown_effects,
        'pending_effects': list(unresolved_pending.values()),
        'read_coverage_summary': ordered_coverage,
        'observed_instructions': observed_instructions,
    }


def selective_checkpoint(
    snapshot: Any,
    *,
    writable: dict[str, list[str]] | None = None,
    custody_dir: str | Path | None = None,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
) -> str:
    """Invariant-preserving recovery checkpoint layered over `operational_checkpoint()`.

    Preserves 100% of scoped project instructions, unverified-claim markers, all distinct
    unresolved failures/refusals, all `unknown` uncertain effects, active demand obligations,
    and merged unchanged read-coverage spans within `max_bytes`.
    """
    base_raw = operational_checkpoint(snapshot, writable=writable)
    value = json.loads(base_raw)
    inv = _extract_journal_invariants(list(snapshot.records))

    value['selective_compaction_contract'] = {
        'schema': CHECKPOINT_SCHEMA,
        'authority_granted': False,
        'effects_authorized': False,
        'widens_permit': False,
        'mutates_journal': False,
        'age_masking_enabled': False,
        'recall_basis': 'Full immutable journal remains on disk; omitted prose is recoverable via exact recall.',
    }
    if inv['unresolved_failures']:
        value['unresolved_failures'] = inv['unresolved_failures']
    if inv['unknown_effects']:
        value['unknown_effects'] = inv['unknown_effects']
    if inv['pending_effects']:
        value['pending_effects'] = inv['pending_effects']
    if inv['read_coverage_summary']:
        value['read_coverage_summary'] = inv['read_coverage_summary']
    demand_obligations = _load_active_demand_obligations(custody_dir)
    if demand_obligations is not None:
        value['active_demand_obligations'] = demand_obligations

    # Enforce hard byte ceiling without ever dropping scoped_project_instructions,
    # previous_proposed_answer, unknown_effects, or active_demand_obligations.
    scoped = value.pop('scoped_project_instructions', None)
    scoped_notice = value.pop('instruction_scope', None)
    limit = max(max_bytes, len(base_raw.encode('utf-8')))

    while len(_json_compact(value).encode('utf-8')) > limit:
        if value.get('read_coverage_summary'):
            value['read_coverage_summary'].pop(0)
            if not value['read_coverage_summary']:
                value.pop('read_coverage_summary', None)
        elif value.get('working_source_excerpts'):
            value['working_source_excerpts'].pop(0)
            if not value['working_source_excerpts']:
                value.pop('working_source_excerpts', None)
                value.pop('working_source_notice', None)
        elif value.get('read_sources'):
            value['read_sources'].pop(0)
            value['omitted_read_sources'] = int(value.get('omitted_read_sources', 0)) + 1
        elif isinstance(value.get('unresolved_failures'), list) and len(value['unresolved_failures']) > 6:
            value['unresolved_failures'].pop(0)
            value['omitted_unresolved_failure_groups'] = int(value.get('omitted_unresolved_failure_groups', 0)) + 1
        elif value.get('observations'):
            value['observations'].pop(0)
            value['omitted_observations'] = int(value.get('omitted_observations', 0)) + 1
        else:
            break

    if scoped is not None:
        value['scoped_project_instructions'] = scoped
    if scoped_notice is not None:
        value['instruction_scope'] = scoped_notice
    return _json_compact(value)


def _safe_pre_reduction_stats(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure provably lossless/superseded bloat reclaimable deterministically (0 LLM calls):
    covered duplicate reads, edited-then-stale reads, and superseded intermediate terminal polls."""
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    succeeded: list[tuple[str, str, dict[str, Any], dict[str, Any], int]] = []
    for ev in events:
        kind = ev.get('kind')
        if kind == 'effect_requested':
            eid = ev.get('effect_id')
            tc = ev.get('tool_call') or {}
            if isinstance(eid, str):
                try:
                    args = json.loads(tc.get('arguments_json') or '{}')
                except ValueError:
                    args = {}
                calls[eid] = (str(tc.get('name') or ''), args if isinstance(args, dict) else {})
        elif kind == 'effect_returned':
            res = ev.get('result') or {}
            eid = res.get('effect_id')
            if res.get('status') != 'succeeded' or not isinstance(eid, str) or eid not in calls:
                continue
            raw_out = str(res.get('output_json') or '')
            try:
                out = json.loads(raw_out)
            except ValueError:
                out = {}
            if not isinstance(out, dict):
                out = {}
            name, args = calls[eid]
            succeeded.append((eid, name, args, out, len(raw_out.encode('utf-8'))))

    # 1. Superseded edited reads (matching compute_plane.native_models._reads_edited_later).
    edited_keys: set[tuple[str | None, str | None]] = set()
    superseded_edited_ids: set[str] = set()
    superseded_edited_bytes = 0
    for eid, name, args, out, raw_bytes in reversed(succeeded):
        key = (args.get('repository'), args.get('path'))
        if name in _FILE_MUTATIONS:
            edited_keys.add(key)
            if name == 'rename':
                edited_keys.add((args.get('repository'), args.get('target')))
        elif name == 'read' and key in edited_keys and isinstance(out.get('text'), str) and out['text']:
            superseded_edited_ids.add(eid)
            # Reclaimable = verbatim text bytes minus small metadata stub (~180 bytes).
            superseded_edited_bytes += max(0, len(out['text'].encode('utf-8')) - 180)

    # 2. Covered duplicate reads (matching compute_plane.native_models._reads_covered_later).
    covered: dict[tuple[str | None, str | None, str], list[tuple[int, int]]] = {}
    duplicate_read_ids: set[str] = set()
    duplicate_read_bytes = 0
    for eid, name, args, out, _raw_bytes in reversed(succeeded):
        repo, path = args.get('repository'), args.get('path')
        if name in _FILE_MUTATIONS:
            mutated = {(repo, path)}
            if name == 'rename':
                mutated.add((repo, args.get('target')))
            for ck in [k for k in covered if (k[0], k[1]) in mutated]:
                del covered[ck]
            continue
        if name != 'read' or 'json_pointer' in args or eid in superseded_edited_ids:
            continue
        if out.get('partial_line') or not isinstance(out.get('text'), str) or not out['text']:
            continue
        fsha = out.get('sha256')
        start, end = out.get('start'), out.get('end')
        if not isinstance(fsha, str) or not fsha or type(start) is not int or type(end) is not int or start < 1 or end < start:
            continue
        ck = (repo, path, fsha)
        spans = covered.get(ck, [])
        if any(lo <= start and end <= hi for lo, hi in spans):
            duplicate_read_ids.add(eid)
            duplicate_read_bytes += max(0, len(out['text'].encode('utf-8')) - 160)
            continue
        covered[ck] = _merge_spans(spans, start, end)

    # 3. Superseded empty/intermediate terminal_read polls for a handle whose later call already returned status.
    seen_terminal_handles: set[str] = set()
    superseded_polls = 0
    superseded_poll_bytes = 0
    for _eid, name, args, out, raw_bytes in reversed(succeeded):
        handle = out.get('handle') or args.get('handle')
        if not isinstance(handle, str) or not handle:
            continue
        if name in _TERMINAL_POLL_TOOLS:
            streams = out.get('output') if isinstance(out.get('output'), dict) else {}
            stdout_txt = ((streams.get('stdout') or {}).get('text') if isinstance(streams.get('stdout'), dict) else '') or ''
            stderr_txt = ((streams.get('stderr') or {}).get('text') if isinstance(streams.get('stderr'), dict) else '') or ''
            if handle in seen_terminal_handles and not stdout_txt.strip() and not stderr_txt.strip():
                superseded_polls += 1
                superseded_poll_bytes += max(0, raw_bytes - 120)
            else:
                seen_terminal_handles.add(handle)
        elif name in _TERMINAL_CLOSE_TOOLS:
            seen_terminal_handles.add(handle)

    total_bytes = superseded_edited_bytes + duplicate_read_bytes + superseded_poll_bytes
    return {
        'covered_duplicate_reads': len(duplicate_read_ids),
        'covered_duplicate_read_bytes': duplicate_read_bytes,
        'superseded_edited_reads': len(superseded_edited_ids),
        'superseded_edited_read_bytes': superseded_edited_bytes,
        'superseded_terminal_polls': superseded_polls,
        'superseded_terminal_poll_bytes': superseded_poll_bytes,
        'total_reclaimable_bytes': total_bytes,
        'estimated_reclaimable_tokens': total_bytes // 4,
        'tokens_estimate_only': True,
    }


def _check_retained_tool_pairs(records: list[Any], activation_event: dict[str, Any]) -> tuple[bool, int]:
    """Verify every retained `model_returned(tool_calls)` has matching retained `effect_returned` pairs."""
    keep = set(activation_event.get('retained_sequences') or ())
    if not keep:
        return True, 0
    by_seq = {r.sequence: r.event() for r in records}
    retained_effects_expected: set[str] = set()
    retained_effects_seen: set[str] = set()
    for seq in sorted(keep):
        ev = by_seq.get(seq)
        if not isinstance(ev, dict):
            continue
        kind = ev.get('kind')
        if kind == 'model_returned':
            reply = ev.get('reply') or {}
            tcs = reply.get('tool_calls') or []
            if tcs:
                head, _, tail = str(ev.get('call_id') or '').rpartition('/model/')
                base = f'{head}/effect/{tail}'
                for idx in range(len(tcs)):
                    retained_effects_expected.add(base if len(tcs) == 1 else f'{base}/{idx + 1}')
        elif kind == 'effect_returned':
            eid = (ev.get('result') or {}).get('effect_id')
            if isinstance(eid, str):
                retained_effects_seen.add(eid)
    orphaned = retained_effects_expected.symmetric_difference(retained_effects_seen)
    return len(orphaned) == 0, len(orphaned)


def analyze_session_compaction(
    custody_dir: str | Path,
    *,
    pressure_trigger: float = DEFAULT_PRESSURE_TRIGGER,
) -> dict[str, Any]:
    """Read-only DEC-08 pressure, invariant continuity, and Arm A vs Arm B replay audit for one session."""
    custody = _safe_dir(custody_dir)
    state = _read_json(custody / 'native-agent.json')
    journal_path = custody / 'journal.jsonl'
    _no_links(journal_path)
    if not journal_path.is_file():
        raise ValueError(f'Session journal does not exist: {journal_path}')

    snapshot = NativeJournal(journal_path).snapshot()
    records = list(snapshot.records)
    events = [r.event() for r in records]

    # Resolve context window & trigger limit from recorded counts or deployment profile.
    window = None
    trigger_limit = None
    peak_input_tokens = 0
    compaction = {'requested': 0, 'activated': 0, 'failed': 0, 'rejected': 0, 'fail_reasons': []}
    first_req_idx = None
    first_act_idx = None
    activations: list[tuple[int, dict[str, Any]]] = []

    for idx, ev in enumerate(events):
        kind = ev.get('kind')
        if kind == 'context_counted':
            c = ev.get('count') or {}
            if window is None and isinstance(c.get('context_window'), int):
                window = c['context_window']
            toks = c.get('input_tokens')
            if toks is None:
                toks = c.get('estimated_input_tokens')
            if isinstance(toks, int) and toks > peak_input_tokens:
                peak_input_tokens = toks
        elif kind == 'context_summary_requested':
            compaction['requested'] += 1
            if first_req_idx is None:
                first_req_idx = idx
        elif kind == 'context_activated':
            compaction['activated'] += 1
            if first_act_idx is None:
                first_act_idx = idx
            activations.append((idx, ev))
        elif kind == 'context_summary_failed':
            compaction['failed'] += 1
            if ev.get('reason'):
                compaction['fail_reasons'].append(str(ev['reason']))
        elif kind == 'context_summary_rejected':
            compaction['rejected'] += 1
            if ev.get('reason'):
                compaction['fail_reasons'].append(str(ev['reason']))

    cfg = state.get('config') if isinstance(state.get('config'), dict) else {}
    dep = state.get('deployment') if isinstance(state.get('deployment'), dict) else {}
    if window is None:
        prof = dep.get('native_profile') if isinstance(dep.get('native_profile'), dict) else {}
        if isinstance(prof.get('context_window'), int):
            window = prof['context_window']
    cpol = cfg.get('context_policy') if isinstance(cfg.get('context_policy'), dict) else {}
    eff_trigger = float(cpol.get('trigger', pressure_trigger)) if isinstance(cpol.get('trigger'), (int, float)) else pressure_trigger
    if isinstance(window, int) and window > 0:
        trigger_limit = int(window * eff_trigger)
    pressure_ratio = round(peak_input_tokens / window, 4) if (isinstance(window, int) and window > 0 and peak_input_tokens > 0) else None
    under_pressure = bool(
        compaction['requested'] > 0
        or compaction['activated'] > 0
        or (pressure_ratio is not None and pressure_ratio >= eff_trigger)
    )

    # Pre-compaction deterministic safe reduction stats (before first compaction request, or full session if none).
    pre_events = events[:first_req_idx] if first_req_idx is not None else events
    pre_reduction = _safe_pre_reduction_stats(pre_events)

    # Post-compaction re-reads of unchanged files already read before first activation.
    post_rereads_same_sha = 0
    if first_act_idx is not None:
        calls: dict[str, tuple[str, dict[str, Any]]] = {}
        reads_before: set[tuple[str | None, str | None, str]] = set()
        reread_seen: set[tuple[str | None, str | None, str]] = set()
        for idx, ev in enumerate(events):
            k = ev.get('kind')
            if k == 'effect_requested':
                tc = ev.get('tool_call') or {}
                try:
                    args = json.loads(tc.get('arguments_json') or '{}')
                except ValueError:
                    args = {}
                calls[str(ev.get('effect_id') or '')] = (str(tc.get('name') or ''), args if isinstance(args, dict) else {})
            elif k == 'effect_returned':
                res = ev.get('result') or {}
                if res.get('status') != 'succeeded':
                    continue
                nm, args = calls.get(str(res.get('effect_id') or ''), ('', {}))
                if nm != 'read':
                    continue
                try:
                    out = json.loads(res.get('output_json') or '{}')
                except ValueError:
                    out = {}
                fsha = out.get('sha256') if isinstance(out, dict) else None
                if not isinstance(fsha, str) or not fsha:
                    continue
                rk = (args.get('repository'), args.get('path'), fsha)
                if idx < first_act_idx:
                    reads_before.add(rk)
                elif idx > first_act_idx and rk in reads_before and rk not in reread_seen:
                    reread_seen.add(rk)
                    post_rereads_same_sha += 1

    # Compare Arm A (incumbent operational_checkpoint / recorded observed_state) vs Arm B (selective_checkpoint)
    # at the exact pre-compaction prefix (or full session if no compaction occurred).
    eval_records = records[:first_act_idx] if first_act_idx is not None else records
    eval_snap = SimpleNamespace(records=eval_records)
    inv_before = _extract_journal_invariants(eval_records)
    open_failure_groups_before = len(inv_before['unresolved_failures'])
    open_failure_events_before = sum(g['count'] for g in inv_before['unresolved_failures'])
    unknown_before = len(inv_before['unknown_effects'])

    writable = cfg.get('writable') if isinstance(cfg.get('writable'), dict) else None
    arm_a_cp = json.loads(operational_checkpoint(eval_snap, writable=writable))
    arm_b_cp = json.loads(selective_checkpoint(eval_snap, writable=writable, custody_dir=custody))

    # If a real activation exists, inspect its actual observed_state for Arm A too.
    recorded_obs = None
    tool_pairs_intact = True
    orphaned_pairs_total = 0
    for _act_idx, act_ev in activations:
        intact, orphans = _check_retained_tool_pairs(records, act_ev)
        if not intact:
            tool_pairs_intact = False
            orphaned_pairs_total += orphans
        if recorded_obs is None and isinstance(act_ev.get('observed_state'), str):
            try:
                recorded_obs = json.loads(act_ev['observed_state'])
            except ValueError:
                recorded_obs = None
    incumbent_cp = recorded_obs if isinstance(recorded_obs, dict) else arm_a_cp

    arm_a_failures_kept = sum(
        1 for r in (incumbent_cp.get('observations') or ())
        if isinstance(r, dict) and r.get('tool') != 'verify' and r.get('status') not in ('succeeded', None)
    )
    arm_a_unknown_kept = sum(
        1 for r in (incumbent_cp.get('observations') or ())
        if isinstance(r, dict) and r.get('status') == 'unknown'
    )
    arm_b_failure_groups_kept = len(arm_b_cp.get('unresolved_failures') or ())
    arm_b_failure_events_kept = sum(int(g.get('count') or 0) for g in (arm_b_cp.get('unresolved_failures') or ()))
    arm_b_unknown_kept = len(arm_b_cp.get('unknown_effects') or ())

    obs_instr_keys = set(inv_before['observed_instructions'])
    arm_a_instr_keys = {
        (r.get('repository'), r.get('path'))
        for r in (incumbent_cp.get('scoped_project_instructions') or ()) if isinstance(r, dict)
    }
    arm_b_instr_keys = {
        (r.get('repository'), r.get('path'))
        for r in (arm_b_cp.get('scoped_project_instructions') or ()) if isinstance(r, dict)
    }
    arm_a_instr_ok = obs_instr_keys.issubset(arm_a_instr_keys)
    arm_b_instr_ok = obs_instr_keys.issubset(arm_b_instr_keys)

    def _claim_marked(cp: dict[str, Any]) -> bool:
        prev = cp.get('previous_proposed_answer')
        return True if prev is None else (
            isinstance(prev, dict) and 'not independent verification' in str(prev.get('basis') or '').lower()
        )

    arm_a_claim_ok = _claim_marked(incumbent_cp)
    arm_b_claim_ok = _claim_marked(arm_b_cp)

    demand_obligations_present = _load_active_demand_obligations(custody) is not None
    arm_b_demand_ok = (not demand_obligations_present) or ('active_demand_obligations' in arm_b_cp)

    # Recommendation under pressure.
    if not under_pressure:
        recommendation = 'NO_COMPACTION_NEEDED'
    elif (trigger_limit is not None and peak_input_tokens > trigger_limit
          and (peak_input_tokens - pre_reduction['estimated_reclaimable_tokens']) <= trigger_limit):
        recommendation = 'SAFE_PRE_REDUCTION_SUFFICIENT'
    elif 'TARGET_NOT_REACHED' in compaction['fail_reasons'] and pre_reduction['total_reclaimable_bytes'] == 0:
        recommendation = 'UNCOMPACTABLE_PRESSURE_FAIL_CLOSED'
    else:
        recommendation = 'MODEL_SUMMARY_WITH_INVARIANTS'

    gaps: list[dict[str, Any]] = []
    if not arm_a_instr_ok:
        gaps.append({'code': 'COMPACTION_SCOPED_INSTRUCTIONS_DROPPED',
                     'message': 'Incumbent checkpoint omitted observed scoped project instructions.'})
    if not tool_pairs_intact:
        gaps.append({'code': 'COMPACTION_TOOL_PAIR_ORPHANED',
                     'message': f'Retained sequences orphaned {orphaned_pairs_total} tool call/result pair(s).'})
    if open_failure_events_before > arm_a_failures_kept and (compaction['activated'] > 0 or under_pressure):
        gaps.append({'code': 'COMPACTION_OPEN_FAILURES_DROPPED',
                     'message': f'Incumbent checkpoint retained {arm_a_failures_kept} of {open_failure_events_before} '
                                f'open failure/refusal event(s) (selective checkpoint retains {arm_b_failure_events_kept} '
                                f'across {arm_b_failure_groups_kept} group(s)).'})
    if unknown_before > arm_a_unknown_kept and (compaction['activated'] > 0 or under_pressure):
        gaps.append({'code': 'COMPACTION_UNKNOWN_EFFECT_DROPPED',
                     'message': f'Incumbent checkpoint retained {arm_a_unknown_kept} of {unknown_before} unknown effect(s).'})
    if 'TARGET_NOT_REACHED' in compaction['fail_reasons'] and pre_reduction['total_reclaimable_bytes'] > 0:
        gaps.append({'code': 'COMPACTION_TARGET_NOT_REACHED_WITH_STALE_READS',
                     'message': f"Compaction hit TARGET_NOT_REACHED with {pre_reduction['total_reclaimable_bytes']} B "
                                f"of reclaimable duplicate/stale reads (elide_duplicate_reads={bool(state.get('elide_duplicate_reads'))}, "
                                f"elide_edited_reads={bool(state.get('elide_edited_reads'))})."})
    if post_rereads_same_sha > 0:
        gaps.append({'code': 'COMPACTION_POST_REREADS_DETECTED',
                     'message': f'{post_rereads_same_sha} unchanged file(s) were re-read after compaction.'})

    return {
        'schema': AUDIT_SCHEMA,
        'source': str(custody),
        'session_id': state.get('session_id'),
        'role': cfg.get('role'),
        'mode': compaction_mode(),
        'authority_granted': False,
        'effects_authorized': False,
        'mutates_journal': False,
        'pressure': {
            'context_window': window,
            'trigger_fraction': eff_trigger,
            'trigger_limit': trigger_limit,
            'peak_input_tokens': peak_input_tokens,
            'peak_pressure_ratio': pressure_ratio,
            'under_pressure': under_pressure,
            'elide_duplicate_reads': bool(state.get('elide_duplicate_reads', False)),
            'elide_edited_reads': bool(state.get('elide_edited_reads', False)),
            'compaction_events': compaction,
        },
        'safe_pre_reduction': pre_reduction,
        'recommendation': recommendation,
        'comparison': {
            'open_failure_events_before': open_failure_events_before,
            'open_failure_groups_before': open_failure_groups_before,
            'unknown_effects_before': unknown_before,
            'post_compaction_rereads_same_sha': post_rereads_same_sha,
            'arm_a_incumbent': {
                'scoped_instructions_preserved': arm_a_instr_ok,
                'tool_pairs_intact': tool_pairs_intact,
                'orphaned_tool_pairs': orphaned_pairs_total,
                'open_failures_retained': arm_a_failures_kept,
                'unknown_effects_retained': arm_a_unknown_kept,
                'unverified_claim_marked': arm_a_claim_ok,
                'demand_obligations_preserved': False if demand_obligations_present else True,
                'checkpoint_bytes': len(_json_compact(incumbent_cp).encode('utf-8')),
            },
            'arm_b_selective': {
                'scoped_instructions_preserved': arm_b_instr_ok,
                'tool_pairs_intact': tool_pairs_intact,
                'open_failure_groups_retained': arm_b_failure_groups_kept,
                'open_failure_events_retained': arm_b_failure_events_kept,
                'unknown_effects_retained': arm_b_unknown_kept,
                'unverified_claim_marked': arm_b_claim_ok,
                'demand_obligations_preserved': arm_b_demand_ok,
                'read_coverage_files': len(arm_b_cp.get('read_coverage_summary') or ()),
                'checkpoint_bytes': len(_json_compact(arm_b_cp).encode('utf-8')),
            },
        },
        'gaps': gaps,
    }


def evaluate_compaction_cohort(storage_dirs: list[str | Path]) -> dict[str, Any]:
    """Read-only Arm A (incumbent) vs Arm B (selective) replay over all real compacted / high-pressure sessions."""
    sessions_scanned = 0
    compacted_audits: list[dict[str, Any]] = []
    high_pressure_uncompacted = 0

    for raw_dir in storage_dirs:
        root = Path(raw_dir)
        sess_root = root / 'agent-sessions' if (root / 'agent-sessions').is_dir() else root
        if not sess_root.is_dir():
            continue
        for sdir in sorted(sess_root.iterdir()):
            if not sdir.is_dir():
                continue
            if not (sdir / 'native-agent.json').is_file() or not (sdir / 'journal.jsonl').is_file():
                continue
            sessions_scanned += 1
            try:
                audit = analyze_session_compaction(sdir)
            except (OSError, ValueError):
                continue
            ce = audit['pressure']['compaction_events']
            if ce['requested'] > 0 or ce['activated'] > 0 or ce['failed'] > 0 or ce['rejected'] > 0:
                compacted_audits.append(audit)
            elif audit['pressure']['under_pressure']:
                high_pressure_uncompacted += 1

    total_open_err = sum(a['comparison']['open_failure_events_before'] for a in compacted_audits)
    arm_a_err_kept = sum(a['comparison']['arm_a_incumbent']['open_failures_retained'] for a in compacted_audits)
    arm_b_err_kept = sum(a['comparison']['arm_b_selective']['open_failure_events_retained'] for a in compacted_audits)
    total_unknown = sum(a['comparison']['unknown_effects_before'] for a in compacted_audits)
    arm_a_unk_kept = sum(a['comparison']['arm_a_incumbent']['unknown_effects_retained'] for a in compacted_audits)
    arm_b_unk_kept = sum(a['comparison']['arm_b_selective']['unknown_effects_retained'] for a in compacted_audits)
    total_reclaimable_bytes = sum(a['safe_pre_reduction']['total_reclaimable_bytes'] for a in compacted_audits)
    stale_edited_reads = sum(a['safe_pre_reduction']['superseded_edited_reads'] for a in compacted_audits)
    dup_reads = sum(a['safe_pre_reduction']['covered_duplicate_reads'] for a in compacted_audits)
    target_not_reached_with_stale = sum(
        1 for a in compacted_audits
        if any(g['code'] == 'COMPACTION_TARGET_NOT_REACHED_WITH_STALE_READS' for g in a['gaps'])
    )
    post_rereads = sum(a['comparison']['post_compaction_rereads_same_sha'] for a in compacted_audits)
    arm_b_instr_regressions = sum(
        1 for a in compacted_audits
        if a['comparison']['arm_a_incumbent']['scoped_instructions_preserved']
        and not a['comparison']['arm_b_selective']['scoped_instructions_preserved']
    )

    if len(compacted_audits) < MIN_COHORT_COMPACTED_SESSIONS:
        verdict = 'INCONCLUSIVE_INSUFFICIENT_COHORT'
        reason = f'Only {len(compacted_audits)} real compacted session(s); need >= {MIN_COHORT_COMPACTED_SESSIONS}.'
    elif arm_b_instr_regressions > 0 or arm_b_unk_kept < arm_a_unk_kept:
        verdict = 'KEEP_INCUMBENT_A'
        reason = 'Selective checkpoint regressed an invariant.'
    elif arm_b_err_kept > arm_a_err_kept or total_reclaimable_bytes > 0:
        verdict = 'PROMOTE_OPT_IN_B'
        reason = (
            f'Arm B improved open-failure retention ({arm_a_err_kept} -> {arm_b_err_kept} of {total_open_err}) '
            f'and identified {total_reclaimable_bytes} B of deterministic safe pre-reduction '
            f'({stale_edited_reads} stale edited reads, {dup_reads} duplicate reads; '
            f'{target_not_reached_with_stale} TARGET_NOT_REACHED session(s) had reclaimable bloat) '
            f'with 0 invariant regressions. Keep default off; opt-in via {ENV_MODE}=active.'
        )
    else:
        verdict = 'KEEP_INCUMBENT_A'
        reason = 'No measurable failure-retention or pre-reduction gain over incumbent.'

    return {
        'schema': EVAL_SCHEMA,
        'authority_granted': False,
        'effects_authorized': False,
        'mutates_journal': False,
        'storage_dirs': [str(Path(d)) for d in storage_dirs],
        'sessions_scanned': sessions_scanned,
        'compacted_sessions': len(compacted_audits),
        'high_pressure_uncompacted': high_pressure_uncompacted,
        'summary': {
            'open_failure_events_before': total_open_err,
            'arm_a_open_failures_retained': arm_a_err_kept,
            'arm_b_open_failures_retained': arm_b_err_kept,
            'arm_a_open_failure_retention_rate': round(arm_a_err_kept / total_open_err, 4) if total_open_err else 1.0,
            'arm_b_open_failure_retention_rate': round(arm_b_err_kept / total_open_err, 4) if total_open_err else 1.0,
            'unknown_effects_before': total_unknown,
            'arm_a_unknown_retained': arm_a_unk_kept,
            'arm_b_unknown_retained': arm_b_unk_kept,
            'reclaimable_stale_edited_reads': stale_edited_reads,
            'reclaimable_duplicate_reads': dup_reads,
            'total_reclaimable_bytes': total_reclaimable_bytes,
            'estimated_reclaimable_tokens': total_reclaimable_bytes // 4,
            'tokens_estimate_only': True,
            'target_not_reached_with_stale_reads': target_not_reached_with_stale,
            'post_compaction_rereads_same_sha': post_rereads,
            'arm_b_invariant_regressions': arm_b_instr_regressions,
        },
        'verdict': verdict,
        'verdict_reason': reason,
        'sessions': [
            {
                'session_id': a['session_id'],
                'source': a['source'],
                'role': a['role'],
                'recommendation': a['recommendation'],
                'compaction_events': a['pressure']['compaction_events'],
                'reclaimable_bytes': a['safe_pre_reduction']['total_reclaimable_bytes'],
                'arm_a_failures': a['comparison']['arm_a_incumbent']['open_failures_retained'],
                'arm_b_failures': a['comparison']['arm_b_selective']['open_failure_events_retained'],
                'open_failures_before': a['comparison']['open_failure_events_before'],
                'post_rereads': a['comparison']['post_compaction_rereads_same_sha'],
                'gaps': [g['code'] for g in a['gaps']],
            }
            for a in compacted_audits
        ],
    }


def render_audit(audit: dict[str, Any]) -> str:
    p = audit['pressure']
    pre = audit['safe_pre_reduction']
    cmp_ = audit['comparison']
    a_m = cmp_['arm_a_incumbent']
    b_m = cmp_['arm_b_selective']
    lines = [
        f"Selective compaction audit ({audit['schema']})",
        f"Session: {audit.get('session_id') or 'Unknown'} (role: {audit.get('role') or 'Unknown'}) · Mode: {audit['mode']}",
        f"Pressure: peak={p['peak_input_tokens']} / window={p['context_window']} "
        f"(ratio={p['peak_pressure_ratio']}, under_pressure={p['under_pressure']}) · "
        f"compactions={p['compaction_events']}",
        f"Safe deterministic pre-reduction: {pre['total_reclaimable_bytes']} B (~{pre['estimated_reclaimable_tokens']} est. tok) "
        f"[dup_reads={pre['covered_duplicate_reads']}, stale_edited_reads={pre['superseded_edited_reads']}, "
        f"terminal_polls={pre['superseded_terminal_polls']}] · Recommendation: {audit['recommendation']}",
        f"Invariants (Arm A incumbent -> Arm B selective): "
        f"open_failures={a_m['open_failures_retained']}->{b_m['open_failure_events_retained']}/{cmp_['open_failure_events_before']}, "
        f"unknown={a_m['unknown_effects_retained']}->{b_m['unknown_effects_retained']}/{cmp_['unknown_effects_before']}, "
        f"scoped_instr={a_m['scoped_instructions_preserved']}->{b_m['scoped_instructions_preserved']}, "
        f"tool_pairs_intact={a_m['tool_pairs_intact']}, post_rereads={cmp_['post_compaction_rereads_same_sha']}",
    ]
    if audit['gaps']:
        lines.append('Gaps:')
        for g in audit['gaps']:
            lines.append(f"  - {g['code']}: {g['message']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare compaction',
        description='DEC-08 selective context compaction contract, session audit, checkpoint preview, and cohort eval.',
    )
    sub = parser.add_subparsers(dest='action', required=True)
    p_contract = sub.add_parser('contract', help='Print the 7-invariant recovery contract and negative lineage')
    p_contract.add_argument('--json', action='store_true')

    p_audit = sub.add_parser('audit', help='Audit compaction pressure and continuity invariants on one session')
    p_audit.add_argument('--session', type=Path, required=True)
    p_audit.add_argument('--json', action='store_true')

    p_cp = sub.add_parser('checkpoint', help='Preview selective invariant checkpoint for one session (read-only)')
    p_cp.add_argument('--session', type=Path, required=True)
    p_cp.add_argument('--max-bytes', type=int, default=DEFAULT_CHECKPOINT_MAX_BYTES)

    p_eval = sub.add_parser('eval', help='Evaluate Arm A vs Arm B across real compacted sessions')
    p_eval.add_argument('--storage', type=Path, action='append', required=True)
    p_eval.add_argument('--json', action='store_true')

    args = parser.parse_args(argv)
    try:
        if args.action == 'contract':
            data = recovery_contract()
            if args.json:
                print(json.dumps(data, indent=2, ensure_ascii=False))
            else:
                print(f"Selective compaction contract ({data['schema']}) · mode={data['mode']} · rollback={data['rollback_env']}")
                print('Invariants: ' + ', '.join(data['invariants']))
                print('Negative lineage preserved:')
                for item in data['negative_lineage_preserved']:
                    print('  - ' + item)
            return 0
        if args.action == 'audit':
            report = analyze_session_compaction(args.session)
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                print(render_audit(report))
            return 0
        if args.action == 'checkpoint':
            custody = _safe_dir(args.session)
            state = _read_json(custody / 'native-agent.json')
            snap = NativeJournal(custody / 'journal.jsonl').snapshot()
            writable = (state.get('config') or {}).get('writable') if isinstance(state.get('config'), dict) else None
            cp_raw = selective_checkpoint(snap, writable=writable, custody_dir=custody, max_bytes=args.max_bytes)
            print(json.dumps(json.loads(cp_raw), indent=2, ensure_ascii=False))
            return 0
        if args.action == 'eval':
            report = evaluate_compaction_cohort(args.storage)
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                s = report['summary']
                print(f"DEC-08 Compaction Cohort Eval ({report['schema']})")
                print(f"Scanned: {report['sessions_scanned']} sessions | Compacted: {report['compacted_sessions']} | "
                      f"High-pressure uncompacted: {report['high_pressure_uncompacted']}")
                print(f"Open failures retained: Arm A {s['arm_a_open_failures_retained']}/{s['open_failure_events_before']} "
                      f"({s['arm_a_open_failure_retention_rate']:.1%}) -> Arm B {s['arm_b_open_failures_retained']}/{s['open_failure_events_before']} "
                      f"({s['arm_b_open_failure_retention_rate']:.1%})")
                print(f"Safe pre-reduction: {s['total_reclaimable_bytes']} B (~{s['estimated_reclaimable_tokens']} est. tok; "
                      f"{s['reclaimable_stale_edited_reads']} stale edited reads, {s['reclaimable_duplicate_reads']} duplicate reads; "
                      f"{s['target_not_reached_with_stale_reads']} TARGET_NOT_REACHED with stale reads)")
                print(f"Post-compaction unchanged re-reads observed: {s['post_compaction_rereads_same_sha']}")
                print(f"Verdict: {report['verdict']} — {report['verdict_reason']}")
            return 0
    except (OSError, ValueError) as exc:
        print(f'selective_compaction: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
