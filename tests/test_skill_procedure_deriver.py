"""Offline tests for the 100% skill-agnostic skill procedure deriver (`tare skills derive-procedure`, SKL-07)."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from relay import managed_skills as managed
from relay import skill_bundles as bundles
from relay import skill_procedure as proc
from relay import skill_procedure_deriver as deriver


_SYNTHETIC_TOOL = r"""
import json, pathlib, sys

def main():
    cmd = sys.argv[1]
    target = pathlib.Path(sys.argv[2])
    doc = json.loads(target.read_text(encoding='utf-8'))
    if cmd == 'show':
        print(json.dumps(doc, sort_keys=True))
        return 0
    if cmd == 'edit':
        dry = '--dry' in sys.argv
        idx = sys.argv.index('--patch')
        patch = json.loads(pathlib.Path(sys.argv[idx + 1]).read_text(encoding='utf-8'))
        if dry:
            print('Changed files:')
            print(f'  {target.name}:1')
            return 0
        doc.update(patch)
        target.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
        print('EDITED')
        return 0
    if cmd == 'verify':
        if doc.get('broken'):
            print('BROKEN')
            return 1
        print('OK')
        return 0
    print(f'unknown command {cmd}', file=sys.stderr)
    return 2

if __name__ == '__main__':
    raise SystemExit(main())
"""


def _valid_candidate_spec(procedure_id: str = 'doc.patch/v1') -> dict:
    return {
        'schema': proc.SPEC_SCHEMA,
        'procedure_id': procedure_id,
        'title': 'Synthetic JSON document patch',
        'description': 'Derived pure-data procedure over bin/doctool.py.',
        'runner': {
            'runtime': 'python',
            'entrypoint': 'bin/doctool.py',
            'runtime_source_dirs': ['bin'],
            'runtime_source_exts': ['.py'],
        },
        'target': {
            'allowed_extensions': ['.json'],
            'single_file_diff_header': 'Changed files:',
            'single_file_diff_line_pattern': r'^\s+([^:\r\n]+):\d+\s*$',
        },
        'parameters': {},
        'steps': {
            'observe': {'argv': ['show', '{target_file}']},
            'plan': {
                'instructions': 'Return a JSON object under patch with fields to update, or escalate.',
                'payload_field': 'patch',
                'payload_type': 'object',
                'supports_crops': False,
                'supports_allow': False,
            },
            'dry_run': {
                'argv': ['edit', '{target_file}', '--patch', '{payload_file}', '--dry'],
                'require_unchanged_target': True,
                'verify_single_file_diff': True,
            },
            'apply': {
                'argv': ['edit', '{target_file}', '--patch', '{payload_file}'],
            },
            'verify': {
                'check': {'argv': ['verify', '{target_file}'], 'require_zero_for_accept': True},
            },
            'review': {'instructions': 'Accept when verify returns OK and dry-run matched request.'},
        },
        'contract_probe': {
            'fixture_filename': 'probe.json',
            'fixture_content': json.dumps({'title': 'before'}),
            'payload_filename': 'patch.json',
            'payload_content': json.dumps({'title': 'after'}),
            'steps': [
                {'name': 'show', 'argv': ['show', '{fixture_file}'], 'expect_stdout_contains': '"before"', 'expect_unchanged_fixture': True},
                {'name': 'dry', 'argv': ['edit', '{fixture_file}', '--patch', '{payload_file}', '--dry'], 'expect_unchanged_fixture': True, 'verify_single_file_diff': True},
                {'name': 'apply', 'argv': ['edit', '{fixture_file}', '--patch', '{payload_file}'], 'expect_changed_fixture': True},
                {'name': 'verify', 'argv': ['verify', '{fixture_file}'], 'expect_stdout_contains': 'OK'},
            ],
        },
    }


def _adopt_cli_skill(tmp_path: Path, name: str = 'doc-tool') -> tuple[Path, Path]:
    storage = tmp_path / 'storage'
    skill_dir = tmp_path / name
    skill_dir.mkdir(parents=True)
    (skill_dir / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: Edits JSON docs safely via CLI\n---\n'
        'Use `python bin/doctool.py show|edit|verify <file.json>`.\n',
        encoding='utf-8',
    )
    (skill_dir / 'bin').mkdir()
    (skill_dir / 'bin' / 'doctool.py').write_text(_SYNTHETIC_TOOL, encoding='utf-8')
    (skill_dir / 'pyproject.toml').write_text('[project]\nname = "doctool"\n', encoding='utf-8')
    (skill_dir / 'node_modules').mkdir()
    (skill_dir / 'node_modules' / 'ignored.js').write_text('// ignored\n', encoding='utf-8')
    cap = bundles.capture_bundle(skill_dir, name=name, storage_root=storage)
    managed.adopt_snapshot(cap['bundle_id'], cap['snapshot_id'], skill_id=name, storage_root=storage)
    return storage, skill_dir


def _fake_deployment() -> tuple[str, dict]:
    return ('test-route', {'id': 'd1', 'native_profile': {'endpoint': 'cli://codex', 'model': 'm-frontier'}})


def test_collect_packet_excludes_ignored_dirs_and_refuses_origin_drift(tmp_path):
    storage, skill_dir = _adopt_cli_skill(tmp_path)
    pkt = deriver.collect_skill_derivation_packet('doc-tool', storage_root=storage)
    assert pkt['skill_id'] == 'doc-tool'
    assert 'bin/doctool.py' in pkt['inventory']
    assert not any('node_modules' in p for p in pkt['inventory'])
    excerpt_paths = [e['path'] for e in pkt['excerpts']]
    assert 'pyproject.toml' in excerpt_paths
    assert 'bin/doctool.py' in excerpt_paths

    # Drift in live SKILL.md refuses derivation fail-closed.
    (skill_dir / 'SKILL.md').write_text('---\nname: doc-tool\ndescription: drifted\n---\nchanged\n', encoding='utf-8')
    with pytest.raises(ValueError, match='PROCEDURE_DERIVE_ORIGIN_DRIFT'):
        deriver.collect_skill_derivation_packet('doc-tool', storage_root=storage)


def test_derive_dry_run_and_adopt_then_execute_derived_local_spec(tmp_path):
    storage, _ = _adopt_cli_skill(tmp_path)
    spec = _valid_candidate_spec()

    def fake_see(dep, prompt, paths, **kwargs):
        assert paths == []  # read-only text analysis, zero images
        assert 'bin/doctool.py' in prompt
        return json.dumps({
            'action': 'spec',
            'analysis': {
                'deterministic_steps': ['show', 'edit --dry', 'edit', 'verify'],
                'creative_steps': ['plan JSON patch', 'review check output'],
                'escalate_when': ['schema migration needed'],
            },
            'spec': spec,
        })

    # 1) Default dry-run: verifies live probe, writes NOTHING to local storage or managed.json!
    rep = deriver.derive_procedure_spec(
        'doc-tool',
        adopt=False,
        storage_root=storage,
        see_fn=fake_see,
        deployment_override=_fake_deployment(),
    )
    assert rep['status'] == 'DERIVED_VERIFIED'
    assert rep['adopted'] is False
    assert rep['repo_modified'] is False
    assert rep['probe']['status'] == 'COMPATIBLE'
    assert rep['probe']['steps_passed'] == 4
    assert proc.list_procedure_specs('doc-tool', storage_root=storage) == []
    assert managed.effective_view('doc-tool', storage_root=storage)['procedure'] is None

    # 2) Explicit --adopt stores strictly in local user storage, binds, and verifies!
    rep_adopt = deriver.derive_procedure_spec(
        'doc-tool',
        adopt=True,
        storage_root=storage,
        see_fn=fake_see,
        deployment_override=_fake_deployment(),
    )
    assert rep_adopt['status'] == 'DERIVED_VERIFIED'
    assert rep_adopt['adopted'] is True
    assert Path(rep_adopt['adopted_path']).is_relative_to(storage / 'serve' / 'skills' / 'procedures' / 'doc-tool')
    view = managed.effective_view('doc-tool', storage_root=storage)
    assert view['procedure']['procedure_id'] == 'doc.patch/v1'
    assert view['procedure']['contract_status'] == 'VERIFIED'

    # 3) End-to-end execution of the newly derived local spec via skill_procedure.run_procedure!
    resolved = proc.resolve_managed_skill_for_procedure('doc-tool', 'doc.patch/v1', storage_root=storage)
    ws = tmp_path / 'ws'
    ws.mkdir()
    (ws / 'item.json').write_text(json.dumps({'title': 'old'}), encoding='utf-8')
    receipt = proc.run_procedure(
        resolved['spec'],
        workspace_root=ws,
        target_file='item.json',
        prompt='Update title to new',
        skill_root=resolved['skill_root'],
        run_dir=tmp_path / 'run_derived',
        plan_fn=lambda req: {'action': 'edit', 'patch': {'title': 'derived-ok'}},
        review_fn=lambda req: {'action': 'accept', 'summary': 'verified'},
        allow_write=True,
        contract_status=resolved['contract_status'],
    )
    assert receipt['status'] == 'ACCEPTED'
    assert json.loads((ws / 'item.json').read_text(encoding='utf-8')) == {'title': 'derived-ok'}


def test_derive_two_attempt_repair_from_validation_and_probe_failure(tmp_path):
    storage, _ = _adopt_cli_skill(tmp_path)
    good_spec = _valid_candidate_spec()

    # Attempt 1 returns unsafe traversal entrypoint (must fail validation BEFORE probe);
    # Attempt 2 returns valid schema with wrong CLI flag (fails live probe);
    # Attempt 3 fixes flag using exact CLI feedback -> DERIVED_VERIFIED!
    prompts_seen = []

    def fake_see(dep, prompt, paths, **kwargs):
        prompts_seen.append(prompt)
        n = len(prompts_seen)
        if n == 1:
            unsafe = deepcopy(good_spec)
            unsafe['runner']['entrypoint'] = '../evil.py'
            return json.dumps({'action': 'spec', 'spec': unsafe})
        if n == 2:
            assert 'runner.entrypoint' in prompt
            wrong_flag = deepcopy(good_spec)
            wrong_flag['contract_probe']['steps'][0]['argv'] = ['wrong_subcmd', '{fixture_file}']
            return json.dumps({'action': 'spec', 'spec': wrong_flag})
        assert 'unknown command wrong_subcmd' in prompt
        return json.dumps({'action': 'spec', 'spec': good_spec})

    rep = deriver.derive_procedure_spec(
        'doc-tool',
        max_attempts=3,
        storage_root=storage,
        see_fn=fake_see,
        deployment_override=_fake_deployment(),
    )
    assert rep['status'] == 'DERIVED_VERIFIED'
    assert [a['outcome'] for a in rep['attempts']] == ['validation_failed', 'probe_failed', 'verified']


def test_derive_declines_prose_only_skill_and_refuses_unsafe_adopt(tmp_path):
    storage = tmp_path / 'storage'
    prose_dir = tmp_path / 'prose-skill'
    prose_dir.mkdir()
    (prose_dir / 'SKILL.md').write_text(
        '---\nname: prose-guide\ndescription: Pure prose style checklist\n---\nWrite clear sentences.\n',
        encoding='utf-8',
    )
    cap = bundles.capture_bundle(prose_dir, name='prose-guide', storage_root=storage)
    managed.adopt_snapshot(cap['bundle_id'], cap['snapshot_id'], skill_id='prose-guide', storage_root=storage)

    def decline_see(dep, prompt, paths, **kwargs):
        return json.dumps({'action': 'decline', 'reason': 'Pure prose checklist with no local CLI tool.'})

    rep = deriver.derive_procedure_spec(
        'prose-guide',
        adopt=False,
        storage_root=storage,
        see_fn=decline_see,
        deployment_override=_fake_deployment(),
    )
    assert rep['status'] == 'DECLINED'
    assert rep['spec'] is None
    assert 'no local CLI' in rep['decline_reason']

    with pytest.raises(ValueError, match='PROCEDURE_DERIVE_ADOPT_REFUSED'):
        deriver.derive_procedure_spec(
            'prose-guide',
            adopt=True,
            storage_root=storage,
            see_fn=decline_see,
            deployment_override=_fake_deployment(),
        )

    with pytest.raises(ValueError, match='PROCEDURE_DERIVE_ADOPT_REQUIRES_PROBE'):
        deriver.derive_procedure_spec(
            'prose-guide',
            adopt=True,
            run_probe=False,
            storage_root=storage,
            see_fn=decline_see,
            deployment_override=_fake_deployment(),
        )


def test_cli_derive_procedure_out_and_adopt(tmp_path, monkeypatch, capsys):
    storage, _ = _adopt_cli_skill(tmp_path)
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(storage))
    spec = _valid_candidate_spec()

    monkeypatch.setattr(proc, 'resolve_procedure_deployment', lambda **kw: _fake_deployment())
    monkeypatch.setattr(
        'relay.turn_engine.see',
        lambda dep, prompt, paths, **kw: json.dumps({'action': 'spec', 'spec': spec}),
    )

    out_file = tmp_path / 'candidate.json'
    rc = bundles.main(['derive-procedure', 'doc-tool', '--out', str(out_file), '--json'])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['status'] == 'DERIVED_VERIFIED'
    assert payload['adopted'] is False
    assert out_file.is_file()
    assert json.loads(out_file.read_text(encoding='utf-8'))['procedure_id'] == 'doc.patch/v1'
    assert proc.list_procedure_specs('doc-tool', storage_root=storage) == []

    rc2 = bundles.main(['derive-procedure', 'doc-tool', '--adopt'])
    assert rc2 == 0
    text_out = capsys.readouterr().out
    assert 'DERIVED_VERIFIED' in text_out
    assert 'Adopted locally: True' in text_out
    assert len(proc.list_procedure_specs('doc-tool', storage_root=storage)) == 1

    # --out refuses managed storage targets and repository root destinations.
    storage_out = storage / 'serve' / 'skills' / 'procedures' / 'doc-tool' / 'bypass.json'
    assert bundles.main(['derive-procedure', 'doc-tool', '--out', str(storage_out)]) == 2
    assert not storage_out.exists()
    repo_out = Path(__file__).resolve().parent.parent / 'leaked_derived_spec.json'
    assert bundles.main(['derive-procedure', 'doc-tool', '--out', str(repo_out)]) == 2
    assert not repo_out.exists()


def test_deriver_blocks_probe_external_paths_and_uncaptured_entrypoint_drift(tmp_path, monkeypatch):
    storage, skill_dir = _adopt_cli_skill(tmp_path)
    spec = _valid_candidate_spec()

    # 1) Model-generated literal external path in contract_probe is refused BEFORE subprocess execution.
    probe_called = []
    monkeypatch.setattr(proc, 'probe_procedure_contract', lambda *a, **kw: probe_called.append(1))
    bad_spec = deepcopy(spec)
    bad_spec['contract_probe']['steps'][2]['argv'] = ['edit', 'C:/projects/customer/item.json', '--patch', '{payload_file}']

    rep = deriver.derive_procedure_spec(
        'doc-tool',
        max_attempts=1,
        storage_root=storage,
        see_fn=lambda dep, prompt, paths, **kw: json.dumps({'action': 'spec', 'spec': bad_spec}),
        deployment_override=_fake_deployment(),
    )
    assert rep['status'] == 'FAILED'
    assert probe_called == []
    assert 'PROCEDURE_PROBE_ARGV_PATH_REFUSED' in rep['attempts'][0]['detail']

    # 2) Uncaptured mutation to bin/doctool.py (while SKILL.md is unchanged) fails closed BEFORE probing or saving!
    (skill_dir / 'bin' / 'doctool.py').write_text(_SYNTHETIC_TOOL + '\n# tampered\n', encoding='utf-8')
    with pytest.raises(ValueError, match='PROCEDURE_DERIVE_ORIGIN_DRIFT'):
        deriver.derive_procedure_spec(
            'doc-tool',
            adopt=True,
            max_attempts=1,
            storage_root=storage,
            see_fn=lambda dep, prompt, paths, **kw: json.dumps({'action': 'spec', 'spec': spec}),
            deployment_override=_fake_deployment(),
        )
    assert probe_called == []
    assert proc.list_procedure_specs('doc-tool', storage_root=storage) == []
    assert managed.effective_view('doc-tool', storage_root=storage)['procedure'] is None


@pytest.mark.skipif(__import__('os').name != 'nt', reason='Windows directory junction boundary')
def test_deriver_inventory_skips_windows_directory_junction(tmp_path):
    import subprocess
    storage, skill_dir = _adopt_cli_skill(tmp_path)
    outside = tmp_path / 'outside_secrets'
    outside.mkdir()
    (outside / 'secret_cli.py').write_text('SECRET = 1\n', encoding='utf-8')
    junc = skill_dir / 'linked_ext'
    res = subprocess.run(['cmd', '/c', 'mklink', '/J', str(junc), str(outside)], capture_output=True, text=True)
    if res.returncode != 0:
        pytest.skip(f'Junction unavailable: {res.stderr}')
    try:
        pkt = deriver.collect_skill_derivation_packet('doc-tool', storage_root=storage)
        assert not any('secret_cli.py' in p or 'linked_ext' in p for p in pkt['inventory'])
    finally:
        junc.rmdir()


def test_deriver_3tier_bfs_finds_deep_src_module_and_local_venv_and_blocks_cli_flags_probe_escape(tmp_path):
    storage = tmp_path / 'storage'
    skill_dir = tmp_path / 'deep-pkg'
    skill_dir.mkdir()
    (skill_dir / 'SKILL.md').write_text('---\nname: deep-pkg\ndescription: Deep namespace pkg\n---\nUse python -m org.ns.pkg.\n', encoding='utf-8')
    (skill_dir / 'pyproject.toml').write_text('[project]\nname = "deep-pkg"\n', encoding='utf-8')
    # Create noisy alphabetically-earlier directory that must NOT starve src/!
    noisy = skill_dir / 'aaa_data'
    noisy.mkdir()
    for i in range(40):
        (noisy / f'blob_{i:02d}.txt').write_text('noise\n', encoding='utf-8')
    deep_cli = skill_dir / 'src' / 'org' / 'ns' / 'pkg' / 'cli.py'
    deep_cli.parent.mkdir(parents=True)
    deep_cli.write_text('def main(): pass\n', encoding='utf-8')
    (deep_cli.parent / '__main__.py').write_text('from .cli import main\n', encoding='utf-8')
    venv_py = skill_dir / '.venv' / ('Scripts' if __import__('os').name == 'nt' else 'bin') / ('python.exe' if __import__('os').name == 'nt' else 'python')
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b'stub')

    cap = bundles.capture_bundle(skill_dir, name='deep-pkg', storage_root=storage)
    managed.adopt_snapshot(cap['bundle_id'], cap['snapshot_id'], skill_id='deep-pkg', storage_root=storage)

    pkt = deriver.collect_skill_derivation_packet('deep-pkg', storage_root=storage)
    assert pkt['local_venv'] == '.venv'
    assert 'src/org/ns/pkg/cli.py' in pkt['inventory']
    assert 'src/org/ns/pkg/cli.py' in [e['path'] for e in pkt['excerpts']]

    # Probe cli_flags args allow strict JSON pointers ('/with/power') but refuse external/file paths.
    ok_spec = _valid_candidate_spec()
    ok_spec['runner'] = {'runtime': 'python_module', 'module': 'org.ns.pkg', 'runtime_source_dirs': ['src'], 'runtime_source_exts': ['.py'], 'venv': '.venv'}
    ok_spec['steps']['plan'] = {
        'instructions': 'emit flags', 'payload_format': 'cli_flags', 'payload_field': 'edits', 'payload_type': 'list',
        'allowed_flags': {
            '--set': {'arity': 2, 'description': 'set'},
            '--output': {'arity': 1, 'description': 'output path'},
        },
    }
    ok_spec['steps']['dry_run']['argv'] = ['edit', '{target_file}', '--dry', '{payload_flags}']
    ok_spec['steps']['apply']['argv'] = ['edit', '{target_file}', '{payload_flags}']
    ok_spec['contract_probe']['payload_content'] = json.dumps([{'flag': '--set', 'args': ['/with/power', '0.5']}])
    ok_spec['contract_probe']['steps'][1]['argv'] = ['edit', '{fixture_file}', '--dry', '{payload_flags}']
    ok_spec['contract_probe']['steps'][2]['argv'] = ['edit', '{fixture_file}', '{payload_flags}']
    validated_ok = proc.validate_procedure_spec(ok_spec)
    deriver._verify_probe_argv_confined(validated_ok)
    deriver._verify_snapshot_runtime_integrity(validated_ok, pkt, storage_root=storage)

    for bad_payload in (
        [{'flag': '--set', 'args': ['C:/secret/file.json', '0.5']}],
        [{'flag': '--set', 'args': ['/outside/target.json', '0.5']}],
        [{'flag': '--set', 'args': ['sub/outside', '0.5']}],
        [{'flag': '--output', 'args': ['/outside/target']}],
    ):
        bad_cli_arg = deepcopy(ok_spec)
        bad_cli_arg['contract_probe']['payload_content'] = json.dumps(bad_payload)
        with pytest.raises(ValueError, match='PROCEDURE_PROBE_PAYLOAD_PATH_REFUSED'):
            deriver._verify_probe_argv_confined(proc.validate_procedure_spec(bad_cli_arg))
