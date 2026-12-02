"""Deterministic review boundary receipts and compact verifiable handoff indexes (AQA-05 / DEC-03 / MEM-02).

Provides:
- Head+tail bounded excerpts with explicit omission counts and verifiable full-artifact pointers.
- Index-on-overflow compaction for `review:request.json` so oversized host verification logs,
  control histories, unit feedback, and truncated user instructions move to addressable sibling
  files in `review:` without losing read-only access or breaking small inline packets.
- Read-only `tare.tools/review-boundary/1` receipts proving isolation of implementer transcripts/reports
  and measuring exact auditor read coverage across `changed_files` from `journal.jsonl`.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any


HANDOFF_INDEX_SCHEMA = 'tare.tools/review-handoff-index/1'
BOUNDARY_RECEIPT_SCHEMA = 'tare.tools/review-boundary/1'
UNIT_HANDOFF_SCHEMA = 'tare.tools/unit-handoff-index/1'

OBSERVED_CHECKS_INLINE_BYTES = 2048
VERIFICATION_IO_INLINE_BYTES = 2048
CONTROLS_INLINE_BYTES = 2048
UNIT_FEEDBACK_INLINE_BYTES = 1536
RECENT_USER_LIMIT = 2000
LATEST_USER_LIMIT = 4000
IMPLEMENTER_REPORT_LIMIT = 2000

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_JOURNAL_BYTES = 32 * 1024 * 1024

_LOCKFILES = frozenset({
    'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'cargo.lock',
    'poetry.lock', 'uv.lock', 'composer.lock', 'gemfile.lock',
})
_DOC_SUFFIXES = frozenset({'.md', '.rst', '.txt', '.adoc'})


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, 'st_file_attributes', 0)
        if attrs & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            return True
    except OSError:
        return False
    return False


def _read_bounded_json(path: Path, *, max_bytes: int = MAX_JSON_BYTES) -> Any | None:
    if _is_link(path) or not path.is_file():
        return None
    try:
        if path.stat().st_size > max_bytes:
            return None
        return json.loads(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return None


def _norm_rel(path: str) -> str:
    cleaned = str(path or '').replace('\\', '/')
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    return cleaned


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode('utf-8'))


def excerpt_head_tail(text: str, *, limit: int = 2000, head_ratio: float = 0.6) -> dict[str, Any]:
    """Return a bounded excerpt preserving both opening context and closing caveats/limitations."""
    raw = str(text or '')
    full = len(raw)
    if limit <= 0:
        return {'text': '', 'truncated': full > 0, 'full_chars': full, 'omitted_chars': full}
    if full <= limit:
        return {'text': raw, 'truncated': False, 'full_chars': full, 'omitted_chars': 0}
    if limit < 64:
        return {'text': raw[:limit], 'truncated': True, 'full_chars': full, 'omitted_chars': full - limit}

    # Iterate twice so the exact digit width of `omitted` is reflected inside the marker.
    omitted = max(1, full - limit + 40)
    head_len = 0
    tail_len = 0
    marker = ''
    for _ in range(3):
        marker = f'\n[... {omitted} chars omitted ...]\n'
        avail = max(0, limit - len(marker))
        head_len = max(1, int(avail * head_ratio))
        tail_len = max(1, avail - head_len)
        new_omitted = full - head_len - tail_len
        if new_omitted == omitted:
            break
        omitted = max(1, new_omitted)

    marker = f'\n[... {omitted} chars omitted ...]\n'
    avail = max(0, limit - len(marker))
    head_len = max(1, int(avail * head_ratio))
    tail_len = max(0, avail - head_len)
    omitted = max(0, full - head_len - tail_len)
    marker = f'\n[... {omitted} chars omitted ...]\n'
    if len(marker) + head_len + tail_len > limit:
        shrink = (len(marker) + head_len + tail_len) - limit
        tail_len = max(0, tail_len - shrink)
        omitted = max(0, full - head_len - tail_len)
        marker = f'\n[... {omitted} chars omitted ...]\n'
    combined = raw[:head_len] + marker + (raw[-tail_len:] if tail_len else '')
    return {
        'text': combined,
        'truncated': True,
        'full_chars': full,
        'omitted_chars': omitted,
    }


def implementer_report_handoff(
    report: str,
    *,
    session_path: Path | None = None,
    custody_root: Path | None = None,
    limit: int = IMPLEMENTER_REPORT_LIMIT,
    basis: str = 'Unverified implementer report; host checks and diff remain authoritative.',
) -> dict[str, Any]:
    """Build a bounded head+tail implementer report with verifiable recovery reference."""
    raw = str(report or '')
    ex = excerpt_head_tail(raw, limit=limit)
    out: dict[str, Any] = {
        'basis': basis,
        'text': ex['text'],
        'truncated': ex['truncated'],
        'full_chars': ex['full_chars'],
        'omitted_chars': ex['omitted_chars'],
        'full_report_sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
    }
    if session_path is not None:
        outcome_path = Path(session_path) / 'outcome.json'
        if not _is_link(outcome_path) and outcome_path.is_file():
            try:
                resolved_out = outcome_path.resolve()
                if custody_root is not None:
                    resolved_root = Path(custody_root).resolve()
                    if resolved_out.is_relative_to(resolved_root):
                        rel = resolved_out.relative_to(resolved_root).as_posix()
                    else:
                        rel = None
                else:
                    rel = outcome_path.name
                if rel:
                    out['full_report_ref'] = {
                        'path': rel,
                        'field': 'output',
                        'sha256': hashlib.sha256(outcome_path.read_bytes()).hexdigest(),
                    }
            except OSError:
                pass
    return out


def _compact_checks_summary(checks: Any) -> Any:
    if not isinstance(checks, dict):
        return checks
    summary = {}
    for name, value in checks.items():
        if isinstance(value, dict):
            row = {k: value[k] for k in ('status', 'returncode', 'passed', 'ok', 'elapsed_s') if k in value}
            summary[name] = row or {'recorded': True}
        elif isinstance(value, str) and len(value) > 160:
            summary[name] = excerpt_head_tail(value, limit=160)['text']
        else:
            summary[name] = value
    return summary


def unit_handoff_index(
    result: dict[str, Any],
    *,
    job: Path | None = None,
    custody_root: Path | None = None,
) -> dict[str, Any]:
    """Build a compact coordinator handoff index separating host-observed facts from agent claims."""
    candidate = result.get('candidate') if isinstance(result.get('candidate'), dict) else {}
    patch_path = candidate.get('patch') or result.get('patch')
    patch_rel = None
    if patch_path and custody_root is not None:
        try:
            p = Path(patch_path).resolve()
            r = Path(custody_root).resolve()
            if p.is_relative_to(r):
                patch_rel = p.relative_to(r).as_posix()
        except OSError:
            patch_rel = None
    rep = result.get('implementer_report') if isinstance(result.get('implementer_report'), dict) else None
    signals = result.get('agent_signals') if isinstance(result.get('agent_signals'), list) else []
    audit = result.get('audit') if isinstance(result.get('audit'), dict) else None
    host_facts: dict[str, Any] = {
        'verdict': result.get('verdict'),
        'applied': result.get('applied'),
        'reason': result.get('reason'),
        'route': result.get('route'),
        'changed_files': list(result.get('files') or ()),
        'checks_before': _compact_checks_summary(result.get('checks_before')),
        'checks_after': _compact_checks_summary(result.get('checks_after')),
        'patch_sha256': candidate.get('sha256'),
        **({'patch_path': patch_rel} if patch_rel else {}),
        **({'gui_checks': _compact_checks_summary(result.get('gui_checks'))} if result.get('gui_checks') else {}),
        **({'audit_verdict': audit.get('verdict')} if audit and audit.get('verdict') is not None else {}),
    }
    return {
        'schema': UNIT_HANDOFF_SCHEMA,
        'authority': 'host_facts_only',
        'claims_are_not_approval': True,
        'host_facts': host_facts,
        'unverified_claims': {
            'has_implementer_report': rep is not None,
            'report_truncated': bool(rep and rep.get('truncated')),
            'report_full_chars': rep.get('full_chars') if rep else None,
            'full_report_ref': rep.get('full_report_ref') if rep else None,
            'agent_signals_count': len(signals),
        },
    }


def _write_review_attachment(inputs: Path, filename: str, payload: Any) -> dict[str, Any]:
    target = inputs / filename
    resolved_inputs = inputs.resolve()
    if _is_link(target) or not target.resolve().is_relative_to(resolved_inputs):
        raise ValueError(f'Invalid review attachment path: {filename}')
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    target.write_bytes(raw)
    return {
        'repository': 'review',
        'path': filename,
        'sha256': hashlib.sha256(raw).hexdigest(),
        'bytes': len(raw),
    }


def _compact_string_leaves(value: Any, *, limit: int = 600) -> Any:
    if isinstance(value, str):
        if len(value) > limit:
            return excerpt_head_tail(value, limit=limit)['text']
        return value
    if isinstance(value, dict):
        return {k: _compact_string_leaves(v, limit=limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_compact_string_leaves(v, limit=limit) for v in value]
    return value


def build_compact_review_request(
    inputs: Path,
    request_body: dict[str, Any],
    *,
    raw_user_messages: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compact an auditor `request_body` into an index-on-overflow packet without losing data.

    - Always strips duplicate `unit.criteria` (already present at top-level `request_body['criteria']`).
    - Moves oversized sections (`observed_named_checks`, `before`/`after` check outputs,
      `operator_execution_controls` histories, `unit` feedback, and truncated user messages) to
      addressable sibling files inside `inputs/` (`review:<filename>`) only when they exceed
      inline byte thresholds, keeping small fixtures 100% inline and backward-compatible.
    - Returns `(compacted_request_body, externalized_attachment_descriptors)`.
    """
    body = deepcopy(request_body)
    externalized: list[dict[str, Any]] = []

    # 1. Eliminate pure duplicate `criteria` inside `unit` (already top-level `body['criteria']`),
    # and strip any prior implementer prose (`model_report`/`implementer_report`) from retry feedback
    # so auditor isolation holds on retried attempts as well.
    unit = body.get('unit')
    if isinstance(unit, dict):
        if 'criteria' in unit and body.get('criteria') == unit.get('criteria'):
            unit.pop('criteria', None)
        impl_fb = unit.get('implementation_feedback')
        if isinstance(impl_fb, dict):
            impl_fb.pop('model_report', None)
            impl_fb.pop('implementer_report', None)
        elif isinstance(impl_fb, list):
            for entry in impl_fb:
                if isinstance(entry, dict):
                    entry.pop('model_report', None)
                    entry.pop('implementer_report', None)

    # 2. Index oversized host_verification sections while keeping `gui_checks` inline.
    hv = body.get('host_verification')
    if isinstance(hv, dict):
        obs = hv.get('observed_named_checks')
        if isinstance(obs, list) and _json_size(obs) > OBSERVED_CHECKS_INLINE_BYTES:
            ref = _write_review_attachment(inputs, 'verification_checks.json', obs)
            externalized.append({'section': 'host_verification.observed_named_checks', **ref})
            succeeded = sum(1 for r in obs if isinstance(r, dict) and r.get('status') == 'succeeded')
            names = sorted({str(r.get('name') or '') for r in obs if isinstance(r, dict) and r.get('name')})
            hv['observed_named_checks'] = {
                'indexed': True,
                'total_observations': len(obs),
                'succeeded': succeeded,
                'failed': len(obs) - succeeded,
                'names': names,
                'latest': _compact_string_leaves(obs[-1], limit=400) if obs else None,
                'detail_ref': ref,
            }
        io_payload = {k: hv[k] for k in ('before', 'after') if k in hv}
        if io_payload and _json_size(io_payload) > VERIFICATION_IO_INLINE_BYTES:
            ref = _write_review_attachment(inputs, 'verification_io.json', io_payload)
            externalized.append({'section': 'host_verification.before_after', **ref})
            for k in ('before', 'after'):
                if k in hv:
                    hv[k] = _compact_string_leaves(hv[k], limit=600)
            hv['verification_io_ref'] = ref

    # 3. Index oversized operator_execution_controls when history arrays exceed inline budget.
    controls = body.get('operator_execution_controls')
    if isinstance(controls, dict):
        accounting = controls.get('cumulative_accounting')
        heavy_slice = {
            'metered_worker_history': controls.get('metered_worker_history'),
            'explicit_host_recoveries': controls.get('explicit_host_recoveries'),
            'journals': accounting.get('journals') if isinstance(accounting, dict) else None,
        }
        if _json_size(heavy_slice) > CONTROLS_INLINE_BYTES:
            ref = _write_review_attachment(inputs, 'execution_controls.json', controls)
            externalized.append({'section': 'operator_execution_controls', **ref})
            workers = controls.get('metered_worker_history') or []
            recoveries = controls.get('explicit_host_recoveries') or []
            controls['metered_worker_history'] = {
                'indexed': True,
                'count': len(workers) if isinstance(workers, list) else 0,
            }
            controls['explicit_host_recoveries'] = {
                'indexed': True,
                'count': len(recoveries) if isinstance(recoveries, list) else 0,
            }
            if 'configured_role_routes' in controls:
                routes = controls.get('configured_role_routes')
                controls['configured_role_routes'] = {
                    'indexed': True,
                    'roles': sorted(routes.keys()) if isinstance(routes, dict) else [],
                }
            if isinstance(accounting, dict):
                jlist = accounting.get('journals')
                if isinstance(jlist, list):
                    accounting['journals'] = {'indexed': True, 'count': len(jlist)}
            controls['detail_ref'] = ref

    # 4. Index oversized unit feedback arrays/strings (checked combined to avoid multi-field bloat).
    if isinstance(unit, dict):
        fb_keys = ('review_feedback', 'implementation_feedback', 'verification_feedback')
        present_fb = {k: unit[k] for k in fb_keys if k in unit}
        if present_fb and _json_size(present_fb) > UNIT_FEEDBACK_INLINE_BYTES:
            ref = _write_review_attachment(inputs, 'unit_feedback.json', present_fb)
            externalized.append({'section': 'unit.feedback', **ref})
            for k, val in present_fb.items():
                if isinstance(val, list):
                    unit[k] = {
                        'indexed': True,
                        'count': len(val),
                        'latest': _compact_string_leaves(val[-1], limit=300) if val else None,
                    }
                else:
                    unit[k] = {
                        'indexed': True,
                        'excerpt': _compact_string_leaves(val, limit=400),
                    }
            unit['feedback_ref'] = ref

    # 5. Preserve head+tail + full recovery pointer whenever user instructions exceed inline caps.
    if raw_user_messages:
        need_user_file = False
        rebuilt_recent = []
        for item in raw_user_messages[-4:]:
            raw_text = str(item.get('text') or '')
            if len(raw_text) > RECENT_USER_LIMIT:
                need_user_file = True
                ex = excerpt_head_tail(raw_text, limit=RECENT_USER_LIMIT)
                rebuilt_recent.append({
                    'message_id': item.get('message_id'),
                    'text': ex['text'],
                    'text_truncated': True,
                    'full_chars': ex['full_chars'],
                    'omitted_chars': ex['omitted_chars'],
                    'record_sha256': item.get('record_sha256'),
                })
            else:
                rebuilt_recent.append({
                    'message_id': item.get('message_id'),
                    'text': raw_text,
                    'text_truncated': False,
                    'record_sha256': item.get('record_sha256'),
                })
        latest_raw = str(raw_user_messages[-1].get('text') or '')
        latest_truncated = len(latest_raw) > LATEST_USER_LIMIT
        if latest_truncated:
            need_user_file = True
            ex_latest = excerpt_head_tail(latest_raw, limit=LATEST_USER_LIMIT)
            body['latest_user_instruction'] = ex_latest['text']
            body['latest_user_instruction_truncated'] = True
            body['latest_user_instruction_full_chars'] = ex_latest['full_chars']
        body['recent_user_instructions'] = rebuilt_recent
        if need_user_file:
            ref = _write_review_attachment(inputs, 'user_instructions.json', raw_user_messages[-4:])
            externalized.append({'section': 'user_instructions', **ref})
            for row in body['recent_user_instructions']:
                if row.get('text_truncated'):
                    row['full_ref'] = ref
            if latest_truncated:
                body['latest_user_instruction_ref'] = ref

    body['handoff_index'] = {
        'schema': HANDOFF_INDEX_SCHEMA,
        'isolation': {
            'implementer_transcript_included': False,
            'implementer_report_included': False,
        },
        'changed_files_count': len(body.get('changed_files') or ()),
        'references_count': len(body.get('source_references_to_read') or ()),
        'externalized_attachments': externalized,
    }
    return body, externalized


def classify_changed_path(rel_path: str) -> str:
    """Classify a changed path into `generated_or_doc`, `test`, or `code`."""
    norm = _norm_rel(rel_path)
    lower = norm.lower()
    name = Path(lower).name
    stem = Path(lower).stem
    suffix = Path(lower).suffix
    if (
        name in _LOCKFILES
        or 'disposition_manifest' in name
        or name.startswith('changelog')
        or name.startswith('readme')
        or lower.startswith('docs/')
        or suffix in _DOC_SUFFIXES
    ):
        return 'generated_or_doc'
    if (
        lower.startswith('tests/')
        or lower.startswith('test/')
        or '/tests/' in lower
        or '/test/' in lower
        or stem.startswith('test_')
        or stem.endswith('_test')
        or stem.endswith('.test')
        or stem.endswith('.spec')
    ):
        return 'test'
    return 'code'


def _contains_any_key(obj: Any, forbidden: frozenset[str], *, _depth: int = 0) -> bool:
    if _depth > 24:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in forbidden:
                return True
            if _contains_any_key(v, forbidden, _depth=_depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj:
            if _contains_any_key(item, forbidden, _depth=_depth + 1):
                return True
    return False


def build_review_boundary_receipt(job: Path, *, result: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Compute a read-only `tare.tools/review-boundary/1` receipt from a review job directory."""
    job = Path(job)
    req_path = job / 'input' / 'request.json'
    req = _read_bounded_json(req_path)
    if not isinstance(req, dict):
        return None

    try:
        req_raw = req_path.read_bytes()
        req_sha = hashlib.sha256(req_raw).hexdigest()
        req_bytes = len(req_raw)
    except OSError:
        req_sha, req_bytes = None, None

    diff_path = job / 'input' / 'diff.patch'
    diff_sha, diff_bytes = None, None
    if not _is_link(diff_path) and diff_path.is_file():
        try:
            if diff_path.stat().st_size <= MAX_JOURNAL_BYTES:
                diff_raw = diff_path.read_bytes()
                diff_sha = hashlib.sha256(diff_raw).hexdigest()
                diff_bytes = len(diff_raw)
        except OSError:
            pass

    changed = sorted({_norm_rel(p) for p in (req.get('changed_files') or ()) if isinstance(p, str) and p})
    refs = req.get('source_references_to_read') or ()
    existing_changed = {
        _norm_rel(r['path'])
        for r in refs
        if isinstance(r, dict) and r.get('repository') == 'candidate' and _norm_rel(r.get('path') or '') in set(changed)
    }

    read_cand: set[str] = set()
    read_review: set[str] = set()
    req_read_calls = 0
    journal_path = job / 'session' / 'journal.jsonl'
    journal_observed = False
    if not _is_link(journal_path) and journal_path.is_file():
        try:
            if journal_path.stat().st_size <= MAX_JOURNAL_BYTES:
                journal_observed = True
                req_by_id: dict[str, dict[str, Any]] = {}
                ret_by_id: dict[str, dict[str, Any]] = {}
                for raw_line in journal_path.read_text(encoding='utf-8', errors='replace').splitlines():
                    try:
                        obj = json.loads(raw_line)
                        ev = obj.get('event') if isinstance(obj.get('event'), dict) else obj
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    kind = ev.get('kind')
                    if kind == 'effect_requested' and isinstance(ev.get('tool_call'), dict):
                        eid = ev.get('effect_id')
                        if isinstance(eid, str):
                            req_by_id[eid] = ev['tool_call']
                    elif kind == 'effect_returned' and isinstance(ev.get('result'), dict):
                        eid = ev['result'].get('effect_id')
                        if isinstance(eid, str):
                            ret_by_id[eid] = ev['result']
                for eid, tc in req_by_id.items():
                    if tc.get('name') != 'read':
                        continue
                    try:
                        args = json.loads(tc.get('arguments_json') or '{}')
                    except ValueError:
                        continue
                    if not isinstance(args, dict):
                        continue
                    repo_alias = args.get('repository')
                    rel = _norm_rel(args.get('path') or '')
                    if repo_alias == 'review' and rel == 'request.json':
                        req_read_calls += 1
                    ret = ret_by_id.get(eid) or {}
                    if ret.get('status') != 'succeeded':
                        continue
                    if repo_alias == 'candidate' and rel:
                        read_cand.add(rel)
                    elif repo_alias == 'review' and rel:
                        read_review.add(rel)
        except OSError:
            pass

    read_changed = sorted(existing_changed & read_cand)
    unread_changed = sorted(existing_changed - read_cand)
    unread_by_class: dict[str, list[str]] = {'code': [], 'test': [], 'generated_or_doc': []}
    for path in unread_changed:
        unread_by_class[classify_changed_path(path)].append(path)

    handoff_index = req.get('handoff_index') if isinstance(req.get('handoff_index'), dict) else {}
    ext_attachments = handoff_index.get('externalized_attachments') if isinstance(handoff_index.get('externalized_attachments'), list) else []
    ext_paths = {_norm_rel(a.get('path') or '') for a in ext_attachments if isinstance(a, dict) and a.get('path')}
    attachments_read = sorted(ext_paths & read_review)

    res = result if isinstance(result, dict) else {}
    verdict = str(res.get('verdict') or '').upper() or None
    remaining = res.get('remaining') if isinstance(res.get('remaining'), list) else []
    cov_ratio = round(len(read_changed) / len(existing_changed), 4) if existing_changed else 1.0

    # Check isolation recursively across request.json and any sibling review attachment (e.g. unit_feedback.json).
    # Unreadable or over-limit attachments leave isolation explicitly unknown (None), never certified True.
    report_keys = frozenset({'implementer_report', 'model_report'})
    transcript_keys = frozenset({'worker_transcript'})
    has_report_leak = _contains_any_key(req, report_keys)
    has_transcript_leak = _contains_any_key(req, transcript_keys)
    unverified_attachments: list[str] = []
    for att_name in sorted(ext_paths):
        att_data = _read_bounded_json(job / 'input' / att_name)
        if att_data is None:
            unverified_attachments.append(att_name)
            continue
        if not has_report_leak and _contains_any_key(att_data, report_keys):
            has_report_leak = True
        if not has_transcript_leak and _contains_any_key(att_data, transcript_keys):
            has_transcript_leak = True

    report_excluded: bool | None = False if has_report_leak else (None if unverified_attachments else True)
    transcript_excluded: bool | None = False if has_transcript_leak else (None if unverified_attachments else True)

    return {
        'schema': BOUNDARY_RECEIPT_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'isolation': {
            'request_sha256': req_sha,
            'request_bytes': req_bytes,
            'diff_sha256': diff_sha,
            'diff_bytes': diff_bytes,
            'implementer_report_excluded': report_excluded,
            'implementer_transcript_excluded': transcript_excluded,
            **({'unverified_attachments': unverified_attachments} if unverified_attachments else {}),
            'externalized_attachments': [
                {'section': a.get('section'), 'path': a.get('path'), 'bytes': a.get('bytes')}
                for a in ext_attachments if isinstance(a, dict)
            ],
        },
        'coverage': {
            'coverage_granularity': 'file',
            'journal_observed': journal_observed,
            'verdict': verdict,
            'changed_files_total': len(changed),
            'changed_files_existing': len(existing_changed),
            'changed_files_read': read_changed,
            'changed_files_unread': unread_changed,
            'changed_files_unread_by_class': unread_by_class,
            'coverage_ratio': cov_ratio,
            'diff_read': 'diff.patch' in read_review,
            'request_read_calls': req_read_calls,
            'attachments_read': attachments_read,
            'declared_remaining_count': len(remaining),
            'undeclared_unread_changed': bool(
                journal_observed and verdict == 'ACCEPT' and unread_changed and len(remaining) == 0
            ),
        },
    }


def scan_session_reviews(custody: Path) -> tuple[dict[str, Any], list[str]]:
    """Read-only scan of `custody/reviews/*` returning aggregate boundary & coverage metrics."""
    reviews_dir = Path(custody) / 'reviews'
    stats: dict[str, Any] = {
        'reviews_scanned': 0,
        'accept_reviews': 0,
        'accept_with_unread_changed': 0,
        'accept_with_unread_code': 0,
        'accept_undeclared_unread': 0,
        'isolation_violations': 0,
        'multi_read_request_audits': 0,
        'unread_samples': [],
    }
    warnings: list[str] = []
    if not reviews_dir.exists():
        return stats, warnings
    if _is_link(reviews_dir):
        warnings.append(f'Refusing symlink reviews directory: {reviews_dir}')
        return stats, warnings
    if not reviews_dir.is_dir():
        return stats, warnings

    for entry in sorted(reviews_dir.iterdir(), key=lambda p: p.name):
        if _is_link(entry):
            warnings.append(f'Skipped symlink review directory: {entry.name}')
            continue
        if not entry.is_dir():
            continue
        rec_path = entry / 'receipt.json'
        rec = _read_bounded_json(rec_path) if rec_path.exists() else None
        result = rec.get('result') if isinstance(rec, dict) and isinstance(rec.get('result'), dict) else {}
        boundary = rec.get('boundary_receipt') if isinstance(rec, dict) and isinstance(rec.get('boundary_receipt'), dict) else None
        if boundary is None:
            boundary = build_review_boundary_receipt(entry, result=result)
        if not isinstance(boundary, dict):
            continue

        stats['reviews_scanned'] += 1
        iso = boundary.get('isolation') if isinstance(boundary.get('isolation'), dict) else {}
        if iso.get('implementer_report_excluded') is False or iso.get('implementer_transcript_excluded') is False:
            stats['isolation_violations'] += 1

        cov = boundary.get('coverage') if isinstance(boundary.get('coverage'), dict) else {}
        if int(cov.get('request_read_calls') or 0) > 1:
            stats['multi_read_request_audits'] += 1
        verdict = str(cov.get('verdict') or result.get('verdict') or '').upper()
        if verdict == 'ACCEPT':
            stats['accept_reviews'] += 1
            unread = cov.get('changed_files_unread') if isinstance(cov.get('changed_files_unread'), list) else []
            if unread:
                stats['accept_with_unread_changed'] += 1
                by_cls = cov.get('changed_files_unread_by_class') if isinstance(cov.get('changed_files_unread_by_class'), dict) else {}
                unread_code = by_cls.get('code') if isinstance(by_cls.get('code'), list) else []
                if unread_code:
                    stats['accept_with_unread_code'] += 1
                if cov.get('undeclared_unread_changed') is True:
                    stats['accept_undeclared_unread'] += 1
                if len(stats['unread_samples']) < 5:
                    stats['unread_samples'].append({
                        'review': entry.name,
                        'unread': unread[:5],
                        'unread_code': unread_code[:5],
                        'declared_remaining': int(cov.get('declared_remaining_count') or 0),
                        'diff_read': bool(cov.get('diff_read')),
                    })

    return stats, warnings
