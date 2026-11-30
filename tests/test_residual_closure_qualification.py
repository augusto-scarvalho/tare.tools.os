"""Residual qualification of candidate, evidence, advisory audit separation, and closure (AQA-01)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("compute_plane.workspace", reason="the pinned Kernel package is not installed")

from relay import delivery_evidence, relay_mesh, work_control, work_run
from test_work_resume import host, run
from test_work_run import _git, os_root  # noqa: F401 (pytest fixtures)


def _settled_run(host_fixture, capsys):
    assert run(host_fixture) == 0
    receipt = json.loads(capsys.readouterr().out)
    train = work_run.train_dir_for('work-one')
    return receipt, train


def test_settled_run_records_base_and_landed_commit_and_passes_closure_qualification(host, capsys):
    _, repo, _, _, _ = host
    base = _git('rev-parse', 'HEAD', cwd=repo)
    receipt, train = _settled_run(host, capsys)

    assert receipt['status'] == 'SETTLED', receipt
    assert receipt['landing']['landed'] is True
    assert receipt['landing']['base_commit'] == base
    assert receipt['landing']['landed_commit'] == receipt['candidate_commit']
    assert 'reason' not in receipt['landing']

    qual = delivery_evidence.qualify_closure(
        train,
        run_receipt=receipt,
        repository_root=repo,
        work_graph=relay_mesh.WORK_GRAPH_FILE,
    )
    assert qual['schema'] == delivery_evidence.CLOSURE_QUALIFICATION_SCHEMA
    assert qual['authority_granted'] is False
    assert qual['evidence_only'] is True
    assert qual['qualified'] is True, qual['gaps']
    assert qual['gaps'] == []
    assert qual['checks']['descriptor_valid'] is True
    assert qual['checks']['proposal_bound'] is True
    assert qual['checks']['candidate_valid'] is True
    assert qual['checks']['verification_observed'] is True
    assert qual['checks']['admission_bound'] is True
    assert qual['checks']['run_receipt_bound'] is True
    assert qual['checks']['git_target_contains_candidate'] is True
    assert qual['checks']['backlog_signoff_bound'] is True


def test_refused_landing_records_base_commit_and_diverged_reason(host, monkeypatch, capsys):
    _, repo, _, _, _ = host
    base = _git('rev-parse', 'HEAD', cwd=repo)
    original_admit = relay_mesh.admit_train

    def move_then_admit(train_id, *args, **kwargs):
        (repo / 'other.txt').write_text('concurrent change\n', encoding='utf-8')
        _git('add', 'other.txt', cwd=repo)
        _git('commit', '-m', 'concurrent move', cwd=repo)
        return original_admit(train_id, *args, **kwargs)

    monkeypatch.setattr(relay_mesh, 'admit_train', move_then_admit)
    assert run(host) != 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['status'] == 'LANDING_REFUSED', receipt
    assert receipt['landing']['landed'] is False
    assert receipt['landing']['base_commit'] == base
    assert receipt['landing']['landed_commit'] is None
    assert receipt['landing']['reason'] == 'BASE_REF_DIVERGED'

    train = work_run.train_dir_for('work-one')
    qual = delivery_evidence.qualify_closure(
        train,
        run_receipt=receipt,
        repository_root=repo,
        work_graph=relay_mesh.WORK_GRAPH_FILE,
    )
    codes = {g['code'] for g in qual['gaps']}
    assert qual['qualified'] is False
    assert {'RUN_NOT_SETTLED', 'GIT_TARGET_MISSING_CANDIDATE', 'BACKLOG_NODE_NOT_DONE'} <= codes


def test_advisory_closed_audit_case_alone_lands_nothing_and_fails_closure_qualification(host, monkeypatch, capsys, tmp_path):
    from relay.audit_cases import AuditCases
    from test_audit_cases import bundle as audit_bundle
    root, repo, _, _, _ = host
    base = _git('rev-parse', 'HEAD', cwd=repo)

    # Interrupt a real run right before admission so candidate is accepted, never admitted/landed.
    with monkeypatch.context() as fault:
        def die(tid):
            raise SystemExit('stopped before admission')
        fault.setattr(relay_mesh, 'materialize_admission_evidence', die)
        with pytest.raises(SystemExit):
            run(host)
    capsys.readouterr()

    # Open and close a real advisory audit case (`authority == NONE`) targeting the exact candidate commit/tree.
    train = work_run.train_dir_for('work-one')
    candidate = json.loads((train / 'CANDIDATE_CHANGE.json').read_bytes())
    cases = AuditCases(root / 'advisory-audit-cases', relay_mesh.RELAY_DIR / 'round_table_roster.json')
    req = {
        'case_id': 'advisory-work-one',
        'project': 'repo-one',
        'stage': 'code',
        'exploration': None,
        'objective': 'Advisory audit of candidate',
        'non_goals': ['No landing authority'],
        'obligations': ['Verify candidate diff'],
        'candidate': {'commit': candidate['candidate_commit'], 'tree': candidate['candidate_tree']},
        'scope': {'nodes': ['work-one'], 'trains': []},
        'candidate_artifacts': [{
            'path': 'src/value.txt',
            'git_blob': 'c' * 40,
            'sha256': candidate['diff_sha256'],
            'size_bytes': 12,
            'role': 'candidate-artifact',
            'provenance': 'git-tree:' + candidate['candidate_tree'],
        }],
        'test_execution_sha256': 'e' * 64,
        'implementer': {'agent_id': 'impl', 'model_id': 'gpt-5.6-sol',
                        'runtime_key': 'codex', 'runtime_model': 'gpt-5.6-sol'},
        'auditor': {'agent_id': 'review', 'model_id': 'fable-5',
                    'runtime_key': 'claude', 'runtime_model': 'claude-fable-5'},
    }
    opened = cases.begin(req)
    run_bundle = audit_bundle(tmp_path, opened)
    closed = cases.record(req['case_id'], 1, run_bundle)
    assert closed['status'] == 'CLOSED'
    assert closed['authority'] == 'NONE'

    # Git target ref and train state remain unlanded; closure qualification fails closed.
    assert _git('rev-parse', 'HEAD', cwd=repo) == base
    train_state = json.loads((train / 'STATE.json').read_bytes())
    assert train_state['status'] != 'LANDED'
    qual = delivery_evidence.qualify_closure(
        train,
        repository_root=repo,
        work_graph=relay_mesh.WORK_GRAPH_FILE,
    )
    assert qual['qualified'] is False
    codes = {g['code'] for g in qual['gaps']}
    assert 'MISSING_OR_INVALID_ADMISSION' in codes
    assert 'GIT_TARGET_MISSING_CANDIDATE' in codes
    assert 'BACKLOG_NODE_NOT_DONE' in codes


@pytest.mark.parametrize('mutation,expected_error', [
    ('title', 'WORK_RESUME_EXECUTION_CONFIGURATION_UNAVAILABLE_OR_CHANGED'),
    ('target', 'WORK_RESUME_TARGET_MOVED'),
])
def test_control_file_resume_refuses_non_descriptor_node_change_and_moved_target(
    host, monkeypatch, capsys, mutation, expected_error
):
    _, repo, _, _, _ = host
    base = _git('rev-parse', 'HEAD', cwd=repo)

    with monkeypatch.context() as fault:
        def die(tid):
            raise SystemExit('stopped before admission')
        fault.setattr(relay_mesh, 'materialize_admission_evidence', die)
        with pytest.raises(SystemExit):
            run(host)
    capsys.readouterr()

    train = work_run.train_dir_for('work-one')
    # Presence of WORK_CONTROL.json activates the control-file pre-checks in work_resume.resume_settlement.
    (train / work_control.FILE).write_text(json.dumps({'state': 'PAUSED'}), encoding='utf-8')

    if mutation == 'title':
        graph = json.loads(relay_mesh.WORK_GRAPH_FILE.read_bytes())
        graph['nodes'][0]['title'] = 'Mutated title outside execution descriptor'
        relay_mesh.WORK_GRAPH_FILE.write_text(json.dumps(graph), encoding='utf-8')
    else:
        (repo / 'other.txt').write_text('moved target\n', encoding='utf-8')
        _git('add', 'other.txt', cwd=repo)
        _git('commit', '-m', 'move main before resume', cwd=repo)

    import tare_ops
    assert tare_ops.main(['run', 'work-one', '--repo-root', str(repo), '--resume']) != 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed['status'] == 'FAILED'
    assert expected_error in resumed.get('error', ''), resumed
    if mutation == 'title':
        assert _git('rev-parse', 'HEAD', cwd=repo) == base


@pytest.mark.parametrize('tamper,expected_code', [
    ('proposal', 'PROPOSAL_DESCRIPTOR_MISMATCH'),
    ('acceptance', 'ACCEPTANCE_CANDIDATE_MISMATCH'),
    ('observation', 'VERIFICATION_OBSERVATION_INVALID'),
    ('verdict', 'MISSING_OR_INVALID_ADMISSION'),
    ('git_rewound', 'GIT_TARGET_MISSING_CANDIDATE'),
    ('forged_signoff', 'BACKLOG_SIGNOFF_MISMATCH'),
    ('review_conflict', 'DELIVERY_REVIEW_ACCEPTED_WITH_CONFIRMED_DEFECT'),
])
def test_qualify_closure_detects_tampered_evidence_and_review_conflicts(host, capsys, tamper, expected_code):
    _, repo, _, _, _ = host
    base = _git('rev-parse', 'HEAD', cwd=repo)
    receipt, train = _settled_run(host, capsys)

    if tamper == 'proposal':
        p = train / 'NATIVE_PROPOSAL.json'
        data = json.loads(p.read_bytes())
        data['descriptor_sha256'] = '0' * 64
        p.write_text(json.dumps(data), encoding='utf-8')
    elif tamper == 'acceptance':
        p = train / 'NATIVE_ACCEPTANCE.json'
        data = json.loads(p.read_bytes())
        data['candidate_commit'] = '0' * 40
        p.write_text(json.dumps(data), encoding='utf-8')
    elif tamper == 'observation':
        p = train / 'EXECUTOR_OBSERVATION.json'
        p.write_text('{"corrupt":true}', encoding='utf-8')
    elif tamper == 'verdict':
        (train / 'ADMISSION_VERDICT.json').unlink()
    elif tamper == 'git_rewound':
        _git('reset', '--hard', base, cwd=repo)
    elif tamper == 'forged_signoff':
        graph = json.loads(relay_mesh.WORK_GRAPH_FILE.read_bytes())
        graph['nodes'][0]['completion']['dod_evidence'] = ['relay-signoff:forged']
        graph['nodes'][0]['provenance'] = ['relay-signoff:forged']
        relay_mesh.WORK_GRAPH_FILE.write_text(json.dumps(graph), encoding='utf-8')
    elif tamper == 'review_conflict':
        receipt = dict(receipt, delivery_review={
            'schema': delivery_evidence.SCHEMA,
            'subject': delivery_evidence.subject(receipt),
            'accepted': True,
            'material_rework': False,
            'reference': 'operator review',
            'findings': [{'index': 0, 'disposition': 'confirmed', 'cause': 'implementation', 'correction_reference': None}],
        })

    qual = delivery_evidence.qualify_closure(
        train,
        run_receipt=receipt,
        repository_root=repo,
        work_graph=relay_mesh.WORK_GRAPH_FILE,
    )
    assert qual['qualified'] is False
    assert any(g['code'] == expected_code for g in qual['gaps']), qual['gaps']

    if tamper == 'review_conflict':
        # Withdrawing a conflicting delivery_review excludes it cleanly.
        withdrawn = dict(receipt, delivery_review={
            **receipt['delivery_review'],
            'schema': delivery_evidence.WITHDRAWN_SCHEMA,
            'withdrawal': {'reason': 'entered in error', 'recorded_by': 'operator_tui', 'original_schema': delivery_evidence.SCHEMA},
        })
        qual_after = delivery_evidence.qualify_closure(
            train,
            run_receipt=withdrawn,
            repository_root=repo,
            work_graph=relay_mesh.WORK_GRAPH_FILE,
        )
        assert qual_after['qualified'] is True, qual_after['gaps']
        assert qual_after['checks']['delivery_review_consistent'] is True


def test_codex_regressions_recomputed_admission_train_state_native_acceptance_json_signoff_and_default_repo(host, capsys):
    from relay.train_execution import canonical_json_bytes
    _, repo, _, _, _ = host
    receipt, train = _settled_run(host, capsys)

    # 1. Default repository_root=None resolves via WORK_RUN.json cleanly (no TypeError).
    qual_default = delivery_evidence.qualify_closure(train)
    assert qual_default['qualified'] is True, qual_default['gaps']
    assert qual_default['checks']['train_landed'] is True

    # 2. Substring-spoofed relay-signoff naming another train containing this train_id is rejected.
    graph_orig = relay_mesh.WORK_GRAPH_FILE.read_bytes()
    graph = json.loads(graph_orig)
    orig_signoff = graph['nodes'][0]['completion']['dod_evidence'][-1]
    parsed = json.loads(orig_signoff[len('relay-signoff:'):])
    spoofed = 'relay-signoff:' + json.dumps({**parsed, 'train': parsed['train'] + '-other'}, sort_keys=True)
    graph['nodes'][0]['completion']['dod_evidence'] = [spoofed]
    graph['nodes'][0]['provenance'] = [spoofed]
    relay_mesh.WORK_GRAPH_FILE.write_text(json.dumps(graph), encoding='utf-8')
    qual_spoof = delivery_evidence.qualify_closure(train, work_graph=relay_mesh.WORK_GRAPH_FILE)
    assert any(g['code'] == 'BACKLOG_SIGNOFF_MISMATCH' for g in qual_spoof['gaps']), qual_spoof['gaps']
    relay_mesh.WORK_GRAPH_FILE.write_bytes(graph_orig)

    # 3. Incomplete settlement (STATE.json = READY_FOR_LANDING) fails closed even when run_receipt & work_graph are omitted.
    state_path = train / 'STATE.json'
    state_orig = state_path.read_bytes()
    st = json.loads(state_orig)
    st['status'] = 'READY_FOR_LANDING'
    state_path.write_text(json.dumps(st), encoding='utf-8')
    qual_incomplete = delivery_evidence.qualify_closure(train, repository_root=repo)
    assert qual_incomplete['qualified'] is False
    assert any(g['code'] == 'TRAIN_STATE_NOT_LANDED' for g in qual_incomplete['gaps'])
    state_path.write_bytes(state_orig)

    # 4. Deleted NATIVE_ACCEPTANCE.json fails closed on a native run.
    acc_path = train / 'NATIVE_ACCEPTANCE.json'
    acc_orig = acc_path.read_bytes()
    acc_path.unlink()
    qual_no_acc = delivery_evidence.qualify_closure(train, repository_root=repo)
    assert qual_no_acc['qualified'] is False
    assert any(g['code'] == 'NATIVE_ACCEPTANCE_MISSING' for g in qual_no_acc['gaps'])
    acc_path.write_bytes(acc_orig)

    # 5. Canonical forged ADMISSION_VERDICT with ADMITTED over failed LANDING_EVIDENCE check fails recomputation.
    import hashlib
    ev_path = train / 'LANDING_EVIDENCE.json'
    vd_path = train / 'ADMISSION_VERDICT.json'
    ev_orig, vd_orig = ev_path.read_bytes(), vd_path.read_bytes()
    ev_payload = json.loads(ev_orig)
    ev_payload['checks']['secrets_clear'] = False
    ev_bytes = canonical_json_bytes(ev_payload)
    ev_path.write_bytes(ev_bytes)
    vd_payload = json.loads(vd_orig)
    vd_payload['evidence_sha256'] = hashlib.sha256(ev_bytes).hexdigest()
    vd_path.write_bytes(canonical_json_bytes(vd_payload))
    qual_forged = delivery_evidence.qualify_closure(train, repository_root=repo)
    assert qual_forged['qualified'] is False
    assert any(g['code'] == 'ADMISSION_RECOMPUTATION_MISMATCH' for g in qual_forged['gaps']), qual_forged['gaps']
    ev_path.write_bytes(ev_orig)
    vd_path.write_bytes(vd_orig)

    # 6. Omitted repository_root with no WORK_RUN.json fails cleanly with REPOSITORY_ROOT_REQUIRED (never crashes).
    origin_path = train / 'WORK_RUN.json'
    origin_orig = origin_path.read_bytes()
    origin_path.unlink()
    qual_no_repo = delivery_evidence.qualify_closure(train)
    assert qual_no_repo['qualified'] is False
    assert any(g['code'] == 'REPOSITORY_ROOT_REQUIRED' for g in qual_no_repo['gaps'])
    origin_path.write_bytes(origin_orig)
