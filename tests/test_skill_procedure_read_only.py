"""Tests for skill-agnostic `mode: "read_only_investigation"` procedural skills (SKL-04 / SKL-07)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import sys

import pytest

from relay import managed_skills as managed
from relay import skill_bundles as bundles
from relay import skill_procedure as proc
from relay import skill_procedure_deriver as deriver


_FAKE_READONLY_CLI = """import json, pathlib, sys

cmd = sys.argv[1]
args = sys.argv[2:]
def _arg(flag, default=None):
    if flag in args:
        return args[args.index(flag) + 1]
    return default

target = pathlib.Path(_arg('--target'))
work = pathlib.Path(_arg('--work'))
out = _arg('--out')

# Enforce strict confinement: work_dir and out must be strictly outside target.parent!
if work.resolve() == target.resolve().parent or work.resolve().is_relative_to(target.resolve().parent):
    print('CONFINEMENT_ERROR: work inside target parent', file=sys.stderr)
    raise SystemExit(2)

raw = target.read_bytes()
if cmd == 'observe':
    res = {'cmd': 'observe', 'size': len(raw), 'magic_hex': raw[:4].hex(), 'work_seen': work.name}
elif cmd == 'query':
    payload = json.loads(pathlib.Path(_arg('--query')).read_text(encoding='utf-8'))
    if payload.get('mutate_target'):
        target.write_bytes(raw + b'TAMPER')
    if payload.get('delete_target'):
        target.unlink()
    if payload.get('fail'):
        print('BAD_QUERY_SYNTAX', file=sys.stderr)
        raise SystemExit(1)
    needle = str(payload.get('find') or '').encode('ascii')
    res = {
        'cmd': 'query',
        'find': payload.get('find'),
        'found': (needle in raw) if needle else False,
        'round_tag': payload.get('round_tag', 'r1'),
    }
    # Persist a confined cache marker inside work_dir to prove work_dir persists across refine rounds.
    cache_file = work / 'cache.txt'
    prior = cache_file.read_text(encoding='utf-8') if cache_file.is_file() else ''
    cache_file.write_text(prior + res['round_tag'] + '\\n', encoding='utf-8')
    res['cache_lines'] = len(cache_file.read_text(encoding='utf-8').splitlines())
else:
    raise SystemExit(2)

text = json.dumps(res)
if out:
    pathlib.Path(out).write_text(text + '\\n', encoding='utf-8')
if '--quiet' not in args:
    print(text)
"""


def _make_readonly_spec(*, use_b64: bool = False) -> dict:
    probe_fix = (
        {'fixture_content_base64': base64.b64encode(b'\x7fELFALPHA_MARKER\x00').decode('ascii')}
        if use_b64
        else {'fixture_content': 'HEADER ALPHA_MARKER BETA_MARKER\n'}
    )
    return {
        'schema': proc.SPEC_SCHEMA,
        'mode': 'read_only_investigation',
        'procedure_id': 'inspector.query/v1',
        'title': 'Read-only artifact inspector',
        'description': 'Observe header metadata and run bounded read-only queries without mutating target.',
        'runner': {
            'runtime': 'python',
            'entrypoint': 'bin/inspector.py',
            'runtime_source_dirs': ['bin'],
            'runtime_source_exts': ['.py'],
        },
        'target': {'allowed_extensions': []},
        'parameters': {},
        'steps': {
            'observe': {
                'out_filename': 'observe.json',
                'argv': ['observe', '--target', '{target_file}', '--work', '{work_dir}', '--out', '{out_file}'],
            },
            'plan': {
                'instructions': 'Emit a JSON query object {"find": "<token>", "round_tag": "r1"} under query, or finish/escalate.',
                'payload_format': 'json_file',
                'payload_field': 'query',
                'payload_type': 'object',
                'max_payload_bytes': 4096,
                'max_payload_items': 8,
            },
            'execute': {
                'out_filename': 'rev_{rev}_result.json',
                'argv': ['query', '--target', '{target_file}', '--query', '{payload_file}', '--work', '{work_dir}', '--out', '{out_file}'],
            },
            'review': {
                'instructions': 'Verify grounded query findings; accept with summary, refine with follow-up, or escalate.',
            },
        },
        'budgets': {'default_max_revisions': 3, 'hard_max_revisions': 5, 'cmd_timeout_s': 30.0},
        'contract_probe': {
            'fixture_filename': 'sample.bin',
            **probe_fix,
            'payload_filename': 'probe_query.json',
            'payload_content': json.dumps({'find': 'ALPHA_MARKER', 'round_tag': 'probe'}),
            'steps': [
                {
                    'name': 'observe',
                    'argv': ['observe', '--target', '{fixture_file}', '--work', '{work_dir}', '--out', '{out_file}'],
                    'out_filename': 'probe_obs.json',
                    'expect_rc': 0,
                    'expect_stdout_contains': '"observe"',
                },
                {
                    'name': 'query',
                    'argv': ['query', '--target', '{fixture_file}', '--query', '{payload_file}', '--work', '{work_dir}', '--out', '{out_file}'],
                    'out_filename': 'probe_res.json',
                    'expect_rc': 0,
                    'expect_stdout_contains': '"found": true',
                },
            ],
        },
    }


def _make_readonly_skill(tmp_path: Path) -> Path:
    root = tmp_path / 'readonly_skill'
    (root / 'bin').mkdir(parents=True)
    (root / 'bin' / 'inspector.py').write_text(_FAKE_READONLY_CLI, encoding='utf-8')
    (root / 'SKILL.md').write_text(
        '---\nname: readonly-inspector\ndescription: Strictly read-only inspector CLI.\n---\n\n'
        '# Read-only Inspector\nUse `python bin/inspector.py observe` and `query`.\n',
        encoding='utf-8',
    )
    return root


def test_read_only_spec_validation_and_4_stage_compilation() -> None:
    spec = _make_readonly_spec(use_b64=True)
    validated = proc.validate_procedure_spec(spec)
    assert validated['mode'] == 'read_only_investigation'
    assert set(validated['steps']) == {'observe', 'plan', 'execute', 'review'}

    compiled = proc.compile_procedure(validated)
    assert compiled['mode'] == 'read_only_investigation'
    assert compiled['execution_order'] == ['observe', 'plan', 'execute', 'review']
    assert compiled['mutating_nodes'] == []
    assert compiled['deterministic_nodes'] == ['observe', 'execute']
    assert compiled['model_nodes'] == ['plan', 'review']
    rendered = proc.render_compiled_procedure(compiled)
    assert 'mode=read_only_investigation' in rendered

    # Forbidden edit_target steps or expect_changed_fixture are rejected fail-closed.
    bad_apply = _make_readonly_spec()
    bad_apply['steps']['apply'] = {'argv': ['apply', '{target_file}']}
    with pytest.raises(ValueError, match='not allowed in read_only_investigation'):
        proc.validate_procedure_spec(bad_apply)

    bad_probe = _make_readonly_spec()
    bad_probe['contract_probe']['steps'][0]['expect_changed_fixture'] = True
    with pytest.raises(ValueError, match='cannot set expect_changed_fixture'):
        proc.validate_procedure_spec(bad_probe)


def test_read_only_probe_stages_input_disjoint_from_work_and_supports_base64(tmp_path: Path) -> None:
    skill_root = _make_readonly_skill(tmp_path)
    spec = _make_readonly_spec(use_b64=True)
    probe = proc.probe_procedure_contract(spec, skill_root, runtime_bin=sys.executable)
    assert probe['status'] == 'COMPATIBLE', probe
    assert probe['steps_passed'] == 2


def test_read_only_run_multi_round_early_finish_and_mutation_veto(tmp_path: Path) -> None:
    skill_root = _make_readonly_skill(tmp_path)
    ws = tmp_path / 'workspace'
    ws.mkdir()
    target = ws / 'artifact.bin'
    target.write_bytes(b'\x7fELF_ALPHA_MARKER_BETA_MARKER')
    spec = _make_readonly_spec()

    # 1) Multi-round refine preserves observe + work_dir cache and completes without --approve-write!
    plan_calls = {'n': 0}
    review_calls = {'n': 0}

    def _plan_multi(req: dict) -> dict:
        plan_calls['n'] += 1
        assert req['mode'] == 'read_only_investigation'
        if plan_calls['n'] == 1:
            return {'action': 'query', 'query': {'find': 'ALPHA_MARKER', 'round_tag': 'r1'}, 'rationale': 'check alpha'}
        assert req['prior_findings']
        return {'action': 'query', 'query': {'find': 'BETA_MARKER', 'round_tag': 'r2'}, 'rationale': 'check beta'}

    def _review_multi(req: dict) -> dict:
        review_calls['n'] += 1
        assert req['mode'] == 'read_only_investigation'
        out = json.loads(req['execute_output'])
        if review_calls['n'] == 1:
            assert out['found'] is True and out['cache_lines'] == 1
            return {'action': 'refine', 'feedback': 'Now also confirm BETA_MARKER'}
        assert out['found'] is True and out['cache_lines'] == 2
        return {'action': 'accept', 'summary': 'Verified ALPHA_MARKER and BETA_MARKER with target intact.'}

    rec = proc.run_procedure(
        spec,
        workspace_root=ws,
        target_file='artifact.bin',
        prompt='Confirm ALPHA_MARKER and BETA_MARKER',
        skill_root=skill_root,
        run_dir=tmp_path / 'run_multi',
        plan_fn=_plan_multi,
        review_fn=_review_multi,
        allow_write=False,  # Zero write approval needed for read_only_investigation!
        runtime_bin=sys.executable,
    )
    assert rec['status'] == 'ACCEPTED'
    assert rec['mode'] == 'read_only_investigation'
    assert rec['target_verified_unchanged'] is True
    assert rec['revisions_used'] == 2
    assert rec['awaiting_write_approval'] is False
    assert Path(rec['artifacts']['execute_artifact']).is_file()
    assert 'target_verified_unchanged=True' in proc.render_procedure_receipt(rec)

    # 2) Early finish directly from plan after cheap observe (1 model call, 0 execute calls).
    rec_fast = proc.run_procedure(
        spec,
        workspace_root=ws,
        target_file='artifact.bin',
        prompt='Report file magic bytes only',
        skill_root=skill_root,
        run_dir=tmp_path / 'run_fast',
        plan_fn=lambda req: {'action': 'finish', 'summary': 'Magic is 7f454c46 (ELF) from observe.'},
        review_fn=lambda req: pytest.fail('review should not run after early finish'),
        allow_write=False,
        runtime_bin=sys.executable,
    )
    assert rec_fast['status'] == 'ACCEPTED'
    assert rec_fast['model_calls_used'] == 1
    assert rec_fast['revisions_used'] == 0
    assert rec_fast['target_verified_unchanged'] is True

    # 3) If an execute command unexpectedly mutates the target file, fail closed immediately!
    rec_mut = proc.run_procedure(
        spec,
        workspace_root=ws,
        target_file='artifact.bin',
        prompt='Trigger mutation veto',
        skill_root=skill_root,
        run_dir=tmp_path / 'run_mut',
        plan_fn=lambda req: {'action': 'query', 'query': {'find': 'ALPHA', 'mutate_target': True}},
        review_fn=lambda req: {'action': 'accept', 'summary': 'should never reach review'},
        allow_write=False,
        runtime_bin=sys.executable,
    )
    assert rec_mut['status'] == 'FAILED'
    assert 'PROCEDURE_READ_ONLY_TARGET_MUTATED' in (rec_mut.get('blocked_reason') or '')
    assert rec_mut['target_verified_unchanged'] is False

    # 4) Target deletion during execute fails cleanly with PROCEDURE_READ_ONLY_TARGET_MUTATED (never crashes).
    target_del = ws / 'ephemeral.bin'
    target_del.write_bytes(b'\x7fELF_EPHEMERAL')
    rec_del = proc.run_procedure(
        spec,
        workspace_root=ws,
        target_file='ephemeral.bin',
        prompt='Trigger deletion veto',
        skill_root=skill_root,
        run_dir=tmp_path / 'run_del',
        plan_fn=lambda req: {'action': 'query', 'query': {'find': 'ELF', 'delete_target': True}},
        review_fn=lambda req: {'action': 'accept', 'summary': 'should never reach review'},
        allow_write=False,
        runtime_bin=sys.executable,
    )
    assert rec_del['status'] == 'FAILED'
    assert 'PROCEDURE_READ_ONLY_TARGET_MUTATED' in (rec_del.get('blocked_reason') or '')
    assert rec_del['target_verified_unchanged'] is False

    # 5) File-only JSON output (--quiet --out {out_file}) passes probe extract_json cleanly.
    spec_quiet = _make_readonly_spec(use_b64=True)
    spec_quiet['contract_probe']['steps'][0]['argv'].append('--quiet')
    spec_quiet['contract_probe']['steps'][0]['expect_stdout_contains'] = None
    spec_quiet['contract_probe']['steps'][0]['extract_json'] = {'magic': 'magic_hex'}
    probe_q = proc.probe_procedure_contract(spec_quiet, skill_root, runtime_bin=sys.executable)
    assert probe_q['status'] == 'COMPATIBLE', probe_q


def test_deriver_derives_and_adopts_read_only_investigation_skill(tmp_path: Path) -> None:
    storage = tmp_path / 'storage'
    skill_root = _make_readonly_skill(tmp_path)
    snap = bundles.capture_bundle(skill_root, name='readonly-inspector', storage_root=storage)
    managed.adopt_snapshot(snap['bundle_id'], snap['snapshot_id'], skill_id='readonly-inspector', storage_root=storage)

    candidate = _make_readonly_spec(use_b64=True)
    result = deriver.derive_procedure_spec(
        'readonly-inspector',
        adopt=True,
        storage_root=storage,
        runtime_bin=sys.executable,
        deployment_override=('test-route', {'id': 'd1', 'native_profile': {'endpoint': 'cli://codex', 'model': 'm-frontier'}}),
        see_fn=lambda dep, prompt, imgs, **kw: json.dumps({
            'action': 'spec',
            'analysis': {
                'deterministic_steps': ['observe', 'query'],
                'creative_steps': ['plan', 'review'],
                'escalate_when': ['format unsupported'],
            },
            'spec': candidate,
        }),
    )
    assert result['status'] == 'DERIVED_VERIFIED'
    assert result['adopted'] is True
    assert result['probe']['status'] == 'COMPATIBLE'
    loaded = proc.load_procedure_spec('readonly-inspector', 'inspector.query/v1', storage_root=storage)
    assert loaded['mode'] == 'read_only_investigation'


@pytest.mark.parametrize('cap,expected_calls,exit_code', [(None, 2, 0), (0.50, 1, 2)])
def test_http_procedure_posts_each_receipt_before_the_next_call(tmp_path, monkeypatch, capsys, cap, expected_calls, exit_code):
    from relay import native_catalog, native_generation, provider_spend, workflow_compiler

    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'fixture')
    dep = native_catalog.select('openrouter-mimo-v2-6-pro')
    calls = []

    class FixtureHttp:
        endpoint = dep['native_profile']['endpoint']

        def post(self, path, body, control):
            calls.append(path)
            reply = ({'action': 'query', 'query': {'find': 'ALPHA_MARKER'}, 'rationale': 'check'} if len(calls) == 1
                     else {'action': 'accept', 'summary': 'marker found'})
            return {'model': dep['model'], 'provider': 'Fixture Host',
                    'choices': [{'message': {'role': 'assistant', 'content': json.dumps(reply)}, 'finish_reason': 'stop'}],
                    'usage': {'prompt_tokens': 100, 'completion_tokens': 10, 'total_tokens': 110, 'cost': 0.60,
                              'prompt_tokens_details': {'cached_tokens': 0}}}

    monkeypatch.setattr(native_generation, 'inference_client', lambda *args, **kwargs: FixtureHttp())
    provider_spend.set_daily_cap(cap)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'sample.txt').write_text('ALPHA_MARKER', encoding='utf-8')
    spec = tmp_path / 'spec.json'
    spec.write_text(json.dumps(_make_readonly_spec()), encoding='utf-8')
    rc = workflow_compiler.main([
        'run-procedure', 'inspector.query/v1', '--workspace', str(workspace), '--target', 'sample.txt',
        '--prompt', 'Confirm ALPHA_MARKER', '--run-dir', str(tmp_path / 'run'), '--spec', str(spec),
        '--skill-root', str(_make_readonly_skill(tmp_path)), '--format', 'json', '--route', dep['id'],
    ])
    output = capsys.readouterr().out
    assert len(calls) == expected_calls, output
    assert provider_spend.spent_today() == pytest.approx(expected_calls * 0.60)
    assert rc == exit_code, output
    assert ('DAILY_SPEND_CAP' if cap else 'ACCEPTED') in output


def test_http_procedure_records_a_billed_failure_before_reporting_it(tmp_path, monkeypatch):
    from relay import native_catalog, native_generation, provider_spend

    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    dep = native_catalog.select('openrouter-mimo-v2-6-pro')
    receipt = {'attempt_id': 'attempt-1', 'failure_class': 'RESPONSE_INCOMPLETE',
               'usage': {'cost': 0.15, 'prompt_tokens': 100, 'completion_tokens': 5, 'total_tokens': 105}}
    monkeypatch.setattr(native_generation, 'generate_text', lambda *args, **kwargs: (False, '', receipt))
    plan, _ = proc.make_model_hooks(dep, procedure_id='inspector.query/v1')
    with pytest.raises(ValueError, match='RESPONSE_INCOMPLETE'):
        plan({'mode': 'read_only_investigation', 'procedure_id': 'inspector.query/v1', 'target_file': 'sample.txt',
              'revision': 1, 'max_revisions': 2, 'prompt': 'inspect', 'observe_output': '{}',
              'plan_spec': _make_readonly_spec()['steps']['plan']})
    assert provider_spend.spent_today() == pytest.approx(0.15)


def test_read_only_procedure_accepts_local_http_route_and_uses_generate_text(tmp_path: Path, monkeypatch) -> None:
    ro_spec = proc.validate_procedure_spec(_make_readonly_spec())
    assert proc.procedure_requires_multimodal(ro_spec) is False
    assert proc.procedure_requires_multimodal({'mode': 'edit_target', 'steps': {}}) is True

    # Validated read_only_investigation spec with observe.capture_artifact MUST still require multimodal CLI!
    for cap_multimodal in (True, False):
        ro_with_img = _make_readonly_spec()
        ro_with_img['steps']['observe']['capture_artifact'] = {
            'filename': 'baseline.png',
            'argv': ['observe', '--target', '{target_file}', '--work', '{work_dir}', '--out', '{artifact_path}'],
            'multimodal': cap_multimodal,
        }
        validated_img_spec = proc.validate_procedure_spec(ro_with_img)
        assert proc.procedure_requires_multimodal(validated_img_spec) is True

    local_dep = {
        'id': 'fleet-swift27b',
        'native_profile': {'endpoint': 'http://127.0.0.1:8080/v1', 'model': 'swift27b'},
    }
    monkeypatch.setattr('relay.turn_engine.available', lambda route: (local_dep, None) if route == 'swift27b' else (None, 'missing'))
    monkeypatch.setattr('relay.execution_scope.admit', lambda dep, role: None)
    monkeypatch.setattr('relay.challenger.local', lambda dep: dep.get('id') == 'fleet-swift27b')
    monkeypatch.setattr('relay.model_signals.klass', lambda dep: None)

    # Multimodal procedures still reject HTTP endpoints fail-closed.
    with pytest.raises(ValueError, match='PROCEDURE_ROUTE_UNSUPPORTED_ENDPOINT'):
        proc.resolve_procedure_deployment(route='swift27b', min_model_class='cheap', require_multimodal=True)

    # Text-only read_only_investigation accepts unclassed local HTTP routes at the 'cheap' floor...
    rname, dep = proc.resolve_procedure_deployment(route='swift27b', min_model_class='cheap', require_multimodal=False)
    assert rname == 'swift27b' and dep is local_dep

    # ...while still failing closed when a higher floor ('middling'/'frontier') is required.
    with pytest.raises(ValueError, match='PROCEDURE_ROUTE_BELOW_MIN_MODEL_CLASS'):
        proc.resolve_procedure_deployment(route='swift27b', min_model_class='middling', require_multimodal=False)

    # make_model_hooks uses tool-free native_generation.generate_text for HTTP routes and refuses image artifacts.
    calls = []

    def fake_gen(d, model_id, prompt, timeout, **kw):
        calls.append((d['id'], model_id, kw.get('system')))
        return True, '{"action":"finish","summary":"grounded local http"}', {'status': 'ok'}

    monkeypatch.setattr('relay.native_generation.generate_text', fake_gen)
    plan_fn, review_fn = proc.make_model_hooks(local_dep, procedure_id='inspector.query/v1')
    out = plan_fn({
        'mode': 'read_only_investigation',
        'procedure_id': 'inspector.query/v1',
        'target_file': 'sample.bin',
        'revision': 1,
        'max_revisions': 2,
        'prompt': 'inspect header',
        'observe_output': '{}',
        'plan_spec': ro_spec['steps']['plan'],
    })
    assert out == {'action': 'finish', 'summary': 'grounded local http'}
    assert calls and calls[0][:2] == ('fleet-swift27b', 'swift27b')

    img = tmp_path / 'shot.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\n')
    with pytest.raises(ValueError, match='PROCEDURE_ROUTE_UNSUPPORTED_MULTIMODAL'):
        review_fn({
            'mode': 'edit_target',
            'procedure_id': 'inspector.query/v1',
            'target_file': 'sample.bin',
            'revision': 1,
            'max_revisions': 2,
            'prompt': 'check image',
            'multimodal': True,
            'baseline_artifact': str(img),
            'review_spec': ro_spec['steps']['review'],
        })
