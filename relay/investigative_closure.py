"""Canonical OS investigative closure contract (`report + artifact_refs`) without artificial code landing (RCN-00).

Allows an offline investigation (such as repository exploration or read-only structural binary
inspection) to settle cleanly with verified provenance, explicit epistemic separation between
observed facts and hypotheses, and immutable original-input guarantees — without fabricating a
Git patch, commit, or code landing receipt.

Hard invariants & vetoes enforced fail-closed:
- `authority_granted = False`, `effects_authorized = False`, `landing_performed = False`,
  `model_self_attestation_forbidden = True`.
- Every original input file is hashed (SHA-256 + byte size) BEFORE and AFTER investigation;
  any silent mutation or disappearance triggers hard veto `ORIGIN_MUTATED` (`status='FAILED'`).
- Derived outputs/caches are confined strictly outside original input directories (refusing
  symlinks/junctions and path traversal).
- `UNSUPPORTED` and `TIMEOUT` never pass as `COMPLETE` (`HARD_VETO_UNSUPPORTED_AS_COMPLETE`).
- Observations must cite a registered original artifact with in-bounds byte spans or verified
  structural refs (`HARD_VETO_UNGROUNDED_OBSERVATION`); unobserved bytes are never claimed.
- Hypotheses are always tagged `epistemic_status='HYPOTHESIS'` and `verified=False` (never
  promoted to `OBSERVED_FACT` or `EXECUTED_COVERAGE` by model self-assessment).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any


CLOSURE_SCHEMA = 'tare.tools/investigative-closure/1'
STATUSES = ('COMPLETE', 'PARTIAL', 'UNSUPPORTED', 'FAILED', 'INCONCLUSIVE')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
MAX_ORIGIN_HASH_BYTES = 128 * 1024 * 1024  # 128 MiB bound for offline artifact hashing


def _no_links(path: Path) -> None:
    """Reject symlinks and Windows NTFS junctions/reparse points along every ancestor."""
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _hash_regular_file(path: Path, *, max_bytes: int = MAX_ORIGIN_HASH_BYTES) -> tuple[str, int]:
    target = Path(path).absolute()
    _no_links(target)
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Original input must be a regular file: {target}')
    if info.st_size > max_bytes:
        raise ValueError(f'Original input exceeds {max_bytes} byte bound: {target}')
    digest = hashlib.sha256()
    total = 0
    with target.open('rb') as stream:
        while chunk := stream.read(65536):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f'Original input grew beyond {max_bytes} byte bound while hashing: {target}')
            digest.update(chunk)
    return digest.hexdigest(), total


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _atomic_write_text(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    _no_links(path.parent)
    if path.exists() or path.is_symlink():
        _no_links(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(text)
        if path.exists() or path.is_symlink():
            _no_links(path)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot_originals(paths: list[str | Path]) -> list[dict[str, Any]]:
    """Capture immutable pre-execution SHA-256 and byte-size identity for every original input artifact."""
    if not paths:
        raise ValueError('At least one original input artifact is required.')
    records: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for idx, raw in enumerate(paths, start=1):
        resolved = Path(raw).absolute()
        _no_links(resolved)
        resolved = resolved.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        sha, size_bytes = _hash_regular_file(resolved)
        records.append({
            'artifact_id': f'orig-{idx:02d}',
            'name': resolved.name,
            'path': str(resolved),
            'sha256': sha,
            'size_bytes': size_bytes,
            'immutable_original': True,
        })
    return records


def verify_originals_unchanged(originals: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    """Re-hash every registered original after investigation; any drift is a hard veto (`ORIGIN_MUTATED`)."""
    violations: list[dict[str, Any]] = []
    for orig in originals:
        p = Path(orig['path'])
        try:
            sha, size_bytes = _hash_regular_file(p)
        except (OSError, ValueError) as exc:
            violations.append({
                'code': 'ORIGIN_MUTATED',
                'artifact_id': orig.get('artifact_id'),
                'path': str(p),
                'reason': f'Original missing or unreadable after run: {exc}',
            })
            continue
        if sha != orig['sha256'] or size_bytes != orig['size_bytes']:
            violations.append({
                'code': 'ORIGIN_MUTATED',
                'artifact_id': orig.get('artifact_id'),
                'path': str(p),
                'expected_sha256': orig['sha256'],
                'actual_sha256': sha,
                'expected_size_bytes': orig['size_bytes'],
                'actual_size_bytes': size_bytes,
            })
    return len(violations) == 0, violations


def validate_custody_dir(custody_dir: str | Path, originals: list[dict[str, Any]]) -> Path:
    """Ensure external custody directory is confined strictly outside every original input directory."""
    custody = Path(os.path.abspath(str(custody_dir)))
    _no_links(custody)
    # Check containment BEFORE creating any directory so a rejected custody path never mutates the origin tree.
    # Resolve any existing ancestor to normalize Windows drive-letter casing / short paths without requiring custody to exist yet.
    existing = custody
    tail_parts: list[str] = []
    while not existing.exists() and existing.parent != existing:
        tail_parts.append(existing.name)
        existing = existing.parent
    normalized_custody = existing.resolve()
    for part in reversed(tail_parts):
        normalized_custody = normalized_custody / part

    for orig in originals:
        orig_path = Path(orig['path']).resolve()
        orig_parent = orig_path.parent
        if normalized_custody == orig_parent or normalized_custody.is_relative_to(orig_parent):
            raise ValueError(
                f'Custody directory {normalized_custody} must be strictly outside original input directory {orig_parent}.'
            )
        if orig_path.is_relative_to(normalized_custody):
            raise ValueError(
                f'Custody directory {normalized_custody} must not enclose original input file {orig_path}.'
            )
    custody.mkdir(parents=True, exist_ok=True)
    _no_links(custody)
    return custody.resolve()


def validate_closure_report(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Enforce RCN-00 hard vetoes and epistemic contracts on an investigative closure report.
    Returns list of hard-veto / contract violations (empty list means valid)."""
    violations: list[dict[str, Any]] = []
    if not isinstance(report, dict):
        return [{'code': 'INVALID_REPORT', 'message': 'Closure report must be a JSON object.'}]
    if report.get('schema') != CLOSURE_SCHEMA:
        violations.append({'code': 'INVALID_SCHEMA', 'message': f"Expected schema {CLOSURE_SCHEMA}."})
    for flag, expected in (
        ('authority_granted', False),
        ('effects_authorized', False),
        ('landing_performed', False),
        ('model_self_attestation_forbidden', True),
    ):
        if report.get(flag) is not expected:
            violations.append({'code': 'INVARIANT_VIOLATION', 'message': f'{flag} must be {expected!r}.'})

    status = report.get('status')
    if status not in STATUSES:
        violations.append({'code': 'INVALID_STATUS', 'message': f'Status {status!r} not in {STATUSES}.'})

    # Hard veto: UNSUPPORTED or TIMEOUT may never report COMPLETE.
    if status == 'COMPLETE' and (report.get('timeout') is True or report.get('unsupported_reason')):
        violations.append({
            'code': 'HARD_VETO_UNSUPPORTED_AS_COMPLETE',
            'message': 'A timed-out or unsupported investigation must never close as COMPLETE.',
        })

    # Hard veto: unresolved unknowns on requested scope preclude COMPLETE.
    unknowns = report.get('unknowns')
    if status == 'COMPLETE' and isinstance(unknowns, list) and len(unknowns) > 0:
        violations.append({
            'code': 'HARD_VETO_UNKNOWNS_WITH_COMPLETE',
            'message': 'An investigation with open unknowns must close as PARTIAL or INCONCLUSIVE, not COMPLETE.',
        })

    # Originals registry and immutability proof.
    originals = report.get('originals') if isinstance(report.get('originals'), list) else []
    orig_by_id: dict[str, dict[str, Any]] = {}
    for orig in originals:
        if (not isinstance(orig, dict) or not isinstance(orig.get('artifact_id'), str)
                or not _SHA256_RE.fullmatch(str(orig.get('sha256') or ''))
                or type(orig.get('size_bytes')) is not int or orig['size_bytes'] < 0):
            violations.append({'code': 'INVALID_ORIGINAL_RECORD', 'message': f'Malformed original record: {orig!r}.'})
            continue
        orig_by_id[orig['artifact_id']] = orig
    if report.get('originals_verified_unchanged') is not True and status != 'FAILED':
        violations.append({
            'code': 'ORIGIN_MUTATED',
            'message': 'Non-FAILED closure requires originals_verified_unchanged=True.',
        })

    # Collect registered derived artifacts so query_artifact evidence_refs must point to a real registered artifact.
    registered_artifact_paths: set[str] = set()
    for aref in report.get('artifact_refs') or ():
        if isinstance(aref, dict) and isinstance(aref.get('path'), str) and _SHA256_RE.fullmatch(str(aref.get('sha256') or '')):
            norm = aref['path'].replace('\\', '/')
            registered_artifact_paths.add(norm)

    # Observations: every observation must ground in a registered original and carry either an in-bounds
    # byte span (`file_offset` + `byte_len`) or a registered `query_artifact` with verified SHA-256.
    for idx, obs in enumerate(report.get('observations') or ()):
        if not isinstance(obs, dict):
            violations.append({'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                               'message': f'Observation #{idx} is not a dict.'})
            continue
        aid = obs.get('artifact_id')
        orig = orig_by_id.get(str(aid or ''))
        if orig is None:
            violations.append({'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                               'message': f'Observation #{idx} cites unregistered artifact_id={aid!r}.'})
            continue
        if obs.get('sha256') != orig['sha256']:
            violations.append({'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                               'message': f'Observation #{idx} sha256 disagrees with registered original {aid}.'})
        if obs.get('observed_bytes_only') is not True:
            violations.append({'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                               'message': f'Observation #{idx} must declare observed_bytes_only=True.'})
        ref = obs.get('evidence_ref')
        if not obs.get('tool_name') or not isinstance(ref, dict) or not ref:
            violations.append({'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                               'message': f'Observation #{idx} missing tool_name or structured evidence_ref provenance.'})
            continue
        has_span = ('file_offset' in ref or 'byte_len' in ref)
        has_query_ref = ('query_artifact' in ref)
        if not has_span and not has_query_ref:
            violations.append({'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                               'message': f'Observation #{idx} evidence_ref must provide file_offset+byte_len or query_artifact.'})
        if has_span:
            if 'file_offset' not in ref or 'byte_len' not in ref:
                violations.append({
                    'code': 'HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED',
                    'message': f'Observation #{idx} evidence_ref must specify both file_offset and byte_len.',
                })
            else:
                off, blen = ref['file_offset'], ref['byte_len']
                if (type(off) is not int or type(blen) is not int or off < 0 or blen < 0
                        or off + blen > orig['size_bytes']):
                    violations.append({
                        'code': 'HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED',
                        'message': f'Observation #{idx} span [{off}, {off}+{blen}] exceeds original size {orig["size_bytes"]}.',
                    })
        if has_query_ref:
            qa = ref.get('query_artifact')
            qa_norm = str(qa).replace('\\', '/').lstrip('./') if isinstance(qa, str) else ''
            matched = bool(qa_norm) and any(
                ap == qa_norm or ap.endswith('/' + qa_norm) for ap in registered_artifact_paths
            )
            if not matched:
                violations.append({
                    'code': 'HARD_VETO_UNGROUNDED_OBSERVATION',
                    'message': f'Observation #{idx} query_artifact={qa!r} is not a registered derived artifact.',
                })

    # Hypotheses: never verified, never promoted to OBSERVED_FACT or EXECUTED_COVERAGE.
    for idx, hyp in enumerate(report.get('hypotheses') or ()):
        if not isinstance(hyp, dict):
            violations.append({'code': 'INVALID_HYPOTHESIS', 'message': f'Hypothesis #{idx} must be a dict.'})
            continue
        if hyp.get('epistemic_status') != 'HYPOTHESIS' or hyp.get('verified') is not False:
            violations.append({
                'code': 'HARD_VETO_HYPOTHESIS_AS_FACT',
                'message': f'Hypothesis #{idx} must keep epistemic_status="HYPOTHESIS" and verified=False.',
            })

    return violations


def render_dossier(report: dict[str, Any]) -> str:
    """Render a concise human-readable investigative dossier (`finding -> origin -> limit -> next action`, RCN-18)."""
    lines = [
        f"# Investigative Dossier ({report.get('profile') or 'offline-recon'})",
        '',
        f"- **Schema:** `{report.get('schema')}`",
        f"- **Status:** `{report.get('status')}` (landing_performed=`{report.get('landing_performed')}`, "
        f"authority_granted=`{report.get('authority_granted')}`)",
        f"- **Objective:** {report.get('objective') or ''}",
        f"- **Originals verified unchanged:** `{report.get('originals_verified_unchanged')}`",
    ]
    if report.get('unsupported_reason'):
        lines.append(f"- **Unsupported reason:** {report['unsupported_reason']}")
    lines.append('')
    lines.append('## Originals (Immutable Inputs)')
    for orig in report.get('originals') or ():
        lines.append(f"- `{orig['artifact_id']}`: `{orig['name']}` ({orig['size_bytes']} B, sha256 `{orig['sha256'][:16]}...`)")

    lines.append('')
    lines.append('## Verified Observations (Finding -> Origin)')
    obs_list = report.get('observations') or ()
    if not obs_list:
        lines.append('- None.')
    else:
        for obs in obs_list:
            ref_str = json.dumps(obs.get('evidence_ref'), ensure_ascii=False, sort_keys=True)
            lines.append(
                f"- **[{obs.get('kind', 'observation')}]** {obs.get('summary')} "
                f"→ origin `{obs.get('artifact_id')}` (`{str(obs.get('sha256') or '')[:12]}`, "
                f"tool `{obs.get('tool_name')} {obs.get('tool_version', '')}`, ref `{ref_str}`)"
            )

    hyps = report.get('hypotheses') or ()
    if hyps:
        lines.append('')
        lines.append('## Hypotheses (Unverified — Never Promoted to Fact)')
        for h in hyps:
            lines.append(f"- **[HYPOTHESIS]** {h.get('claim')} (basis: {h.get('basis') or 'unspecified'})")

    lines.append('')
    lines.append('## Unknowns & Limitations')
    unks = report.get('unknowns') or ()
    lims = report.get('limitations') or ()
    if not unks and not lims:
        lines.append('- None recorded within requested query scope.')
    else:
        for u in unks:
            lines.append(f"- **Unknown:** {u}")
        for lim in lims:
            lines.append(f"- **Limit:** {lim}")

    lines.append('')
    lines.append('## Next Actions')
    nexts = report.get('next_actions') or ()
    if not nexts:
        lines.append('- None.')
    else:
        for nxt in nexts:
            lines.append(f'- {nxt}')

    if report.get('artifact_refs'):
        lines.append('')
        lines.append('## Derived Artifacts')
        for ref in report['artifact_refs']:
            lines.append(f"- `{ref.get('id')}`: `{ref.get('path')}` (sha256 `{str(ref.get('sha256') or '')[:16]}...`)")
    return '\n'.join(lines) + '\n'


def seal_investigation(
    *,
    custody_dir: str | Path,
    profile: str,
    objective: str,
    originals: list[dict[str, Any]],
    status: str,
    observations: list[dict[str, Any]],
    hypotheses: list[dict[str, Any]] = (),
    unknowns: list[str] = (),
    limitations: list[str] = (),
    next_actions: list[str] = (),
    transitive_effects: list[dict[str, Any]] = (),
    derived_artifacts: list[dict[str, Any]] = (),
    cost_and_usage: dict[str, Any] | None = None,
    unsupported_reason: str | None = None,
    timeout: bool = False,
) -> dict[str, Any]:
    """Verify original immutability, enforce all RCN-00 hard vetoes, and write sealed `report.json` + `dossier.md`."""
    custody = validate_custody_dir(custody_dir, originals)
    unchanged, orig_violations = verify_originals_unchanged(originals)

    final_status = status
    hard_vetoes = list(orig_violations)
    if not unchanged:
        final_status = 'FAILED'
    elif timeout and final_status == 'COMPLETE':
        final_status = 'PARTIAL'
    elif unsupported_reason and final_status == 'COMPLETE':
        final_status = 'UNSUPPORTED'
    elif unknowns and final_status == 'COMPLETE':
        final_status = 'PARTIAL'

    report: dict[str, Any] = {
        'schema': CLOSURE_SCHEMA,
        'closed_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'profile': profile,
        'objective': objective,
        'status': final_status,
        'authority_granted': False,
        'effects_authorized': False,
        'landing_performed': False,
        'model_self_attestation_forbidden': True,
        'originals_verified_unchanged': unchanged,
        'originals': originals,
        'observations': list(observations),
        'hypotheses': list(hypotheses),
        'unknowns': list(unknowns),
        'limitations': list(limitations),
        'next_actions': list(next_actions),
        'unsupported_reason': unsupported_reason,
        'timeout': bool(timeout),
        'transitive_effects': list(transitive_effects),
        'cost_and_usage': cost_and_usage or {
            'model_calls': 0,
            'known_cost_by_currency': {},
            'wall_seconds': None,
        },
        'artifact_refs': list(derived_artifacts),
        'hard_vetoes': hard_vetoes,
    }

    contract_violations = validate_closure_report(report)
    if contract_violations:
        raise ValueError('Investigative closure refused by RCN-00 hard veto: ' + _canonical_json(contract_violations))

    dossier_path = custody / 'dossier.md'
    dossier_sha = _atomic_write_text(dossier_path, render_dossier(report))
    report['artifact_refs'].append({
        'id': 'dossier',
        'kind': 'markdown_dossier',
        'path': str(dossier_path),
        'sha256': dossier_sha,
    })
    report['closure_sha256'] = hashlib.sha256(_canonical_json(report).encode('utf-8')).hexdigest()

    report_path = custody / 'report.json'
    _atomic_write_text(report_path, json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    report['report_path'] = str(report_path)
    return report
