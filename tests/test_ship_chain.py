"""Tests for cross-repository Ship chains (`ship-chained-repos-20261104`)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from relay import ci_watch, ship_chain as sc, ship_state


@pytest.fixture
def isolated_ship_store(tmp_path: Path, monkeypatch) -> Path:
    ci_dir = tmp_path / 'ci'
    monkeypatch.setenv('TARE_CI_ALERTS', str(ci_dir))
    return ci_dir


def _sample_plan(tmp_path: Path) -> dict:
    return {
        'schema': sc.SHIP_CHAIN_SCHEMA,
        'chain_id': 'kernel-to-os-demo',
        'description': 'Land kernel PR then bump submodule in OS.',
        'steps': [
            {
                'id': 'os',
                'repo_dir': str(tmp_path / 'os'),
                'repo': 'augusto-scarvalho/tare.tools.os',
                'depends_on': ['kernel'],
                'satellite_bump': {'satellite': 'tare.tools.kernel', 'from_step': 'kernel'},
            },
            {
                'id': 'kernel',
                'repo_dir': str(tmp_path / 'kernel'),
                'repo': 'augusto-scarvalho/tare.tools.kernel',
            },
        ],
    }


def test_ship_chain_validation_sorts_topologically_and_refuses_cycles_and_traversal(tmp_path: Path) -> None:
    plan = _sample_plan(tmp_path)
    val = sc.validate_chain_plan(plan)
    assert [s['id'] for s in val['steps']] == ['kernel', 'os']

    # Cycle rejected fail-closed.
    cyc = {
        'schema': sc.SHIP_CHAIN_SCHEMA,
        'chain_id': 'bad-cycle',
        'steps': [
            {'id': 'a', 'repo_dir': str(tmp_path), 'depends_on': ['b']},
            {'id': 'b', 'repo_dir': str(tmp_path), 'depends_on': ['a']},
        ],
    }
    with pytest.raises(ValueError, match='SHIP_CHAIN_CYCLE'):
        sc.validate_chain_plan(cyc)

    # Path traversal in satellite name rejected fail-closed.
    bad_sat = _sample_plan(tmp_path)
    bad_sat['steps'][0]['satellite_bump']['satellite'] = '../escape'
    with pytest.raises(ValueError, match='invalid satellite name'):
        sc.validate_chain_plan(bad_sat)

    # bump.from_step not in depends_on rejected fail-closed.
    bad_dep = _sample_plan(tmp_path)
    bad_dep['steps'][0]['depends_on'] = []
    with pytest.raises(ValueError, match='must be listed in depends_on'):
        sc.validate_chain_plan(bad_dep)


def test_ship_chain_advances_idempotently_with_sha_pinned_bump_and_halts_on_upstream_failure(
    isolated_ship_store: Path, tmp_path: Path,
) -> None:
    plan = _sample_plan(tmp_path)
    rec = sc.create_chain(plan)
    assert rec['status'] == 'ACTIVE'
    assert [s['state'] for s in rec['steps']] == ['READY', 'PENDING']

    ship_calls: list[str] = []
    bump_calls: list[tuple[str, str]] = []
    kernel_sha = 'a' * 40
    os_sha = 'b' * 40

    def fake_ship(repo_dir: Path, repo, pr_num, body):
        ship_calls.append(repo)
        if 'kernel' in repo:
            return {'number': 46, 'url': 'https://example/kernel/46', 'state': 'WAITING'}
        return {'number': 417, 'url': 'https://example/os/417', 'state': 'WAITING'}

    def fake_bump(repo_dir: Path, sat: str, sha: str) -> str:
        bump_calls.append((sat, sha))
        return sha

    # Round 1: only kernel ships; OS stays PENDING until kernel merges!
    r1 = sc.advance_chain(
        'kernel-to-os-demo',
        query_pr=lambda *a: {'state': 'OPEN'},
        apply_bump=fake_bump,
        ship_step=fake_ship,
    )
    assert ship_calls == ['augusto-scarvalho/tare.tools.kernel']
    assert bump_calls == []
    assert [s['state'] for s in r1['chain']['steps']] == ['WAITING', 'PENDING']

    # Round 2 while kernel is still OPEN: zero duplicate pushes/PRs!
    r2 = sc.advance_chain(
        'kernel-to-os-demo',
        query_pr=lambda *a: {'state': 'OPEN'},
        apply_bump=fake_bump,
        ship_step=fake_ship,
    )
    assert len(ship_calls) == 1 and bump_calls == []

    # Round 3 dry-run after kernel merges: previews bump + ship without mutating state!
    def q_kernel_merged(repo_dir: Path, repo, pr_num: int):
        if pr_num == 46:
            return {'state': 'MERGED', 'merge_commit_sha': kernel_sha, 'url': 'https://example/kernel/46'}
        return {'state': 'OPEN'}

    r3_dry = sc.advance_chain(
        'kernel-to-os-demo', dry_run=True, query_pr=q_kernel_merged, apply_bump=fake_bump, ship_step=fake_ship,
    )
    assert any(a['action'] == 'would_bump_satellite' and a['target_sha'] == kernel_sha for a in r3_dry['actions'])
    assert bump_calls == [] and len(ship_calls) == 1

    # Round 3 live: kernel refreshes to MERGED -> bumps OS submodule to exact kernel_sha -> opens OS PR!
    r3 = sc.advance_chain(
        'kernel-to-os-demo', query_pr=q_kernel_merged, apply_bump=fake_bump, ship_step=fake_ship,
    )
    assert bump_calls == [('tare.tools.kernel', kernel_sha)]
    assert ship_calls == ['augusto-scarvalho/tare.tools.kernel', 'augusto-scarvalho/tare.tools.os']
    assert [s['state'] for s in r3['chain']['steps']] == ['MERGED', 'WAITING']
    assert r3['chain']['steps'][1]['bumped_sha'] == kernel_sha

    # Round 4: OS PR merges -> chain COMPLETED; re-advancing is a clean no-op!
    r4 = sc.advance_chain(
        'kernel-to-os-demo',
        query_pr=lambda d, r, n: {'state': 'MERGED', 'merge_commit_sha': os_sha, 'url': 'https://example/os/417'},
        apply_bump=fake_bump,
        ship_step=fake_ship,
    )
    assert r4['chain']['status'] == 'COMPLETED'
    assert len(bump_calls) == 1 and len(ship_calls) == 2

    # Upstream failure (PR closed/GONE) halts downstream step fail-closed!
    fail_plan = _sample_plan(tmp_path)
    fail_plan['chain_id'] = 'upstream-closed-demo'
    sc.create_chain(fail_plan)
    sc.advance_chain(
        'upstream-closed-demo',
        query_pr=lambda *a: {'state': 'OPEN'},
        apply_bump=fake_bump,
        ship_step=lambda *a: {'number': 99, 'state': 'WAITING'},
    )
    halted = sc.advance_chain(
        'upstream-closed-demo',
        query_pr=lambda *a: {'state': 'CLOSED'},
        apply_bump=fake_bump,
        ship_step=fake_ship,
    )
    assert halted['chain']['status'] == 'BLOCKED'
    assert halted['chain']['steps'][0]['state'] == 'GONE'
    assert halted['chain']['steps'][1]['state'] == 'BLOCKED_UPSTREAM_FAILED'


def test_ship_chain_verify_and_cli_routing(isolated_ship_store: Path, tmp_path: Path, capsys) -> None:
    plan = _sample_plan(tmp_path)
    plan['steps'][0]['pr'] = 417
    plan['steps'][1]['pr'] = 46
    ksha = 'c' * 40
    osha = 'd' * 40

    ok_ver = sc.verify_chain(
        plan,
        query_pr=lambda d, r, n: {'state': 'MERGED', 'merge_commit_sha': ksha if n == 46 else osha},
        read_submodule_sha=lambda d, sat, ref: ksha if ref == osha else None,
    )
    assert ok_ver['verified'] is True
    assert ok_ver['storage_written'] is False
    assert ok_ver['steps'][1]['verified_at_ref'] == osha

    bad_ver = sc.verify_chain(
        plan,
        query_pr=lambda d, r, n: {'state': 'MERGED', 'merge_commit_sha': ksha if n == 46 else osha},
        read_submodule_sha=lambda d, sat, ref: 'e' * 40,
    )
    assert bad_ver['verified'] is False
    assert bad_ver['steps'][1]['satellite_pin_verified'] is False

    plan_file = tmp_path / 'chain.json'
    plan_file.write_text(json.dumps(plan), encoding='utf-8')
    assert ship_state.main(['chain', 'create', '--plan', str(plan_file), '--format', 'json']) == 0
    created = json.loads(capsys.readouterr().out)
    assert created['chain_id'] == 'kernel-to-os-demo'
    assert ship_state.main(['chain', 'status', '--chain-id', 'kernel-to-os-demo', '--format', 'json']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'ACTIVE'


def test_ship_chain_persists_per_step_on_crash_and_propagates_ships_given_up(
    isolated_ship_store: Path, tmp_path: Path,
) -> None:
    # 1. Per-step persistence: if step 2 raises an unexpected error mid-advance, step 1's PR is NOT re-opened on retry!
    two_roots = {
        'schema': sc.SHIP_CHAIN_SCHEMA,
        'chain_id': 'crash-safe-chain',
        'steps': [
            {'id': 's1', 'repo_dir': str(tmp_path / 'r1'), 'repo': 'org/r1'},
            {'id': 's2', 'repo_dir': str(tmp_path / 'r2'), 'repo': 'org/r2', 'pr': 7},
        ],
    }
    sc.create_chain(two_roots)
    ship_calls = []

    def ship_s1_only(rdir, repo, pr_num, body):
        ship_calls.append(repo)
        return {'number': 11, 'state': 'WAITING'}

    # Force s2 already WAITING so query_pr raises on s2 right after s1 ships!
    def _set_s2_waiting(store):
        store['crash-safe-chain']['steps'][1]['state'] = 'WAITING'
    ci_watch.update(_set_s2_waiting, sc.SHIP_CHAINS_FILE)

    with pytest.raises(RuntimeError, match='transient_gh_outage'):
        sc.advance_chain(
            'crash-safe-chain',
            query_pr=lambda *a: (_ for _ in ()).throw(RuntimeError('transient_gh_outage')),
            ship_step=ship_s1_only,
        )
    # Retry after outage: s1 MUST already be WAITING (persisted immediately), so ship_step is NOT called a second time!
    sc.advance_chain(
        'crash-safe-chain',
        query_pr=lambda *a: {'state': 'OPEN'},
        ship_step=ship_s1_only,
    )
    assert ship_calls == ['org/r1']

    # 2. Local ships.json GIVEN_UP transitions WAITING upstream to GIVEN_UP and halts downstream!
    plan = _sample_plan(tmp_path)
    plan['chain_id'] = 'given-up-chain'
    sc.create_chain(plan)
    sc.advance_chain(
        'given-up-chain',
        query_pr=lambda *a: {'state': 'OPEN'},
        ship_step=lambda *a: {'number': 55, 'state': 'WAITING'},
    )
    ship_state.mark_terminal(
        ship_state.ship_key('augusto-scarvalho/tare.tools.kernel', 55),
        'GIVEN_UP', reason='Exhausted fix rounds',
        repo='augusto-scarvalho/tare.tools.kernel', number=55,
    )
    res = sc.advance_chain(
        'given-up-chain',
        query_pr=lambda *a: {'state': 'OPEN'},
        ship_step=lambda *a: pytest.fail('downstream must never ship after upstream GIVEN_UP'),
    )
    assert res['chain']['status'] == 'BLOCKED'
    assert res['chain']['steps'][0]['state'] == 'GIVEN_UP'
    assert res['chain']['steps'][1]['state'] == 'BLOCKED_UPSTREAM_FAILED'
