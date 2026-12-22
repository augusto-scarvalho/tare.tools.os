import pytest
from relay import web_nodes


def test_fallback_only_uses_named_peers_in_the_same_tailnet():
    assert web_nodes.origins(['other:8443', 'here', 'third'], 'here.example.ts.net:8443') == [
        'https://other.example.ts.net:8443', 'https://third.example.ts.net']
    assert not web_nodes.origins(['third'], 'here.example.com')
    with pytest.raises(ValueError):
        web_nodes.origins(['third.other.ts.net'], 'here.example.ts.net')


def test_only_the_named_same_owner_and_verified_service_gets_a_link(monkeypatch):
    def peer(host, owner=5, **extras):
        return dict({'DNSName': host+'.example.ts.net.', 'UserID': owner, 'Online': True}, **extras)

    peers = [peer('work'), peer('other', 6), peer('sleep', Online=False), peer('shared', Tags=['tag:x']),
             peer('absent'), peer('homonym', DNSName='work.other.ts.net.'), peer('unlisted')]
    monkeypatch.setattr(web_nodes, 'status', lambda: {
        'Self': peer('here'), 'Peer': dict(enumerate(peers)), 'BackendState': 'Running'})
    calls = []

    def available(name, port):
        calls.append((name, port))
        return name == 'work.example.ts.net'

    monkeypatch.setattr(web_nodes, 'available', available)
    rows = web_nodes.directory(['WORK:8443', 'other', 'sleep', 'shared', 'absent', 'unknown'], 'here.example.ts.net')
    assert [r['status'] for r in rows] == ['ready', 'unknown', 'offline', 'unknown', 'unavailable', 'unknown']
    assert rows[0]['url'] == 'https://work.example.ts.net:8443/'
    assert not any('url' in row for row in rows[1:])
    assert sorted(calls) == [('absent.example.ts.net', 443), ('work.example.ts.net', 8443)]
    with pytest.raises(ValueError):
        web_nodes.directory(['work'], 'changed.example.ts.net')


@pytest.mark.parametrize('value', ['https://abc', 'file:/', 'host.bad.net', 'user@host', 'name:22', '127.0.0.1'])
def test_operators_supply_machine_names_only(value):
    with pytest.raises(ValueError):
        web_nodes.endpoint(value)


def test_identity_requires_exact_tls_response_without_redirect_or_credentials(monkeypatch):
    class Connection:
        def __init__(self, name, port, timeout):
            assert (name, port) == ('work.example.ts.net', 443)
        def request(self, method, path):
            assert (method, path) == ('GET', '/web-info')
        def getresponse(self):
            return self
        def read(self, limit):
            return payload
        def close(self):
            pass

    monkeypatch.setattr(web_nodes, 'HTTPSConnection', Connection)
    for code, payload, ready in [(302, b'{}', False), (200, b'Another app', False),
                                  (200, b'{"service":"tare-web","version":1}', True)]:
        Connection.status = code
        assert web_nodes.available('work.example.ts.net', 443) is ready
