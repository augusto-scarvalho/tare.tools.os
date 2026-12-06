"""Offline tests for I2I-01/02/03 scoped incumbent N->N+1 transition contract, CAS/freeze/replay/rollback, and shadow canary."""
import pytest

from relay import incumbent_rotation as i2i

SHA_N = 'a' * 64
SHA_N1 = 'b' * 64
SHA_OTHER = 'c' * 64


def _passing_pairs(n: int = 12) -> list[dict]:
    return [
        {
            'incumbent': {'ok': True, 'latency_ms': 200.0, 'score': 0.80},
            'candidate': {'ok': True, 'latency_ms': 210.0, 'score': 0.86},
        }
        for _ in range(n)
    ]


def test_i2i_full_lifecycle_cas_idempotent_replay_and_rollback(tmp_path):
    ledger = i2i.RotationLedger(tmp_path / 'rot')
    st0 = ledger.initialize(scope='route:implementer', incumbent_id='route-n', incumbent_sha256=SHA_N)
    assert st0['generation'] == 1 and st0['active_id'] == 'route-n'

    # I2I-01: auto_adopt is forbidden; noop transition is forbidden.
    with pytest.raises(ValueError, match='I2I_AUTO_ADOPT_FORBIDDEN'):
        i2i.build_transition_spec(
            transition_id='tr-1', scope='route:implementer',
            incumbent_id='route-n', incumbent_sha256=SHA_N,
            candidate_id='route-n1', candidate_sha256=SHA_N1,
            expected_generation=1, auto_adopt=True,
        )
    with pytest.raises(ValueError, match='I2I_NOOP_TRANSITION'):
        i2i.build_transition_spec(
            transition_id='tr-noop', scope='route:implementer',
            incumbent_id='route-n', incumbent_sha256=SHA_N,
            candidate_id='route-n', candidate_sha256=SHA_N,
            expected_generation=1,
        )

    spec = i2i.build_transition_spec(
        transition_id='tr-1', scope='route:implementer',
        incumbent_id='route-n', incumbent_sha256=SHA_N,
        candidate_id='route-n1', candidate_sha256=SHA_N1,
        expected_generation=1, canary_percent=20,
    )

    # I2I-03: read-only shadow qualification passes on 12 clean pairs.
    qual = i2i.evaluate_shadow_canary(spec, _passing_pairs(12), min_pairs=10)
    assert qual['verdict'] == 'CANARY_READY'
    assert qual['authority_granted'] is False and qual['auto_adopted'] is False

    # Operator confirmation required.
    with pytest.raises(ValueError, match='I2I_OPERATOR_CONFIRMATION_REQUIRED'):
        ledger.start_canary(spec, qual, operator_confirmed=False)

    # Start canary + idempotent replay + conflicting replay refusal.
    rec1 = ledger.start_canary(spec, qual, operator_confirmed=True)
    assert rec1['generation'] == 2 and rec1['phase'] == 'CANARY' and rec1['replayed'] is False

    rec1_replay = ledger.start_canary(spec, qual, operator_confirmed=True)
    assert rec1_replay['replayed'] is True and rec1_replay['generation'] == 2

    bad_spec = i2i.build_transition_spec(
        transition_id='tr-1', scope='route:implementer',
        incumbent_id='route-n', incumbent_sha256=SHA_N,
        candidate_id='route-other', candidate_sha256=SHA_OTHER,
        expected_generation=2, canary_percent=20,
    )
    bad_qual = i2i.evaluate_shadow_canary(bad_spec, _passing_pairs(12), min_pairs=10)
    with pytest.raises(ValueError, match='I2I_REPLAY_CONFLICT'):
        ledger.start_canary(bad_spec, bad_qual, operator_confirmed=True)

    # Stale CAS generation fails closed on promote_active.
    with pytest.raises(ValueError, match='I2I_CAS_CONFLICT'):
        ledger.promote_active(transition_id='tr-1', expected_generation=1, operator_confirmed=True)

    # Promote N -> N+1 cleanly.
    prom = ledger.promote_active(transition_id='tr-1', expected_generation=2, operator_confirmed=True)
    assert prom['generation'] == 3 and prom['active_id'] == 'route-n1'
    assert ledger.state()['active_sha256'] == SHA_N1

    # Freeze blocks further promotions, but emergency rollback STILL works while frozen!
    st_f = ledger.freeze(reason='incident investigation', expected_generation=3)
    assert st_f['frozen'] is True and st_f['generation'] == 4

    rb = ledger.rollback(reason='regression detected', expected_generation=4)
    assert rb['schema'] == i2i.ROLLBACK_SCHEMA
    assert rb['restored_id'] == 'route-n' and rb['restored_sha256'] == SHA_N
    assert rb['reverted_id'] == 'route-n1' and rb['frozen'] is True
    assert ledger.state()['active_id'] == 'route-n'


def test_i2i_shadow_canary_vetoes_and_gates():
    spec = i2i.build_transition_spec(
        transition_id='tr-2', scope='route:auditor',
        incumbent_id='aud-n', incumbent_sha256=SHA_N,
        candidate_id='aud-n1', candidate_sha256=SHA_N1,
        expected_generation=1, canary_percent=10,
    )
    # 1. Too few pairs -> SHADOW_ONLY.
    assert i2i.evaluate_shadow_canary(spec, _passing_pairs(4), min_pairs=10)['verdict'] == 'SHADOW_ONLY'

    # 2. Candidate hard veto -> ROLLBACK immediately even on small sample.
    vetoed = _passing_pairs(3) + [{'incumbent': {'ok': True, 'latency_ms': 100}, 'candidate': {'ok': True, 'latency_ms': 100, 'hard_veto': True}}]
    assert i2i.evaluate_shadow_canary(spec, vetoed, min_pairs=10)['verdict'] == 'ROLLBACK'

    # 3. Latency regression > 1.5x -> KEEP_INCUMBENT.
    slow = [{'incumbent': {'ok': True, 'latency_ms': 100}, 'candidate': {'ok': True, 'latency_ms': 250}} for _ in range(12)]
    assert i2i.evaluate_shadow_canary(spec, slow, min_pairs=10)['verdict'] == 'KEEP_INCUMBENT'

    # 4. Error-rate regression -> ROLLBACK.
    err = [{'incumbent': {'ok': True, 'latency_ms': 100}, 'candidate': {'ok': (i < 10), 'latency_ms': 100}} for i in range(12)]
    assert i2i.evaluate_shadow_canary(spec, err, min_pairs=10)['verdict'] == 'ROLLBACK'

    # 5. Regression tests for Codex high review findings (NaN/inf, sub-ms latency, non-bool veto,
    #    overlapping canary, A->B->C rollback preservation, and :promote key isolation).
    with pytest.raises(ValueError, match='I2I_PAIR_LATENCY_INVALID'):
        i2i.evaluate_shadow_canary(spec, [{'incumbent': {'ok': True, 'latency_ms': 10}, 'candidate': {'ok': True, 'latency_ms': float('nan')}}])
    with pytest.raises(ValueError, match='I2I_PAIR_HARD_VETO_BOOLEAN_REQUIRED'):
        i2i.evaluate_shadow_canary(spec, [{'incumbent': {'ok': True, 'latency_ms': 10}, 'candidate': {'ok': True, 'latency_ms': 10, 'hard_veto': 1}}])
    with pytest.raises(ValueError, match='I2I_INVALID_MAX_ERROR_DELTA'):
        i2i.evaluate_shadow_canary(spec, _passing_pairs(10), max_error_delta=float('nan'))
    tiny_base = [{'incumbent': {'ok': True, 'latency_ms': 0.001}, 'candidate': {'ok': True, 'latency_ms': 5.0}} for _ in range(10)]
    assert i2i.evaluate_shadow_canary(spec, tiny_base, min_pairs=10)['verdict'] == 'KEEP_INCUMBENT'


def test_i2i_canary_isolation_preserves_prior_rollback_and_blocks_overlap(tmp_path):
    ledger = i2i.RotationLedger(tmp_path / 'rot2')
    ledger.initialize(scope='route:impl', incumbent_id='A', incumbent_sha256=SHA_N)
    s_ab = i2i.build_transition_spec(
        transition_id='t:promote', scope='route:impl',
        incumbent_id='A', incumbent_sha256=SHA_N, candidate_id='B', candidate_sha256=SHA_N1,
        expected_generation=1, canary_percent=10,
    )
    q_ab = i2i.evaluate_shadow_canary(s_ab, _passing_pairs(10), min_pairs=10)
    ledger.start_canary(s_ab, q_ab, operator_confirmed=True)
    # Starting 't:promote' must NEVER satisfy promote_active('t')!
    with pytest.raises(ValueError, match='I2I_NO_MATCHING_CANARY'):
        ledger.promote_active(transition_id='t', expected_generation=2, operator_confirmed=True)
    # Overlapping second canary while CANARY is active must be rejected.
    s_overlap = i2i.build_transition_spec(
        transition_id='t-overlap', scope='route:impl',
        incumbent_id='A', incumbent_sha256=SHA_N, candidate_id='C', candidate_sha256=SHA_OTHER,
        expected_generation=2, canary_percent=10,
    )
    q_ov = i2i.evaluate_shadow_canary(s_overlap, _passing_pairs(10), min_pairs=10)
    with pytest.raises(ValueError, match='I2I_CANARY_ALREADY_ACTIVE'):
        ledger.start_canary(s_overlap, q_ov, operator_confirmed=True)
    # Promote A -> B, then start B -> C canary, abort C -> B, then rollback B -> A still works!
    ledger.promote_active(transition_id='t:promote', expected_generation=2, operator_confirmed=True)
    s_bc = i2i.build_transition_spec(
        transition_id='t-bc', scope='route:impl',
        incumbent_id='B', incumbent_sha256=SHA_N1, candidate_id='C', candidate_sha256=SHA_OTHER,
        expected_generation=3, canary_percent=10,
    )
    q_bc = i2i.evaluate_shadow_canary(s_bc, _passing_pairs(10), min_pairs=10)
    ledger.start_canary(s_bc, q_bc, operator_confirmed=True)
    rb_c = ledger.rollback(reason='abort C canary', expected_generation=4, freeze_on_rollback=False)
    assert rb_c['restored_id'] == 'B'
    rb_b = ledger.rollback(reason='revert B to A', expected_generation=5)
    assert rb_b['restored_id'] == 'A' and rb_b['restored_sha256'] == SHA_N
