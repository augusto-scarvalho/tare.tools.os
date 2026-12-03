"""Tests for Workflow IR v2 conversation discovery/proposal and `/workflows` TUI panel (PR 3, AC-11/AC-12)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time

from PIL import Image
import pytest
from textual.app import App
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TabbedContent, TextArea

from compute_plane.native_models import encode, object_json
from relay import console_entry, conversation_permissions, conversation_tasks, workflow_engine as eng
from relay.console_images import ImagePreview
from relay.console_workflows import WorkflowsPanel, _confined_preview_path, _gate_image_paths, format_run_detail, parse_params_input
from relay.execution_permission_panel import ExecutionPermissionPanel
from relay.native_console import WorkConsole
from tare_tools_agent_runtime import BindingRef, CancellationToken, EffectRequest, EffectResult, ExecutionControl, ToolCall
from test_native_console import FakeBackend


class _StubTools:
    """Minimal read-only capability base for ConversationTools unit tests."""

    names = ('read', 'list', 'search', 'context')
    tool_specs_json = encode({
        n: {'description': n, 'parameters': {'type': 'object', 'properties': {}}}
        for n in names
    })

    def __init__(self, session_id: str, binding: BindingRef):
        self.session_id = session_id
        self.binding = binding

    def execute(self, request, control):
        return EffectResult(request.effect_id, 'succeeded', encode({'ok': True}))

    def recover_effect(self, journal):
        return None


def _make_png(path: Path, color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (16, 16), color).save(path)
    return path


def _setup_art_workflow_workspace(ws: Path) -> Path:
    """Create a real self-contained workspace with a 3-node gated workflow producing PNG variants."""
    ws.mkdir(parents=True, exist_ok=True)
    (ws / '.tare' / 'workflows').mkdir(parents=True, exist_ok=True)
    (ws / 'scripts').mkdir(parents=True, exist_ok=True)
    (ws / 'scripts' / 'make_variants.py').write_text(
        'import pathlib, sys\n'
        'from PIL import Image\n'
        'out_dir, label = pathlib.Path(sys.argv[1]), sys.argv[2]\n'
        'Image.new("RGB", (16, 16), (40, 180, 90)).save(out_dir / "var_a.png")\n'
        'Image.new("RGB", (16, 16), (70, 110, 220)).save(out_dir / "var_b.png")\n'
        '(out_dir / "meta.txt").write_text(label, encoding="utf-8")\n',
        encoding='utf-8',
    )
    (ws / 'scripts' / 'publish.py').write_text(
        'import pathlib, shutil, sys\n'
        'src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n'
        'dst.parent.mkdir(parents=True, exist_ok=True)\n'
        'shutil.copy2(src, dst)\n',
        encoding='utf-8',
    )
    plan = {
        'schema': 'tare.tools/workflow-ir/2',
        'id': 'art-gate-demo',
        'revision': 1,
        'title': 'Generate two variants, pick in human.gate, publish to dist/',
        'params': {
            'label': {'type': 'string', 'required': True},
            'count': {'type': 'int', 'default': 2},
        },
        'nodes': [
            {
                'id': 'make_variants',
                'operator_ref': 'command.run/v1',
                'depends_on': [],
                'spec': {
                    'runtime': 'python',
                    'argv': ['scripts/make_variants.py', '{node_dir}', '{param:label}'],
                    'mutating': False,
                },
                'outputs': {
                    'var_a': {'path': 'var_a.png', 'scope': 'run'},
                    'var_b': {'path': 'var_b.png', 'scope': 'run'},
                },
            },
            {
                'id': 'pick_variant',
                'operator_ref': 'human.gate/v1',
                'depends_on': ['make_variants'],
                'spec': {
                    'prompt': 'Pick winning variant for {param:label}',
                    'review_artifacts': [
                        '{artifact:make_variants.var_a}',
                        '{artifact:make_variants.var_b}',
                    ],
                    'choices': {
                        'variant_a': '{artifact:make_variants.var_a}',
                        'variant_b': '{artifact:make_variants.var_b}',
                    },
                },
            },
            {
                'id': 'publish',
                'operator_ref': 'command.run/v1',
                'depends_on': ['pick_variant'],
                'spec': {
                    'runtime': 'python',
                    'argv': ['scripts/publish.py', '{artifact:pick_variant.selected}', '{workspace}/dist/final.png'],
                    'mutating': True,
                },
                'outputs': {
                    'final': {'path': 'dist/final.png', 'scope': 'workspace'},
                },
            },
        ],
    }
    wf_file = ws / '.tare' / 'workflows' / 'art_gate_demo.json'
    wf_file.write_text(json.dumps(plan, indent=2), encoding='utf-8')
    return wf_file


def _make_conversation_tools(tmp_path: Path, ws: Path, *, permission_directory: Path | None = None):
    custody = tmp_path / 'session'
    custody.mkdir(parents=True, exist_ok=True)
    state = {
        'session_id': 'sess-wf-1',
        'conversation_flow': True,
        'config': {
            'repositories': {'workspace': str(ws.resolve())},
            'verifiers': {},
            'writable': {},
        },
    }
    binding = BindingRef('session:sess-wf-1', 'sess-wf-1', 'operator', 1, 'sess-wf-1')
    tools = conversation_tasks.ConversationTools(
        _StubTools('sess-wf-1', binding), custody, state, 'inv-1', permission_directory=permission_directory,
    )
    control = ExecutionControl(binding, CancellationToken(), float('inf'))
    return custody, state, tools, control


def _call_tool(tools, control, name: str, args: dict, effect_id: str = 'eff-1'):
    req = EffectRequest(
        effect_id=effect_id,
        session_id='sess-wf-1',
        tool_call=ToolCall(call_id='call-' + effect_id, name=name, arguments_json=encode(args)),
    )
    res = tools.execute(req, control)
    return res.status, object_json(res.output_json)


def _answer_in_background(custody: Path, ws: Path, perm_dir: Path, control_root: Path, choice: str, *,
                          changes: str = '', on_request=None):
    """Wait for execution-permission/request.json and answer it like the TUI frontend."""
    seen = {}

    def worker():
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            req = conversation_permissions.pending(custody)
            if req:
                seen['request'] = req
                if on_request is not None:
                    on_request(req)
                conversation_permissions.answer(
                    custody, req['id'], choice,
                    project=ws, directory=perm_dir, control_root=control_root, changes=changes,
                )
                return
            time.sleep(0.01)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t, seen


# ---------------------------------------------------------------------------
# 1. workflow_engine.list_runs
# ---------------------------------------------------------------------------

def test_list_runs_filters_workspace_sorts_and_skips_corrupt(tmp_path):
    ws_a = tmp_path / 'ws_a'
    ws_b = tmp_path / 'ws_b'
    runs_root = tmp_path / 'runs'
    runs_root.mkdir()
    _setup_art_workflow_workspace(ws_a)
    _setup_art_workflow_workspace(ws_b)

    compiled_a = eng.load_workflow_file(ws_a / '.tare' / 'workflows' / 'art_gate_demo.json')
    compiled_b = eng.load_workflow_file(ws_b / '.tare' / 'workflows' / 'art_gate_demo.json')

    r1 = eng.create_run(compiled_a, workspace_root=ws_a, run_dir=runs_root / 'run-a1', params={'label': 'first'})
    eng.execute_run(Path(r1['run_dir']))
    time.sleep(0.02)
    r2 = eng.create_run(compiled_a, workspace_root=ws_a, run_dir=runs_root / 'run-a2', params={'label': 'second'})
    eng.create_run(compiled_b, workspace_root=ws_b, run_dir=runs_root / 'run-b1', params={'label': 'other'})

    # Corrupt run directory must be skipped silently without raising.
    bad = runs_root / 'corrupt-run'
    bad.mkdir()
    (bad / eng.STATE_FILE).write_text('{not valid json', encoding='utf-8')

    listed_a = eng.list_runs(ws_a, runs_root=runs_root)
    assert [r['run_id'] for r in listed_a] == [r2['run_id'], r1['run_id']]
    assert listed_a[1]['status'] == 'WAITING'
    assert len(listed_a[1]['waiting_gates']) == 1
    assert listed_a[1]['waiting_gates'][0]['node_id'] == 'pick_variant'
    assert listed_a[1]['waiting_gates'][0]['choices'] == ['variant_a', 'variant_b']

    listed_all = eng.list_runs(None, runs_root=runs_root)
    assert len(listed_all) == 3


# ---------------------------------------------------------------------------
# 2. Conversation coordinator discovery & revisable consent-gated proposals
# ---------------------------------------------------------------------------

def test_product_help_and_list_workflows_discovery(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    _setup_art_workflow_workspace(ws)
    monkeypatch.setattr(eng, 'workflow_runs_root', lambda: (tmp_path / 'runs').resolve())

    custody, state, tools, control = _make_conversation_tools(tmp_path, ws)
    wf_help = conversation_tasks.product_help(state, 'workflow')
    assert len(wf_help['available_workflows']) == 1
    assert wf_help['available_workflows'][0]['id'] == 'art-gate-demo'

    status, out = _call_tool(tools, control, 'list_workflows', {})
    assert status == 'succeeded'
    assert out['repository'] == 'workspace'
    assert len(out['workflows']) == 1
    wf = out['workflows'][0]
    assert wf['id'] == 'art-gate-demo'
    assert wf['has_mutating_nodes'] is True
    assert wf['has_human_gates'] is True
    assert 'label' in wf['params']
    assert out['recent_runs'] == []


def test_propose_workflow_headless_refuses_fail_closed(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    _setup_art_workflow_workspace(ws)
    runs_root = tmp_path / 'runs'
    monkeypatch.setattr(eng, 'workflow_runs_root', lambda: runs_root.resolve())

    _, _, tools, control = _make_conversation_tools(tmp_path, ws, permission_directory=None)
    status, out = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'art-gate-demo',
        'reason': 'Generate variants for the hero sprite',
        'params': {'label': 'hero'},
    })
    assert status == 'succeeded'
    assert out['status'] == 'CONSENT_REQUIRED'
    assert out['started'] is False
    assert 'tare workflow run --name art-gate-demo' in out['cli_command']
    assert not runs_root.exists()


def test_propose_workflow_interactive_change_deny_and_approve(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    _setup_art_workflow_workspace(ws)
    runs_root = tmp_path / 'runs'
    perm_dir = tmp_path / 'perms'
    control_root = tmp_path / 'control'
    perm_dir.mkdir(); control_root.mkdir()
    monkeypatch.setattr(eng, 'workflow_runs_root', lambda: runs_root.resolve())

    custody, _, tools, control = _make_conversation_tools(tmp_path, ws, permission_directory=perm_dir)

    # 1. User clicks "Revise proposal" with feedback -> nothing started, can propose again in same turn.
    t, seen = _answer_in_background(custody, ws, perm_dir, control_root, 'change', changes='use label=boss instead')
    status, out = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'art-gate-demo',
        'reason': 'Generate hero variants',
        'params': {'label': 'hero'},
    }, effect_id='eff-revise')
    t.join(timeout=5)
    assert status == 'succeeded'
    assert out['status'] == 'CHANGE_REQUESTED'
    assert out['started'] is False
    assert out['changes'] == 'use label=boss instead'
    assert seen['request']['kind'] == 'workflow_run'
    assert not runs_root.exists()

    # 2. Coordinator revises params and user approves ("Run workflow") -> runs and pauses at WAITING gate.
    t, seen = _answer_in_background(custody, ws, perm_dir, control_root, 'once')
    status, out = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'art-gate-demo',
        'reason': 'Generate boss variants as requested',
        'params': {'label': 'boss'},
        'approve_write': False,
    }, effect_id='eff-approve')
    t.join(timeout=5)
    assert status == 'succeeded'
    assert out['started'] is True
    assert out['status'] == 'WAITING'
    assert len(out['pending_gates']) == 1
    assert out['pending_gates'][0]['node_id'] == 'pick_variant'
    assert 'make_variants.var_a' in out['artifacts']
    assert not (ws / 'dist').exists()

    # 3. User denies -> DENIED + same-turn guard blocks re-proposing until a fresh user message.
    t, _ = _answer_in_background(custody, ws, perm_dir, control_root, 'deny')
    status, out = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'art-gate-demo',
        'reason': 'Try again',
        'params': {'label': 'again'},
    }, effect_id='eff-deny')
    t.join(timeout=5)
    assert status == 'succeeded'
    assert out['status'] == 'DENIED'
    assert out['started'] is False

    status2, out2 = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'art-gate-demo',
        'reason': 'Retry after deny',
        'params': {'label': 'again2'},
    }, effect_id='eff-deny-2')
    assert status2 == 'refused'
    assert 'declined running a workflow in this turn' in out2['reason']


def test_propose_workflow_toctou_drift_blocks_execution(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    wf_file = _setup_art_workflow_workspace(ws)
    runs_root = tmp_path / 'runs'
    perm_dir = tmp_path / 'perms'
    control_root = tmp_path / 'control'
    perm_dir.mkdir(); control_root.mkdir()
    monkeypatch.setattr(eng, 'workflow_runs_root', lambda: runs_root.resolve())

    custody, _, tools, control = _make_conversation_tools(tmp_path, ws, permission_directory=perm_dir)

    def tamper_workflow(_req):
        doc = json.loads(wf_file.read_text(encoding='utf-8'))
        doc['title'] = 'Tampered while modal waited!'
        wf_file.write_text(json.dumps(doc, indent=2), encoding='utf-8')

    t, _ = _answer_in_background(custody, ws, perm_dir, control_root, 'once', on_request=tamper_workflow)
    status, out = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'art-gate-demo',
        'reason': 'Run demo',
        'params': {'label': 'hero'},
    }, effect_id='eff-toctou')
    t.join(timeout=5)
    assert status == 'succeeded'
    assert out['status'] == 'DRIFTED'
    assert out['started'] is False
    assert not runs_root.exists()


def test_permission_panel_workflow_run_modal_safe_default_and_revise(tmp_path):
    request = {
        'schema': conversation_permissions.SCHEMA,
        'kind': 'workflow_run',
        'id': 'a' * 64,
        'session': 'sess-1',
        'effect': 'eff-1',
        'task': '',
        'plan': 'b' * 64,
        'project': str(tmp_path),
        'paths': ['.tare/workflows/art_gate_demo.json'],
        'checks': {},
        'tests': [],
        'objective': 'Run workflow art-gate-demo: Generate sprites',
        'status': 'WAITING',
        'workflow_proposal': {
            'workflow_id': 'art-gate-demo',
            'title': 'Art Gate Demo',
            'path': '.tare/workflows/art_gate_demo.json',
            'workflow_sha256': 'b' * 64,
            'reason': 'Generate variants',
            'params': {'label': 'hero'},
            'approve_write': True,
            'max_parallel': 2,
            'has_mutating_nodes': True,
            'mutating_nodes': ['publish'],
            'has_human_gates': True,
            'nodes': [
                {'id': 'make_variants', 'operator_ref': 'command.run/v1', 'resource_class': 'cpu', 'mutating': False, 'depends_on': []},
                {'id': 'publish', 'operator_ref': 'command.run/v1', 'resource_class': 'workspace_write', 'mutating': True, 'depends_on': ['make_variants']},
            ],
        },
    }

    async def scenario():
        results = []

        class Host(App):
            pass

        app = Host()
        async with app.run_test(size=(120, 40)) as pilot:
            panel = ExecutionPermissionPanel(request)
            app.push_screen(panel, lambda choice: results.append((choice, panel.changes)))
            await pilot.pause(); await pilot.pause()
            # Safe default focus must be on Do not run (#permission-deny).
            assert app.focused is panel.query_one('#permission-deny', Button)
            panel.query_one('#permission-changes', Input).value = 'switch label to frog'
            await pilot.click('#permission-change')
            await pilot.pause()
            assert results == [('change', 'switch label to frog')]

            panel2 = ExecutionPermissionPanel(request)
            app.push_screen(panel2, lambda choice: results.append((choice, panel2.changes)))
            await pilot.pause(); await pilot.pause()
            await pilot.click('#permission-once')
            await pilot.pause()
            assert results[-1] == ('once', '')

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. /workflows slash command and WorkflowsPanel E2E (visual gate + write gate)
# ---------------------------------------------------------------------------

def test_parse_params_input_variants():
    assert parse_params_input('') == ({}, False)
    assert parse_params_input('{"prompt": "green frog", "seed": 42}') == ({'prompt': 'green frog', 'seed': 42}, False)
    assert parse_params_input('prompt="green frog, knight" seed=42') == ({'prompt': 'green frog, knight', 'seed': '42'}, True)
    with pytest.raises(ValueError):
        parse_params_input('[1, 2, 3]')
    with pytest.raises(ValueError):
        parse_params_input('missing_equals')


def test_workflows_slash_command_opens_panel(tmp_path):
    assert ('/workflows', '', 'Inspect project workflows, run progress, and human gates') in console_entry.COMMANDS
    assert '/workflows' in console_entry.CONVERSATION_COMMANDS
    assert '/workflows' in console_entry.HELP

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause(); await pilot.pause()
            prompt = app.query_one('#prompt', TextArea)
            prompt.load_text('/workflows')
            assert app.dispatch_conversation_command('/workflows', '') is True
            await pilot.pause(); await pilot.pause()
            assert isinstance(app.screen, WorkflowsPanel)
            await pilot.press('escape')
            await pilot.pause()
            assert not isinstance(app.screen, WorkflowsPanel)

    asyncio.run(scenario())


def test_workflows_panel_run_visual_gate_decline_reconsider_select_and_write_resume(tmp_path):
    ws = tmp_path / 'project'
    runs_root = tmp_path / 'runs'
    _setup_art_workflow_workspace(ws)

    async def scenario():
        class Host(App):
            pass

        app = Host()
        async with app.run_test(size=(120, 44)) as pilot:
            panel = WorkflowsPanel(ws, runs_root=runs_root)
            app.push_screen(panel)
            await pilot.pause(); await pilot.pause()

            # No runs initially -> starts on Project Workflows tab with art-gate-demo selected.
            tabs = panel.query_one('#wf-tabs', TabbedContent)
            assert tabs.active == 'wf-tab-defs'
            assert len(panel.definitions) == 1
            assert panel.query_one('#wf-run-allow-write', Checkbox).value is False

            # Enter required param and click Run workflow.
            panel.query_one('#wf-run-params', Input).value = 'label=hero'
            await pilot.click('#wf-def-run')
            await panel.workers.wait_for_complete()
            await pilot.pause(); await pilot.pause()

            # Switches to Runs & Gates tab, pauses in WAITING, renders ImagePreview thumbnails!
            assert tabs.active == 'wf-tab-runs'
            assert panel.selected_run_state is not None
            assert panel.selected_run_state['status'] == 'WAITING'
            assert panel.query_one('#wf-gate-box').display is True
            previews = list(panel.query('#wf-gate-previews ImagePreview'))
            assert len(previews) == 2
            assert all(isinstance(p, ImagePreview) for p in previews)
            assert all((p.thumb_width, p.thumb_height) == (32, 26) for p in previews)
            assert {p.caption_label for p in previews} == {'variant_a', 'variant_b'}
            assert panel.query_one('#wf-gate-approve', Button).disabled is False
            assert panel.query_one('#wf-gate-decline', Button).disabled is False
            assert panel.query_one('#wf-gate-reconsider', Button).disabled is True
            assert 'pick_variant' in format_run_detail(panel.selected_run_state)

            # 1. Decline gate -> HUMAN_DECLINED, Reconsider becomes enabled and receives keyboard focus.
            await pilot.click('#wf-gate-decline')
            await pilot.pause(); await pilot.pause()
            assert panel.selected_run_state['nodes']['pick_variant']['gate']['status'] == 'HUMAN_DECLINED'
            assert panel.query_one('#wf-gate-reconsider', Button).disabled is False
            assert panel.query_one('#wf-gate-approve', Button).disabled is True
            assert app.focused is panel.query_one('#wf-gate-reconsider', Button)

            # 2. Reconsider -> WAITING_FOR_HUMAN again with fresh CAS token and focus on variant selector.
            await pilot.click('#wf-gate-reconsider')
            await pilot.pause(); await pilot.pause()
            assert panel.selected_run_state['nodes']['pick_variant']['gate']['status'] == 'WAITING_FOR_HUMAN'
            assert panel.query_one('#wf-gate-approve', Button).disabled is False
            assert app.focused is panel.query_one('#wf-gate-choice', Select)

            # 3. Select variant_b and Approve gate -> focus moves safely to read-only Resume.
            panel.query_one('#wf-gate-choice', Select).value = 'variant_b'
            panel.query_one('#wf-gate-note', Input).value = 'Blue variant looks cleaner'
            await pilot.click('#wf-gate-approve')
            await pilot.pause(); await pilot.pause()
            gate = panel.selected_run_state['nodes']['pick_variant']['gate']
            assert gate['status'] == 'HUMAN_APPROVED'
            assert gate['selected_choice'] == 'variant_b'
            assert gate['note'] == 'Blue variant looks cleaner'
            assert app.focused is panel.query_one('#wf-run-resume', Button)

            # 4. Plain Resume must block fail-closed on mutating publish node without write approval.
            await pilot.click('#wf-run-resume')
            await panel.workers.wait_for_complete()
            await pilot.pause(); await pilot.pause()
            assert panel.selected_run_state['status'] == 'BLOCKED'
            assert not (ws / 'dist' / 'final.png').exists()
            assert panel.query_one('#wf-run-resume-write', Button).disabled is False

            # 5. Explicit Resume + write completes and writes dist/final.png matching variant_b!
            await pilot.click('#wf-run-resume-write')
            await panel.workers.wait_for_complete()
            await pilot.pause(); await pilot.pause()
            assert panel.selected_run_state['status'] == 'COMPLETED'
            final_png = ws / 'dist' / 'final.png'
            assert final_png.is_file()
            assert Image.open(final_png).getpixel((0, 0)) == (70, 110, 220)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Codex review regression tests (sandbox disclosure, TOCTOU, previews)
# ---------------------------------------------------------------------------

def test_unsandboxed_command_disclosed_in_proposal_and_modal(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    ws.mkdir(parents=True)
    (ws / '.tare' / 'workflows').mkdir(parents=True)
    (ws / 'scripts').mkdir()
    (ws / 'scripts' / 'prep.py').write_text('print("ok")\n', encoding='utf-8')
    plan = {
        'schema': 'tare.tools/workflow-ir/2',
        'id': 'local-prep',
        'revision': 1,
        'nodes': [{
            'id': 'prep',
            'operator_ref': 'command.run/v1',
            'depends_on': [],
            'spec': {'runtime': 'python', 'argv': ['scripts/prep.py'], 'mutating': False, 'sandbox': False},
        }],
    }
    (ws / '.tare' / 'workflows' / 'local_prep.json').write_text(json.dumps(plan), encoding='utf-8')
    monkeypatch.setattr(eng, 'workflow_runs_root', lambda: (tmp_path / 'runs').resolve())

    _, _, tools, control = _make_conversation_tools(tmp_path, ws, permission_directory=None)
    status, out = _call_tool(tools, control, 'propose_workflow', {
        'workflow_id': 'local-prep',
        'reason': 'Prepare artifacts',
    })
    assert status == 'succeeded'
    proposal = out['workflow_proposal']
    assert proposal['nodes'][0]['sandbox'] is False
    assert proposal['unsandboxed_command_nodes'] == ['prep']

    req = {
        'schema': conversation_permissions.SCHEMA,
        'kind': 'workflow_run',
        'id': 'c' * 64,
        'session': 's',
        'effect': 'e',
        'task': '',
        'plan': proposal['workflow_sha256'],
        'project': str(ws),
        'paths': [proposal['path']],
        'checks': {},
        'tests': [],
        'objective': 'Run workflow local-prep: Prepare artifacts',
        'status': 'WAITING',
        'workflow_proposal': proposal,
    }

    async def scenario():
        class Host(App):
            pass

        app = Host()
        async with app.run_test(size=(120, 40)) as pilot:
            panel = ExecutionPermissionPanel(req)
            app.push_screen(panel)
            await pilot.pause(); await pilot.pause()
            rendered = '\n'.join(str(w.render()) for w in panel.query('.permission-detail Static'))
            assert '[UNSANDBOXED]' in rendered
            assert 'sandbox=false' in rendered
            assert 'Read-only / isolated' not in rendered

    asyncio.run(scenario())


def test_workflows_panel_blocks_run_when_definition_changed_on_disk(tmp_path):
    ws = tmp_path / 'project'
    runs_root = tmp_path / 'runs'
    wf_file = _setup_art_workflow_workspace(ws)

    async def scenario():
        class Host(App):
            pass

        app = Host()
        async with app.run_test(size=(120, 40)) as pilot:
            panel = WorkflowsPanel(ws, runs_root=runs_root)
            app.push_screen(panel)
            await pilot.pause(); await pilot.pause()
            # Mutate the workflow file on disk AFTER the user viewed it.
            doc = json.loads(wf_file.read_text(encoding='utf-8'))
            doc['title'] = 'Sneakily edited after display'
            wf_file.write_text(json.dumps(doc, indent=2), encoding='utf-8')
            panel.query_one('#wf-run-params', Input).value = 'label=hero'
            await pilot.click('#wf-def-run')
            await panel.workers.wait_for_complete()
            await pilot.pause(); await pilot.pause()
            assert not runs_root.exists()
            status_text = str(panel.query_one('#wf-defs-status', Static).render())
            assert 'changed on disk' in status_text

    asyncio.run(scenario())


def test_workflows_panel_preview_key_refreshes_on_new_gate_digest_and_rejects_escape(tmp_path):
    ws = tmp_path / 'project'
    run_dir = tmp_path / 'run'
    outside = tmp_path / 'outside'
    ws.mkdir(); run_dir.mkdir(); outside.mkdir()
    inside_img = _make_png(run_dir / 'nodes' / 'n1' / 'img.png', (10, 200, 30))
    outside_img = _make_png(outside / 'secret.png', (255, 0, 0))

    assert _confined_preview_path(str(inside_img), run_dir=run_dir, workspace_root=ws) == inside_img.resolve()
    assert _confined_preview_path(str(outside_img), run_dir=run_dir, workspace_root=ws) is None

    # Symlink pointing outside must be rejected when symlinks are supported on this host.
    link_path = run_dir / 'nodes' / 'n1' / 'link.png'
    try:
        link_path.symlink_to(outside_img)
    except OSError:
        pass
    else:
        assert _confined_preview_path(str(link_path), run_dir=run_dir, workspace_root=ws) is None

    # Preview cache key must change when gate token or artifact digest changes at the exact same path.
    gate1 = {
        'status': 'WAITING_FOR_HUMAN',
        'request_sha256': '1' * 64,
        'prompt': 'Review',
        'review_artifacts': [{'ref': '{artifact:n1.img}', 'path': str(inside_img), 'sha256': 'a' * 64}],
        'choices': {},
    }
    imgs1 = _gate_image_paths(gate1, run_dir=run_dir, workspace_root=ws)
    assert len(imgs1) == 1 and imgs1[0][2] == 'a' * 64
    key1 = (gate1['request_sha256'], *((str(p), d) for _, p, d in imgs1))

    gate2 = {
        **gate1,
        'request_sha256': '2' * 64,
        'review_artifacts': [{'ref': '{artifact:n1.img}', 'path': str(inside_img), 'sha256': 'b' * 64}],
    }
    imgs2 = _gate_image_paths(gate2, run_dir=run_dir, workspace_root=ws)
    key2 = (gate2['request_sha256'], *((str(p), d) for _, p, d in imgs2))
    assert key1 != key2
