"""Offline tests for the 100% skill-agnostic declarative skill procedure engine (SKL-04 / SKL-07)."""

from copy import deepcopy
import json
from pathlib import Path
import struct
import subprocess
import sys
import zlib

import pytest

from relay import managed_skills as managed
from relay import skill_bundles as bundles
from relay import skill_procedure as proc
from relay import turn_engine
from relay import workflow_compiler


# ---------------------------------------------------------------------------
# Pure-Python tiny PNG generator (zero external test dependency)
# ---------------------------------------------------------------------------


def _make_png_bytes(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', crc)

    row = b'\x00' + bytes(rgb) * width
    raw = row * height
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', ihdr)
        + chunk(b'IDAT', zlib.compress(raw))
        + chunk(b'IEND', b'')
    )


# ---------------------------------------------------------------------------
# Generic synthetic CLI fixtures (100% skill-agnostic)
# ---------------------------------------------------------------------------

_SYNTHETIC_VISUAL_CLI = r"""
import json, pathlib, struct, sys, zlib

def make_png(w, h, r, g, b):
    def chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xffffffff
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', crc)
    raw = (b'\x00' + bytes((r, g, b)) * w) * h
    ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')

def parse_args(argv):
    cmd = argv[0]
    pos = []
    opts = {}
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in ('--dry', '--fail-check'):
            opts[tok] = True
            i += 1
        elif tok.startswith('--') and i + 1 < len(argv):
            opts[tok] = argv[i + 1]
            i += 2
        else:
            pos.append(tok)
            i += 1
    return cmd, pos, opts

def main():
    cmd, pos, opts = parse_args(sys.argv[1:])
    target = pathlib.Path(pos[0])
    doc = json.loads(target.read_text(encoding='utf-8'))
    canvas_name = opts.get('--canvas', 'main')

    if cmd == 'observe':
        items = doc.get('canvases', {}).get(canvas_name, [])
        q = opts.get('--filter')
        if q:
            items = [it for it in items if q in it.get('id', '')]
        print(f'CANVAS {canvas_name}: ' + json.dumps(items))
        return 0

    if cmd == 'render':
        out = pathlib.Path(opts['--out'])
        items = doc.get('canvases', {}).get(canvas_name, [])
        color = items[0].get('rgb', [20, 40, 80]) if items else [10, 10, 10]
        if '--crop' in opts:
            # Distinct tint for crops so tests can assert crop artifacts exist.
            color = [min(255, c + 30) for c in color]
        out.write_bytes(make_png(16, 16, color[0], color[1], color[2]))
        print(f'RENDERED {out.name}')
        return 0

    if cmd == 'apply':
        ops = json.loads(pathlib.Path(opts['--ops']).read_text(encoding='utf-8'))
        dry = bool(opts.get('--dry'))
        allow = [x for x in (opts.get('--allow') or '').split(',') if x]
        for op in ops:
            if op.get('op') == 'fail_dry':
                print('REFUSED: bad op', file=sys.stderr)
                return 2
            if op.get('op') == 'mutate_on_dry' and dry:
                target.write_text(json.dumps({**doc, 'corrupted_by_dry': True}), encoding='utf-8')
                print('Dry run summary\nLines touched:\n  ' + target.name + ':1')
                return 0
            if op.get('op') == 'cross_file':
                print('Lines touched:')
                print('  shared_other.json:4')
                return 0
            if op.get('op') == 'require_allow' and 'locked_item' not in allow:
                print('REFUSED: locked_item requires --allow', file=sys.stderr)
                return 2
            if op.get('op') == 'fail_apply' and not dry:
                target.write_text('PARTIAL CORRUPTION', encoding='utf-8')
                print('APPLY CRASHED', file=sys.stderr)
                return 3
        if dry:
            print('Lines touched:')
            print(f'  {target.name}:2')
            return 0
        canv = doc.setdefault('canvases', {}).setdefault(canvas_name, [])
        for op in ops:
            if op.get('op') == 'set_rgb':
                for it in canv:
                    if it.get('id') == op.get('id'):
                        it['rgb'] = op['rgb']
            elif op.get('op') == 'set_warning':
                doc['warning'] = bool(op.get('value', True))
        target.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
        print('APPLIED OK')
        return 0

    if cmd == 'check':
        if doc.get('warning'):
            print('WARN: style warning present')
            return 1
        print('CHECK OK')
        return 0

    print(f'unknown cmd {cmd}', file=sys.stderr)
    return 2

if __name__ == '__main__':
    raise SystemExit(main())
"""

_SYNTHETIC_NONVISUAL_CLI = r"""
import json, pathlib, sys

def main():
    cmd = sys.argv[1]
    target = pathlib.Path(sys.argv[2])
    doc = json.loads(target.read_text(encoding='utf-8'))
    if cmd == 'inspect':
        print(json.dumps(doc, sort_keys=True))
        return 0
    if cmd == 'patch':
        dry = '--dry' in sys.argv
        patch_idx = sys.argv.index('--patch')
        patch = json.loads(pathlib.Path(sys.argv[patch_idx + 1]).read_text(encoding='utf-8'))
        if dry:
            print(f'DRY PATCH keys={sorted(patch)}')
            return 0
        doc.update(patch)
        target.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
        print('PATCHED')
        return 0
    if cmd == 'validate':
        if doc.get('invalid'):
            print('INVALID CONFIG')
            return 1
        print('VALID')
        return 0
    return 2

if __name__ == '__main__':
    raise SystemExit(main())
"""


def _visual_spec(procedure_id: str = 'canvas.edit/v1') -> dict:
    return {
        'schema': proc.SPEC_SCHEMA,
        'procedure_id': procedure_id,
        'title': 'Synthetic visual canvas edit',
        'description': 'Generic pure-data procedure over a synthetic visual CLI.',
        'runner': {
            'runtime': 'python',
            'entrypoint': 'bin/tool.py',
            'runtime_source_dirs': ['bin', 'lib'],
            'runtime_source_exts': ['.py'],
        },
        'target': {
            'allowed_extensions': ['.canvas.json'],
            'single_file_diff_header': 'Lines touched:',
            'single_file_diff_line_pattern': r'^\s+([^:\r\n]+):\d+\s*$',
        },
        'parameters': {
            'canvas': {'required': True, 'flag_safe': True, 'description': 'Canvas section name'},
            'filter': {'required': False, 'flag_safe': True, 'description': 'Optional filter term'},
        },
        'steps': {
            'observe': {
                'argv': ['observe', '{target_file}', '--canvas', '{param:canvas}'],
                'optional_args': [
                    {'when_param': 'filter', 'argv': ['--filter', '{param:filter}']},
                ],
                'capture_artifact': {
                    'filename': 'baseline.png',
                    'rev_filename': 'rev_{rev}_before.png',
                    'argv': ['render', '{target_file}', '--canvas', '{param:canvas}', '--out', '{artifact_path}'],
                    'magic_hex': '89504e470d0a1a0a',
                    'multimodal': True,
                    'optional': False,
                },
            },
            'plan': {
                'instructions': 'Return ops list to adjust canvas item RGB values or escalate if unsupported.',
                'payload_field': 'ops',
                'payload_type': 'list',
                'max_payload_bytes': 16384,
                'max_payload_items': 16,
                'supports_crops': True,
                'supports_allow': True,
            },
            'dry_run': {
                'argv': ['apply', '{target_file}', '--canvas', '{param:canvas}', '--ops', '{payload_file}', '--dry'],
                'allow_flag': '--allow',
                'require_unchanged_target': True,
                'verify_single_file_diff': True,
            },
            'apply': {
                'argv': ['apply', '{target_file}', '--canvas', '{param:canvas}', '--ops', '{payload_file}'],
                'allow_flag': '--allow',
            },
            'verify': {
                'render': {
                    'filename': 'rev_{rev}_after.png',
                    'argv': ['render', '{target_file}', '--canvas', '{param:canvas}', '--out', '{artifact_path}'],
                    'magic_hex': '89504e470d0a1a0a',
                    'multimodal': True,
                },
                'crop': {
                    'filename': 'rev_{rev}_crop_{crop_index}.png',
                    'argv': [
                        'render', '{target_file}', '--canvas', '{param:canvas}',
                        '--crop', '{crop_rect}', '--out', '{artifact_path}',
                    ],
                },
                'check': {
                    'argv': ['check', '{target_file}', '--canvas', '{param:canvas}'],
                    'require_zero_for_accept': True,
                },
            },
            'review': {
                'instructions': 'Compare baseline and after PNG renders plus check status; accept, refine, or escalate.',
            },
        },
        'budgets': {
            'default_max_revisions': 3,
            'hard_max_revisions': 5,
            'cmd_timeout_s': 20.0,
        },
        'contract_probe': {
            'fixture_filename': 'probe.canvas.json',
            'fixture_content': json.dumps({'canvases': {'main': [{'id': 'hero', 'rgb': [10, 20, 30]}]}}),
            'payload_filename': 'probe_ops.json',
            'payload_content': json.dumps([{'op': 'set_rgb', 'id': 'hero', 'rgb': [200, 100, 50]}]),
            'steps': [
                {
                    'name': 'observe',
                    'argv': ['observe', '{fixture_file}', '--canvas', 'main'],
                    'expect_rc': 0,
                    'expect_stdout_contains': 'CANVAS main',
                    'expect_unchanged_fixture': True,
                },
                {
                    'name': 'render_png',
                    'argv': ['render', '{fixture_file}', '--canvas', 'main', '--out', '{out_file}'],
                    'out_filename': 'probe.png',
                    'expect_rc': 0,
                    'expect_unchanged_fixture': True,
                    'expect_out_magic_hex': '89504e470d0a1a0a',
                },
                {
                    'name': 'dry_run',
                    'argv': ['apply', '{fixture_file}', '--canvas', 'main', '--ops', '{payload_file}', '--dry'],
                    'expect_rc': 0,
                    'expect_unchanged_fixture': True,
                    'verify_single_file_diff': True,
                },
                {
                    'name': 'apply',
                    'argv': ['apply', '{fixture_file}', '--canvas', 'main', '--ops', '{payload_file}'],
                    'expect_rc': 0,
                    'expect_changed_fixture': True,
                },
                {
                    'name': 'check',
                    'argv': ['check', '{fixture_file}', '--canvas', 'main'],
                    'expect_rc': 0,
                    'expect_stdout_contains': 'CHECK OK',
                },
            ],
        },
    }


def _nonvisual_spec(procedure_id: str = 'config.patch/v1') -> dict:
    return {
        'schema': proc.SPEC_SCHEMA,
        'procedure_id': procedure_id,
        'title': 'Synthetic JSON config patch',
        'description': 'Non-visual pure-data procedure over a JSON config CLI.',
        'runner': {
            'runtime': 'python',
            'entrypoint': 'bin/cfgtool.py',
            'runtime_source_dirs': ['bin'],
            'runtime_source_exts': ['.py'],
        },
        'target': {
            'allowed_extensions': ['.json'],
        },
        'parameters': {},
        'steps': {
            'observe': {
                'argv': ['inspect', '{target_file}'],
            },
            'plan': {
                'instructions': 'Return a JSON object under patch with updated config keys.',
                'payload_field': 'patch',
                'payload_type': 'object',
                'supports_crops': False,
                'supports_allow': False,
            },
            'dry_run': {
                'argv': ['patch', '{target_file}', '--patch', '{payload_file}', '--dry'],
                'require_unchanged_target': True,
            },
            'apply': {
                'argv': ['patch', '{target_file}', '--patch', '{payload_file}'],
            },
            'verify': {
                'check': {
                    'argv': ['validate', '{target_file}'],
                    'require_zero_for_accept': True,
                },
            },
            'review': {
                'instructions': 'Confirm dry-run output and validation pass.',
            },
        },
        'contract_probe': {
            'fixture_filename': 'probe.json',
            'fixture_content': json.dumps({'mode': 'old'}),
            'payload_filename': 'patch.json',
            'payload_content': json.dumps({'mode': 'new'}),
            'steps': [
                {'name': 'inspect', 'argv': ['inspect', '{fixture_file}'], 'expect_stdout_contains': '"old"'},
                {'name': 'dry', 'argv': ['patch', '{fixture_file}', '--patch', '{payload_file}', '--dry'], 'expect_unchanged_fixture': True},
                {'name': 'apply', 'argv': ['patch', '{fixture_file}', '--patch', '{payload_file}'], 'expect_changed_fixture': True},
                {'name': 'validate', 'argv': ['validate', '{fixture_file}'], 'expect_stdout_contains': 'VALID'},
            ],
        },
    }


def _make_visual_skill(root: Path, *, script: str = _SYNTHETIC_VISUAL_CLI) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'SKILL.md').write_text('---\nname: visual-tool\ndescription: Generic visual CLI skill\n---\nUse bin/tool.py.\n', encoding='utf-8')
    (root / 'bin').mkdir(exist_ok=True)
    (root / 'lib').mkdir(exist_ok=True)
    (root / 'bin' / 'tool.py').write_text(script, encoding='utf-8')
    (root / 'lib' / 'helper.py').write_text('VERSION = 1\n', encoding='utf-8')
    return root


def _make_nonvisual_skill(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'SKILL.md').write_text('---\nname: config-tool\ndescription: Generic config CLI skill\n---\nUse bin/cfgtool.py.\n', encoding='utf-8')
    (root / 'bin').mkdir(exist_ok=True)
    (root / 'bin' / 'cfgtool.py').write_text(_SYNTHETIC_NONVISUAL_CLI, encoding='utf-8')
    return root


def _make_workspace(root: Path) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    rel = 'scenes/demo.canvas.json'
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({'canvases': {'main': [{'id': 'hero', 'rgb': [10, 20, 30]}]}}, indent=2) + '\n', encoding='utf-8')
    return root, rel


# ---------------------------------------------------------------------------
# 1. Pure-data spec validation & compiler tests
# ---------------------------------------------------------------------------


def test_validate_procedure_spec_rejects_unsafe_specs():
    valid = _visual_spec()
    norm = proc.validate_procedure_spec(valid)
    assert norm['procedure_id'] == 'canvas.edit/v1'
    assert proc.spec_sha256(norm) == proc.spec_sha256(valid)

    bad_entry = deepcopy(valid)
    bad_entry['runner']['entrypoint'] = '../outside.py'
    with pytest.raises(ValueError, match='entrypoint'):
        proc.validate_procedure_spec(bad_entry)

    bad_ph = deepcopy(valid)
    bad_ph['steps']['observe']['argv'] = ['observe', '{target_file}', '{param:undeclared}']
    with pytest.raises(ValueError, match='undeclared parameter'):
        proc.validate_procedure_spec(bad_ph)

    bad_disallowed = deepcopy(valid)
    bad_disallowed['steps']['observe']['argv'] = ['observe', '{payload_file}']
    with pytest.raises(ValueError, match='disallowed placeholder'):
        proc.validate_procedure_spec(bad_disallowed)

    bad_runtime = deepcopy(valid)
    bad_runtime['runner']['runtime'] = 'bash'
    with pytest.raises(ValueError, match='runner.runtime'):
        proc.validate_procedure_spec(bad_runtime)

    bad_contradiction = deepcopy(valid)
    bad_contradiction['contract_probe']['steps'][0]['expect_changed_fixture'] = True
    with pytest.raises(ValueError, match='both unchanged and changed'):
        proc.validate_procedure_spec(bad_contradiction)

    bad_verify = deepcopy(valid)
    bad_verify['steps']['verify'] = {}
    with pytest.raises(ValueError, match='at least render or check'):
        proc.validate_procedure_spec(bad_verify)

    bad_diff = deepcopy(valid)
    bad_diff['target']['single_file_diff_line_pattern'] = r'^\s+no-group$'
    with pytest.raises(ValueError, match='capture group'):
        proc.validate_procedure_spec(bad_diff)

    # Reject artifact filename collisions with the immutable baseline artifact.
    bad_rev_fn = deepcopy(valid)
    bad_rev_fn['steps']['observe']['capture_artifact']['rev_filename'] = 'baseline.png'
    with pytest.raises(ValueError, match='collides with baseline'):
        proc.validate_procedure_spec(bad_rev_fn)

    bad_render_fn = deepcopy(valid)
    bad_render_fn['steps']['verify']['render']['filename'] = 'BASELINE.PNG'
    with pytest.raises(ValueError, match='collides with baseline'):
        proc.validate_procedure_spec(bad_render_fn)

    bad_crop_fn = deepcopy(valid)
    bad_crop_fn['steps']['verify']['crop']['filename'] = 'baseline.png'
    with pytest.raises(ValueError, match='collides with baseline'):
        proc.validate_procedure_spec(bad_crop_fn)


def test_compile_procedure_and_workflow_analyze_cli(tmp_path, monkeypatch, capsys):
    spec = _visual_spec()
    compiled = proc.compile_procedure(spec)
    assert compiled['schema'] == proc.COMPILED_SCHEMA
    assert compiled['authority'] == 'NONE'
    assert compiled['effects_authorized'] is False
    assert compiled['execution_order'] == ['observe', 'plan', 'dry_run', 'apply', 'verify', 'review']
    assert compiled['mutating_nodes'] == ['apply']
    assert compiled['model_nodes'] == ['plan', 'review']

    with pytest.raises(ValueError, match='PROCEDURE_CAPABILITY_MISSING'):
        proc.compile_procedure(spec, capabilities=['skill_cli', 'workspace_read', 'model_reasoning'])
    with pytest.raises(ValueError, match='PROCEDURE_EFFECT_NOT_ALLOWED'):
        proc.compile_procedure(spec, allowed_effects=['cli_read_only', 'model_inference'])

    spec_file = tmp_path / 'canvas_edit.json'
    spec_file.write_text(json.dumps(spec), encoding='utf-8')
    assert workflow_compiler.main(['analyze', '--spec', str(spec_file), '--format', 'json']) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['procedure_id'] == 'canvas.edit/v1'
    assert out['authority'] == 'NONE'

    # Analyze via --skill using local stored spec.
    storage = tmp_path / 'storage'
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    cap = bundles.capture_bundle(skill_dir, name='visual-tool', storage_root=storage)
    managed.adopt_snapshot(cap['bundle_id'], cap['snapshot_id'], skill_id='visual-tool', storage_root=storage)
    managed.import_skill_procedure('visual-tool', spec, bind=True, verify=False, storage_root=storage)
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(storage))

    assert workflow_compiler.main(['analyze', '--skill', 'visual-tool', '--format', 'text']) == 0
    txt = capsys.readouterr().out
    assert 'Procedure: canvas.edit/v1' in txt
    assert 'MUTATING (requires approval)' in txt


# ---------------------------------------------------------------------------
# 2. Local spec store, contract probe, drift invalidation & managed CLI
# ---------------------------------------------------------------------------


def test_local_spec_store_probe_drift_and_spec_missing(tmp_path, monkeypatch, capsys):
    storage = tmp_path / 'storage'
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    cap = bundles.capture_bundle(skill_dir, name='visual-tool', storage_root=storage)
    managed.adopt_snapshot(cap['bundle_id'], cap['snapshot_id'], skill_id='visual-tool', storage_root=storage)

    spec = _visual_spec()
    res = managed.import_skill_procedure('visual-tool', spec, bind=True, verify=True, storage_root=storage)
    assert res['probe']['status'] == 'COMPATIBLE'
    assert res['probe']['steps_passed'] == 5
    assert res['view']['procedure']['contract_status'] == 'VERIFIED'
    assert Path(res['saved']['path']).is_relative_to(storage / 'serve' / 'skills' / 'procedures' / 'visual-tool')

    # Local spec listing works.
    listed = proc.list_procedure_specs('visual-tool', storage_root=storage)
    assert len(listed) == 1 and listed[0]['procedure_id'] == 'canvas.edit/v1'

    # Modifying the local spec invalidates prior verification cleanly -> UNVERIFIED_AFTER_UPDATE.
    spec_v2 = deepcopy(spec)
    spec_v2['title'] = 'Updated visual canvas edit'
    proc.save_procedure_spec('visual-tool', spec_v2, storage_root=storage)
    view_after_edit = managed.effective_view('visual-tool', storage_root=storage)
    assert view_after_edit['procedure']['contract_status'] == 'UNVERIFIED_AFTER_UPDATE'
    with pytest.raises(ValueError, match='PROCEDURE_CONTRACT_UNVERIFIED'):
        proc.resolve_managed_skill_for_procedure('visual-tool', 'canvas.edit/v1', storage_root=storage)

    # Re-verifying restores VERIFIED.
    ver2 = managed.verify_skill_procedure('visual-tool', storage_root=storage)
    assert ver2['procedure']['contract_status'] == 'VERIFIED'

    # Editing an auxiliary file under runtime_source_dirs breaks live preflight!
    (skill_dir / 'lib' / 'helper.py').write_text('VERSION = 2\n', encoding='utf-8')
    with pytest.raises(ValueError, match='PROCEDURE_SKILL_ORIGIN_DRIFT'):
        proc.resolve_managed_skill_for_procedure('visual-tool', 'canvas.edit/v1', storage_root=storage)
    (skill_dir / 'lib' / 'helper.py').write_text('VERSION = 1\n', encoding='utf-8')

    # Deleting local spec file leaves effective_view safe with SPEC_MISSING (never crashes!).
    assert proc.remove_procedure_spec('visual-tool', 'canvas.edit/v1', storage_root=storage) is True
    view_missing = managed.effective_view('visual-tool', storage_root=storage)
    assert view_missing['procedure']['contract_status'] == 'SPEC_MISSING'
    assert 'Import a local procedure spec' in managed.format_effective(view_missing)

    # CLI wiring: tare skills procedure --import-spec --verify, --list, --unbind.
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(storage))
    spec_file = tmp_path / 'import_me.json'
    spec_file.write_text(json.dumps(spec), encoding='utf-8')

    assert bundles.main(['procedure', 'visual-tool', '--import-spec', str(spec_file), '--verify', '--json']) == 0
    imp_out = json.loads(capsys.readouterr().out)
    assert imp_out['probe']['status'] == 'COMPATIBLE'
    assert imp_out['view']['procedure']['contract_status'] == 'VERIFIED'

    assert bundles.main(['procedure', '--list', '--json']) == 0
    list_out = json.loads(capsys.readouterr().out)
    assert len(list_out) == 1 and list_out[0]['procedure_id'] == 'canvas.edit/v1'

    assert bundles.main(['procedure', 'visual-tool', '--unbind', '--json']) == 0
    unb_out = json.loads(capsys.readouterr().out)
    assert unb_out['procedure'] is None


def test_probe_detects_broken_contract_and_concurrent_spec_edit(tmp_path):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    spec = _visual_spec()
    bad_spec = deepcopy(spec)
    bad_spec['contract_probe']['payload_content'] = json.dumps([{'op': 'cross_file'}])
    probe = proc.probe_procedure_contract(bad_spec, skill_dir)
    assert probe['status'] == 'INCOMPATIBLE'
    assert probe['failed_step'] == 'dry_run'
    assert 'CROSS_FILE_EDIT_REFUSED' in probe['detail']

    # Concurrent unbind while probing must not resurrect binding.
    storage = tmp_path / 'storage'
    cap = bundles.capture_bundle(skill_dir, name='visual-race', storage_root=storage)
    managed.adopt_snapshot(cap['bundle_id'], cap['snapshot_id'], skill_id='visual-race', storage_root=storage)
    managed.import_skill_procedure('visual-race', spec, bind=True, verify=False, storage_root=storage)

    orig_probe = proc.probe_procedure_contract

    def _unbind_mid_probe(*args, **kwargs):
        managed.bind_procedure('visual-race', None, storage_root=storage)
        return orig_probe(*args, **kwargs)

    with pytest.raises(ValueError, match='changed or was unbound'):
        orig = proc.probe_procedure_contract
        try:
            proc.probe_procedure_contract = _unbind_mid_probe
            managed.verify_skill_procedure('visual-race', storage_root=storage)
        finally:
            proc.probe_procedure_contract = orig


# ---------------------------------------------------------------------------
# 3. Full execution lifecycle, immutable baseline.png across refine & non-visual
# ---------------------------------------------------------------------------


def test_read_only_dry_run_then_resume_approve_and_immutable_baseline_on_refine(tmp_path):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    ws, rel = _make_workspace(tmp_path / 'ws')
    run_dir = tmp_path / 'run_refine'
    spec = _visual_spec()
    target = ws / rel
    original_bytes = target.read_bytes()

    plan_calls = []
    review_calls = []

    def plan_fn(req):
        plan_calls.append(deepcopy(req))
        if req['revision'] == 1:
            return {
                'action': 'edit',
                'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [180, 40, 40]}],
                'crops': [[0, 0, 8, 8]],
                'rationale': 'first tint pass',
            }
        return {
            'action': 'edit',
            'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [40, 180, 60]}],
            'crops': [[2, 2, 8, 8]],
            'rationale': 'second green pass',
        }

    def review_fn(req):
        review_calls.append(deepcopy(req))
        if req['revision'] == 1:
            return {'action': 'refine', 'feedback': 'make hero green instead of red', 'rollback_before_refine': False}
        return {'action': 'accept', 'summary': 'hero is now crisp green'}

    # Step 1: allow_write=False halts BLOCKED after dry_run with workspace untouched.
    r1 = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Change hero color',
        skill_root=skill_dir, run_dir=run_dir, plan_fn=plan_fn, review_fn=review_fn,
        params={'canvas': 'main'}, allow_write=False, contract_status='VERIFIED',
    )
    assert r1['status'] == 'BLOCKED'
    assert r1['awaiting_write_approval'] is True
    assert target.read_bytes() == original_bytes
    assert len(plan_calls) == 1 and len(review_calls) == 0

    baseline_path = Path(r1['artifacts']['baseline_artifact'])
    assert baseline_path.name == 'baseline.png'
    baseline_bytes_rev1 = baseline_path.read_bytes()

    # Step 2: resume with allow_write=True applies rev 1, refines -> rev 2 -> ACCEPTED!
    r2 = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Change hero color',
        skill_root=skill_dir, run_dir=run_dir, plan_fn=plan_fn, review_fn=review_fn,
        params={'canvas': 'main'}, allow_write=True, resume=True, contract_status='VERIFIED',
    )
    assert r2['status'] == 'ACCEPTED'
    assert r2['revisions_used'] == 2
    assert len(plan_calls) == 2 and len(review_calls) == 2

    # Critical dogfood invariant #1: baseline.png was NEVER overwritten during rev 2 refine!
    assert baseline_path.read_bytes() == baseline_bytes_rev1
    rev2_before = run_dir / 'rev_2_before.png'
    assert rev2_before.is_file()
    assert rev2_before.read_bytes() != baseline_bytes_rev1  # reflects rev 1 red state
    assert Path(plan_calls[1]['before_artifact']) == rev2_before
    assert Path(plan_calls[1]['baseline_artifact']) == baseline_path
    assert Path(review_calls[1]['baseline_artifact']) == baseline_path
    assert Path(review_calls[1]['after_artifact']).name == 'rev_2_after.png'
    assert len(review_calls[1]['crop_artifacts']) == 1

    final_doc = json.loads(target.read_text(encoding='utf-8'))
    assert final_doc['canvases']['main'][0]['rgb'] == [40, 180, 60]


def test_dry_run_refusal_retry_and_escalation_and_check_gate(tmp_path):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    ws, rel = _make_workspace(tmp_path / 'ws')
    spec = _visual_spec()

    # 1) Refused dry_run (locked without --allow) retries cleanly on rev 2 with allow!
    calls = {'n': 0}

    def plan_retry(req):
        calls['n'] += 1
        if calls['n'] == 1:
            return {'action': 'edit', 'ops': [{'op': 'require_allow'}], 'rationale': 'try without allow'}
        assert 'locked_item' in (req.get('prior_feedback') or '')
        return {
            'action': 'edit',
            'ops': [{'op': 'require_allow'}, {'op': 'set_rgb', 'id': 'hero', 'rgb': [99, 88, 77]}],
            'allow': ['locked_item'],
            'rationale': 'pass allow',
        }

    r_ok = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit locked hero',
        skill_root=skill_dir, run_dir=tmp_path / 'run_retry',
        plan_fn=plan_retry, review_fn=lambda req: {'action': 'accept', 'summary': 'ok'},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_ok['status'] == 'ACCEPTED'
    assert r_ok['dry_run_refusals'] == 1

    # 2) Escalate from review with keep_edits=False restores exact baseline bytes!
    pre_bytes = (ws / rel).read_bytes()
    r_esc = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Complex change',
        skill_root=skill_dir, run_dir=tmp_path / 'run_esc',
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [1, 2, 3]}]},
        review_fn=lambda req: {'action': 'escalate', 'reason': 'needs full redraw', 'keep_edits': False},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_esc['status'] == 'ESCALATED_TO_FREE_AGENT'
    assert r_esc['rolled_back'] == 1
    assert (ws / rel).read_bytes() == pre_bytes

    # 3) Check gate refuses accept when check_rc != 0 without accept_with_warnings.
    r_chk = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Introduce warning',
        skill_root=skill_dir, run_dir=tmp_path / 'run_chk',
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_warning', 'value': True}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'ignored warning'},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_chk['status'] == 'BLOCKED'
    assert 'PROCEDURE_ACCEPT_REFUSED_CHECK_WARNINGS' in (r_chk['blocked_reason'] or '')


def test_non_visual_json_procedure_runs_with_zero_images(tmp_path):
    skill_dir = _make_nonvisual_skill(tmp_path / 'cfg_skill')
    ws = tmp_path / 'cfg_ws'
    ws.mkdir()
    (ws / 'settings.json').write_text(json.dumps({'mode': 'old', 'retries': 1}), encoding='utf-8')
    spec = _nonvisual_spec()

    probe = proc.probe_procedure_contract(spec, skill_dir)
    assert probe['status'] == 'COMPATIBLE'
    assert probe['steps_passed'] == 4

    seen_calls = []

    def fake_see(deployment, prompt, paths, **kwargs):
        seen_calls.append(list(paths))
        if len(seen_calls) == 1:
            return '```json\n{"action":"edit","patch":{"mode":"fast","retries":3},"rationale":"bump"}\n```'
        return '{"action":"accept","summary":"validated clean"}'

    fake_dep = {'id': 'd1', 'native_profile': {'endpoint': 'cli://codex', 'model': 'm1'}}
    plan_fn, review_fn = proc.make_model_hooks(fake_dep, procedure_id=spec['procedure_id'], see_fn=fake_see)

    receipt = proc.run_procedure(
        spec, workspace_root=ws, target_file='settings.json', prompt='Switch to fast mode',
        skill_root=skill_dir, run_dir=tmp_path / 'cfg_run',
        plan_fn=plan_fn, review_fn=review_fn, allow_write=True, contract_status='VERIFIED',
    )
    assert receipt['status'] == 'ACCEPTED'
    assert seen_calls == [[], []]  # zero image files passed to see()!
    assert json.loads((ws / 'settings.json').read_text(encoding='utf-8')) == {'mode': 'fast', 'retries': 3}


# ---------------------------------------------------------------------------
# 4. Durability (UNKNOWN / reconcile_unknown), confinement & resume pinning
# ---------------------------------------------------------------------------


def test_unknown_apply_reconcile_rollback_and_accept_disk_and_dry_mutation(tmp_path, monkeypatch):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    ws, rel = _make_workspace(tmp_path / 'ws')
    spec = _visual_spec()
    target = ws / rel
    orig_bytes = target.read_bytes()

    # 1) Apply interrupted -> UNKNOWN -> NEEDS_RECONCILIATION -> rollback restores bytes!
    run_rb = tmp_path / 'run_rb'
    orig_run_cli = proc._run_cli

    def interrupt_on_apply(prefix, args, **kwargs):
        if args[0] == 'apply' and '--dry' not in args:
            target.write_text('HALF WRITTEN', encoding='utf-8')
            raise subprocess.TimeoutExpired(cmd=args, timeout=1.0)
        return orig_run_cli(prefix, args, **kwargs)

    monkeypatch.setattr(proc, '_run_cli', interrupt_on_apply)
    r_unk = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit hero',
        skill_root=skill_dir, run_dir=run_rb,
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [5, 5, 5]}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'ok'},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_unk['status'] == 'NEEDS_RECONCILIATION'
    assert target.read_text(encoding='utf-8') == 'HALF WRITTEN'

    with pytest.raises(ValueError, match='PROCEDURE_WRITE_APPROVAL_REQUIRED'):
        proc.reconcile_unknown(run_rb, resolution='rollback', allow_write=False)

    rec = proc.reconcile_unknown(run_rb, resolution='rollback', allow_write=True)
    assert rec['status'] == 'FAILED'
    assert target.read_bytes() == orig_bytes

    # 2) Apply interrupted with valid edit on disk -> accept_disk -> resume finishes verify+review!
    run_acc = tmp_path / 'run_acc'

    def write_valid_then_timeout(prefix, args, **kwargs):
        if args[0] == 'apply' and '--dry' not in args:
            orig_run_cli(prefix, args, **kwargs)
            raise subprocess.TimeoutExpired(cmd=args, timeout=1.0)
        return orig_run_cli(prefix, args, **kwargs)

    monkeypatch.setattr(proc, '_run_cli', write_valid_then_timeout)
    r_unk2 = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit hero',
        skill_root=skill_dir, run_dir=run_acc,
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [77, 88, 99]}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'verified after accept_disk'},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_unk2['status'] == 'NEEDS_RECONCILIATION'

    monkeypatch.setattr(proc, '_run_cli', orig_run_cli)
    proc.reconcile_unknown(run_acc, resolution='accept_disk')
    r_resumed = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit hero',
        skill_root=skill_dir, run_dir=run_acc,
        plan_fn=lambda req: pytest.fail('plan must not re-run after accept_disk'),
        review_fn=lambda req: {'action': 'accept', 'summary': 'verified after accept_disk'},
        params={'canvas': 'main'}, allow_write=True, resume=True, contract_status='VERIFIED',
    )
    assert r_resumed['status'] == 'ACCEPTED'

    # 3) dry_run unexpectedly mutating target -> UNKNOWN -> accept_disk refused, rollback restores!
    run_dry_mut = tmp_path / 'run_dry_mut'
    pre_dry_bytes = target.read_bytes()
    r_dm = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Bad dry run',
        skill_root=skill_dir, run_dir=run_dry_mut,
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'mutate_on_dry'}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'ok'},
        params={'canvas': 'main'}, allow_write=False, contract_status='VERIFIED',
    )
    assert r_dm['status'] == 'NEEDS_RECONCILIATION'
    with pytest.raises(ValueError, match='PROCEDURE_ACCEPT_DISK_ONLY_FOR_APPLY'):
        proc.reconcile_unknown(run_dry_mut, resolution='accept_disk')
    proc.reconcile_unknown(run_dry_mut, resolution='rollback', allow_write=True)
    assert target.read_bytes() == pre_dry_bytes


def test_confinement_param_safety_and_resume_pinning(tmp_path):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    ws, rel = _make_workspace(tmp_path / 'ws')
    spec = _visual_spec()

    # run_dir inside workspace refused.
    with pytest.raises(ValueError, match='PROCEDURE_RUN_DIR_INSIDE_WORKSPACE'):
        proc.run_procedure(
            spec, workspace_root=ws, target_file=rel, prompt='hi',
            skill_root=skill_dir, run_dir=ws / 'inside_run',
            plan_fn=lambda r: {}, review_fn=lambda r: {}, params={'canvas': 'main'},
        )

    # Flag-like parameter refused.
    with pytest.raises(ValueError, match='PROCEDURE_PARAM_FLAG_REFUSED'):
        proc.run_procedure(
            spec, workspace_root=ws, target_file=rel, prompt='hi',
            skill_root=skill_dir, run_dir=tmp_path / 'r_flag',
            plan_fn=lambda r: {}, review_fn=lambda r: {}, params={'canvas': '--evil'},
        )

    # Resume refuses mutated spec_sha256 or mutated payload after dry-run.
    rd = tmp_path / 'r_pin'
    r1 = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit',
        skill_root=skill_dir, run_dir=rd,
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [1, 1, 1]}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'ok'},
        params={'canvas': 'main'}, allow_write=False, contract_status='VERIFIED',
    )
    assert r1['awaiting_write_approval'] is True

    spec_tampered = deepcopy(spec)
    spec_tampered['title'] = 'Tampered title'
    with pytest.raises(ValueError, match='PROCEDURE_RESUME_SKILL_MISMATCH'):
        proc.run_procedure(
            spec_tampered, workspace_root=ws, target_file=rel, prompt='Edit',
            skill_root=skill_dir, run_dir=rd,
            plan_fn=lambda r: {}, review_fn=lambda r: {},
            params={'canvas': 'main'}, allow_write=True, resume=True, contract_status='VERIFIED',
        )

    # Tampering with payload JSON on disk before resume triggers apply refusal.
    Path(r1['artifacts']['payload_path']).write_text('[{"op":"set_rgb","id":"hero","rgb":[9,9,9]}]\n', encoding='utf-8')
    r_tamp = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit',
        skill_root=skill_dir, run_dir=rd,
        plan_fn=lambda r: {}, review_fn=lambda r: {},
        params={'canvas': 'main'}, allow_write=True, resume=True, contract_status='VERIFIED',
    )
    assert r_tamp['status'] == 'BLOCKED'
    assert 'PROCEDURE_PAYLOAD_MODIFIED_AFTER_DRY_RUN' in (r_tamp['blocked_reason'] or '')


# ---------------------------------------------------------------------------
# 5. Vision composite sheet for cli://agy (Dogfood Fix #2) & workflow CLI
# ---------------------------------------------------------------------------


def test_pack_vision_sheet_and_agy_see_single_sheet(tmp_path, monkeypatch):
    PIL_Image = pytest.importorskip('PIL.Image')
    p1 = tmp_path / 'baseline.png'
    p2 = tmp_path / 'rev_1_after.png'
    p3 = tmp_path / 'rev_1_crop_0.png'
    p1.write_bytes(_make_png_bytes(64, 64, (200, 40, 40)))
    p2.write_bytes(_make_png_bytes(64, 64, (40, 200, 40)))
    p3.write_bytes(_make_png_bytes(1200, 600, (40, 40, 200)))

    assert turn_engine._pack_vision_sheet([p1], tmp_path / 'unused.png') is None
    sheet = turn_engine._pack_vision_sheet([p1, p2, p3], tmp_path / 'sheet.png')
    assert sheet is not None and sheet.is_file()
    with PIL_Image.open(sheet) as im:
        assert im.format == 'PNG'
        # Large 1200px tile was bounded to <= 960px, small 64px tiles were crisp-upscaled!
        assert im.width <= 16 + 960 + 16 + 192 + 16 + 50
        assert im.height > 200

    # Verify turn_engine.see() on cli://agy sends ONE vision_sheet.png when given 2+ images.
    captured_inputs = []

    def fake_run(argv, input=None, **kwargs):
        captured_inputs.append(json.loads(input.decode('utf-8')))
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{"ok":true}'}}) + '\n').encode('utf-8'),
            stderr=b'',
        )

    monkeypatch.setattr('relay.execution_scope.admit', lambda dep, role: None)
    monkeypatch.setattr(turn_engine.subprocess, 'run', fake_run)
    agy_dep = {
        'id': 'agy-1',
        'native_cli': {'executable': 'agy'},
        'native_profile': {'endpoint': 'cli://agy', 'model': 'gemini-test'},
    }

    ans = turn_engine.see(agy_dep, 'Compare them.', [p1, p2, p3], role='implementer')
    assert ans == '{"ok":true}'
    msg = captured_inputs[-1]['message']['content']
    assert 'vision_sheet.png' in msg
    assert 'one composite sheet containing 3 labeled images' in msg
    assert '[1] baseline.png, [2] rev_1_after.png, [3] rev_1_crop_0.png' in msg

    # Single image keeps direct single-file behavior; zero images skips view_file entirely!
    turn_engine.see(agy_dep, 'Describe one.', [p1], role='implementer')
    assert 'vision_sheet.png' not in captured_inputs[-1]['message']['content']
    assert 'baseline.png' in captured_inputs[-1]['message']['content']

    turn_engine.see(agy_dep, 'Pure text prompt.', [], role='implementer')
    assert captured_inputs[-1]['message']['content'] == 'Pure text prompt.'


def test_workflow_cli_run_procedure_and_reconcile_via_spec_and_param(tmp_path, monkeypatch, capsys):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    ws, rel = _make_workspace(tmp_path / 'ws')
    spec = _visual_spec()
    spec_file = tmp_path / 'local_spec.json'
    spec_file.write_text(json.dumps(spec), encoding='utf-8')
    run_dir = tmp_path / 'cli_run'

    fake_dep = {'id': 'd1', 'native_profile': {'endpoint': 'cli://agy', 'model': 'gemini-test'}}
    monkeypatch.setattr(proc, 'resolve_procedure_deployment', lambda **kw: ('agy-test', fake_dep))
    monkeypatch.setattr(
        proc, 'make_model_hooks',
        lambda dep, **kw: (
            lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [12, 34, 56]}]},
            lambda req: {'action': 'accept', 'summary': 'cli e2e ok'},
        ),
    )

    rc = workflow_compiler.main([
        'run-procedure', 'canvas.edit/v1',
        '--workspace', str(ws),
        '--target', rel,
        '--param', 'canvas=main',
        '--prompt', 'Recolor hero',
        '--run-dir', str(run_dir),
        '--spec', str(spec_file),
        '--skill-root', str(skill_dir),
        '--approve-write',
        '--format', 'json',
    ])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['status'] == 'ACCEPTED'
    assert receipt['params'] == {'canvas': 'main'}
    assert json.loads((ws / rel).read_text(encoding='utf-8'))['canvases']['main'][0]['rgb'] == [12, 34, 56]


def test_dry_run_write_ahead_unknown_midrun_runtime_drift_and_deleted_target_rollback(tmp_path, monkeypatch):
    skill_dir = _make_visual_skill(tmp_path / 'skill')
    ws, rel = _make_workspace(tmp_path / 'ws')
    spec = _visual_spec()
    target = ws / rel
    orig_bytes = target.read_bytes()

    # 1) dry_run persists UNKNOWN BEFORE invoking the CLI subprocess.
    rd_dry = tmp_path / 'rd_dry_wa'
    orig_run_cli = proc._run_cli
    observed_dry_state = []

    def spy_dry(prefix, args, **kwargs):
        if args[0] == 'apply' and '--dry' in args:
            st = proc.load_procedure_state(rd_dry)
            observed_dry_state.append(st['observations']['dry_run']['state'])
        return orig_run_cli(prefix, args, **kwargs)

    monkeypatch.setattr(proc, '_run_cli', spy_dry)
    r_wa = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit',
        skill_root=skill_dir, run_dir=rd_dry,
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [2, 3, 4]}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'ok'},
        params={'canvas': 'main'}, allow_write=False, contract_status='VERIFIED',
    )
    assert r_wa['awaiting_write_approval'] is True
    assert observed_dry_state == ['UNKNOWN']
    monkeypatch.setattr(proc, '_run_cli', orig_run_cli)

    # 2) Runtime source edited mid-run during model planning blocks dry_run/apply without invoking CLI!
    rd_drift = tmp_path / 'rd_drift'

    def plan_tampers_runtime(req):
        (skill_dir / 'lib' / 'helper.py').write_text('VERSION = 999\n', encoding='utf-8')
        return {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [9, 9, 9]}]}

    r_drift = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit',
        skill_root=skill_dir, run_dir=rd_drift,
        plan_fn=plan_tampers_runtime,
        review_fn=lambda req: {'action': 'accept', 'summary': 'should never run'},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_drift['status'] == 'BLOCKED'
    assert 'PROCEDURE_RUNTIME_DRIFTED_MID_RUN' in (r_drift['blocked_reason'] or '')
    assert target.read_bytes() == orig_bytes
    (skill_dir / 'lib' / 'helper.py').write_text('VERSION = 1\n', encoding='utf-8')

    # 3) Interrupted apply that deletes target file can still be restored by approved rollback!
    rd_del = tmp_path / 'rd_del'

    def delete_on_apply(prefix, args, **kwargs):
        if args[0] == 'apply' and '--dry' not in args:
            target.unlink()
            raise subprocess.TimeoutExpired(cmd=args, timeout=1.0)
        return orig_run_cli(prefix, args, **kwargs)

    monkeypatch.setattr(proc, '_run_cli', delete_on_apply)
    r_del = proc.run_procedure(
        spec, workspace_root=ws, target_file=rel, prompt='Edit',
        skill_root=skill_dir, run_dir=rd_del,
        plan_fn=lambda req: {'action': 'edit', 'ops': [{'op': 'set_rgb', 'id': 'hero', 'rgb': [7, 7, 7]}]},
        review_fn=lambda req: {'action': 'accept', 'summary': 'ok'},
        params={'canvas': 'main'}, allow_write=True, contract_status='VERIFIED',
    )
    assert r_del['status'] == 'NEEDS_RECONCILIATION'
    assert not target.exists()

    rec = proc.reconcile_unknown(rd_del, resolution='rollback', allow_write=True)
    assert rec['status'] == 'FAILED'
    assert target.is_file() and target.read_bytes() == orig_bytes
