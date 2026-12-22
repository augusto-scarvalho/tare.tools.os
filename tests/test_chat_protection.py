"""Failover requires an idle confirmed copy, an independent outage check and exclusive ownership."""
import asyncio
from types import SimpleNamespace

import pytest
from compute_plane.native_journal import custody_lock, save_json
from relay import (chat_handoff, chat_protection as protection, handoff_git,
                   native_agent, native_messages, web_handoff, web_nodes, web_projects, web_recovery)
from test_chat_handoff import hosts
from test_handoff_git import pair
from test_web_console import READ, WRITE, request
from test_web_turns import until

PRIMARY, BACKUP, WITNESS = [n+'.example.ts.net' for n in ('desktop', 'office', 'studio')]
pytestmark = pytest.mark.timeout(100)


def machine(name, console=None):
    return SimpleNamespace(domain=name, console=console, offers={}, absent={},
        nodes=[v.split('.')[0] for v in (PRIMARY, BACKUP, WITNESS) if v != name])


def test_recovery_routes_use_full_web_authentication():
    for kind in web_recovery.ACTIONS:
        for headers in [READ, WRITE[:-1], WRITE+[WRITE[-1]]]:
            assert request('/action', headers, dict(action=kind))[0] == 403
    assert request('/recoveries', READ[:-1])[0] == 403
    assert request('/recovery-token', READ[:-1])[0] == 403


@pytest.fixture
def network(monkeypatch):
    down = set()

    def directory(names, host):
        return [dict(name=n, status='offline') if (host, n) in down
                else dict(name=n, status='ready', url='https://'+n+'.example.ts.net/') for n in names]

    monkeypatch.setattr(web_nodes, 'directory', directory)
    return down


async def continue_in_f1(root, identity):
    from textual.widgets import TextArea
    from relay.native_console import WorkConsole
    from relay.console_backend import Backend
    from test_console_demand import open_saved
    app = WorkConsole(root, backend=Backend(), initial_mode='assistant', storage_preferred=root.parent.parent/'state')
    async with app.run_test(size=(132, 48)) as pilot:
        await app.workers.wait_for_complete()
        await open_saved(app, identity)
        await app.workers.wait_for_complete()
        app.query_one('#prompt', TextArea).load_text('Show by week')
        app.execute(False)
        for _ in range(250):
            await pilot.pause(.08)
            if not app.busy:
                break
        assert not app.busy and app.demand_revision >= 4


@pytest.mark.parametrize('terminal', [False, True])
def test_two_turns_then_takeover_and_returning_owner_is_fenced(hosts, network, monkeypatch, terminal):
    root, target, first, remote, identity, calls = hosts
    original = machine(PRIMARY, first)
    with remote() as second:
        standby = machine(BACKUP, second)
    witness = machine(WITNESS)
    lost = []

    def route(peer, data):
        if peer == PRIMARY:
            return web_handoff.action(original, data)
        if peer == WITNESS:
            return web_recovery.action(witness, data)
        assert peer == BACKUP
        with remote():
            result = web_recovery.action(standby, data)
        if lost and data['action'] == 'replica-push':
            lost.pop()
            raise TimeoutError('lost reply')
        return result

    monkeypatch.setattr(web_handoff, 'request', route)
    (root/'logo.png').write_bytes(b'image')
    (root/'.env').write_text('local')
    data = dict(action='protect', project=web_projects.key(root), id=identity, revision=2,
                destination=BACKUP, target=web_projects.key(target), witness=WITNESS, include=['logo.png'])
    data['fingerprint'] = chat_handoff.preview(root, data)['fingerprint']
    with pytest.raises(ValueError):
        web_recovery.action(original, dict(data, witness=BACKUP))
    policy = web_recovery.action(original, data)
    assert policy['phase'] == 'ready' and 'key' not in policy
    with pytest.raises(ValueError):
        chat_handoff.preview(root, data)
    session = protection.owner(identity)['session']
    with pytest.raises(ValueError, match='protected'):
        native_agent.run_session(None, None, session, resume=True)
    with pytest.raises(ValueError, match='protected'):
        native_messages.enqueue(session, 'Queue it')
    assert len(calls) == 1
    (root/'src/index.html').write_text('Updated inventory')
    (root/'private.txt').write_text('new and unselected')
    if terminal:
        asyncio.run(continue_in_f1(root, identity))
    else:
        first.start(root, dict(request='b'*32, id=identity, revision=2, prompt='Show by week'))
        until(lambda: not first.active)
    revision = first.view(root, identity)['revision']
    assert len(calls) == 2
    lost.append(True)
    with pytest.raises(TimeoutError):
        web_recovery.replicate(original, protection.owner(identity))
    assert protection.owner(identity)['phase'] == 'busy'
    web_recovery.maintain(original)
    assert protection.owner(identity)['phase'] == 'ready'
    with remote():
        slot = protection.record('copies', policy['pair'])
        assert web_recovery.copies(standby)[0]['omitted'] == 2
        network.add((BACKUP, 'desktop'))
        web_recovery.recover(standby, slot, 0)
        web_recovery.recover(standby, slot, 60)
        assert not (target.parent/'_worktrees').exists()  # Independent witness still sees the owner.
        network.add((WITNESS, 'desktop'))
        web_recovery.recover(standby, slot, 61)
        web_recovery.recover(standby, slot, 122)
        opened = web_recovery.copies(standby)[0]['opened']
        dest = second.root(opened['project'])
        assert (dest/'src/index.html').read_text() == 'Updated inventory'
        assert (dest/'logo.png').read_bytes() == b'image'
        assert not (dest/'.env').exists() and not (dest/'private.txt').exists()
        assert any(
            m.get('text') == 'Show by week' for m in second.view(dest, opened['id'])['messages'])
        web_recovery.recover(standby, slot, 180)
        assert web_recovery.copies(standby)[0]['opened'] == opened
    network.clear()
    with pytest.raises(ValueError, match='Read-only'):
        first.start(root, dict(request='c'*32, id=identity, revision=revision, prompt='Retry'))
    with pytest.raises(ValueError, match='ownership'):
        web_recovery.action(original, dict(data, action='unprotect', pair=policy['pair'], revision=revision))
    assert len(calls) == 2


@pytest.fixture
def saved(pair):
    root, target, picker = pair
    console = SimpleNamespace(root=lambda _: target, picker=picker)
    backup = machine(BACKUP, console)
    packet, *_ = handoff_git.collect(root, [])
    packet.update(context=dict(messages=[dict(role='user', text='Build inventory')], checks=[]))
    row = dict(sender=PRIMARY, to=BACKUP, witness=WITNESS, packet=packet, target='project', omitted=0,
               key='d'*64, pair='a'*32, turn='b'*32, previous=None)
    row['stamp'] = protection.stamp(row, row['turn'], packet)
    reply = protection.store(console, row)
    assert reply['phase'] == 'ready' and 'key' not in reply and 'packet' not in reply
    data = dict(pair=row['pair'], key=row['key'], operation='reserve', turn='e'*32, stamp=row['stamp'])
    return backup, protection.record('copies', row['pair']), row, data, target


def test_status_reads_last_committed_copy_without_competing_for_the_writer(saved):
    backup, path, row, data, target = saved
    query = dict(data, operation='status')
    with custody_lock(path.parent):
        assert protection.control(query, BACKUP)['phase'] == 'ready'
        with pytest.raises(ValueError, match='Invalid protection'):
            protection.control(dict(query, key='1'*64), BACKUP)
        with pytest.raises(ValueError):
            protection.control(data, BACKUP)
    missing = '4'*32
    with pytest.raises(ValueError, match='Missing standby'):
        protection.control(dict(query, pair=missing), BACKUP)
    assert not protection.record('copies', missing).parent.exists()


def test_unfinished_turn_is_never_replayed_after_partition_or_restart(saved, network, monkeypatch):
    backup, path, row, data, target = saved
    with pytest.raises(ValueError):
        protection.control(dict(data, key='f'*64), BACKUP)
    assert protection.control(data, BACKUP)['phase'] == 'busy'
    edit = target.parent/'dashboard/old.txt'
    edit.write_text('Unconfirmed change')
    monkeypatch.setattr(chat_handoff, 'receive', lambda *_: pytest.fail('Attempted takeover'))
    monkeypatch.setattr(web_handoff, 'request', lambda *_: pytest.fail('Requested a vote'))
    network.update([(BACKUP, 'desktop'), (WITNESS, 'desktop')])
    for host in [backup, machine(BACKUP, backup.console)]:
        web_recovery.recover(host, path, 0)
        web_recovery.recover(host, path, 100000)
        assert web_recovery.copies(host)[0]['phase'] == 'busy'
    assert edit.read_text() == 'Unconfirmed change'
    assert protection.control(dict(data, operation='status'), BACKUP)['pending'] == data['turn']
    with pytest.raises(ValueError):
        protection.control(data, BACKUP)
    with pytest.raises(ValueError):
        protection.store(backup.console, row)  # A delayed previous upload cannot clear the pending turn.


def test_reservation_during_outage_vote_wins_and_retirement_is_permanent(saved, network, monkeypatch):
    backup, path, row, data, target = saved
    network.add((BACKUP, 'desktop'))

    def concurrent(*args):
        protection.control(data, BACKUP)
        return {'absent': True}

    monkeypatch.setattr(web_handoff, 'request', concurrent)
    web_recovery.recover(backup, path, 0)
    web_recovery.recover(backup, path, 60)
    assert not (target.parent/'_worktrees').exists()
    assert protection.control(dict(data, operation='retire'), BACKUP)['phase'] == 'retired'
    assert web_recovery.copies(backup) == []
    with pytest.raises(ValueError):
        protection.store(backup.console, row)
    with pytest.raises(ValueError):
        protection.control(data, BACKUP)


def test_no_activation_if_copy_changes_or_checkout_is_dirty(saved, network, monkeypatch):
    backup, path, row, data, target = saved
    monkeypatch.setattr(web_handoff, 'request', lambda *_: {'absent': True})
    network.add((BACKUP, 'desktop'))
    web_recovery.recover(backup, path, 0)
    (target/'old.txt').write_text('local')
    with pytest.raises(ValueError, match='clean'):
        web_recovery.recover(backup, path, 60)
    assert (target/'old.txt').read_text() == 'local'
    current = native_agent.read_json(path)
    current['packet']['context']['messages'][0]['text'] = 'Changed'
    save_json(path, current)
    with pytest.raises(ValueError, match='changed'):
        web_recovery.recover(backup, path, 80)
    assert not (target.parent/'_worktrees').exists()
