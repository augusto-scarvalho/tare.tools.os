"""Per-pull-request Ship state (`ships.json`), `tare ship` CLI, and `/ship` flow custody (SPEC-OS-SHIP-001 AC-11/12/20).

State lives in `ships.json` beside `alerts.json` under the same writer lock (`ci_watch.update`).
Restarting a process resumes a pull request from its recorded state without opening, pushing, or
rerunning twice. No model calls or Work execution happen in Phase 1.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


SHIP_STATE_SCHEMA = 'tare.tools/ship-state/1'
SHIP_FLOW_SCHEMA = 'tare.tools/ship-flow/1'
REVERT_PROPOSAL_SCHEMA = 'tare.tools/ship-revert-proposal/1'
SHIP_FLOW_FILE = 'ship-flow.json'
SHIPS_FILE = 'ships.json'

STATES = frozenset({
    'PREFLIGHT_REFUSED',
    'OPENED',
    'WAITING',
    'RED',
    'FIXING',
    'MERGED',
    'GONE',
    'GIVEN_UP',
})
WAITING_SUBSTATES = frozenset({'queued', 'running', 'behind', 'review', 'approval'})
AFTER_MERGE_STATES = frozenset({'watching', 'green', 'red', 'timed_out', 'no_runs'})
TERMINAL_STATES = frozenset({'MERGED', 'GONE', 'GIVEN_UP', 'PREFLIGHT_REFUSED'})
NON_BLOCKING_STATES = frozenset({'WAITING', 'FIXING'})
DECISION_STATES = frozenset({'RED', 'GIVEN_UP', 'PREFLIGHT_REFUSED'})

_RECEIPT_RE = re.compile(r'^(\d+)-(\d+)\.json$')
_SHA_RE = re.compile(r'^[0-9a-fA-F]{7,64}$')


def _ci_watch():
    """Load sibling ci_watch whether imported as `relay.ship_state` or loaded standalone by detached ci_watch."""
    if __package__:
        from . import ci_watch
        return ci_watch
    if 'relay.ci_watch' in sys.modules:
        return sys.modules['relay.ci_watch']
    if 'ci_watch' in sys.modules:
        return sys.modules['ci_watch']
    import importlib.util
    spec = importlib.util.spec_from_file_location('ci_watch', Path(__file__).with_name('ci_watch.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ship_config():
    if __package__:
        from . import ship_config
        return ship_config
    if 'relay.ship_config' in sys.modules:
        return sys.modules['relay.ship_config']
    if 'ship_config' in sys.modules:
        return sys.modules['ship_config']
    import importlib.util
    spec = importlib.util.spec_from_file_location('ship_config', Path(__file__).with_name('ship_config.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ship_fix():
    if __package__:
        from . import ship_fix
        return ship_fix
    if 'relay.ship_fix' in sys.modules:
        return sys.modules['relay.ship_fix']
    if 'ship_fix' in sys.modules:
        return sys.modules['ship_fix']
    import importlib.util
    spec = importlib.util.spec_from_file_location('ship_fix', Path(__file__).with_name('ship_fix.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ship_review():
    if __package__:
        from . import ship_review
        return ship_review
    if 'relay.ship_review' in sys.modules:
        return sys.modules['relay.ship_review']
    if 'ship_review' in sys.modules:
        return sys.modules['ship_review']
    import importlib.util
    spec = importlib.util.spec_from_file_location('ship_review', Path(__file__).with_name('ship_review.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def flow_root():
    from .native_installation import storage_root
    return storage_root() / 'ship-flows'


def ship_key(repo, number=None, *, repo_dir=None, branch=None):
    """Canonical key in `ships.json`."""
    if number is not None:
        return f'{repo or repo_dir}#{int(number)}'
    return f'preflight|{repo or repo_dir}|{branch or "HEAD"}'


def read_ships():
    data = _ci_watch().read(SHIPS_FILE)
    return data if isinstance(data, dict) else {}


def list_ships():
    """Return tracked `(key, record)` pairs: active states and pending revert proposals first, newest first."""
    items = [(k, v) for k, v in read_ships().items() if isinstance(v, dict)]
    items.sort(key=lambda item: (
        item[1].get('state') in TERMINAL_STATES and not has_pending_revert_proposal(item[1]),
        -(item[1].get('updated_at') or 0),
        item[0],
    ))
    return items


def find_ship(*, repo=None, number=None, branch=None, repo_dir=None, active_only=False):
    """Look up a tracked Ship record by `(repo, number)` or `(repo/repo_dir, branch)`."""
    ships = read_ships()
    if number is not None and (repo or repo_dir):
        key = ship_key(repo, number, repo_dir=repo_dir)
        rec = ships.get(key)
        if isinstance(rec, dict) and (not active_only or rec.get('state') not in TERMINAL_STATES):
            return key, rec
    resolved_dir = str(Path(repo_dir).resolve()) if repo_dir else None
    candidates = []
    for key, rec in ships.items():
        if not isinstance(rec, dict):
            continue
        if active_only and rec.get('state') in TERMINAL_STATES:
            continue
        if number is not None:
            if rec.get('number') != int(number):
                continue
            if repo and rec.get('repo') and rec['repo'].casefold() != repo.casefold():
                continue
            candidates.append((key, rec))
        elif branch:
            if rec.get('branch') != branch or rec.get('number') is None:
                continue
            repo_match = bool(repo and rec.get('repo') and rec['repo'].casefold() == repo.casefold())
            dir_match = bool(resolved_dir and rec.get('repo_dir')
                             and str(Path(rec['repo_dir']).resolve()) == resolved_dir)
            if repo_match or dir_match:
                candidates.append((key, rec))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: (item[1].get('state') in TERMINAL_STATES, -(item[1].get('updated_at') or 0)))
    return candidates[0]


def recorded_receipt_attempts(record):
    """Extract settled `(run_id, attempt)` tuples from a Ship record's `receipts` list."""
    out = set()
    if not isinstance(record, dict):
        return out
    for name in record.get('receipts') or ():
        match = _RECEIPT_RE.match(Path(str(name)).name)
        if match:
            out.add((int(match.group(1)), int(match.group(2))))
    return out


def record_ship(key, updates):
    """Atomically upsert one Ship record in `ships.json` under the alerts folder lock (AC-11)."""
    state = updates.get('state')
    if state is not None and state not in STATES:
        raise ValueError(f'Invalid Ship state: {state!r}')
    substate = updates.get('substate')
    if substate is not None and substate not in WAITING_SUBSTATES:
        raise ValueError(f'Invalid Ship waiting substate: {substate!r}')

    saved = {}

    def mutate(ships):
        existing = dict(ships.get(key) or {})
        receipts = list(existing.get('receipts') or [])
        for name in updates.get('receipts') or ():
            leaf = Path(str(name)).name
            if leaf and leaf not in receipts:
                receipts.append(leaf)
        merged = {
            'schema': SHIP_STATE_SCHEMA,
            'repo': existing.get('repo'),
            'number': existing.get('number'),
            'branch': existing.get('branch'),
            'base': existing.get('base'),
            'owned': existing.get('owned', True),
            'state': existing.get('state', 'OPENED'),
            'substate': existing.get('substate'),
            'class': existing.get('class'),
            'round': existing.get('round', 0),
            'rounds': existing.get('rounds', 3),
            'rerun_mode': existing.get('rerun_mode'),
            'decided_by': existing.get('decided_by'),
            'receipts': receipts,
            'url': existing.get('url', ''),
            'title': existing.get('title', ''),
            'reason': existing.get('reason', ''),
            'repo_dir': existing.get('repo_dir', ''),
            'session': existing.get('session'),
            'invocation_id': existing.get('invocation_id'),
            'merge_commit': existing.get('merge_commit'),
            'merge_method': existing.get('merge_method'),
            'after_merge': existing.get('after_merge'),
            'revert_proposal': existing.get('revert_proposal'),
            'fix_proposal': existing.get('fix_proposal'),
            'fix_history': list(existing.get('fix_history') or []),
            'review_proposal': existing.get('review_proposal'),
            'review_history': list(existing.get('review_history') or []),
            'rerun_history': list(existing.get('rerun_history') or []),
            'backlog_items': list(existing.get('backlog_items') or []),
            'diagnosis': existing.get('diagnosis'),
            'updated_at': int(time.time()),
        }
        for field, val in updates.items():
            if field == 'receipts':
                continue
            if val is not None or field in {
                'substate', 'class', 'reason', 'decided_by', 'rerun_mode', 'merge_method',
                'after_merge', 'revert_proposal', 'fix_proposal', 'review_proposal', 'diagnosis',
            }:
                merged[field] = val
        merged['receipts'] = receipts
        if merged.get('state') in TERMINAL_STATES:
            if 'fix_proposal' not in updates:
                merged['fix_proposal'] = None
            if 'review_proposal' not in updates:
                merged['review_proposal'] = None
        merged['updated_at'] = int(time.time())
        ships[key] = merged
        saved['record'] = merged

    _ci_watch().update(mutate, SHIPS_FILE)
    return saved['record']


def mark_terminal(key, state, *, reason='', repo=None, number=None, branch=None, repo_dir=None, beat_name=None):
    """Transition a Ship record to a terminal state and remove its shepherd beat and alerts (AC-05/11)."""
    if state not in TERMINAL_STATES:
        raise ValueError(f'Not a terminal Ship state: {state!r}')
    cw = _ci_watch()
    existing = read_ships().get(key) or {}
    rec_repo = repo or existing.get('repo')
    rec_number = number if number is not None else existing.get('number')
    rec_branch = branch or existing.get('branch')
    rec_dir = str(repo_dir or existing.get('repo_dir') or '')
    record = record_ship(key, {
        'repo': rec_repo,
        'number': rec_number,
        'branch': rec_branch,
        'repo_dir': rec_dir,
        'state': state,
        'substate': None,
        'fix_proposal': None,
        'review_proposal': None,
        'reason': reason,
    })
    if rec_number is not None:
        beat = beat_name or f'{rec_dir or rec_repo}#{rec_number}'
        cw.retire(beat, rec_dir, rec_number, rec_repo, rec_branch)
    return record


def waiting_substate(view, runs=None):
    """Map GitHub PR view and head workflow runs to a SPEC-OS-SHIP-001 WAITING substate."""
    merge_state = (view or {}).get('mergeStateStatus') or ''
    review = (view or {}).get('reviewDecision') or ''
    if merge_state == 'BEHIND':
        return 'behind'
    if review in ('REVIEW_REQUIRED', 'CHANGES_REQUESTED'):
        return 'review'
    if not (view or {}).get('autoMergeRequest') and merge_state == 'BLOCKED':
        return 'approval'
    statuses = [r.get('status') for r in (runs or []) if isinstance(r, dict)]
    if any(s in ('in_progress', 'pending') for s in statuses):
        return 'running'
    if any(s in ('queued', 'waiting', 'requested') for s in statuses):
        return 'queued'
    if merge_state == 'BLOCKED':
        return 'approval'
    return 'running'


def _rerun_default(repo_dir):
    if not repo_dir or not Path(repo_dir).is_dir():
        return None
    try:
        cfg = _ship_config().load(repo_dir)
    except ValueError:
        return None
    return cfg.get('rerun', {}).get('default')


def _after_merge_watch(repo_dir, *, repo=None):
    """Read optional `[after_merge].watch` workflow names from `.tare/ship.toml` when repo_dir matches `repo`."""
    if not repo_dir or not Path(repo_dir).is_dir():
        return []
    if repo:
        origin = _ci_watch().remote_repo(repo_dir)
        if origin and origin.casefold() != repo.casefold():
            return []
    try:
        cfg = _ship_config().load(repo_dir)
    except ValueError:
        return []
    return list(cfg.get('after_merge', {}).get('watch') or [])


def _extract_merge_commit(view):
    """Return a validated merge commit SHA from a `gh pr view` payload, or None."""
    raw = (view or {}).get('mergeCommit')
    if isinstance(raw, dict):
        raw = raw.get('oid') or raw.get('sha')
    if isinstance(raw, str) and _SHA_RE.fullmatch(raw.strip()):
        return raw.strip().lower()
    return None


def _workflow_paths(repo_dir, repo):
    """Map workflow database id -> workflow path/name via `gh workflow list --json id,name,path` (best-effort)."""
    cw = _ci_watch()
    try:
        raw = cw.gh(['workflow', 'list', '-R', repo, '--json', 'id,name,path'], repo_dir or '.')
        rows = json.loads(raw or '[]')
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    mapping = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and row.get('id') is not None:
            mapping[row['id']] = (row.get('path') or '', row.get('name') or '')
    return mapping


def _matches_workflow(run, declared, workflow_paths=None):
    """True when a GitHub Actions run matches a `[after_merge].watch` entry (filename, path, stem, or name)."""
    if not isinstance(run, dict) or not declared:
        return False
    target = declared.strip().casefold()
    candidates = set()
    wname = (run.get('workflowName') or '').strip()
    if wname:
        candidates.add(wname.casefold())
    raw_path = (run.get('path') or '').replace('\\', '/').strip()
    if not raw_path and workflow_paths and run.get('workflowDatabaseId') in workflow_paths:
        wpath, mapped_name = workflow_paths[run['workflowDatabaseId']]
        raw_path = (wpath or '').replace('\\', '/').strip()
        if mapped_name:
            candidates.add(mapped_name.strip().casefold())
    if raw_path:
        candidates.add(raw_path.casefold())
        leaf = raw_path.rsplit('/', 1)[-1]
        candidates.add(leaf.casefold())
        stem = leaf.rsplit('.', 1)[0] if '.' in leaf else leaf
        candidates.add(stem.casefold())
    return target in candidates


def has_pending_revert_proposal(record):
    """True when a Ship record has an unapproved revert proposal waiting for operator approval (AC-19)."""
    if not isinstance(record, dict):
        return False
    proposal = record.get('revert_proposal')
    return isinstance(proposal, dict) and proposal.get('status') == 'NEEDS_OPERATOR_APPROVAL'


def has_pending_fix_proposal(record):
    """True when a Ship record has a verified local fix candidate awaiting push confirmation (AC-14)."""
    if not isinstance(record, dict):
        return False
    proposal = record.get('fix_proposal')
    return isinstance(proposal, dict) and proposal.get('status') == 'NEEDS_PUSH_APPROVAL'


def has_pending_review_proposal(record):
    """True when a Ship record has a prepared review response awaiting push/reply approval (AC-17)."""
    if not isinstance(record, dict):
        return False
    proposal = record.get('review_proposal')
    return isinstance(proposal, dict) and proposal.get('status') == 'NEEDS_REVIEW_APPROVAL'


def has_paused_strict_rerun(record):
    """True when a `strict` diagnostic rerun paused auto-merge and awaits settlement before restoring it (AC-13)."""
    if not isinstance(record, dict):
        return False
    for entry in reversed(list(record.get('rerun_history') or ())):
        if isinstance(entry, dict) and entry.get('auto_merge_disabled') and not entry.get('auto_merge_restored'):
            return True
    return False


def build_revert_proposal(*, repo, base, number, merge_commit, failed_runs, receipts=(), merge_method=None):
    """Create a reviewable, unexecuted revert proposal requiring explicit operator approval (AC-19)."""
    if not isinstance(merge_commit, str) or not _SHA_RE.fullmatch(merge_commit):
        raise ValueError(f'Invalid merge commit SHA for revert proposal: {merge_commit!r}')
    method = (merge_method or '').strip().lower()
    cmd = f'git revert {merge_commit}' if method == 'squash' else f'git revert -m 1 {merge_commit}'
    failed_summary = [
        {
            'databaseId': r.get('databaseId'),
            'attempt': r.get('attempt', 1),
            'workflowName': r.get('workflowName') or '(workflow)',
            'conclusion': r.get('conclusion') or 'failure',
            'url': r.get('url') or '',
        }
        for r in failed_runs if isinstance(r, dict)
    ]
    names = ', '.join(item['workflowName'] for item in failed_summary) or 'default-branch CI'
    return {
        'schema': REVERT_PROPOSAL_SCHEMA,
        'status': 'NEEDS_OPERATOR_APPROVAL',
        'approval_required': True,
        'approved': False,
        'executed': False,
        'repo': repo,
        'base': base or 'main',
        'pr_number': int(number) if number is not None else None,
        'merge_commit': merge_commit,
        'suggested_command': cmd,
        'reason': f"Default branch '{base or 'main'}' turned red after merging #{number} ({merge_commit[:8]}): {names}.",
        'failed_runs': failed_summary,
        'receipts': list(receipts),
        'created_at': int(time.time()),
    }


def _merge_commit_runs(repo_dir, merge_commit, repo):
    cw = _ci_watch()
    raw = cw.gh(
        ['run', 'list', '-R', repo, '--commit', merge_commit, '--json',
         'databaseId,attempt,status,conclusion,workflowName,workflowDatabaseId,url'],
        repo_dir or '.',
    )
    rows = json.loads(raw or '[]')
    return [r for r in rows if isinstance(r, dict)]


def after_merge_alert_kind(number):
    return f'after-merge#{int(number)}' if number is not None else 'after-merge'


_CONFIRMED_SUCCESS = frozenset({'success'})


def watch_after_merge(repo_dir, repo, number, merge_commit, *, base='main', watch_workflows=None,
                      session=None, every=30, limit=1800, grace_rounds=2, sleep=time.sleep,
                      url='', title='', branch='', merge_method=None, on_beat=None):
    """Watch the merge commit's runs and declared `[after_merge].watch` workflows without deploying (AC-18/AC-19).

    Read-only observation: never triggers deployments, workflows, or git reverts. If any observed run on the
    merge commit fails, writes untrusted triage receipt(s), records a revert proposal with
    `status='NEEDS_OPERATOR_APPROVAL'`, and raises an `after-merge` operator alert keyed per PR.
    """
    if not isinstance(merge_commit, str) or not _SHA_RE.fullmatch(merge_commit.strip()):
        raise ValueError(f'Invalid merge commit SHA: {merge_commit!r}')
    merge_commit = merge_commit.strip().lower()
    cw = _ci_watch()
    key = ship_key(repo, number, repo_dir=repo_dir)
    existing = read_ships().get(key) or {}
    effective_method = merge_method or existing.get('merge_method')
    watched = list(watch_workflows) if watch_workflows is not None else _after_merge_watch(repo_dir, repo=repo)
    workflow_paths = _workflow_paths(repo_dir, repo) if watched else {}
    recorded_receipts = recorded_receipt_attempts(existing)
    new_receipts = []
    started = time.monotonic()
    empty_rounds = 0
    runs = []
    status = 'watching'
    missing = list(watched)

    def _run_summaries(items):
        out = []
        for r in items:
            wpath = (workflow_paths.get(r.get('workflowDatabaseId')) or ('', ''))[0]
            out.append({
                'databaseId': r.get('databaseId'),
                'attempt': r.get('attempt', 1),
                'workflowName': r.get('workflowName') or '',
                'path': wpath,
                'status': r.get('status') or '',
                'conclusion': r.get('conclusion') or '',
                'url': r.get('url') or '',
            })
        return out

    # Mark watching before first poll so status/TUI reflect in-flight observation.
    record_ship(key, {
        'repo': repo,
        'number': int(number) if number is not None else existing.get('number'),
        'branch': branch or existing.get('branch') or '',
        'base': base or existing.get('base') or 'main',
        'state': 'MERGED',
        'substate': None,
        'merge_commit': merge_commit,
        'merge_method': effective_method,
        'url': url or existing.get('url', ''),
        'title': title or existing.get('title', ''),
        'repo_dir': str(repo_dir or existing.get('repo_dir') or ''),
        'session': session if session is not None else existing.get('session'),
        'after_merge': {
            'merge_commit': merge_commit,
            'base': base or 'main',
            'watched_workflows': watched,
            'missing_workflows': missing,
            'status': 'watching',
            'runs': [],
            'deployed': False,
            'updated_at': int(time.time()),
        },
    })

    rounds = 0
    max_rounds = max(1, int(limit / every) + 1) if (limit is not None and every and every > 0) else 60
    query_error = None
    while True:
        rounds += 1
        if on_beat is not None:
            on_beat()
        try:
            polled = _merge_commit_runs(repo_dir, merge_commit, repo)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            detail = (getattr(exc, 'stderr', '') or str(exc) or type(exc).__name__).strip()
            query_error = ' '.join(detail.split())[:240]
        else:
            runs = polled
            query_error = None
            # Record untrusted triage receipts for every newly observed failed run attempt (deduplicated).
            for run in runs:
                if run.get('status') == 'completed' and run.get('conclusion') in cw.FAILED:
                    run_attempt = cw.attempt(run)
                    if run_attempt not in recorded_receipts:
                        _, target = cw.record_failure_receipt(
                            repo, repo_dir or '.', run, pr=number, head_sha=merge_commit,
                        )
                        recorded_receipts.add(run_attempt)
                        new_receipts.append(target.name)

            missing = [w for w in watched if not any(_matches_workflow(r, w, workflow_paths) for r in runs)]
            all_completed = all(r.get('status') == 'completed' for r in runs)
            failed = [r for r in runs if r.get('status') == 'completed' and r.get('conclusion') in cw.FAILED]

            if runs:
                empty_rounds = 0
                if all_completed and not missing:
                    if failed:
                        status = 'red'
                    elif all(r.get('conclusion') in _CONFIRMED_SUCCESS for r in runs):
                        status = 'green'
                    else:
                        status = 'inconclusive'
                    break
            else:
                empty_rounds += 1
                if not watched and empty_rounds >= max(1, grace_rounds):
                    status = 'no_runs'
                    break

        elapsed = time.monotonic() - started
        if (limit is not None and elapsed >= limit) or rounds >= max_rounds:
            failed = [r for r in runs if r.get('status') == 'completed' and r.get('conclusion') in cw.FAILED]
            if failed:
                status = 'red'
            elif query_error is not None:
                status = 'inconclusive'
            else:
                status = 'timed_out'
            break
        sleep(every)

    failed = [r for r in runs if r.get('status') == 'completed' and r.get('conclusion') in cw.FAILED]
    after_merge = {
        'merge_commit': merge_commit,
        'base': base or 'main',
        'watched_workflows': watched,
        'missing_workflows': missing,
        'status': status,
        'runs': _run_summaries(runs),
        'deployed': False,
        'updated_at': int(time.time()),
        **({'query_error': query_error} if query_error else {}),
    }
    updates = {
        'repo': repo,
        'number': int(number) if number is not None else existing.get('number'),
        'branch': branch or existing.get('branch') or '',
        'base': base or existing.get('base') or 'main',
        'state': 'MERGED',
        'substate': None,
        'merge_commit': merge_commit,
        'merge_method': effective_method,
        'after_merge': after_merge,
        'receipts': new_receipts,
        'url': url or existing.get('url', ''),
        'title': title or existing.get('title', ''),
        'repo_dir': str(repo_dir or existing.get('repo_dir') or ''),
        'session': session if session is not None else existing.get('session'),
    }

    alert_kind = after_merge_alert_kind(number)
    if status == 'red':
        failed_receipts = [
            f"{r['databaseId']}-{r.get('attempt', 1)}.json"
            for r in failed if r.get('databaseId') is not None
        ]
        for leaf in new_receipts:
            if leaf not in failed_receipts:
                failed_receipts.append(leaf)
        proposal = build_revert_proposal(
            repo=repo,
            base=base or 'main',
            number=number,
            merge_commit=merge_commit,
            failed_runs=failed,
            receipts=failed_receipts,
            merge_method=effective_method,
        )
        updates['revert_proposal'] = proposal
        updates['reason'] = proposal['reason'] + ' Revert proposal awaits operator approval.'
        alert_errors = [
            f"{r.get('workflowName') or 'CI'}: {r.get('conclusion')} ({r.get('url') or ''})".strip()
            for r in failed
        ] + [
            f"Revert proposal (needs operator approval, NOT executed): {proposal['suggested_command']}",
        ]
        cw.pr_alert(
            repo,
            number,
            {'headRefName': base or 'main', 'url': url or existing.get('url', ''),
             'title': title or existing.get('title', '') or f'#{number}'},
            f'after-merge red on {base or "main"} (revert proposal needs approval)',
            alert_errors,
            session if session is not None else existing.get('session'),
            kind=alert_kind,
            workflow='after-merge',
        )
    elif status == 'green':
        cw.update(lambda alerts: alerts.pop(f"{repo}|{alert_kind}|{base or 'main'}", None))
        updates['revert_proposal'] = None
        updates['reason'] = f"After-merge checks green on {base or 'main'} ({merge_commit[:8]})."
    elif status == 'inconclusive':
        if query_error:
            updates['reason'] = (
                f"After-merge watch inconclusive on {base or 'main'} ({merge_commit[:8]}): "
                f"failed to query workflow runs ({query_error})."
            )
        else:
            non_ok = [
                f"{r.get('workflowName') or 'CI'}: {r.get('conclusion') or 'unknown'}"
                for r in runs if r.get('conclusion') not in _CONFIRMED_SUCCESS
            ]
            detail = ', '.join(non_ok) if non_ok else 'unconfirmed workflow conclusion'
            updates['reason'] = f"After-merge watch inconclusive on {base or 'main'} ({merge_commit[:8]}): {detail}."
    elif status == 'timed_out':
        missing_note = f" Missing declared workflow(s): {', '.join(missing)}." if missing else ''
        updates['reason'] = f"After-merge watch timed out on {base or 'main'} ({merge_commit[:8]}).{missing_note}"
    else:
        updates['reason'] = f"Merged on {base or 'main'} ({merge_commit[:8]}); no after-merge runs observed."

    return record_ship(key, updates)


def _head_matches_remote(repo_dir, branch):
    """True when local HEAD equals origin/<branch> (so resuming does not need another push)."""
    cw = _ci_watch()
    try:
        local_head = cw.git_in(repo_dir, 'rev-parse', 'HEAD')
        remote_head = cw.git_in(repo_dir, 'rev-parse', f'refs/remotes/origin/{branch}')
        return bool(local_head and local_head == remote_head)
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_shepherd(repo_dir, number, repo, branch, base, private, session, *, start_detached=True):
    """Claim a shepherd beat if none is live (AC-07); launch detached shepherd when requested."""
    cw = _ci_watch()
    name = f'{repo_dir or repo}#{number}'
    need_shepherd = []

    def claim(beats):
        if cw.live_shepherd(beats, repo_dir, number, repo) is not None:
            need_shepherd.append(False)
            return
        beats[name] = {
            'repo_dir': str(repo_dir),
            'number': number,
            'repo': repo,
            'branch': branch,
            'base': base,
            'private': private,
            'session': session,
            'at': time.time(),
        }
        need_shepherd.append(True)

    cw.update(claim, 'shepherds.json')
    if need_shepherd[0] and start_detached:
        try:
            detached_args = ['shepherd', str(repo_dir) if repo_dir else '-', number]
            if repo:
                detached_args.extend(['-R', repo])
            cw.detached(*detached_args, session=session)
        except BaseException:
            cw.update(lambda beats: beats.pop(name, None), 'shepherds.json')
            raise
    return need_shepherd[0]


def _clear_preflight_refusals(repo, repo_dir, branch):
    """Remove obsolete PREFLIGHT_REFUSED records for this branch once a PR ships or resumes cleanly."""
    if not branch:
        return
    resolved_dir = str(Path(repo_dir).resolve()) if repo_dir else ''

    def prune_refused(ships):
        for k in [key for key, rec in ships.items()
                  if isinstance(rec, dict) and rec.get('state') == 'PREFLIGHT_REFUSED'
                  and rec.get('branch') == branch
                  and ((repo and rec.get('repo') and rec['repo'].casefold() == repo.casefold())
                       or (resolved_dir and rec.get('repo_dir')
                           and str(Path(rec['repo_dir']).resolve()) == resolved_dir))]:
            ships.pop(k, None)

    _ci_watch().update(prune_refused, SHIPS_FILE)


def _wait_for_terminal(key, repo_dir, number, repo, *, run_shepherd_inline, session, every, limit, sleep):
    """Wait until the PR reaches a terminal state (`MERGED`, `GONE`, `GIVEN_UP`, `PREFLIGHT_REFUSED`)."""
    cw = _ci_watch()
    if run_shepherd_inline:
        final = cw.shepherd(repo_dir, number, session=session, every=every, limit=limit, sleep=sleep,
                            repo=repo, stop_without_auto_merge=False)
        rec = read_ships().get(key) or {}
        if rec.get('state') in TERMINAL_STATES:
            return rec
        mapped = 'MERGED' if final == 'MERGED' else 'GONE' if final in ('GONE', 'CLOSED') else rec.get('state') or 'WAITING'
        if mapped in TERMINAL_STATES:
            return mark_terminal(key, mapped, repo=repo, number=number, repo_dir=repo_dir)
        return record_ship(key, {'state': mapped})
    started = time.monotonic()
    while limit is None or time.monotonic() - started < limit:
        rec = read_ships().get(key) or {}
        if rec.get('state') in TERMINAL_STATES:
            return rec
        beats = cw.read('shepherds.json')
        if cw.live_shepherd(beats, repo_dir, number, repo) is None:
            # The other shepherd exited or died before recording terminal: finish inline cleanly.
            return _wait_for_terminal(key, repo_dir, number, repo, run_shepherd_inline=True,
                                      session=session, every=every, limit=limit, sleep=sleep)
        sleep(every)
    return read_ships().get(key) or {'state': 'WAITING'}


def ship_branch(repo_dir, *, repo=None, pr_number=None, wait=False, body=None,
                invocation_id=None, session=None, every=60, limit=None, sleep=time.sleep):
    """Push, open, or adopt a pull request, persist state in `ships.json`, and follow it (AC-11)."""
    cw = _ci_watch()
    repo_dir = Path(repo_dir).resolve()
    if session is None:
        session = os.environ.get('CLAUDE_CODE_SESSION_ID')
    rerun_mode = _rerun_default(repo_dir)

    if pr_number is not None:
        if not isinstance(pr_number, int) or pr_number <= 0:
            raise ValueError('Pull request number must be a positive integer.')
        resolved_repo = cw.repo_name(repo) if repo is not None else cw.remote_repo(repo_dir)
        if repo is not None and not resolved_repo:
            raise ValueError(f'Invalid repository name: {repo}')
        if not resolved_repo:
            info = json.loads(cw.gh(['repo', 'view', '--json', 'nameWithOwner'], repo_dir))
            resolved_repo = info['nameWithOwner']
        # Only bind the local checkout directory when its origin matches the adopted repository;
        # otherwise track read-only so catch_up() can never push to an unrelated origin.
        local_origin = cw.remote_repo(repo_dir)
        matched_dir = str(repo_dir) if (local_origin and local_origin.casefold() == resolved_repo.casefold()) else ''
        try:
            view = json.loads(cw.gh(
                ['pr', 'view', str(pr_number), '-R', resolved_repo, '--json',
                 'number,url,state,mergeStateStatus,reviewDecision,autoMergeRequest,headRefName,headRefOid,baseRefName,title'],
                matched_dir,
            ))
        except subprocess.CalledProcessError as exc:
            if cw.gone(exc):
                key = ship_key(resolved_repo, pr_number)
                rec = mark_terminal(key, 'GONE', reason='Pull request not found',
                                    repo=resolved_repo, number=pr_number, repo_dir=matched_dir)
                return {**rec, 'status': rec['state'], 'ship_key': key, 'resumed': False}
            raise
        key = ship_key(resolved_repo, pr_number)
        branch = view.get('headRefName') or ''
        base = view.get('baseRefName') or 'main'
        url = view.get('url') or ''
        title = view.get('title') or ''
        existing = read_ships().get(key)
        if view.get('state') == 'MERGED':
            rec = mark_terminal(key, 'MERGED', repo=resolved_repo, number=pr_number,
                                branch=branch, repo_dir=matched_dir)
            return {**rec, 'status': 'MERGED', 'ship_key': key, 'resumed': bool(existing)}
        if view.get('state') != 'OPEN':
            rec = mark_terminal(key, 'GONE', reason=f"Pull request state is {view.get('state')}",
                                repo=resolved_repo, number=pr_number, branch=branch, repo_dir=matched_dir)
            return {**rec, 'status': 'GONE', 'ship_key': key, 'resumed': bool(existing)}
        sub = waiting_substate(view)
        rec = record_ship(key, {
            'repo': resolved_repo,
            'number': pr_number,
            'branch': branch,
            'base': base,
            'owned': existing.get('owned', False) if existing else False,
            'state': 'WAITING',
            'substate': sub,
            'rerun_mode': (_rerun_default(matched_dir) if matched_dir else None) or (existing.get('rerun_mode') if existing else None),
            'url': url,
            'title': title,
            'repo_dir': matched_dir,
            'session': session or (existing.get('session') if existing else None),
            'invocation_id': invocation_id or (existing.get('invocation_id') if existing else None),
        })
        claimed = _ensure_shepherd(matched_dir, pr_number, resolved_repo, branch, base, None,
                                   rec.get('session'), start_detached=not wait)
        if wait:
            rec = _wait_for_terminal(key, matched_dir, pr_number, resolved_repo,
                                     run_shepherd_inline=claimed, session=rec.get('session'),
                                     every=every, limit=limit, sleep=sleep)
        return {**rec, 'status': rec['state'], 'ship_key': key, 'resumed': bool(existing),
                'shepherd': 'started' if claimed else 'attached'}

    # Shipping current branch: check ships.json first so a restarted process resumes without re-pushing (AC-11).
    branch = cw.git_in(repo_dir, 'rev-parse', '--abbrev-ref', 'HEAD')
    if branch == 'HEAD':
        raise ValueError('Work on a branch: detached HEAD cannot open a pull request.')
    hint_repo = cw.repo_name(repo) if repo is not None else cw.remote_repo(repo_dir)
    if repo is not None and not hint_repo:
        raise ValueError(f'Invalid repository name: {repo}')
    existing_key, existing = find_ship(repo=hint_repo, branch=branch, repo_dir=repo_dir, active_only=True)
    if existing and existing.get('number') and _head_matches_remote(repo_dir, branch):
        rec_repo = existing.get('repo') or hint_repo
        rec_num = int(existing['number'])
        try:
            view = json.loads(cw.gh(
                ['pr', 'view', str(rec_num), '-R', rec_repo, '--json',
                 'number,url,state,mergeStateStatus,reviewDecision,autoMergeRequest,headRefName,headRefOid,baseRefName,title'],
                repo_dir,
            ))
        except subprocess.CalledProcessError as exc:
            if cw.gone(exc):
                mark_terminal(existing_key, 'GONE', reason='Pull request not found',
                              repo=rec_repo, number=rec_num, branch=branch, repo_dir=repo_dir)
                view = None
            else:
                raise
        if view and view.get('state') == 'MERGED':
            rec = mark_terminal(existing_key, 'MERGED', repo=rec_repo, number=rec_num,
                                branch=branch, repo_dir=repo_dir)
            return {**rec, 'status': 'MERGED', 'ship_key': existing_key, 'resumed': True, 'shepherd': 'done'}
        if view and view.get('state') == 'OPEN':
            sub = waiting_substate(view)
            _clear_preflight_refusals(rec_repo, repo_dir, branch)
            # Keep RED/FIXING if already flagged, else refresh WAITING substate.
            next_state = existing.get('state') if existing.get('state') in ('RED', 'FIXING') else 'WAITING'
            rec = record_ship(existing_key, {
                'repo': rec_repo,
                'number': rec_num,
                'branch': branch,
                'base': view.get('baseRefName') or existing.get('base') or 'main',
                'state': next_state,
                'substate': None if next_state in ('RED', 'FIXING') else sub,
                'url': view.get('url') or existing.get('url', ''),
                'title': view.get('title') or existing.get('title', ''),
                'repo_dir': str(repo_dir),
                'session': session or existing.get('session'),
                'invocation_id': invocation_id or existing.get('invocation_id'),
            })
            claimed = _ensure_shepherd(repo_dir, rec_num, rec_repo, branch, rec['base'], None,
                                       rec.get('session'), start_detached=not wait)
            if wait:
                rec = _wait_for_terminal(existing_key, repo_dir, rec_num, rec_repo,
                                         run_shepherd_inline=claimed, session=rec.get('session'),
                                         every=every, limit=limit, sleep=sleep)
            return {**rec, 'status': rec['state'], 'ship_key': existing_key, 'resumed': True,
                    'shepherd': 'started' if claimed else 'attached'}

    # Fresh ship (or new local commits pushed to an existing branch): run full preflight + push + PR via ci_watch.
    try:
        pr_res = cw.pull_request(repo_dir, body=body, repo=repo, start_shepherd=not wait)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith('Preflight refused'):
            key = ship_key(hint_repo, None, repo_dir=repo_dir, branch=branch)
            rec = record_ship(key, {
                'repo': hint_repo,
                'number': None,
                'branch': branch,
                'owned': True,
                'state': 'PREFLIGHT_REFUSED',
                'substate': None,
                'reason': msg,
                'repo_dir': str(repo_dir),
                'session': session,
                'invocation_id': invocation_id,
            })
            return {**rec, 'status': 'PREFLIGHT_REFUSED', 'ship_key': key, 'resumed': False}
        raise

    resolved_repo = pr_res.get('repo') or hint_repo
    number = int(pr_res['number'])
    key = ship_key(resolved_repo, number, repo_dir=repo_dir)
    pr_state = pr_res.get('state') or ''
    sub = 'approval' if pr_state in (
        'UNPROTECTED_AWAITING_INTEGRATION', 'PROTECTION_UNCONFIRMED', 'AUTO_MERGE_DISABLED_AWAITING_INTEGRATION',
    ) else ('behind' if pr_state == 'BEHIND' else 'running')
    _clear_preflight_refusals(resolved_repo, repo_dir, branch)
    rec = record_ship(key, {
        'repo': resolved_repo,
        'number': number,
        'branch': branch,
        'base': pr_res.get('base') or 'main',
        'owned': True,
        'state': 'OPENED' if not wait else 'WAITING',
        'substate': sub,
        'rerun_mode': rerun_mode,
        'url': pr_res.get('url', ''),
        'reason': pr_state if sub == 'approval' else '',
        'repo_dir': str(repo_dir),
        'session': session,
        'invocation_id': invocation_id,
    })
    if wait:
        claimed = pr_res.get('shepherd') == 'started' or sub == 'approval'
        rec = _wait_for_terminal(key, repo_dir, number, resolved_repo,
                                 run_shepherd_inline=claimed, session=session,
                                 every=every, limit=limit, sleep=sleep)
    return {
        **rec,
        'status': rec['state'],
        'ship_key': key,
        'resumed': False,
        'preflight': pr_res.get('preflight'),
        'sandbox_probe': pr_res.get('sandbox_probe'),
        'shepherd': pr_res.get('shepherd'),
    }


def inspect_flow(directory):
    """Read one saved `/ship` flow custody directory and merge live `ships.json` status."""
    from .native_agent import read_json
    path = Path(directory).resolve()
    state = read_json(path / SHIP_FLOW_FILE, 1024 * 1024)
    if state.get('schema') != SHIP_FLOW_SCHEMA:
        raise ValueError('Unsupported ship flow schema.')
    key = state.get('ship_key')
    live = read_ships().get(key) if key else None
    if isinstance(live, dict):
        return {**state, 'live': live, 'state': live.get('state', state.get('state')),
                'status': live.get('state', state.get('status')),
                'substate': live.get('substate'), 'class': live.get('class'),
                'merge_commit': live.get('merge_commit'),
                'after_merge': live.get('after_merge'),
                'revert_proposal': live.get('revert_proposal'),
                'fix_proposal': live.get('fix_proposal'),
                'review_proposal': live.get('review_proposal'),
                'diagnosis': live.get('diagnosis'),
                'backlog_items': live.get('backlog_items') or [],
                'round': live.get('round', 0),
                'rounds': live.get('rounds', 3),
                'receipts': live.get('receipts') or [], 'reason': live.get('reason') or state.get('reason', '')}
    return state


def run_flow(directory, root, *, repo=None, pr_number=None, wait=False, body=None,
             resume=False, invocation_id=None, session=None):
    """Execute or resume a TUI `/ship` flow carrying `invocation_id` through `flow_invocation.record` (AC-20)."""
    from compute_plane.native_journal import regular, save_json
    from . import flow_invocation
    from .native_agent import read_json

    directory = regular(Path(directory)).resolve()
    root = Path(root).resolve()
    if directory.is_relative_to(root):
        raise ValueError('Ship flow custody must be outside the project.')

    if resume:
        saved = read_json(directory / SHIP_FLOW_FILE, 1024 * 1024)
        if saved.get('schema') != SHIP_FLOW_SCHEMA or Path(saved['root']).resolve() != root:
            raise ValueError('Saved ship flow does not match this project.')
        repo = repo or saved.get('repo') or None
        pr_number = pr_number if pr_number is not None else (saved.get('number') or saved.get('pr'))
        wait = wait or bool(saved.get('wait'))
        body = body or saved.get('body') or None
    else:
        directory.mkdir(parents=True, exist_ok=True)
        save_json(directory / SHIP_FLOW_FILE, {
            'schema': SHIP_FLOW_SCHEMA,
            'directory': str(directory),
            'root': str(root),
            'repo': repo or '',
            'pr': pr_number,
            'wait': bool(wait),
            'body': body or '',
            'status': 'RUNNING',
            'state': 'RUNNING',
        })

    def action():
        outcome = ship_branch(root, repo=repo, pr_number=pr_number, wait=wait, body=body,
                              invocation_id=invocation_id, session=session)
        final_state = outcome.get('state') or outcome.get('status') or 'OPENED'
        payload = {
            'schema': SHIP_FLOW_SCHEMA,
            'directory': str(directory),
            'root': str(root),
            'repo': outcome.get('repo') or repo or '',
            'pr': pr_number,
            'number': outcome.get('number'),
            'branch': outcome.get('branch') or '',
            'url': outcome.get('url') or '',
            'wait': bool(wait),
            'body': body or '',
            'ship_key': outcome.get('ship_key'),
            'status': final_state,
            'state': final_state,
            'substate': outcome.get('substate'),
            'class': outcome.get('class'),
            'reason': outcome.get('reason') or '',
            'resumed': bool(outcome.get('resumed')),
            'receipts': list(outcome.get('receipts') or []),
        }
        save_json(directory / SHIP_FLOW_FILE, payload)
        return payload

    return flow_invocation.record(directory, invocation_id, 'ship', SHIP_FLOW_FILE, action)


def render(result):
    """Human-readable summary of a Ship result or flow view."""
    if not isinstance(result, dict):
        return str(result)
    state = result.get('state') or result.get('status') or 'UNKNOWN'
    sub = result.get('substate')
    triage_cls = result.get('class')
    tag = f'{state} ({sub})' if sub else (f'{state} ({triage_cls})' if triage_cls else state)
    subject = f"{result.get('repo') or '(repo)'}#{result['number']}" if result.get('number') else (
        f"{result.get('repo') or result.get('root') or '(repo)'} ({result.get('branch') or 'HEAD'})"
    )
    lines = [f'Ship {tag}: {subject}']
    if result.get('url'):
        lines.append(f"URL: {result['url']}")
    if result.get('reason'):
        lines.append(f"Reason: {result['reason']}")
    after = result.get('after_merge')
    if isinstance(after, dict):
        lines.append(
            f"After-merge ({after.get('base') or 'main'} @ {(after.get('merge_commit') or '')[:8]}): "
            f"{after.get('status', 'unknown')} · deployed={bool(after.get('deployed'))}"
        )
    proposal = result.get('revert_proposal')
    if isinstance(proposal, dict):
        lines.append(
            f"Revert proposal ({proposal.get('status', 'NEEDS_OPERATOR_APPROVAL')}): "
            f"{proposal.get('suggested_command', '')}"
        )
    fix_prop = result.get('fix_proposal')
    if isinstance(fix_prop, dict):
        lines.append(
            f"Fix candidate ({fix_prop.get('status', 'NEEDS_PUSH_APPROVAL')}, "
            f"{(fix_prop.get('candidate_commit') or '')[:8]}, {fix_prop.get('target_action', '')}): "
            f"{fix_prop.get('suggested_command', '')}"
        )
    rev_prop = result.get('review_proposal')
    if isinstance(rev_prop, dict):
        commit_tag = f", {(rev_prop.get('candidate_commit') or '')[:8]}" if rev_prop.get('candidate_commit') else ''
        lines.append(
            f"Review proposal ({rev_prop.get('status', 'NEEDS_REVIEW_APPROVAL')}, "
            f"thread {rev_prop.get('thread_id')}{commit_tag}, {rev_prop.get('target_action', '')}): "
            f"{rev_prop.get('suggested_command', '')}"
        )
    if result.get('backlog_items'):
        lines.append('Backlog items: ' + ', '.join(str(x) for x in result['backlog_items']))
    if result.get('receipts'):
        lines.append('Receipts: ' + ', '.join(result['receipts']))
    if result.get('invocation_id'):
        lines.append(f"Invocation: {result['invocation_id']}")
    return '\n'.join(lines)


def format_status(records=None):
    """One compact summary line per tracked Ship PR for `tare ship status`."""
    rows = list_ships() if records is None else records
    if not rows:
        return 'Ship: no tracked pull requests.'
    lines = []
    for key, rec in rows:
        state = rec.get('state', 'UNKNOWN')
        after = rec.get('after_merge') if isinstance(rec.get('after_merge'), dict) else None
        detail = rec.get('substate') or rec.get('class') or (f"after-merge:{after['status']}" if after and after.get('status') else '')
        tag = f'{state}/{detail}' if detail else state
        num = f"#{rec['number']}" if rec.get('number') is not None else '(no PR)'
        repo = rec.get('repo') or rec.get('repo_dir') or key
        branch = rec.get('branch') or ''
        receipts = len(rec.get('receipts') or [])
        line = f'- [{tag}] {repo} {num}' + (f' ({branch})' if branch else '')
        if has_pending_fix_proposal(rec):
            line += ' · FIX PROPOSAL (needs push approval)'
        if has_pending_review_proposal(rec):
            line += ' · REVIEW PROPOSAL (needs approval)'
        if has_pending_revert_proposal(rec):
            line += ' · REVERT PROPOSAL (needs operator approval)'
        if receipts:
            line += f' · {receipts} receipt(s)'
        if rec.get('url'):
            line += f" · {rec['url']}"
        if rec.get('reason'):
            line += f" — {rec['reason']}"
        lines.append(line)
    return '\n'.join(lines)


def _exit_code_for(state, *, wait):
    if state == 'PREFLIGHT_REFUSED':
        return 2
    if wait:
        return 0 if state == 'MERGED' else 1
    return 0 if state in ('OPENED', 'WAITING', 'MERGED') else 1


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    _ci_watch().forget_pushing_worktree()
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] == 'status':
        sp = argparse.ArgumentParser(prog='tare ship status', description='Every pull request Ship follows, with its state.')
        sp.add_argument('--json', action='store_true', dest='as_json', help='emit JSON records')
        sargs = sp.parse_args(argv[1:])
        rows = list_ships()
        if sargs.as_json:
            print(json.dumps([{'key': k, **rec} for k, rec in rows], indent=2, ensure_ascii=False))
        else:
            print(format_status(rows))
        return 0

    if argv and argv[0] == 'after-merge':
        ap = argparse.ArgumentParser(
            prog='tare ship after-merge',
            description='Watch the merge commit runs and declared [after_merge].watch workflows (SPEC-OS-SHIP-001 AC-18/AC-19).',
        )
        ap.add_argument('--repo-dir', type=Path, default=Path.cwd())
        ap.add_argument('-R', '--repo', help='GitHub repository as OWNER/REPO')
        ap.add_argument('--pr', type=int, required=True, help='Merged pull request number')
        ap.add_argument('--merge-commit', help='Explicit merge commit SHA (default: read from GitHub PR)')
        ap.add_argument('--limit', type=float, default=1800, help='Maximum seconds to watch')
        ap.add_argument('--format', choices=('text', 'json'), default='text')
        aargs = ap.parse_args(argv[1:])
        try:
            cw = _ci_watch()
            repo_dir = aargs.repo_dir.resolve()
            resolved_repo = cw.repo_name(aargs.repo) if aargs.repo else None
            if not resolved_repo:
                resolved_repo = cw.remote_repo(repo_dir) or json.loads(
                    cw.gh(['repo', 'view', '--json', 'nameWithOwner'], repo_dir)
                )['nameWithOwner']
            view = json.loads(cw.gh(
                ['pr', 'view', str(aargs.pr), '-R', resolved_repo, '--json',
                 'state,mergeCommit,autoMergeRequest,baseRefName,headRefName,url,title'],
                repo_dir,
            ))
            sha = aargs.merge_commit or _extract_merge_commit(view)
            if not sha:
                raise ValueError(f'Pull request #{aargs.pr} in {resolved_repo} has no mergeCommit yet (state={view.get("state")}).')
            matched_dir = repo_dir if (cw.remote_repo(repo_dir) or '').casefold() == resolved_repo.casefold() else ''
            method = (view.get('autoMergeRequest') or {}).get('mergeMethod')
            rec = watch_after_merge(
                matched_dir, resolved_repo, aargs.pr, sha,
                base=view.get('baseRefName') or 'main',
                limit=aargs.limit,
                url=view.get('url', ''),
                title=view.get('title', ''),
                branch=view.get('headRefName', ''),
                merge_method=method,
            )
            if aargs.format == 'json':
                print(json.dumps(rec, ensure_ascii=False))
            else:
                print(render(rec))
            am_status = (rec.get('after_merge') or {}).get('status')
            return 0 if am_status in ('green', 'no_runs') else 1
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, 'stderr', '') or ''
            msg = f'{exc} {detail}'.strip()
            if aargs.format == 'json':
                print(json.dumps({'status': 'ERROR', 'error': msg}, ensure_ascii=False))
            else:
                print(f'tare ship after-merge: {msg}', file=sys.stderr)
            return 1

    if argv and argv[0] in ('fix', 'rerun', 'approve-fix', 'reject-fix'):
        subcmd = argv[0]
        sf = _ship_fix()
        fp = argparse.ArgumentParser(
            prog=f'tare ship {subcmd}',
            description='Ship Phase 2 diagnosis, rerun, and proposal-first fix loop (SPEC-OS-SHIP-001 AC-13 to AC-16).',
        )
        fp.add_argument('--repo-dir', type=Path, default=Path.cwd())
        fp.add_argument('-R', '--repo', help='GitHub repository as OWNER/REPO')
        fp.add_argument('--pr', type=int, required=True, help='Tracked pull request number')
        if subcmd == 'rerun':
            fp.add_argument('--mode', choices=('strict', 'merge_then_fix'), help='Diagnostic rerun mode (AC-13)')
            fp.add_argument('--decided-by', choices=('coordinator', 'jev', 'operator'), default='operator')
            fp.add_argument('--run-id', help='Explicit failed run id (default: latest triage receipt)')
            fp.add_argument('--attempt', type=int, help='Explicit attempt number')
            fp.add_argument('--restore-auto-merge', action='store_true', help='Restore auto-merge paused by strict rerun')
        elif subcmd == 'fix':
            fp.add_argument('--max-rounds', type=int, help='Override bounded fix round ceiling')
        elif subcmd == 'reject-fix':
            fp.add_argument('--reason', default='', help='Optional rejection reason')
        fp.add_argument('--format', choices=('text', 'json'), default='text')
        fargs = fp.parse_args(argv[1:])
        try:
            rdir = fargs.repo_dir.resolve()
            if subcmd == 'rerun':
                if fargs.restore_auto_merge:
                    res = sf.restore_strict_auto_merge(rdir, repo=fargs.repo, pr_number=fargs.pr)
                else:
                    res = sf.request_diagnostic_rerun(
                        rdir, repo=fargs.repo, pr_number=fargs.pr, mode=fargs.mode,
                        decided_by=fargs.decided_by, run_id=fargs.run_id, attempt=fargs.attempt,
                    )
            elif subcmd == 'fix':
                res = sf.propose_fix(rdir, repo=fargs.repo, pr_number=fargs.pr, max_rounds=fargs.max_rounds)
            elif subcmd == 'approve-fix':
                res = sf.approve_fix(rdir, repo=fargs.repo, pr_number=fargs.pr)
            else:
                res = sf.reject_fix(rdir, repo=fargs.repo, pr_number=fargs.pr, reason=fargs.reason)
            if fargs.format == 'json':
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(render(res.get('record') or res))
            ok_statuses = {
                'RERUN_STARTED', 'AUTO_MERGE_RESTORED', 'NEEDS_PUSH_APPROVAL',
                'PUSHED', 'STACKED_PR_OPENED', 'FIX_REJECTED',
                'FLAKY_BACKLOG_LINKED', 'BASE_RED_DEFERRED', 'REMOTE_MOVED_RETRIAGED',
            }
            return 0 if res.get('status') in ok_statuses else 1
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, 'stderr', '') or ''
            msg = f'{exc} {detail}'.strip()
            if fargs.format == 'json':
                print(json.dumps({'status': 'ERROR', 'error': msg}, ensure_ascii=False))
            else:
                print(f'tare ship {subcmd}: {msg}', file=sys.stderr)
            return 1

    if argv and argv[0] == 'chain':
        from . import ship_chain
        return ship_chain.main(argv[1:])

    if argv and argv[0] in ('review', 'approve-review', 'reject-review'):
        subcmd = argv[0]
        sr = _ship_review()
        rp = argparse.ArgumentParser(
            prog=f'tare ship {subcmd}',
            description='Ship Phase 2 proposal-first pull request review loop (SPEC-OS-SHIP-001 AC-17).',
        )
        rp.add_argument('--repo-dir', type=Path, default=Path.cwd())
        rp.add_argument('-R', '--repo', help='GitHub repository as OWNER/REPO')
        rp.add_argument('--pr', type=int, required=True, help='Tracked pull request number')
        if subcmd == 'review':
            rp.add_argument('--thread-id', type=int, help='Specific inline review thread root comment id')
            rp.add_argument('--max-rounds', type=int, help='Override bounded review round ceiling per thread')
        elif subcmd == 'reject-review':
            rp.add_argument('--reason', default='', help='Optional rejection reason')
        rp.add_argument('--format', choices=('text', 'json'), default='text')
        rargs = rp.parse_args(argv[1:])
        try:
            rdir = rargs.repo_dir.resolve()
            if subcmd == 'review':
                res = sr.propose_review_response(
                    rdir, repo=rargs.repo, pr_number=rargs.pr,
                    thread_id=rargs.thread_id, max_rounds=rargs.max_rounds,
                )
            elif subcmd == 'approve-review':
                res = sr.approve_review_response(rdir, repo=rargs.repo, pr_number=rargs.pr)
            else:
                res = sr.reject_review_response(rdir, repo=rargs.repo, pr_number=rargs.pr, reason=rargs.reason)
            if rargs.format == 'json':
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(render(res.get('record') or res))
            ok_statuses = {
                'NO_ACTIONABLE_COMMENTS', 'NEEDS_REVIEW_APPROVAL',
                'REVIEW_REPLIED', 'REVIEW_REJECTED', 'REMOTE_MOVED_RETRIAGED',
            }
            return 0 if res.get('status') in ok_statuses else 1
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, 'stderr', '') or ''
            msg = f'{exc} {detail}'.strip()
            if rargs.format == 'json':
                print(json.dumps({'status': 'ERROR', 'error': msg}, ensure_ascii=False))
            else:
                print(f'tare ship {subcmd}: {msg}', file=sys.stderr)
            return 1

    parser = argparse.ArgumentParser(
        prog='tare ship',
        description='Push, open or adopt a pull request, persist state in ships.json, and follow it (SPEC-OS-SHIP-001).',
    )
    parser.add_argument('--repo-dir', type=Path, default=Path.cwd())
    parser.add_argument('-R', '--repo', help='GitHub repository as OWNER/REPO (default: read from origin/GitHub)')
    parser.add_argument('--pr', type=int, help='Adopt an existing pull request number without pushing')
    parser.add_argument('--wait', action='store_true', help='Wait until MERGED, GONE, GIVEN_UP, or PREFLIGHT_REFUSED')
    parser.add_argument('--body', help='Pull request description (default: commits)')
    parser.add_argument('--ship', type=Path, help='Flow custody directory (used by TUI /ship flow)')
    parser.add_argument('--resume', action='store_true', help='Resume a saved /ship flow custody directory')
    parser.add_argument('--invocation-id', help='TUI flow invocation id (32 hex chars, AC-20)')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)

    try:
        if args.ship is not None:
            root = args.repo_dir.resolve()
            if args.resume and not args.repo_dir:
                root = Path.cwd().resolve()
            result = run_flow(
                args.ship, root, repo=args.repo, pr_number=args.pr, wait=args.wait,
                body=args.body, resume=args.resume, invocation_id=args.invocation_id,
            )
        else:
            result = ship_branch(
                args.repo_dir.resolve(), repo=args.repo, pr_number=args.pr, wait=args.wait,
                body=args.body, invocation_id=args.invocation_id,
            )
        if args.format == 'json':
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(render(result))
        return _exit_code_for(result.get('state') or result.get('status'), wait=args.wait)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, 'stderr', '') or ''
        message = f'{exc} {detail}'.strip()
        if args.format == 'json':
            print(json.dumps({'status': 'ERROR', 'state': 'ERROR', 'error': message,
                              'invocation_id': args.invocation_id}, ensure_ascii=False))
        else:
            print(f'tare ship: {message}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
