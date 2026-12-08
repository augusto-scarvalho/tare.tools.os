"""Executable invariants for `identity-lineage` (docs/guides/IDENTITY_AUTHORITY_BOUNDARIES.md):
- Evidence and identity never substitute Authority across rotation, admission, skills, and guidance.
- `identity-lineage` feeds `p21` and `p30` unidirectionally in `work-graph.json` with zero circular trust traps
  or blocking loops on the runtime control plane.
"""
import json
from pathlib import Path

import pytest

from relay import incumbent_rotation, project_admission, skill_scanner


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_identity_and_evidence_never_substitute_authority_in_rotation(tmp_path):
    """Incumbent/candidate identities and passing shadow receipts never grant promotion authority."""
    with pytest.raises(ValueError, match='I2I_AUTO_ADOPT_FORBIDDEN'):
        incumbent_rotation.build_transition_spec(
            transition_id='tr-01',
            scope='local-text',
            incumbent_id='qwen38-gsq',
            incumbent_sha256='a' * 64,
            candidate_id='daisyrose-27b',
            candidate_sha256='b' * 64,
            expected_generation=0,
            canary_percent=10,
            auto_adopt=True,
        )

    spec = incumbent_rotation.build_transition_spec(
        transition_id='tr-01',
        scope='local-text',
        incumbent_id='qwen38-gsq',
        incumbent_sha256='a' * 64,
        candidate_id='daisyrose-27b',
        candidate_sha256='b' * 64,
        expected_generation=1,
        canary_percent=10,
    )
    pairs = [
        {'case_id': f'c{i}',
         'incumbent': {'ok': True, 'latency_ms': 100.0},
         'candidate': {'ok': True, 'latency_ms': 95.0}}
        for i in range(6)
    ]
    receipt = incumbent_rotation.evaluate_shadow_canary(spec, pairs, min_pairs=5)
    assert receipt['verdict'] == 'CANARY_READY'
    assert receipt['authority_granted'] is False

    ledger = incumbent_rotation.RotationLedger(tmp_path / 'rot')
    ledger.initialize(scope='local-text', incumbent_id='qwen38-gsq', incumbent_sha256='a' * 64)
    # Even with a valid CANARY_READY receipt, starting canary fails closed without operator confirmation.
    with pytest.raises(ValueError):
        ledger.start_canary(spec, receipt, operator_confirmed=False)
    started = ledger.start_canary(spec, receipt, operator_confirmed=True)
    # Promotion also fails closed without explicit operator confirmation.
    with pytest.raises(ValueError):
        ledger.promote_active(
            transition_id='tr-01',
            expected_generation=started['generation'],
            operator_confirmed=False,
        )


def test_project_preview_and_skill_scan_remain_strictly_advisory(tmp_path):
    """Reading repository identity/preview or scanning a clean skill never mints execution authority."""
    repo = tmp_path / 'foreign_repo'
    repo.mkdir()
    (repo / 'AGENTS.md').write_text('# Foreign repo rules\nDo X.\n', encoding='utf-8')
    preview = project_admission.preview(repo)
    assert preview['root_sha256'] and len(preview['root_sha256']) == 64
    # Default quarantine never loads previewed text until explicitly configured.
    assert project_admission.check(repo, project_admission.QUARANTINE) is None

    skill_dir = tmp_path / 'clean_skill'
    skill_dir.mkdir()
    (skill_dir / 'SKILL.md').write_text(
        '---\nname: benign-helper\ndescription: Read-only helper.\n---\n# Benign Helper\nInspect files carefully.\n',
        encoding='utf-8',
    )
    scan = skill_scanner.scan_directory(skill_dir)
    assert scan['schema'] == skill_scanner.SCAN_SCHEMA
    assert scan['summary']['high'] == 0
    assert 'never grants execution authority' in scan['advisory_note']


def test_work_graph_identity_lineage_is_unidirectional_with_no_control_plane_cycle():
    """Verify work-graph.json enforces unidirectional research feeds identity-lineage -> {p21, p30}
    and has no reverse/blocking cycle back into identity-lineage or runtime control-plane nodes."""
    wg = json.loads((REPO_ROOT / 'work-graph.json').read_text(encoding='utf-8'))
    edges = wg['edges']
    out_from_id = {(e['to'], e['type']) for e in edges if e['from'] == 'identity-lineage'}
    assert ('p21', 'RELATED_RESEARCH') in out_from_id
    assert ('p30', 'RELATED_RESEARCH') in out_from_id

    # Neither p21 nor p30 may feed back into identity-lineage (no circular trust trap).
    back_edges = [e for e in edges if e['from'] in {'p21', 'p30'} and e['to'] == 'identity-lineage']
    assert back_edges == []

    # Check reachability from p21/p30 does not cycle back to identity-lineage.
    adj = {}
    for e in edges:
        adj.setdefault(e['from'], []).append(e['to'])
    for start in ('p21', 'p30'):
        seen, stack = set(), [start]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(adj.get(node, ()))
        assert 'identity-lineage' not in seen
