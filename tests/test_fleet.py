"""tare fleet and /fleet: the owner picks what the GPU node serves from tare.tools' catalog (shown first) and their
own models; tare auto runs the fleet's default."""
import asyncio
import json

import pytest

from relay import environment, fleet, native_catalog, turn_engine

ORIGIN = 'http://gpu-node.test:8080'
CATALOG = [{'id': 'qwen38-gsq', 'display_name': 'Qwen3.8 27B GSQ', 'qualified_for': ['general'], 'on_node': True},
           {'id': 'hauhaucs', 'display_name': 'HauhauCS', 'qualified_for': ['coding'], 'on_node': True},
           {'id': 'muse-vision', 'display_name': 'Muse', 'qualified_for': ['vision-hard'], 'on_node': False}]


def node_view(value):
    return {'catalog': CATALOG, 'fleet': value, 'served': value['models'] + list(value.get('custom') or {}),
            'default': value['default'], 'missing': []}


@pytest.fixture
def node(monkeypatch):
    """The node's fleet API, in memory: what it was sent, with which token."""
    state = {'fleet': {'default': 'qwen38-gsq', 'models': ['qwen38-gsq'], 'custom': {}}, 'tokens': [], 'status': None}
    monkeypatch.setenv('TARE_LOCAL_GATEWAY', ORIGIN)
    monkeypatch.setattr(fleet, 'view', lambda origin: node_view(state['fleet']))
    monkeypatch.setattr(fleet, 'status', lambda origin, timeout=3: state['status'])
    def save(origin, token, value):
        state['tokens'].append(token)
        state['fleet'] = value
        return node_view(value)
    monkeypatch.setattr(fleet, 'save', save)
    monkeypatch.setattr(fleet, 'remember', lambda origin, added=(): state.update(remembered=origin))
    monkeypatch.setattr('relay.gpu.node_token', lambda: 'node-token')
    return state


def test_tare_fleet_adds_own_models_sets_the_default_and_removes_on_the_node(node, capsys):
    assert fleet.main([]) == 0
    shown = capsys.readouterr().out
    assert '[*] qwen38-gsq' in shown and '[ ] hauhaucs' in shown and 'Muse · vision-hard · not on the node' in shown
    assert fleet.main(['add', 'hauhaucs']) == 0 and node['fleet']['models'] == ['qwen38-gsq', 'hauhaucs']
    assert fleet.main(['own', 'mine', '/models/mine.gguf', '--', '-c', '32768']) == 0
    assert node['fleet']['custom'] == {'mine': {'artifact': {'path': '/models/mine.gguf'},
                                                'runtime': {'args': ['-c', '32768']}}}
    assert fleet.main(['default', 'mine']) == 0 and node['fleet']['default'] == 'mine'
    assert '[*] mine /models/mine.gguf -c 32768' in capsys.readouterr().out
    assert fleet.main(['remove', 'mine']) == 0
    assert node['fleet'] == {'default': 'qwen38-gsq', 'models': ['qwen38-gsq', 'hauhaucs'], 'custom': {}}
    assert fleet.main(['own', 'bad', 'relative/path.gguf']) == 1 and 'absolute path' in capsys.readouterr().out
    assert node['tokens'] == ['node-token'] * 4 and node['remembered'] == ORIGIN


def test_a_model_the_user_adds_to_the_fleet_is_in_use_at_once(monkeypatch):
    """A model found on a later ask is off until the user turns it on; one the user just added to the fleet here is not
    a discovery."""
    from relay import environment
    saved = {'local_models': {'gateways': [{'origin': ORIGIN, 'kind': 'ninfer', 'models': ['qwen38-gsq', 'spare'],
                                            'enabled': ['qwen38-gsq'], 'observed': 'then'}]}}
    applied = []
    monkeypatch.setattr(environment, 'read', lambda: saved)
    monkeypatch.setattr(environment, 'ask_gateway', lambda origin: {'origin': origin, 'kind': 'ninfer', 'observed': 'now',
                                                                    'models': ['elsewhere', 'mine', 'qwen38-gsq', 'spare']})
    monkeypatch.setattr(environment, 'apply', applied.append)
    fleet.remember(ORIGIN, added={'mine': {}, 'spare': {}})
    # `spare` was already published and off: it stays off. `elsewhere` appeared on the node but was not added here.
    assert applied[0]['local_models']['gateways'][0]['enabled'] == ['mine', 'qwen38-gsq']


def test_tare_auto_runs_the_default_of_the_nodes_fleet(monkeypatch):
    monkeypatch.setenv('TARE_LOCAL_GATEWAY', ORIGIN)
    def saved(default=None):
        gateway = {'origin': ORIGIN, 'models': ['qwen38-gsq', 'hauhaucs', 'mine'], **({'default': default} if default else {})}
        return {'local_models': {'use': True, 'gateways': [gateway]}}
    assert native_catalog.local_default(saved()) == 'qwen38-gsq'  # the node has not said
    assert native_catalog.local_default(saved('hauhaucs')) == 'hauhaucs'  # tare's measured profile
    assert native_catalog.local_default(saved('mine')) == 'local-gpu-node-test-8080-mine'  # the generic one
    monkeypatch.setattr(environment, 'read', lambda: saved('hauhaucs'))
    assert native_catalog.select('local-default')['native_profile']['model'] == 'hauhaucs'
    # No role-table row names hauhaucs: the fleet's default leads tare auto's cheap class.
    assert turn_engine.implementer_tiers()[0][0] == 'local-default'
    monkeypatch.setattr(environment, 'read', lambda: saved())
    assert 'local-default' not in turn_engine.implementer_tiers()[0]  # qwen38-gsq has its row, local-qwen


def test_setup_remembers_the_default_the_gateway_says(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    answers = {'/v1/models': {'data': [{'id': 'qwen38-gsq'}, {'id': 'mine'}]},
               '/v1/fleet/status': {'role': 'qualified-model-gateway', 'default_model': 'mine'}}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(answers[self.path]).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        asked = environment.ask_gateway(url)
        assert asked['default'] == 'mine' and asked['kind'] == 'ninfer'
        answers['/v1/fleet/status'] = {'role': 'qualified-model-gateway', 'default_model': 'qwen38-gsq'}
        value = environment.refresh_gateway({'local_models': {'use': True, 'gateways': [asked]}})
        assert environment.gateway_default(value) == 'qwen38-gsq'
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize('size', [(80, 24), (130, 44)])
def test_fleet_in_the_tui_shows_the_catalog_first_and_saves_on_the_node(tmp_path, node, size):
    from textual.widgets import Button, Checkbox, Select, TextArea
    from relay.console_fleet import FleetPanel
    from relay.native_console import WorkConsole
    from test_native_console import FakeBackend

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/fleet', '')
            panel = app.screen
            assert isinstance(panel, FleetPanel)
            for _ in range(50):
                await pilot.pause(0.05)
                if not panel.query_one('#fleet-save', Button).disabled:
                    break
            assert panel.region.contains_region(panel.query_one('#fleet-save', Button).region)
            boxes = list(panel.query(Checkbox))
            assert [b.value for b in boxes] == [True, False, False]
            boxes[1].value = True
            panel.query_one('#fleet-own', TextArea).load_text('mine /models/mine.gguf -c 32768\n')
            panel.query_one('#fleet-default', Select).value = 'hauhaucs'
            await pilot.click('#fleet-save')
            for _ in range(50):
                await pilot.pause(0.05)
                if node['tokens']:
                    break
            assert node['fleet'] == {'default': 'hauhaucs', 'models': ['qwen38-gsq', 'hauhaucs'],
                                     'custom': {'mine': {'artifact': {'path': '/models/mine.gguf'},
                                                         'runtime': {'args': ['-c', '32768']}}}}
            assert not app.backend.launches
            await pilot.press('escape')
            assert app.screen is not panel
    asyncio.run(scenario())


def test_fleet_cli_and_tui_display_multigpu_status_and_refresh(tmp_path, node, capsys):
    from textual.widgets import Button, Checkbox, Static
    from relay.console_fleet import FleetPanel
    from relay.native_console import WorkConsole
    from test_native_console import FakeBackend

    node['fleet'] = {
        'default': 'qwen38-gsq',
        'models': ['qwen38-gsq'],
        'custom': {'daisyrose-27b': {'artifact': {'path': '/models/daisy.ninfer'}, 'runtime': {'args': ['--devices', '1,0']}}},
    }
    node['status'] = {
        'gpu_coordination': {
            'multi_gpu': True,
            'gpus': {
                'gpu0': {'held': True, 'owner': {'kind': 'image', 'request_id': 'job-1', 'reason': 'comfyui'}, 'eta_seconds': 42},
                'gpu1': {'held': False, 'owner': None, 'eta_seconds': None},
            },
        },
        'resident_slots': {
            'gpu0': None,
            'gpu1': {'model': 'qwen38-gsq', 'healthy': True},
        },
        'model_gpus': {
            'qwen38-gsq': ['gpu1'],
            'hauhaucs': ['gpu1'],
            'daisyrose-27b': ['gpu0', 'gpu1'],
        },
    }

    assert fleet.main([]) == 0
    cli_out = capsys.readouterr().out
    assert 'GPUs · gpu0: held by comfyui ~42s (idle) · gpu1: free (qwen38-gsq loaded)' in cli_out
    assert 'qwen38-gsq     [gpu1]' in cli_out
    assert 'daisyrose-27b /models/daisy.ninfer --devices 1,0  [gpu0+gpu1]' in cli_out

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(130, 44)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/fleet', '')
            panel = app.screen
            assert isinstance(panel, FleetPanel)
            for _ in range(50):
                await pilot.pause(0.05)
                if not panel.query_one('#fleet-save', Button).disabled:
                    break
            gpu_widget = panel.query_one('#fleet-gpus', Static)
            assert 'gpu0: held by comfyui ~42s (idle)' in str(gpu_widget.render())
            assert 'gpu1: free (qwen38-gsq loaded)' in str(gpu_widget.render())
            boxes = list(panel.query(Checkbox))
            assert 'gpu1' in str(boxes[0].label)

            # Unsaved edit survives Refresh while GPU occupancy updates live.
            boxes[1].value = True
            node['status']['gpu_coordination']['gpus']['gpu0'] = {'held': False, 'owner': None, 'eta_seconds': None}
            node['status']['resident_slots']['gpu0'] = {'model': 'swift27b', 'healthy': True}
            await pilot.click('#fleet-refresh')
            for _ in range(50):
                await pilot.pause(0.05)
                if 'Refreshed' in str(panel.query_one('#fleet-status', Static).render()):
                    break
            assert 'gpu0: free (swift27b loaded)' in str(panel.query_one('#fleet-gpus', Static).render())
            assert panel.query_one('#fleet-model-1', Checkbox).value is True
            await pilot.press('escape')
    asyncio.run(scenario())


def test_fleet_refresh_recovers_after_initial_gateway_failure(tmp_path, monkeypatch):
    from textual.widgets import Button
    from relay.console_fleet import FleetPanel
    from relay.native_console import WorkConsole
    from test_native_console import FakeBackend

    state = {'online': False}
    monkeypatch.setenv('TARE_LOCAL_GATEWAY', ORIGIN)
    def flaky_view(origin):
        if not state['online']:
            raise OSError('offline')
        return node_view({'default': 'qwen38-gsq', 'models': ['qwen38-gsq'], 'custom': {}})
    monkeypatch.setattr(fleet, 'view', flaky_view)
    monkeypatch.setattr(fleet, 'status', lambda origin, timeout=3: None)

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(130, 44)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/fleet', '')
            panel = app.screen
            for _ in range(50):
                await pilot.pause(0.05)
                if 'did not show its fleet' in str(panel.query_one('#fleet-status').render()):
                    break
            assert panel.query_one('#fleet-refresh', Button).disabled is False
            assert panel.query_one('#fleet-save', Button).disabled is True
            state['online'] = True
            await pilot.click('#fleet-refresh')
            for _ in range(50):
                await pilot.pause(0.05)
                if not panel.query_one('#fleet-save', Button).disabled:
                    break
            assert panel.query_one('#fleet-save', Button).disabled is False
            await pilot.press('escape')
    asyncio.run(scenario())


def test_fleet_refresh_clears_stale_gpu_banner_on_timeout_preserving_edits(tmp_path, node, monkeypatch):
    from textual.widgets import Button, Checkbox, Static
    from relay.console_fleet import FleetPanel
    from relay.native_console import WorkConsole
    from test_native_console import FakeBackend

    live = {
        'gpu_coordination': {
            'multi_gpu': True,
            'gpus': {
                'gpu0': {'held': False, 'owner': None, 'eta_seconds': None},
                'gpu1': {'held': False, 'owner': None, 'eta_seconds': None},
            },
        },
        'resident_slots': {'gpu0': None, 'gpu1': {'model': 'qwen38-gsq', 'healthy': True}},
        'model_gpus': {'qwen38-gsq': ['gpu1'], 'hauhaucs': ['gpu1']},
    }
    mode = {'kind': 'ok'}

    def dynamic_status(origin, timeout=3):
        if mode['kind'] == 'ok':
            return live
        if mode['kind'] == 'none':
            return None
        raise TimeoutError('gateway timed out')

    monkeypatch.setattr(fleet, 'status', dynamic_status)

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(130, 44)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/fleet', '')
            panel = app.screen
            assert isinstance(panel, FleetPanel)
            for _ in range(50):
                await pilot.pause(0.05)
                if not panel.query_one('#fleet-save', Button).disabled:
                    break
            assert 'gpu1: free (qwen38-gsq loaded)' in str(panel.query_one('#fleet-gpus', Static).render())

            # Make an unsaved edit, then simulate gateway timeout (status() -> None as in real fleet.status).
            panel.query_one('#fleet-model-1', Checkbox).value = True
            mode['kind'] = 'none'
            await pilot.click('#fleet-refresh')
            for _ in range(50):
                await pilot.pause(0.05)
                if 'did not report live GPU status' in str(panel.query_one('#fleet-status', Static).render()):
                    break
            banner = str(panel.query_one('#fleet-gpus', Static).render())
            assert 'gpu1: free' not in banner
            assert 'stale readout cleared' in banner
            assert panel.query_one('#fleet-model-1', Checkbox).value is True

            # Recover live status, then simulate direct TimeoutError exception from status().
            mode['kind'] = 'ok'
            panel.query_one('#fleet-refresh', Button).press()
            for _ in range(50):
                await pilot.pause(0.05)
                if 'Refreshed GPU status' in str(panel.query_one('#fleet-status', Static).render()):
                    break
            assert 'gpu1: free (qwen38-gsq loaded)' in str(panel.query_one('#fleet-gpus', Static).render())

            mode['kind'] = 'raise'
            panel.query_one('#fleet-refresh', Button).press()
            for _ in range(50):
                await pilot.pause(0.05)
                if 'TimeoutError' in str(panel.query_one('#fleet-status', Static).render()):
                    break
            banner = str(panel.query_one('#fleet-gpus', Static).render())
            assert 'gpu1: free' not in banner
            assert 'stale readout cleared' in banner
            assert panel.query_one('#fleet-model-1', Checkbox).value is True
            await pilot.press('escape')
    asyncio.run(scenario())
