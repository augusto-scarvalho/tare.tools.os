"""Tests for FLOW-04 limits outside native Work:
1. Machine-wide daily API dollar spend cap across sessions (unaffected by --unlimited, never gating subscriptions/local).
2. Cancel and Quit escalating to forced process-tree termination on stalled children (foreground & background).
3. Image description honoring Cancel immediately instead of blocking 240-270 s per vision route.
"""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from relay import provider_quota, provider_spend, turn_engine
from relay.console_backend import Backend, Selection
from relay.execution_scope import Scope, activated
from relay.native_console import WorkConsole


def _api_deployment(dep_id='openai-test', cred='OPENAI_API_KEY', model='gpt-5.4-mini'):
    return {
        'id': dep_id,
        'runner': 'native-http',
        'native_credential_env': cred,
        'native_profile': {
            'endpoint': 'https://api.openai.com/v1/responses',
            'protocol': 'openai-responses',
            'model': model,
            'context_window': 128000,
            'output_tokens': 4096,
            'source': 'test',
        },
        'native_usage_contract': {
            'layout': 'responses-inclusive',
            'source': 'test-contract',
        },
        'native_usage_tariff': {
            'currency': 'USD',
            'source': 'test-tariff',
            'effective_at': '2026-12-01',
            'rates_json': json.dumps({
                'uncached_input_tokens': '1000.0',
                'cache_read_tokens': '1000.0',
                'cache_write_tokens': '1000.0',
                'output_tokens': '1000.0',
            }),
        },
    }


def _sub_deployment():
    return {
        'id': 'codex-cli-test',
        'native_cli': {'executable': sys.executable},
        'native_profile': {
            'endpoint': 'cli://codex',
            'protocol': 'vendor-cli',
            'model': 'gpt-6.1-sol',
            'context_window': 200000,
            'output_tokens': 16384,
        },
    }


def _local_deployment():
    return {
        'id': 'local-qwen-test',
        'native_profile': {
            'endpoint': 'http://127.0.0.1:8080/v1/chat/completions',
            'protocol': 'openai-chat-completions',
            'model': 'qwen3-32b',
            'context_window': 65536,
            'output_tokens': 4096,
        },
    }


# ---------------------------------------------------------------------------
# 1. Machine-wide daily API dollar spend cap
# ---------------------------------------------------------------------------


def test_daily_spend_cap_aggregates_utc_day_across_api_accounts_and_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    now = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp()
    yesterday = now - 86400

    assert provider_spend.daily_cap() is None
    assert provider_spend.daily_cap_status(now) is None

    # Record yesterday's API spend (must NOT count today), today's spend across two API accounts,
    # plus subscription equivalent/allowance and local energy rows (must NOT count).
    ledger_dir = provider_spend.folder()
    ledger_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {'at': yesterday, 'account': 'openai-api', 'usd': 50.0},
        {'at': now - 3600, 'account': 'openai-api', 'usd': 0.80},
        {'at': now - 1200, 'account': 'anthropic-api', 'usd': 0.70},
        {'at': now - 600, 'account': 'claude', 'equivalent': 99.0},
        {'at': now - 300, 'account': 'opencode-sub', 'allowance': 25.0},
        {'at': now - 100, 'account': 'local', 'energy_wh': 500.0},
    ]
    (ledger_dir / 'provider-spend.jsonl').write_text(
        '\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8',
    )

    assert provider_spend.spent_today(now) == pytest.approx(1.50, abs=1e-6)

    # Set cap to $2.00 via CLI (`tare quota --daily-cap 2 --cached --json`).
    assert provider_quota.main(['--daily-cap', '2', '--cached', '--json']) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out['daily_cap']['limit_usd'] == 2.0

    st = provider_spend.daily_cap_status(now)
    assert st['spent_usd'] == pytest.approx(1.50, abs=1e-6)
    assert st['remaining_usd'] == pytest.approx(0.50, abs=1e-6)
    assert st['exceeded'] is False

    # Lower cap to $1.50 -> now exceeded for API routes, NEVER for subscriptions or local models.
    provider_spend.set_daily_cap(1.50, now=now)
    api_dep = _api_deployment()
    sub_dep = _sub_deployment()
    local_dep = _local_deployment()

    resets_at = provider_spend.daily_cap_exceeded(api_dep, now)
    assert resets_at == datetime(2026, 12, 3, 0, 0, 0, tzinfo=timezone.utc).timestamp()
    assert provider_spend.daily_cap_exceeded(sub_dep, now) is None
    assert provider_spend.daily_cap_exceeded(local_dep, now) is None

    # Machine daily cap is NOT lifted by session --unlimited money.
    with activated(Scope(unlimited=('calls', 'time', 'money', 'compactions', 'stagnation'))):
        assert provider_spend.daily_cap_exceeded(api_dep, now) == resets_at
        assert turn_engine.usage_limited(api_dep, now) == resets_at
        assert turn_engine.usage_limited(sub_dep, now) is None

    # Render includes the daily cap line before mutating today's wall-clock ledger further.
    rendered = provider_quota.render({'observed_at': now, 'accounts': []}, now=now)
    assert 'Daily API spend cap' in rendered
    assert 'US$ 1.50 / US$ 1.50 UTC today' in rendered

    # turn_engine.available() excludes the API route with a clear daily-cap message.
    monkeypatch.setattr('relay.native_catalog.select', lambda name: api_dep)
    monkeypatch.setattr('relay.native_catalog.resolve_host_mode', lambda dep: dep)
    monkeypatch.setattr('relay.environment.allows', lambda dep: (True, None))
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test-dummy')
    with open(ledger_dir / 'provider-spend.jsonl', 'a', encoding='utf-8') as fh:
        fh.write(json.dumps({'at': time.time(), 'account': 'openai-api', 'usd': 2.0}) + '\n')
    dep_out, why = turn_engine.available('openai-test', probe=False)
    assert dep_out is None
    assert why.diagnostic['code'] == 'QUOTA_EXHAUSTED'
    assert 'daily API spend cap reached' in str(why)

    assert provider_quota.main(['--daily-cap', 'off', '--cached', '--json']) == 0
    cleared_out = json.loads(capsys.readouterr().out)
    assert cleared_out['daily_cap'] is None
    assert provider_spend.daily_cap() is None


@pytest.mark.parametrize('broken', ['invalid-json', 'invalid-amount', 'cap-unreadable', 'ledger-unreadable'])
def test_daily_cap_read_error_pauses_only_api_routes_until_repaired(tmp_path, monkeypatch, broken):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    monkeypatch.setenv('OPENAI_API_KEY', 'fixture')
    api = _api_deployment()
    monkeypatch.setattr('relay.native_catalog.select', lambda name: api)
    monkeypatch.setattr('relay.native_catalog.resolve_host_mode', lambda dep: dep)
    monkeypatch.setattr('relay.environment.allows', lambda dep: (True, None))
    provider_spend.set_daily_cap(1)
    folder = provider_spend.folder()
    path = folder / ('provider-spend.jsonl' if broken == 'ledger-unreadable' else 'daily-spend-cap.json')
    if broken.endswith('unreadable'):
        if path.exists():
            path.unlink()
        path.mkdir()  # opening a directory as a file raises on both Windows and Linux
    else:
        path.write_text('{' if broken == 'invalid-json' else '{"usd": -1, "set_at": 0}', encoding='utf-8')

    status = provider_spend.daily_cap_status()
    assert status['exceeded'] and status['error'] and status['remaining_usd'] is None
    assert provider_spend.daily_cap_exceeded(api)
    assert provider_spend.daily_cap_exceeded(_sub_deployment()) is None
    assert provider_spend.daily_cap_exceeded(_local_deployment()) is None
    assert status['error'] in provider_quota.render({'observed_at': time.time(), 'accounts': []})
    selected, reason = turn_engine.available('openai-test', probe=False)
    assert selected is None and status['error'] in str(reason)
    if path.is_dir():
        path.rmdir()
    provider_spend.set_daily_cap(1)
    assert provider_spend.daily_cap_exceeded(api) is None


def test_torn_charge_pauses_api_and_cannot_swallow_the_next_post(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    api = _api_deployment()
    now = time.time()
    provider_spend.set_daily_cap(1, now)
    ledger = provider_spend.folder() / 'provider-spend.jsonl'
    torn = b'{"account":"openai-api","usd":0.'
    ledger.write_bytes(torn)
    before = provider_spend.daily_cap_status(now)
    session = tmp_path / 'session'
    call = {'call_id': 'after-crash', 'cost': {'currency': 'USD', 'known_amount': '0.40'}}
    assert provider_spend.post_call(api, call, session, now) == 1
    after = provider_spend.daily_cap_status(now)
    for status in (before, after):
        assert status['exceeded'] and status['spent_usd'] is None and status['remaining_usd'] is None
        assert 'provider-spend.jsonl' in status['error'] and 'line 1' in status['error']
    assert provider_spend.daily_cap_exceeded(api, now) is not None
    assert provider_spend.daily_cap_exceeded(_sub_deployment(), now) is None
    assert provider_spend.daily_cap_exceeded(_local_deployment(), now) is None
    lines = ledger.read_bytes().splitlines()
    assert lines[0] == torn and json.loads(lines[1])['call'] == 'after-crash'
    assert provider_spend.post_call(api, call, session, now) == 0
    # Simulate explicit reconciliation from a known receipt. The new charge survives verbatim.
    restored = json.dumps({'at': now, 'account': 'openai-api', 'usd': 0.35}).encode()
    ledger.write_bytes(restored + b'\n' + lines[1] + b'\n')
    status = provider_spend.daily_cap_status(now)
    assert not status['exceeded'] and status['spent_usd'] == pytest.approx(0.75)


def test_complete_charge_without_newline_survives_next_post(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    now = time.time()
    provider_spend.set_daily_cap(1, now)
    ledger = provider_spend.folder() / 'provider-spend.jsonl'
    ledger.write_bytes(json.dumps({'at': now, 'account': 'openai-api', 'usd': 0.70}).encode())
    assert provider_spend.spent_today(now) == pytest.approx(0.70)
    call = {'call_id': 'next', 'cost': {'currency': 'USD', 'known_amount': '0.40'}}
    assert provider_spend.record(_api_deployment(), [call], now) == 1
    status = provider_spend.daily_cap_status(now)
    assert status['exceeded'] and status['spent_usd'] == pytest.approx(1.10)


@pytest.mark.parametrize('broken', [b'{}', b'null', b'{"account":"openai-api","at":123}',
    b'{"account":"openai-api","at":123,"usd":NaN}', b'{"account":"openai-api","at":false,"usd":2}', b'\xff'])
def test_invalid_charge_in_middle_pauses_daily_cap(tmp_path, monkeypatch, broken):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    provider_spend.set_daily_cap(1)
    ledger = provider_spend.folder() / 'provider-spend.jsonl'
    valid = b'{"at":123,"account":"openai-api","usd":0}\n'
    ledger.write_bytes(valid + broken + b'\n' + valid)
    status = provider_spend.daily_cap_status()
    assert status['exceeded'] and 'line 2' in status['error']


def test_independent_writers_preserve_a_torn_tail_and_all_later_charges(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    provider_spend.set_daily_cap(10)
    ledger = provider_spend.folder() / 'provider-spend.jsonl'
    torn = b'{"account":"openai-api",'
    ledger.write_bytes(torn)

    def post(index):
        call = {'call_id': str(index), 'cost': {'currency': 'USD', 'known_amount': '0.25'}}
        return provider_spend.post_call(_api_deployment(), call, tmp_path / str(index))

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(post, range(8))) == 8
    first, *rest = ledger.read_bytes().splitlines()
    assert first == torn and len(rest) == 8
    assert {json.loads(line)['call'] for line in rest} == {str(i) for i in range(8)}
    assert provider_spend.daily_cap_status()['exceeded']


def test_session_charge_survives_a_lost_or_stale_marker_without_double_posting(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    api = _api_deployment()
    session = tmp_path / 'session'
    marker = session / 'spend-posted.json'
    first, second = [{'call_id': cid, 'cost': {'currency': 'USD', 'known_amount': '0.40'}} for cid in ('a', 'b')]
    assert provider_spend.post_call(api, first, session) == 1
    stale = marker.read_bytes()
    assert provider_spend.post_call(api, second, session) == 1
    marker.write_bytes(stale)  # process stopped after appending b, before publishing the marker
    usage = {'calls': [first, second]}
    assert provider_spend.post(api, usage, session) == 0
    marker.unlink()
    assert provider_spend.post_call(api, first, session) == 0
    marker.write_text('{', encoding='utf-8')
    assert provider_spend.post(api, usage, session) == 0
    assert provider_spend.spent_today() == pytest.approx(0.80)
    assert provider_spend.post_call(api, first, tmp_path / 'another-session') == 1
    assert provider_spend.spent_today() == pytest.approx(1.20)


def test_session_charge_survives_marker_write_failure_and_concurrent_replay(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    api = _api_deployment()
    session = tmp_path / 'session'
    first, second = [{'call_id': cid, 'cost': {'currency': 'USD', 'known_amount': '0.40'}} for cid in ('a', 'b')]

    def interrupted(path, value):
        assert path == session / 'spend-posted.json'
        raise OSError('interrupted marker update')

    with monkeypatch.context() as fault:
        fault.setattr(provider_spend, 'write_json_atomic', interrupted)
        assert provider_spend.post_call(api, first, session) == 1
        assert provider_spend.post(api, {'calls': [first, second]}, session) == 1

    third = {**first, 'call_id': 'c'}
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = pool.submit(provider_spend.post, api, {'calls': [first, second, third]}, session)
        immediate = pool.submit(provider_spend.post_call, api, third, session)
        assert calls.result() + immediate.result() == 1
    assert provider_spend.spent_today() == pytest.approx(1.20)
    assert provider_spend.post_call(api, third, session) == 0


def test_daily_spend_cap_blocks_direct_generation_and_mid_session_calls(tmp_path, monkeypatch):
    from relay import native_generation

    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test-dummy')
    provider_spend.set_daily_cap(1.0)
    ledger_dir = provider_spend.folder()
    ledger_dir.mkdir(parents=True, exist_ok=True)
    (ledger_dir / 'provider-spend.jsonl').write_text(
        json.dumps({'at': time.time(), 'account': 'openai-api', 'usd': 1.25}) + '\n',
        encoding='utf-8',
    )

    api_dep = _api_deployment()
    ok, _content, receipt = native_generation.generate_text(
        api_dep, 'gpt-5.4-mini', 'hello', 30, attempt_dir=tmp_path / 'attempt',
    )
    assert ok is False
    assert receipt['failure_class'] == 'DAILY_SPEND_CAP'
    assert receipt['generation_not_started'] is True
    assert receipt['generation_calls'] == 0

    # Also verify mid-session enforcement inside native_agent.run_session() before a second call
    # when the first call's cost exceeds the remaining daily cap (before post() writes the ledger).
    import compute_plane.native_models as native_models
    from tare_tools_agent_runtime import ModelReply, ToolCall
    from relay import native_agent

    # Reset ledger to $0.00 today, cap at $0.50; first reply reports $0.60 cost -> second call must stop with DAILY_SPEND_CAP.
    (ledger_dir / 'provider-spend.jsonl').write_text('', encoding='utf-8')
    provider_spend.set_daily_cap(0.50)

    ws = tmp_path / 'repo'
    ws.mkdir()
    (ws / 'a.txt').write_text('hello\n', encoding='utf-8')

    calls = []

    class FakeAdapter:
        profile_digest = 'a' * 64
        counter_protocol = 'server-template-tokenize'

        def __init__(self, profile, *a, **kw):
            self.profile = profile
            self.observation_failures = 0

        def count(self, request, control):
            return {
                'status': 'observed',
                'method': 'fixture',
                'call_id': request.call_id,
                'context_sha256': request.context.sha256,
                'request_purpose': request.purpose,
                'request_sha256': 'b' * 64,
                'profile_digest': self.profile_digest,
                'output_tokens': self.profile.output_tokens,
                'context_window': self.profile.context_window,
                'input_tokens': 100,
            }

        def generate(self, request, control):
            calls.append(request.call_id)
            if len(calls) == 1:
                meta = json.dumps({
                    'usage': {
                        'input_tokens': 100,
                        'input_tokens_details': {'cached_tokens': 0},
                        'output_tokens': 500,
                    },
                })
                return ModelReply(
                    text='',
                    tool_calls=(ToolCall('tc-1', 'read', json.dumps({'repository': 'repo', 'path': 'a.txt'})),),
                    complete=True,
                    proposes_delivery=False,
                    metadata_json=meta,
                )
            return ModelReply(text='done', tool_calls=(), complete=True, proposes_delivery=True, metadata_json='{}')

    monkeypatch.setattr(native_models, 'NativeModelAdapter', FakeAdapter)
    res = native_agent.run_session(
        {'schema': 'tare.tools/native-agent-config/1', 'role': 'explorer', 'repositories': {'repo': str(ws)}},
        api_dep,
        tmp_path / 'sess',
        'read a.txt',
        limits={'max_model_calls': 4, 'max_seconds': 30},
    )
    assert len(calls) == 1
    assert res['status'] == 'BLOCKED'
    assert res['reason'] == 'DAILY_SPEND_CAP'

    # The completed call was posted immediately (so concurrent sessions see it before the session finishes)
    # and end-of-invocation post() did NOT double-count it in provider-spend.jsonl.
    ledger_rows = [
        json.loads(line) for line in (ledger_dir / 'provider-spend.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    assert len(ledger_rows) == 1
    assert ledger_rows[0]['usd'] == pytest.approx(0.60, abs=1e-6)

    # UTC midnight rollover: a call posted before midnight does not count against the next UTC day.
    day1 = datetime(2026, 12, 2, 23, 59, 0, tzinfo=timezone.utc).timestamp()
    day2 = datetime(2026, 12, 3, 0, 1, 0, tzinfo=timezone.utc).timestamp()
    (ledger_dir / 'provider-spend.jsonl').write_text('', encoding='utf-8')
    provider_spend.set_daily_cap(1.0, now=day1)
    sess_roll = tmp_path / 'sess-rollover'
    sess_roll.mkdir()
    provider_spend.post_call(
        api_dep,
        {'call_id': 'c-1', 'cost': {'currency': 'USD', 'known_amount': '0.80', 'basis': 'provider_reported'}},
        sess_roll,
        now=day1,
    )
    provider_spend.post_call(
        api_dep,
        {'call_id': 'c-2', 'cost': {'currency': 'USD', 'known_amount': '0.30', 'basis': 'provider_reported'}},
        sess_roll,
        now=day2,
    )
    assert provider_spend.spent_today(day1) == pytest.approx(0.80, abs=1e-6)
    assert provider_spend.spent_today(day2) == pytest.approx(0.30, abs=1e-6)
    assert provider_spend.daily_cap_exceeded(api_dep, day2) is None
    # End-of-invocation post() must not duplicate c-1 or c-2.
    assert provider_spend.post(
        api_dep,
        {'calls': [
            {'call_id': 'c-1', 'cost': {'currency': 'USD', 'known_amount': '0.80', 'basis': 'provider_reported'}},
            {'call_id': 'c-2', 'cost': {'currency': 'USD', 'known_amount': '0.30', 'basis': 'provider_reported'}},
        ]},
        sess_roll,
        now=day2,
    ) == 0
    assert provider_spend.spent_today(day2) == pytest.approx(0.30, abs=1e-6)


# ---------------------------------------------------------------------------
# 2. Cancel & Quit escalating to kill on stalled children
# ---------------------------------------------------------------------------


_STUBBORN_CHILD_CODE = (
    'import pathlib, signal, time, sys\n'
    'for name in ("SIGINT", "SIGBREAK", "SIGTERM"):\n'
    '    sig = getattr(signal, name, None)\n'
    '    if sig is not None:\n'
    '        try:\n'
    '            signal.signal(sig, lambda *a: None)\n'
    '        except Exception:\n'
    '            pass\n'
    'pathlib.Path(sys.argv[1]).write_text("ready", encoding="utf-8")\n'
    'time.sleep(60)\n'
)


class _StubbornBackend(Backend):
    """Launches a real Python child process that ignores graceful SIGINT/CTRL_BREAK_EVENT."""

    def __init__(self, ready_file: Path):
        self.ready_file = ready_file
        self.cancel_calls = 0
        self.kill_calls = 0

    async def launch(self, args, root):
        options = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
                   else {'start_new_session': True})
        return await asyncio.create_subprocess_exec(
            sys.executable, '-u', '-c', _STUBBORN_CHILD_CODE, str(self.ready_file),
            cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options,
        )

    def cancel(self, process):
        self.cancel_calls += 1
        super().cancel(process)

    def force_kill(self, process):
        self.kill_calls += 1
        return super().force_kill(process)


@pytest.mark.parametrize('mode', ['grace_timeout', 'second_cancel', 'quit_timeout'])
def test_cancel_and_quit_escalate_to_force_kill_on_stalled_child(tmp_path, monkeypatch, mode):
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    root = tmp_path / 'proj'
    root.mkdir()
    ready_file = tmp_path / f'ready-{mode}.txt'
    backend = _StubbornBackend(ready_file)

    async def scenario():
        app = WorkConsole(root, backend=backend)
        app.CANCEL_KILL_GRACE_SECONDS = 0.25 if mode == 'grace_timeout' else 10.0
        app.QUIT_KILL_GRACE_SECONDS = 0.25
        exits = []
        monkeypatch.setattr(app, 'exit', lambda *a, **k: exits.append('exit'))
        async with app.run_test(size=(140, 48)) as pilot:
            await pilot.pause()
            sel = Selection(root=str(root), mode='session', prompt='stall')
            app.controls(True)
            worker = app.run_command(['agent'], sel)
            deadline = time.monotonic() + 5.0
            while (app.process is None or not ready_file.exists()) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert app.process is not None and app.process.returncode is None and ready_file.exists()

            t0 = time.monotonic()
            if mode == 'grace_timeout':
                app.action_cancel()
                assert backend.cancel_calls == 1
                assert backend.kill_calls == 0
            elif mode == 'second_cancel':
                app.action_cancel()
                assert backend.cancel_calls == 1 and backend.kill_calls == 0
                app.action_cancel()
                assert backend.kill_calls == 1
            else:
                app.action_quit()
                assert backend.cancel_calls == 1

            await asyncio.wait_for(worker.wait(), timeout=8.0)
            elapsed = time.monotonic() - t0
            assert elapsed < 6.0
            assert backend.kill_calls >= 1
            assert not app.busy
            assert app.process is None
            if mode == 'quit_timeout':
                assert exits == ['exit']

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. Image description honoring Cancel instead of blocking 240-270 s
# ---------------------------------------------------------------------------


def test_vision_see_and_describe_files_honor_cancel_and_stop_fallbacks(tmp_path, monkeypatch):
    # Create a tiny valid PNG and a fake CLI script that sleeps 60 seconds.
    img = tmp_path / 'shot.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 32)

    sleeper = tmp_path / 'fake_cli.cmd' if os.name == 'nt' else tmp_path / 'fake_cli.sh'
    if os.name == 'nt':
        sleeper.write_text(f'@echo off\r\n"{sys.executable}" -c "import time; time.sleep(60)"\r\n', encoding='utf-8')
    else:
        sleeper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -c "import time; time.sleep(60)"\n', encoding='utf-8')
        sleeper.chmod(0o755)

    dep = {
        'id': 'codex-vision-sleep',
        'native_cli': {'executable': str(sleeper)},
        'native_profile': {'endpoint': 'cli://codex', 'model': 'gpt-6.1-sol'},
    }

    flag = threading.Event()
    timer = threading.Timer(0.25, flag.set)
    timer.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(InterruptedError, match='VISION_CANCELLED'):
            turn_engine.see(dep, 'describe', [img], timeout=60, cancelled=flag.is_set)
    finally:
        timer.cancel()
    assert time.monotonic() - t0 < 5.0

    # describe_files must stop immediately on cancel and NEVER try the second fallback vision route.
    tried = []

    def fake_see(deployment, prompt, paths, timeout=240, *, cancelled=None):
        tried.append(deployment['id'])
        if cancelled is not None and cancelled():
            raise InterruptedError('VISION_CANCELLED')
        flag2.set()
        raise InterruptedError('VISION_CANCELLED')

    flag2 = threading.Event()
    dep1 = {**dep, 'id': 'vision-1'}
    dep2 = {**dep, 'id': 'vision-2'}
    monkeypatch.setattr(turn_engine, 'policy', lambda: {'vision': ['vision-1', 'vision-2']})
    monkeypatch.setattr(turn_engine, 'available', lambda name: (dep1 if name == 'vision-1' else dep2, None))
    monkeypatch.setattr(turn_engine, 'see', fake_see)
    events = []
    with pytest.raises(InterruptedError, match='VISION_CANCELLED'):
        turn_engine.describe_files([img], lambda _s: None, on_vision=events.append, cancelled=flag2.is_set)
    assert tried == ['vision-1']
    assert any(ev.get('phase') == 'finish' and ev.get('reason') == 'cancelled' for ev in events)


def test_vision_tools_execute_refuses_cleanly_when_cancelled(tmp_path, monkeypatch):
    from relay.vision_tools import VisionTools

    ws = tmp_path / 'repo'
    ws.mkdir()
    img = ws / 'pic.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 32)
    custody = tmp_path / 'custody'
    custody.mkdir()

    class StubTools:
        names = ()
        tool_specs_json = '{}'
        session_id = 's1'
        binding = 'b1'

    class StubControl:
        binding = 'b1'

        def __init__(self):
            self.stopped = False

        def should_stop(self):
            return self.stopped

    class StubCall:
        name = 'inspect_image'
        arguments_json = json.dumps({'repository': 'repo', 'path': 'pic.png', 'question': 'what is shown?'})

    class StubReq:
        session_id = 's1'
        effect_id = 'e1'
        tool_call = StubCall()

    def cancelling_describe(paths, emit, *, question=None, on_vision=None, cancelled=None):
        assert cancelled is not None
        raise InterruptedError('VISION_CANCELLED')

    monkeypatch.setattr(turn_engine, 'describe_files', cancelling_describe)
    vt = VisionTools(StubTools(), {'role': 'implementer', 'repositories': {'repo': str(ws)}}, custody)
    res = vt.execute(StubReq(), StubControl())
    assert res.status == 'refused'
    assert json.loads(res.output_json)['reason'] == 'CONTROL_STOPPED'
