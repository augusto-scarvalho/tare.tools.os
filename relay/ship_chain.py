"""Cross-repository Ship chains (`ship-chained-repos-20261104`, SPEC-OS-SHIP-001).

Coordinates an ordered, acyclic chain of repository pull requests (for example:
`tare.tools.kernel` PR -> wait until MERGED -> pin exact `merge_commit_sha` in
`tare.tools.os` via `bump_satellite.py` -> open/follow downstream `tare.tools.os` PR).

Safety and idempotency invariants:
- Strictly acyclic validated plan (`tare.tools/ship-chain/1`, <= 8 steps); cycles, unknown
  dependencies, duplicate IDs, and path-traversal satellite names fail closed.
- Downstream steps never advance until every upstream step in `depends_on` is `MERGED` with
  a verified 40-hex `merge_commit_sha`; any upstream `GONE` / `GIVEN_UP` / `PREFLIGHT_REFUSED`
  halts downstream steps as `BLOCKED_UPSTREAM_FAILED`.
- State persists atomically in `ship-chains.json` beside `ships.json` under `ci_watch.update()`
  so restarting `advance` never bumps, pushes, or opens a step's PR twice.
- Read-only `verify_chain()` inspects live PR merge commits and downstream submodule pins
  without mutating any repository or GitHub state.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable

SHIP_CHAIN_SCHEMA = 'tare.tools/ship-chain/1'
SHIP_CHAIN_VERIFY_SCHEMA = 'tare.tools/ship-chain-verify/1'
SHIP_CHAINS_FILE = 'ship-chains.json'
MAX_CHAIN_STEPS = 8

_STEP_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,47}$')
_CHAIN_ID_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$')
_SAT_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_SHA40_RE = re.compile(r'^[0-9a-f]{40}$')

STEP_STATES = frozenset({
    'PENDING',
    'READY',
    'BUMPING',
    'WAITING',
    'MERGED',
    'BLOCKED_UPSTREAM_FAILED',
    'PREFLIGHT_REFUSED',
    'GONE',
    'GIVEN_UP',
    'FAILED',
})
UPSTREAM_FAILURE_STATES = frozenset({'GONE', 'GIVEN_UP', 'PREFLIGHT_REFUSED', 'FAILED', 'BLOCKED_UPSTREAM_FAILED'})


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _ci_watch():
    from . import ci_watch
    return ci_watch


def _ship_state():
    from . import ship_state
    return ship_state


def validate_chain_plan(raw: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed validation and topological ordering of a `tare.tools/ship-chain/1` plan."""
    if not isinstance(raw, dict):
        raise ValueError('SHIP_CHAIN_INVALID: plan must be a JSON object.')
    schema = raw.get('schema', SHIP_CHAIN_SCHEMA)
    if schema != SHIP_CHAIN_SCHEMA:
        raise ValueError(f'SHIP_CHAIN_INVALID: schema must be {SHIP_CHAIN_SCHEMA!r}.')
    chain_id = raw.get('chain_id')
    if not isinstance(chain_id, str) or not _CHAIN_ID_RE.fullmatch(chain_id):
        raise ValueError('SHIP_CHAIN_INVALID: chain_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}.')
    raw_steps = raw.get('steps')
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= MAX_CHAIN_STEPS):
        raise ValueError(f'SHIP_CHAIN_INVALID: steps must contain 1..{MAX_CHAIN_STEPS} items.')

    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise ValueError(f'SHIP_CHAIN_INVALID: steps[{idx}] must be an object.')
        sid = item.get('id')
        if not isinstance(sid, str) or not _STEP_ID_RE.fullmatch(sid):
            raise ValueError(f'SHIP_CHAIN_INVALID: invalid step id {sid!r}.')
        if sid in by_id:
            raise ValueError(f'SHIP_CHAIN_DUPLICATE_STEP: duplicate step id {sid!r}.')
        repo_dir = item.get('repo_dir')
        if not isinstance(repo_dir, str) or not repo_dir.strip():
            raise ValueError(f'SHIP_CHAIN_INVALID: step {sid!r} requires non-empty repo_dir.')
        repo_slug = item.get('repo')
        if repo_slug is not None and (not isinstance(repo_slug, str) or '/' not in repo_slug or len(repo_slug) > 160):
            raise ValueError(f'SHIP_CHAIN_INVALID: step {sid!r} has invalid repo {repo_slug!r}.')
        pr_num = item.get('pr')
        if pr_num is not None and (type(pr_num) is not int or pr_num < 1):
            raise ValueError(f'SHIP_CHAIN_INVALID: step {sid!r} pr must be positive int or null.')
        deps = item.get('depends_on') or []
        if not isinstance(deps, list) or not all(isinstance(d, str) and _STEP_ID_RE.fullmatch(d) for d in deps):
            raise ValueError(f'SHIP_CHAIN_INVALID: step {sid!r} depends_on must be a list of step IDs.')
        if sid in deps:
            raise ValueError(f'SHIP_CHAIN_CYCLE: step {sid!r} cannot depend on itself.')
        bump = item.get('satellite_bump')
        norm_bump = None
        if bump is not None:
            if not isinstance(bump, dict):
                raise ValueError(f'SHIP_CHAIN_INVALID: step {sid!r} satellite_bump must be an object.')
            sat_name = bump.get('satellite')
            from_step = bump.get('from_step')
            if not isinstance(sat_name, str) or not _SAT_NAME_RE.fullmatch(sat_name) or '..' in sat_name:
                raise ValueError(f'SHIP_CHAIN_INVALID: invalid satellite name {sat_name!r} in step {sid!r}.')
            if not isinstance(from_step, str) or from_step not in deps:
                raise ValueError(
                    f'SHIP_CHAIN_INVALID: step {sid!r} satellite_bump.from_step {from_step!r} '
                    f'must be listed in depends_on.'
                )
            norm_bump = {'satellite': sat_name, 'from_step': from_step}
        body = item.get('body')
        if body is not None and not isinstance(body, str):
            raise ValueError(f'SHIP_CHAIN_INVALID: step {sid!r} body must be string or null.')
        norm_step = {
            'id': sid,
            'repo_dir': repo_dir.strip(),
            'repo': repo_slug.strip() if isinstance(repo_slug, str) else None,
            'pr': pr_num,
            'depends_on': list(dict.fromkeys(deps)),
            'satellite_bump': norm_bump,
            'body': body,
        }
        by_id[sid] = norm_step
        order.append(sid)

    # Validate dependency existence and topological order (Kahn's algorithm; cycles fail closed).
    for sid, step in by_id.items():
        for dep in step['depends_on']:
            if dep not in by_id:
                raise ValueError(f'SHIP_CHAIN_UNKNOWN_DEPENDENCY: step {sid!r} depends on unknown step {dep!r}.')

    in_deg = {sid: len(by_id[sid]['depends_on']) for sid in order}
    ready = [sid for sid in order if in_deg[sid] == 0]
    topo: list[str] = []
    while ready:
        cur = ready.pop(0)
        topo.append(cur)
        for sid in order:
            if cur in by_id[sid]['depends_on']:
                in_deg[sid] -= 1
                if in_deg[sid] == 0:
                    ready.append(sid)
    if len(topo) != len(order):
        raise ValueError('SHIP_CHAIN_CYCLE: dependency cycle detected in ship chain plan.')

    return {
        'schema': SHIP_CHAIN_SCHEMA,
        'chain_id': chain_id,
        'description': str(raw.get('description') or '').strip()[:300],
        'steps': [by_id[sid] for sid in topo],
    }


def read_chains() -> dict[str, dict[str, Any]]:
    data = _ci_watch().read(SHIP_CHAINS_FILE)
    return data if isinstance(data, dict) else {}


def get_chain(chain_id: str) -> dict[str, Any] | None:
    return read_chains().get(chain_id)


def create_chain(plan: dict[str, Any], *, overwrite: bool = False) -> dict[str, Any]:
    """Validate and atomically persist a new ship chain record in `ship-chains.json`."""
    validated = validate_chain_plan(plan)
    cid = validated['chain_id']
    now = _now_iso()
    record: dict[str, Any] = {
        'schema': SHIP_CHAIN_SCHEMA,
        'chain_id': cid,
        'description': validated['description'],
        'created_at': now,
        'updated_at': now,
        'status': 'ACTIVE',
        'steps': [
            {
                **step,
                'state': 'READY' if not step['depends_on'] else 'PENDING',
                'pr_number': step['pr'],
                'pr_url': None,
                'merge_commit_sha': None,
                'bumped_sha': None,
                'last_error': None,
                'updated_at': now,
            }
            for step in validated['steps']
        ],
    }

    def _mutate(store: dict[str, Any]) -> None:
        if cid in store and not overwrite:
            raise ValueError(f'SHIP_CHAIN_ALREADY_EXISTS: chain {cid!r} already exists.')
        store[cid] = deepcopy(record)

    _ci_watch().update(_mutate, SHIP_CHAINS_FILE)
    return record


def _default_query_pr(repo_dir: Path, repo: str | None, pr_number: int) -> dict[str, Any]:
    """Read-only `gh pr view` probe returning normalized state, url, and mergeCommit SHA."""
    cw = _ci_watch()
    args = ['pr', 'view', str(int(pr_number)), '--json', 'number,state,url,mergedAt,mergeCommit,headRefOid']
    if repo:
        args.extend(['-R', repo])
    raw = cw.gh(args, str(repo_dir))
    data = json.loads(raw)
    mc = data.get('mergeCommit') if isinstance(data.get('mergeCommit'), dict) else {}
    return {
        'number': int(data.get('number') or pr_number),
        'state': str(data.get('state') or '').upper(),
        'url': data.get('url'),
        'merged_at': data.get('mergedAt'),
        'merge_commit_sha': mc.get('oid'),
        'head_sha': data.get('headRefOid'),
    }


def _default_read_submodule_sha(
    repo_dir: Path,
    satellite: str,
    *,
    ref: str | None = None,
    repo: str | None = None,
) -> str | None:
    """Read-only lookup of the pinned commit SHA for `satellites/<satellite>` at exact `ref` (merge commit)."""
    if not isinstance(ref, str) or not _SHA40_RE.fullmatch(ref):
        return None
    proc = subprocess.run(
        ['git', 'ls-tree', ref, f'satellites/{satellite}'],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=15,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        parts = proc.stdout.strip().split()
        # Format: "160000 commit <40-hex>\tsatellites/<name>"
        if len(parts) >= 3 and _SHA40_RE.fullmatch(parts[2]):
            return parts[2]
    # Fallback to GitHub Contents API at the exact merge commit ref if not fetched locally.
    if repo:
        try:
            raw = _ci_watch().gh(
                ['api', f'repos/{repo}/contents/satellites/{satellite}?ref={ref}', '--jq', '.sha'],
                str(repo_dir),
            ).strip()
            if _SHA40_RE.fullmatch(raw):
                return raw
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def _default_apply_bump(repo_dir: Path, satellite: str, target_sha: str) -> str:
    """Run `scripts/ops/bump_satellite.py bump <satellite> --ref <target_sha> --commit` and verify HEAD pin."""
    if not _SHA40_RE.fullmatch(target_sha):
        raise ValueError(f'SHIP_CHAIN_INVALID_SHA: expected 40-hex commit SHA, got {target_sha!r}.')
    script = repo_dir / 'scripts' / 'ops' / 'bump_satellite.py'
    if not script.is_file():
        raise ValueError(f'SHIP_CHAIN_BUMP_SCRIPT_MISSING: {script} not found.')
    proc = subprocess.run(
        [sys.executable, str(script), 'bump', satellite, '--ref', target_sha, '--commit'],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=180,
    )
    if proc.returncode != 0:
        raise ValueError(f'SHIP_CHAIN_BUMP_FAILED: {proc.stderr.strip() or proc.stdout.strip()}')
    # Verify committed gitlink at HEAD matches target_sha fail-closed!
    chk = subprocess.run(
        ['git', 'rev-parse', f'HEAD:satellites/{satellite}'],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=15,
    )
    actual = chk.stdout.strip() if chk.returncode == 0 else None
    if actual != target_sha:
        raise ValueError(f'SHIP_CHAIN_BUMP_SHA_MISMATCH: expected {target_sha}, committed {actual!r}.')
    return actual


def _default_ship_step(repo_dir: Path, repo: str | None, pr_number: int | None, body: str | None) -> dict[str, Any]:
    return _ship_state().ship_branch(repo_dir, repo=repo, pr_number=pr_number, wait=False, body=body)


def _compute_chain_status(steps: list[dict[str, Any]]) -> str:
    states = [s['state'] for s in steps]
    if all(st == 'MERGED' for st in states):
        return 'COMPLETED'
    if any(st in UPSTREAM_FAILURE_STATES for st in states):
        return 'BLOCKED'
    if any(st == 'WAITING' for st in states):
        return 'WAITING'
    return 'ACTIVE'


def _persist_chain_now(chain_id: str, chain: dict[str, Any]) -> None:
    chain['status'] = _compute_chain_status(chain['steps'])
    chain['updated_at'] = _now_iso()

    def _save(store: dict[str, Any]) -> None:
        store[chain_id] = deepcopy(chain)

    _ci_watch().update(_save, SHIP_CHAINS_FILE)


def _ship_record_terminal(repo: str | None, repo_dir: Path, pr_number: int) -> tuple[str, str] | None:
    """Check local `ships.json` for terminal failure states (`GIVEN_UP`, `PREFLIGHT_REFUSED`, `GONE`)."""
    ss = _ship_state()
    ships = ss.read_ships()
    if not ships:
        return None
    candidates = []
    if repo:
        candidates.append(ss.ship_key(repo, pr_number))
    candidates.append(ss.ship_key(str(repo_dir), pr_number))
    for key in candidates:
        rec = ships.get(key)
        if isinstance(rec, dict):
            st = str(rec.get('state') or '').upper()
            if st in ('GIVEN_UP', 'PREFLIGHT_REFUSED', 'GONE'):
                return st, str(rec.get('reason') or rec.get('error') or f'Ship marked PR #{pr_number} as {st}.')
    return None


def advance_chain(
    chain_id: str,
    *,
    dry_run: bool = False,
    query_pr: Callable[[Path, str | None, int], dict[str, Any]] | None = None,
    apply_bump: Callable[[Path, str, str], str] | None = None,
    ship_step: Callable[[Path, str | None, int | None, str | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Advance an existing ship chain idempotently under a per-chain lock with per-step persistence.

    - Acquires a per-chain custody lock before mutating so concurrent advances never double-bump or double-ship.
    - Persists `ship-chains.json` after every step transition so mid-chain crashes or later query failures never
      lose earlier bump or PR-open progress.
    - Consults both GitHub PR state and local `ships.json` (`GIVEN_UP` / `PREFLIGHT_REFUSED` / `GONE`).
    - When `dry_run=True`, performs zero bumps, zero pushes, and zero state mutations, reporting planned actions.
    """
    from contextlib import nullcontext
    from compute_plane.native_journal import custody_lock

    q_pr = query_pr or _default_query_pr
    do_bump = apply_bump or _default_apply_bump
    do_ship = ship_step or _default_ship_step

    if dry_run:
        lock_ctx = nullcontext()
    else:
        lock_dir = _ci_watch().store() / 'ship-chain-locks' / chain_id
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_ctx = custody_lock(lock_dir)

    with lock_ctx:
        existing = get_chain(chain_id)
        if existing is None:
            raise ValueError(f'SHIP_CHAIN_NOT_FOUND: unknown chain_id {chain_id!r}.')

        chain = deepcopy(existing)
        by_id = {s['id']: s for s in chain['steps']}
        actions: list[dict[str, Any]] = []

        def _checkpoint() -> None:
            if not dry_run:
                _persist_chain_now(chain_id, chain)

        for step in chain['steps']:
            sid = step['id']
            rdir = Path(step['repo_dir'])

            # 1. Refresh already-opened / waiting PRs (check local ships.json terminal failures first, then GitHub).
            if step['state'] == 'WAITING' and step.get('pr_number'):
                local_term = _ship_record_terminal(step.get('repo'), rdir, int(step['pr_number']))
                if local_term is not None:
                    term_state, term_reason = local_term
                    step['state'] = term_state
                    step['last_error'] = term_reason
                    step['updated_at'] = _now_iso()
                    actions.append({'step': sid, 'action': 'refreshed_from_ships_store', 'new_state': term_state})
                    _checkpoint()
                    continue

                info = q_pr(rdir, step.get('repo'), int(step['pr_number']))
                st = info.get('state')
                step['pr_url'] = info.get('url') or step.get('pr_url')
                if st == 'MERGED':
                    msha = info.get('merge_commit_sha')
                    if not isinstance(msha, str) or not _SHA40_RE.fullmatch(msha):
                        step['state'] = 'FAILED'
                        step['last_error'] = f'PR #{step["pr_number"]} reported MERGED without valid 40-hex mergeCommit SHA.'
                    else:
                        step['state'] = 'MERGED'
                        step['merge_commit_sha'] = msha
                        step['last_error'] = None
                    step['updated_at'] = _now_iso()
                    actions.append({'step': sid, 'action': 'refreshed_pr', 'new_state': step['state'], 'merge_commit_sha': step.get('merge_commit_sha')})
                    _checkpoint()
                elif st == 'CLOSED':
                    step['state'] = 'GONE'
                    step['last_error'] = f'PR #{step["pr_number"]} was closed without merging.'
                    step['updated_at'] = _now_iso()
                    actions.append({'step': sid, 'action': 'refreshed_pr', 'new_state': 'GONE'})
                    _checkpoint()
                continue

            if step['state'] in ('MERGED', *UPSTREAM_FAILURE_STATES):
                continue

            # 2. Check upstream dependencies.
            deps = [by_id[d] for d in step['depends_on']]
            if any(d['state'] in UPSTREAM_FAILURE_STATES for d in deps):
                step['state'] = 'BLOCKED_UPSTREAM_FAILED'
                failed_ids = [d['id'] for d in deps if d['state'] in UPSTREAM_FAILURE_STATES]
                step['last_error'] = f'Upstream step(s) failed: {", ".join(failed_ids)}.'
                step['updated_at'] = _now_iso()
                actions.append({'step': sid, 'action': 'halted_upstream_failed', 'failed_upstreams': failed_ids})
                _checkpoint()
                continue

            if not all(d['state'] == 'MERGED' and _SHA40_RE.fullmatch(str(d.get('merge_commit_sha') or '')) for d in deps):
                step['state'] = 'PENDING'
                continue

            # All upstream dependencies are MERGED with verified 40-hex SHAs!
            step['state'] = 'READY'

            # 3. Optional satellite bump pinned to upstream merge_commit_sha (idempotent via bumped_sha).
            bump = step.get('satellite_bump')
            if bump and not step.get('bumped_sha'):
                target_sha = str(by_id[bump['from_step']]['merge_commit_sha'])
                if dry_run:
                    actions.append({'step': sid, 'action': 'would_bump_satellite', 'satellite': bump['satellite'], 'target_sha': target_sha})
                else:
                    step['state'] = 'BUMPING'
                    _checkpoint()
                    try:
                        actual_sha = do_bump(rdir, bump['satellite'], target_sha)
                        step['bumped_sha'] = actual_sha
                        step['updated_at'] = _now_iso()
                        actions.append({'step': sid, 'action': 'bumped_satellite', 'satellite': bump['satellite'], 'pinned_sha': actual_sha})
                        _checkpoint()
                    except (ValueError, OSError, subprocess.SubprocessError) as exc:
                        step['state'] = 'FAILED'
                        step['last_error'] = str(exc)
                        step['updated_at'] = _now_iso()
                        actions.append({'step': sid, 'action': 'bump_failed', 'error': str(exc)})
                        _checkpoint()
                        continue

            # 4. Open or adopt PR for this step (if not already waiting/merged).
            if dry_run:
                actions.append({'step': sid, 'action': 'would_ship_pr', 'repo_dir': str(rdir), 'adopt_pr': step.get('pr_number')})
                continue

            try:
                res = do_ship(rdir, step.get('repo'), step.get('pr_number'), step.get('body'))
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                step['state'] = 'FAILED'
                step['last_error'] = str(exc)
                step['updated_at'] = _now_iso()
                actions.append({'step': sid, 'action': 'ship_failed', 'error': str(exc)})
                _checkpoint()
                continue

            rstate = str(res.get('state') or res.get('status') or '').upper()
            if res.get('number'):
                step['pr_number'] = int(res['number'])
            if res.get('url'):
                step['pr_url'] = res['url']
            if rstate == 'MERGED':
                msha = res.get('merge_commit_sha')
                if not isinstance(msha, str) or not _SHA40_RE.fullmatch(msha):
                    if step.get('pr_number'):
                        info = q_pr(rdir, step.get('repo'), int(step['pr_number']))
                        msha = info.get('merge_commit_sha')
                step['merge_commit_sha'] = msha
                step['state'] = 'MERGED' if (isinstance(msha, str) and _SHA40_RE.fullmatch(msha)) else 'FAILED'
            elif rstate in ('PREFLIGHT_REFUSED', 'GONE', 'GIVEN_UP'):
                step['state'] = rstate
                step['last_error'] = str(res.get('error') or res.get('reason') or rstate)
            else:
                step['state'] = 'WAITING'
            step['updated_at'] = _now_iso()
            actions.append({'step': sid, 'action': 'shipped', 'pr_number': step.get('pr_number'), 'new_state': step['state']})
            _checkpoint()

        chain['status'] = _compute_chain_status(chain['steps'])
        chain['updated_at'] = _now_iso()
        _checkpoint()

        return {'chain': chain, 'actions': actions, 'dry_run': dry_run}


def verify_chain(
    plan: dict[str, Any],
    *,
    query_pr: Callable[[Path, str | None, int], dict[str, Any]] | None = None,
    read_submodule_sha: Callable[[Path, str], str | None] | None = None,
) -> dict[str, Any]:
    """Read-only end-to-end verification of a declared ship chain against live PRs and submodule pins."""
    validated = validate_chain_plan(plan)
    q_pr = query_pr or _default_query_pr
    r_sub = read_submodule_sha or _default_read_submodule_sha

    results: list[dict[str, Any]] = []
    merged_shas: dict[str, str] = {}
    all_ok = True

    for step in validated['steps']:
        sid = step['id']
        rdir = Path(step['repo_dir'])
        entry: dict[str, Any] = {
            'id': sid,
            'repo': step['repo'],
            'repo_dir': str(rdir),
            'pr': step['pr'],
            'pr_state': None,
            'merge_commit_sha': None,
            'satellite_pin_verified': None,
            'ok': True,
            'issues': [],
        }
        if step['pr'] is not None:
            info = q_pr(rdir, step['repo'], int(step['pr']))
            entry['pr_state'] = info.get('state')
            entry['merge_commit_sha'] = info.get('merge_commit_sha')
            entry['pr_url'] = info.get('url')
            if info.get('state') == 'MERGED' and _SHA40_RE.fullmatch(str(info.get('merge_commit_sha') or '')):
                merged_shas[sid] = str(info['merge_commit_sha'])
            else:
                entry['ok'] = False
                entry['issues'].append(f'PR #{step["pr"]} is {info.get("state")} (expected MERGED with commit SHA).')
        else:
            entry['ok'] = False
            entry['issues'].append('No PR number declared on step.')

        bump = step.get('satellite_bump')
        if bump:
            expected_sha = merged_shas.get(bump['from_step'])
            step_merge_sha = entry['merge_commit_sha'] if entry['pr_state'] == 'MERGED' else None
            pinned = (
                r_sub(rdir, bump['satellite'], ref=step_merge_sha, repo=step['repo'])
                if read_submodule_sha is None
                else r_sub(rdir, bump['satellite'], step_merge_sha)
            )
            entry['satellite'] = bump['satellite']
            entry['verified_at_ref'] = step_merge_sha
            entry['expected_satellite_sha'] = expected_sha
            entry['actual_satellite_sha'] = pinned
            if expected_sha and step_merge_sha and pinned == expected_sha:
                entry['satellite_pin_verified'] = True
            else:
                entry['satellite_pin_verified'] = False
                entry['ok'] = False
                entry['issues'].append(
                    f'Satellite {bump["satellite"]} at ref {step_merge_sha!r} pinned at {pinned!r}, '
                    f'expected upstream SHA {expected_sha!r}.'
                )
        if not entry['ok']:
            all_ok = False
        results.append(entry)

    return {
        'schema': SHIP_CHAIN_VERIFY_SCHEMA,
        'chain_id': validated['chain_id'],
        'authority_granted': False,
        'storage_written': False,
        'verified': all_ok,
        'steps': results,
    }


def render_chain(chain: dict[str, Any]) -> str:
    lines = [
        f"Ship Chain: {chain['chain_id']} · status={chain['status']}",
    ]
    for s in chain.get('steps') or ():
        pr_txt = f"PR #{s['pr_number']}" if s.get('pr_number') else 'no PR yet'
        sha_txt = f" merge={s['merge_commit_sha'][:8]}" if s.get('merge_commit_sha') else ''
        bump_txt = f" bump={s['bumped_sha'][:8]}" if s.get('bumped_sha') else ''
        err_txt = f" err={s['last_error']}" if s.get('last_error') else ''
        lines.append(f"  - [{s['id']}] {s['state']} ({pr_txt}{sha_txt}{bump_txt}){err_txt}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare ship chain',
        description='Cross-repository chained Ship orchestration (ship-chained-repos-20261104).',
    )
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_create = sub.add_parser('create', help='Create and persist a validated ship chain from JSON plan')
    p_create.add_argument('--plan', type=Path, required=True)
    p_create.add_argument('--overwrite', action='store_true')
    p_create.add_argument('--format', choices=('text', 'json'), default='text')

    p_status = sub.add_parser('status', help='Show persisted status of a ship chain')
    p_status.add_argument('--chain-id', required=True)
    p_status.add_argument('--format', choices=('text', 'json'), default='text')

    p_adv = sub.add_parser('advance', help='Refresh PR states and advance unblocked chain steps idempotently')
    p_adv.add_argument('--chain-id', required=True)
    p_adv.add_argument('--dry-run', action='store_true')
    p_adv.add_argument('--format', choices=('text', 'json'), default='text')

    p_ver = sub.add_parser('verify', help='Read-only verification of a chain plan against live PRs & submodule pins')
    p_ver.add_argument('--plan', type=Path, required=True)
    p_ver.add_argument('--format', choices=('text', 'json'), default='text')

    p_list = sub.add_parser('list', help='List persisted ship chains')
    p_list.add_argument('--format', choices=('text', 'json'), default='text')

    args = parser.parse_args(argv)
    try:
        if args.cmd == 'create':
            plan = json.loads(args.plan.read_text(encoding='utf-8'))
            rec = create_chain(plan, overwrite=args.overwrite)
            print(json.dumps(rec, indent=2, ensure_ascii=False) if args.format == 'json' else render_chain(rec))
            return 0
        if args.cmd == 'status':
            rec = get_chain(args.chain_id)
            if rec is None:
                raise ValueError(f'SHIP_CHAIN_NOT_FOUND: {args.chain_id!r}')
            print(json.dumps(rec, indent=2, ensure_ascii=False) if args.format == 'json' else render_chain(rec))
            return 0
        if args.cmd == 'advance':
            out = advance_chain(args.chain_id, dry_run=args.dry_run)
            print(json.dumps(out, indent=2, ensure_ascii=False) if args.format == 'json' else render_chain(out['chain']))
            return 0 if out['chain']['status'] != 'BLOCKED' else 1
        if args.cmd == 'verify':
            plan = json.loads(args.plan.read_text(encoding='utf-8'))
            out = verify_chain(plan)
            if args.format == 'json':
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(f"Ship Chain Verify: {out['chain_id']} verified={out['verified']}")
                for s in out['steps']:
                    print(f"  - [{s['id']}] ok={s['ok']} pr_state={s['pr_state']} pin_ok={s['satellite_pin_verified']}")
            return 0 if out['verified'] else 1
        if args.cmd == 'list':
            chains = read_chains()
            if args.format == 'json':
                print(json.dumps(chains, indent=2, ensure_ascii=False))
            elif not chains:
                print('No ship chains recorded.')
            else:
                for rec in chains.values():
                    print(render_chain(rec))
            return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'tare ship chain: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
