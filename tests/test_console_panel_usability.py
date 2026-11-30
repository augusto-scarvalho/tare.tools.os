"""Regression tests for SupportPanel keyboard scrolling, compact layout, /storage, /routes matrix and /help."""
import asyncio

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from relay import console_entry, model_choices, turn_engine
from relay.console_output import SelectableMessage
from relay.console_route_matrix import Matrix, RouteMatrix
from relay.console_routes import RoutesPanel
from relay.console_storage import StoragePanel
from relay.native_console import WorkConsole
from test_native_console import FakeBackend


async def _settle(pilot, rounds=3):
    for _ in range(rounds):
        await pilot.pause()


@pytest.mark.parametrize('command,scroll_id,size', [
    ('/routes', '#routes-scroll', (80, 24)),
    ('/delegation', '#delegation-scroll', (80, 24)),
    ('/setup', None, (80, 24)),
    ('/quota', '#quota-scroll', (80, 14)),
])
def test_support_panel_pagedown_and_pageup_scroll_active_container(tmp_path, command, scroll_id, size):
    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command(command, '')
            await _settle(pilot)
            panel = app.screen
            scroll = (panel.query_one(scroll_id, VerticalScroll) if scroll_id
                      else panel._active_scroll_container())
            assert scroll is not None and scroll.max_scroll_y > 0
            assert scroll.scroll_offset.y == 0
            await pilot.press('pagedown')
            await _settle(pilot)
            assert scroll.scroll_offset.y > 0
            scrolled = scroll.scroll_offset.y
            await pilot.press('pageup')
            await _settle(pilot)
            assert scroll.scroll_offset.y < scrolled
            await pilot.press('escape')
            await _settle(pilot)
    asyncio.run(scenario())


def test_support_panel_pagedown_does_not_hijack_focused_textarea(tmp_path):
    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(120, 32)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/routes', '')
            await _settle(pilot)
            panel = app.screen
            scroll = panel.query_one('#routes-scroll', VerticalScroll)
            editor = panel.query_one('#routes-implementer', TextArea)
            editor.load_text('\n'.join(f'line-{i}' for i in range(25)))
            scroll.scroll_to_widget(editor, animate=False)
            await _settle(pilot)
            editor.focus()
            editor.move_cursor((24, 0))
            await _settle(pilot, rounds=5)
            assert panel.focused is editor
            before_y = scroll.scroll_offset.y
            before_row = editor.cursor_location[0]
            assert before_row == 24
            await pilot.press('pageup')
            await _settle(pilot, rounds=5)
            assert scroll.scroll_offset.y == before_y
            assert editor.cursor_location[0] < before_row
    asyncio.run(scenario())


@pytest.mark.parametrize('size', [(80, 24), (150, 52)])
def test_storage_panel_shows_labeled_days_input_at_compact_and_wide_sizes(tmp_path, size, monkeypatch):
    from relay import storage
    monkeypatch.setattr(storage, 'scan', lambda *a, **k: {'rows': [], 'volumes': {}})

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/storage', '')
            await _settle(pilot)
            panel = app.screen
            assert isinstance(panel, StoragePanel)
            label = panel.query_one('#storage-days-label', Static)
            days = panel.query_one('#storage-days', Input)
            assert 'days' in str(label.render()).lower()
            assert panel.region.contains_region(label.region)
            assert panel.region.contains_region(days.region)
            assert days.region.width >= 6
            await pilot.press('escape')
            await _settle(pilot)
    asyncio.run(scenario())


@pytest.mark.parametrize('size', [(80, 24), (100, 30), (150, 52)])
def test_route_matrix_keeps_table_and_actions_visible_with_warnings(tmp_path, size):
    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/routes', '')
            await _settle(pilot)
            panel = app.screen
            assert isinstance(panel, RoutesPanel)
            matrix = panel.query_one(RouteMatrix)
            # Switch to Models per role tab and populate many warnings + orphan entries.
            panel.query_one('#routes-tabs').active = 'routes-matrix'
            await _settle(pilot, rounds=5)
            await app.workers.wait_for_complete()
            extra_label = matrix.query_one('#matrix-extra-label', Static)
            extra_label.update('\n'.join(f'routing_profile.off.coordinator: warning-{i}' for i in range(10)))
            extra_label.display = True
            extra_list = matrix.query_one('#matrix-extra', OptionList)
            extra_list.clear_options()
            extra_list.add_options([f'off  orphan-{i}' for i in range(6)])
            extra_list.display = True
            await _settle(pilot, rounds=4)
            table = matrix.query_one('#matrix-table', Matrix)
            save_btn = matrix.query_one('#matrix-save', Button)
            assert table.region.height >= 5, f'table crushed to height {table.region.height}'
            assert panel.region.contains_region(table.region)
            assert panel.region.contains_region(save_btn.region), 'Save button pushed off screen'
            await pilot.press('escape')
            await _settle(pilot)
    asyncio.run(scenario())


def test_help_renders_literally_preserving_newlines_and_command_underscores(tmp_path, monkeypatch):
    monkeypatch.setattr(model_choices, 'help_summary',
                        lambda: 'Line one summary.\nCopy for auditor: tare console ./project --auditor local@low')

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            prompt = app.query_one('#prompt', TextArea)
            prompt.load_text('/help')
            app.begin_entry()
            await _settle(pilot)
            messages = list(app.query(SelectableMessage))
            assert messages, '/help must render as a literal SelectableMessage (owner-report)'
            rendered = str(messages[-1].render())
            assert 'Line one summary.\nCopy for auditor:' in rendered
            assert '\n\n' in console_entry.help_text()
            assert '/retry_delivery' in rendered and '/repair_plan' in rendered
    asyncio.run(scenario())


def test_compact_composer_hint_survives_opening_and_closing_modal_at_80x24(tmp_path):
    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await _settle(pilot)
            assert app.is_compact()
            hint_before = str(app.query_one('#composer-hint', Static).render())
            assert 'Shift+Enter newline' in hint_before and 'Ctrl+J' not in hint_before
            assert app.dispatch_conversation_command('/delivery', '')
            await _settle(pilot)
            # Even while a ModalScreen is active, update_composer_hint keeps compact formatting.
            app.update_composer_hint()
            await pilot.press('escape')
            await _settle(pilot)
            hint_after = str(app.query_one('#composer-hint', Static).render())
            assert 'Shift+Enter newline' in hint_after and 'Ctrl+J' not in hint_after
    asyncio.run(scenario())


def test_routes_panel_saves_and_resets_role_classes_and_effort_ceilings(tmp_path):
    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(130, 44)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/routes', '')
            await _settle(pilot)
            panel = app.screen
            panel.query_one('#routes-wanted-planner', Select).value = 'middling'
            panel.query_one('#routes-ceiling-ordinary', Select).value = 'medium'
            panel.query_one('#routes-ceiling-critical', Select).value = 'high'
            await pilot.click('#routes-save')
            await _settle(pilot)
            saved = turn_engine.policy()
            assert saved['wanted']['planner'] == 'middling'
            assert saved['effort_ceiling']['ordinary'] == 'medium'
            assert saved['effort_ceiling']['critical'] == 'high'
            await pilot.click('#routes-default')
            await _settle(pilot)
            assert not turn_engine.policy_path().exists()
            assert panel.query_one('#routes-wanted-planner', Select).value == 'frontier'
            assert panel.query_one('#routes-ceiling-ordinary', Select).value == 'high'
            assert panel.query_one('#routes-ceiling-critical', Select).value == 'xhigh'
    asyncio.run(scenario())
