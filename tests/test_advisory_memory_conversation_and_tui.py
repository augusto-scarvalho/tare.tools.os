"""Conversation tools (list_memory_notes / record_memory_note), activity wiring, and /memory TUI panel tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import pytest

from textual.app import App
from textual.widgets import Button, Checkbox, Input, OptionList, Static, TabbedContent, TextArea

from compute_plane.native_journal import NativeJournal
from relay import advisory_memory as mem
from relay import console_entry, native_activity
from relay.console_memory import MemoryPanel
from relay.conversation_tasks import ConversationTools


def _setup_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project = tmp_path / 'project'
    storage = tmp_path / 'storage'
    project.mkdir()
    storage.mkdir()
    (project / 'relay').mkdir()
    (project / 'relay' / 'engine.py').write_text('def run():\n    return 1\n', encoding='utf-8')
    (project / 'relay' / 'ui.py').write_text('def render():\n    return "ok"\n', encoding='utf-8')
    monkeypatch.setattr('relay.native_installation.storage_root', lambda: storage)
    return project, storage


def _make_conversation_tools(tmp_path: Path, project: Path, session_id: str = 'sess-mem-1') -> ConversationTools:
    custody = tmp_path / ('custody-' + session_id)
    custody.mkdir(parents=True, exist_ok=True)
    stub = SimpleNamespace(
        names=('read', 'list'),
        tool_specs_json='{}',
        session_id=session_id,
        binding='bind-1',
    )
    state = {
        'session_id': session_id,
        'config': {
            'role': 'coordinator',
            'repositories': {'project': str(project)},
            'verifiers': {},
        },
    }
    return ConversationTools(stub, custody, state, 'inv-1')


def _call_tool(tools: ConversationTools, name: str, args: dict, effect_id: str = 'eff-1'):
    req = SimpleNamespace(
        session_id=tools.session_id,
        effect_id=effect_id,
        tool_call=SimpleNamespace(name=name, arguments_json=json.dumps(args)),
    )
    ctrl = SimpleNamespace(binding=tools.binding, should_stop=lambda: False)
    res = tools.execute(req, ctrl)
    return res, json.loads(res.output_json)


# ---------------------------------------------------------------------------
# Conversation tools: frictionless agent capture & hard guardrails
# ---------------------------------------------------------------------------

def test_conversation_record_and_list_memory_notes_without_modal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, storage = _setup_workspace(tmp_path, monkeypatch)
    tools = _make_conversation_tools(tmp_path, project, session_id='sess-conv-1')
    assert 'list_memory_notes' in tools.names
    assert 'record_memory_note' in tools.names

    # Recording when project opt-in is OFF still saves quietly without any modal and tells user how to enable.
    res, out = _call_tool(tools, 'record_memory_note', {
        'title': 'Engine pure function',
        'body': 'relay/engine.py:run() must not touch disk.',
        'cited_paths': ['relay/engine.py'],
        'scope_paths': ['relay'],
    })
    assert res.status == 'succeeded'
    assert out['status'] == 'CREATED'
    assert out['authority'] == 'NONE'
    assert out['review_state'] == 'unreviewed'
    assert out['project_memory_enabled'] is False
    assert out['projects_immediately'] is False
    assert '/memory' in out['notice']

    # Exact duplicate returns ALREADY_EXISTS cleanly.
    res_dup, out_dup = _call_tool(tools, 'record_memory_note', {
        'title': 'Engine pure function',
        'body': 'relay/engine.py:run() must not touch disk.',
        'cited_paths': ['relay/engine.py'],
    }, effect_id='eff-2')
    assert res_dup.status == 'succeeded'
    assert out_dup['status'] == 'ALREADY_EXISTS'

    # Enabling project opt-in makes the next agent note report projects_immediately=True.
    mem.configure(project, enabled=True, require_review_before_projection=False, storage_dir=storage)
    res2, out2 = _call_tool(tools, 'record_memory_note', {
        'title': 'Shell BOM',
        'body': 'Use Python UTF-8 write_text instead of PowerShell Set-Content.',
        'operational_reason': 'Windows shell behavior.',
    }, effect_id='eff-3')
    assert res2.status == 'succeeded'
    assert out2['projects_immediately'] is True
    assert '+1 advisory note saved' in out2['notice']

    # Strict review-first mode marks new agent notes as draft awaiting review.
    mem.configure(project, require_review_before_projection=True, storage_dir=storage)
    res3, out3 = _call_tool(tools, 'record_memory_note', {
        'title': 'UI ASCII',
        'body': 'relay/ui.py outputs ASCII only.',
        'cited_paths': ['relay/ui.py'],
    }, effect_id='eff-4')
    assert res3.status == 'succeeded'
    assert out3['projects_immediately'] is False
    assert 'draft' in out3['notice']

    # Operator withdraws note -> list_memory_notes hides withdrawn body AND agent cannot resurrect it.
    mem.withdraw_note(project, out['note_id'], reason='Retracted by operator', storage_dir=storage)

    res_list, out_list = _call_tool(tools, 'list_memory_notes', {'status': 'all'}, effect_id='eff-5')
    assert res_list.status == 'succeeded'
    wd_rows = [n for n in out_list['notes'] if n['note_id'] == out['note_id']]
    assert len(wd_rows) == 1
    assert wd_rows[0] == {'note_id': out['note_id'], 'revision': 1, 'status': 'withdrawn'}
    assert 'must not touch disk' not in json.dumps(wd_rows[0])

    res_revive, out_revive = _call_tool(tools, 'record_memory_note', {
        'title': 'Engine pure function',
        'body': 'relay/engine.py:run() must not touch disk.',
        'cited_paths': ['relay/engine.py'],
    }, effect_id='eff-6')
    assert res_revive.status == 'refused'
    assert 'MEMORY_NOTE_WITHDRAWN_CONFLICT' in out_revive['reason']


def test_native_activity_formats_and_roundtrips_memory_tools(tmp_path: Path) -> None:
    journal = NativeJournal(tmp_path / 'journal.jsonl')
    seen: list[dict] = []
    act = native_activity.ActivityJournal(journal, seen.append)
    act.append({
        'kind': 'effect_requested',
        'effect_id': 'e-mem-1',
        'tool_call': {
            'id': 'tc-1',
            'name': 'record_memory_note',
            'arguments_json': json.dumps({'title': 'EOF blank line check', 'body': 'Keep no blank line at EOF.'}),
        },
    })
    row = seen[-1]['activity']
    assert row['operation'] == 'record_memory_note'
    assert 'EOF blank line check · /memory to review or withdraw' == row['target']

    # Backward-compatible saved/restored checkpoint round-trip.
    saved = native_activity.saved(row)
    assert saved['operation'] == 'edit'
    restored = native_activity.restored(saved)
    assert restored['operation'] == 'record_memory_note'
    assert restored['target'] == row['target']


# ---------------------------------------------------------------------------
# /memory TUI panel (Textual Pilot) & slash command registration
# ---------------------------------------------------------------------------

def test_memory_slash_command_registered() -> None:
    assert any(cmd[0] == '/memory' for cmd in console_entry.COMMANDS)
    assert '/memory' in console_entry.CONVERSATION_COMMANDS


def test_memory_panel_tui_lifecycle_focus_and_consolidation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_console_entry import until

    project, storage = _setup_workspace(tmp_path, monkeypatch)
    ag = mem.create_note(
        project,
        title='Agent engine quirk',
        body='relay/engine.py returns int 1.',
        origin_kind='agent_note',
        session_id='sess-tui-1',
        cited_paths=['relay/engine.py'],
        storage_dir=storage,
    )['note']
    stale_note = mem.create_note(
        project,
        title='UI note to go stale',
        body='relay/ui.py returns ok.',
        origin_kind='operator_note',
        cited_paths=['relay/ui.py'],
        storage_dir=storage,
    )['note']
    (project / 'relay' / 'ui.py').write_text('def render():\n    return "v2"\n', encoding='utf-8')

    class Harness(App):
        def on_mount(self) -> None:
            self.push_screen(MemoryPanel(project, storage_dir=storage))

    async def exercise() -> None:
        app = Harness()
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            panel = app.screen
            assert isinstance(panel, MemoryPanel)

            # 1. Toggle opt-in ON via checkbox -> persists to config.json.
            panel.query_one('#mem-enabled', Checkbox).toggle()
            await pilot.pause()
            assert mem.is_enabled(project, storage_dir=storage) is True
            assert 'Opt-in: ON' in str(panel.query_one('#mem-summary', Static).render())

            # 2. Select agent note and approve -> button disables and focus hands off cleanly (never None).
            opt = panel.query_one('#mem-list', OptionList)
            ag_idx = next(i for i, r in enumerate(panel._rows) if r['note']['note_id'] == ag['note_id'])
            opt.highlighted = ag_idx
            await pilot.pause()
            assert panel.query_one('#mem-approve', Button).disabled is False
            panel.query_one('#mem-approve', Button).press()
            await pilot.pause()
            assert mem.inspect_note(project, ag['note_id'], storage_dir=storage)['note']['review_state'] == 'reviewed'
            assert panel.query_one('#mem-approve', Button).disabled is True
            assert app.focused is not None and not getattr(app.focused, 'disabled', False)

            # 3. Attempt withdraw without reason -> refused and focuses #mem-action-input.
            reason = panel.query_one('#mem-action-input', Input)
            panel.query_one('#mem-withdraw', Button).press()
            await until(pilot, lambda: app.focused is reason)
            assert mem.inspect_note(project, ag['note_id'], storage_dir=storage)['evaluation']['status'] == 'active'

            # 4. Provide reason and withdraw -> v2 tombstone recorded and focus moves to safe control.
            panel.query_one('#mem-action-input', Input).value = 'No longer needed'
            panel.query_one('#mem-withdraw', Button).press()
            await pilot.pause()
            assert mem.inspect_note(project, ag['note_id'], storage_dir=storage)['evaluation']['status'] == 'withdrawn'
            assert app.focused is not None and not getattr(app.focused, 'disabled', False)

            # 5. Re-anchor stale note via Re-anchor / Supersede button -> creates fresh r2.
            stale_idx = next(i for i, r in enumerate(panel._rows) if r['note']['note_id'] == stale_note['note_id'])
            opt.highlighted = stale_idx
            await pilot.pause()
            assert '[changed]' in panel.query_one('#mem-detail', TextArea).text
            panel.query_one('#mem-action-input', Input).value = 'relay/ui.py now returns v2.'
            panel.query_one('#mem-reanchor', Button).press()
            await pilot.pause()
            active_rows = mem.list_notes(project, status_filter='active', storage_dir=storage)
            assert any(r['note']['revision'] == 2 and r['note']['supersedes'] == stale_note['note_id'] for r in active_rows)

            # 6. Switch to New note tab and create operator note, then Consolidate tab to plan & apply MEM-06 batch.
            panel.query_one('#mem-tabs', TabbedContent).active = 'mem-tab-create'
            await pilot.pause()
            title = panel.query_one('#mem-new-title', Input)
            title.value = 'New TUI Gotcha'
            panel.query_one('#mem-new-cited', Input).value = ''
            panel.query_one('#mem-new-meta', Input).value = 'Operational environment constraint'
            panel.query_one('#mem-new-body', TextArea).load_text('Always check UTF-8 encoding.')
            panel.query_one('#mem-create-btn', Button).press()
            # The save handler clears the form after writing. Pressed may still be queued after a pause.
            await until(pilot, lambda: not title.value)
            assert any(r['note']['title'] == 'New TUI Gotcha' for r in mem.list_notes(project, status_filter='active', storage_dir=storage))

            panel.query_one('#mem-tabs', TabbedContent).active = 'mem-tab-consolidate'
            await pilot.pause()
            panel.query_one('#mem-cons-plan', Button).press()
            await pilot.pause()
            assert panel.query_one('#mem-cons-apply', Button).disabled is False
            assert 'Batch digest:' in panel.query_one('#mem-cons-detail', TextArea).text

            panel.query_one('#mem-cons-apply', Button).press()
            await pilot.pause()
            assert panel._current_consolidation['status'] == 'APPLIED'
            assert panel.query_one('#mem-cons-apply', Button).disabled is True
            assert app.focused is not None and not getattr(app.focused, 'disabled', False)

    asyncio.run(exercise())


def test_memory_panel_consolidation_advances_cursor_past_25_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    project, storage = _setup_workspace(tmp_path, monkeypatch)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    for i in range(28):
        mem.create_note(
            project,
            title=f'Batch note {i:02d}',
            body=f'Operational fact #{i:02d}.',
            unanchored_reason='Batch pagination test',
            now=t0 + timedelta(seconds=i),
            storage_dir=storage,
        )

    class Harness(App):
        def on_mount(self) -> None:
            self.push_screen(MemoryPanel(project, storage_dir=storage))

    async def exercise() -> None:
        app = Harness()
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            panel = app.screen
            assert isinstance(panel, MemoryPanel)
            panel.query_one('#mem-tabs', TabbedContent).active = 'mem-tab-consolidate'
            await pilot.pause()

            # First batch covers oldest 25 notes with a non-empty next_cursor.
            panel.query_one('#mem-cons-plan', Button).press()
            await pilot.pause()
            b1 = panel._current_consolidation
            assert len(b1['plan']['batch_note_ids']) == 25
            assert b1['plan']['next_cursor'] is not None

            panel.query_one('#mem-cons-apply', Button).press()
            await pilot.pause()
            assert panel._current_consolidation['status'] == 'APPLIED'

            # Next plan MUST advance via after_cursor to cover the remaining 3 notes.
            panel.query_one('#mem-cons-plan', Button).press()
            await pilot.pause()
            b2 = panel._current_consolidation
            assert b2['plan']['after_cursor'] == b1['plan']['next_cursor']
            assert len(b2['plan']['batch_note_ids']) == 3
            assert b2['plan']['next_cursor'] is None

    asyncio.run(exercise())


def test_memory_panel_actions_clickable_at_80x24(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, storage = _setup_workspace(tmp_path, monkeypatch)
    mem.create_note(
        project,
        title='Compact viewport test',
        body='Verify buttons stay inside 80x24 viewport.',
        origin_kind='agent_note',
        session_id='sess-80x24',
        cited_paths=['relay/engine.py'],
        storage_dir=storage,
    )

    class Harness(App):
        def on_mount(self) -> None:
            self.push_screen(MemoryPanel(project, storage_dir=storage))

    async def exercise() -> None:
        app = Harness()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            panel = app.screen
            assert isinstance(panel, MemoryPanel)

            # Clicking Approve at 80x24 must succeed without OutOfBounds.
            await pilot.click('#mem-approve')
            await pilot.pause()
            rows = mem.list_notes(project, status_filter='active', storage_dir=storage)
            assert rows[0]['note']['review_state'] == 'reviewed'

            # Switching to New note and Consolidate tabs at 80x24 must keep buttons clickable without scrolling.
            await pilot.click('#--content-tab-mem-tab-create')
            await pilot.pause()
            panel.query_one('#mem-new-title', Input).value = 'Small viewport note'
            panel.query_one('#mem-new-meta', Input).value = 'Operational reason'
            panel.query_one('#mem-new-body', TextArea).load_text('Fits at 80x24.')
            assert await pilot.click('#mem-create-btn') is True
            await pilot.pause()
            assert any(r['note']['title'] == 'Small viewport note' for r in mem.list_notes(project, status_filter='active', storage_dir=storage))

            await pilot.click('#--content-tab-mem-tab-consolidate')
            await pilot.pause()
            assert await pilot.click('#mem-cons-plan') is True
            await pilot.pause()
            assert panel._current_consolidation is not None

    asyncio.run(exercise())


def test_memory_panel_stops_widget_events_and_no_spurious_mount_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, storage = _setup_workspace(tmp_path, monkeypatch)
    mem.configure(project, enabled=True, require_review_before_projection=False, storage_dir=storage)
    ag = mem.create_note(
        project,
        title='Bubble check note',
        body='Must never bubble Button.Pressed to WorkConsole.',
        origin_kind='agent_note',
        session_id='sess-bubble-1',
        cited_paths=['relay/engine.py'],
        storage_dir=storage,
    )['note']

    leaked: list[str] = []

    class StrictParentApp(App):
        def on_mount(self) -> None:
            self.push_screen(MemoryPanel(project, storage_dir=storage))

        def on_button_pressed(self, event: Button.Pressed) -> None:
            leaked.append(f'button:{event.button.id}')

        def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
            leaked.append(f'checkbox:{event.checkbox.id}')

        def on_select_changed(self, event) -> None:
            leaked.append(f'select:{event.select.id}')

        def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
            leaked.append(f'option:{event.option_list.id}')

    async def exercise() -> None:
        app = StrictParentApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.pause()
            panel = app.screen
            assert isinstance(panel, MemoryPanel)
            # Initial mount with enabled=True must NOT trigger spurious status or leak Checkbox.Changed.
            assert str(panel.query_one('#mem-status', Static).render()) == ''
            assert leaked == []

            panel.query_one('#mem-approve', Button).press()
            await pilot.pause()
            assert mem.inspect_note(project, ag['note_id'], storage_dir=storage)['note']['review_state'] == 'reviewed'

            panel.query_one('#mem-require-review', Checkbox).toggle()
            await pilot.pause()
            assert mem.get_config(project, storage_dir=storage)['require_review_before_projection'] is True

            assert leaked == [], f'MemoryPanel leaked events to parent App: {leaked}'

    asyncio.run(exercise())
