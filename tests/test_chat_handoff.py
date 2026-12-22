"""Two separate storage roots and a loopback model. A transfer never starts a model."""
from contextlib import contextmanager
import asyncio
import json
import os
from pathlib import Path

import pytest
from textual.widgets import TextArea
from compute_plane.native_journal import custody_lock
from relay import (chat_handoff, console_demand, native_agent, native_messages, relay_mesh,
                   web_projects, web_turns)
from test_handoff_git import pair
from test_native_agent import deployment
from test_console_demand import Backend, open_saved
from test_web_turns import FIRST, until
import native_stream_fixture as wire

# Each scenario launches a real agent and performs several local Git transactions.
pytestmark = pytest.mark.timeout(90)


@pytest.fixture
def hosts(pair, tmp_path, monkeypatch):
    source, target, _ = pair
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1])
                       + os.pathsep + os.environ.get('PYTHONPATH', ''))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', tmp_path/'control')
    monkeypatch.setenv('TARE_LOCK_ROOT', str(tmp_path/'locks'))
    with wire.serving(tool=True) as (url, calls, *_):
        profile = tmp_path/'fixture.json'
        model = deployment(endpoint=url)
        model['native_profile']['context_window'] = 131072
        model['native_counter_protocol'] = 'utf8-envelope-estimate-v1'
        profile.write_text(json.dumps(model))
        select = web_turns.new_selection

        def local(*args):
            selected = select(*args)
            selected.profile = str(profile)
            return selected

        monkeypatch.setattr(web_turns, 'new_selection', local)
        first = web_turns.Conversations([source], [source.parent])
        identity = first.start(source, FIRST)['id']
        until(lambda: not first.active)
        assert first.view(source, identity)['status'] == 'PROPOSED'
        with monkeypatch.context() as other:
            other.setenv('TARE_STORAGE_ROOT', str(tmp_path/'remote'))
            second = web_turns.Conversations([target], [target.parent])

        @contextmanager
        def remote():
            with monkeypatch.context() as other:
                other.setenv('TARE_STORAGE_ROOT', str(tmp_path/'remote'))
                yield second

        yield source, target, first, remote, identity, calls


def test_lost_acknowledgements_release_once_and_first_local_turn_reuses_history(hosts):
    source, target, first, remote, identity, calls = hosts
    (source/'src/index.html').write_bytes(b'Stock by week')
    (source/'logo.png').write_bytes(b'\x89PNG')
    request = dict(id=identity, revision=2, include=['logo.png'], target=web_projects.key(target))
    plan = chat_handoff.preview(source, request)
    request.update(fingerprint=plan['fingerprint'])
    phases = []
    failed = set()

    def deliver(offer):
        phases.append(offer['phase'])
        with remote() as second:
            response = chat_handoff.receive(second, 'one', 'two', offer)
            if offer['phase'] == 'stage':
                assert not console_demand.path(offer['transfer']).exists()
        if offer['phase'] not in failed:
            failed.add(offer['phase'])
            raise TimeoutError('lost acknowledgement')
        return response

    with pytest.raises(TimeoutError):
        chat_handoff.move(source, request, 'one', 'two', deliver)
    assert not first.view(source, identity)['moved']
    with pytest.raises(TimeoutError):
        chat_handoff.move(source, request, 'one', 'two', deliver)
    assert first.view(source, identity)['moved']['to'] == 'two'
    result = chat_handoff.move(source, request, 'one', 'two', deliver)
    assert phases == ['stage', 'stage', 'activate', 'activate']
    assert len(calls) == 1
    with pytest.raises(ValueError, match='Read-only'):
        first.start(source, dict(request='c'*32, revision=2, id=identity, prompt='Edit'))
    snap = web_turns.conversation(source, identity)['snapshot']
    with pytest.raises(ValueError, match='Read-only'):
        console_demand.save(identity, 2, source, relay_mesh.RELAY_ROOT, 'execution_requested', snap)
    with pytest.raises(ValueError, match='successor'):
        native_messages.enqueue(snap['assistant_session'], 'Edit')
    with pytest.raises(ValueError, match='successor'):
        native_agent.run_session(None, None, Path(snap['assistant_session']), resume=True)
    with remote() as second:
        dest = second.root(result['project'])
        assert (dest/'logo.png').read_bytes() == b'\x89PNG' and not (target/'logo.png').exists()
        view = second.view(dest, result['id'])
        assert view['revision'] == 1 and not view['session']
        assert view['messages'][0]['text'] == FIRST['prompt']
        assert len(second.listing(dest)['rows']) == 1

        async def reopen():
            from relay.native_console import WorkConsole
            app = WorkConsole(dest, backend=Backend(), initial_mode='assistant')
            async with app.run_test(size=(120, 42)):
                await app.workers.wait_for_complete()
                await open_saved(app, result['id'])
                await app.workers.wait_for_complete()
                assert app.assistant_history[0] == 'You: '+FIRST['prompt']
                assert app.assistant_history[-1]['body'] and not app.assistant_session
                assert not app.query_one('#prompt', TextArea).text and not app.backend.calls

        asyncio.run(reopen())
        second.start(dest, dict(id=result['id'], revision=1, prompt='Show next week', request='e'*32))
        until(lambda: not second.active)
        assert second.view(dest, result['id'])['status'] == 'PROPOSED'
        assert len(calls) == 2 and FIRST['prompt'] in json.dumps(calls[1]) and 'Show next week' in json.dumps(calls[1])
        assert str(source) not in str(web_turns.conversation(dest, result['id']))
    assert chat_handoff.move(source, request, 'one', 'two', deliver) == result


def test_busy_or_changed_chat_and_lost_release_never_dispatch(hosts):
    source, target, first, remote, identity, calls = hosts
    request = dict(id=identity, revision=2, include=[], target=web_projects.key(target))
    session = Path(web_turns.conversation(source, identity)['snapshot']['assistant_session'])
    for path in [session, console_demand.path(identity).parent]:
        with custody_lock(path), pytest.raises(ValueError, match='active_writer'):
            chat_handoff.preview(source, request)
    request['fingerprint'] = chat_handoff.preview(source, request)['fingerprint']
    (source/'old.txt').write_bytes(b'new')
    with pytest.raises(ValueError, match='changed'):
        chat_handoff.move(source, request, 'one', 'two', pytest.fail)
    request['fingerprint'] = chat_handoff.preview(source, request)['fingerprint']

    def deliver(offer):
        with remote() as second:
            if offer['phase'] == 'activate':
                raise TimeoutError()
            return chat_handoff.receive(second, 'one', 'two', offer)

    with pytest.raises(TimeoutError):
        chat_handoff.move(source, request, 'one', 'two', deliver)
    moved = first.view(source, identity)['moved']
    with remote():
        assert not console_demand.path(moved['transfer']).exists()
    assert len(calls) == 1


def test_required_new_file_must_be_selected_and_match_preview(hosts):
    source, target, _, _, identity, calls = hosts
    asset = source/'new.csv'
    asset.write_text('SKU,A')
    file = console_demand.path(identity)
    value = web_turns.conversation(source, identity)
    value['events'][0]['detail']['context_paths'] = ['new.csv']
    file.write_text(json.dumps(value))
    data = dict(id=identity, revision=2, include=[], target=web_projects.key(target))
    plan = chat_handoff.preview(source, data)
    assert plan['missing'] == ['new.csv']
    with pytest.raises(ValueError, match='referenced'):
        chat_handoff.move(source, dict(data, fingerprint=plan['fingerprint']), 'one', 'two', pytest.fail)
    data['include'] = ['new.csv']
    plan = chat_handoff.preview(source, data)
    assert not plan['missing']
    asset.write_text('SKU,B')
    with pytest.raises(ValueError, match='changed'):
        chat_handoff.move(source, dict(data, fingerprint=plan['fingerprint']), 'one', 'two', pytest.fail)
    assert len(calls) == 1
