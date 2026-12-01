"""FLOW-07 (SPEC-OS-WORK-CONSOLE-001 AC-07) qualification tests.

Verifies the minimal conversational console exit criteria without external paid inference:
- An ordinary question may use authorized project reading without creating Work/DAG/ADR or demand.
- Coordinator prompt/context/tool text omits host/worker mechanics while keeping legacy prefix compatibility.
- Closing the TUI does not lose the attempt, and /status reports the reopened result with zero side effects.
- `tare status` / `work_run.status` never retries, audits, repairs, or mutates custody.
- Light conversation, /help, /status, explain, run, and cancel work through the same facade.
"""
import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from textual.widgets import Input, TextArea

import tare_ops
from relay import agent_signals, console_demand, console_entry, conversation_tasks, native_agent, relay_mesh, work_run
from relay.native_console import WorkConsole
from test_console_slash import RecordingBackend, edit, settle
from test_native_agent import Client, deployment
from test_work_console import graph_root
from test_work_run import os_root


def _tree_digest(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob('*'))
        if p.is_file()
    }


def test_ordinary_question_reads_project_without_demand_work_dag_or_adr(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    src = project / 'hello.py'
    src.write_text("def greet(name):\n    return f'hello {name}'\n", encoding='utf-8')
    before_project = _tree_digest(project)

    custody = tmp_path / 'custody' / 'session-1'
    config = {
        'schema': 'tare.tools/native-agent-config/1',
        'role': 'implementer',
        'repositories': {'project': str(project)},
        'writable': {},
        'verifiers': {},
        'capabilities': ['read', 'list', 'search'],
        'specgraph_edit_context': False,
    }
    client = Client(steps=[
        ('read', {'repository': 'project', 'path': 'hello.py'}),
        ('tare_deliver', {'summary': 'greet(name) formats and returns "hello <name>".'}),
    ])
    result = native_agent.run_session(
        config,
        deployment(),
        custody,
        console_entry.ASSISTANT_CONTEXT + 'How does greet() in hello.py work?',
        conversation=True,
        accept_messages=True,
        client=client,
        local_counter=client,
    )

    assert result['status'] == 'PROPOSED'
    assert 'hello' in (result.get('output') or '')
    assert _tree_digest(project) == before_project
    assert not (custody / conversation_tasks.FILE).exists()
    assert not (custody / 'delegations').exists()
    # Inspect the first coordinator request packet sent to the model.
    first_chat = next(body for path, body in client.calls if path == '/chat/completions')
    user_msg = first_chat['messages'][1]['content']
    packet = json.JSONDecoder().raw_decode(user_msg.rsplit('\n\n', 1)[1])[0]
    worker_perm = packet['execution']['worker_permission']
    assert 'inline' in worker_perm
    assert 'the host' not in worker_perm.lower()


def test_coordinator_prompts_and_tool_descriptions_omit_host_worker_jargon_and_keep_legacy_prefix_compat():
    # Current coordinator-facing descriptions and product help omit host/worker jargon.
    assert 'the host' not in console_entry.ASSISTANT_CONTEXT.lower()
    assert 'worker permissions' not in console_entry.ASSISTANT_CONTEXT.lower()
    impl_desc = conversation_tasks.SPEC['implement']['description']
    assert 'host' not in impl_desc.lower() and 'worker' not in impl_desc.lower()
    signal_desc = agent_signals.REPORT_SIGNAL_SPEC['report_signal']['description']
    assert 'host' not in signal_desc.lower() and 'worker' not in signal_desc.lower()
    fake_state = {'config': {'verifiers': {}, 'repositories': {}}}
    wf_help = conversation_tasks.product_help(fake_state, 'workflow')
    assert 'host' not in wf_help['permissions'].lower() and 'worker' not in wf_help['permissions'].lower()

    # Legacy saved TUI instructions still match and strip cleanly on resume / continuity / skill selection.
    legacy_instruction = (
        'You are the assistant in the tare.tools terminal UI (TUI). '
        'a read-only coordinator can start work and the host asks inline for worker permissions when needed.'
        '\n\nOperator message:\nKeep my old conversation working.'
    )
    assert console_entry.has_assistant_context(console_entry.ASSISTANT_CONTEXT + 'Hi')
    assert console_entry.has_assistant_context(legacy_instruction)
    assert not console_entry.has_assistant_context('Plain non-TUI instruction')
    assert console_entry.strip_assistant_context(console_entry.ASSISTANT_CONTEXT + 'Hi') == 'Hi'
    assert console_entry.strip_assistant_context(legacy_instruction) == 'Keep my old conversation working.'
    assert console_entry.strip_assistant_context('Plain non-TUI instruction') == 'Plain non-TUI instruction'


@pytest.mark.parametrize('size', [(100, 30), (80, 24)])
def test_reopened_tui_conversation_preserves_attempt_and_status_reports_it_without_side_effects(
    tmp_path, monkeypatch, size
):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', tmp_path / 'control')
    project = tmp_path / 'project'
    project.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    saved_session = str(tmp_path / 'state' / 'agent-sessions' / 'sess-flow07')
    saved_result = {'status': 'PROPOSED', 'model_calls': 2, 'output': 'Answered from hello.py.'}

    async def scenario():
        first_backend = RecordingBackend()
        app1 = WorkConsole(project, backend=first_backend, initial_mode='assistant', storage_preferred=tmp_path / 'state')
        async with app1.run_test(size=size) as pilot:
            await app1.workers.wait_for_complete()
            app1.assistant_session = saved_session
            app1.assistant_say('You: Explain hello.py')
            app1.assistant_say('Assistant: greet() returns hello.')
            app1.last_result = saved_result
            app1.checkpoint('execution_observed', console_demand.result_summary(saved_result))
            identity = app1.demand_id
            assert identity is not None
            assert not first_backend.launches and not first_backend.proposals

        # Fresh TUI process: closing did not lose the saved attempt, and /status reports it with zero side effects.
        second_backend = RecordingBackend()
        app2 = WorkConsole(project, backend=second_backend, initial_mode='assistant', storage_preferred=tmp_path / 'state')
        async with app2.run_test(size=size) as pilot:
            await app2.workers.wait_for_complete()
            said = []
            app2.say = lambda text, **_: said.append(text)
            prompt = app2.query_one('#prompt', TextArea)

            # Before opening any saved conversation, /status reports no execution.
            await edit(pilot, prompt, '/status', (0, 7))
            await pilot.press('ctrl+enter')
            await settle(pilot)
            assert said[-1].startswith('No execution')

            # Reopen the saved conversation and run /status (both normally and with self.active cleared).
            app2.action_conversations()
            await app2.workers.wait_for_complete()
            idx = next(i for i, row in enumerate(app2.navigation_shown) if row['id'] == identity)
            app2.open_conversation(idx)
            await app2.workers.wait_for_complete()
            await settle(pilot)
            assert app2.assistant_session == saved_session
            assert app2.last_result == {'status': 'PROPOSED', 'model_calls': 2}

            for clear_active in (False, True):
                if clear_active:
                    app2.active = None
                await edit(pilot, prompt, '/status', (0, 7))
                await pilot.press('ctrl+enter')
                await settle(pilot)
                reported = json.loads(said[-1])
                assert reported['status'] == 'PROPOSED'
                assert reported['model_calls'] == 2
                assert not prompt.text

            # Switching #root to another folder does not leak the saved project's status.
            app2.query_one('#root', Input).value = str(other)
            await edit(pilot, prompt, '/status', (0, 7))
            await pilot.press('ctrl+enter')
            await settle(pilot)
            assert said[-1].startswith('No execution')

            assert not second_backend.launches and not second_backend.proposals

    asyncio.run(scenario())


def test_tare_status_is_strictly_read_only_across_pending_and_failed_work(os_root, capsys):
    root, repo = os_root
    reconciliation = root.parent / '.reconciliation'
    run_id = 'a' * 32
    run_dir = reconciliation / 'work-runs' / run_id
    run_dir.mkdir(parents=True)
    receipt = {
        'schema': work_run.RUN_SCHEMA,
        'run_id': run_id,
        'work_id': 'work-one',
        'train_id': 'RUN-work-one',
        'status': 'IMPLEMENTATION_FAILED',
        'stage': 'implement',
        'error': 'CRASHED_BEFORE_CANDIDATE',
        'graph_path': str((root / 'work-graph.json').resolve()),
        'authority': 'NONE',
    }
    (run_dir / 'run.json').write_text(json.dumps(receipt), encoding='utf-8')
    train_dir = relay_mesh.TRAINS_DIR / 'RUN-work-one'
    train_dir.mkdir(parents=True, exist_ok=True)
    (train_dir / 'STATE.json').write_text(
        json.dumps({'train_id': 'RUN-work-one', 'task_ids': ['work-one'], 'status': 'PLAN_AUDIT_PENDING', 'revision': 1}),
        encoding='utf-8',
    )

    before_root = _tree_digest(root)
    before_recon = _tree_digest(reconciliation)
    before_repo = _tree_digest(repo)

    code = tare_ops.main(['status', 'work-one', '--format', 'text'])
    out = capsys.readouterr().out
    assert code == 0
    assert 'Train: PLAN_AUDIT_PENDING' in out
    assert 'Run: IMPLEMENTATION_FAILED' in out
    assert 'CRASHED_BEFORE_CANDIDATE' in out

    code_json = tare_ops.main(['status', 'work-one', '--format', 'json'])
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 0
    assert payload['authority'] == 'NONE'
    assert payload['last_run']['run_id'] == run_id

    # Exact byte-for-byte immutability: status never retries, audits, repairs, or creates locks.
    assert _tree_digest(root) == before_root
    assert _tree_digest(reconciliation) == before_recon
    assert _tree_digest(repo) == before_repo


def test_minimal_console_facade_covers_help_explain_run_preflight_and_cancel(graph_root, tmp_path, monkeypatch, capsys):
    repo = tmp_path / 'repo'
    repo.mkdir()
    monkeypatch.setattr(relay_mesh, 'WORK_GRAPH_FILE', graph_root / 'work-graph.json')
    # 1. `explain` and `next` through tare_ops facade.
    assert tare_ops.main(['next', '--limit', '1', '--format', 'json']) == 0
    nxt = json.loads(capsys.readouterr().out)
    assert [row['id'] for row in nxt['suggestions']] == ['ready']

    assert tare_ops.main(['explain', 'blocked', '--format', 'text']) == 0
    explained = capsys.readouterr().out
    assert 'Work: blocked' in explained and 'Blocked by: ready' in explained and 'Exit criteria:' in explained

    # 2. `run` explicit preflight refuses unknown Work without starting any session.
    assert tare_ops.main(['run', 'nonexistent-work', '--repo-root', str(repo), '--format', 'json']) in {1, 2}
    run_out = json.loads(capsys.readouterr().out)
    assert 'WORK_NOT_FOUND' in (run_out.get('error') or '')

    # 3. Contextual /help and Ctrl+X cancel in WorkConsole without launching execution.
    from relay import model_choices
    monkeypatch.setattr(model_choices, 'help_summary', lambda: 'Local model choices (offline).')

    async def scenario():
        from tare_tools_agent_runtime import CancellationToken
        backend = RecordingBackend()
        app = WorkConsole(repo, backend=backend, initial_mode='assistant', storage_preferred=tmp_path / 'state')
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            said = []
            app.say = lambda text, **_: said.append(text)
            prompt = app.query_one('#prompt', TextArea)
            await edit(pilot, prompt, '/help', (0, 5))
            await pilot.press('ctrl+enter')
            await settle(pilot)
            assert 'Ctrl+X cancels the current operation.' in said[-1]
            assert '/status shows the last result' in said[-1]

            token = CancellationToken()
            app.entry_cancel = token
            app.action_cancel()
            assert token.is_cancelled()
            assert not backend.launches and not backend.proposals

    asyncio.run(scenario())
