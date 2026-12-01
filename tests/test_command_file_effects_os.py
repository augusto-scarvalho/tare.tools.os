"""End-to-end OS attribution for per-command changed_paths (kernel-command-file-effects).

Covers:
- ActivityJournal.observe propagating changed_paths, deleted_paths, and command labels from
  terminal_start/terminal_read/terminal_stop and protected `command` effect_returned events.
- Safe relative-path sanitization (no parent traversal, absolute paths, or .git paths).
- FilesPane.touches(), label(), and WorkConsole rendering exact command attribution per file
  instead of generic "shell", including persistence across TUI checkpoint/reopen.
- Live Kernel TerminalHost -> NativeTerminal -> ActivityJournal -> FilesPane integration.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import time

import pytest
from textual.widgets import OptionList, Select

from compute_plane.native_journal import NativeJournal
from compute_plane.native_terminal import NativeTerminal
from compute_plane.terminal_host import TerminalClient, TerminalHost
from tare_tools_agent_runtime import BindingRef, CancellationToken, EffectRequest, ExecutionControl, ToolCall

from relay.files_pane import FilesPane, label, touches
from relay.native_activity import ActivityJournal, activity_view, readable_output, restored, saved_history
from relay.native_console import WorkConsole
from test_native_console import FakeBackend


def test_activity_journal_propagates_command_changed_and_deleted_paths_safely(tmp_path):
    journal_path = tmp_path / 'journal.jsonl'
    published = []
    activity = ActivityJournal(NativeJournal(journal_path), callback=lambda ev: published.append(ev['activity']))

    # 1. Protected `command` tool request + return with changed_paths, deleted_paths, and unsafe paths filtered out.
    activity.append({
        'kind': 'effect_requested',
        'effect_id': 'e-cmd-1',
        'tool_call': {
            'call_id': 'c1',
            'name': 'command',
            'arguments_json': json.dumps({'repository': 'repo', 'argv': ['python', 'scripts/gen.py']}),
        },
    })
    activity.append({
        'kind': 'effect_returned',
        'result': {
            'effect_id': 'e-cmd-1',
            'status': 'succeeded',
            'output_json': json.dumps({
                'returncode': 0,
                'output': 'generated\n',
                'changed_paths': ['src/gen.py', 'old.py', '../escape.py', '.git/HEAD', '/abs/file.py'],
                'deleted_paths': ['old.py', 'not_in_changed.py'],
            }),
        },
    })
    cmd_row = published[-1]
    assert cmd_row['operation'] == 'command'
    assert cmd_row['target'] == 'python scripts/gen.py'
    assert cmd_row['changed_paths'] == ['src/gen.py', 'old.py']
    assert cmd_row['deleted_paths'] == ['old.py']
    assert cmd_row['command'] == 'python scripts/gen.py'
    assert 'Changed files: src/gen.py, old.py' in cmd_row['detail']

    # 2. `terminal_read` return carries Kernel `command` label + `changed_paths`.
    activity.append({
        'kind': 'effect_requested',
        'effect_id': 'e-read-1',
        'tool_call': {
            'call_id': 'c2',
            'name': 'terminal_read',
            'arguments_json': json.dumps({'handle': 'h1'}),
        },
    })
    activity.append({
        'kind': 'effect_returned',
        'result': {
            'effect_id': 'e-read-1',
            'status': 'succeeded',
            'output_json': json.dumps({
                'handle': 'h1',
                'status': 'exited',
                'exit_code': 0,
                'command': 'pytest -q',
                'output': {'stdout': {'text': 'ok\n', 'truncated': False}, 'stderr': {'text': '', 'truncated': False}},
                'changed_paths': ['tests/out.txt'],
            }),
        },
    })
    read_row = published[-1]
    assert read_row['changed_paths'] == ['tests/out.txt']
    assert read_row['command'] == 'pytest -q'
    assert 'Changed files: tests/out.txt' in read_row['detail']

    # 3. Read-only command (`changed_paths: []`) omits changed_paths from activity row.
    activity.append({
        'kind': 'effect_requested',
        'effect_id': 'e-ro',
        'tool_call': {
            'call_id': 'c3',
            'name': 'command',
            'arguments_json': json.dumps({'repository': 'repo', 'argv': ['git', 'status']}),
        },
    })
    activity.append({
        'kind': 'effect_returned',
        'result': {
            'effect_id': 'e-ro',
            'status': 'succeeded',
            'output_json': json.dumps({'returncode': 0, 'output': 'clean\n', 'changed_paths': []}),
        },
    })
    ro_row = published[-1]
    assert 'changed_paths' not in ro_row

    # 4. Unavailable attribution surfaces honestly in readable_output without fabricating touches.
    unavail_text = readable_output({'returncode': 0, 'output': 'done', 'changed_paths_unavailable': 'entry_limit'})
    assert 'Changed files: unavailable (entry_limit)' in unavail_text

    # 5. saved_history -> restored preserves changed_paths, deleted_paths, and command.
    roundtrip = [restored(item) for item in saved_history([cmd_row, read_row])]
    assert roundtrip[0]['changed_paths'] == ['src/gen.py', 'old.py']
    assert roundtrip[0]['deleted_paths'] == ['old.py']
    assert roundtrip[0]['command'] == 'python scripts/gen.py'
    assert roundtrip[1]['changed_paths'] == ['tests/out.txt']
    assert roundtrip[1]['command'] == 'pytest -q'


def test_files_pane_touches_attributes_each_file_to_its_exact_command_and_handles_overrides():
    history = [
        'You: generate files',
        activity_view({
            'kind': 'tool-activity', 'id': 'cmd-1', 'operation': 'command', 'state': 'succeeded',
            'target': 'python make_a.py', 'detail': 'ok', 'receipt': '1 · ' + 'a' * 64,
            'changed_paths': ['a.py'], 'command': 'python make_a.py',
        }),
        activity_view({
            'kind': 'tool-activity', 'id': 'cmd-2', 'operation': 'terminal_read', 'state': 'succeeded',
            'target': 'h2', 'detail': 'ok', 'receipt': '2 · ' + 'b' * 64,
            'changed_paths': ['b.py', 'old.py'], 'deleted_paths': ['old.py'], 'command': 'python make_b.py',
        }),
        # Later read of a.py preserves the command attribution of the edit.
        activity_view({
            'kind': 'tool-activity', 'id': 'read-a', 'operation': 'read', 'state': 'succeeded',
            'target': 'a.py', 'detail': 'ok', 'receipt': '3 · ' + 'c' * 64,
        }),
        # Later direct edit of b.py supersedes the command attribution.
        activity_view({
            'kind': 'tool-activity', 'id': 'edit-b', 'operation': 'edit', 'state': 'succeeded',
            'target': 'b.py', 'detail': 'ok', 'receipt': '4 · ' + 'd' * 64,
        }),
        # Fallback when a command row has changed_paths but no command string.
        activity_view({
            'kind': 'tool-activity', 'id': 'cmd-3', 'operation': 'terminal_stop', 'state': 'failed',
            'target': 'h3', 'detail': 'stopped', 'receipt': '5 · ' + 'e' * 64,
            'changed_paths': ['c.py'],
        }),
    ]
    found = {t.path: t for t in touches(history, turn_only=True)}
    assert list(found) == ['a.py', 'b.py', 'old.py', 'c.py']
    assert found['a.py'].edited and found['a.py'].command == 'python make_a.py'
    assert found['b.py'].edited and found['b.py'].command == ''
    assert found['old.py'].edited and found['old.py'].deleted and found['old.py'].command == 'python make_b.py'
    assert found['c.py'].edited and found['c.py'].failed and found['c.py'].command == 'shell'

    assert label(found['a.py'], 60).plain == 'e a.py · python make_a.py'
    assert label(found['b.py'], 60).plain == 'e b.py'
    assert label(found['old.py'], 60).plain == 'x old.py · python make_b.py'
    assert label(found['c.py'], 60).plain == '! c.py · shell'


def test_rereading_completed_handle_does_not_overwrite_newer_edits_and_preserves_exact_spaces(tmp_path):
    # 1. Exact filenames with repeated spaces stay verbatim across both command and direct edit rows.
    spaced = 'docs/release  notes.md'
    spaced_row = activity_view({
        'kind': 'tool-activity', 'id': 'sp-1', 'operation': 'command', 'state': 'succeeded',
        'target': 'python rm_notes.py', 'detail': 'ok', 'receipt': '1 · ' + 'a' * 64,
        'changed_paths': [spaced], 'deleted_paths': [spaced], 'command': 'python rm_notes.py',
    })
    spaced_touches = touches(['You: clean', spaced_row], turn_only=True)
    assert len(spaced_touches) == 1
    assert spaced_touches[0].path == spaced
    assert spaced_touches[0].deleted is True
    recreated = activity_view({
        'kind': 'tool-activity', 'id': 'sp-2', 'operation': 'edit', 'state': 'succeeded',
        'target': spaced, 'detail': 'Updated file.', 'receipt': '2 · ' + 'b' * 64,
    })
    recreated_touches = touches(['You: clean', spaced_row, recreated], turn_only=True)
    assert len(recreated_touches) == 1
    assert recreated_touches[0].path == spaced and recreated_touches[0].deleted is False

    # 2. Re-reading an old completed terminal handle across turns never clobbers newer edits/deletions.
    r1 = activity_view({
        'kind': 'tool-activity', 'id': 'r1', 'operation': 'terminal_read', 'state': 'succeeded',
        'target': 'h-old', 'detail': 'page 1', 'receipt': '1 · ' + 'a' * 64,
        'changed_paths': ['out.py'], 'command': 'python gen.py', 'handle': 'h-old',
    })
    d1 = activity_view({
        'kind': 'tool-activity', 'id': 'e1', 'operation': 'edit', 'state': 'succeeded',
        'target': 'out.py', 'detail': 'Deleted file.', 'receipt': '2 · ' + 'b' * 64,
    })
    r2 = activity_view({
        'kind': 'tool-activity', 'id': 'r2', 'operation': 'terminal_read', 'state': 'succeeded',
        'target': 'h-old', 'detail': 'page 2', 'receipt': '3 · ' + 'c' * 64,
        'changed_paths': ['out.py'], 'command': 'python gen.py', 'handle': 'h-old',
    })
    res = {t.path: t for t in touches(['You: turn 1', r1, 'You: turn 2', d1, r2], turn_only=True)}
    assert res['out.py'].deleted is True
    assert res['out.py'].command == ''

    # 3. ActivityJournal deduplicates handles even across fresh journal instances on resumed turns.
    published = []
    jpath = tmp_path / 'j.jsonl'
    activity1 = ActivityJournal(NativeJournal(jpath), callback=lambda ev: published.append(ev['activity']))
    activity1.append({'kind': 'effect_requested', 'effect_id': 'read-1',
                      'tool_call': {'call_id': 'read-1', 'name': 'terminal_read',
                                    'arguments_json': json.dumps({'handle': 'h-page'})}})
    activity1.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'read-1', 'status': 'succeeded',
        'output_json': json.dumps({'handle': 'h-page', 'status': 'exited', 'exit_code': 0,
                                   'command': 'python gen.py', 'changed_paths': ['out.py']})}})
    activity2 = ActivityJournal(NativeJournal(jpath), callback=lambda ev: published.append(ev['activity']))
    activity2.append({'kind': 'effect_requested', 'effect_id': 'read-2',
                      'tool_call': {'call_id': 'read-2', 'name': 'terminal_read',
                                    'arguments_json': json.dumps({'handle': 'h-page'})}})
    activity2.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'read-2', 'status': 'succeeded',
        'output_json': json.dumps({'handle': 'h-page', 'status': 'exited', 'exit_code': 0,
                                   'command': 'python gen.py', 'changed_paths': ['out.py']})}})
    returned = [r for r in published if r['state'] == 'succeeded']
    assert returned[0].get('changed_paths') == ['out.py']
    assert 'changed_paths' not in returned[1]


def test_files_pane_renders_command_attribution_and_survives_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    project = tmp_path / 'project'
    project.mkdir()

    async def scenario():
        app = WorkConsole(project, backend=FakeBackend(), initial_mode='assistant', storage_preferred=tmp_path / 'state')
        async with app.run_test(size=(150, 52)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press('f8')
            await pilot.pause()
            app.assistant_say('You: run build script')
            app.assistant_activity({
                'channel': 'activity',
                'activity': activity_view({
                    'kind': 'tool-activity', 'id': 'c-1', 'operation': 'command', 'state': 'succeeded',
                    'target': 'python build.py', 'detail': 'Changed files: out.py', 'receipt': '1 · ' + 'a' * 64,
                    'changed_paths': ['out.py'], 'command': 'python build.py',
                }),
            })
            await pilot.pause(0.6)
            listing = app.query_one('#files-touched', OptionList)
            labels = [str(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
            assert labels == ['e out.py · python build.py']
            assert 'This turn · read 0 · edited 1' in str(app.query_one('#files-summary').render())

            # Save, reset, reopen -> exact command attribution survives!
            app.checkpoint('draft_saved')
            saved_id = app.demand_id
            app.new_demand()
            await pilot.pause(0.6)
            assert listing.option_count == 0
            await app.list_demands().wait()
            app.query_one('#saved-demand', Select).value = saved_id
            app.open_demand()
            await app.workers.wait_for_complete()
            await pilot.pause(0.6)
            reopened_labels = [str(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
            assert reopened_labels == ['e out.py · python build.py']

    asyncio.run(scenario())


def test_live_kernel_terminal_to_activity_journal_to_files_pane(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    journal_dir = tmp_path / 'custody'
    journal_dir.mkdir()
    published = []
    activity = ActivityJournal(NativeJournal(journal_dir / 'journal.jsonl'),
                               callback=lambda ev: published.append(ev['activity']))
    binding = BindingRef(work_id='w1', binding_id='b1', owner_id='o1', token='t1', fence=1)
    control = ExecutionControl(binding=binding, cancellation=CancellationToken(), deadline_monotonic=time.monotonic() + 30)

    with TerminalHost() as host:
        desc = host.bind(owner='sess-live', repositories={'project': str(project)}, env=dict(os.environ))
        port = NativeTerminal(session_id='sess-live', binding=binding, client=TerminalClient(desc))
        argv = [sys.executable, '-I', '-c', "from pathlib import Path; Path('live_out.py').write_text('ok = True\\n')"]
        start_req = EffectRequest(
            session_id='sess-live',
            effect_id='eff-start',
            tool_call=ToolCall(call_id='c1', name='terminal_start',
                               arguments_json=json.dumps({'repository': 'project', 'argv': argv})),
        )
        activity.append({'kind': 'effect_requested', 'effect_id': start_req.effect_id,
                         'tool_call': {'call_id': 'c1', 'name': 'terminal_start',
                                       'arguments_json': start_req.tool_call.arguments_json}})
        start_res = port.execute(start_req, control)
        activity.append({'kind': 'effect_returned', 'result': {
            'effect_id': start_res.effect_id, 'status': start_res.status, 'output_json': start_res.output_json}})
        handle = json.loads(start_res.output_json)['handle']

        read_req = EffectRequest(
            session_id='sess-live',
            effect_id='eff-read',
            tool_call=ToolCall(call_id='c2', name='terminal_read',
                               arguments_json=json.dumps({'handle': handle, 'wait_for_exit': True, 'wait_ms': 10000})),
        )
        activity.append({'kind': 'effect_requested', 'effect_id': read_req.effect_id,
                         'tool_call': {'call_id': 'c2', 'name': 'terminal_read',
                                       'arguments_json': read_req.tool_call.arguments_json}})
        read_res = port.execute(read_req, control)
        activity.append({'kind': 'effect_returned', 'result': {
            'effect_id': read_res.effect_id, 'status': read_res.status, 'output_json': read_res.output_json}})

    found = touches(['You: create live_out.py', *published], turn_only=True)
    assert len(found) == 1
    assert found[0].path == 'live_out.py'
    assert found[0].edited is True
    assert 'python' in found[0].command.lower()
    assert found[0].command != 'shell'
