"""Isolated redundant-layer, CAS-race, import-separation, and --prepared settlement proofs for FLOW-03 (#35)."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess

import pytest

from compute_plane import candidate_git
from relay import delivery_evidence, landing_policy, relay_mesh, work_prepared, work_run
from test_prepared_settlement import prepared, start  # noqa: F401
from test_work_resume import host  # noqa: F401
from test_work_run import _git, os_root  # noqa: F401


def test_prepared_stale_base_refuses_landing_and_records_receipt(prepared, monkeypatch):
    """FLOW-03 C3 on the --prepared path: a moved target after admission ends in LANDING_REFUSED with receipt details."""
    host_bundle, _directory, _source, _calls = prepared
    repo = host_bundle[1]
    original = relay_mesh.prepare_admission_verdict
    moved = []

    def admit_then_move_target(*args, **kwargs):
        verdict = original(*args, **kwargs)
        if not moved:
            _git('commit', '--allow-empty', '-qm', 'concurrent move', cwd=repo)
            moved.append(_git('rev-parse', 'HEAD', cwd=repo))
        return verdict

    monkeypatch.setattr(relay_mesh, 'prepare_admission_verdict', admit_then_move_target)
    result = start(prepared)
    assert result['status'] == 'LANDING_REFUSED', result
    assert result['execution'] == 'prepared'
    assert result['landing']['landed'] is False
    assert result['landing']['landed_commit'] is None
    assert result['landing']['base_commit'] is not None
    assert result['landing']['reason'] == 'BASE_REF_DIVERGED'
    assert _git('rev-parse', 'HEAD', cwd=repo) == moved[0]


def test_prepared_admission_refusal_blocks_landing(prepared):
    """FLOW-03 C2 on the --prepared path: a failing hard check (cas_ready=False) produces ADMISSION_REFUSED."""
    from test_work_run import evidence
    host_bundle, directory, _source, _calls = prepared
    repo = host_bundle[1]
    before = _git('rev-parse', 'HEAD', cwd=repo)
    result = work_run.run_work(
        'work-one',
        repository_root=repo,
        prepared_implementation=directory,
        evidence_factory=lambda tid: evidence(tid, ('cas_ready',)),
    )
    assert result['status'] == 'ADMISSION_REFUSED', result
    assert 'CHECK_FAILED:cas_ready' in result['admission']['reason_codes']
    assert result['execution'] == 'prepared'
    assert result['landing'] is None
    assert _git('rev-parse', 'HEAD', cwd=repo) == before


def test_prepared_settled_run_passes_end_to_end_closure_qualification(prepared):
    """A settled --prepared run satisfies read-only end-to-end delivery_evidence.qualify_closure()."""
    host_bundle, _directory, _source, _calls = prepared
    repo = host_bundle[1]
    result = start(prepared)
    assert result['status'] == 'SETTLED', result
    train_dir = work_run.train_dir_for('work-one')
    qual = delivery_evidence.qualify_closure(
        train_dir,
        run_receipt=result,
        repository_root=repo,
        work_graph=relay_mesh.WORK_GRAPH_FILE,
    )
    assert qual['schema'] == delivery_evidence.CLOSURE_QUALIFICATION_SCHEMA
    assert qual['authority_granted'] is False
    assert qual['evidence_only'] is True
    assert qual['qualified'] is True, qual['gaps']
    assert qual['gaps'] == []


def test_strict_candidate_context_and_ready_for_landing_gate_isolated(prepared):
    """Prove redundant settlement gates independently in isolation without relying on work_run outer checks."""
    host_bundle, _directory, _source, _calls = prepared
    repo = host_bundle[1]
    result = start(prepared)
    assert result['status'] == 'SETTLED', result
    train_id = result['train_id']
    train_dir = work_run.train_dir_for('work-one')

    # 1. Isolated _strict_candidate_context check: tampering CANDIDATE_CHANGE.json candidate_commit fails directly.
    cand_path = train_dir / 'CANDIDATE_CHANGE.json'
    original_cand = json.loads(cand_path.read_text(encoding='utf-8'))
    tampered = {**original_cand, 'candidate_commit': '0' * 40}
    cand_path.write_text(json.dumps(tampered, indent=2), encoding='utf-8')
    try:
        with pytest.raises(Exception):
            relay_mesh._strict_candidate_context(train_id)
    finally:
        cand_path.write_text(json.dumps(original_cand, indent=2), encoding='utf-8')

    # 2. Isolated _evidence_gate on transition_train('READY_FOR_LANDING'): deleting ADMISSION_VERDICT.json refuses directly.
    verdict_path = train_dir / 'ADMISSION_VERDICT.json'
    verdict_backup = verdict_path.read_bytes()
    state_path = train_dir / 'STATE.json'
    state_backup = state_path.read_bytes()
    try:
        verdict_path.unlink()
        state_obj = json.loads(state_backup.decode('utf-8'))
        state_obj['status'] = 'AUDIT_PENDING'
        state_path.write_text(json.dumps(state_obj, indent=2), encoding='utf-8')
        with pytest.raises(Exception):
            relay_mesh.transition_train(train_id, 'READY_FOR_LANDING')
    finally:
        verdict_path.write_bytes(verdict_backup)
        state_path.write_bytes(state_backup)

    # 3. Isolated _land_train_locked admission recomputation: altering AUDIT_REPORT.md after admit_train refuses landing.
    audit_path = train_dir / 'AUDIT_REPORT.md'
    if audit_path.is_file():
        audit_backup = audit_path.read_bytes()
        try:
            state_obj = json.loads(state_backup.decode('utf-8'))
            state_obj['status'] = 'READY_FOR_LANDING'
            state_path.write_text(json.dumps(state_obj, indent=2), encoding='utf-8')
            audit_path.write_text('tampered after admission\n', encoding='utf-8')
            with pytest.raises(Exception):
                relay_mesh.land_train(train_id, actor='test', target_ref='refs/heads/master', repository_root=repo)
        finally:
            audit_path.write_bytes(audit_backup)
            state_path.write_bytes(state_backup)


def test_kernel_land_candidate_ref_cas_race_between_precheck_and_update_ref(tmp_path):
    """Deterministically prove the atomic `git update-ref <ref> <new> <old>` CAS guard when a writer races after show-ref."""
    base = '1' * 40
    cand = '2' * 40
    calls = []

    def racing_runner(argv, **kwargs):
        calls.append(list(argv))
        if 'show-ref' in argv:
            # Pre-check observes target still at base_commit -> passes pre-check!
            return subprocess.CompletedProcess(argv, 0, stdout=base + '\n', stderr='')
        if 'update-ref' in argv:
            # Verify the expected old-value CAS argument was passed, then simulate a concurrent ref move losing the race.
            assert argv[-3:] == ['refs/heads/main', cand, base]
            return subprocess.CompletedProcess(
                argv, 128, stdout='', stderr='fatal: cannot lock ref: is at 3333 but expected ' + base
            )
        raise AssertionError(f'Unexpected git command: {argv}')

    with pytest.raises(candidate_git.CandidateGitRejected, match='BASE_REF_DIVERGED'):
        candidate_git.land_candidate_ref(
            tmp_path,
            target_ref='refs/heads/main',
            base_commit=base,
            candidate_commit=cand,
            runner=racing_runner,
        )
    assert any('show-ref' in c for c in calls)
    assert any('update-ref' in c for c in calls)


def test_settlement_modules_never_import_audit_cases():
    """Verify by AST inspection that none of the settlement/landing modules imports `audit_cases` (FLOW-03 C2)."""
    relay_dir = Path(__file__).resolve().parent.parent / 'relay'
    for filename in ('relay_mesh.py', 'work_run.py', 'work_resume.py', 'landing_policy.py'):
        tree = ast.parse((relay_dir / filename).read_text(encoding='utf-8'), filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all('audit_cases' not in alias.name for alias in node.names), f'{filename} imports audit_cases'
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ''
                assert 'audit_cases' not in mod, f'{filename} imports from {mod}'
                assert all(alias.name != 'audit_cases' for alias in node.names), f'{filename} imports audit_cases'
