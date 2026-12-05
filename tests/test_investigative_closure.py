"""Tests for the generic OS non-landing investigative closure contract (`tare.tools/investigative-closure/1`)."""
from __future__ import annotations

from pathlib import Path
import pytest

from relay import investigative_closure as ic


def _write_fixture(tmp_path: Path, name: str, content: bytes) -> Path:
    fixtures = tmp_path / 'inputs'
    fixtures.mkdir(parents=True, exist_ok=True)
    path = fixtures / name
    path.write_bytes(content)
    return path


def _valid_base_report(orig: dict) -> dict:
    return {
        'schema': ic.CLOSURE_SCHEMA,
        'profile': 'generic-offline-investigation-v1',
        'objective': 'Inspect target artifact',
        'status': 'COMPLETE',
        'authority_granted': False,
        'effects_authorized': False,
        'landing_performed': False,
        'model_self_attestation_forbidden': True,
        'originals_verified_unchanged': True,
        'originals': [orig],
        'observations': [
            {
                'kind': 'header',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': 'inspector',
                'tool_version': '1.0',
                'summary': 'Observed header bytes',
                'evidence_ref': {'file_offset': 0, 'byte_len': min(16, orig['size_bytes'])},
            },
        ],
        'hypotheses': [],
        'unknowns': [],
        'limitations': [],
        'next_actions': [],
        'unsupported_reason': None,
        'timeout': False,
        'transitive_effects': [],
        'artifact_refs': [],
        'hard_vetoes': [],
    }


def test_custody_must_be_strictly_outside_original_directory(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'sample.dat', b'0123456789abcdef')
    originals = ic.snapshot_originals([target])

    with pytest.raises(ValueError, match='strictly outside'):
        ic.validate_custody_dir(target.parent, originals)

    nested = target.parent / 'custody_inside'
    with pytest.raises(ValueError, match='strictly outside'):
        ic.validate_custody_dir(nested, originals)
    assert not nested.exists()

    with pytest.raises(ValueError, match='must not enclose'):
        ic.validate_custody_dir(tmp_path, originals)

    ok_dir = ic.validate_custody_dir(tmp_path / 'custody_ext', originals)
    assert ok_dir.is_dir()


def test_origin_mutated_hard_veto_forces_failed_status(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'sample.dat', b'0123456789abcdef')
    originals = ic.snapshot_originals([target])

    target.write_bytes(target.read_bytes() + b'TAMPER')

    report = ic.seal_investigation(
        custody_dir=tmp_path / 'custody',
        profile='generic-offline-investigation-v1',
        objective='Detect original tampering',
        originals=originals,
        status='COMPLETE',
        observations=[],
    )
    assert report['status'] == 'FAILED'
    assert report['originals_verified_unchanged'] is False
    assert any(v['code'] == 'ORIGIN_MUTATED' for v in report['hard_vetoes'])
    assert report['landing_performed'] is False
    assert report['authority_granted'] is False


def test_validate_closure_report_enforces_all_hard_vetoes(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'mini.bin', b'0123456789abcdef')
    orig = ic.snapshot_originals([target])[0]

    assert ic.validate_closure_report(_valid_base_report(orig)) == []

    rep = _valid_base_report(orig)
    rep['landing_performed'] = True
    assert any(v['code'] == 'INVARIANT_VIOLATION' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['timeout'] = True
    assert any(v['code'] == 'HARD_VETO_UNSUPPORTED_AS_COMPLETE' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['unsupported_reason'] = 'Format not supported'
    assert any(v['code'] == 'HARD_VETO_UNSUPPORTED_AS_COMPLETE' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['unknowns'] = ['Incomplete index']
    assert any(v['code'] == 'HARD_VETO_UNKNOWNS_WITH_COMPLETE' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['observations'][0]['evidence_ref'] = {'file_offset': 10, 'byte_len': 20}
    assert any(v['code'] == 'HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['observations'][0]['evidence_ref'] = {'query_artifact': 'queries/nonexistent.json'}
    assert any(v['code'] == 'HARD_VETO_UNGROUNDED_OBSERVATION' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['observations'][0]['sha256'] = '0' * 64
    assert any(v['code'] == 'HARD_VETO_UNGROUNDED_OBSERVATION' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['hypotheses'] = [{'claim': 'Unverified guess', 'epistemic_status': 'OBSERVED_FACT', 'verified': True}]
    assert any(v['code'] == 'HARD_VETO_HYPOTHESIS_AS_FACT' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['hypotheses'] = [{'claim': 'Tentative inference', 'basis': 'headers', 'epistemic_status': 'HYPOTHESIS', 'verified': False}]
    assert ic.validate_closure_report(rep) == []
    dossier = ic.render_dossier(rep)
    assert '## Hypotheses' in dossier
    assert 'Tentative inference' in dossier
