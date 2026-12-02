"""Read-only AQA-04 / DEC-04 shadow qualification of JEV / local judge materiality triage.

Extracts real `REVISE` findings from saved session custody (`agent-sessions/*/reviews/*`), checks
envelope admission against `compute_plane.choice_assessment.validate_request` (8 KiB bound) under
both full-diff and finding-scoped-diff envelopes without silently clipping a finding's hunks, and
evaluates shadow triage consequences across thresholds without altering historical verdicts or
granting automatic demotion authority.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Callable


SCHEMA = 'tare.tools/triage-qualification/1'
DEFAULT_THRESHOLDS = (0.80, 0.90, 0.95)
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_DIFF_BYTES = 8 * 1024 * 1024

_DIFF_HEADER_RE = re.compile(r'^diff --git (?:"([^"]+)"|(\S+)) (?:"([^"]+)"|(\S+))\s*$')
_CRITERION_REF_RE = re.compile(r'\bcriterion\s+(\d+)\b', re.IGNORECASE)
_PATH_REF_RE = re.compile(r'([\w./-]+\.\w+):(\d+)(?:\s*[-\u2013]\s*(\d+))?')


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-style octal/escaped quoted paths (e.g. accented UTF-8 filenames)."""
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {'n': 10, 'r': 13, 't': 9, 'b': 8, 'f': 12, 'a': 7, 'v': 11, '"': 34, '\\': 92}
    while i < n:
        ch = raw[i]
        if ch == '\\' and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in '01234567' for c in raw[i + 1:i + 4]):
                out.append(int(raw[i + 1:i + 4], 8))
                i += 4
                continue
        out.extend(ch.encode('utf-8'))
        i += 1
    return out.decode('utf-8', errors='replace')


def _parse_diff_header(line: str) -> tuple[str, str] | None:
    if not line.startswith('diff --git '):
        return None
    m = _DIFF_HEADER_RE.match(line)
    if m:
        raw_a = _unquote_git_path(m.group(1)) if m.group(1) is not None else m.group(2)
        raw_b = _unquote_git_path(m.group(3)) if m.group(3) is not None else m.group(4)
        return _norm_path(raw_a), _norm_path(raw_b)
    # Fallback for unquoted paths containing spaces: `diff --git a/<p> b/<p>`
    rest = line[len('diff --git '):].strip()
    sep = ' b/'
    if rest.startswith('a/') and sep in rest:
        a_part, b_part = rest.split(sep, 1)
        return _norm_path(a_part), _norm_path('b/' + b_part)
    return '', ''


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


def _read_json(path: Path, *, max_bytes: int = MAX_JSON_BYTES) -> Any | None:
    if _is_link(path) or not path.is_file():
        return None
    try:
        if path.stat().st_size > max_bytes:
            return None
        return json.loads(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return None


def _read_text(path: Path, *, max_bytes: int = MAX_DIFF_BYTES) -> str | None:
    if _is_link(path) or not path.is_file():
        return None
    try:
        if path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None


def _norm_path(raw: str) -> str:
    cleaned = str(raw or '').strip().replace('\\', '/')
    while cleaned.startswith('./'):
        cleaned = cleaned[2:]
    if cleaned.startswith(('a/', 'b/')):
        cleaned = cleaned[2:]
    return cleaned


def slice_unified_diff(diff_text: str, target_paths: list[str]) -> tuple[str, list[str]]:
    """Return complete per-file unified diff sections matching `target_paths` (never clipping hunks)."""
    targets = {_norm_path(p) for p in target_paths if isinstance(p, str) and p.strip()}
    if not targets or not diff_text:
        return '', []
    sections: list[tuple[str, str, list[str]]] = []
    cur_a, cur_b, cur_lines = '', '', []
    for line in diff_text.splitlines(keepends=True):
        parsed = _parse_diff_header(line)
        if parsed is not None:
            if cur_lines:
                sections.append((cur_a, cur_b, cur_lines))
            cur_a, cur_b, cur_lines = parsed[0], parsed[1], [line]
        elif cur_lines:
            cur_lines.append(line)
    if cur_lines:
        sections.append((cur_a, cur_b, cur_lines))

    matched_blocks: list[str] = []
    matched_paths: list[str] = []
    for pa, pb, lines in sections:
        if pa in targets or pb in targets or any(
            pa.endswith('/' + t) or pb.endswith('/' + t) for t in targets
        ):
            matched_blocks.append(''.join(lines))
            matched_paths.append(pb or pa)
    return ''.join(matched_blocks), matched_paths


def _finding_paths(finding: Any) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()

    def _add(p: Any):
        if not isinstance(p, str) or not p.strip():
            return
        norm = _norm_path(p)
        if norm and norm not in seen and not norm.endswith(('request.json', 'diff.patch', 'REQUEST.md')):
            seen.add(norm)
            paths.append(norm)

    if isinstance(finding, dict):
        for p in finding.get('paths') or ():
            _add(p)
        for src in finding.get('sources') or ():
            if isinstance(src, dict) and src.get('repository') == 'candidate':
                _add(src.get('path'))
        claim = str(finding.get('claim') or '')
    else:
        claim = str(finding or '')
    for m in _PATH_REF_RE.finditer(claim):
        _add(m.group(1))
    return paths


def _recover_latest_instruction(req: dict[str, Any], input_dir: Path | None) -> tuple[str, bool]:
    """Return `(latest_user_instruction, incomplete)` without silently clipping tail requirements."""
    latest = str(req.get('latest_user_instruction') or '').strip()
    if req.get('latest_user_instruction_truncated') is not True:
        return latest, False
    # Attempt to recover the full last user message from sibling input/user_instructions.json when safe.
    if input_dir is not None:
        ref = req.get('latest_user_instruction_ref')
        ref_rel = ref.get('path') if isinstance(ref, dict) else None
        cand_name = ref_rel if isinstance(ref_rel, str) and ref_rel and '/' not in ref_rel and '\\' not in ref_rel and ref_rel not in ('.', '..') else 'user_instructions.json'
        cand = input_dir / cand_name
        data = _read_json(cand)
        if isinstance(data, list) and data:
            last = str(data[-1] or '').strip()
            if last:
                return last, False
    return latest, True


def _build_user_request(req: dict[str, Any], claim: str, *, input_dir: Path | None = None) -> tuple[str, bool, bool]:
    """Build obligation context from `request.json` without clipping `latest_user_instruction`.

    Returns `(text, criteria_scoped, user_instruction_incomplete)`. If preserving the full
    instruction pushes the packet over 8 KiB, `build_materiality_packet()` fails closed via
    `validate_request()` rather than silently dropping tail requirements.
    """
    objective = str(req.get('objective') or '').strip()
    latest, latest_incomplete = _recover_latest_instruction(req, input_dir)
    criteria = [str(c).strip() for c in (req.get('criteria') or ()) if isinstance(c, str) and c.strip()]
    parts = []
    if objective:
        parts.append(f'Objective: {objective}')
    if latest and latest != objective:
        parts.append(f'Latest user instruction: {latest}')
    full_criteria_block = ''
    if criteria:
        full_criteria_block = 'Criteria:\n' + '\n'.join(f'{i}. {c}' for i, c in enumerate(criteria, 1))
    full_text = '\n\n'.join([*parts, *([full_criteria_block] if full_criteria_block else [])])
    if len(full_text.encode('utf-8')) <= 2400 or not criteria:
        return full_text, False, latest_incomplete

    # Select explicitly referenced criterion numbers (1-indexed) to avoid overflowing 8 KiB with unrelated criteria.
    cited_nums = {int(m.group(1)) for m in _CRITERION_REF_RE.finditer(claim) if m.group(1).isdigit()}
    selected = [
        f'{i}. {c}' for i, c in enumerate(criteria, 1) if i in cited_nums
    ]
    if selected:
        scoped_block = f'Referenced criteria (of {len(criteria)} total):\n' + '\n'.join(selected)
        return '\n\n'.join([*parts, scoped_block]), True, latest_incomplete
    return '\n\n'.join(parts), True, latest_incomplete


def _session_applied_paths(session_dir: Path) -> tuple[bool, set[str]]:
    """Return `(any_unit_applied, set_of_applied_changed_paths)` from `session_dir/units/*/receipt.json`."""
    units_dir = session_dir / 'units'
    if _is_link(units_dir) or not units_dir.is_dir():
        return False, set()
    any_applied = False
    applied_paths: set[str] = set()
    for udir in sorted(units_dir.iterdir(), key=lambda p: p.name):
        if _is_link(udir) or not udir.is_dir():
            continue
        rec = _read_json(udir / 'receipt.json')
        if not isinstance(rec, dict):
            continue
        res = rec.get('result') if isinstance(rec.get('result'), dict) else {}
        if res.get('applied') is True:
            any_applied = True
            for f in res.get('files') or ():
                if isinstance(f, str) and f:
                    applied_paths.add(_norm_path(f))
            for f in (rec.get('unit') or {}).get('target_paths') or ():
                if isinstance(f, str) and f:
                    applied_paths.add(_norm_path(f))
    return any_applied, applied_paths


def build_materiality_packet(case: dict[str, Any], *, diff_mode: str = 'scoped') -> tuple[dict[str, Any], int, str | None]:
    """Construct and validate a `turn_engine.triage()` materiality packet under `validate_request` (8 KiB bound)."""
    from compute_plane.choice_assessment import validate_request
    from .turn_engine import MATERIALITY, MATERIALITY_QUESTION

    patch_text = case['full_diff'] if diff_mode == 'full' else case['scoped_diff']
    if diff_mode == 'scoped' and not patch_text:
        # No file-level match inside diff.patch: fall back to full_diff (never invent or clip diff context).
        patch_text = case['full_diff']
    packet = {
        'state': json.dumps({
            'user_request': case['user_request'],
            'audit_finding': case['claim'],
            'change': patch_text,
        }, ensure_ascii=False),
        'question': MATERIALITY_QUESTION,
        'options': MATERIALITY,
    }
    raw_bytes = len(json.dumps(packet, ensure_ascii=False).encode('utf-8'))
    if case.get('user_instruction_incomplete'):
        return packet, raw_bytes, 'INCOMPLETE_USER_INSTRUCTION_CONTEXT'
    try:
        validate_request(packet)
    except ValueError as exc:
        return packet, raw_bytes, str(exc)
    return packet, raw_bytes, None


def extract_revise_findings(storage_root: str | Path, *, limit: int | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract all recorded `REVISE` review findings from `storage_root/agent-sessions/*/reviews/*`."""
    root = Path(storage_root)
    sessions_dir = root / 'agent-sessions'
    cases: list[dict[str, Any]] = []
    warnings: list[str] = []
    if _is_link(sessions_dir):
        return [], [f'Refusing symlink agent-sessions directory: {sessions_dir}']
    if not sessions_dir.is_dir():
        return [], warnings

    for sess in sorted(sessions_dir.iterdir(), key=lambda p: p.name):
        if _is_link(sess) or not sess.is_dir():
            continue
        reviews_dir = sess / 'reviews'
        if _is_link(reviews_dir) or not reviews_dir.is_dir():
            continue
        any_applied, applied_paths = _session_applied_paths(sess)
        for rev in sorted(reviews_dir.iterdir(), key=lambda p: p.name):
            if _is_link(rev) or not rev.is_dir():
                continue
            rec = _read_json(rev / 'receipt.json')
            if not isinstance(rec, dict):
                continue
            res = rec.get('result') if isinstance(rec.get('result'), dict) else {}
            if str(res.get('verdict') or '').upper() != 'REVISE':
                continue
            input_dir = rev / 'input'
            if _is_link(input_dir):
                warnings.append(f'Refusing symlink review input directory: {sess.name[:8]}/{rev.name[:8]}/input')
                continue
            req = _read_json(input_dir / 'request.json')
            diff_text = _read_text(input_dir / 'diff.patch')
            if not isinstance(req, dict) or diff_text is None:
                warnings.append(f'Missing request.json or diff.patch for {sess.name[:8]}/{rev.name[:8]}')
                continue
            changed_files = [_norm_path(p) for p in (req.get('changed_files') or ()) if isinstance(p, str) and p]
            findings = res.get('findings') or []
            for fidx, finding in enumerate(findings):
                claim = str(finding.get('claim') if isinstance(finding, dict) else finding or '').strip()
                if not claim:
                    continue
                paths = _finding_paths(finding)
                repeated = finding.get('repeated') if isinstance(finding, dict) and isinstance(finding.get('repeated'), bool) else None
                scoped_diff, matched_paths = slice_unified_diff(diff_text, paths or changed_files)
                user_req, criteria_scoped, user_instruction_incomplete = _build_user_request(
                    req, claim, input_dir=input_dir
                )
                overlap_applied = any_applied and (
                    not (paths or changed_files)
                    or bool(set(paths or changed_files) & applied_paths)
                )
                hist_outcome = 'applied_later' if overlap_applied else ('never_applied' if not any_applied else 'other_unit_applied')
                case: dict[str, Any] = {
                    'case_id': f'{sess.name[:8]}:{rev.name[:8]}:f{fidx}',
                    'session_id': sess.name,
                    'review_id': rev.name,
                    'finding_index': fidx,
                    'review_finding_count': len(findings),
                    'claim': claim,
                    'claim_sha256': hashlib.sha256(claim.encode('utf-8')).hexdigest()[:16],
                    'paths': paths,
                    'changed_files': changed_files,
                    'matched_diff_paths': matched_paths,
                    'repeated': repeated,
                    'user_request': user_req,
                    'criteria_scoped': criteria_scoped,
                    'user_instruction_incomplete': user_instruction_incomplete,
                    'full_diff': diff_text,
                    'scoped_diff': scoped_diff,
                    'full_diff_bytes': len(diff_text.encode('utf-8')),
                    'scoped_diff_bytes': len(scoped_diff.encode('utf-8')),
                    'historical_outcome': hist_outcome,
                }
                _, full_bytes, full_err = build_materiality_packet(case, diff_mode='full')
                _, scoped_bytes, scoped_err = build_materiality_packet(case, diff_mode='scoped')
                case['full_packet_bytes'] = full_bytes
                case['full_diff_fits'] = full_err is None
                case['full_diff_error'] = full_err
                case['scoped_packet_bytes'] = scoped_bytes
                case['scoped_diff_fits'] = scoped_err is None
                case['scoped_diff_error'] = scoped_err
                cases.append(case)
                if limit is not None and len(cases) >= limit:
                    return cases, warnings
    return cases, warnings


def evaluate_shadow(
    cases: list[dict[str, Any]],
    *,
    assessor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    thresholds: tuple[float, ...] = DEFAULT_THRESHOLDS,
    diff_mode: str = 'scoped',
    judge_label: str = 'local',
    storage_label: str = '',
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Run read-only shadow materiality evaluation over extracted `REVISE` findings.

    When `assessor` is `None`, performs a zero-inference eligibility/overflow census only.
    Never modifies custody receipts or grants automatic demotion authority.
    """
    if diff_mode not in ('full', 'scoped'):
        raise ValueError(f'Unsupported diff_mode: {diff_mode!r}')
    ordered_thresholds = tuple(sorted(float(t) for t in thresholds))
    thresh_keys = [f'{t:.2f}' for t in ordered_thresholds]

    review_ids = sorted({c['review_id'] for c in cases})
    full_eligible = sum(1 for c in cases if c.get('full_diff_fits'))
    scoped_eligible = sum(1 for c in cases if c.get('scoped_diff_fits'))

    item_results: list[dict[str, Any]] = []
    by_review: dict[str, list[dict[str, Any]]] = {}
    ms_values: list[float] = []
    total_input_tokens = 0
    scored_count = 0
    overflow_count = 0
    failure_count = 0

    for case in cases:
        packet, pkt_bytes, err = build_materiality_packet(case, diff_mode=diff_mode)
        row: dict[str, Any] = {
            'case_id': case['case_id'],
            'session_id': case['session_id'],
            'review_id': case['review_id'],
            'finding_index': case['finding_index'],
            'review_finding_count': int(case.get('review_finding_count') or 1),
            'claim': case['claim'],
            'paths': list(case.get('paths') or ()),
            'repeated': case.get('repeated'),
            'historical_outcome': case.get('historical_outcome'),
            'packet_bytes': pkt_bytes,
            'criteria_scoped': bool(case.get('criteria_scoped')),
            'eligible': err is None,
            'abstained_reason': err,
            'choice': None,
            'p_material': None,
            'p_residual': None,
            'model': None,
            'ms': None,
            'input_tokens': None,
            'failure': None,
            'would_demote_at': {k: False for k in thresh_keys},
        }
        if err is not None:
            overflow_count += 1
        elif assessor is not None:
            started = time.monotonic()
            try:
                ans = assessor(packet)
                elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
                probs = ans.get('probabilities') if isinstance(ans, dict) else None
                choice = ans.get('choice') if isinstance(ans, dict) else None
                if not isinstance(probs, dict) or choice not in ('material', 'residual'):
                    raise ValueError('ASSESSMENT_ANSWER_INVALID')
                p_mat = float(probs.get('material', 0.0))
                p_res = float(probs.get('residual', 0.0))
                model_id = (ans.get('model_identity') or {}).get('model') if isinstance(ans.get('model_identity'), dict) else ans.get('model')
                usage = ans.get('usage') if isinstance(ans.get('usage'), dict) else {}
                in_tok = usage.get('input_tokens')
                row.update(
                    choice=choice,
                    p_material=round(p_mat, 4),
                    p_residual=round(p_res, 4),
                    model=model_id,
                    ms=elapsed_ms,
                    input_tokens=in_tok if type(in_tok) is int and in_tok >= 0 else None,
                    would_demote_at={
                        f'{t:.2f}': bool(choice == 'residual' and p_res >= t)
                        for t in ordered_thresholds
                    },
                )
                scored_count += 1
                ms_values.append(elapsed_ms)
                if type(in_tok) is int and in_tok >= 0:
                    total_input_tokens += in_tok
            except Exception as exc:
                failure_count += 1
                row['failure'] = str(exc)[:160]
                row['ms'] = round((time.monotonic() - started) * 1000.0, 1)
        item_results.append(row)
        by_review.setdefault(f"{case['session_id']}:{case['review_id']}", []).append(row)

    by_threshold: dict[str, dict[str, Any]] = {}
    for tk in thresh_keys:
        demoted = [r for r in item_results if r['would_demote_at'][tk]]
        fully_cleared = 0
        partially_trimmed = 0
        for r_items in by_review.values():
            d_here = sum(1 for r in r_items if r['would_demote_at'][tk])
            expected_total = max(len(r_items), max(int(r.get('review_finding_count') or 0) for r in r_items))
            if d_here == expected_total and expected_total > 0:
                fully_cleared += 1
            elif d_here > 0:
                partially_trimmed += 1
        by_threshold[tk] = {
            'demoted_findings': len(demoted),
            'kept_findings': len(item_results) - len(demoted),
            'demotion_rate_over_scored': round(len(demoted) / scored_count, 4) if scored_count else None,
            'demotion_rate_over_all': round(len(demoted) / len(item_results), 4) if item_results else None,
            'reviews_fully_cleared': fully_cleared,
            'reviews_partially_trimmed': partially_trimmed,
            'repeated_findings_demoted': sum(1 for r in demoted if r.get('repeated') is True),
            'demoted_in_later_applied_units': sum(1 for r in demoted if r.get('historical_outcome') == 'applied_later'),
        }

    ref_key = '0.90' if '0.90' in by_threshold else thresh_keys[-1]
    checklist = [
        {
            'case_id': r['case_id'],
            'p_residual': r['p_residual'],
            'repeated': r['repeated'],
            'historical_outcome': r['historical_outcome'],
            'paths': r['paths'],
            'claim': r['claim'][:300],
        }
        for r in sorted(
            (r for r in item_results if r['would_demote_at'][ref_key]),
            key=lambda x: (-(x['p_residual'] or 0.0), x['case_id']),
        )
    ]

    if assessor is None:
        recommendation = 'DRY_RUN_CENSUS_ONLY'
    elif scored_count == 0:
        recommendation = 'INCONCLUSIVE_ZERO_SCORED'
    elif by_threshold[ref_key]['demoted_findings'] == 0:
        recommendation = 'KEEP_DISABLED_ZERO_SHADOW_DEMOTIONS'
    elif by_threshold[ref_key]['reviews_fully_cleared'] == 0:
        recommendation = 'KEEP_DISABLED_NO_ROUND_SAVINGS'
    else:
        recommendation = 'HUMAN_ADJUDICATION_REQUIRED_BEFORE_ANY_OPT_IN'

    return {
        'schema': SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'storage_written': False,
        'mode': 'dry_run_census' if assessor is None else 'shadow_replay',
        'judge': judge_label if assessor is not None else None,
        'diff_mode': diff_mode,
        'storage': storage_label,
        'corpus': {
            'revise_reviews': len(review_ids),
            'findings_total': len(cases),
            'full_diff_eligible': full_eligible,
            'scoped_diff_eligible': scoped_eligible,
            'full_diff_overflow': len(cases) - full_eligible,
            'scoped_diff_overflow': len(cases) - scoped_eligible,
        },
        'execution': {
            'scored': scored_count,
            'abstained_overflow': overflow_count,
            'failures': failure_count,
            'mean_ms': round(sum(ms_values) / len(ms_values), 1) if ms_values else None,
            'total_input_tokens': total_input_tokens if scored_count else None,
        },
        'by_threshold': by_threshold,
        'reference_threshold': ref_key,
        'adjudication_checklist': checklist,
        'recommendation': recommendation,
        'warnings': list(warnings or ()),
        'items': item_results,
    }


def render_report(report: dict[str, Any]) -> str:
    c = report['corpus']
    ex = report['execution']
    lines = [
        f"Triage Shadow Qualification ({report['schema']}) — mode={report['mode']} diff_mode={report['diff_mode']}",
        f"Corpus: {c['revise_reviews']} REVISE reviews, {c['findings_total']} findings "
        f"(8 KiB eligible: full_diff={c['full_diff_eligible']}/{c['findings_total']}, "
        f"scoped_diff={c['scoped_diff_eligible']}/{c['findings_total']})",
    ]
    if report['mode'] == 'shadow_replay':
        lines.append(
            f"Execution ({report['judge']}): scored={ex['scored']}, overflow_abstained={ex['abstained_overflow']}, "
            f"failures={ex['failures']}, mean_ms={ex['mean_ms']}, input_tokens={ex['total_input_tokens']}"
        )
        for tk, stats in report['by_threshold'].items():
            lines.append(
                f"  @{tk}: demoted={stats['demoted_findings']}/{c['findings_total']} "
                f"| reviews_fully_cleared={stats['reviews_fully_cleared']}/{c['revise_reviews']} "
                f"| partially_trimmed={stats['reviews_partially_trimmed']} "
                f"| repeated_demoted={stats['repeated_findings_demoted']} "
                f"| later_applied_demoted={stats['demoted_in_later_applied_units']}"
            )
    lines.append(f"Recommendation: {report['recommendation']} (authority_granted=False)")
    if report['adjudication_checklist']:
        lines.append(f"Adjudication checklist (@{report['reference_threshold']}, {len(report['adjudication_checklist'])} items):")
        for item in report['adjudication_checklist']:
            lines.append(
                f"  - [{item['case_id']}] p_res={item['p_residual']} repeated={item['repeated']} "
                f"hist={item['historical_outcome']} :: {item['claim'][:140]}"
            )
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    """`python -m relay.triage_qualification [--storage DIR] [--mode full|scoped] [--run-local-judge URL]`."""
    parser = argparse.ArgumentParser(
        prog='relay.triage_qualification',
        description='Read-only AQA-04 shadow qualification of JEV/local materiality triage over saved REVISE reviews.',
    )
    parser.add_argument('--storage', type=Path, default=None, help='Storage root containing agent-sessions/')
    parser.add_argument('--mode', choices=('full', 'scoped'), default='scoped', help='Diff envelope mode')
    parser.add_argument('--limit', type=int, default=None, help='Optional cap on extracted findings')
    parser.add_argument('--run-local-judge', dest='local_url', default=None,
                        help='Explicit local NInfer chat/completions URL to score eligible findings in shadow')
    parser.add_argument('--model', default='qwen38-gsq', help='Model ID for --run-local-judge (default: qwen38-gsq)')
    parser.add_argument('--timeout', type=float, default=15.0, help='Per-request timeout seconds for local judge')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON report')
    args = parser.parse_args(argv)

    if args.storage is not None:
        storage = args.storage
    else:
        from .native_installation import storage_root
        storage = storage_root()

    cases, warnings = extract_revise_findings(storage, limit=args.limit)
    assessor = None
    judge_label = 'none'
    if args.local_url:
        from compute_plane.ninfer_litjev import assess as local_assess
        url = args.local_url
        model = args.model
        timeout = args.timeout
        assessor = lambda packet: local_assess(packet, url=url, model=model, timeout=timeout)
        judge_label = f'local:{model}'

    report = evaluate_shadow(
        cases,
        assessor=assessor,
        diff_mode=args.mode,
        judge_label=judge_label,
        storage_label=str(storage),
        warnings=warnings,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_report(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
