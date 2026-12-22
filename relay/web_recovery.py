"""Opt-in replication and one-way takeover between three configured Web computers."""
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from compute_plane.native_journal import custody_lock, regular, save_json
from . import chat_handoff, chat_protection as protection, console_demand, handoff_git, relay_mesh
from . import web_handoff, web_nodes, web_projects
from .native_agent import read_json
from .native_installation import storage_root
from .web_turns import conversation, identifier

ACTIONS = ('protect', 'unprotect', 'replica-push', 'replica-control', 'confirm-outage')
HOLD_SECONDS = 30


def contact(policy, operation, **detail):
    # F1 uses the same private receiver even when the source browser has closed.
    host = SimpleNamespace(nodes=policy['nodes'], domain=policy['sender'])
    target = web_handoff.peer(host, policy['to'])
    return web_handoff.request(target, dict(action='replica-control', operation=operation,
                               pair=policy['pair'], key=policy['key'], **detail))


def upload(server, policy, turn, packet, omitted):
    target = web_handoff.peer(server, policy['to'])
    ticket = secrets.token_urlsafe(32)
    offer = {k: policy[k] for k in ('sender', 'to', 'target', 'pair', 'key', 'witness')}
    proof = protection.stamp(policy, turn, packet)
    offer.update(phase='replicate', turn=turn, stamp=proof, packet=packet,
                 previous=policy.get('stamp'), omitted=omitted)
    server.offers[ticket] = offer
    try:
        result = web_handoff.request(target, dict(action='replica-push', sender=server.domain, ticket=ticket))
    finally:
        server.offers.pop(ticket, None)
    if result.get('phase') != 'ready' or result.get('stamp') != proof or result.get('pair') != policy['pair']:
        raise ValueError('The standby did not confirm this copy.')
    protection.save_owner(policy, phase='ready', pending=None, stamp=proof, time=result['time'], omitted=omitted)


def enable(server, root, data):
    destination = web_handoff.peer(server, data['destination'])
    witness = web_handoff.peer(server, data['witness'])
    if len({urlsplit('https://'+v).hostname for v in (server.domain, destination, witness)}) != 3:
        raise ValueError('Choose three distinct computers.')
    if web_handoff.request(witness, dict(action='confirm-outage', sender=server.domain,
                                         standby=destination)) != {'absent': False}:
        raise ValueError('All three Web computers must be able to reach each other.')
    with chat_handoff.source(root, data['id'], data['revision']) as (value, session, state, binding, chat):
        packet, plan = chat_handoff.package(root, value, binding, chat, data['include'])
        if data['fingerprint'] != plan['fingerprint'] or plan['missing']:
            raise ValueError('Review the current chat and all required files before protecting it.')
        if protection.owner(value['id']):
            raise ValueError('Already protected.')
        policy = dict(identity=value['id'], session=str(session), root=str(root), project=web_projects.key(root),
                      pair=secrets.token_hex(16), key=secrets.token_hex(32), phase='setting-up',
                      sender=server.domain, nodes=list(server.nodes), to=destination, witness=witness,
                      target=data['target'], include=data['include'], base=packet['repo'])
        # Persist the fence before the first byte of the replica can leave this computer.
        protection.save_owner(policy)
        state['standby'] = policy['pair']
        save_json(session/'native-agent.json', state, max_bytes=1024*1024)
        try:
            upload(server, policy, state['invocations'][-1]['id'], packet,
                   plan['excluded']+len(plan['choices'])-len(policy['include']))
        except Exception:
            # A definite rejection (e.g. dirty checkout) should not lock the source.
            # A missing or ambiguous reply must leave the fence in place.
            if contact(policy, 'retire').get('phase') == 'retired':
                state.pop('standby')
                save_json(session/'native-agent.json', state, max_bytes=1024*1024)
                protection.save_owner(policy, phase='disabled')
            raise
        return protection.public(policy)


def disable(server, root, data):
    identity = identifier(data['id'])
    with console_demand.writer(identity, root, relay_mesh.RELAY_ROOT):
        value = conversation(root, identity)
        policy = protection.owner(identity)
        if (not policy or policy['pair'] != data['pair'] or policy['sender'] != server.domain
                or value['revision'] != data['revision'] or policy['root'] != str(root)):
            raise ValueError('Refresh protection before stopping it.')
        session = regular(Path(policy['session']))
        with custody_lock(session):
            file = regular(session/'native-agent.json')
            state = read_json(file, 1024*1024)
            if state.get('standby') not in (None, policy['pair']):
                raise ValueError('Session binding changed.')
            # A disconnected source can never unilaterally regain the right to run.
            result = contact(policy, 'retire')
            if result.get('phase') != 'retired':
                raise ValueError('The standby has taken ownership. Continue there.')
            state.pop('standby', None)
            state.pop('protected_turn', None)
            save_json(file, state, max_bytes=1024*1024)
            protection.save_owner(policy, phase='disabled')
            return {}


def replicate(server, policy):
    root = server.console.root(policy['project'])
    identity = policy['identity']
    value = conversation(root, identity)
    last = value['snapshot'].get('last_result') or {}
    if last.get('invocation_id') != policy['pending']:
        return  # No final receipt. Never free a reservation on timeout.
    with chat_handoff.source(root, identity, value['revision'], standby=policy['pair']) as current:
        value, session, state, binding, chat = current
        if (protection.owner(identity) != policy or str(session) != policy['session']
                or state['invocations'][-1]['id'] != policy['pending']):
            return
        changes = handoff_git.changes(root)
        include = [item for item in policy['include'] if changes.get(item) == 'new']
        packet, plan = chat_handoff.package(root, value, binding, chat, include)
        if packet['repo'] != policy['base'] or plan['missing']:
            raise ValueError('Base or required files changed. Review protection.')
        upload(server, policy, policy['pending'], packet, plan['excluded']+len(plan['choices'])-len(include))


def unavailable(server, authority):
    if 'https://'+authority not in web_nodes.origins(server.nodes, server.domain):
        raise ValueError('This computer must list both other computers.')
    name = authority.split('.')[0]
    label = name + (':8443' if authority.endswith(':8443') else '')
    row, = web_nodes.directory([label], server.domain)
    if row['status'] == 'unknown':
        raise ValueError('Cannot verify the original computer.')
    return row['status'] in ('offline', 'unavailable')


def action(server, data):
    kind = data['action']
    if kind == 'replica-control':
        return protection.control(data, server.domain)
    if kind == 'replica-push':
        sender = web_handoff.peer(server, data['sender'])
        offer = web_handoff.request(sender, dict(action='move-fetch', ticket=data['ticket'], destination=server.domain))
        if (offer.get('phase') != 'replicate' or offer['sender'] != sender or offer['to'] != server.domain
                or 'https://'+offer['witness'] not in web_nodes.origins(server.nodes, server.domain)):
            raise ValueError('Unexpected replica offer.')
        return protection.store(server.console, offer)
    if kind == 'confirm-outage':
        web_handoff.peer(server, data['standby'])
        return {'absent': unavailable(server, data['sender'])}
    root = server.console.root(data['project'])
    return enable(server, root, data) if kind == 'protect' else disable(server, root, data)


def copies(server):
    rows = []
    for file in protection.records('copies'):
        try:
            slot = read_json(regular(file), protection.LIMIT)
            if slot['to'] == server.domain and slot['phase'] != 'retired':
                summary = protection.public(slot)
                if slot['pair'] in getattr(server, 'recovery_errors', set()):
                    summary['phase'] = 'blocked'
                rows.append(summary)
        except (OSError, ValueError, KeyError, TypeError):
            rows.append({'phase': 'damaged'})
    return rows


def recover(server, file, now):
    """The standby and a distinct witness must both see the outage. Neither can steal a busy turn."""
    slot = read_json(file, protection.LIMIT)
    pair = slot['pair']
    if slot['to'] != server.domain or slot['phase'] not in ('ready', 'claimed'):
        server.absent.pop(pair, None)
        return
    if slot['phase'] == 'ready':
        if not unavailable(server, slot['sender']):
            server.absent.pop(pair, None)
            return
        if server.absent.get(pair, (None,))[0] != slot['stamp']:
            server.absent[pair] = (slot['stamp'], now)
        if now-server.absent[pair][1] < HOLD_SECONDS:
            return
        witness = web_handoff.peer(server, slot['witness'])
        vote = web_handoff.request(witness, dict(action='confirm-outage', sender=slot['sender'], standby=server.domain))
        if vote != {'absent': True}:
            server.absent.pop(pair, None)
            return
    with custody_lock(file.parent):
        # The vote is only evidence of an outage. This compare-and-set is the ownership decision.
        current = read_json(file, protection.LIMIT)
        if current != slot:
            return
        sender, target, packet = slot['sender'], slot['target'], slot['packet']
        if protection.stamp(slot, slot['turn'], packet) != slot['stamp']:
            raise ValueError('Recovery copy changed.')
        proof = handoff_git.digest([sender, server.domain, target, slot['stamp'], packet])
        release = dict(to=server.domain, transfer=proof[:32], target=target, stamp=proof)
        if slot['phase'] == 'ready':
            prepared = chat_handoff.receive(server.console, sender, server.domain,
                dict(release, phase='stage', packet=packet, fingerprint=slot['stamp']))
            if prepared != {'prepared': proof}:
                raise ValueError('Recovery worktree could not be verified.')
            slot['phase'] = 'claimed'
            save_json(file, slot, max_bytes=protection.LIMIT)
        opened = chat_handoff.receive(server.console, sender, server.domain, dict(release, phase='activate'))
        slot.update(phase='opened', opened=opened)
        save_json(file, slot, max_bytes=protection.LIMIT)


def maintain(server):
    for file in protection.records('owners'):
        try:
            policy = protection.owner(file.parent.name)
            if not policy or policy['sender'] != server.domain:
                continue
            if policy['phase'] == 'busy':
                try:
                    replicate(server, policy)
                    continue
                except Exception:
                    pass  # The standby may have accepted the last upload and taken over.
            if policy['phase'] not in ('ready', 'busy', 'claimed', 'setting-up'):
                continue
            checks = getattr(server, 'next_status', {})
            now = time.monotonic()
            if now < checks.get(policy['pair'], 0):
                continue
            checks[policy['pair']] = now + HOLD_SECONDS
            reply = contact(policy, 'status')
            phase = reply['phase']
            if phase in ('claimed', 'opened') or (phase == 'busy' and policy['phase'] == 'ready'):
                with console_demand.writer(policy['identity'], policy['root'], relay_mesh.RELAY_ROOT):
                    if protection.owner(policy['identity']) == policy:
                        protection.save_owner(policy, phase=phase, opened=reply.get('opened'), pending=reply.get('pending'))
        except Exception:
            continue  # Nothing in the background may assume a release on error.
    failures = set()
    for file in protection.records('copies'):
        try:
            recover(server, regular(file), time.monotonic())
        except Exception:
            server.absent.pop(file.parent.name, None)
            failures.add(file.parent.name)
    server.recovery_errors = failures


def tick(server):
    if time.monotonic() < server.next_check or server.checking.is_set():
        return
    server.next_check = time.monotonic()+4
    try:
        if not (storage_root()/'chat-protection').is_dir():
            return
    except (OSError, ValueError):
        return
    server.checking.set()

    def run():
        try:
            maintain(server)
        except (OSError, ValueError):
            pass  # An unavailable storage directory cannot grant a takeover.
        finally:
            server.checking.clear()
    threading.Thread(target=run, daemon=True).start()
