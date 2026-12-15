"""Manual outcomes remain local, optional and independent of model access."""
import asyncio

import pytest
from textual.widgets import Button, Select, TextArea

from relay import conversation_tasks, daily_use
from relay.console_workbench import OutcomePanel, WorkbenchPanel
from relay.native_console import WorkConsole
from test_native_console import FakeBackend


@pytest.fixture
def state(tmp_path, monkeypatch):
    storage = tmp_path / 'state'
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(storage))
    return storage / 'daily-use' / 'outcomes.json'


def test_opt_in_reports_do_not_store_paths_or_accept_free_text(tmp_path, state):
    a, b = tmp_path / 'project-private-one', tmp_path / 'project-private-two'
    assert daily_use.summary(a)['total'] == 0 and not state.exists()
    with pytest.raises(ValueError):
        daily_use.record(a, 'codex', 'a private prompt')
    daily_use.record(a, 'codex', 'bug')
    first = daily_use.summary(a)['last']['id']
    daily_use.record(b, 'tare', 'none')
    daily_use.record(a, 'agy', 'confusing')
    with pytest.raises(ValueError):
        daily_use.undo(a, first)
    with pytest.raises(ValueError):
        daily_use.undo(b, first)
    report = daily_use.summary(a)
    assert report['total'] == 3 and report['projects'] == 2
    assert report['reasons'] == {'bug': 1, 'confusing': 1}
    assert 'private' not in state.read_text(encoding='utf-8')
    daily_use.undo(a, report['last']['id'])
    assert daily_use.summary(b)['counts'] == {'codex': 1, 'tare': 1}


def test_switch_reasons_exclude_repairs_and_stops_and_follow_undo(tmp_path, state):
    a, b = tmp_path/'a', tmp_path/'b'
    daily_use.record(a, 'repair', 'bug')
    daily_use.record(a, 'stopped', 'limits')
    daily_use.record(a, 'tare', 'quality')
    daily_use.record(b, 'agy', 'review')
    daily_use.record(a, 'codex', 'review')
    daily_use.record(a, 'other', 'none')
    before = state.read_bytes()
    report = daily_use.summary(a)
    assert report['switch_reasons'] == {'review': 2, 'none': 1}
    assert report['reasons'] == {'bug': 1, 'limits': 1, 'quality': 1, 'review': 2}
    assert state.read_bytes() == before
    daily_use.undo(a, report['last']['id'])
    assert daily_use.summary(b)['switch_reasons'] == {'review': 2}


def test_corrupt_reports_are_preserved(tmp_path, state):
    state.parent.mkdir(parents=True)
    state.write_bytes(b'{')
    with pytest.raises(ValueError):
        daily_use.record(tmp_path, 'tare', 'none')
    assert state.read_bytes() == b'{'


def test_outcome_before_session_and_after_failed_review(tmp_path, state):
    async def scenario():
        root = tmp_path / 'project'
        root.mkdir()
        app = WorkConsole(root, backend=FakeBackend(), initial_mode='assistant', discover_clis=False)
        async with app.run_test(size=(90, 26)) as pilot:
            await app.workers.wait_for_complete()
            prompt = app.query_one('#prompt', TextArea)
            prompt.load_text('/outcome')
            app.execute(False)
            await pilot.pause()
            assert isinstance(app.screen, OutcomePanel) and not state.exists()
            assert app.screen.query_one('#outcome-save', Button).disabled
            await pilot.press('escape')
            assert not state.exists()
            prompt.load_text('/outcome')
            app.execute(False)
            await pilot.pause()
            app.screen.query_one('#outcome-choice', Select).value = 'agy'
            app.screen.query_one('#outcome-reason', Select).value = 'bug'
            await pilot.pause()
            await pilot.click('#outcome-save')
            await pilot.pause()
            assert daily_use.summary(root)['counts'] == {'agy': 1}
            assert not app.assistant_session
            session = tmp_path / 'conversation'
            session.mkdir()
            value = conversation_tasks.load(session)
            value.update(current='one', tasks=[{'id': 'one', 'delivery': {'candidate': {'patch': 'retained'},
                'audit': {'verdict': 'REVISE'}}}])
            conversation_tasks.save(session, value)
            app.assistant_session = str(session)
            prompt.load_text('/tasks')
            app.execute(False)
            await pilot.pause()
            assert isinstance(app.screen, WorkbenchPanel)
            assert 'requires changes' in app.screen.query_one('#workbench-preview', TextArea).text
            await pilot.click('#workbench-outcome')
            await pilot.pause()
            assert isinstance(app.screen, OutcomePanel)
            totals = app.screen.query_one('#daily-outcome-summary')
            assert 'Switch reasons · Bug or crash 1' in str(totals.render())
            assert totals.region.height >= 5
            await pilot.click('#outcome-undo')
            await pilot.pause()
            assert daily_use.summary(root)['total'] == 0
            assert not app.backend.launches
    asyncio.run(scenario())
