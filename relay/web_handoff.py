"""Symmetric HTTPS exchange between two explicitly configured TARE Web hosts."""
from http.client import HTTPSConnection, HTTPException
import json
import re
import secrets
from urllib.parse import urlsplit

from . import chat_handoff, web_nodes
from .web_turns import identifier

LIMIT = 10*1024*1024
ACTIONS = ('move-preview', 'move-targets', 'move', 'move-receive', 'move-fetch')


def peer(server, authority):
    for entry in web_nodes.directory(server.nodes, server.domain):
        if entry.get('status') == 'ready' and urlsplit(entry['url']).netloc == authority:
            return authority
    raise ValueError('Both computers must be online and list each other under Computers.')


def request(authority, action=None):
    """Fixed paths only. Each host authenticates the calling device through its own Serve endpoint."""
    recovery = (action or {}).get('action') in ('replica-control', 'replica-push', 'confirm-outage')

    def exchange(method, path, headers=None, body=None):
        connection = HTTPSConnection(authority, timeout=6 if (action or {}).get('action') == 'replica-control' else 60)
        try:
            connection.request(method, path, headers=headers or {}, body=body)
            response = connection.getresponse()
            raw = response.read(LIMIT+1)
            if response.status == 409:
                raise ValueError(json.loads(raw)['error'][:300])
            if response.status != 200 or len(raw) > LIMIT:
                raise ValueError('The other host could not accept the move. Check its version and access.')
            return json.loads(raw)
        except (OSError, HTTPException, json.JSONDecodeError):
            if recovery:
                raise ValueError('Could not confirm protection. Check the other computers in Web.') from None
            raise ValueError('The other host did not confirm. Reopen this chat and retry the same move.') from None
        finally:
            connection.close()

    bootstrap = exchange('GET', '/recovery-token' if recovery else '/bootstrap')
    if action is None:
        return bootstrap['locations']
    return exchange('POST', '/action', {'Origin': 'https://'+authority, 'X-Tare-Token': bootstrap['token'],
                    'Content-Type': 'application/json'}, json.dumps(action).encode())


def action(server, data):
    kind = data['action']
    if kind == 'move-preview':
        return chat_handoff.preview(server.console.root(data['project']), data)
    if kind == 'move-fetch':
        # The receiver can fetch only an offer currently being sent by this source.
        # No public request can supply a file bundle or assert a release on its own.
        offer = server.offers.get(data['ticket'])
        if not offer or offer['to'] != data['destination']:
            raise ValueError('This transfer is no longer being sent.')
        return offer
    if kind == 'move-receive':
        sender = peer(server, data['sender'])
        offer = request(sender, dict(action='move-fetch', ticket=data['ticket'], destination=server.domain))
        return chat_handoff.receive(server.console, sender, server.domain, offer)

    destination = peer(server, data['destination'])
    if kind == 'move-targets':
        return {'locations': request(destination)}

    def deliver(offer):
        ticket = secrets.token_urlsafe(32)
        server.offers[ticket] = offer
        try:
            return request(destination, dict(action='move-receive', ticket=ticket, sender=server.domain))
        finally:
            server.offers.pop(ticket, None)

    result = chat_handoff.move(server.console.root(data['project']), data, server.domain, destination, deliver)
    if not re.fullmatch('p[0-9a-f]{32}', result['project']):
        raise ValueError('Invalid destination project.')
    return {'url': 'https://'+destination+'/#chat='+result['project']+'/'+identifier(result['id'])}
