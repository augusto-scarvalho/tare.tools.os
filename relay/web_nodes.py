"""Switch between explicitly named, same-user Tailscale web consoles."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection, HTTPException
import json
import re
import subprocess

IDENTITY = {'service': 'tare-web', 'version': 1}


def status():
    return json.loads(subprocess.check_output(['tailscale', 'status', '--json'], timeout=10))


def endpoint(value):
    """An operator supplies a MagicDNS machine label and optionally a dedicated HTTPS port."""
    match = re.fullmatch(r'([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?::(443|8443))?', value.lower())
    if not match:
        raise ValueError('Use a Tailscale machine name with optional :8443.')
    return match[1], int(match[2] or 443)


def authority(domain, port):
    return domain if port == 443 else f'{domain}:{port}'


def origins(names, host):
    """Only the explicitly configured HTTPS peers, on this same tailnet."""
    suffix = host.partition(':')[0].partition('.')[2]
    if not suffix.endswith('.ts.net'):
        return []
    return ['https://'+authority(label+'.'+suffix, port) for label, port in map(endpoint, names)
            if label != host.split('.')[0]]


def available(domain, port):
    # No redirects, client cookies, credentials, proxying or user-supplied URLs.
    connection = HTTPSConnection(domain, port, timeout=2)
    try:
        connection.request('GET', '/web-info')
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(1024)) == IDENTITY
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    finally:
        connection.close()


def directory(names, host):
    if not names:
        return []
    info = status()
    me = info['Self']
    domain = me['DNSName'].rstrip('.').lower()
    if (info['BackendState'] != 'Running' or not me.get('UserID') or me.get('Tags')
            or host.partition(':')[0].lower() != domain or not domain.endswith('.ts.net')):
        raise ValueError('Tailscale identity changed. Restart the web console.')
    suffix = domain.partition('.')[2]
    peers = {node['DNSName'].rstrip('.').lower(): node for node in (info.get('Peer') or {}).values()
             if node.get('UserID') == me['UserID'] and not node.get('Tags') and node.get('DNSName')}

    def describe(value):
        label, port = endpoint(value)
        target = label+'.'+suffix
        peer = peers.get(target)
        row = {'name': label, 'status': 'unknown'}
        if not peer or target == domain:
            return row
        row.update(os=peer.get('OS', ''), status='offline')
        if peer.get('Online'):
            row['status'] = 'unavailable'
            if available(target, port):
                row.update(status='ready', url='https://'+authority(target, port)+'/')
        return row

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(describe, dict.fromkeys(names)))
