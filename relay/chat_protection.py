"""Durable ownership for one protected chat. A turn reservation never expires."""
from contextlib import nullcontext
from datetime import datetime, timezone
import secrets

from compute_plane.native_journal import custody_lock, regular, save_json
from . import handoff_git
from .native_agent import read_json
from .native_installation import storage_root

LIMIT = 10*1024*1024


def record(role, identity):
    from .web_turns import identifier
    return regular(storage_root()/'chat-protection'/role/identifier(identity)/'state.json')


def records(role):
    base = regular(storage_root()/'chat-protection'/role)
    return base.glob('*/state.json')


def owner(identity):
    path = record('owners', identity)
    if path.exists():
        value = read_json(path, 256*1024)
        if value['identity'] != identity:
            raise ValueError('Protection belongs to a different chat.')
        if value['phase'] != 'disabled':
            return value


def public(value):
    # Never include the peer capability, machine paths, file contents or packet.
    return {k: value[k] for k in ('pair', 'sender', 'to', 'witness', 'phase', 'time', 'omitted', 'opened')
            if k in value}


def save_owner(value, **changes):
    value.update(changes)
    path = record('owners', value['identity'])
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(path, value, max_bytes=256*1024)


def stamp(policy, turn, packet):
    return handoff_git.digest([policy['pair'], policy['sender'], policy['to'], policy['target'],
                               policy['witness'], turn, packet])


def check_key(slot, data):
    if (not isinstance(data['key'], str) or len(data['key']) != 64 or
            not secrets.compare_digest(slot['key'], data['key']) or slot['pair'] != data['pair']):
        raise ValueError('Invalid protection request.')


def store(console, offer):
    """Replace the last verified copy and release its reservation in the same atomic write."""
    from .web_turns import identifier
    file = record('copies', offer['pair'])
    file.parent.mkdir(parents=True, exist_ok=True)
    with custody_lock(file.parent):
        old = read_json(file, LIMIT) if file.exists() else None
        turn = identifier(offer['turn'])
        packet = offer['packet']
        proof = stamp(offer, turn, packet)
        if proof != offer['stamp']:
            raise ValueError('Recovery copy differs from the source.')
        if old is not None:
            check_key(old, offer)
            if old['phase'] == 'retired':
                raise ValueError('This recovery copy was retired.')
            if any(old[k] != offer[k] for k in ('sender', 'to', 'target', 'witness')):
                raise ValueError('Recovery destination changed.')
            if old['phase'] == 'ready' and old['stamp'] == proof:
                return receipt(old)
            if (old['phase'] != 'busy' or old['pending'] != turn or old['stamp'] != offer['previous']):
                raise ValueError('No matching turn reservation for this copy.')
        elif offer['previous'] is not None:
            raise ValueError('Missing previous recovery copy. Keep this chat paused.')
        root = console.root(offer['target'])
        handoff_git.validate(root, packet)
        slot = {k: offer[k] for k in ('pair', 'sender', 'to', 'target', 'witness', 'key', 'turn',
                                     'stamp', 'packet', 'omitted')}
        slot.update(phase='ready', time=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        save_json(file, slot, max_bytes=LIMIT)
        return receipt(slot)


def receipt(slot):
    return dict(public(slot), stamp=slot.get('stamp'), pending=slot.get('pending'))


def control(data, destination):
    """The standby serializes turn admission, retirement and takeover under one lock."""
    from .web_turns import identifier
    if not isinstance(data['key'], str) or len(data['key']) != 64:
        raise ValueError('Invalid protection request.')
    file = record('copies', data['pair'])
    # Status cannot grant a turn. Observe the last atomic replacement without
    # competing with a first upload, reservation or retirement for the writer.
    observing = data['operation'] == 'status'
    if not observing:
        file.parent.mkdir(parents=True, exist_ok=True)
    with nullcontext() if observing else custody_lock(file.parent):
        slot = read_json(file, LIMIT) if file.exists() else None
        if not slot:
            if data['operation'] != 'retire':
                raise ValueError('Missing standby. No turn was authorized.')
            # A lost initial upload could still arrive. Keep a tombstone even if it never did.
            slot = dict(pair=data['pair'], key=data['key'], to=destination, phase='retired')
        check_key(slot, data)
        if slot['to'] != destination:
            raise ValueError('Standby identity changed.')
        if observing or slot['phase'] in ('claimed', 'opened'):
            return receipt(slot)
        if data['operation'] == 'retire':
            slot = dict(pair=slot['pair'], key=slot['key'], to=destination, phase='retired')
        elif data['operation'] == 'reserve':
            turn = identifier(data['turn'])
            if (slot['phase'] != 'ready' or slot['stamp'] != data['stamp'] or turn == slot['turn']):
                raise ValueError('Protection is paused. Check the last confirmed copy before continuing.')
            slot.update(phase='busy', pending=turn)
        else:
            raise ValueError('Unknown standby operation.')
        save_json(file, slot, max_bytes=LIMIT)
        return receipt(slot)


def before_turn(value, snapshot, detail):
    """Under the normal demand writer, fence Web and F1 before launching a child."""
    policy = owner(value['id'])
    if not policy:
        return
    from .web_recovery import contact
    from .web_turns import identifier, session_path
    if policy['phase'] != 'ready':
        raise ValueError('Check protection in Web before continuing this chat.')
    turn = identifier(detail['invocation_id'])
    session = session_path(value['snapshot'])
    if (str(session) != policy['session'] or snapshot.get('assistant_session') != str(session)
            or snapshot['selection']['session'] != str(session) or value['root'] != policy['root']):
        raise ValueError('Stop protection before changing sessions.')
    with custody_lock(session):
        file = regular(session/'native-agent.json')
        state = read_json(file, 1024*1024)
        if state.get('standby') != policy['pair']:
            raise ValueError('Missing protection binding.')
        result = contact(policy, 'reserve', turn=turn, stamp=policy['stamp'])
        if result.get('phase') in ('claimed', 'opened'):
            save_owner(policy, phase=result['phase'], opened=result.get('opened'))
            raise ValueError('Read-only. Continue on '+policy['to']+'.')
        if (result.get('phase') != 'busy' or result.get('pending') != turn
                or result.get('stamp') != policy['stamp']):
            raise ValueError('No confirmed turn reservation.')
        save_owner(policy, phase='busy', pending=turn)
        state['protected_turn'] = turn
        save_json(file, state, max_bytes=1024*1024)
