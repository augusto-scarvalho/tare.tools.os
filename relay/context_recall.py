"""Read-only exact historical recall qualification and context-selection explanation (MEM-01 / MEM-02 / AQA-10).

Operates strictly over Tare's existing session custody (`native-agent.json`, `journal.jsonl`,
`usage.json`, `continuity-history.json`, `continuation.json`) and optional `work_context_reuse`
snapshots without creating a new database, mutating custody, or making model calls.

Every report carries `authority_granted=False` and `evidence_only=True`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

from compute_plane.native_checkpoint import operational_checkpoint
from compute_plane.native_journal import NativeJournal
from compute_plane.native_models import encode


SCHEMA = 'tare.tools/context-recall-report/1'
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_HISTORY_BYTES = 32 * 1024 * 1024
MAX_USAGE_BYTES = 16 * 1024 * 1024
PAGE_BYTE_LIMIT = 4096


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
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {path}')
    return raw


def _read_json(path: Path, limit: int = MAX_STATE_BYTES) -> dict:
    value = json.loads(_read_regular_bytes(path, limit).decode('utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'Expected JSON object in {path}')
    return value


def _gap(code: str, message: str, **details) -> dict:
    return {'code': code, 'message': message, **({'details': details} if details else {})}


def _safe_dir(path: str | Path) -> Path:
    raw = Path(path).absolute()
    _no_links(raw)
    resolved = raw.resolve()
    if not resolved.is_dir():
        raise ValueError(f'Session custody directory does not exist: {resolved}')
    return resolved


def _writable_scopes(state: dict) -> dict | None:
    cfg = state.get('config') if isinstance(state.get('config'), dict) else {}
    writable = cfg.get('writable')
    if isinstance(writable, dict) and writable:
        return writable
    legacy = cfg.get('writable_paths')
    if isinstance(legacy, dict) and legacy:
        return legacy
    return None


def _summarize_usage(custody: Path, state: dict) -> dict:
    """Derive recorded token and cost usage from existing usage.json without fabricating missing values."""
    usage_path = custody / 'usage.json'
    session_id = str(state.get('session_id') or custody.name)
    usage_payload = None
    if usage_path.is_file():
        try:
            usage_payload = _read_json(usage_path, MAX_USAGE_BYTES)
        except (OSError, ValueError):
            usage_payload = None
    if usage_payload is None:
        return {
            'usage_recorded': False,
            'model_calls': None,
            'summary_calls': None,
            'retry_calls': None,
            'input_tokens': None,
            'cache_read_tokens': None,
            'output_tokens': None,
            'known_cost_by_currency': {},
            'unpriced_or_partial_calls': None,
        }
    try:
        from .execution_usage import aggregate_sessions
        agg = aggregate_sessions([{
            'session_id': session_id,
            'stage': str((state.get('config') or {}).get('role') or 'session'),
            'source': str(custody),
            'usage': usage_payload,
        }])
        toks = agg.get('tokens') or {}
        return {
            'usage_recorded': True,
            'model_calls': agg.get('generation_intents'),
            'summary_calls': agg.get('summary_intents'),
            'retry_calls': agg.get('retry_intents'),
            'input_tokens': toks.get('input_tokens'),
            'cache_read_tokens': toks.get('cache_read_tokens'),
            'output_tokens': toks.get('output_tokens'),
            'known_cost_by_currency': agg.get('known_cost_by_currency') or {},
            'unpriced_or_partial_calls': agg.get('unpriced_or_partial_calls'),
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {
            'usage_recorded': False,
            'model_calls': None,
            'summary_calls': None,
            'retry_calls': None,
            'input_tokens': None,
            'cache_read_tokens': None,
            'output_tokens': None,
            'known_cost_by_currency': {},
            'unpriced_or_partial_calls': None,
        }


def _explain_shared_context(shared_context: dict | None) -> dict | None:
    if not isinstance(shared_context, dict):
        return None
    reports = shared_context.get('reports') if isinstance(shared_context.get('reports'), list) else []
    omitted_raw = shared_context.get('omitted')
    if not isinstance(omitted_raw, list):
        omitted_raw = shared_context.get('omitted_reports') if isinstance(shared_context.get('omitted_reports'), list) else []
    byte_count = shared_context.get('bytes')
    if byte_count is None and isinstance(shared_context.get('prefix'), str):
        byte_count = len(shared_context['prefix'].encode('utf-8'))
    return {
        'schema': shared_context.get('schema'),
        'reports_included': len(reports),
        'included_ids': [r.get('id') for r in reports if isinstance(r, dict)],
        'reports_omitted_stale': len(omitted_raw),
        'omitted_details': [
            {'id': o.get('id'), 'reason': o.get('reason')}
            for o in omitted_raw if isinstance(o, dict)
        ],
        'bytes': byte_count,
    }


def _explain_advisory_notes(advisory_notes: dict | None) -> dict | None:
    if not isinstance(advisory_notes, dict):
        return None
    notes = advisory_notes.get('notes') if isinstance(advisory_notes.get('notes'), list) else []
    omitted_raw = advisory_notes.get('omitted') if isinstance(advisory_notes.get('omitted'), list) else []
    byte_count = advisory_notes.get('bytes')
    if byte_count is None and isinstance(advisory_notes.get('prefix'), str):
        byte_count = len(advisory_notes['prefix'].encode('utf-8'))
    reviewed_count = sum(1 for n in notes if isinstance(n, dict) and n.get('review_state') == 'reviewed')
    unreviewed_count = sum(1 for n in notes if isinstance(n, dict) and n.get('review_state') == 'unreviewed')
    return {
        'schema': advisory_notes.get('schema'),
        'family': advisory_notes.get('family'),
        'notes_included': len(notes),
        'reviewed_included': reviewed_count,
        'agent_unreviewed_included': unreviewed_count,
        'included_ids': [n.get('id') for n in notes if isinstance(n, dict)],
        'notes_omitted': len(omitted_raw),
        'omitted_details': [
            {'id': o.get('id'), 'reason': o.get('reason')}
            for o in omitted_raw if isinstance(o, dict)
        ],
        'withdrawn_excluded': int(advisory_notes.get('withdrawn_excluded') or 0),
        'bytes': byte_count,
    }


def _count_covered_duplicate_reads(succeeded_effects: list[tuple[str, str, dict, dict]]) -> int:
    """Count earlier succeeded line-based reads covered by a later read on the same unchanged file,
    matching Kernel `compute_plane.native_models._reads_covered_later` span-merge & mutation reset semantics."""
    mutations = {'edit', 'delete', 'rename'}
    covered: dict[tuple, list[tuple[int, int]]] = {}
    duplicates = 0
    for _eid, name, args, out in reversed(succeeded_effects):
        repo, path = args.get('repository'), args.get('path')
        if name in mutations:
            mutated = {(repo, path)}
            if name == 'rename':
                mutated.add((repo, args.get('target')))
            for key in [k for k in covered if (k[0], k[1]) in mutated]:
                del covered[key]
            continue
        if name != 'read' or 'json_pointer' in args:
            continue
        if out.get('partial_line') or not out.get('text') or not isinstance(out.get('sha256'), str) or not out['sha256']:
            continue
        start, end = out.get('start'), out.get('end')
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            continue
        key = (repo, path, out['sha256'])
        spans = covered.get(key, [])
        if any(lo <= start and end <= hi for lo, hi in spans):
            duplicates += 1
            continue
        merged: list[tuple[int, int]] = []
        lo, hi = start, end
        inserted = False
        for s_lo, s_hi in spans:
            if s_hi + 1 < lo:
                merged.append((s_lo, s_hi))
            elif hi + 1 < s_lo:
                if not inserted:
                    merged.append((lo, hi))
                    inserted = True
                merged.append((s_lo, s_hi))
            else:
                lo = min(lo, s_lo)
                hi = max(hi, s_hi)
        if not inserted:
            merged.append((lo, hi))
        covered[key] = merged
    return duplicates


def explain_context(custody_dir: str | Path, *, shared_context: dict | None = None, advisory_notes: dict | None = None) -> dict:
    """Explain exactly what context was selected, delivered, elided, or omitted from existing session records (MEM-02)."""
    custody = _safe_dir(custody_dir)
    state = _read_json(custody / 'native-agent.json', MAX_STATE_BYTES)
    journal_path = custody / 'journal.jsonl'
    _no_links(journal_path)
    if not journal_path.is_file():
        raise ValueError(f'Session journal does not exist: {journal_path}')

    cfg = state.get('config') if isinstance(state.get('config'), dict) else {}
    if shared_context is None and isinstance(cfg.get('shared_context'), dict):
        shared_context = cfg['shared_context']
    if advisory_notes is None and isinstance(cfg.get('advisory_notes'), dict):
        advisory_notes = cfg['advisory_notes']

    journal_bytes = journal_path.stat().st_size
    snapshot = NativeJournal(journal_path).snapshot()
    events = [r.event() for r in snapshot.records]

    checkpoint_raw = operational_checkpoint(snapshot, writable=_writable_scopes(state))
    checkpoint = json.loads(checkpoint_raw)
    checkpoint_bytes = len(checkpoint_raw.encode('utf-8'))

    pending_calls: dict[str, dict] = {}
    pending_effects: dict[str, dict] = {}
    succeeded_effects: list[tuple[str, str, dict, dict]] = []
    read_file_counts: dict[tuple, int] = {}
    edited_reads_superseded = 0
    observed_instructions: dict[tuple, str] = {}
    compaction = {'requested': 0, 'returned': 0, 'failed': 0}

    for ev in events:
        kind = ev.get('kind')
        if kind == 'context_summary_requested':
            compaction['requested'] += 1
        elif kind == 'context_summary_returned':
            compaction['returned'] += 1
        elif kind == 'context_summary_failed':
            compaction['failed'] += 1
        elif kind == 'effect_requested':
            eid = ev.get('effect_id')
            if isinstance(eid, str):
                pending_calls[eid] = ev.get('tool_call') or {}
                pending_effects[eid] = ev
        elif kind == 'invocation_not_started':
            iid = ev.get('invocation_id')
            if isinstance(iid, str):
                pending_effects.pop(iid, None)
        elif kind == 'effect_returned':
            res = ev.get('result') or {}
            eid = res.get('effect_id')
            if res.get('status') != 'unknown' and isinstance(eid, str):
                pending_effects.pop(eid, None)
            call = pending_calls.get(eid) if isinstance(eid, str) else None
            if not isinstance(call, dict):
                continue
            try:
                args = json.loads(call.get('arguments_json') or '{}')
                out = json.loads(res.get('output_json') or '{}')
            except ValueError:
                continue
            if not isinstance(args, dict) or not isinstance(out, dict):
                continue
            for row in out.get('scoped_project_instructions') or ():
                if isinstance(row, dict) and row.get('text') is not None:
                    observed_instructions[(row.get('repository'), row.get('path'))] = str(row.get('sha256') or '')
            name = str(call.get('name') or '')
            if res.get('status') == 'succeeded' and isinstance(eid, str):
                succeeded_effects.append((eid, name, args, out))
                if name == 'read':
                    key = (args.get('repository'), args.get('path'))
                    read_file_counts[key] = read_file_counts.get(key, 0) + 1
                elif name == 'edit':
                    key = (args.get('repository'), args.get('path'))
                    if read_file_counts.get(key, 0) > 0:
                        edited_reads_superseded += read_file_counts[key]
                        read_file_counts[key] = 0

    duplicate_reads_detected = _count_covered_duplicate_reads(succeeded_effects)

    cp_instructions = checkpoint.get('scoped_project_instructions') or []
    cp_instr_keys = {(r.get('repository'), r.get('path')) for r in cp_instructions if isinstance(r, dict)}
    instructions_preserved = set(observed_instructions).issubset(cp_instr_keys)

    observations = checkpoint.get('observations') or []
    obs_by_tool: dict[str, int] = {}
    stale_checks = 0
    for row in observations:
        if not isinstance(row, dict):
            continue
        tname = str(row.get('tool') or 'unknown')
        obs_by_tool[tname] = obs_by_tool.get(tname, 0) + 1
        if tname == 'verify' and row.get('status') == 'succeeded' and row.get('after_latest_recorded_change') is not True:
            stale_checks += 1

    read_sources = checkpoint.get('read_sources') or []
    excerpts = checkpoint.get('working_source_excerpts') or []
    excerpt_bytes = sum(len(str(e.get('text') or '').encode('utf-8')) for e in excerpts if isinstance(e, dict))

    prev_claim = checkpoint.get('previous_proposed_answer')
    unverified_claim_marked = (
        True if prev_claim is None else (
            isinstance(prev_claim, dict)
            and 'not independent verification' in str(prev_claim.get('basis') or '').lower()
        )
    )

    continuation = state.get('continuation') if isinstance(state.get('continuation'), dict) else None
    hist_path = custody / 'continuity-history.json'
    continuity_history_bytes = hist_path.stat().st_size if hist_path.is_file() and not hist_path.is_symlink() else 0

    shared_summary = _explain_shared_context(shared_context)
    advisory_summary = _explain_advisory_notes(advisory_notes)
    usage_summary = _summarize_usage(custody, state)
    usage_summary.update(
        checkpoint_bytes=checkpoint_bytes,
        journal_bytes=journal_bytes,
        continuity_history_bytes=continuity_history_bytes,
    )

    return {
        'session_id': state.get('session_id'),
        'role': (state.get('config') or {}).get('role'),
        'projection_policy': {
            'elide_duplicate_reads': bool(state.get('elide_duplicate_reads', False)),
            'elide_edited_reads': bool(state.get('elide_edited_reads', False)),
            'continued_from': continuation.get('source') if continuation else None,
            'continuation_brief_bytes': continuation.get('brief_bytes') if continuation else None,
            'shared_context_reuse': shared_summary,
            'advisory_notes_reuse': advisory_summary,
        },
        'selected_items': {
            'scoped_project_instructions': [
                {'repository': r.get('repository'), 'path': r.get('path'), 'sha256': r.get('sha256')}
                for r in cp_instructions if isinstance(r, dict)
            ],
            'observations_count': len(observations),
            'observations_by_tool': obs_by_tool,
            'read_sources_count': len(read_sources),
            'read_sources': [
                {
                    'repository': r.get('repository'),
                    'path': r.get('path'),
                    'file_sha256': r.get('file_sha256'),
                    'start': r.get('start'),
                    'end': r.get('end'),
                }
                for r in read_sources if isinstance(r, dict)
            ],
            'working_source_excerpts_count': len(excerpts),
            'working_source_excerpts_bytes': excerpt_bytes,
            'previous_proposed_answer_present': prev_claim is not None,
            'previous_proposed_answer_truncated': bool(prev_claim.get('text_truncated')) if isinstance(prev_claim, dict) else False,
            'attachments_count': len(state.get('attachments') or ()),
            'managed_skills': list(state.get('managed_skills') or ()),
        },
        'elided_and_omitted': {
            'omitted_observations': int(checkpoint.get('omitted_observations', 0)),
            'omitted_read_sources': int(checkpoint.get('omitted_read_sources', 0)),
            'duplicate_reads_detected': duplicate_reads_detected,
            'edited_reads_superseded': edited_reads_superseded,
            'compaction_events': compaction,
            'stale_shared_reports_omitted': (shared_summary['reports_omitted_stale'] if shared_summary else 0),
            'advisory_notes_omitted': (advisory_summary['notes_omitted'] if advisory_summary else 0),
        },
        'obligations_preserved': {
            'scoped_instructions_preserved': instructions_preserved,
            'pending_effects_count': len(pending_effects),
            'stale_checks_after_last_change': stale_checks,
            'unverified_claim_clearly_marked': unverified_claim_marked,
        },
        'cost_and_usage': usage_summary,
    }


def _qualify_history_pagination(root: Path, metadata: dict) -> tuple[bool, int, list[dict]]:
    """Exercise HistoryTools._read() read-only across every listing and record page to prove lossless exact recall."""
    from .native_continuity import HistoryTools

    gaps: list[dict] = []
    stub_tools = SimpleNamespace(names=(), tool_specs_json='{}', session_id='qualify', binding=None)
    try:
        htools = HistoryTools(stub_tools, root, metadata)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        gaps.append(_gap('HISTORY_TOOLS_INIT_FAILED', f'HistoryTools refused continuity archive: {exc}'))
        return False, 0, gaps

    total = len(htools.rows)
    # 1. Paginate index listing (20 records per page).
    listed_indices: list[int] = []
    offset = 0
    seen_offsets: set[int] = set()
    while True:
        if offset in seen_offsets:
            gaps.append(_gap('HISTORY_LISTING_LOOP', f'Listing pagination repeated offset {offset}.'))
            return False, total, gaps
        seen_offsets.add(offset)
        req = SimpleNamespace(effect_id=f'list-{offset}', tool_call=SimpleNamespace(
            name='conversation_history', arguments_json=json.dumps({'offset': offset} if offset else {})
        ))
        res = htools._read(req)
        if res.status != 'succeeded':
            gaps.append(_gap('HISTORY_LISTING_REFUSED', f'Listing offset {offset} refused: {res.output_json}'))
            return False, total, gaps
        payload = json.loads(res.output_json)
        if payload.get('total') != total:
            gaps.append(_gap('HISTORY_TOTAL_MISMATCH', f"Listing total {payload.get('total')} != {total}."))
            return False, total, gaps
        listed_indices.extend(item['record'] for item in payload.get('items', []))
        nxt = payload.get('next_offset')
        if nxt is None:
            break
        offset = nxt
    if listed_indices != list(range(total)):
        gaps.append(_gap('HISTORY_LISTING_INCOMPLETE', f'Listed {len(listed_indices)} records, expected {total}.'))
        return False, total, gaps

    # 2. Reconstruct every single record across UTF-8 byte-bounded character pages.
    for rec_idx, row in enumerate(htools.rows):
        expected_text = encode(row)
        rebuilt: list[str] = []
        rec_offset = 0
        seen_rec_offsets: set[int] = set()
        while True:
            if rec_offset in seen_rec_offsets:
                gaps.append(_gap('HISTORY_PAGE_LOOP', f'Record {rec_idx} repeated offset {rec_offset}.'))
                return False, total, gaps
            seen_rec_offsets.add(rec_offset)
            req = SimpleNamespace(effect_id=f'rec-{rec_idx}-{rec_offset}', tool_call=SimpleNamespace(
                name='conversation_history',
                arguments_json=json.dumps({'record': rec_idx, 'offset': rec_offset}),
            ))
            res = htools._read(req)
            if res.status != 'succeeded':
                gaps.append(_gap('HISTORY_PAGE_REFUSED', f'Record {rec_idx} offset {rec_offset} refused: {res.output_json}'))
                return False, total, gaps
            payload = json.loads(res.output_json)
            chunk = payload.get('text', '')
            if len(chunk.encode('utf-8')) > PAGE_BYTE_LIMIT:
                gaps.append(_gap('HISTORY_PAGE_OVER_BUDGET',
                                 f'Record {rec_idx} page at {rec_offset} exceeded {PAGE_BYTE_LIMIT} UTF-8 bytes.'))
                return False, total, gaps
            rebuilt.append(chunk)
            nxt = payload.get('next_offset')
            if nxt is None:
                break
            if not isinstance(nxt, int) or nxt <= rec_offset:
                gaps.append(_gap('HISTORY_PAGE_NO_PROGRESS',
                                 f'Record {rec_idx} pagination made no progress from {rec_offset} to {nxt!r}.'))
                return False, total, gaps
            rec_offset = nxt
        if ''.join(rebuilt) != expected_text:
            gaps.append(_gap('HISTORY_RECONSTRUCTION_MISMATCH',
                             f'Record {rec_idx} concatenated pages differed from canonical archive entry.'))
            return False, total, gaps

    return True, total, gaps


def qualify_recall(custody_dir: str | Path) -> dict:
    """Qualify exact historical recall across single-session or multi-hop continuation custody (MEM-01)."""
    from .native_continuity import _history, chain

    custody = _safe_dir(custody_dir)

    gaps: list[dict] = []
    checks = {
        'chain_valid': False,
        'continuation_links_consistent': None,
        'history_digests_valid': None,
        'archive_complete_vs_source': None,
        'pagination_lossless': None,
    }
    hops: list[Path] = []
    try:
        hops = chain(custody)
        checks['chain_valid'] = True
    except (OSError, ValueError) as exc:
        gaps.append(_gap('CONTINUATION_CHAIN_INVALID', f'Continuation chain invalid: {exc}'))

    total_archived_records = 0
    history_calls = {'requested': 0, 'succeeded': 0, 'refused': 0, 'unique_pages_recalled': 0}

    if hops:
        # Count conversation_history tool calls recorded in the target session journal.
        target_journal = custody / 'journal.jsonl'
        if target_journal.is_file() and not target_journal.is_symlink():
            pending_hist: dict[str, dict] = {}
            pages_seen: set[tuple] = set()
            for rec in NativeJournal(target_journal).snapshot().records:
                ev = rec.event()
                if ev.get('kind') == 'effect_requested' and (ev.get('tool_call') or {}).get('name') == 'conversation_history':
                    history_calls['requested'] += 1
                    try:
                        pending_hist[ev['effect_id']] = json.loads(ev['tool_call']['arguments_json'])
                    except (KeyError, ValueError):
                        pending_hist[ev.get('effect_id', '')] = {}
                elif ev.get('kind') == 'effect_returned':
                    res = ev.get('result') or {}
                    eid = res.get('effect_id')
                    if eid in pending_hist:
                        if res.get('status') == 'succeeded':
                            history_calls['succeeded'] += 1
                            a = pending_hist[eid]
                            pages_seen.add((a.get('record'), a.get('offset', 0)))
                        else:
                            history_calls['refused'] += 1
            history_calls['unique_pages_recalled'] = len(pages_seen)

        if len(hops) > 1:
            checks['continuation_links_consistent'] = True
            checks['history_digests_valid'] = True
            checks['archive_complete_vs_source'] = True
            checks['pagination_lossless'] = True

            prior_rows: list[dict] = []
            for idx in range(1, len(hops)):
                parent_dir = hops[idx - 1]
                child_dir = hops[idx]
                parent_state = _read_json(parent_dir / 'native-agent.json', MAX_STATE_BYTES)
                child_state = _read_json(child_dir / 'native-agent.json', MAX_STATE_BYTES)
                meta = child_state.get('continuation') or {}

                # Check bidirectional continuation link.
                linked = parent_state.get('continued_to')
                if not linked or Path(linked).resolve() != child_dir.resolve():
                    checks['continuation_links_consistent'] = False
                    gaps.append(_gap('CONTINUATION_LINK_MISMATCH',
                                     f'Parent {parent_dir.name} continued_to does not point to {child_dir.name}.'))

                # Check archive SHA-256 digest immutability.
                hist_path = child_dir / 'continuity-history.json'
                try:
                    hist_obj = _read_json(hist_path, MAX_HISTORY_BYTES)
                    rows = hist_obj['rows']
                    if not isinstance(rows, list):
                        raise ValueError('continuity-history rows is not a list')
                    actual_sha = hashlib.sha256(encode(rows).encode('utf-8')).hexdigest()
                    if actual_sha != meta.get('history_sha256'):
                        checks['history_digests_valid'] = False
                        gaps.append(_gap('HISTORY_DIGEST_MISMATCH',
                                         f'{child_dir.name} continuity-history.json SHA-256 differs from state metadata.'))
                except (OSError, ValueError, KeyError) as exc:
                    checks['history_digests_valid'] = False
                    checks['archive_complete_vs_source'] = False
                    checks['pagination_lossless'] = False
                    gaps.append(_gap('HISTORY_ARCHIVE_UNREADABLE', f'{child_dir.name} archive unreadable: {exc}'))
                    continue

                # Verify archive preserves every visible parent event from parent journal.
                parent_events = [r.event() for r in NativeJournal(parent_dir / 'journal.jsonl').snapshot().records]
                expected_core = prior_rows + _history(parent_state, parent_events, [])
                # Archive may also include queued_user items appended after core rows for this hop.
                actual_non_queued = [r for r in rows[:len(expected_core)]]
                if actual_non_queued != expected_core:
                    checks['archive_complete_vs_source'] = False
                    gaps.append(_gap('ARCHIVE_SOURCE_MISMATCH',
                                     f'{child_dir.name} continuity-history.json omits or alters parent events from {parent_dir.name}.'))
                prior_rows = rows

                # Verify lossless pagination via HistoryTools._read().
                if checks['history_digests_valid']:
                    ok, count, pg_gaps = _qualify_history_pagination(child_dir, meta)
                    total_archived_records = count
                    if not ok:
                        checks['pagination_lossless'] = False
                        gaps.extend(pg_gaps)

    return {
        'chain_length': len(hops),
        'chain_sessions': [str(p) for p in hops],
        'total_archived_records': total_archived_records,
        'history_tool_calls': history_calls,
        'qualified': len(gaps) == 0,
        'checks': checks,
        'gaps': gaps,
    }


def inspect_session_context(
    custody_dir: str | Path,
    *,
    shared_context: dict | None = None,
    advisory_notes: dict | None = None,
) -> dict:
    """Build the complete read-only MEM-01/MEM-02/AQA-10 report for a saved session custody directory."""
    custody = _safe_dir(custody_dir)
    explanation = explain_context(custody, shared_context=shared_context, advisory_notes=advisory_notes)
    recall = qualify_recall(custody)
    obligations = explanation['obligations_preserved']
    obligation_gaps: list[dict] = []
    if not obligations['scoped_instructions_preserved']:
        obligation_gaps.append(_gap('SCOPED_INSTRUCTIONS_DROPPED',
                                    'One or more observed scoped project instructions were not retained in checkpoint.'))
    if not obligations['unverified_claim_clearly_marked']:
        obligation_gaps.append(_gap('UNVERIFIED_CLAIM_UNMARKED',
                                    'Previous proposed answer lacks explicit unverified-claim basis marker.'))
    all_gaps = [*recall['gaps'], *obligation_gaps]
    from .selective_compaction import analyze_session_compaction
    try:
        compaction_continuity = analyze_session_compaction(custody)
    except (OSError, ValueError):
        compaction_continuity = None
    return {
        'schema': SCHEMA,
        'source': str(custody),
        'qualified': len(all_gaps) == 0,
        'authority_granted': False,
        'evidence_only': True,
        'explanation': explanation,
        'recall': recall,
        'compaction_continuity': compaction_continuity,
        'gaps': all_gaps,
    }


def render_report(report: dict) -> str:
    """Render a concise plain-text explanation of context selection, cost, and recall qualification."""
    exp = report['explanation']
    rec = report['recall']
    pol = exp['projection_policy']
    sel = exp['selected_items']
    elided = exp['elided_and_omitted']
    ob = exp['obligations_preserved']
    cost = exp['cost_and_usage']
    lines = [
        f"Context selection and exact recall ({report['schema']})",
        f"Qualified: {'yes' if report['qualified'] else 'NO'} · Authority: none (read-only)",
        f"Session: {exp.get('session_id') or 'Unknown'} (role: {exp.get('role') or 'Unknown'})",
        f"Projection policy: elide_duplicate_reads={pol['elide_duplicate_reads']}, "
        f"elide_edited_reads={pol['elide_edited_reads']}",
        f"Selected in operational checkpoint ({cost['checkpoint_bytes']} B; journal {cost['journal_bytes']} B): "
        f"{len(sel['scoped_project_instructions'])} scoped instruction(s), "
        f"{sel['observations_count']} observation(s), {sel['read_sources_count']} read source(s), "
        f"{sel['working_source_excerpts_count']} working excerpt(s) ({sel['working_source_excerpts_bytes']} B)",
        f"Elided / omitted: {elided['omitted_observations']} observation(s), "
        f"{elided['omitted_read_sources']} read source(s), "
        f"{elided['duplicate_reads_detected']} duplicate read(s), "
        f"{elided['edited_reads_superseded']} superseded edited read(s); "
        f"compactions requested={elided['compaction_events']['requested']} "
        f"returned={elided['compaction_events']['returned']} failed={elided['compaction_events']['failed']}",
        f"Obligations preserved: scoped_instructions={ob['scoped_instructions_preserved']}, "
        f"pending_effects={ob['pending_effects_count']}, stale_checks={ob['stale_checks_after_last_change']}, "
        f"unverified_claim_marked={ob['unverified_claim_clearly_marked']}",
        f"Historical recall chain: {rec['chain_length']} hop(s), {rec['total_archived_records']} archived record(s), "
        f"conversation_history calls={rec['history_tool_calls']['succeeded']}/{rec['history_tool_calls']['requested']} "
        f"(unique pages={rec['history_tool_calls']['unique_pages_recalled']})",
    ]
    if pol.get('shared_context_reuse'):
        sc = pol['shared_context_reuse']
        lines.append(
            f"Shared context reuse: {sc['reports_included']} included, "
            f"{sc['reports_omitted_stale']} stale omitted ({sc.get('bytes')} B)"
        )
    if pol.get('advisory_notes_reuse'):
        an = pol['advisory_notes_reuse']
        lines.append(
            f"Advisory project notes ({an.get('family') or 'project_gotcha'}): "
            f"{an['notes_included']} included ({an['reviewed_included']} reviewed, "
            f"{an['agent_unreviewed_included']} agent_unreviewed), "
            f"{an['notes_omitted']} omitted, {an['withdrawn_excluded']} withdrawn excluded ({an.get('bytes')} B)"
        )
    if cost.get('usage_recorded'):
        costs_str = ', '.join(f'{c} {v}' for c, v in sorted(cost['known_cost_by_currency'].items())) or 'Unknown'
        lines.append(
            f"Recorded cost/usage: calls={cost['model_calls']}, summary_calls={cost['summary_calls']}, "
            f"known_cost={costs_str}, unpriced_or_partial={cost['unpriced_or_partial_calls']}"
        )
    else:
        lines.append('Recorded cost/usage: Unknown (no usage.json recorded)')
    if cc := report.get('compaction_continuity'):
        pre = cc['safe_pre_reduction']
        cmp_ = cc['comparison']
        lines.append(
            f"Selective compaction continuity (DEC-08, mode={cc['mode']}): "
            f"recommendation={cc['recommendation']}, reclaimable={pre['total_reclaimable_bytes']} B, "
            f"open_failures={cmp_['arm_a_incumbent']['open_failures_retained']}->"
            f"{cmp_['arm_b_selective']['open_failure_events_retained']}/{cmp_['open_failure_events_before']}, "
            f"tool_pairs_intact={cmp_['arm_a_incumbent']['tool_pairs_intact']}, "
            f"post_rereads={cmp_['post_compaction_rereads_same_sha']}"
        )
    if report['gaps']:
        lines.append('Gaps:')
        for g in report['gaps']:
            lines.append(f"  - {g['code']}: {g['message']}")
    return '\n'.join(lines)


def usage_rows(custody_dir: str | Path) -> list[dict]:
    """Read-only row for the TUI /usage panel; returns [] when session custody is incomplete."""
    custody = Path(custody_dir)
    if not (custody / 'native-agent.json').is_file() or not (custody / 'journal.jsonl').is_file():
        return []
    report = inspect_session_context(custody)
    rec = report['recall']
    sel = report['explanation']['selected_items']
    label = (
        f"Context selection & recall · {sel['observations_count']} obs · "
        f"{rec['chain_length']} hop{'s' if rec['chain_length'] != 1 else ''}"
        + ('' if report['qualified'] else f" · {len(report['gaps'])} gap(s)")
    )
    return [{'id': 'context-recall', 'label': label, 'body': render_report(report)}]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: `python -m relay.context_recall --session DIR [--json]`."""
    parser = argparse.ArgumentParser(
        prog='python -m relay.context_recall',
        description='Read-only exact historical recall qualification and context-selection explanation (MEM-01/MEM-02).',
    )
    parser.add_argument('--session', type=Path, required=True, help='Saved native session custody directory')
    parser.add_argument('--json', action='store_true', help='Emit structured JSON report')
    args = parser.parse_args(argv)
    try:
        report = inspect_session_context(args.session)
    except (OSError, ValueError) as exc:
        print(f'context_recall: {exc}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render_report(report))
    return 0 if report['qualified'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
