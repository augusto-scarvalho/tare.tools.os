"""RCN-18 usable artifact export, profile-snapshot canary ledger, and profile promotion evaluator.

Tracks real operator recon runs against explicit `profile_snapshot` provenance (profile name,
backend, and inert skill `SKILL.md` SHA-256) strictly outside project trees, and computes
deterministic profile promotion decisions (`KEEP_OPT_IN | PROMOTE_PROFILE_DEFAULT | RESTRICT | RETIRE`):
- Any `hard_veto > 0` or `FAILED` closure blocks promotion (`RESTRICT` on 1, `RETIRE` on >= 2).
- Evaluates one exact `(profile, backend, skill_sha256)` snapshot at a time (never pools mixed
  profiles, backends, or skill hashes to inflate job counts).
- Deduplicates entries by `closure_sha256` and counts only useful outcomes (`COMPLETE`, `PARTIAL`)
  toward the `min_jobs` (default 20) promotion volume bar (`UNSUPPORTED`/`INCONCLUSIVE` never
  satisfy promotion volume).
- Requires recorded baseline correction comparisons (`avg_baseline_corrections is not None`)
  before granting `PROMOTE_PROFILE_DEFAULT`, and triggers `RESTRICT` if operator corrections
  exceed baseline.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import tempfile
from typing import Any

from . import investigative_closure as ic
from .native_installation import storage_root

CANARY_ENTRY_SCHEMA = 'tare.tools/recon-canary-entry/1'
CANARY_DECISION_SCHEMA = 'tare.tools/recon-canary-decision/1'
EXPORT_MANIFEST_SCHEMA = 'tare.tools/recon-export-manifest/1'
DEFAULT_MIN_CANARY_JOBS = 20


def default_canary_ledger_path() -> Path:
    return storage_root() / 'recon-canary' / 'ledger.jsonl'


def recon_skill_snapshot() -> dict[str, Any]:
    """Return inert snapshot provenance for the bundled `offline-binary-recon` `SKILL.md` (checkout or wheel)."""
    candidates = [
        Path(__file__).resolve().parents[1] / 'skills' / 'offline-binary-recon' / 'SKILL.md',
        Path(__file__).resolve().parent / 'recon_assets' / 'SKILL.md',
    ]
    for skill_md in candidates:
        if skill_md.is_file():
            raw = skill_md.read_bytes()
            return {
                'name': 'offline-binary-recon',
                'present': True,
                'path': str(skill_md),
                'size_bytes': len(raw),
                'sha256': hashlib.sha256(raw).hexdigest(),
                'inert_only': True,
            }
    return {'name': 'offline-binary-recon', 'present': False, 'sha256': None, 'inert_only': True}


def _atomic_copy_regular_file(src_file: Path, dst_file: Path) -> tuple[str, int]:
    """Copy a regular file atomically without ever following an existing symlink/reparse point at dst_file."""
    ic._no_links(src_file)
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    ic._no_links(dst_file.parent)
    if dst_file.exists() or dst_file.is_symlink():
        ic._no_links(dst_file)
    payload = src_file.read_bytes()
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{dst_file.name}.', suffix='.tmp', dir=str(dst_file.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
        if dst_file.exists() or dst_file.is_symlink():
            ic._no_links(dst_file)
        os.replace(tmp_path, dst_file)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return hashlib.sha256(payload).hexdigest(), len(payload)


def _verify_sealed_report_integrity(report: dict[str, Any], *, custody_dir: Path | None = None) -> None:
    """Verify closure contract, canonical `closure_sha256`, and (when custody_dir is given) sealed artifact hashes."""
    violations = ic.validate_closure_report(report)
    if violations:
        raise ValueError(f'Invalid investigative closure report: {violations}')
    declared_sha = report.get('closure_sha256')
    if not isinstance(declared_sha, str) or not ic._SHA256_RE.fullmatch(declared_sha):
        raise ValueError('Closure report missing valid closure_sha256 digest.')
    claim = {k: v for k, v in report.items() if k not in ('closure_sha256', 'report_path')}
    computed = hashlib.sha256(ic._canonical_json(claim).encode('utf-8')).hexdigest()
    if computed != declared_sha:
        raise ValueError('Closure report closure_sha256 mismatch (sealed report was modified).')
    if custody_dir is not None:
        # Verify every derived artifact inside custody_dir still matches its sealed SHA-256.
        for aref in report.get('artifact_refs') or ():
            if not isinstance(aref, dict) or not isinstance(aref.get('path'), str):
                continue
            ap = Path(aref['path'])
            if not ap.is_absolute():
                ap = custody_dir / ap
            ap_resolved = ap.resolve()
            if not ap_resolved.is_relative_to(custody_dir):
                continue
            if not ap_resolved.is_file():
                raise ValueError(f'Sealed derived artifact missing from custody: {ap_resolved}')
            actual_sha, _ = ic._hash_regular_file(ap_resolved)
            if actual_sha != aref.get('sha256'):
                raise ValueError(
                    f'Sealed derived artifact modified after closure: {ap_resolved.name} '
                    f'(expected {aref.get("sha256")}, got {actual_sha}).'
                )


def export_recon_bundle(custody_dir: str | Path, out_dir: str | Path) -> dict[str, Any]:
    """Export a verified read-only recon artifact bundle (`dossier.md`, `report.json`, `queries/*.json`) with SHA-256 manifest."""
    src = Path(custody_dir).resolve()
    ic._no_links(src)
    report_path = src / 'report.json'
    if not report_path.is_file():
        raise ValueError(f'Missing sealed report.json in custody directory: {src}')
    ic._no_links(report_path)
    report = json.loads(report_path.read_text(encoding='utf-8'))
    _verify_sealed_report_integrity(report, custody_dir=src)

    # Confine export directory strictly outside original input directories and disjoint from src.
    dst = ic.validate_custody_dir(out_dir, report['originals'])
    if dst == src or dst.is_relative_to(src) or src.is_relative_to(dst):
        raise ValueError(f'Export directory {dst} must be disjoint from custody directory {src}.')

    expected_sha_by_rel: dict[str, str] = {}
    for aref in report.get('artifact_refs') or ():
        if isinstance(aref, dict) and isinstance(aref.get('path'), str) and isinstance(aref.get('sha256'), str):
            ap = Path(aref['path']).resolve()
            if ap.is_relative_to(src):
                expected_sha_by_rel[ap.relative_to(src).as_posix()] = aref['sha256']

    candidates: list[tuple[Path, str]] = [(report_path, 'report.json')]
    dossier_path = src / 'dossier.md'
    if dossier_path.is_file():
        candidates.append((dossier_path, 'dossier.md'))
    qdir = src / 'queries'
    if qdir.is_dir():
        ic._no_links(qdir)
        for qf in sorted(qdir.glob('*.json')):
            ic._no_links(qf)
            if qf.is_file():
                rel = f'queries/{qf.name}'
                if rel not in expected_sha_by_rel:
                    raise ValueError(f'Unregistered query file in custody directory: {rel}')
                candidates.append((qf, rel))

    exported_files: list[dict[str, Any]] = []
    for src_file, rel in candidates:
        target = dst / rel
        sha, size_b = _atomic_copy_regular_file(src_file, target)
        if rel in expected_sha_by_rel and sha != expected_sha_by_rel[rel]:
            raise ValueError(f'Exported artifact hash drift detected for {rel}.')
        exported_files.append({'relative_path': rel, 'size_bytes': size_b, 'sha256': sha})

    manifest = {
        'schema': EXPORT_MANIFEST_SCHEMA,
        'exported_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'authority_granted': False,
        'effects_authorized': False,
        'landing_performed': False,
        'profile': report.get('profile'),
        'closure_status': report.get('status'),
        'closure_sha256': report.get('closure_sha256'),
        'originals_verified_unchanged': report.get('originals_verified_unchanged'),
        'skill_snapshot': recon_skill_snapshot(),
        'files': exported_files,
    }
    manifest_path = dst / 'export-manifest.json'
    manifest_sha = ic._atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + '\n')
    manifest['manifest_path'] = str(manifest_path)
    manifest['manifest_sha256'] = manifest_sha
    return manifest


def record_canary_job(
    report: dict[str, Any] | str | Path,
    *,
    ledger_path: str | Path | None = None,
    backend: str = 'structural-python',
    human_time_seconds: float | None = None,
    baseline_human_seconds: float | None = None,
    human_corrections: int = 0,
    baseline_corrections: int | None = None,
    repeated_without_extra_assist: bool = True,
    notes: str | None = None,
) -> dict[str, Any]:
    """Append one verified recon job entry into the external RCN-18 canary ledger."""
    custody_parent: Path | None = None
    if isinstance(report, (str, Path)):
        rp = Path(report).resolve()
        ic._no_links(rp)
        rep = json.loads(rp.read_text(encoding='utf-8'))
        custody_parent = rp.parent
    elif isinstance(report, dict):
        rep = report
        if isinstance(rep.get('report_path'), str) and rep['report_path']:
            rp_cand = Path(rep['report_path']).resolve()
            if rp_cand.parent.is_dir():
                custody_parent = rp_cand.parent
    else:
        raise ValueError('report must be a closure report dict or path to report.json.')

    _verify_sealed_report_integrity(rep, custody_dir=custody_parent)
    if type(human_corrections) is not int or human_corrections < 0:
        raise ValueError('human_corrections must be a non-negative integer.')
    if baseline_corrections is not None and (type(baseline_corrections) is not int or baseline_corrections < 0):
        raise ValueError('baseline_corrections must be a non-negative integer or None.')

    ledger = Path(ledger_path) if ledger_path is not None else default_canary_ledger_path()
    ledger_abs = Path(ledger).absolute()
    ic._no_links(ledger_abs.parent)
    if ledger_abs.exists() or ledger_abs.is_symlink():
        ic._no_links(ledger_abs)
    ic.validate_custody_dir(ledger_abs.parent, rep['originals'])

    skill = recon_skill_snapshot()
    orig0 = rep['originals'][0]
    usage = rep.get('cost_and_usage') or {}
    entry = {
        'schema': CANARY_ENTRY_SCHEMA,
        'recorded_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'authority_granted': False,
        'effects_authorized': False,
        'profile_snapshot': {
            'profile': rep.get('profile') or 'offline-binary-recon-structural-v1',
            'backend': backend,
            'skill_name': skill['name'],
            'skill_sha256': skill['sha256'],
        },
        'closure_sha256': rep['closure_sha256'],
        'target_name': orig0['name'],
        'target_sha256': orig0['sha256'],
        'target_size_bytes': orig0['size_bytes'],
        'status': rep['status'],
        'originals_verified_unchanged': rep['originals_verified_unchanged'],
        'hard_vetoes_count': len(rep.get('hard_vetoes') or ()),
        'wall_seconds': usage.get('wall_seconds'),
        'model_calls': int(usage.get('model_calls') or 0),
        'known_cost_by_currency': usage.get('known_cost_by_currency') or {},
        'human_time_seconds': float(human_time_seconds) if human_time_seconds is not None else None,
        'baseline_human_seconds': float(baseline_human_seconds) if baseline_human_seconds is not None else None,
        'human_corrections': human_corrections,
        'baseline_corrections': baseline_corrections,
        'repeated_without_extra_assist': bool(repeated_without_extra_assist),
        'notes': (notes or '')[:240] or None,
    }
    ledger_abs.parent.mkdir(parents=True, exist_ok=True)
    with ledger_abs.open('a', encoding='utf-8', newline='\n') as stream:
        stream.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
    entry['ledger_path'] = str(ledger_abs)
    return entry


def load_canary_entries(ledger_path: str | Path | None = None) -> list[dict[str, Any]]:
    ledger = Path(ledger_path) if ledger_path is not None else default_canary_ledger_path()
    if not ledger.is_file():
        return []
    ic._no_links(ledger)
    entries: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        if isinstance(item, dict) and item.get('schema') == CANARY_ENTRY_SCHEMA:
            entries.append(item)
    return entries


def evaluate_canary_promotion(
    ledger_path: str | Path | None = None,
    *,
    profile: str | None = None,
    backend: str | None = None,
    skill_sha256: str | None = None,
    rcn02_qualified: bool = False,
    min_jobs: int = DEFAULT_MIN_CANARY_JOBS,
) -> dict[str, Any]:
    """Compute deterministic RCN-18 profile promotion decision isolated per exact `(profile, backend, skill_sha256)` snapshot."""
    all_entries = load_canary_entries(ledger_path)
    filtered: list[dict[str, Any]] = []
    for e in all_entries:
        snap = e.get('profile_snapshot') or {}
        if profile and snap.get('profile') != profile:
            continue
        if backend and snap.get('backend') != backend:
            continue
        if skill_sha256 and snap.get('skill_sha256') != skill_sha256:
            continue
        filtered.append(e)

    # Never pool distinct (profile, backend, skill_sha256) snapshots together when promoting.
    distinct_snapshots = sorted({
        (
            str((e.get('profile_snapshot') or {}).get('profile') or ''),
            str((e.get('profile_snapshot') or {}).get('backend') or ''),
            str((e.get('profile_snapshot') or {}).get('skill_sha256') or ''),
        )
        for e in filtered
    })
    mixed_snapshots = len(distinct_snapshots) > 1

    # Deduplicate by closure_sha256 so re-recording the same report never inflates job counts.
    unique_entries: list[dict[str, Any]] = []
    seen_closures: set[str] = set()
    duplicates_ignored = 0
    for e in filtered:
        csha = str(e.get('closure_sha256') or '')
        if csha and csha in seen_closures:
            duplicates_ignored += 1
            continue
        if csha:
            seen_closures.add(csha)
        unique_entries.append(e)

    total_jobs = len(unique_entries)
    useful_entries = [e for e in unique_entries if e.get('status') in ('COMPLETE', 'PARTIAL')]
    useful_jobs = len(useful_entries)
    failed_jobs = sum(1 for e in unique_entries if e.get('status') == 'FAILED')
    total_vetoes = sum(int(e.get('hard_vetoes_count') or 0) for e in unique_entries)

    unassisted_useful = sum(1 for e in useful_entries if e.get('repeated_without_extra_assist') is True)
    unassisted_rate = round(unassisted_useful / useful_jobs, 4) if useful_jobs else 0.0

    status_counts: dict[str, int] = {}
    for e in unique_entries:
        st = str(e.get('status') or 'UNKNOWN')
        status_counts[st] = status_counts.get(st, 0) + 1

    avg_corrections = (
        round(sum(int(e.get('human_corrections') or 0) for e in useful_entries) / useful_jobs, 4)
        if useful_jobs else 0.0
    )
    base_corr_pairs = [
        (int(e.get('human_corrections') or 0), int(e['baseline_corrections']))
        for e in useful_entries if e.get('baseline_corrections') is not None
    ]
    avg_base_corrections = (
        round(sum(b for _, b in base_corr_pairs) / len(base_corr_pairs), 4)
        if base_corr_pairs else None
    )
    avg_pair_corrections = (
        round(sum(c for c, _ in base_corr_pairs) / len(base_corr_pairs), 4)
        if base_corr_pairs else None
    )

    time_savings_pct: list[float] = []
    for e in useful_entries:
        ht = e.get('human_time_seconds')
        bt = e.get('baseline_human_seconds')
        if isinstance(ht, (int, float)) and isinstance(bt, (int, float)) and bt > 0:
            time_savings_pct.append(((bt - ht) / bt) * 100.0)
    median_time_saving_pct = round(median(time_savings_pct), 2) if time_savings_pct else None

    reasons: list[str] = []
    if total_vetoes >= 2 or failed_jobs >= 2:
        decision = 'RETIRE'
        reasons.append(f'Repeated material hard vetoes or FAILED closures recorded (vetoes={total_vetoes}, failed={failed_jobs}).')
    elif total_vetoes == 1 or failed_jobs == 1:
        decision = 'RESTRICT'
        reasons.append(f'Material hard veto or FAILED closure recorded (vetoes={total_vetoes}, failed={failed_jobs}); promotion blocked.')
    elif mixed_snapshots:
        decision = 'KEEP_OPT_IN'
        reasons.append(
            f'Ledger contains {len(distinct_snapshots)} distinct (profile, backend, skill_sha256) snapshots; '
            'pass --profile/--backend/--skill-sha256 to evaluate one snapshot without pooling.'
        )
    elif avg_base_corrections is not None and avg_pair_corrections is not None and avg_pair_corrections > avg_base_corrections:
        decision = 'RESTRICT'
        reasons.append(
            f'Operator corrections ({avg_pair_corrections}) exceed baseline ({avg_base_corrections}); restrict profile.'
        )
    elif useful_jobs < min_jobs:
        decision = 'KEEP_OPT_IN'
        reasons.append(
            f'Unique useful canary volume ({useful_jobs}/{min_jobs} COMPLETE/PARTIAL jobs; total_unique={total_jobs}, '
            f'duplicates_ignored={duplicates_ignored}) below promotion threshold; keep opt-in.'
        )
    elif not rcn02_qualified:
        decision = 'KEEP_OPT_IN'
        reasons.append('RCN-02 qualification not supplied/confirmed for this evaluation; keep opt-in.')
    elif avg_base_corrections is None:
        decision = 'KEEP_OPT_IN'
        reasons.append('No baseline correction observations recorded; cannot verify non-worse correction rate.')
    else:
        benefit_ok = (
            (median_time_saving_pct is not None and median_time_saving_pct >= 20.0)
            or (median_time_saving_pct is None and unassisted_rate >= 0.80)
        )
        if benefit_ok:
            decision = 'PROMOTE_PROFILE_DEFAULT'
            reasons.append(
                f'Qualified on {useful_jobs} unique useful jobs for one isolated snapshot with 0 hard vetoes, '
                f'non-worse corrections ({avg_pair_corrections} <= {avg_base_corrections}), '
                f'and verified utility (unassisted_rate={unassisted_rate}, median_time_saving_pct={median_time_saving_pct}).'
            )
        else:
            decision = 'KEEP_OPT_IN'
            reasons.append(
                f'Benefit threshold not yet met (median_time_saving_pct={median_time_saving_pct}, '
                f'unassisted_rate={unassisted_rate}); keep opt-in.'
            )

    return {
        'schema': CANARY_DECISION_SCHEMA,
        'authority_granted': False,
        'effects_authorized': False,
        'profile_filter': profile,
        'backend_filter': backend,
        'skill_sha256_filter': skill_sha256,
        'distinct_snapshots_count': len(distinct_snapshots),
        'decision': decision,
        'rcn02_qualified': bool(rcn02_qualified),
        'min_jobs_required': min_jobs,
        'total_jobs': total_jobs,
        'useful_jobs': useful_jobs,
        'duplicates_ignored': duplicates_ignored,
        'hard_vetoes_total': total_vetoes,
        'status_counts': status_counts,
        'unassisted_repeat_rate': unassisted_rate,
        'avg_human_corrections': avg_corrections,
        'avg_baseline_corrections': avg_base_corrections,
        'median_time_saving_pct': median_time_saving_pct,
        'skill_snapshot': recon_skill_snapshot(),
        'reasons': reasons,
    }
