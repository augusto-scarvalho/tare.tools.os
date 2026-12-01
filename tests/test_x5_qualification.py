"""X5 qualification across OS test-selection pilot, SpecGraph scoped C5 gate, and total delivery cost (Q-03/Q-04/Q-05)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from relay import test_selection_pilot as pilot

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def isolated_project(tmp_path, monkeypatch):
    storage = tmp_path / 'storage'
    monkeypatch.setattr(pilot.native_installation, 'storage_root', lambda: storage)
    root = tmp_path / 'project'
    root.mkdir()
    return root


def test_q04_delivery_cost_aggregation_preserves_unknowns_and_surfaces_in_usage(isolated_project):
    """Q-04: aggregate all 8 delivery-cost phases without coercing missing values to zero."""
    started = pilot.start(
        isolated_project,
        [sys.executable, '-m', 'pytest', '-q'],
        mandatory=['tests/test_req.py::test_req'],
        now=100,
    )
    pilot_id = started['wrapper_argv'][-1]

    # Run 1: partial phase timings (capture/invalidation/correction remain UNKNOWN).
    pilot.begin_run(pilot_id, now=101)
    summary_partial = pilot.record_observation(
        pilot_id,
        {
            'complete': True,
            'omitted': False,
            'seconds': 2.5,
            'full_seconds': 2.0,
            'selected_seconds': None,
            'mode': 'shadow',
            'reason_codes': ['BASELINE_CAPTURED'],
            'capture_seconds': None,
            'recapture_seconds': 0.0,
            'selection_seconds': 0.25,
            'execution_seconds': 2.0,
            'invalidation_seconds': None,
            'retry_seconds': 0.0,
            'correction_seconds': None,
            'audit_seconds': 0.0,
            'baseline_comparable': False,
            'net_operational_savings': None,
        },
        now=102,
    )
    dc = summary_partial['delivery_cost']
    assert dc['status'] == 'UNKNOWN'
    assert dc['total_seconds'] is None
    assert dc['baseline_comparable'] is False
    assert dc['net_operational_savings'] is None
    assert dc['coverage']['selection'] == 'OBSERVED'
    assert dc['coverage']['execution'] == 'OBSERVED'
    assert dc['coverage']['capture'] == 'UNKNOWN'
    assert dc['coverage']['invalidation'] == 'UNKNOWN'
    assert dc['coverage']['correction'] == 'UNKNOWN'
    assert dc['components_seconds']['selection'] == pytest.approx(0.25)
    assert dc['components_seconds']['capture'] is None
    assert summary_partial['seconds'] == pytest.approx(2.5)  # never double-counted

    # Run 2: confirmed omission retires the pilot and exposes reason_codes + omitted test + delivery cost in /usage.
    pilot.begin_run(pilot_id, now=103)
    summary_omitted = pilot.record_observation(
        pilot_id,
        {
            'complete': True,
            'omitted': True,
            'seconds': 3.0,
            'full_seconds': 2.5,
            'mode': 'shadow',
            'reason_codes': ['OMITTED_FAILURE'],
            'omitted_tests': ['tests/test_other.py::test_missed'],
            'capture_seconds': 0.5,
            'recapture_seconds': 0.1,
            'selection_seconds': 0.35,
            'execution_seconds': 2.5,
            'invalidation_seconds': 0.0,
            'retry_seconds': 0.2,
            'correction_seconds': 0.4,
            'audit_seconds': 0.5,
            'baseline_comparable': False,
            'net_operational_savings': None,
        },
        now=104,
    )
    # Run 1 had unknown capture/invalidation/correction so cumulative totals stay UNKNOWN for those three.
    dc_after = summary_omitted['delivery_cost']
    assert dc_after['status'] == 'UNKNOWN'
    assert dc_after['total_seconds'] is None
    assert dc_after['components_seconds']['selection'] == pytest.approx(0.60)
    assert dc_after['components_seconds']['execution'] == pytest.approx(4.5)
    assert dc_after['components_seconds']['recapture'] == pytest.approx(0.1)
    assert dc_after['components_seconds']['retry'] == pytest.approx(0.2)
    assert dc_after['components_seconds']['audit'] == pytest.approx(0.5)
    assert dc_after['components_seconds']['capture'] is None

    rows = pilot.usage_rows(isolated_project, now=105)
    assert len(rows) == 1
    body = rows[0]['body']
    assert rows[0]['label'] == 'Test selection · REVIEW_REQUIRED'
    assert 'Delivery cost: observed=' in body
    assert 'selection 0.600 s' in body
    assert 'audit 0.500 s' in body
    assert 'unknown=capture, invalidation, correction' in body
    assert 'Reasons: BASELINE_CAPTURED, OMITTED_FAILURE' in body
    assert 'Example omitted test: tests/test_other.py::test_missed' in body
    assert 'full configured check remains authoritative; net savings Unknown' in body


def test_q04_complete_eight_phase_observations_sum_total_without_claiming_savings(isolated_project):
    """Q-04: when all 8 phases are observed, total_seconds sums accurately while net_savings remains None."""
    started = pilot.start(isolated_project, [sys.executable, '-m', 'pytest', '-q'], now=200)
    pilot_id = started['wrapper_argv'][-1]
    pilot.begin_run(pilot_id, now=201)
    summary = pilot.record_observation(
        pilot_id,
        {
            'complete': True,
            'omitted': False,
            'seconds': 5.0,
            'full_seconds': 2.0,
            'selected_seconds': 0.5,
            'mode': 'canary',
            'capture_seconds': 1.0,
            'recapture_seconds': 0.2,
            'selection_seconds': 0.3,
            'execution_seconds': 0.5,
            'invalidation_seconds': 0.1,
            'retry_seconds': 0.4,
            'correction_seconds': 0.5,
            'audit_seconds': 2.0,
            'baseline_comparable': False,
            'net_operational_savings': None,
        },
        now=202,
    )
    dc = summary['delivery_cost']
    assert dc['status'] == 'OBSERVED_WITHOUT_COMPARABLE_BASELINE'
    assert dc['total_seconds'] == pytest.approx(5.0)
    assert all(v == 'OBSERVED' for v in dc['coverage'].values())
    assert dc['baseline_comparable'] is False
    assert dc['net_operational_savings'] is None
    assert summary['net_savings'] is None
    body = pilot.usage_rows(isolated_project, now=203)[0]['body']
    assert 'unknown=none' in body
    assert 'capture 1.000 s' in body
    assert 'audit 2.000 s' in body


def test_q03_scoped_c5_executor_verification_positive_and_invalid_evidence_rejection(tmp_path, monkeypatch):
    """Q-03: real OS+Kernel+SpecGraph scoped C5 gate approves verified scope and rejects tampering."""
    selection = pytest.importorskip('specgraph.test_selection')
    evidence = pytest.importorskip('specgraph.evidence')
    x5_scope = pytest.importorskip('specgraph.x5_scope')
    managed_work = pytest.importorskip('compute_plane.managed_work')
    managed_process = pytest.importorskip('compute_plane.managed_process')

    root = tmp_path.resolve()
    project = root.as_posix()
    files = {
        'src/calc/__init__.py': 'def value():\n    return 1\n',
        'tests/test_trace.py': (
            'import calc\n'
            'def test_trace():\n'
            '    assert calc.value() == 1\n'
        ),
        'tests/test_static.py': (
            'from calc import value\n'
            'COLLECTED = value()\n'
            'def test_static():\n'
            '    assert COLLECTED == 1\n'
        ),
        'tests/test_required.py': 'def test_required():\n    assert 2 + 2 == 4\n',
        'tests/test_unrelated.py': 'def test_unrelated():\n    assert True\n',
        'pyproject.toml': '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        'SPEC.md': 'AC-1: fixture returns 1.\n',
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    specgraph_src = str(Path(selection.__file__).resolve().parents[1])
    monkeypatch.setenv('PYTHONPATH', specgraph_src)
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')
    for var in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS'):
        monkeypatch.delenv(var, raising=False)

    def sha(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    def digest(obj) -> str:
        return sha(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                              separators=(',', ':'), allow_nan=False).encode())

    baseline = selection.capture(root, root / 'baseline.json', pytest_args=['tests'])
    assert baseline['suite_returncode'] == 0 and len(baseline['tests']) == 4

    source = root / 'src/calc/__init__.py'
    source.write_text('def value():\n    return 1 + 0\n', encoding='utf-8')
    changed = ['src/calc/__init__.py:2']
    mandatory = ['tests/test_required.py::test_required']
    selected = sorted([
        'tests/test_trace.py::test_trace',
        'tests/test_static.py::test_static',
        *mandatory,
    ])

    # Without C5 evidence, recommendation MUST stay FULL_SUITE.
    no_c5 = selection.recommend_from_receipt(changed, baseline, root=root, mandatory=mandatory)
    assert no_c5['mode'] == 'FULL_SUITE'
    assert no_c5['policy_tests'] == selected

    target_path = root / 'target.json'
    observations = []

    def kernel_runner(argv, *, cwd, timeout, env, **kwargs):
        child_env = dict(env, PYTHONPATH=specgraph_src, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        meta, stdout, stderr = managed_process.run_pipe_process(
            argv, cwd=cwd, timeout=timeout, env=child_env,
        )
        assert meta['started'] and meta['cleanup_verified']
        assert meta['exit_code'] == 0, (meta, stdout, stderr)
        observations.append((tuple(argv), dict(meta), sha(stdout), sha(stderr)))
        return subprocess.CompletedProcess(argv, meta['exit_code'], stdout, stderr)

    command = (sys.executable, '-m', 'specgraph.cli', '--root', str(root),
               'capture-tests', str(target_path), '--test-path', 'tests')
    progress = managed_work.observe_work_progress(
        workspace=root,
        exit_criteria=['AC-1'],
        checks=[managed_work.VerificationCommand('AC-1', command, timeout_seconds=90)],
        tracked_paths=sorted(files),
        runner=kernel_runner,
    )
    assert progress.remaining_obligations == 0 and progress.verified_evidence_count == 1
    receipt_path = root / 'kernel-receipt.json'
    receipt_path.write_bytes(progress.evidence_bytes)
    target = json.loads(target_path.read_text(encoding='utf-8'))

    def current():
        fps = selection._files(root)
        spec_sha = sha((root / 'SPEC.md').read_bytes())
        return {
            'snapshot': {'repository': project, 'revision_seq': 2, 'content_hash': digest(fps)},
            'config_sha256': sha(json.dumps({k: v for k, v in fps.items()
                                             if Path(k).suffix in selection.CONFIG}, sort_keys=True).encode()),
            'environment_sha256': sha(json.dumps(selection._environment(), sort_keys=True).encode()),
            'source_hashes': {f'{project}:SPEC.md': spec_sha},
            'criterion_hashes': {f'{project}:SPEC.md#AC-1': spec_sha},
            'dependency_hashes': {f'{project}:{k}': v for k, v in fps.items()},
            'artifact_hashes': {p.as_uri(): sha(p.read_bytes()) for p in (target_path, receipt_path)},
        }

    scope = x5_scope.build_x5_scope(root, changed, baseline, selected, mandatory)
    observed = current()
    record = {
        'schema': 'tare.tools/execution-evidence/1',
        'evidence_id': 'os-x5-q03',
        'executor': 'os-kernel-custody',
        'observed_at': '2026-11-30',
        'relation': 'EXECUTED_COVERAGE',
        'outcome': 'PASSED',
        'command': list(command),
        **{k: observed[k] for k in ('snapshot', 'config_sha256', 'environment_sha256',
                                    'source_hashes', 'criterion_hashes', 'artifact_hashes')},
        'dependencies': {'complete': True, 'hashes': observed['dependency_hashes']},
        'coverage': {
            'method': 'Kernel-contained target capture',
            'tests': [f'{project}:{t}' for t in target['tests']],
            'symbols': sorted({f'{project}:{b}' for blocks in target['executed_blocks'].values() for b in blocks}),
        },
        'x5_scope_sha256': digest(scope),
        'attestation_ref': receipt_path.as_uri(),
    }
    accepted_subject = evidence.evidence_payload_sha256(record)
    accepted_observed = digest(observed)

    def strict_verifier(claim):
        ok = (
            evidence.evidence_payload_sha256(claim) == accepted_subject
            and claim.get('attestation_ref') == receipt_path.as_uri()
            and sha(receipt_path.read_bytes()) == progress.evidence_sha256
            and digest(current()) == accepted_observed
        )
        return evidence.AttestationVerdict(
            'VERIFIED' if ok else 'REJECTED',
            accepted_subject,
            receipt_path.as_uri(),
            'os-kernel-custody',
        )

    # Qualified positive case.
    approved = selection.recommend_from_receipt(
        changed, baseline, root=root, mandatory=mandatory,
        c5_evidence=record, c5_current=current(), attestation_verifier=strict_verifier,
    )
    assert approved['mode'] == 'SELECTIVE_SCOPED_C5'
    assert approved['tests'] == selected
    assert mandatory[0] in approved['tests']

    # Invalid evidence rejection: forged claim, tampered artifact, or mutated source must fall back to FULL_SUITE.
    forged = dict(record, evidence_id='forged-claim')
    assert selection.recommend_from_receipt(
        changed, baseline, root=root, mandatory=mandatory,
        c5_evidence=forged, c5_current=current(), attestation_verifier=strict_verifier,
    )['mode'] == 'FULL_SUITE'

    saved_bytes = target_path.read_bytes()
    target_path.write_bytes(saved_bytes + b' ')
    assert selection.recommend_from_receipt(
        changed, baseline, root=root, mandatory=mandatory,
        c5_evidence=record, c5_current=current(), attestation_verifier=strict_verifier,
    )['mode'] == 'FULL_SUITE'
    target_path.write_bytes(saved_bytes)

    source.write_text('def value():\n    return 2\n', encoding='utf-8')
    assert selection.recommend_from_receipt(
        changed, baseline, root=root, mandatory=mandatory,
        c5_evidence=record, c5_current=current(), attestation_verifier=strict_verifier,
    )['mode'] == 'FULL_SUITE'


def test_q05_specgraph_records_explicit_evidence_based_decision():
    """Q-05: pinned SpecGraph spec documents the explicit rejection of broad selective replacement."""
    spec_path = REPO_ROOT / 'satellites' / 'tare.tools.specgraph' / 'docs' / 'specs' / 'SPEC-SPECGRAPH-X5.md'
    if not spec_path.is_file():
        pytest.skip('satellites/tare.tools.specgraph submodule docs not checked out')
    text = spec_path.read_text(encoding='utf-8')
    assert '## Current technical decision: 2026-10-14' in text
    assert 'Reject broad adoption of the strategy in this cycle.' in text
    assert 'tools.x5_campaign.delivery_cost' in text
