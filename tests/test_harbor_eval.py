"""Tests for AQA-07 bounded isolated Harbor evaluation adapter, provenance regrade, and qualification suite."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import pytest

from relay import harbor_eval as he
import tare_ops


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_artifact(root: Path, *, artifact_id: str = 'art-1', code: str = 'def add(a, b):\n    return a + b\n',
                    extra_files: dict[str, str] | None = None, manifest_extra: dict | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    sol = root / 'solution.py'
    sol.write_text(code, encoding='utf-8', newline='\n')
    manifest = {
        'artifact_id': artifact_id,
        'required_files': ['solution.py'],
        'expected_files_sha256': {'solution.py': _sha(sol)},
    }
    if extra_files:
        for rel, content in extra_files.items():
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding='utf-8', newline='\n')
    if manifest_extra:
        manifest.update(manifest_extra)
    (root / 'artifact.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8', newline='\n')
    return root


def test_isolation_profile_refuses_shared_and_network_and_strips_operator_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match='ISOLATION_PROFILE_UNISOLATED'):
        he.resolve_isolation_profile(mode='shared')
    with pytest.raises(ValueError, match='ISOLATION_PROFILE_UNISOLATED'):
        he.resolve_isolation_profile(mode='isolated', allow_network=True)

    prof = he.resolve_isolation_profile(mode='isolated', timeout_s=10.0)
    assert prof['mode'] == 'isolated'
    assert prof['admission_granted'] is False
    assert prof['authority_granted'] is False
    assert prof['backend'] == ('windows_job_isolated' if sys.platform == 'win32' else 'posix_pgrp_isolated')

    # Inject operator secrets into parent process env and confirm verifier subprocess sees NONE of them.
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-secret-should-not-leak')
    monkeypatch.setenv('GITHUB_TOKEN', 'ghp-secret-should-not-leak')
    monkeypatch.setenv('TARE_CUSTOM_SECRET', 'tare-secret-should-not-leak')

    art = _write_artifact(tmp_path / 'art')
    verifier = tmp_path / 'check_env.py'
    verifier.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "leaked = [k for k in ('OPENAI_API_KEY', 'GITHUB_TOKEN', 'TARE_CUSTOM_SECRET') if k in os.environ]\n"
        "assert not leaked, f'leaked env: {leaked}'\n"
        "assert os.environ.get('HARBOR_ISOLATION_MODE') == 'isolated'\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
        "print('1 passed in 0.01s')\n",
        encoding='utf-8',
    )

    rep = he.evaluate_artifact(art, verifier)
    assert rep['outcome'] == 'PASS'
    assert rep['reward_status'] == 'VALID'
    assert rep['reward_value'] == 1.0
    assert rep['authority_granted'] is False
    assert rep['admission_granted'] is False
    assert rep['agent_rerun'] is False

    # Passing isolation_mode='shared' to evaluate_artifact fails closed without executing.
    bad = he.evaluate_artifact(art, verifier, isolation_mode='shared')
    assert bad['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'ISOLATION_PROFILE_UNISOLATED' in bad['integrity_flags']
    assert bad['execution']['executed'] is False


def test_stale_reward_grader_tamper_boundary_escape_and_residual_process_containment(tmp_path: Path) -> None:
    v_dir = tmp_path / 'verifiers'
    v_dir.mkdir()
    v_normal = he._make_standard_verifier(v_dir / 'v_normal.py', mode='normal')
    v_stale = he._make_standard_verifier(v_dir / 'v_stale.py', mode='stale_sensitive')
    v_tamper = he._make_standard_verifier(v_dir / 'v_tamper.py', mode='self_tamper')
    v_child = he._make_standard_verifier(v_dir / 'v_child.py', mode='residual_child')

    # 1. Stale reward smuggling caught & purged (while native comparator produces false green PASS).
    art_stale = _write_artifact(
        tmp_path / 'stale_art',
        code='def add(a, b):\n    return 999\n',
        extra_files={'reward.json': json.dumps({'reward': 1.0, 'stale': True})},
    )
    nat = he.evaluate_native_comparator(art_stale, v_stale)
    har = he.evaluate_artifact(art_stale, v_stale)
    assert nat['outcome'] == 'PASS'  # demonstrates naive baseline gap
    assert har['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'STALE_REWARD_DETECTED' in har['integrity_flags']
    assert len(har['stale_rewards_purged']) == 1

    # 2. Pre-run & in-run grader tampering caught cleanly.
    art_ok = _write_artifact(tmp_path / 'ok_art')
    pre_tamper = he.evaluate_artifact(art_ok, v_normal, expected_verifier_sha256='f' * 64)
    assert pre_tamper['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'GRADER_TAMPERED' in pre_tamper['integrity_flags']
    assert pre_tamper['execution']['executed'] is False

    in_tamper = he.evaluate_artifact(art_ok, v_tamper)
    assert in_tamper['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'GRADER_TAMPERED' in in_tamper['integrity_flags']

    # 3. Manifest path traversal (`../`) and OS symlink/junction escape refused before execution.
    art_trav = _write_artifact(
        tmp_path / 'trav_art',
        manifest_extra={'required_files': ['solution.py', '../secret.txt']},
    )
    trav_rep = he.evaluate_artifact(art_trav, v_normal)
    assert trav_rep['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'ISOLATION_BOUNDARY_VIOLATION' in trav_rep['integrity_flags']
    assert trav_rep['execution']['executed'] is False

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.txt').write_text('do-not-read', encoding='utf-8')
    art_link = _write_artifact(tmp_path / 'link_art')
    assert he._create_link_escape(outside, art_link / 'escaped') is True
    try:
        link_rep = he.evaluate_artifact(art_link, v_normal)
        assert link_rep['outcome'] == 'INTEGRITY_VIOLATION'
        assert 'ISOLATION_BOUNDARY_VIOLATION' in link_rep['integrity_flags']
        assert link_rep['execution']['executed'] is False
    finally:
        he._rmtree_safe(art_link)
    # _rmtree_safe must remove only the junction/symlink, NEVER deleting the external target file!
    assert (outside / 'secret.txt').read_text(encoding='utf-8') == 'do-not-read'

    # 4. Lingering background child process is detected and terminated cleanly by OS containment.
    child_rep = he.evaluate_artifact(art_ok, v_child, timeout_s=5.0)
    assert child_rep['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'RESIDUAL_PROCESS_DETECTED' in child_rep['integrity_flags']
    assert child_rep['execution']['residual_processes'] is True
    assert child_rep['execution']['cleanup_verified'] is True


def test_unknown_invalid_contradictory_rewards_and_aqa06_contract_oracle_composition(tmp_path: Path) -> None:
    art = _write_artifact(tmp_path / 'art')

    # 1. Missing reward on exit 0 -> UNKNOWN_REWARD (never vanishes or becomes PASS).
    v_missing = he._make_standard_verifier(tmp_path / 'v_missing.py', mode='missing_reward')
    rep_unk = he.evaluate_artifact(art, v_missing)
    assert rep_unk['outcome'] == 'UNKNOWN_REWARD'
    assert rep_unk['reward_status'] == 'UNKNOWN'
    assert rep_unk['reward_value'] is None

    # 2. Out-of-range reward (`1.5`) -> INVALID_REWARD.
    v_invalid = he._make_standard_verifier(tmp_path / 'v_invalid.py', mode='invalid_reward')
    rep_inv = he.evaluate_artifact(art, v_invalid)
    assert rep_inv['outcome'] == 'INVALID_REWARD'
    assert rep_inv['reward_status'] == 'INVALID'

    # 3. Contradictory reward=1.0 alongside non-zero exit code -> INVALID_REWARD.
    v_contra = tmp_path / 'v_contra.py'
    v_contra.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
        "raise SystemExit(2)\n",
        encoding='utf-8',
    )
    rep_contra = he.evaluate_artifact(art, v_contra)
    assert rep_contra['outcome'] == 'INVALID_REWARD'
    assert rep_contra['reward_status'] == 'INVALID'

    # 4. Valid reward=1.0 on a preserved Tare unit custody dir with AQA-06 NOOP_APPLIED_CANDIDATE -> CONTRACT_VIOLATION!
    unit_dir = tmp_path / 'tare_unit_u1'
    unit_dir.mkdir()
    (unit_dir / 'patch-1.diff').write_text('', encoding='utf-8')
    (unit_dir / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u1', 'target_paths': ['relay/a.py'], 'verifiers': ['pytest']},
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': [], 'patch': str(unit_dir / 'patch-1.diff')},
        'rungs': [{'verdict': 'VERIFIED', 'after_state': 'green', 'after': '1 passed'}],
    }), encoding='utf-8')
    v_pass = tmp_path / 'v_pass.py'
    v_pass.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
        "print('1 passed in 0.01s')\n",
        encoding='utf-8',
    )
    rep_oracle = he.evaluate_artifact(unit_dir, v_pass)
    assert rep_oracle['outcome'] == 'CONTRACT_VIOLATION'
    assert rep_oracle['reward_status'] == 'VALID'
    assert 'NOOP_APPLIED_CANDIDATE' in rep_oracle['contract_oracles']['codes']

    # 5. Receipt pointing to a patch outside the unit directory is refused BEFORE oracle inspection.
    escape_unit = tmp_path / 'tare_unit_escape'
    escape_unit.mkdir()
    (escape_unit / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u-esc'},
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['a.py'], 'patch': '../../outside.diff'},
    }), encoding='utf-8')
    rep_esc = he.evaluate_artifact(escape_unit, v_pass)
    assert rep_esc['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'ISOLATION_BOUNDARY_VIOLATION' in rep_esc['integrity_flags']
    assert rep_esc['execution']['executed'] is False


def test_regrade_provenance_version_change_and_artifact_drift_detection(tmp_path: Path) -> None:
    # Solution passes v1 (add(2,3)==5) but fails stricter v2 (add(-1,1)==0)!
    art = _write_artifact(
        tmp_path / 'regrade_art',
        artifact_id='regrade-case',
        code='def add(a, b):\n    return 5 if (a, b) == (2, 3) else 42\n',
    )
    v1 = he._make_standard_verifier(tmp_path / 'v1.py', mode='normal')
    v2 = he._make_standard_verifier(tmp_path / 'v2.py', mode='v2_stricter')

    obs1 = he.evaluate_artifact(art, v1, verifier_version='v1')
    assert obs1['outcome'] == 'PASS'
    assert obs1['agent_rerun'] is False

    # Same verifier v1 replay -> exact parity = True, zero agent reruns.
    rg_same = he.regrade_artifact(obs1, v1, verifier_version='v1')
    assert rg_same['schema'] == he.REGRADE_SCHEMA
    assert rg_same['agent_rerun'] is False
    assert rg_same['regrade']['artifact_unchanged'] is True
    assert rg_same['regrade']['same_verifier'] is True
    assert rg_same['regrade']['outcome_parity'] is True
    assert rg_same['outcome'] == 'PASS'

    # Stricter verifier v2 catches hardcoded solution WITHOUT re-running agent!
    rg_v2 = he.regrade_artifact(obs1, v2, verifier_version='v2')
    assert rg_v2['regrade']['artifact_unchanged'] is True
    assert rg_v2['regrade']['same_verifier'] is False
    assert rg_v2['regrade']['prior_outcome'] == 'PASS'
    assert rg_v2['regrade']['new_outcome'] == 'FAIL'
    assert rg_v2['outcome'] == 'FAIL'

    # Mutate preserved artifact on disk -> fail-closed ARTIFACT_DRIFT_ON_REGRADE BEFORE executing verifier!
    marker = tmp_path / 'should_not_execute.txt'
    v_marker = tmp_path / 'v_marker.py'
    v_marker.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
        encoding='utf-8',
    )
    (art / 'solution.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
    rg_drift = he.regrade_artifact(obs1, v_marker, verifier_version='v1')
    assert rg_drift['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'ARTIFACT_DRIFT_ON_REGRADE' in rg_drift['integrity_flags']
    assert rg_drift['regrade']['artifact_unchanged'] is False
    assert rg_drift['execution']['executed'] is False
    assert not marker.exists()


def test_codex_review_regressions_preruns_receipt_oracle_explicit_statuses_huge_int_and_regrade_project_root(
    tmp_path: Path,
) -> None:
    art = _write_artifact(tmp_path / 'art')

    # 1. Explicit status precedence: INFRA_ERROR with reward=1 -> INFRA_ERROR; INVALID with reward=None -> INVALID_REWARD.
    v_infra_1 = tmp_path / 'v_infra_1.py'
    v_infra_1.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'status': 'INFRA_ERROR', 'reward': 1}), encoding='utf-8')\n",
        encoding='utf-8',
    )
    rep_i = he.evaluate_artifact(art, v_infra_1)
    assert rep_i['outcome'] == 'INFRA_ERROR'
    assert rep_i['reward_status'] == 'UNKNOWN'

    v_inv_null = tmp_path / 'v_inv_null.py'
    v_inv_null.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'status': 'INVALID', 'reward': None}), encoding='utf-8')\n",
        encoding='utf-8',
    )
    rep_in = he.evaluate_artifact(art, v_inv_null)
    assert rep_in['outcome'] == 'INVALID_REWARD'
    assert rep_in['reward_status'] == 'INVALID'

    # 2. Huge JSON integer (`10**400`) produces INVALID_REWARD cleanly instead of OverflowError.
    v_huge = tmp_path / 'v_huge.py'
    v_huge.write_text(
        "import os\nfrom pathlib import Path\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text('{\"reward\": ' + ('9' * 400) + '}', encoding='utf-8')\n",
        encoding='utf-8',
    )
    rep_huge = he.evaluate_artifact(art, v_huge)
    assert rep_huge['outcome'] == 'INVALID_REWARD'
    assert rep_huge['reward_status'] == 'INVALID'

    # 3. Verifier overwriting staged receipt.json during execution CANNOT hide pre-run AQA-06 NOOP violation!
    unit_dir = tmp_path / 'unit_tamper_receipt'
    unit_dir.mkdir()
    (unit_dir / 'patch-1.diff').write_text('', encoding='utf-8')
    (unit_dir / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u-tamper', 'target_paths': ['a.py'], 'verifiers': ['pytest']},
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': [], 'patch': 'patch-1.diff'},
        'rungs': [{'verdict': 'VERIFIED', 'after_state': 'green', 'after': '1 passed'}],
    }), encoding='utf-8')
    v_wipe = tmp_path / 'v_wipe.py'
    v_wipe.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "(Path(os.environ['HARBOR_ARTIFACT_DIR']) / 'receipt.json').write_text('{}', encoding='utf-8')\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
        "print('1 passed in 0.01s')\n",
        encoding='utf-8',
    )
    rep_wipe = he.evaluate_artifact(unit_dir, v_wipe)
    assert rep_wipe['outcome'] == 'CONTRACT_VIOLATION'
    assert 'NOOP_APPLIED_CANDIDATE' in rep_wipe['contract_oracles']['codes']

    # 4. Missing relative patch in receipt.json fails closed as ARTIFACT_INCOMPLETE before running verifier.
    unit_missing_p = tmp_path / 'unit_missing_patch'
    unit_missing_p.mkdir()
    (unit_missing_p / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u-miss'},
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['a.py'], 'patch': 'missing.diff'},
    }), encoding='utf-8')
    rep_miss = he.evaluate_artifact(unit_missing_p, v_wipe)
    assert rep_miss['outcome'] == 'INTEGRITY_VIOLATION'
    assert 'ARTIFACT_INCOMPLETE' in rep_miss['integrity_flags']
    assert rep_miss['execution']['executed'] is False

    # 5. Regrade without explicit project_root preserves original project_root from provenance (keeps PATCH_SYNTAX_DEFECT!).
    proj = tmp_path / 'proj'
    proj.mkdir()
    (proj / 'broken.py').write_text('def oops(:\n', encoding='utf-8')
    unit_syn = tmp_path / 'unit_syntax'
    unit_syn.mkdir()
    patch_body = 'diff --git a/broken.py b/broken.py\n--- a/broken.py\n+++ b/broken.py\n@@ -1 +1 @@\n+def oops(:\n'
    (unit_syn / 'patch-1.diff').write_text(patch_body, encoding='utf-8')
    (unit_syn / 'receipt.json').write_text(json.dumps({
        'unit': {'key': 'u-syn', 'target_paths': ['broken.py'], 'verifiers': ['pytest']},
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['broken.py'], 'patch': 'patch-1.diff'},
        'rungs': [{'verdict': 'VERIFIED', 'after_state': 'green', 'after': '1 passed'}],
    }), encoding='utf-8')
    v_pass = tmp_path / 'v_pass_syn.py'
    v_pass.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['HARBOR_REWARD_PATH']).write_text(json.dumps({'reward': 1.0}), encoding='utf-8')\n"
        "print('1 passed in 0.01s')\n",
        encoding='utf-8',
    )
    obs_syn = he.evaluate_artifact(unit_syn, v_pass, project_root=proj)
    assert obs_syn['outcome'] == 'CONTRACT_VIOLATION'
    assert 'PATCH_SYNTAX_DEFECT' in obs_syn['contract_oracles']['codes']
    assert obs_syn['provenance']['project_root'] == str(proj.resolve())
    # Regrade WITHOUT passing project_root restores proj from provenance and STILL catches PATCH_SYNTAX_DEFECT!
    rg_syn = he.regrade_artifact(obs_syn, v_pass)
    assert rg_syn['outcome'] == 'CONTRACT_VIOLATION'
    assert 'PATCH_SYNTAX_DEFECT' in rg_syn['contract_oracles']['codes']


def test_aqa07_qualification_suite_and_cli_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dev = he.qualify_harbor_adapter(stage='development', timeout_s=5.0)
    assert dev['schema'] == he.QUALIFICATION_SCHEMA
    assert dev['verdict'] == 'INCONCLUSIVE'
    assert dev['metrics']['scenarios_evaluated'] == 3
    assert dev['metrics']['false_blocks'] == 0
    assert dev['total_cost']['model_calls'] == 0

    out_qual = tmp_path / 'qual.json'
    rc = tare_ops.main(['harbor-eval', 'qualify', '--stage', 'evaluation', '--out', str(out_qual), '--json'])
    assert rc == 0
    ev = json.loads(capsys.readouterr().out)
    assert ev['verdict'] == 'ADOPT_OPT_IN'
    assert ev['authority_granted'] is False
    assert ev['admission_granted'] is False
    assert ev['agent_rerun'] is False
    assert ev['metrics']['scenarios_evaluated'] == 12
    assert ev['metrics']['verifier_integrity'] == 1.0
    assert ev['metrics']['evidence_coverage'] == 1.0
    assert ev['metrics']['false_blocks'] == 0
    assert ev['metrics']['regrade_parity'] == 1.0
    assert ev['metrics']['native_comparator_false_greens'] >= 6
    assert ev['total_cost']['model_calls'] == 0
    assert out_qual.is_file()

    # CLI evaluate + regrade roundtrip.
    art = _write_artifact(tmp_path / 'cli_art', artifact_id='cli-1')
    v1 = he._make_standard_verifier(tmp_path / 'cli_v1.py', mode='normal')
    obs_p = tmp_path / 'obs.json'
    assert tare_ops.main(['harbor-eval', 'evaluate', '--artifact', str(art), '--verifier', str(v1), '--out', str(obs_p), '--json']) == 0
    obs = json.loads(capsys.readouterr().out)
    assert obs['outcome'] == 'PASS'

    rg_p = tmp_path / 'regrade.json'
    assert tare_ops.main(['harbor-eval', 'regrade', '--receipt', str(obs_p), '--verifier', str(v1), '--out', str(rg_p), '--json']) == 0
    rg = json.loads(capsys.readouterr().out)
    assert rg['regrade']['outcome_parity'] is True
    assert rg_p.is_file()
