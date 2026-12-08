"""I2I-05 scoped multi-target rotation & capability gate + I2I-06 exhaustive state-machine and chaos/recovery suite."""
from __future__ import annotations

from collections import deque
import concurrent.futures
import json
from pathlib import Path
import threading
import pytest

from relay import incumbent_rotation as i2i

SHA_A = '1' * 64
SHA_B = '2' * 64
SHA_C = '3' * 64


def _pairs(n: int = 10) -> list[dict]:
    return [
        {
            'incumbent': {'ok': True, 'latency_ms': 100.0, 'score': 0.8},
            'candidate': {'ok': True, 'latency_ms': 105.0, 'score': 0.85},
        }
        for _ in range(n)
    ]


# --- I2I-05: Capability-aware shadow qualification & ScopedRotationRegistry ---

def test_i2i05_capability_gate_blocks_missing_or_undeclared_capabilities_and_preserves_legacy_digest():
    # Omitting required_capabilities preserves backward-compatible spec & qualification shapes.
    legacy_spec = i2i.build_transition_spec(
        transition_id='tr-legacy', scope='role:implementer',
        incumbent_id='m1', incumbent_sha256=SHA_A,
        candidate_id='m2', candidate_sha256=SHA_B,
        expected_generation=1,
    )
    assert 'required_capabilities' not in legacy_spec
    legacy_q = i2i.evaluate_shadow_canary(legacy_spec, _pairs(10))
    assert legacy_q['verdict'] == 'CANARY_READY'
    assert 'required_capabilities' not in legacy_q

    # Capability-gated spec fails closed when candidate omits or lacks required capabilities.
    cap_spec = i2i.build_transition_spec(
        transition_id='tr-vision', scope='role:vision',
        incumbent_id='m1', incumbent_sha256=SHA_A,
        candidate_id='m2', candidate_sha256=SHA_B,
        expected_generation=1,
        required_capabilities=['tools', 'vision', 'vision'],
    )
    assert cap_spec['required_capabilities'] == ['tools', 'vision']
    assert i2i.validate_transition_spec(cap_spec)['spec_sha256'] == cap_spec['spec_sha256']

    q_undeclared = i2i.evaluate_shadow_canary(cap_spec, _pairs(10))
    assert q_undeclared['verdict'] == 'ROLLBACK'
    assert q_undeclared['missing_capabilities'] == ['tools', 'vision']

    q_partial = i2i.evaluate_shadow_canary(cap_spec, _pairs(10), candidate_capabilities=['tools'])
    assert q_partial['verdict'] == 'ROLLBACK'
    assert q_partial['missing_capabilities'] == ['vision']

    q_ok = i2i.evaluate_shadow_canary(cap_spec, _pairs(10), candidate_capabilities=['vision', 'tools', 'json'])
    assert q_ok['verdict'] == 'CANARY_READY'
    assert q_ok['missing_capabilities'] == []


def test_i2i05_scoped_registry_isolates_scopes_prevents_slug_collisions_and_freezes_independently(tmp_path: Path):
    reg = i2i.ScopedRotationRegistry(tmp_path / 'rotations')

    # Distinct scopes that collapse to the same ASCII slug MUST map to distinct directories.
    d1 = reg.scope_dir('role/coord')
    d2 = reg.scope_dir('role_coord')
    d3 = reg.scope_dir('role:coord')
    assert len({d1, d2, d3}) == 3

    with pytest.raises(ValueError, match='I2I_INVALID_SCOPE'):
        reg.scope_dir('../escape')

    l_fast = reg.ledger('gpu/gpu0:fast')
    l_heavy = reg.ledger('gpu/gpu1:heavy')
    l_fast.initialize(scope='gpu/gpu0:fast', incumbent_id='swift27b', incumbent_sha256=SHA_A)
    l_heavy.initialize(scope='gpu/gpu1:heavy', incumbent_id='qwen38-gsq', incumbent_sha256=SHA_B)

    # Freezing one scope leaves the other scope operational.
    l_fast.freeze(reason='gpu0 maintenance', expected_generation=1)
    spec_heavy = i2i.build_transition_spec(
        transition_id='tr-h1', scope='gpu/gpu1:heavy',
        incumbent_id='qwen38-gsq', incumbent_sha256=SHA_B,
        candidate_id='daisyrose-27b', candidate_sha256=SHA_C,
        expected_generation=1,
    )
    q_heavy = i2i.evaluate_shadow_canary(spec_heavy, _pairs(10))
    rec_h = l_heavy.start_canary(spec_heavy, q_heavy, operator_confirmed=True)
    assert rec_h['phase'] == 'CANARY' and rec_h['generation'] == 2

    listed = reg.list_scopes()
    assert [row['scope'] for row in listed] == ['gpu/gpu0:fast', 'gpu/gpu1:heavy']
    assert listed[0]['frozen'] is True and listed[1]['frozen'] is False
    assert listed[1]['canary_candidate_id'] == 'daisyrose-27b'

    # Corrupting one scope directory surfaces in inspect_scopes().corrupt without breaking freeze_all() on healthy scopes.
    corrupt_dir = reg.scope_dir('role:broken')
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / 'rotation-state.json').write_text('{truncated', encoding='utf-8')

    insp = reg.inspect_scopes()
    assert len(insp['scopes']) == 2
    assert len(insp['corrupt']) == 1 and 'I2I_STATE_CORRUPT' in insp['corrupt'][0]['error']

    fa = reg.freeze_all(reason='emergency global halt')
    assert len(fa['frozen']) == 2
    assert len(fa['errors']) == 1
    assert l_heavy.state()['frozen'] is True


# --- I2I-06: Exhaustive Bounded State-Machine Model Checker ---

def test_i2i06_exhaustive_state_machine_proves_deadlock_freedom_and_causal_monotonicity(tmp_path: Path):
    """Exhaustively explore every abstract reachable state (phase, frozen, has_previous) of RotationLedger.

    Verifies:
    1. Every reachable non-frozen state has a valid forward/recovery transition (no deadlocks).
    2. Every reachable frozen state can recover via operator-confirmed unfreeze, and emergency rollback
       remains available whenever CANARY or has_previous holds.
    3. Every accepted mutation strictly increases `generation` by +1; rejected ops leave state/generation unchanged.
    4. Every operator-gated op fails closed when operator_confirmed=False.
    """
    visited: set[tuple[str, bool, bool]] = set()
    # Queue carries (abstract_state, representative_snapshot_dict)
    seed_ledger = i2i.RotationLedger(tmp_path / 'seed')
    seed_state = seed_ledger.initialize(scope='model-check', incumbent_id='v0', incumbent_sha256=SHA_A)
    start_abs = (seed_state['phase'], seed_state['frozen'], seed_state['previous_id'] is not None)
    visited.add(start_abs)
    queue: deque[tuple[tuple[str, bool, bool], dict]] = deque([(start_abs, seed_state)])
    edge_count = 0
    counter = 0

    def clone_ledger(snapshot: dict) -> i2i.RotationLedger:
        nonlocal counter
        counter += 1
        led = i2i.RotationLedger(tmp_path / f'case-{counter}')
        led.root.mkdir(parents=True, exist_ok=True)
        led.state_path.write_text(json.dumps(snapshot, sort_keys=True), encoding='utf-8')
        return led

    while queue:
        abs_state, snap = queue.popleft()
        phase, frozen, has_prev = abs_state
        gen = snap['generation']
        outgoing = 0

        # Candidate transitions to try from this state:
        # 1. freeze
        led = clone_ledger(snap)
        st = led.freeze(reason='check-freeze', expected_generation=gen)
        assert st['generation'] == gen + 1 and st['frozen'] is True
        outgoing += 1
        edge_count += 1
        nxt = (st['phase'], st['frozen'], st['previous_id'] is not None)
        if nxt not in visited:
            visited.add(nxt)
            queue.append((nxt, st))

        # 2. unfreeze (fails closed without operator confirmation)
        led = clone_ledger(snap)
        with pytest.raises(ValueError, match='I2I_OPERATOR_CONFIRMATION_REQUIRED'):
            led.unfreeze(reason='no-consent', expected_generation=gen, operator_confirmed=False)
        assert led.state()['generation'] == gen
        st = led.unfreeze(reason='check-unfreeze', expected_generation=gen, operator_confirmed=True)
        assert st['generation'] == gen + 1 and st['frozen'] is False
        outgoing += 1
        edge_count += 1
        nxt = (st['phase'], st['frozen'], st['previous_id'] is not None)
        if nxt not in visited:
            visited.add(nxt)
            queue.append((nxt, st))

        # 3. start_canary
        led = clone_ledger(snap)
        next_cand = ('v1', SHA_B) if snap['active_id'] != 'v1' else ('v2', SHA_C)
        spec = i2i.build_transition_spec(
            transition_id=f'tr-{counter}', scope='model-check',
            incumbent_id=snap['active_id'], incumbent_sha256=snap['active_sha256'],
            candidate_id=next_cand[0], candidate_sha256=next_cand[1],
            expected_generation=gen,
        )
        qual = i2i.evaluate_shadow_canary(spec, _pairs(10))
        with pytest.raises(ValueError, match='I2I_OPERATOR_CONFIRMATION_REQUIRED'):
            led.start_canary(spec, qual, operator_confirmed=False)
        if not frozen and phase == 'INCUMBENT':
            rec = led.start_canary(spec, qual, operator_confirmed=True)
            st = led.state()
            assert rec['generation'] == gen + 1 and st['generation'] == gen + 1 and st['phase'] == 'CANARY'
            outgoing += 1
            edge_count += 1
            nxt = (st['phase'], st['frozen'], st['previous_id'] is not None)
            if nxt not in visited:
                visited.add(nxt)
                queue.append((nxt, st))
        else:
            with pytest.raises(ValueError):
                led.start_canary(spec, qual, operator_confirmed=True)
            assert led.state()['generation'] == gen

        # 4. promote_active
        if phase == 'CANARY':
            led = clone_ledger(snap)
            tid = snap['canary']['transition_id']
            with pytest.raises(ValueError, match='I2I_OPERATOR_CONFIRMATION_REQUIRED'):
                led.promote_active(transition_id=tid, expected_generation=gen, operator_confirmed=False)
            if not frozen:
                rec = led.promote_active(transition_id=tid, expected_generation=gen, operator_confirmed=True)
                st = led.state()
                assert rec['generation'] == gen + 1 and st['generation'] == gen + 1 and st['phase'] == 'INCUMBENT'
                outgoing += 1
                edge_count += 1
                nxt = (st['phase'], st['frozen'], st['previous_id'] is not None)
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, st))
            else:
                with pytest.raises(ValueError, match='I2I_FROZEN'):
                    led.promote_active(transition_id=tid, expected_generation=gen, operator_confirmed=True)
                assert led.state()['generation'] == gen

        # 5. rollback (emergency path MUST work even when frozen whenever CANARY or has_prev)
        led = clone_ledger(snap)
        if phase == 'CANARY' or has_prev:
            rb = led.rollback(reason='check-rollback', expected_generation=gen, freeze_on_rollback=True)
            st = led.state()
            assert rb['generation'] == gen + 1 and st['generation'] == gen + 1 and st['phase'] == 'INCUMBENT'
            outgoing += 1
            edge_count += 1
            nxt = (st['phase'], st['frozen'], st['previous_id'] is not None)
            if nxt not in visited:
                visited.add(nxt)
                queue.append((nxt, st))
        else:
            with pytest.raises(ValueError, match='I2I_NOTHING_TO_ROLLBACK'):
                led.rollback(reason='check-rollback', expected_generation=gen)
            assert led.state()['generation'] == gen

        assert outgoing >= 1, f'Deadlocked state discovered: {abs_state}'

    # All 8 abstract states (2 phases x 2 frozen x 2 has_prev) are reachable and deadlock-free!
    assert len(visited) == 8
    assert edge_count >= 24


# --- I2I-06: Chaos / Crash / Concurrency Recovery Suite ---

def test_i2i06_chaos_crash_artifacts_corrupt_state_and_concurrent_cas_race_storm(tmp_path: Path):
    led = i2i.RotationLedger(tmp_path / 'chaos')
    led.initialize(scope='chaos:scope', incumbent_id='inc-0', incumbent_sha256=SHA_A)

    # 1. Leftover crashed-writer .tmp files never interfere with reads or writes.
    (led.root / 'rotation-state.json.99999.tmp').write_text('{half-written', encoding='utf-8')
    assert led.state()['generation'] == 1

    # 2. Concurrent CAS race storm: 8 threads race distinct start_canary transitions at expected_generation=1.
    # Exactly ONE thread wins (generation 1 -> 2); all 7 losers fail cleanly with I2I_CANARY_ALREADY_ACTIVE or I2I_CAS_CONFLICT.
    barrier = threading.Barrier(8)

    def racer(idx: int) -> tuple[str, str]:
        spec = i2i.build_transition_spec(
            transition_id=f'race-tr-{idx}', scope='chaos:scope',
            incumbent_id='inc-0', incumbent_sha256=SHA_A,
            candidate_id=f'cand-{idx}', candidate_sha256=f'{idx:064x}',
            expected_generation=1,
        )
        qual = i2i.evaluate_shadow_canary(spec, _pairs(10))
        barrier.wait(timeout=5)
        try:
            rec = led.start_canary(spec, qual, operator_confirmed=True)
            return ('OK', f"{rec['transition_id']}@{rec['generation']}")
        except ValueError as exc:
            return ('ERR', str(exc))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(racer, range(8)))

    winners = [r for r in results if r[0] == 'OK']
    losers = [r for r in results if r[0] == 'ERR']
    assert len(winners) == 1
    assert len(losers) == 7
    st = led.state()
    assert st['generation'] == 2 and st['phase'] == 'CANARY'

    # 3. Concurrent idempotent replay storm on the winning transition: all 6 threads return replayed=True, gen stays 2!
    win_tid = st['canary']['transition_id']
    win_idx = int(win_tid.split('-')[-1])
    win_spec = i2i.build_transition_spec(
        transition_id=win_tid, scope='chaos:scope',
        incumbent_id='inc-0', incumbent_sha256=SHA_A,
        candidate_id=f'cand-{win_idx}', candidate_sha256=f'{win_idx:064x}',
        expected_generation=1,
    )
    win_qual = i2i.evaluate_shadow_canary(win_spec, _pairs(10))
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        replays = list(pool.map(lambda _: led.start_canary(win_spec, win_qual, operator_confirmed=True), range(6)))
    assert all(r['replayed'] is True and r['generation'] == 2 for r in replays)
    assert led.state()['generation'] == 2

    # 4. Mid-canary emergency rollback recovers cleanly and leaves history causally contiguous (1, 2, 3).
    rb = led.rollback(reason='chaos canary fault', expected_generation=2, freeze_on_rollback=True)
    assert rb['generation'] == 3 and rb['restored_id'] == 'inc-0' and rb['frozen'] is True
    st_after = led.state()
    assert [h['generation'] for h in st_after['history']] == [1, 2, 3]

    # 5. Truncated/corrupted state file fails closed without resetting generation or overwriting state.
    saved_valid = led.state_path.read_text(encoding='utf-8')
    led.state_path.write_text('{"schema": "tare.tools/i2i-rotation-state/1", "generation": ', encoding='utf-8')
    with pytest.raises(ValueError, match='I2I_STATE_CORRUPT'):
        led.state()
    with pytest.raises(ValueError, match='I2I_STATE_CORRUPT'):
        led.initialize(scope='chaos:scope', incumbent_id='inc-0', incumbent_sha256=SHA_A)

    # 6. Structural tampering (CANARY phase with canary=None, malformed nested canary sha, or half previous pin) fails closed.
    tampered = json.loads(saved_valid)
    tampered['phase'] = 'CANARY'
    tampered['canary'] = None
    led.state_path.write_text(json.dumps(tampered), encoding='utf-8')
    with pytest.raises(ValueError, match='I2I_STATE_SCHEMA_INVALID'):
        led.state()

    tampered_nested = json.loads(saved_valid)
    tampered_nested['phase'] = 'CANARY'
    tampered_nested['canary'] = {
        'transition_id': 'tr-bad', 'spec_sha256': SHA_A,
        'candidate_id': 'cand-bad', 'candidate_sha256': 'not-a-sha',
    }
    led.state_path.write_text(json.dumps(tampered_nested), encoding='utf-8')
    with pytest.raises(ValueError, match='I2I_INVALID_CANARY_CANDIDATE_SHA256'):
        led.state()

    tampered_prev = json.loads(saved_valid)
    tampered_prev['previous_id'] = 'inc-old'
    tampered_prev['previous_sha256'] = None
    led.state_path.write_text(json.dumps(tampered_prev), encoding='utf-8')
    with pytest.raises(ValueError, match='I2I_STATE_SCHEMA_INVALID'):
        led.state()


def test_i2i05_freeze_all_continues_across_oserror_on_one_scope(tmp_path: Path, monkeypatch):
    reg = i2i.ScopedRotationRegistry(tmp_path / 'rot-oserr')
    l1 = reg.ledger('scope-a')
    l2 = reg.ledger('scope-b')
    l1.initialize(scope='scope-a', incumbent_id='a', incumbent_sha256=SHA_A)
    l2.initialize(scope='scope-b', incumbent_id='b', incumbent_sha256=SHA_B)
    orig_freeze = i2i.RotationLedger.freeze

    def flaky_freeze(self, **kw):
        if self.root == l1.root:
            raise PermissionError('scope-a read-only')
        return orig_freeze(self, **kw)

    monkeypatch.setattr(i2i.RotationLedger, 'freeze', flaky_freeze)
    res = reg.freeze_all(reason='halt all')
    assert [r['scope'] for r in res['frozen']] == ['scope-b']
    assert len(res['errors']) == 1 and 'read-only' in res['errors'][0]['error']
    assert l2.state()['frozen'] is True
