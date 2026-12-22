"""One assistant conversation, even if its driver vanished before the final checkpoint."""
import asyncio

import pytest
from textual.widgets import Select, TextArea

from compute_plane.native_journal import custody_lock, save_json
from relay import console_demand, console_recovery, native_agent, relay_mesh, web_turns
from relay.native_console import WorkConsole
from test_console_demand import Backend
from test_console_recovery import IDENTITY, request


@pytest.fixture
def lost(tmp_path, monkeypatch):
    root = tmp_path/'project'
    root.mkdir()
    control = root.parent/'control'
    control.mkdir()
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', control)
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(root.parent/'state'))
    session = native_agent.session_root()/('b'*32)
    session.mkdir(parents=True)
    (session/'writer.lock').touch()
    result = dict(invocation_id=IDENTITY, session_id='fixture', session=str(session),
                  status='PROPOSED', output='The project has a calendar.')
    save_json(session/'native-agent.json', dict(schema='tare.tools/native-agent/2', session_id='fixture',
        config={'repositories': {'one': str(root)}}, invocations=[dict(id=IDENTITY, status='PROPOSED', ended_at=1)]))
    save_json(session/'outcome.json', result)
    value = request(root, session)
    snapshot = dict(value['snapshot'], interface_mode='assistant', assistant_session=str(session),
                    assistant_history=['You: Inspect the project'])
    saved = console_demand.save(None, 0, root, control, 'execution_requested', snapshot,
                                value['events'][0]['detail'])
    return root, session, saved, result


@pytest.mark.parametrize('kind', ['draft_saved', 'execution_unobserved', 'session_recovery_checked'])
def test_later_events_never_clear_an_uncertain_turn(lost, kind):
    root, session, saved, *_ = lost
    (session/'outcome.json').write_bytes(b'{')
    host = web_turns.Conversations([root])
    identity = saved['id']
    console_demand.save(identity, 1, root, relay_mesh.RELAY_ROOT, kind, saved['snapshot'], {})
    view = host.view(root, identity)
    assert view['pending'] and view['continuity'] == 'UNKNOWN'
    assert len(view['messages']) == 1
    with pytest.raises(ValueError, match='Unfinished'):
        host.start(root, dict(id=identity, revision=2, prompt='Go ahead.', request='c'*32))
    assert host.view(root, identity)['revision'] == 2


@pytest.mark.parametrize('fault', ['session', 'invocation', 'project', 'terminal', 'newer', 'outside', 'interrupted'])
def test_web_recovery_refuses_unbound_or_terminal_only_results(lost, fault, monkeypatch):
    root, session, saved, *_ = lost
    snap = saved['snapshot']
    state = native_agent.read_json(session/'native-agent.json', 1024*1024)
    if fault == 'session':
        snap['assistant_session'] = str(session.parent/('d'*32))
    elif fault == 'invocation':
        state['invocations'][-1]['id'] = 'f'*32
    elif fault == 'project':
        state['config']['repositories']['other'] = str(root.parent)
    elif fault == 'terminal':
        state['config']['terminal'] = True
    elif fault == 'newer':
        state['invocations'].append({'id': 'e'*32})
    elif fault == 'interrupted':
        state['invocations'][-1].pop('ended_at')
    else:
        monkeypatch.setattr(native_agent, 'SESSION_ROOT', root.parent/'other')
    save_json(session/'native-agent.json', state)
    console_demand.save(saved['id'], 1, root, relay_mesh.RELAY_ROOT, 'draft_saved', snap)
    view = web_turns.Conversations([root]).view(root, saved['id'])
    assert view['pending'] and view['continuity'] == 'UNKNOWN' and len(view['messages']) == 1


def test_recheck_before_sending_uses_current_receipts_and_revision(lost):
    root, session, saved, _ = lost
    host = web_turns.Conversations([root])
    identity = saved['id']
    data = dict(id=identity, revision=1, request='e'*32, prompt='Update it.')
    assert host.view(root, identity)['continuity'] == 'RECOVERED'
    with custody_lock(session), pytest.raises(ValueError, match='Unfinished'):
        host.start(root, data)
    (session/'outcome.json').write_bytes(b'{}')
    with pytest.raises(ValueError, match='Unfinished'):
        host.start(root, data)
    console_demand.save(identity, 1, root, relay_mesh.RELAY_ROOT, 'draft_saved', saved['snapshot'])
    with pytest.raises(ValueError, match='changed'):
        host.start(root, data)
    assert host.view(root, identity)['revision'] == 2


def test_open_from_web_then_terminal_recovers_once_without_replay_or_lost_draft(lost):
    root, session, saved, result = lost
    identity = saved['id']
    snap = saved['snapshot']
    snap['selection'].update(mode='assistant', prompt='Unsent follow-up')
    console_demand.save(identity, 1, root, relay_mesh.RELAY_ROOT, 'draft_saved', snap)
    host = web_turns.Conversations([root])
    for directory in (session, console_demand.path(identity).parent):
        with custody_lock(directory):
            view = host.view(root, identity)
            assert view['pending'] and view['continuity'] == 'BUSY'
            assert len(view['messages']) == 1
    view = host.view(root, identity)
    assert not view['pending'] and view['continuity'] == 'RECOVERED'
    assert view['terminalDraft']
    assert view['messages'][-1]['text'] == result['output']
    assert host.view(root, identity) == view and view['revision'] == 2
    with pytest.raises(ValueError, match='draft'):
        host.start(root, dict(id=identity, revision=2, request='c'*32, prompt='Ignore draft.'))

    async def reopen():
        backend = Backend()
        app = WorkConsole(root, backend=backend, initial_mode='assistant')
        async with app.run_test(size=(140, 52)) as pilot:
            await pilot.pause()
            await app.list_demands().wait()
            app.query_one('#saved-demand', Select).value = identity
            app.open_demand()
            await app.workers.wait_for_complete()
            assert app.last_result['invocation_id'] == result['invocation_id']
            assert app.query_one('#prompt', TextArea).text == 'Unsent follow-up'
            assert app.assistant_history[-1]['body'] == result['output']
            await app.reconcile_demand().wait()
            assert app.demand_revision == 3 and not backend.calls
            assert console_recovery.pending(app.demand_state) is None

    asyncio.run(reopen())
    assert host.view(root, identity)['messages'] == view['messages']
