"""Strictly bounded programmatic read-only dense evidence/context aggregation (MEM-09).

Provides deterministic, zero-model-call, strictly read-only multi-step aggregation over large
custody/session/document corpora where linear reading or single-pass retrieval overflows context.

Hard ceilings (fail-closed; caller requests above these caps are rejected):
- `MAX_SUBQUERIES = 4` subqueries per episode.
- `MAX_DEPTH = 2` (depth 0 root scan -> depth 1 drilldown -> depth 2 cross-check).
- `MAX_EPISODE_READ_BYTES = 1_048_576` (1 MiB total bytes read across all files in an episode).
- `MAX_DEADLINE_SECONDS = 120.0` wall-clock deadline per episode.
- `MAX_OUTPUT_BYTES = 32_768` bounded dense report payload.

Security & epistemic invariants:
- `authority_granted = False`, `effects_authorized = False`, `evidence_only = True`,
  `storage_written = False`, `model_calls = 0`.
- Zero `eval`/`exec`, zero network, zero writes, symlink/reparse-point refusal (`_no_links`),
  regular files confined strictly within caller-supplied roots.
- Every finding carries exact source path + SHA-256 provenance of the observed slice; skipped or
  budget-truncated files remain visible in `omitted_refs`, and unmatched queries abstain explicitly
  (`ABSTAIN_INSUFFICIENT_EVIDENCE`).
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any

from .evidence_set import extract_facets


PLAN_SCHEMA = 'tare.tools/programmatic-read-plan/1'
REPORT_SCHEMA = 'tare.tools/programmatic-read-report/1'

MAX_SUBQUERIES = 4
MAX_DEPTH = 2
MAX_EPISODE_READ_BYTES = 1024 * 1024  # 1 MiB hard cap per episode
MAX_DEADLINE_SECONDS = 120.0
MAX_FILE_SLICE_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 32 * 1024
MAX_FILES_DISCOVERED = 2048
MAX_EXCERPT_CHARS = 360

ALLOWED_OPS = frozenset({
    'scan_files',
    'grep_pattern',
    'json_extract',
    'session_summary',
    'cross_reference',
})

TEXT_SUFFIXES = frozenset({
    '.json', '.jsonl', '.md', '.txt', '.log', '.csv', '.tsv', '.yaml', '.yml', '.toml', '.py', '.rst',
})

SKIP_DIRS = frozenset({
    '.git', '__pycache__', 'node_modules', '.pytest_cache', '.venv', 'venv', '.mypy_cache', '.ruff_cache',
})

COUNTER_EVIDENCE_MARKERS = (
    'failed', 'error', 'revise', 'blocked', 'veto', 'rejected', 'contradict',
    'stale', 'superseded', 'incomplete', 'inconclusive', 'timeout', 'refused',
)


def _is_link(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    if attrs & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
        return True
    return False


def _no_links(path: Path) -> None:
    for part in (*reversed(path.parents), path):
        if not part.exists() and not part.is_symlink():
            continue
        if _is_link(part):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _validate_roots(roots: list[str | Path]) -> list[Path]:
    if not roots:
        raise ValueError('At least one readable root directory or regular file is required.')
    resolved: list[Path] = []
    seen: set[str] = set()
    for raw in roots:
        p = Path(raw).absolute()
        _no_links(p)
        if not p.exists():
            raise ValueError(f'Root path does not exist: {p}')
        real = p.resolve()
        key = os.path.normcase(str(real))
        if key not in seen:
            seen.add(key)
            resolved.append(real)
    return resolved


def _discover_files(
    roots: list[Path],
    meter: _EpisodeMeter,
) -> tuple[list[tuple[Path, int]], int, list[dict[str, Any]]]:
    """Deterministically discover regular text-like files under `roots` within episode deadline & file cap."""
    found: list[tuple[Path, int]] = []
    skipped: list[dict[str, Any]] = []
    corpus_total_bytes = 0
    capped = False

    def _visit_file(fp: Path) -> bool:
        nonlocal corpus_total_bytes, capped
        if not meter.check_deadline():
            return False
        if _is_link(fp):
            skipped.append({'path': str(fp), 'reason': 'symlink_or_reparse_point'})
            return True
        try:
            st = fp.lstat()
        except OSError:
            return True
        if not stat.S_ISREG(st.st_mode):
            return True
        if fp.suffix.lower() not in TEXT_SUFFIXES:
            return True
        corpus_total_bytes += st.st_size
        if len(found) < MAX_FILES_DISCOVERED:
            found.append((fp, st.st_size))
            return True
        capped = True
        meter.budget_stop_reason = meter.budget_stop_reason or 'max_files_discovered_cap'
        skipped.append({'path': str(fp), 'size_bytes': st.st_size, 'reason': 'max_files_discovered_cap'})
        return False

    for root in roots:
        if capped or not meter.check_deadline():
            break
        if root.is_file():
            _visit_file(root)
            continue
        stack = [root]
        while stack and not capped and meter.check_deadline():
            cur = stack.pop()
            try:
                entries = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError:
                continue
            dirs_to_push: list[Path] = []
            for entry in entries:
                if capped or not meter.check_deadline():
                    break
                ep = Path(entry.path)
                if _is_link(ep):
                    skipped.append({'path': str(ep), 'reason': 'symlink_or_reparse_point'})
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    is_file = entry.is_file(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if entry.name not in SKIP_DIRS:
                        dirs_to_push.append(ep)
                elif is_file:
                    if not _visit_file(ep):
                        break
            for d in reversed(dirs_to_push):
                stack.append(d)

    found.sort(key=lambda item: str(item[0]))
    return found, corpus_total_bytes, skipped


class _EpisodeMeter:
    """Tracks strict byte, subquery, depth, and deadline ceilings for one MEM-09 episode."""

    def __init__(
        self,
        *,
        max_subqueries: int = MAX_SUBQUERIES,
        max_depth: int = MAX_DEPTH,
        max_read_bytes: int = MAX_EPISODE_READ_BYTES,
        deadline_seconds: float = MAX_DEADLINE_SECONDS,
    ) -> None:
        if type(max_subqueries) is not int or not (1 <= max_subqueries <= MAX_SUBQUERIES):
            raise ValueError(f'max_subqueries must be int in 1..{MAX_SUBQUERIES}.')
        if type(max_depth) is not int or not (0 <= max_depth <= MAX_DEPTH):
            raise ValueError(f'max_depth must be int in 0..{MAX_DEPTH}.')
        if type(max_read_bytes) is not int or not (1024 <= max_read_bytes <= MAX_EPISODE_READ_BYTES):
            raise ValueError(f'max_read_bytes must be int in 1024..{MAX_EPISODE_READ_BYTES}.')
        if not isinstance(deadline_seconds, (int, float)) or isinstance(deadline_seconds, bool) or not (
            0.1 <= float(deadline_seconds) <= MAX_DEADLINE_SECONDS
        ):
            raise ValueError(f'deadline_seconds must be in 0.1..{MAX_DEADLINE_SECONDS}.')

        self.max_subqueries = max_subqueries
        self.max_depth = max_depth
        self.max_read_bytes = max_read_bytes
        self.deadline_seconds = float(deadline_seconds)
        self.started = time.monotonic()
        self.deadline = self.started + self.deadline_seconds

        self.subqueries_executed = 0
        self.max_depth_reached = 0
        self.bytes_read = 0
        self.files_read: set[str] = set()
        self.budget_stop_reason: str | None = None
        self._cache: dict[str, tuple[bytes, str, bool]] = {}  # path -> (raw_slice, sha256, truncated)

    def check_deadline(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.budget_stop_reason = self.budget_stop_reason or 'deadline_exceeded'
            return False
        return True

    def start_subquery(self, depth: int) -> bool:
        if not self.check_deadline():
            return False
        if depth > self.max_depth:
            raise ValueError(f'Subquery depth {depth} exceeds ceiling {self.max_depth}.')
        if self.subqueries_executed >= self.max_subqueries:
            self.budget_stop_reason = self.budget_stop_reason or 'max_subqueries_reached'
            return False
        self.subqueries_executed += 1
        if depth > self.max_depth_reached:
            self.max_depth_reached = depth
        return True

    def read_bounded(
        self,
        path: Path,
        size_hint: int,
        *,
        allowed_roots: list[Path] | None = None,
        slice_cap: int = MAX_FILE_SLICE_BYTES,
    ) -> tuple[bytes, str, bool] | None:
        key = str(path)
        if key in self._cache:
            return self._cache[key]
        if not self.check_deadline():
            return None
        remaining = self.max_read_bytes - self.bytes_read
        if remaining <= 0:
            self.budget_stop_reason = self.budget_stop_reason or 'byte_cap_reached'
            return None
        to_read = min(remaining, slice_cap)
        try:
            _no_links(path)
            resolved = path.resolve(strict=True)
            if allowed_roots and not any(resolved == r or resolved.is_relative_to(r) for r in allowed_roots):
                return None
            flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(str(resolved), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return None
                raw = os.read(fd, to_read)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            return None
        self.bytes_read += len(raw)
        self.files_read.add(key)
        truncated = size_hint > len(raw)
        if self.bytes_read >= self.max_read_bytes and truncated:
            self.budget_stop_reason = self.budget_stop_reason or 'byte_cap_reached'
        digest = hashlib.sha256(raw).hexdigest()
        entry = (raw, digest, truncated)
        self._cache[key] = entry
        return entry


def _extract_matching_excerpt(text: str, terms: set[str]) -> tuple[str, list[int]]:
    lines = text.splitlines()
    best_idx = 0
    best_score = -1
    matched_lines: list[int] = []
    for idx, line in enumerate(lines, 1):
        low = line.casefold()
        score = sum(1 for t in terms if t in low)
        if score > 0:
            matched_lines.append(idx)
            if score > best_score:
                best_score = score
                best_idx = idx - 1
    window = '\n'.join(lines[max(0, best_idx - 1) : min(len(lines), best_idx + 3)]).strip()
    if len(window) > MAX_EXCERPT_CHARS:
        window = window[: MAX_EXCERPT_CHARS - 12] + ' [...]'
    return window, matched_lines[:8]


def _score_file_path_priority(fp: Path, facets: set[str]) -> tuple[int, int, str]:
    low = str(fp).casefold()
    name_hits = sum(1 for f in facets if f in low)
    # Prioritize structured summary/report/state artifacts ahead of giant raw logs.
    stem = fp.name.casefold()
    kind_rank = 0
    if stem in {'native-agent.json', 'report.json', 'usage.json', 'dossier.md', 'request.json', 'result.json'}:
        kind_rank = 3
    elif fp.suffix.lower() in {'.json', '.md'}:
        kind_rank = 2
    elif fp.suffix.lower() == '.jsonl':
        kind_rank = 1
    return (-name_hits, -kind_rank, str(fp))


def validate_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed validation for an explicit MEM-09 declarative read plan."""
    if not isinstance(plan, dict) or plan.get('schema') != PLAN_SCHEMA:
        raise ValueError(f'Plan must be a dict with schema={PLAN_SCHEMA!r}.')
    allowed_top = {'schema', 'objective', 'max_subqueries', 'max_depth', 'max_read_bytes', 'deadline_seconds', 'subqueries'}
    extra_top = set(plan) - allowed_top
    if extra_top:
        raise ValueError(f'Disallowed plan fields: {sorted(extra_top)}')
    max_sq = int(plan.get('max_subqueries', MAX_SUBQUERIES))
    max_d = int(plan.get('max_depth', MAX_DEPTH))
    max_b = int(plan.get('max_read_bytes', MAX_EPISODE_READ_BYTES))
    deadline = float(plan.get('deadline_seconds', MAX_DEADLINE_SECONDS))
    if not (1 <= max_sq <= MAX_SUBQUERIES):
        raise ValueError(f'max_subqueries must be in 1..{MAX_SUBQUERIES}.')
    if not (0 <= max_d <= MAX_DEPTH):
        raise ValueError(f'max_depth must be in 0..{MAX_DEPTH}.')
    if not (1024 <= max_b <= MAX_EPISODE_READ_BYTES):
        raise ValueError(f'max_read_bytes must be in 1024..{MAX_EPISODE_READ_BYTES}.')
    if not (0.1 <= deadline <= MAX_DEADLINE_SECONDS):
        raise ValueError(f'deadline_seconds must be in 0.1..{MAX_DEADLINE_SECONDS}.')

    subqueries = plan.get('subqueries')
    if not isinstance(subqueries, list) or not (1 <= len(subqueries) <= max_sq):
        raise ValueError(f'subqueries must be a non-empty list of length <= {max_sq}.')

    seen_ids: set[str] = set()
    validated_sq: list[dict[str, Any]] = []
    allowed_sq_keys = {'id', 'op', 'depth', 'query', 'pattern', 'path_glob', 'json_keys', 'from_subquery', 'limit'}
    for idx, sq in enumerate(subqueries):
        if not isinstance(sq, dict):
            raise ValueError(f'subquery[{idx}] must be an object.')
        extra_sq = set(sq) - allowed_sq_keys
        if extra_sq:
            raise ValueError(f'subquery[{idx}] has disallowed fields: {sorted(extra_sq)}')
        sid = str(sq.get('id') or f'sq-{idx + 1}')
        if sid in seen_ids:
            raise ValueError(f'Duplicate subquery id: {sid!r}')
        seen_ids.add(sid)
        op = sq.get('op')
        if op not in ALLOWED_OPS:
            raise ValueError(f'subquery {sid!r} unsupported op {op!r}; allowed={sorted(ALLOWED_OPS)}')
        depth = int(sq.get('depth', 0))
        if not (0 <= depth <= max_d):
            raise ValueError(f'subquery {sid!r} depth {depth} exceeds max_depth {max_d}.')
        from_sq = sq.get('from_subquery')
        if from_sq is not None and from_sq not in seen_ids:
            raise ValueError(f'subquery {sid!r} references unknown/later from_subquery {from_sq!r}.')
        limit = int(sq.get('limit', 12))
        if not (1 <= limit <= 50):
            raise ValueError(f'subquery {sid!r} limit must be in 1..50.')
        pattern = str(sq.get('pattern') or '')
        if len(pattern) > 128:
            raise ValueError(f'subquery {sid!r} pattern exceeds 128 characters.')
        if pattern and (re.search(r'\(\?|\\[1-9]', pattern) or re.search(r'[+*?}]\s*\)\s*[+*?{]', pattern)):
            raise ValueError(f'subquery {sid!r} pattern uses disallowed backreference/lookaround or nested quantifier.')
        validated_sq.append({
            'id': sid,
            'op': op,
            'depth': depth,
            'query': str(sq.get('query') or '')[:512],
            'pattern': pattern,
            'path_glob': str(sq.get('path_glob') or '')[:128],
            'json_keys': [str(k) for k in (sq.get('json_keys') or ())][:12],
            'from_subquery': from_sq,
            'limit': limit,
        })
    return {
        'schema': PLAN_SCHEMA,
        'objective': str(plan.get('objective') or '')[:512],
        'max_subqueries': max_sq,
        'max_depth': max_d,
        'max_read_bytes': max_b,
        'deadline_seconds': deadline,
        'subqueries': validated_sq,
    }


def _run_subquery(
    sq: dict[str, Any],
    files: list[tuple[Path, int]],
    meter: _EpisodeMeter,
    allowed_roots: list[Path],
    prior_entities: dict[str, list[str]],
    omitted: list[dict[str, Any]],
) -> dict[str, Any]:
    op = sq['op']
    limit = sq['limit']
    path_glob = sq['path_glob'].casefold()
    raw_query = sq['query']
    seed_tokens: list[str] = []
    if sq['from_subquery']:
        seed_tokens = prior_entities.get(sq['from_subquery'], [])[:8]

    facets, specifics = extract_facets(raw_query + ' ' + ' '.join(seed_tokens))
    pattern_rx: re.Pattern[str] | None = None
    if sq['pattern']:
        try:
            pattern_rx = re.compile(sq['pattern'], re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid regex in subquery {sq['id']!r}: {exc}") from None

    candidates = [
        (fp, sz) for fp, sz in files
        if not path_glob or path_glob in fp.name.casefold() or path_glob in str(fp).casefold()
    ]
    if op == 'session_summary':
        candidates = [(fp, sz) for fp, sz in candidates if fp.name in {'native-agent.json', 'usage.json', 'report.json'}]
    elif op == 'json_extract':
        candidates = [(fp, sz) for fp, sz in candidates if fp.suffix.lower() in {'.json', '.jsonl'}]
    candidates.sort(key=lambda item: _score_file_path_priority(item[0], facets))

    hits: list[dict[str, Any]] = []
    extracted_entities: Counter[str] = Counter()
    json_rollup: list[dict[str, Any]] = []
    cap_omitted_logged = False

    for fp, sz in candidates:
        if not meter.check_deadline():
            omitted.append({'path': str(fp), 'size_bytes': sz, 'reason': 'deadline_exceeded'})
            break
        read_res = meter.read_bounded(fp, sz, allowed_roots=allowed_roots)
        if read_res is None:
            if not cap_omitted_logged or len(omitted) < 60:
                omitted.append({'path': str(fp), 'size_bytes': sz, 'reason': meter.budget_stop_reason or 'byte_cap_reached'})
                cap_omitted_logged = True
            # Still inspect later candidates that were already cached in this episode at zero extra byte cost.
            continue
        raw, sha256, truncated = read_res
        text = raw.decode('utf-8', errors='replace')
        low = text.casefold()

        if op == 'session_summary':
            if fp.name not in {'native-agent.json', 'usage.json', 'report.json'}:
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                if truncated:
                    omitted.append({'path': str(fp), 'size_bytes': sz, 'reason': 'truncated_json_unparseable'})
                    meter.budget_stop_reason = meter.budget_stop_reason or 'slice_truncated_json'
                continue
            if not isinstance(parsed, dict):
                continue
            summary = {
                'source_path': str(fp),
                'sha256': sha256,
                'truncated': truncated,
                'schema': parsed.get('schema'),
                'session_id': parsed.get('session_id'),
                'status': parsed.get('status') or (parsed.get('invocations')[-1].get('status') if isinstance(parsed.get('invocations'), list) and parsed['invocations'] else None),
                'role': (parsed.get('config') or {}).get('role') if isinstance(parsed.get('config'), dict) else parsed.get('role'),
                'model': ((parsed.get('deployment') or {}).get('model') if isinstance(parsed.get('deployment'), dict) else parsed.get('model')),
            }
            if facets:
                blob = json.dumps(summary, ensure_ascii=False).casefold() + ' ' + low[:2048]
                matched = sorted(f for f in facets if f in blob)
                if not matched:
                    continue
                summary['matched_facets'] = matched
            json_rollup.append(summary)
            if isinstance(summary.get('session_id'), str):
                extracted_entities[summary['session_id']] += 1
            if len(json_rollup) >= limit:
                break
            continue

        if op == 'json_extract':
            if fp.suffix.lower() not in {'.json', '.jsonl'}:
                continue
            keys = sq['json_keys']
            extracted_rows: list[dict[str, Any]] = []
            if fp.suffix.lower() == '.json':
                try:
                    obj = json.loads(text)
                except ValueError:
                    if truncated:
                        omitted.append({'path': str(fp), 'size_bytes': sz, 'reason': 'truncated_json_unparseable'})
                        meter.budget_stop_reason = meter.budget_stop_reason or 'slice_truncated_json'
                    continue
                if isinstance(obj, dict):
                    row = {k: obj[k] for k in keys if k in obj} if keys else {k: obj[k] for k in list(obj)[:8]}
                    if row:
                        extracted_rows.append(row)
            else:
                for line in text.splitlines()[:200]:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        row = {k: obj[k] for k in keys if k in obj} if keys else {k: obj[k] for k in list(obj)[:6]}
                        if row:
                            extracted_rows.append(row)
                            if len(extracted_rows) >= 5:
                                break
            if extracted_rows:
                hits.append({
                    'source_path': str(fp),
                    'sha256': sha256,
                    'truncated': truncated,
                    'subquery_id': sq['id'],
                    'depth': sq['depth'],
                    'extracted': extracted_rows,
                })
                if len(hits) >= limit:
                    break
            continue

        # scan_files / grep_pattern / cross_reference
        matched_facets: list[str] = []
        if pattern_rx is not None:
            found_match = None
            for lidx, line in enumerate(text.splitlines()):
                if lidx % 64 == 0 and not meter.check_deadline():
                    break
                m = pattern_rx.search(line[:2048])
                if m:
                    found_match = m
                    break
            if not found_match:
                continue
            matched_facets.append(found_match.group(0)[:64])
        elif op == 'cross_reference':
            target_terms = {t.casefold() for t in seed_tokens} | {f.casefold() for f in facets}
            if sq['from_subquery'] and not seed_tokens:
                # Prior stage found nothing; still require explicit query facet match so unrelated files never leak.
                if not facets or not any(f in low for f in facets):
                    continue
            has_entity = (not target_terms) or any(tok in low for tok in target_terms)
            counter_hits = [mk for mk in COUNTER_EVIDENCE_MARKERS if mk in low]
            if not (has_entity and counter_hits):
                continue
            matched_facets = sorted(set(counter_hits + [t for t in target_terms if t in low]))
        else:
            if not facets:
                matched_facets = ['*']
            else:
                matched_facets = sorted(f for f in facets if f in low)
                if not matched_facets:
                    continue

        excerpt, matched_lines = _extract_matching_excerpt(
            text, {t.casefold() for t in matched_facets if t != '*'} or {t.casefold() for t in facets},
        )
        _, file_specifics = extract_facets(excerpt)
        for sp in file_specifics:
            extracted_entities[sp] += 1

        spec_hits = sum(1 for s in specifics if s in low)
        hits.append({
            'source_path': str(fp),
            'sha256': sha256,
            'truncated': truncated,
            'subquery_id': sq['id'],
            'depth': sq['depth'],
            'score': len(matched_facets) + spec_hits * 2,
            'matched_facets': matched_facets[:12],
            'matched_lines': matched_lines,
            'excerpt': excerpt,
        })

    hits.sort(key=lambda h: (-int(h.get('score', 0)), h['source_path']))
    hits = hits[:limit]
    return {
        'id': sq['id'],
        'op': op,
        'depth': sq['depth'],
        'hit_count': len(hits) + len(json_rollup),
        'hits': hits,
        'session_summaries': json_rollup,
        'discovered_entities': [k for k, _ in extracted_entities.most_common(12)],
    }


def _bound_report_output(report: dict[str, Any], *, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict[str, Any]:
    """Ensure final pretty-printed JSON report stays strictly within `max_output_bytes` without losing provenance."""
    def _size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, indent=2, ensure_ascii=False).encode('utf-8'))

    if _size(report) <= max_output_bytes:
        return report

    report['output_truncated'] = True
    for sq in report.get('subquery_results') or ():
        for h in sq.get('hits') or ():
            if isinstance(h.get('excerpt'), str) and len(h['excerpt']) > 120:
                h['excerpt'] = h['excerpt'][:108] + ' [...]'
        if len(sq.get('hits') or ()) > 6:
            sq['hits'] = sq['hits'][:6]
        if len(sq.get('session_summaries') or ()) > 8:
            sq['session_summaries'] = sq['session_summaries'][:8]
    if len(report.get('omitted_refs') or ()) > 20:
        report['omitted_refs_total'] = max(int(report.get('omitted_refs_total') or 0), len(report['omitted_refs']))
        report['omitted_refs'] = report['omitted_refs'][:20]
    while _size(report) > max_output_bytes:
        shrunk = False
        for sq in reversed(report.get('subquery_results') or ()):
            if sq.get('hits'):
                sq['hits'].pop()
                shrunk = True
                break
            if sq.get('session_summaries'):
                sq['session_summaries'].pop()
                shrunk = True
                break
        if not shrunk and report.get('omitted_refs'):
            report['omitted_refs'].pop()
            shrunk = True
        if not shrunk:
            break
    return report


def run_programmatic_plan(
    roots: list[str | Path],
    plan: dict[str, Any],
) -> dict[str, Any]:
    """Execute a validated MEM-09 declarative read plan under strict subquery/depth/byte/deadline bounds."""
    vplan = validate_plan(plan)
    resolved_roots = _validate_roots(roots)
    meter = _EpisodeMeter(
        max_subqueries=vplan['max_subqueries'],
        max_depth=vplan['max_depth'],
        max_read_bytes=vplan['max_read_bytes'],
        deadline_seconds=vplan['deadline_seconds'],
    )
    files, corpus_total_bytes, skipped_discovery = _discover_files(resolved_roots, meter)

    prior_entities: dict[str, list[str]] = {}
    sq_results: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = list(skipped_discovery)
    total_hits = 0

    for sq in vplan['subqueries']:
        if not meter.start_subquery(sq['depth']):
            omitted.append({'subquery_id': sq['id'], 'reason': meter.budget_stop_reason or 'budget_exhausted'})
            break
        res = _run_subquery(sq, files, meter, resolved_roots, prior_entities, omitted)
        prior_entities[sq['id']] = res['discovered_entities']
        total_hits += res['hit_count']
        sq_results.append(res)

    wall_s = round(time.monotonic() - meter.started, 4)
    if total_hits == 0 and meter.budget_stop_reason is None:
        status = 'ABSTAIN_INSUFFICIENT_EVIDENCE'
    elif meter.budget_stop_reason is not None:
        status = 'PARTIAL_BUDGET_CAPPED'
    else:
        status = 'COMPLETE'

    report: dict[str, Any] = {
        'schema': REPORT_SCHEMA,
        'status': status,
        'objective': vplan['objective'],
        'authority_granted': False,
        'effects_authorized': False,
        'evidence_only': True,
        'storage_written': False,
        'model_calls': 0,
        'roots': [str(r) for r in resolved_roots],
        'bounds': {
            'max_subqueries': meter.max_subqueries,
            'max_depth': meter.max_depth,
            'max_read_bytes': meter.max_read_bytes,
            'deadline_seconds': meter.deadline_seconds,
            'max_output_bytes': MAX_OUTPUT_BYTES,
        },
        'usage': {
            'subqueries_executed': meter.subqueries_executed,
            'max_depth_reached': meter.max_depth_reached,
            'bytes_read': meter.bytes_read,
            'files_discovered': len(files),
            'files_read': len(meter.files_read),
            'total_hits': total_hits,
            'wall_seconds': wall_s,
            'budget_stop_reason': meter.budget_stop_reason,
        },
        'compression_vs_linear': {
            'corpus_total_bytes': corpus_total_bytes,
            'bytes_read': meter.bytes_read,
            'output_bytes': 0,
            'read_savings_ratio': round(1.0 - (meter.bytes_read / corpus_total_bytes), 4) if corpus_total_bytes > 0 else 0.0,
            'output_savings_ratio': 0.0,
        },
        'subquery_results': sq_results,
        'omitted_refs': omitted[:40],
        'omitted_refs_total': len(omitted),
        'output_truncated': False,
    }
    report = _bound_report_output(report, max_output_bytes=MAX_OUTPUT_BYTES - 64)
    for _ in range(3):
        out_bytes = len(json.dumps(report, indent=2, ensure_ascii=False).encode('utf-8'))
        ratio = round(1.0 - (out_bytes / corpus_total_bytes), 4) if corpus_total_bytes > 0 else 0.0
        if (
            report['compression_vs_linear']['output_bytes'] == out_bytes
            and report['compression_vs_linear']['output_savings_ratio'] == ratio
        ):
            break
        report['compression_vs_linear']['output_bytes'] = out_bytes
        report['compression_vs_linear']['output_savings_ratio'] = ratio
    return report


def aggregate_dense_evidence(
    roots: list[str | Path],
    query: str,
    *,
    max_subqueries: int = MAX_SUBQUERIES,
    max_depth: int = MAX_DEPTH,
    max_read_bytes: int = MAX_EPISODE_READ_BYTES,
    deadline_seconds: float = MAX_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Run the default bounded 3-stage MEM-09 dense aggregation (depth 0 -> 1 -> 2) over `roots`."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError('Non-empty query string is required for dense evidence aggregation.')
    subqueries: list[dict[str, Any]] = [
        {'id': 'root_scan', 'op': 'scan_files', 'depth': 0, 'query': query, 'limit': 12},
    ]
    if max_subqueries >= 2 and max_depth >= 1:
        subqueries.append({
            'id': 'entity_drilldown', 'op': 'scan_files', 'depth': 1,
            'query': query, 'from_subquery': 'root_scan', 'limit': 10,
        })
    if max_subqueries >= 3 and max_depth >= 2:
        subqueries.append({
            'id': 'counter_evidence', 'op': 'cross_reference', 'depth': 2,
            'query': query, 'from_subquery': 'entity_drilldown', 'limit': 8,
        })
    if max_subqueries >= 4 and max_depth >= 1:
        subqueries.append({
            'id': 'session_rollup', 'op': 'session_summary', 'depth': 1,
            'query': query, 'from_subquery': 'root_scan', 'limit': 10,
        })
    plan = {
        'schema': PLAN_SCHEMA,
        'objective': query.strip(),
        'max_subqueries': max_subqueries,
        'max_depth': max_depth,
        'max_read_bytes': max_read_bytes,
        'deadline_seconds': deadline_seconds,
        'subqueries': subqueries,
    }
    return run_programmatic_plan(roots, plan)


def render_report(report: dict[str, Any]) -> str:
    u = report['usage']
    c = report['compression_vs_linear']
    lines = [
        f"MEM-09 Programmatic Dense Read ({report['schema']})",
        f"Status: {report['status']} · Objective: {report['objective']}",
        f"Bounds used: subqueries={u['subqueries_executed']}/{report['bounds']['max_subqueries']}, "
        f"depth={u['max_depth_reached']}/{report['bounds']['max_depth']}, "
        f"read={u['bytes_read']}/{report['bounds']['max_read_bytes']} B, wall={u['wall_seconds']}s",
        f"Compression vs linear: corpus={c['corpus_total_bytes']} B -> read={c['bytes_read']} B "
        f"({c['read_savings_ratio']*100:.1f}% skipped) -> output={c['output_bytes']} B "
        f"({c['output_savings_ratio']*100:.1f}% smaller)",
    ]
    if u.get('budget_stop_reason'):
        lines.append(f"Budget stop reason: {u['budget_stop_reason']}")
    for sq in report['subquery_results']:
        lines.append(f"  - [{sq['id']}] op={sq['op']} depth={sq['depth']} hits={sq['hit_count']}")
        for h in sq.get('hits', [])[:4]:
            lines.append(f"      * {h['source_path']} (sha256={h['sha256'][:12]}, facets={h.get('matched_facets', [])[:5]})")
    if report['omitted_refs_total']:
        lines.append(f"Omitted/skipped refs: {report['omitted_refs_total']} (first {len(report['omitted_refs'])} listed)")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m relay.programmatic_read',
        description='Strictly bounded read-only programmatic dense evidence aggregation (MEM-09).',
    )
    parser.add_argument('--root', dest='roots', type=Path, action='append', required=True, help='Readable evidence/custody root(s)')
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument('--query', help='Natural-language or symbol query for automatic 3-stage dense aggregation')
    src.add_argument('--plan', type=Path, help='Path to explicit tare.tools/programmatic-read-plan/1 JSON file')
    parser.add_argument('--max-subqueries', type=int, default=MAX_SUBQUERIES)
    parser.add_argument('--max-depth', type=int, default=MAX_DEPTH)
    parser.add_argument('--max-read-bytes', type=int, default=MAX_EPISODE_READ_BYTES)
    parser.add_argument('--deadline', type=float, default=MAX_DEADLINE_SECONDS)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.plan:
            raw_plan = json.loads(Path(args.plan).read_text(encoding='utf-8'))
            rep = run_programmatic_plan(args.roots, raw_plan)
        else:
            rep = aggregate_dense_evidence(
                args.roots,
                args.query,
                max_subqueries=args.max_subqueries,
                max_depth=args.max_depth,
                max_read_bytes=args.max_read_bytes,
                deadline_seconds=args.deadline,
            )
    except (OSError, ValueError) as exc:
        print(f'programmatic_read: {exc}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    else:
        print(render_report(rep))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
