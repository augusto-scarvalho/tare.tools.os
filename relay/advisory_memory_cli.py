"""CLI owner for `tare memory` (MEM-04 advisory notes & MEM-06 finite consolidation)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import advisory_memory as mem


def _print(payload: dict | list, *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text)


def _format_status(cfg: dict, rows: list[dict], projection: dict, consolidations: list[dict]) -> str:
    counts = {'active': 0, 'stale': 0, 'withdrawn': 0, 'superseded': 0, 'archived': 0}
    agent_active = 0
    for row in rows:
        st = row['evaluation']['status']
        counts[st] = counts.get(st, 0) + 1
        if st == 'active' and row['note']['review_state'] == 'unreviewed':
            agent_active += 1
    pending_c = sum(1 for c in consolidations if c.get('status') == 'PENDING_REVIEW')
    mode = 'review-first (agent notes wait in /memory)' if cfg['require_review_before_projection'] else 'auto (agent notes project as unreviewed)'
    return '\n'.join([
        f"Advisory memory ({mem.FAMILY}) · project: {cfg['project_root']}",
        f"Opt-in enabled: {'yes' if cfg['enabled'] else 'no'} · Agent write mode: {mode}",
        f"Notes: {counts['active']} active ({agent_active} agent_unreviewed), {counts['stale']} stale, "
        f"{counts['withdrawn']} withdrawn, {counts['superseded']} superseded, {counts['archived']} archived",
        f"Next projection: {len(projection['notes'])} note(s), {len(projection['omitted'])} omitted, "
        f"{projection['bytes']}/{mem.MAX_PROJECTION_BYTES} B · Pending consolidations: {pending_c}",
    ])


def _format_list(rows: list[dict]) -> str:
    if not rows:
        return 'No advisory notes recorded for this project.'
    lines = []
    for row in rows:
        note = row['note']
        ev = row['evaluation']
        badge = f"{ev['status'].upper()}/{note['review_state']}"
        origin = note['origin']['kind']
        anchor = (f"{len(note['cited_sources'])} file(s)" if note['anchor_mode'] == 'source_anchored'
                  else f"operational exp={note['expires_at_utc']}")
        scope = ','.join(note['scope_paths']) if note['scope_paths'] else '*'
        lines.append(f"{note['note_id']} r{note['revision']} [{badge}] ({origin}, {anchor}, scope={scope}) {note['title']}")
    return '\n'.join(lines)


def _format_inspect(info: dict) -> str:
    note = info['note']
    ev = info['evaluation']
    lines = [
        f"Note: {note['note_id']} (chain={note['chain_root']} r{note['revision']})",
        f"Title: {note['title']}",
        f"Status: {ev['status']} · Review: {note['review_state']} · Origin: {note['origin']['kind']} ({note['origin']['recorded_by']})",
        f"Anchor: {note['anchor_mode']} · Scope: {', '.join(note['scope_paths']) or '(project-wide)'}",
        f"Created: {note['created_at_utc']} · Updated: {note['updated_at_utc']}",
    ]
    if note['cited_sources']:
        lines.append('Cited sources:')
        for src in note['cited_sources']:
            lines.append(f"  - {src['path']} ({src['sha256'][:12]})")
    if note['anchor_mode'] == 'operational':
        lines.append(f"Operational reason: {note['unanchored_reason']} (expires {note['expires_at_utc']})")
    if ev.get('stale_paths'):
        lines.append('Stale sources: ' + ', '.join(f"{p['path']}:{p['reason']}" for p in ev['stale_paths']))
    if 'withdrawal' in note:
        w = note['withdrawal']
        lines.append(f"Withdrawn ({w.get('withdrawn_at_utc')} by {w.get('recorded_by')}): {w.get('reason')}")
    lines.extend(['', note['body']])
    if len(info['chain']) > 1:
        chain_str = ' -> '.join(f"{c['note_id']}(r{c['revision']}:{c['status']})" for c in info['chain'])
        lines.extend(['', f'Chain: {chain_str}'])
    return '\n'.join(lines)


def _format_consolidation(cand: dict) -> str:
    p = cand['plan']
    lines = [
        f"Consolidation batch: {cand['batch_digest']} · Status: {cand['status']}"
        + (' (idempotent replay)' if cand.get('idempotent_replay') else ''),
        f"Batch size: {len(p['batch_note_ids'])} note(s) · Next cursor: {p['next_cursor'] or '(end)'}",
        f"Excluded withdrawn: {len(p['excluded_withdrawn'])} · Superseded consumed: {len(p['superseded_consumed'])}",
        f"Promote/keep fresh: {len(p['promote_candidates'])} · Duplicates collapsed: {len(p['duplicates_collapsed'])} · "
        f"Stale for archive: {len(p['stale_for_archive'])}",
        f"Findings to import: {len(p['findings_to_import'])} (omitted: {len(p['findings_omitted'])})",
    ]
    if p['overlap_warnings']:
        lines.append(f"Overlap warnings ({len(p['overlap_warnings'])}):")
        for w in p['overlap_warnings']:
            lines.append(f"  - {', '.join(w['note_ids'])} share {', '.join(w['shared_paths'])}")
    if cand.get('applied_receipt'):
        r = cand['applied_receipt']
        lines.append(
            f"Applied: promoted={len(r['promoted'])}, imported={len(r['imported_findings'])}, "
            f"archived_duplicates={len(r['archived_duplicates'])}, archived_stale={len(r['archived_stale'])}"
        )
    return '\n'.join(lines)


def _parse_findings_pairs(paths: list[str] | None, digests: list[str] | None) -> list[tuple[str, str]] | None:
    paths = list(paths or ())
    digests = list(digests or ())
    if len(paths) != len(digests):
        raise ValueError('Provide matching --findings and --findings-sha256 counts.')
    return list(zip(paths, digests)) if paths else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='tare memory', description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument('--root', type=Path, default=Path.cwd(), help='Project root directory')
        p.add_argument('--storage-root', type=Path, default=None, help='Override advisory memory storage root')
        p.add_argument('--json', action='store_true', help='Emit machine-readable JSON')

    p_status = sub.add_parser('status', help='Show project advisory memory settings and note counts')
    add_common(p_status)

    p_toggle = sub.add_parser('toggle', help='Enable/disable project opt-in and agent review policy')
    add_common(p_toggle)
    g_en = p_toggle.add_mutually_exclusive_group()
    g_en.add_argument('--enable', action='store_true', help='Enable advisory note projection for this project')
    g_en.add_argument('--disable', action='store_true', help='Disable advisory note projection for this project')
    g_rev = p_toggle.add_mutually_exclusive_group()
    g_rev.add_argument('--require-review', action='store_true', help='Hold agent notes until operator review')
    g_rev.add_argument('--auto-agent-notes', action='store_true', help='Project fresh agent notes directly as agent_unreviewed')

    p_create = sub.add_parser('create', help='Create an operator-reviewed project_gotcha advisory note')
    add_common(p_create)
    p_create.add_argument('--title', required=True)
    p_create.add_argument('--body', required=True)
    p_create.add_argument('--cite', action='append', default=[], help='Relative project file path to anchor with SHA-256')
    p_create.add_argument('--scope-path', action='append', default=[], help='Relative path prefix restricting Work eligibility')
    p_create.add_argument('--operational-reason', default=None, help='Required when creating an operational note without --cite')
    p_create.add_argument('--review-days', type=int, default=None, help='Operational TTL in days (1-90)')
    p_create.add_argument('--override-withdrawn', action='store_true', help='Explicitly re-introduce content previously withdrawn')

    p_list = sub.add_parser('list', help='List project advisory notes with live freshness evaluation')
    add_common(p_list)
    p_list.add_argument('--status', choices=['all', 'active', 'stale', 'withdrawn', 'superseded', 'archived'], default='all')

    p_inspect = sub.add_parser('inspect', help='Inspect one advisory note and its causal chain')
    add_common(p_inspect)
    p_inspect.add_argument('note_id')

    p_approve = sub.add_parser('approve', help='Promote a fresh agent note to operator-reviewed')
    add_common(p_approve)
    p_approve.add_argument('note_id')

    p_super = sub.add_parser('supersede', help='Create a causal revision or re-anchor a stale note')
    add_common(p_super)
    p_super.add_argument('note_id')
    p_super.add_argument('--title', default=None)
    p_super.add_argument('--body', default=None)
    p_super.add_argument('--cite', action='append', default=None)
    p_super.add_argument('--scope-path', action='append', default=None)
    p_super.add_argument('--operational-reason', default=None)
    p_super.add_argument('--review-days', type=int, default=None)
    p_super.add_argument('--reanchor', action='store_true', help='Re-hash cited files or renew operational TTL')

    p_withdraw = sub.add_parser('withdraw', help='Permanently withdraw a note (v2 schema + tombstone)')
    add_common(p_withdraw)
    p_withdraw.add_argument('note_id')
    p_withdraw.add_argument('--reason', required=True, help='Short reason explaining why the note is withdrawn')

    p_proj = sub.add_parser('project', help='Preview the exact advisory projection for this project')
    add_common(p_proj)
    p_proj.add_argument('--target-path', action='append', default=None, help='Simulate Work target paths for scope filtering')
    p_proj.add_argument('--reviewed-only', action='store_true', help='Only include operator-reviewed notes')

    p_cons = sub.add_parser('consolidate', help='Plan, apply, discard, or list MEM-06 finite consolidation batches')
    add_common(p_cons)
    p_cons.add_argument('--after-cursor', default=None)
    p_cons.add_argument('--max-batch', type=int, default=mem.DEFAULT_BATCH)
    p_cons.add_argument('--findings', action='append', default=[])
    p_cons.add_argument('--findings-sha256', action='append', default=[])
    p_cons.add_argument('--apply', dest='apply_digest', default=None, metavar='BATCH_DIGEST')
    p_cons.add_argument('--keep-stale', action='store_true', help='With --apply, do not archive stale notes')
    p_cons.add_argument('--no-promote-agent', action='store_true', help='With --apply, keep agent notes unreviewed')
    p_cons.add_argument('--discard', dest='discard_digest', default=None, metavar='BATCH_DIGEST')
    p_cons.add_argument('--reason', default=None, help='Reason when using --discard')
    p_cons.add_argument('--list', dest='list_batches', action='store_true', help='List saved consolidation batches')

    p_agg = sub.add_parser('aggregate', help='Run bounded read-only programmatic dense aggregation (MEM-09)')
    add_common(p_agg)
    p_agg.add_argument('--extra-root', type=Path, action='append', default=[], help='Additional readable evidence root(s)')
    agg_src = p_agg.add_mutually_exclusive_group(required=True)
    agg_src.add_argument('--query', help='Query for automatic 3-stage dense evidence aggregation')
    agg_src.add_argument('--plan', type=Path, help='Path to explicit tare.tools/programmatic-read-plan/1 JSON file')
    p_agg.add_argument('--max-subqueries', type=int, default=4)
    p_agg.add_argument('--max-depth', type=int, default=2)
    p_agg.add_argument('--max-read-bytes', type=int, default=1024 * 1024)
    p_agg.add_argument('--deadline', type=float, default=120.0)

    args = parser.parse_args(argv)
    try:
        storage_dir = args.storage_root
        if args.command == 'status':
            cfg = mem.get_config(args.root, storage_dir=storage_dir)
            rows = mem.list_notes(args.root, storage_dir=storage_dir)
            proj = mem.project_advisory_notes(args.root, storage_dir=storage_dir)
            cons = mem.list_consolidations(args.root, storage_dir=storage_dir)
            payload = {'config': cfg, 'notes_count': len(rows), 'projection': proj, 'consolidations_count': len(cons)}
            _print(payload, as_json=args.json, text=_format_status(cfg, rows, proj, cons))
        elif args.command == 'toggle':
            enabled = True if args.enable else (False if args.disable else None)
            req_rev = True if args.require_review else (False if args.auto_agent_notes else None)
            if enabled is None and req_rev is None:
                raise ValueError('Specify --enable/--disable and/or --require-review/--auto-agent-notes.')
            cfg = mem.configure(args.root, enabled=enabled, require_review_before_projection=req_rev, storage_dir=storage_dir)
            _print(cfg, as_json=args.json,
                   text=f"Updated advisory memory config: enabled={cfg['enabled']}, require_review={cfg['require_review_before_projection']}")
        elif args.command == 'create':
            res = mem.create_note(
                args.root,
                title=args.title,
                body=args.body,
                origin_kind='operator_note',
                cited_paths=args.cite,
                scope_paths=args.scope_path,
                unanchored_reason=args.operational_reason,
                review_by_days=args.review_days,
                recorded_by='operator_cli',
                override_withdrawn=args.override_withdrawn,
                storage_dir=storage_dir,
            )
            note = res['note']
            _print(res, as_json=args.json, text=f"Created note {note['note_id']} ({note['anchor_mode']}): {note['title']}")
        elif args.command == 'list':
            rows = mem.list_notes(args.root, status_filter=args.status, storage_dir=storage_dir)
            _print({'notes': rows}, as_json=args.json, text=_format_list(rows))
        elif args.command == 'inspect':
            info = mem.inspect_note(args.root, args.note_id, storage_dir=storage_dir)
            _print(info, as_json=args.json, text=_format_inspect(info))
        elif args.command == 'approve':
            note = mem.approve_note(args.root, args.note_id, recorded_by='operator_cli', storage_dir=storage_dir)
            _print({'note': note}, as_json=args.json, text=f"Approved note {note['note_id']}: {note['title']}")
        elif args.command == 'supersede':
            res = mem.supersede_note(
                args.root,
                args.note_id,
                title=args.title,
                body=args.body,
                cited_paths=args.cite,
                scope_paths=args.scope_path,
                unanchored_reason=args.operational_reason,
                review_by_days=args.review_days,
                reanchor=args.reanchor,
                recorded_by='operator_cli',
                storage_dir=storage_dir,
            )
            _print(res, as_json=args.json,
                   text=f"Superseded {res['previous']['note_id']} -> {res['note']['note_id']} (r{res['note']['revision']})")
        elif args.command == 'withdraw':
            note = mem.withdraw_note(
                args.root, args.note_id, reason=args.reason, recorded_by='operator_cli', storage_dir=storage_dir
            )
            _print({'note': note}, as_json=args.json,
                   text=f"Withdrawn note {note['note_id']} (schema={note['schema']}): {note['withdrawal']['reason']}")
        elif args.command == 'project':
            proj = mem.project_advisory_notes(
                args.root,
                target_paths=args.target_path,
                include_unreviewed=False if args.reviewed_only else None,
                storage_dir=storage_dir,
            )
            summary = (
                f"Projection ({proj['schema']}): {len(proj['notes'])} included, "
                f"{len(proj['omitted'])} omitted, {proj['withdrawn_excluded']} withdrawn excluded, "
                f"{proj['bytes']}/{mem.MAX_PROJECTION_BYTES} B"
            )
            _print(proj, as_json=args.json, text=summary)
        elif args.command == 'consolidate':
            modes = sum(bool(x) for x in (args.apply_digest, args.discard_digest, args.list_batches))
            if modes > 1:
                raise ValueError('Choose at most one of --apply, --discard, or --list.')
            if args.list_batches:
                rows = mem.list_consolidations(args.root, storage_dir=storage_dir)
                lines = [f"{r['batch_digest']} [{r['status']}] created={r['created_at_utc']}" for r in rows] or ['No consolidation batches recorded.']
                _print({'consolidations': rows}, as_json=args.json, text='\n'.join(lines))
            elif args.apply_digest:
                res = mem.apply_consolidation(
                    args.root,
                    args.apply_digest,
                    archive_stale=not args.keep_stale,
                    promote_agent_notes=not args.no_promote_agent,
                    recorded_by='operator_cli',
                    storage_dir=storage_dir,
                )
                _print(res, as_json=args.json, text=_format_consolidation(res))
            elif args.discard_digest:
                if not args.reason:
                    raise ValueError('--discard requires --reason.')
                res = mem.discard_consolidation(
                    args.root,
                    args.discard_digest,
                    reason=args.reason,
                    recorded_by='operator_cli',
                    storage_dir=storage_dir,
                )
                _print(res, as_json=args.json, text=_format_consolidation(res))
            else:
                pairs = _parse_findings_pairs(args.findings, args.findings_sha256)
                res = mem.plan_consolidation(
                    args.root,
                    after_cursor=args.after_cursor,
                    max_batch=args.max_batch,
                    findings=pairs,
                    storage_dir=storage_dir,
                )
                _print(res, as_json=args.json, text=_format_consolidation(res))
        elif args.command == 'aggregate':
            from . import programmatic_read as pr
            roots = [args.root, *args.extra_root]
            if args.plan:
                raw_plan = json.loads(Path(args.plan).read_text(encoding='utf-8'))
                rep = pr.run_programmatic_plan(roots, raw_plan)
            else:
                rep = pr.aggregate_dense_evidence(
                    roots,
                    args.query,
                    max_subqueries=args.max_subqueries,
                    max_depth=args.max_depth,
                    max_read_bytes=args.max_read_bytes,
                    deadline_seconds=args.deadline,
                )
            _print(rep, as_json=args.json, text=pr.render_report(rep))
        return 0
    except (ValueError, OSError, KeyError) as exc:
        if getattr(args, 'json', False):
            print(json.dumps({'status': 'REFUSED', 'reason': str(exc)}, ensure_ascii=False))
        else:
            print(f'tare memory: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
