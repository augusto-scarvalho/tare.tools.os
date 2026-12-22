"""The browser never chooses a URL to fetch or supplies an incoming bundle."""
from types import SimpleNamespace

import pytest

from relay import chat_handoff, web_handoff, web_nodes
from test_web_console import READ, WRITE, request


def test_transfer_routes_are_mutations_with_the_normal_browser_checks():
    for action in web_handoff.ACTIONS:
        for headers in (READ, WRITE[:-1], WRITE+[WRITE[-1]]):
            assert request('/action', headers, dict(action=action))[0] == 403


def test_only_registered_online_endpoints_and_live_offers(monkeypatch):
    a, b = 'a.example.ts.net', 'b.example.ts.net:8443'
    source = SimpleNamespace(domain=a, nodes=['b:8443'], offers={}, console=SimpleNamespace(root=lambda _: '/repo'))
    target = SimpleNamespace(domain=b, nodes=['a'], offers={}, console=object())
    hosts = {a: source, b: target}

    def directory(nodes, domain):
        assert hosts[domain].nodes == nodes
        return [dict(status='ready', url='https://'+(b if domain == a else a)+'/')]

    monkeypatch.setattr(web_nodes, 'directory', directory)
    exchanges = []

    def exchange(host, data=None):
        exchanges.append((host, data))
        return web_handoff.action(hosts[host], data)

    monkeypatch.setattr(web_handoff, 'request', exchange)
    for name in ('b.example.ts.net', 'https://'+b, 'elsewhere', 'b.example.ts.net:8443/not-a-route'):
        with pytest.raises(ValueError):
            web_handoff.action(source, dict(action='move-targets', destination=name))
    assert not exchanges
    with pytest.raises(ValueError):
        web_handoff.action(target, dict(action='move-receive', sender=a, ticket='forged', packet={'files': []}))
    calls = []

    def receive(console, sender, to, offer):
        assert console is target.console and sender == a and to == b
        calls.append(offer)
        return dict(project='p'+'f'*32, id='a'*32)

    def move(root, data, sender, to, deliver):
        return deliver(dict(phase='activate', to=b))

    monkeypatch.setattr(chat_handoff, 'move', move)
    monkeypatch.setattr(chat_handoff, 'receive', receive)
    out = web_handoff.action(source, dict(action='move', project='key', destination=b))
    assert out['url'] == 'https://'+b+'/#chat=p'+'f'*32+'/'+'a'*32
    assert calls == [dict(phase='activate', to=b)] and not source.offers
    with pytest.raises(ValueError):
        web_handoff.action(source, exchanges[-1][1])
    assert len(calls) == 1


def test_disconnected_destination_cannot_fetch_later(monkeypatch):
    host = SimpleNamespace(domain='left', nodes=['right'], offers={}, console=SimpleNamespace(root=lambda _: '/repo'))
    monkeypatch.setattr(web_nodes, 'directory', lambda *_: [dict(status='ready', url='https://right/')])
    monkeypatch.setattr(chat_handoff, 'move', lambda *args: args[-1](dict(to='right', phase='stage')))

    def offline(*args):
        assert len(host.offers) == 1
        raise TimeoutError()

    monkeypatch.setattr(web_handoff, 'request', offline)
    with pytest.raises(TimeoutError):
        web_handoff.action(host, dict(action='move', project='key', destination='right'))
    assert not host.offers
