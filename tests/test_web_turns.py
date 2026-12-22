import asyncio
import base64
import json
import os
from pathlib import Path
import threading
import time

import pytest
from textual.widgets import Select, TextArea

from relay import console_demand, conversation_permissions, relay_mesh, web_turns
from relay.native_console import WorkConsole


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path/'project'
    root.mkdir()
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path/'state'))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', tmp_path/'control')
    calls, gate = [], threading.Event()

    class Child:
        returncode = 0

        async def communicate(self):
            assert await asyncio.to_thread(gate.wait, 8)
            return b'{"status":"PROPOSED","output":"Done!"}', b''

    async def launch(self, args, project):
        session = Path(args[args.index('--session')+1])
        session.mkdir(parents=True, exist_ok=True)
        (session/'native-agent.json').write_text(json.dumps({
            'config': {'repositories': {'app': str(project)}}, 'attachments_enabled': True}))
        calls.append(args)
        return Child()

    monkeypatch.setattr(web_turns.Backend, 'launch', launch)
    host = web_turns.Conversations([root])
    try:
        yield host, root, calls, gate
    finally:
        gate.set()
        until(lambda: not host.active)


def until(predicate):
    deadline = time.monotonic()+10
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.02)


FIRST = dict(request='a'*32, revision=0, prompt='Make a calendar')


def test_detached_turn_one_writer_retry_and_terminal_reopen(host):
    server, root, calls, gate = host
    receipt = server.start(root, FIRST)
    identity = receipt['id']
    until(lambda: calls)
    assert server.start(root, FIRST) == receipt
    turn = server.active[root]
    turn.event(dict(channel='text', purpose='summary', text='private'))
    assert server.live(root)['preview'] == ''
    turn.event(dict(channel='text', text='Working'))
    assert server.live(root)['preview'] == 'Working'
    assert server.listing(root)['rows'][0]['id'] == identity
    assert server.view(root, identity)['pending']
    with pytest.raises(ValueError, match='active_writer'):
        console_demand.save(identity, 1, root, relay_mesh.RELAY_ROOT, 'draft_saved', turn.value['snapshot'])
    with pytest.raises(ValueError):
        server.start(root, dict(FIRST, request='b'*32))
    gate.set()
    until(lambda: not server.active)
    assert server.view(root, identity)['messages'][-1]['text'] == 'Done!'
    assert server.start(root, FIRST) == receipt and len(calls) == 1
    assert '--invocation-id' in calls[0] and '--conversation' in calls[0] and '--terminal' not in calls[0]

    class Offline:
        def catalog(self, root):
            return {'models': [{'deployment': 'tare-auto', 'model': 'Auto'}],
                    'sessions': [], 'works': [], 'errors': []}

    async def reopen():
        app = WorkConsole(root, backend=Offline(), initial_mode='assistant')
        async with app.run_test(size=(140, 52)):
            await app.list_demands().wait()
            app.query_one('#saved-demand', Select).value = identity
            app.open_demand()
            assert app.assistant_session == str(turn.session)
            assert app.assistant_history[-1]['body'] == 'Done!'

    asyncio.run(reopen())
    restarted = web_turns.Conversations([root])
    send = dict(id=identity, request='c'*32, revision=2, prompt='Add a week view')
    restarted.start(root, send)
    until(lambda: not restarted.active)
    assert '--resume' in calls[1] and '--follow-up' in calls[1] and str(turn.session) in calls[1]
    assert restarted.start(root, send) == receipt
    with pytest.raises(ValueError):
        restarted.start(root, dict(send, request='d'*32))
    restarted.start(root, dict(send, revision=4, request='e'*32, prompt='', action='resume'))
    until(lambda: not restarted.active)
    assert '--resume-interrupted-model' in calls[2] and '--follow-up' not in calls[2]


def test_f1_follows_active_web_turn_without_overwriting_the_composer(host):
    from test_console_demand import Backend, open_saved
    server, root, calls, gate = host
    identity = server.start(root, FIRST)['id']
    until(lambda: calls)

    async def follow():
        backend = Backend()
        app = WorkConsole(root, backend=backend, initial_mode='assistant')
        async with app.run_test(size=(140, 52)) as pilot:
            await app.workers.wait_for_complete()
            await open_saved(app, identity)
            await app.workers.wait_for_complete()
            assert app.demand_revision == 1 and 'Running on Web' in str(app.query_one('#status').render())
            prompt = app.query_one('#prompt', TextArea)
            prompt.load_text('Add a week view')
            gate.set()
            deadline = time.monotonic()+5
            while app.demand_revision == 1 and time.monotonic() < deadline:
                await pilot.pause(.05)
            assert app.demand_revision == 2 and app.assistant_history[-1]['body'] == 'Done!'
            assert prompt.text == 'Add a week view' and not backend.calls
            assert app.last_result['status'] == 'PROPOSED'

    asyncio.run(follow())
    assert len(calls) == 1 and server.view(root, identity)['revision'] == 2


def test_scoped_approval_and_stale_question(host):
    server, root, calls, gate = host
    identity = server.start(root, FIRST)['id']
    until(lambda: calls)
    turn = server.active[root]
    directory = turn.session/'execution-permission'
    directory.mkdir()
    question = dict(schema=conversation_permissions.SCHEMA, status='WAITING', project=str(root),
                    session=turn.session.name, effect='a', task='1', plan='b', paths=['main.py'],
                    checks={}, tests=[], objective='Update')
    question['id'] = conversation_permissions.identity(question)
    (directory/'request.json').write_text(json.dumps(question))
    assert server.live(root)['question']['paths'] == ['main.py']
    answer = dict(id=identity, invocation=turn.invocation, action='answer', question=question['id'], choice='once')
    for invalid in (dict(choice='project'), dict(question='old'), dict(invocation='other')):
        with pytest.raises(ValueError):
            server.control(root, {**answer, **invalid})
    server.control(root, answer)
    assert json.loads((directory/'answer.json').read_text())['choice'] == 'once'
    with pytest.raises(ValueError):
        server.control(root, answer)


def test_no_arbitrary_paths_or_raw_commands(host, tmp_path):
    server, root, calls, gate = host
    for data in [dict(prompt='/recheck'), dict(model='../../evil'), dict(id='../bad'),
                 dict(files=[dict(name='../out', data='QQ==')])]:
        with pytest.raises(ValueError):
            server.start(root, dict(FIRST, **data))
    assert not calls
    with pytest.raises(KeyError):
        server.root(str(tmp_path))
    identity = server.start(root, dict(FIRST, files=[dict(name='note.txt', data='SGVsbG8=')]))['id']
    until(lambda: calls)
    assert '--attachment-input' in calls[0]
    with pytest.raises(ValueError):
        server.view(tmp_path, identity)


@pytest.mark.parametrize('name,content', [
    ('invoice.pdf', b'%PDF-1.7'), ('sheet.xlsx', b'PK\x03\x04'), ('clip.wav', b'RIFF\x00\x00'),
    ('clip.mp4', b'\0\0\0\x18ftyp'), ('broken.png', b'\x89PNG\r\n\x1a\n'),
])
def test_bad_upload_names_the_file_and_permits_retry_without_starting_a_turn(host, name, content):
    server, root, calls, gate = host
    with pytest.raises(ValueError, match=name):
        server.start(root, dict(FIRST, files=[dict(name=name, data=base64.b64encode(content).decode())]))
    assert not server.active and not calls
    server.start(root, dict(FIRST, files=[dict(name='order.csv', data='SGVsbG8=')]))
    until(lambda: calls)
    gate.set()


def test_web_host_checks_combined_upload_budget_before_writing(host):
    server, root, calls, gate = host
    part = base64.b64encode(b'x' * (4 * 1024 * 1024 + 1)).decode()
    with pytest.raises(ValueError, match='8 MiB'):
        server.start(root, dict(FIRST, files=[dict(name=f'{i}.txt', data=part) for i in range(2)]))
    assert not server.active and not calls


def test_project_references_reach_the_agent_once_and_keep_reopened_session_clean(host):
    server, root, calls, gate = host
    (root/'notes.txt').write_text('context')
    with pytest.raises(ValueError):
        server.start(root, dict(FIRST, context=[['..', 'notes.txt']]))
    assert not calls
    gate.set()
    result = server.start(root, dict(FIRST, context=[['notes.txt']]))
    until(lambda: not server.active)
    assert 'notes.txt' in calls[0][calls[0].index('--instruction')+1]
    snap = web_turns.conversation(root, result['id'])['snapshot']
    assert not snap['selection']['context_paths']
    assert 'Context: notes.txt' in snap['assistant_history'][0]
    server.start(root, dict(result, prompt='Summarize.', revision=2, request='e'*32))
    until(lambda: not server.active)
    assert calls[1][calls[1].index('--follow-up')+1] == 'Summarize.'


@pytest.mark.parametrize('lose_checkpoint', [False, True])
def test_real_agent_process_reuses_session_with_loopback_provider(tmp_path, monkeypatch, lose_checkpoint):
    import native_stream_fixture as wire
    from test_native_agent import deployment
    project = tmp_path/'workspace'
    project.mkdir()
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path/'state'))
    monkeypatch.setenv('TARE_LOCK_ROOT', str(tmp_path/'locks'))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', tmp_path/'control')
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1])
                       + os.pathsep + os.environ.get('PYTHONPATH', ''))
    host = web_turns.Conversations([project])
    with wire.serving(tool=True) as (url, requests, *_):
        profile = tmp_path/'profile.json'
        fixture = deployment(endpoint=url)
        fixture['native_profile']['context_window'] = 131072
        fixture['native_counter_protocol'] = 'utf8-envelope-estimate-v1'
        profile.write_text(json.dumps(fixture))
        select = web_turns.new_selection

        def local(*args):
            selected = select(*args)
            selected.profile = str(profile)
            return selected

        monkeypatch.setattr(web_turns, 'new_selection', local)
        if lose_checkpoint:
            # The child persisted the outcome but the UI never recorded its reply.
            finish = web_turns.Turn.finish

            def interrupted(turn, args):
                turn.checkpoint = lambda *args: None
                finish(turn, args)

            monkeypatch.setattr(web_turns.Turn, 'finish', interrupted)
        first = host.start(project, dict(FIRST, prompt='Give a greeting.'))
        until(lambda: not host.active)
        if lose_checkpoint:
            monkeypatch.setattr(web_turns.Turn, 'finish', finish)
            host = web_turns.Conversations([project])
        saved = host.view(project, first['id'])
        assert saved['status'] == 'PROPOSED', saved
        assert saved['revision'] == (1 if lose_checkpoint else 2)
        assert saved['messages'][-1]['text'] and len(requests) == 1
        follow = dict(**first, prompt='Repeat it.', request='e'*32, revision=saved['revision'])
        host.start(project, follow)
        until(lambda: not host.active)
        final = host.view(project, first['id'])
        assert final['status'] == 'PROPOSED' and final['revision'] == 4
        assert host.start(project, follow) == first
        assert [m['text'] for m in final['messages'] if m['kind'] == 'assistant'] == [
            saved['messages'][-1]['text'], final['messages'][-1]['text']]
        assert len(requests) == 2
