"""Offline contract and falsifier tests for Workflow IR v2 (SPEC-OS-WORKFLOW-IR-V2-001)."""
from __future__ import annotations

import copy
import pytest

from relay import workflow_ir_v2 as ir2
from relay.workflow_reducer import reduce_workflow


def _full_valid_plan() -> dict:
    return {
        'schema': ir2.SCHEMA,
        'id': 'asset-pipeline',
        'revision': 1,
        'title': 'Hybrid pixel art + ComfyUI + deterministic export + code integration',
        'description': 'Validates all five closed v2 operators and artifact reachability.',
        'params': {
            'prompt': {'type': 'string', 'required': True},
            'seed': {'type': 'int', 'required': False, 'default': 42},
            'scale': {'type': 'float', 'required': False, 'default': 2.0},
            'publish': {'type': 'bool', 'required': False, 'default': False},
        },
        'nodes': [
            {
                'id': 'base_sprite',
                'operator_ref': ir2.OP_SKILL,
                'depends_on': [],
                'spec': {
                    'procedure_id': 'pxl.scene_edit/v1',
                    'skill': 'pxl-pixel-art',
                    'target': 'assets/hero.px.js',
                    'prompt': 'Draw base hero: {param:prompt}',
                    'mutating': False,
                },
            },
            {
                'id': 'comfy_variants',
                'operator_ref': ir2.OP_MEDIA,
                'depends_on': ['base_sprite'],
                'spec': {
                    'backend': 'comfyui',
                    'mode': 'workflow',
                    'gateway': 'aaaaa',
                    'workflow_file': '.tare/workflows/comfy/img2img.json',
                    'input_artifacts': {'sketch': '{artifact:base_sprite.artifact}'},
                    'overrides': {
                        '6.inputs.text': '{param:prompt}',
                        '3.inputs.seed': '{param:seed}',
                        '12.inputs.image': '{uploaded:sketch}',
                    },
                    'expected_outputs': 2,
                },
            },
            {
                'id': 'pick_variant',
                'operator_ref': ir2.OP_HUMAN,
                'depends_on': ['comfy_variants'],
                'spec': {
                    'prompt': 'Choose the best variant for {param:prompt}',
                    'review_artifacts': [
                        '{artifact:comfy_variants.image_0}',
                        '{artifact:comfy_variants.image_1}',
                    ],
                    'choices': {
                        'v0': '{artifact:comfy_variants.image_0}',
                        'v1': '{artifact:comfy_variants.image_1}',
                    },
                },
            },
            {
                'id': 'post_process',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': ['pick_variant'],
                'spec': {
                    'runtime': 'python',
                    'argv': [
                        'scripts/pack.py',
                        '--in', '{artifact:pick_variant.selected}',
                        '--scale', '{param:scale}',
                        '--out', '{workspace}/assets/hero.png',
                    ],
                    'mutating': True,
                    'sandbox': False,
                },
                'outputs': {
                    'hero_png': {'path': 'assets/hero.png', 'scope': 'workspace'},
                },
            },
            {
                'id': 'wire_code',
                'operator_ref': ir2.OP_WORK,
                'depends_on': ['post_process'],
                'spec': {
                    'work_id': 'integrate-hero-sprite',
                    'graph_path': 'work-graph.json',
                },
            },
        ],
    }


def test_compile_full_five_operator_plan_and_reducer_adapter():
    plan = _full_valid_plan()
    compiled = ir2.compile_workflow_v2(plan)
    assert compiled['schema'] == ir2.SCHEMA
    assert compiled['id'] == 'asset-pipeline'
    by_id = {n['id']: n for n in compiled['nodes']}
    assert by_id['base_sprite']['resource_class'] == 'cpu'
    assert by_id['comfy_variants']['resource_class'] == 'gpu:aaaaa'
    assert by_id['pick_variant']['resource_class'] == 'wait'
    assert by_id['post_process']['resource_class'] == 'workspace_write'
    assert by_id['wire_code']['resource_class'] == 'workspace_write'
    assert ir2.descendants_of(compiled, 'comfy_variants') == {'pick_variant', 'post_process', 'wire_code'}
    assert ir2.descendants_of(compiled, 'wire_code') == set()

    # Adapts cleanly to frozen v1 reducer without modifying workflow_reducer.py.
    reducer_plan = ir2.to_reducer_plan(compiled)
    obs = {n['id']: {'state': 'PENDING', 'ready': True} for n in compiled['nodes']}
    decision = reduce_workflow(reducer_plan, obs)
    assert decision['status'] == 'READY'
    assert decision['next_node'] == 'base_sprite'
    assert decision['ready'] == ['base_sprite']

    rendered = ir2.render_compiled_v2(compiled)
    assert 'Workflow v2: asset-pipeline (rev 1)' in rendered
    assert 'gpu:aaaaa' in rendered
    assert 'selected' in rendered


def test_preset_media_mode_validates_int_param_types():
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'preset-gen',
        'revision': 1,
        'params': {
            'prompt': {'type': 'string', 'required': True},
            'seed': {'type': 'int', 'default': 7},
        },
        'nodes': [{
            'id': 'gen',
            'operator_ref': ir2.OP_MEDIA,
            'depends_on': [],
            'spec': {
                'backend': 'comfyui',
                'mode': 'preset',
                'model': 'juggernaut-xl',
                'prompt': '{param:prompt}',
                'seed': '{param:seed}',
                'width': 512,
                'height': 512,
                'steps': 20,
            },
        }],
    }
    compiled = ir2.compile_workflow_v2(plan)
    assert compiled['nodes'][0]['resource_class'] == 'gpu:default'

    bad = copy.deepcopy(plan)
    bad['params']['seed'] = {'type': 'string', 'default': 'not-int'}
    with pytest.raises(ValueError, match='WORKFLOW_V2_MEDIA_PRESET_PARAM_TYPE_INVALID'):
        ir2.compile_workflow_v2(bad)


@pytest.mark.parametrize('mutator,expected', [
    (lambda p: p.update(schema='tare.tools/workflow-ir/1'), 'WORKFLOW_V2_SCHEMA_UNSUPPORTED'),
    (lambda p: p.update(extra_key=1), 'WORKFLOW_V2_PLAN_FIELDS_INVALID'),
    (lambda p: p['nodes'][0].update(operator_ref='eval.python/v1'), 'WORKFLOW_V2_UNSUPPORTED_OPERATOR'),
    (lambda p: p['nodes'][0]['depends_on'].append('wire_code'), 'WORKFLOW_V2_DEPENDENCY_CYCLE'),
    (lambda p: p['nodes'][0]['depends_on'].append('missing-node'), 'WORKFLOW_V2_DEPENDENCY_ABSENT'),
    (lambda p: p['nodes'][3]['spec'].update(mutating=False), 'WORKFLOW_V2_UNDECLARED_WORKSPACE_WRITE'),
    (lambda p: p['nodes'][3].update(resource_class='cpu'), 'WORKFLOW_V2_RESOURCE_CLASS_UNSAFE'),
    (lambda p: p['nodes'][1].update(resource_class='cpu'), 'WORKFLOW_V2_RESOURCE_CLASS_UNSAFE'),
    (lambda p: p['nodes'][1].update(outputs={'out': {'path': 'a.png', 'scope': 'workspace'}}), 'WORKFLOW_V2_MEDIA_WORKSPACE_OUTPUT_FORBIDDEN'),
    (lambda p: p['nodes'][2].update(outputs={'x': {'path': 'x.txt', 'scope': 'run'}}), 'WORKFLOW_V2_HUMAN_OUTPUTS_FORBIDDEN'),
    (lambda p: p['nodes'][3]['spec'].update(env={'LD_PRELOAD': '/tmp/evil.so'}), 'WORKFLOW_V2_COMMAND_ENV_INVALID'),
    (lambda p: p['nodes'][3]['spec']['argv'].append('{param:undeclared}'), 'WORKFLOW_V2_PARAM_UNDECLARED'),
    (lambda p: p['nodes'][3]['spec']['argv'].append('{artifact:base_sprite.nonexistent}'), 'WORKFLOW_V2_ARTIFACT_UNKNOWN'),
    (lambda p: p['nodes'][3]['spec']['argv'].append('{unknown_token}'), 'WORKFLOW_V2_PLACEHOLDER_UNKNOWN'),
    (lambda p: p['nodes'][3]['spec']['argv'].append('{broken'), 'WORKFLOW_V2_PLACEHOLDER_INVALID'),
    (lambda p: p['nodes'][1]['spec']['overrides'].update({'12.inputs.image': '{uploaded:missing}'}), 'WORKFLOW_V2_UPLOADED_UNDECLARED'),
    (lambda p: p['nodes'][3]['outputs']['hero_png'].update(path='../escape.png'), 'WORKFLOW_V2_OUTPUT_PATH_INVALID'),
    (lambda p: p['nodes'][3]['outputs']['hero_png'].update(path='{run_dir}/bad.png'), 'WORKFLOW_V2_OUTPUT_PLACEHOLDER_INVALID'),
])
def test_compile_rejects_invalid_plans_fail_closed(mutator, expected):
    plan = _full_valid_plan()
    mutator(plan)
    with pytest.raises(ValueError, match=expected):
        ir2.compile_workflow_v2(plan)


def test_non_ancestor_artifact_reference_is_refused():
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'sibling-ref',
        'revision': 1,
        'nodes': [
            {
                'id': 'left',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {'argv': ['echo', 'hi']},
                'outputs': {'out': {'path': 'out.txt', 'scope': 'run'}},
            },
            {
                'id': 'right',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],  # sibling, NOT ancestor!
                'spec': {'argv': ['cat', '{artifact:left.out}']},
            },
        ],
    }
    with pytest.raises(ValueError, match='WORKFLOW_V2_ARTIFACT_NOT_ANCESTOR'):
        ir2.compile_workflow_v2(plan)


def test_resolve_and_coerce_params():
    compiled = ir2.compile_workflow_v2(_full_valid_plan())
    resolved = ir2.resolve_params(compiled, {'prompt': 'frog knight', 'seed': '99', 'publish': 'true'}, from_cli=True)
    assert resolved == {'prompt': 'frog knight', 'seed': 99, 'scale': 2.0, 'publish': True}

    with pytest.raises(ValueError, match='WORKFLOW_V2_PARAM_REQUIRED'):
        ir2.resolve_params(compiled, {}, from_cli=True)
    with pytest.raises(ValueError, match='WORKFLOW_V2_PARAM_UNKNOWN'):
        ir2.resolve_params(compiled, {'prompt': 'x', 'nope': '1'}, from_cli=True)
    with pytest.raises(ValueError, match='WORKFLOW_V2_PARAM_VALUE_INVALID'):
        ir2.resolve_params(compiled, {'prompt': 'x', 'seed': 'abc'}, from_cli=True)
    with pytest.raises(ValueError, match='WORKFLOW_V2_PARAM_VALUE_INVALID'):
        ir2.resolve_params(compiled, {'prompt': 'x', 'publish': 'maybe'}, from_cli=True)


def test_media_outputs_reserve_auto_image_names():
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'reserved-media-alias',
        'revision': 1,
        'nodes': [{
            'id': 'gen',
            'operator_ref': ir2.OP_MEDIA,
            'depends_on': [],
            'spec': {'backend': 'comfyui', 'mode': 'preset', 'model': 'juggernaut-xl', 'prompt': 'frog', 'expected_outputs': 2},
            'outputs': {
                'a_first': {'path': 'first.png', 'scope': 'run'},
                'image_0': {'path': 'second.png', 'scope': 'run'},
            },
        }],
    }
    with pytest.raises(ValueError, match='WORKFLOW_V2_MEDIA_OUTPUT_NAME_RESERVED'):
        ir2.compile_workflow_v2(plan)
