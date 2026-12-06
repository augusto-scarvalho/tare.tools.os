"""Real loopback HTTP and unit tests for `tare serve` turn cancellation (FLOW-04 subitem 2)."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import threading
import time

from http.server import ThreadingHTTPServer
from tare_tools_agent_runtime import CancellationToken

from relay import native_serve, serve_agent


def _start_serve(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'storage'))
    admission = native_serve.Admission()
    server = ThreadingHTTPServer(('127.0.0.1', 0), native_serve.handler({}, None, str(tmp_path), admission))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, admission


def test_serve_control_cancel_cancels_active_turn_and_returns_cancelled_finish_reason(tmp_path: Path, monkeypatch) -> None:
    started = threading.Event()
    observed = {'cancelled': False, 'saw_token': False}

    def slow_run_turn(messages, emit, default_root=None, *, local_models=None, cancellation=None):
        observed['saw_token'] = cancellation is not None
        emit('working...')
        started.set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if serve_agent._is_cancelled(cancellation):
                observed['cancelled'] = True
                return '_tare: turn cancelled._'
            time.sleep(0.05)
        return 'finished without cancel'

    monkeypatch.setattr(serve_agent, 'run_turn', slow_run_turn)
    server, port, admission = _start_serve(tmp_path, monkeypatch)
    try:
        resp_box = {}

        def client_call():
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
            body = json.dumps({'model': 'tare', 'messages': [{'role': 'user', 'content': 'long task'}], 'stream': False})
            conn.request('POST', '/v1/chat/completions', body=body, headers={'Content-Type': 'application/json'})
            res = conn.getresponse()
            resp_box['status'] = res.status
            resp_box['turn_id'] = res.getheader('X-Tare-Turn-Id')
            resp_box['body'] = json.loads(res.read().decode('utf-8'))
            conn.close()

        t = threading.Thread(target=client_call, daemon=True)
        t.start()
        assert started.wait(5.0)

        # Health reports active_turns == 1; unknown turn_id returns 404.
        assert admission.snapshot()['active_turns'] == 1
        c_bad = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        c_bad.request('POST', '/control/cancel', body=json.dumps({'turn_id': 'nonexistent'}), headers={'Content-Type': 'application/json'})
        r_bad = c_bad.getresponse()
        assert r_bad.status == 404
        c_bad.close()

        # Cancel active turn via POST /control/cancel.
        c_ok = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        c_ok.request('POST', '/control/cancel', body='{}', headers={'Content-Type': 'application/json'})
        r_ok = c_ok.getresponse()
        cancel_payload = json.loads(r_ok.read().decode('utf-8'))
        c_ok.close()
        assert r_ok.status == 200
        assert len(cancel_payload['cancelled']) == 1

        t.join(5.0)
        assert not t.is_alive()
        assert observed['saw_token'] is True
        assert observed['cancelled'] is True
        assert resp_box['status'] == 200
        assert resp_box['turn_id'] == cancel_payload['cancelled'][0]
        assert resp_box['body']['choices'][0]['finish_reason'] == 'cancelled'
        assert 'cancelled' in resp_box['body']['choices'][0]['message']['content']
        assert admission.snapshot()['active_turns'] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_serve_client_tcp_disconnect_triggers_turn_cancellation(tmp_path: Path, monkeypatch) -> None:
    started = threading.Event()
    cancelled = threading.Event()

    def slow_run_turn(messages, emit, default_root=None, *, local_models=None, cancellation=None):
        started.set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if serve_agent._is_cancelled(cancellation):
                cancelled.set()
                return '_tare: turn cancelled._'
            time.sleep(0.05)
        return 'finished without cancel'

    monkeypatch.setattr(serve_agent, 'run_turn', slow_run_turn)
    server, port, _ = _start_serve(tmp_path, monkeypatch)
    try:
        payload = json.dumps({'model': 'tare', 'messages': [{'role': 'user', 'content': 'abort me'}], 'stream': False}).encode('utf-8')
        raw_req = (
            b'POST /v1/chat/completions HTTP/1.1\r\n'
            b'Host: 127.0.0.1\r\n'
            b'Content-Type: application/json\r\n'
            + f'Content-Length: {len(payload)}\r\n\r\n'.encode('ascii')
            + payload
        )
        sock = socket.create_connection(('127.0.0.1', port), timeout=5)
        sock.sendall(raw_req)
        assert started.wait(5.0)
        # Abruptly close client socket -> server detects EOF via MSG_PEEK and cancels token!
        sock.close()
        assert cancelled.wait(5.0), 'serve did not cancel active turn after client TCP disconnect'
    finally:
        server.shutdown()
        server.server_close()


def test_serve_agent_run_turn_pre_cancelled_skips_execution(tmp_path: Path) -> None:
    from relay import turn_engine
    tok = CancellationToken()
    tok.cancel()
    out = serve_agent.run_turn(
        [{'role': 'user', 'content': 'do work'}],
        lambda _chunk: None,
        default_root=str(tmp_path),
        cancellation=tok,
    )
    assert out == '_tare: turn cancelled._'
    assert turn_engine.audit_turn([{'path': 'a.py'}], tmp_path, 'req', {}, lambda _: None, cancellation=tok) == (None, None)
    assert turn_engine.run_research('what is tare', lambda _: None, cancellation=tok) == (None, '_tare: turn cancelled._')


def test_serve_nonstreaming_continuous_progress_still_cancels_on_disconnect(tmp_path: Path, monkeypatch) -> None:
    started = threading.Event()
    cancelled = threading.Event()

    def noisy_run_turn(messages, emit, default_root=None, *, local_models=None, cancellation=None):
        started.set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if serve_agent._is_cancelled(cancellation):
                cancelled.set()
                return '_tare: turn cancelled._'
            emit('.')
            time.sleep(0.05)
        return 'finished without cancel'

    monkeypatch.setattr(serve_agent, 'run_turn', noisy_run_turn)
    server, port, _ = _start_serve(tmp_path, monkeypatch)
    try:
        payload = json.dumps({'model': 'tare', 'messages': [{'role': 'user', 'content': 'noisy'}], 'stream': False}).encode('utf-8')
        raw_req = (
            b'POST /v1/chat/completions HTTP/1.1\r\n'
            b'Host: 127.0.0.1\r\n'
            b'Content-Type: application/json\r\n'
            + f'Content-Length: {len(payload)}\r\n\r\n'.encode('ascii')
            + payload
        )
        sock = socket.create_connection(('127.0.0.1', port), timeout=5)
        sock.sendall(raw_req)
        assert started.wait(5.0)
        sock.close()
        assert cancelled.wait(5.0), 'non-streaming continuous progress failed to cancel on client disconnect'
    finally:
        server.shutdown()
        server.server_close()


def test_serve_nonstreaming_cancels_only_targeted_client_turn_id_while_peer_completes(tmp_path: Path, monkeypatch) -> None:
    started_a, started_b = threading.Event(), threading.Event()
    release_b = threading.Event()

    def simulated_run_turn(messages, emit, default_root=None, *, local_models=None, cancellation=None):
        prompt = messages[-1]['content']
        if prompt == 'call-a':
            started_a.set()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if serve_agent._is_cancelled(cancellation):
                    return '_tare: turn cancelled._'
                time.sleep(0.02)
            return 'a finished without cancel'
        started_b.set()
        assert release_b.wait(10.0)
        assert not serve_agent._is_cancelled(cancellation)
        return 'b completed cleanly'

    monkeypatch.setattr(serve_agent, 'run_turn', simulated_run_turn)
    server, port, admission = _start_serve(tmp_path, monkeypatch)
    try:
        results = {}

        def send_nonstream(label, turn_id):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
            body = json.dumps({'model': 'tare', 'messages': [{'role': 'user', 'content': label}], 'stream': False})
            conn.request(
                'POST', '/v1/chat/completions', body=body,
                headers={'Content-Type': 'application/json', 'X-Tare-Turn-Id': turn_id},
            )
            res = conn.getresponse()
            results[label] = {
                'status': res.status,
                'turn_id': res.getheader('X-Tare-Turn-Id'),
                'body': json.loads(res.read().decode('utf-8')),
            }
            conn.close()

        ta = threading.Thread(target=send_nonstream, args=('call-a', 'client-turn-a'), daemon=True)
        tb = threading.Thread(target=send_nonstream, args=('call-b', 'client-turn-b'), daemon=True)
        ta.start()
        tb.start()
        assert started_a.wait(5.0) and started_b.wait(5.0)
        assert admission.snapshot()['active_turns'] == 2

        # Duplicate active X-Tare-Turn-Id fails closed with 409 and does not cancel the live turn.
        c_dup = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        c_dup.request(
            'POST', '/v1/chat/completions',
            body=json.dumps({'model': 'tare', 'messages': [{'role': 'user', 'content': 'dup'}], 'stream': False}),
            headers={'Content-Type': 'application/json', 'X-Tare-Turn-Id': 'client-turn-b'},
        )
        assert c_dup.getresponse().status == 409
        c_dup.close()

        # Invalid X-Tare-Turn-Id (whitespace) fails closed with 400.
        c_bad = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        c_bad.request(
            'POST', '/v1/chat/completions',
            body=json.dumps({'model': 'tare', 'messages': [{'role': 'user', 'content': 'bad'}], 'stream': False}),
            headers={'Content-Type': 'application/json', 'X-Tare-Turn-Id': 'bad id with spaces'},
        )
        assert c_bad.getresponse().status == 400
        c_bad.close()

        # Cancel ONLY call-a while both non-streaming calls are still waiting.
        c_cancel = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        c_cancel.request(
            'POST', '/control/cancel',
            body=json.dumps({'turn_id': 'client-turn-a'}),
            headers={'Content-Type': 'application/json'},
        )
        r_cancel = c_cancel.getresponse()
        cancel_payload = json.loads(r_cancel.read().decode('utf-8'))
        c_cancel.close()
        assert r_cancel.status == 200
        assert cancel_payload['cancelled'] == ['client-turn-a']

        ta.join(5.0)
        assert not ta.is_alive()
        assert results['call-a']['status'] == 200
        assert results['call-a']['turn_id'] == 'client-turn-a'
        assert results['call-a']['body']['id'] == 'client-turn-a'
        assert results['call-a']['body']['choices'][0]['finish_reason'] == 'cancelled'

        # Peer call-b must still be running uncancelled and complete normally once released.
        assert tb.is_alive()
        release_b.set()
        tb.join(5.0)
        assert not tb.is_alive()
        assert results['call-b']['status'] == 200
        assert results['call-b']['turn_id'] == 'client-turn-b'
        assert results['call-b']['body']['choices'][0]['finish_reason'] == 'stop'
        assert results['call-b']['body']['choices'][0]['message']['content'] == 'b completed cleanly'
        assert admission.snapshot()['active_turns'] == 0
    finally:
        release_b.set()
        server.shutdown()
        server.server_close()
