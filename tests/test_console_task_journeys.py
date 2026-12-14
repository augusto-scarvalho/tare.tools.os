"""Offline operator journeys through the live Tasks panel."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import Button, TextArea

from relay import conversation_tasks, relay_mesh
from relay.console_workbench import OutcomePanel, WorkbenchPanel
from relay.native_console import WorkConsole
from test_console_workspace import AssistantBackend
from test_native_console import FakeBackend
from test_review_checks_panel import until


@pytest.fixture
def console(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'storage'))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', tmp_path / 'control')
    project = tmp_path / 'project'
    project.mkdir()
    return WorkConsole(project, backend=FakeBackend(), initial_mode='assistant', discover_clis=False,
                       storage_preferred=tmp_path / 'storage')


@pytest.fixture
def session(tmp_path):
    folder = tmp_path / 'conversation'
    folder.mkdir()
    (folder / 'native-agent.json').write_text(json.dumps({
        'config': {'repositories': {'repo': str(tmp_path / 'project')}}, 'deployment': 'local-qwen'}))
    return folder


def save_delivery(session, **delivery):
    value = conversation_tasks.load(session)
    value.update(current='one', tasks=[{'id': 'one', 'delivery': delivery}])
    conversation_tasks.save(session, value)


async def open_tasks(app, pilot):
    app.query_one('#prompt', TextArea).load_text('/tasks')
    app.execute(False)
    await pilot.pause()
    assert isinstance(app.screen, WorkbenchPanel)
    return app.screen


def test_open_tasks_follows_delivery(console, session):
    async def scenario():
        async with console.run_test(size=(90, 26)) as pilot:
            await console.workers.wait_for_complete()
            console.assistant_session = str(session)
            console.controls(True)
            panel = await open_tasks(console, pilot)
            assert panel.query_one('#workbench-cancel', Button).display
            save_delivery(session, candidate={'patch': 'retained'}, audit={'verdict': 'REVISE'})
            console.demand_revision += 1  # execution_observed checkpoint
            console.controls(False)
            await until(pilot, lambda: not panel.query_one('#workbench-cancel', Button).display)
            assert 'requires changes' in panel.query_one('#workbench-preview', TextArea).text
            assert not panel.query_one('#workbench-draft', Button).display
            # The visibility change can precede the layout that gives the new button its click target.
            outcome = panel.query_one('#workbench-outcome', Button)
            await until(pilot, lambda: outcome.display and outcome.region.width > 0 and outcome.region.height > 0)
            assert await pilot.click(outcome)
            await until(pilot, lambda: isinstance(console.screen, OutcomePanel))
            assert not console.backend.launches
    asyncio.run(scenario())


def test_local_commands_survive_unavailable_model(console, session, monkeypatch):
    async def scenario():
        async with console.run_test(size=(80, 24)) as pilot:
            await console.workers.wait_for_complete()
            monkeypatch.setattr('relay.turn_engine.leaves_gpu_to_others', lambda: True)
            monkeypatch.setattr(console, 'local_model', lambda value: True)
            await open_tasks(console, pilot)
            await pilot.press('escape')
            prompt = console.query_one('#prompt', TextArea)
            prompt.load_text('/outcome')
            console.execute(False)
            await pilot.pause()
            assert isinstance(console.screen, OutcomePanel)
            await pilot.press('escape')
            prompt.load_text('Keep this draft')
            console.execute(False)
            await pilot.pause()
            assert prompt.text == 'Keep this draft'
            assert 'local GPU' in str(console.query_one('#status').render())
            console.assistant_session = str(session)
            for command in ('/resume', '/repair_plan', '/retry_delivery', '/recheck'):
                prompt.load_text(command)
                console.execute(False)
                assert prompt.text == command
                assert 'conversation runs on a local model' in str(console.query_one('#status').render())
            assert not console.backend.launches
    asyncio.run(scenario())


@pytest.mark.parametrize('submission', ['enter', 'resume'])
def test_busy_recovery_keeps_draft_out_of_message_queue(console, submission):
    queued = []
    console.backend.send_message = lambda selection, text, message_id: queued.append(text)

    async def scenario():
        async with console.run_test(size=(100, 32)) as pilot:
            await console.workers.wait_for_complete()
            prompt = console.query_one('#prompt', TextArea)
            prompt.load_text('Check this project')
            console.execute(False)
            await until(pilot, lambda: console.process is not None)
            try:
                for command, flag in [('/recheck', 'recheck_candidate'), ('/retry_delivery', 'retry_delivery'),
                                      ('/repair_plan', 'repair_plan')]:
                    prompt.load_text(command)
                    prompt.focus()
                    if submission == 'enter':
                        await pilot.press('enter')
                    else:
                        console.execute(True, assistant=True, resume_only=True, **{flag: True})
                    await pilot.pause()
                    assert not queued and not console.sending_message
                    assert prompt.text == command
                    assert 'Wait for the current operation' in console.status_text
                    assert console.busy and len(console.backend.launches) == 1
                prompt.load_text('Also check the README')
                await pilot.press('enter')
                await until(pilot, lambda: queued and not console.sending_message)
                assert queued == ['Also check the README']
            finally:
                console.action_cancel()
                await until(pilot, lambda: not console.busy)
    asyncio.run(scenario())


def test_recovery_waits_for_inflight_message(console, session):
    async def scenario():
        async with console.run_test(size=(80, 24)) as pilot:
            await console.workers.wait_for_complete()
            console.assistant_session = str(session)
            prompt = console.query_one('#prompt', TextArea)
            prompt.load_text('/recheck')
            console.sending_message = True
            console.execute(True, assistant=True, resume_only=True, recheck_candidate=True)
            await pilot.pause()
            assert prompt.text == '/recheck' and not console.backend.launches
            assert 'Wait for the current operation' in console.status_text
    asyncio.run(scenario())


def test_cancel_from_tasks_observes_actual_runner_completion(console):
    async def scenario():
        async with console.run_test(size=(100, 32)) as pilot:
            await console.workers.wait_for_complete()
            prompt = console.query_one('#prompt', TextArea)
            prompt.load_text('Check this project')
            console.execute(False)
            await until(pilot, lambda: console.process is not None)
            session = Path(console.assistant_session)
            session.mkdir(parents=True, exist_ok=True)
            (session / 'native-agent.json').write_text(json.dumps({
                'config': {'repositories': {'repo': str(console.workspace_root)}}}))
            panel = await open_tasks(console, pilot)
            await pilot.click('#workbench-cancel')
            await until(pilot, lambda: not console.busy)
            await until(pilot, lambda: panel.query_one('#workbench-outcome', Button).display)
            assert 'CANCELLED' in panel.query_one('#workbench-preview', TextArea).text
            assert 'correction' in panel.query_one('#workbench-preview', TextArea).text
            assert not panel.query_one('#workbench-cancel', Button).display
            assert console.backend.cancelled == len(console.backend.launches) == 1
            await pilot.press('escape')
            assert not prompt.text
    asyncio.run(scenario())


def test_blocked_first_turn_releases_reservation_without_losing_result(console, monkeypatch):
    async def refused():
        await console.backend.process.done.wait()
        console.backend.process.returncode = 2
        return json.dumps({'status': 'BLOCKED', 'reason': 'UNSCHEDULABLE',
                           'execution': 'agent_not_started', 'model_calls': 0}).encode(), b''

    monkeypatch.setattr(console.backend.process, 'communicate', refused)

    async def scenario():
        async with console.run_test(size=(90, 26)) as pilot:
            await console.workers.wait_for_complete()
            prompt = console.query_one('#prompt', TextArea)
            prompt.load_text('Inspect this folder')
            console.execute(False)
            await until(pilot, lambda: console.process is not None)
            assert console.assistant_session
            panel = await open_tasks(console, pilot)
            console.backend.process.done.set()
            await until(pilot, lambda: not console.busy)
            panel.refresh_observations()
            assert not console.assistant_session
            assert prompt.text == 'Inspect this folder'
            assert 'UNSCHEDULABLE' in panel.query_one('#workbench-preview', TextArea).text
            assert '/model' in panel.query_one('#workbench-preview', TextArea).text
            assert panel.query_one('#workbench-outcome', Button).display
            assert not panel.query_one('#workbench-draft', Button).display
            assert len(console.backend.launches) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('command,flag,details', [
    ('/recheck', '--recheck-candidate', {'audit': {'verdict': 'INCONCLUSIVE', 'failure_code': 'DEADLINE'}}),
    ('/repair_plan', '--repair-plan', {'audit': {'verdict': 'REVISE'}, 'scope_needed': True, 'receipt': 'saved'}),
])
def test_keyboard_draft_needs_explicit_send(console, session, command, flag, details):
    save_delivery(session, candidate={'patch': 'saved'}, **details)
    console.backend = AssistantBackend()

    async def scenario():
        async with console.run_test(size=(80, 24)) as pilot:
            await console.workers.wait_for_complete()
            console.assistant_session = str(session)
            panel = await open_tasks(console, pilot)
            assert panel.query_one('#workbench-draft', Button).display
            await pilot.press('tab', 'tab', 'enter')
            prompt = console.query_one('#prompt', TextArea)
            assert prompt.has_focus and prompt.text == command
            assert not console.backend.launches
            await pilot.press('enter')
            await console.workers.wait_for_complete()
            args, = console.backend.launches
            assert flag in args and '--resume' in args and '--invocation-id' in args
            assert args[args.index('--session') + 1] == str(session)
            assert '--follow-up' not in args and '--instruction' not in args
            assert not prompt.text
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['next run', 'different conversation', 'pending cancel', 'finished'])
def test_cancel_press_cannot_cross_a_transition(console, session, change):
    async def scenario():
        async with console.run_test(size=(90, 26)) as pilot:
            await console.workers.wait_for_complete()
            console.active = console.selection()
            console.controls(True)
            panel = await open_tasks(console, pilot)
            cancel = panel.query_one('#workbench-cancel', Button)
            assert cancel.display
            if change == 'next run':
                console.active = console.selection()
            elif change == 'different conversation':
                console.assistant_session = str(session)
                console.assistant_history.append({'kind': 'tool-activity', 'target': 'other.txt'})
            elif change == 'pending cancel':
                console.action_cancel()
            else:
                console.controls(False)
            generation = getattr(console, 'cancel_generation', 0)
            panel.handle_button_pressed(Button.Pressed(cancel))  # queued before the next refresh
            assert getattr(console, 'cancel_generation', 0) == generation and not cancel.display
            if change in ('next run', 'different conversation'):
                assert len(panel.rows) == 1 and 'Reopen /tasks' in panel.rows[0]['body']
                assert not panel.query_one('#workbench-outcome', Button).display
            if change == 'pending cancel':
                assert 'Cancellation requested' in panel.rows[0]['hint']
            console.controls(False)
    asyncio.run(scenario())


@pytest.mark.parametrize('obstacle', ['draft', 'files', 'checkpoint', 'candidate changed', 'running', 'background'])
def test_drafting_revalidates_and_preserves_the_composer(console, session, monkeypatch, obstacle):
    save_delivery(session, candidate={'patch': 'kept'}, verdict='NOT_VERIFIED')

    async def scenario():
        async with console.run_test(size=(90, 26)) as pilot:
            await console.workers.wait_for_complete()
            console.assistant_session = str(session)
            prompt = console.query_one('#prompt', TextArea)
            original = 'my unfinished request' if obstacle == 'draft' else ''
            prompt.load_text(original)
            console.action_tasks()
            await pilot.pause()
            panel = console.screen
            draft = panel.query_one('#workbench-draft', Button)
            assert draft.display
            if obstacle == 'checkpoint':
                def fail(*args, **kwargs):
                    raise OSError('full')
                monkeypatch.setattr(console, 'checkpoint', fail)
            elif obstacle == 'files':
                console.context_paths = ['unfinished.txt']
            elif obstacle == 'candidate changed':
                save_delivery(session, candidate={'patch': 'new'}, audit={'verdict': 'REVISE'})
            elif obstacle == 'running':
                console.controls(True)
            elif obstacle == 'background':
                monkeypatch.setattr(console, 'background_run_for_session', lambda _: SimpleNamespace(is_active=True))
            panel.handle_button_pressed(Button.Pressed(draft))
            await pilot.pause()
            assert console.screen is panel and prompt.text == original
            if obstacle in ('candidate changed', 'running'):
                assert not draft.display
            elif obstacle == 'background':
                assert not draft.display and '/bg' in panel.query_one('#workbench-preview', TextArea).text
                assert not panel.query_one('#workbench-outcome', Button).display
            elif obstacle == 'files':
                assert console.context_paths == ['unfinished.txt']
            elif obstacle == 'checkpoint':
                assert 'Could not save' in str(panel.query_one('#workbench-status').render())
            assert not console.backend.launches
            console.controls(False)
    asyncio.run(scenario())


def test_wait_for_message_writer_and_read_damaged_delivery_once(console, session, monkeypatch):
    broken = session / conversation_tasks.FILE
    broken.write_text('{"tasks":[')
    reads = []
    load = conversation_tasks.load

    def observe(root):
        reads.append(root)
        return load(root)

    async def scenario():
        async with console.run_test(size=(80, 24)) as pilot:
            await console.workers.wait_for_complete()
            console.assistant_session = str(session)
            monkeypatch.setattr(conversation_tasks, 'load', observe)
            console.sending_message = True
            panel = await open_tasks(console, pilot)
            assert not reads and not panel.query_one('#workbench-outcome', Button).display
            console.sending_message = False
            panel.refresh_observations()
            panel.refresh_observations()
            assert reads == [str(session)]
            assert 'unavailable' in panel.query_one('#workbench-preview', TextArea).text
            assert panel.query_one('#workbench-outcome', Button).display
            assert not panel.query_one('#workbench-draft', Button).display
            assert broken.read_text() == '{"tasks":[' and not console.backend.launches
    asyncio.run(scenario())


@pytest.mark.parametrize('details,expected', [
    ({'applied': True}, 'No execution is running'),
    ({'split_deliveries': [{'applied': True}], 'out_of_scope_blockers': ['dependency']}, 'blocked outside'),
    ({'goal_drift_stop': True}, 'goal changed'),
    ({'folder_access_request': {'path': 'private'}}, 'review the access request'),
    ({'audit': {'verdict': 'REVISE'}, 'last_attempt': {'verdict': 'NOT_VERIFIED'}}, 'requires changes'),
])
def test_terminal_state_while_inspecting_a_tool(console, session, details, expected):
    async def scenario():
        async with console.run_test(size=(80, 24)) as pilot:
            await console.workers.wait_for_complete()
            console.assistant_session = str(session)
            console.assistant_history.append({'kind': 'tool-activity', 'state': 'succeeded',
                                              'operation': 'read', 'target': 'notes.md'})
            console.controls(True)
            panel = await open_tasks(console, pilot)
            preview = panel.query_one('#workbench-preview', TextArea)
            await pilot.press('down')
            assert 'notes.md' in preview.text
            save_delivery(session, candidate={'patch': 'private'}, verdict='NOT_VERIFIED', **details)
            console.controls(False)
            panel.refresh_observations()
            await pilot.pause()
            assert 'notes.md' in preview.text
            assert not panel.query_one('#workbench-draft', Button).display
            assert panel.query_one('#workbench-outcome', Button).display
            await pilot.press('up')
            assert expected.lower() in preview.text.lower()
            assert '/recheck' not in preview.text and 'private' not in preview.text
            if details.get('split_deliveries'):
                assert 'Partially applied' in preview.text
            if details.get('applied'):
                assert 'Not applied' not in preview.text
            assert not console.backend.launches
    asyncio.run(scenario())
