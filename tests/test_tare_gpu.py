import contextlib
import io
import json

import pytest

from relay import gpu, turn_engine


def test_gpu_status_says_who_holds_the_gpu_who_waits_and_how_long(monkeypatch, capsys):
    busy = {'current_model': 'qwen38', 'gpu_coordination': {
        'enabled': True, 'held': True, 'owner': {'kind': 'image', 'reason': 'lora cohort-26', 'nonce': 'never-show'},
        'queue': [{'kind': 'text'}], 'eta_seconds': 250}}
    text = gpu.describe(busy)
    assert text.splitlines() == ['GPU held by image (lora cohort-26); model loaded: qwen38', '  waiting: text',
                                 '  text gets it in about 4 min']
    assert gpu.describe({'gpu_coordination': {'enabled': True, 'held': False, 'queue': []}}) == 'GPU free'
    monkeypatch.setenv('TARE_LOCAL_GATEWAY', 'http://gpu-node.test:8080')
    monkeypatch.setattr(gpu, 'status', lambda origin: busy)
    assert gpu.main(['status']) == 0 and 'never-show' not in capsys.readouterr().out
    def down(origin):
        raise OSError('refused')
    monkeypatch.setattr(gpu, 'status', down)
    assert gpu.main(['status']) == 1 and 'did not answer' in capsys.readouterr().out


def test_gpu_report_sums_what_serve_spent_elsewhere_while_an_image_job_held_the_gpu(tmp_path):
    import json
    from relay.native_installation import storage_root
    from relay.serve_agent import gpu_cause
    from relay.turn_engine import GPU_BUSY
    chats = storage_root()/'serve'/'chats'
    chats.mkdir(parents=True)
    def session(name, tokens, cost=None):
        folder = tmp_path/name
        folder.mkdir()
        (folder/'usage.json').write_text(json.dumps({'tokens': {'total_tokens': {'known_sum': tokens}},
                                                     'known_cost_by_currency': cost or {}}), encoding='utf-8')
        return str(folder)
    assert gpu_cause({'reason': 'gpu_busy', 'retry_after': 250}) == GPU_BUSY + ', back in about 4 min'
    assert gpu_cause({'reason': 'gpu_busy', 'retry_after': 42000}) == GPU_BUSY + ', back in about 11 h 40 min'
    assert gpu_cause({'reason': 'gpu_busy', 'retry_after': None}) == GPU_BUSY and gpu_cause(None) is None
    (chats/'a.json').write_text(json.dumps({'sessions': [
        {'session': session('s1', 1000), 'route': 'qwen38-gsq', 'skipped': []},  # the local turn itself
        {'session': session('s2', 5000), 'route': 'codex-native-gpt-6-luna', 'skipped': [],
         'reason': gpu_cause({'retry_after': 250})},  # moved mid-chat
        {'session': session('s3', 2000, {'USD': '0.25'}), 'route': 'bedrock-sonnet',
         'skipped': [{'route': 'qwen38-gsq', 'reason': GPU_BUSY}]},  # local skipped when the chat started
        {'session': session('s4', 2000, {'USD': '0.5'}), 'route': 'bedrock-sonnet',
         'skipped': [{'route': 'qwen38-gsq', 'reason': GPU_BUSY}]},
        {'session': session('s5', 9000), 'route': 'bedrock-sonnet', 'skipped': [], 'reason': 'BLOCKED'}]}), encoding='utf-8')
    rows = gpu.report(7)
    assert rows == {'codex-native-gpt-6-luna': {'sessions': 1, 'tokens': 5000, 'cost': {}},
                    'bedrock-sonnet': {'sessions': 2, 'tokens': 4000, 'cost': {'USD': '0.75'}}}
    text = gpu.report_text(rows, 7)
    assert '3 tare serve session(s)' in text and 'bedrock-sonnet: 2 session(s), 4,000 tokens, USD 0.75' in text
    assert gpu.report(7, now=10**12) == {} and 'no tare serve turn' in gpu.report_text({}, 7)


def fake_hold(monkeypatch, refusals=()):
    """compute_plane.gpu_lease_client.hold without a node: records what it was asked and whether it released."""
    import contextlib
    from compute_plane import gpu_lease_client as lease
    calls, pending = [], list(refusals)
    @contextlib.contextmanager
    def hold(origin, token, name, max_seconds, **options):
        if pending:
            raise pending.pop(0)
        calls.append({'origin': origin, 'token': token, 'name': name, 'max_seconds': max_seconds, **options})
        try:
            yield {'id': 'r1', 'secret': 's3cret', 'fence': 1, 'hard_until': 0}
        finally:
            calls[-1]['released'] = True
    monkeypatch.setattr(lease, 'hold', hold)
    monkeypatch.setenv('TARE_GPU_TOKEN', 'node-token')
    monkeypatch.setenv('TARE_LOCAL_GATEWAY', 'http://gpu-node.test:8080')
    return calls


def test_gpu_run_gives_its_command_the_reservation_and_releases_it(monkeypatch):
    import sys
    calls = fake_hold(monkeypatch)
    check = ("import os, sys; sys.exit(0 if (os.environ['TARE_GPU_RESERVATION'], os.environ['TARE_GPU_RESERVATION_ID'])"
             " == ('s3cret', 'r1') else 3)")
    assert gpu.main(['run', 'bench', '2h', '--', sys.executable, '-c', check]) == 0
    [call] = calls
    assert call['origin'] == 'http://gpu-node.test:8080' and call['token'] == 'node-token'
    assert call['name'] == 'bench' and call['max_seconds'] == 7200 and call['released']


def test_gpu_hold_waits_while_the_gpu_is_taken_and_gives_up_on_other_refusals(monkeypatch):
    from compute_plane.gpu_lease_client import ReservationRefused
    import contextlib
    calls = fake_hold(monkeypatch, [ReservationRefused(503, 'gpu_busy', 5), ReservationRefused(409, 'gpu_reserved')])
    slept = []
    with contextlib.ExitStack() as stack:
        assert gpu.reserve(stack, 'bench', 3600, 600, sleep=slept.append)['secret'] == 's3cret'
    assert slept == [5, 30] and calls[0]['released']
    fake_hold(monkeypatch, [ReservationRefused(503, 'gpu_busy', 5)])
    with contextlib.ExitStack() as stack, pytest.raises(SystemExit):  # no --wait: one try
        gpu.reserve(stack, 'bench', 3600, 0, sleep=slept.append)
    fake_hold(monkeypatch, [ReservationRefused(401, 'unauthorized')])
    with contextlib.ExitStack() as stack, pytest.raises(SystemExit, match='unauthorized'):
        gpu.reserve(stack, 'bench', 3600, 600, sleep=slept.append)
    assert gpu.seconds('2h') == 7200 and gpu.seconds('90m') == 5400 and gpu.seconds('45') == 45


def test_only_the_reservations_process_shows_its_secret_and_others_skip_the_reserved_gpu(monkeypatch):
    import io
    from relay import turn_engine
    from relay.challenger import client_headers
    local = {'native_profile': {'endpoint': 'http://127.0.0.1:8080/v1'}}
    hosted = {'native_profile': {'endpoint': 'https://api.example.test/v1'}}
    monkeypatch.delenv('TARE_GPU_RESERVATION', raising=False)
    assert 'X-Tare-GPU-Reservation' not in client_headers(local)
    monkeypatch.setenv('TARE_GPU_RESERVATION', 's3cret')
    assert client_headers(local)['X-Tare-GPU-Reservation'] == 's3cret' and client_headers(hosted) == {}
    monkeypatch.setattr('relay.challenger.local', lambda deployment: True)
    body = json.dumps({'gpu_coordination': {'enabled': True, 'held': True, 'owner': {'kind': 'text'},
                                            'reservation': {'id': 'r1', 'name': 'bench', 'holder': 'acer'}}})
    monkeypatch.setattr('urllib.request.urlopen', lambda url, timeout: io.StringIO(body))
    monkeypatch.delenv('TARE_GPU_RESERVATION_ID', raising=False)
    why = turn_engine.local_gpu_busy(local)
    assert why == 'local GPU reserved for bench by acer' and turn_engine.gpu_taken(why)
    monkeypatch.setenv('TARE_GPU_RESERVATION_ID', 'r1')
    assert turn_engine.local_gpu_busy(local) is None  # the bench itself
    from relay.serve_agent import gpu_cause
    assert gpu_cause({'reason': 'gpu_reserved', 'retry_after': 5400}) == (
        'local GPU reserved by another holder, back in about 1 h 30 min')


def test_multi_gpu_describe_and_per_model_busy_routing(monkeypatch):
    import io
    from relay import turn_engine

    status = {
        'current_model': 'swift27b',
        'default_model': 'qwen38-gsq',
        'model_gpus': {
            'swift27b': ['gpu0'],
            'gemma-vision': ['gpu0'],
            'qwen38-gsq': ['gpu1'],
            'default': ['gpu1'],
            'dual-model': ['gpu0', 'gpu1'],
        },
        'resident_slots': {
            'gpu0': {'model': 'swift27b', 'gpus': ['gpu0'], 'healthy': True, 'backend_load': {'admitted': 0}},
            'gpu1': None,
        },
        'gpu_coordination': {
            'enabled': True,
            'multi_gpu': True,
            'default_gpu': 'gpu1',
            'held': True,
            'owner': {'kind': 'image', 'reason': 'comfy-job', 'nonce': 'secret-nonce'},
            'queue': [],
            'gpus': {
                'gpu0': {'enabled': True, 'held': False, 'owner': None, 'queue': [], 'eta_seconds': None},
                'gpu1': {
                    'enabled': True, 'held': True,
                    'owner': {'kind': 'image', 'reason': 'comfy-job', 'nonce': 'secret-nonce'},
                    'queue': [{'kind': 'text'}], 'eta_seconds': 125,
                },
            },
        },
    }
    text = gpu.describe(status)
    assert 'secret-nonce' not in text
    assert text.splitlines() == [
        '[gpu0] GPU free; model loaded: swift27b',
        '[gpu1] GPU held by image (comfy-job)',
        '  waiting: text',
        '  text gets it in about 2 min',
    ]

    monkeypatch.setattr('relay.challenger.local', lambda deployment: True)
    monkeypatch.delenv('TARE_GPU_RESERVATION_ID', raising=False)
    monkeypatch.setattr('urllib.request.urlopen', lambda url, timeout: io.StringIO(json.dumps(status)))

    dep = lambda model: {'native_profile': {'endpoint': 'http://127.0.0.1:8080/v1', 'model': model}}
    # ComfyUI holds gpu1 only: gpu0 models stay FREE, gpu1 & dual-GPU models are BUSY.
    assert turn_engine.local_gpu_busy(dep('swift27b')) is None
    assert turn_engine.local_gpu_busy(dep('gemma-vision')) is None
    assert turn_engine.local_gpu_busy(dep('qwen38-gsq')) == turn_engine.GPU_BUSY
    assert turn_engine.local_gpu_busy(dep('default')) == turn_engine.GPU_BUSY
    assert turn_engine.local_gpu_busy(dep('dual-model')) == turn_engine.GPU_BUSY
    # Unknown model on multi-GPU gateway fails safe when any GPU is held by image work.
    assert turn_engine.local_gpu_busy(dep('unmapped-model')) == turn_engine.GPU_BUSY

    # Flip: heavy job holds gpu0 only, gpu1 (default_gpu) is FREE -> catches false-free bug on gpu0!
    status['gpu_coordination']['held'] = False
    status['gpu_coordination']['owner'] = None
    status['gpu_coordination']['gpus']['gpu1'] = {'enabled': True, 'held': False, 'owner': None, 'queue': []}
    status['gpu_coordination']['gpus']['gpu0'] = {
        'enabled': True, 'held': True, 'owner': {'kind': 'heavy', 'reason': 'bench'}, 'queue': [],
    }
    assert turn_engine.local_gpu_busy(dep('swift27b')) == turn_engine.GPU_BUSY
    assert turn_engine.local_gpu_busy(dep('dual-model')) == turn_engine.GPU_BUSY
    assert turn_engine.local_gpu_busy(dep('qwen38-gsq')) is None

    # Malformed model_gpus entry fails closed.
    status['model_gpus']['bad'] = ['gpu99']
    assert turn_engine.local_gpu_busy(dep('bad')).diagnostic['code'] == 'RESOURCE_OBSERVATION_INVALID'

    # Rolling-upgrade multi-GPU gateway exposing `gpus` WITHOUT `model_gpus`:
    # default GPU (gpu1) is FREE while secondary GPU (gpu0) is BUSY -> MUST fail safe as GPU_BUSY!
    legacy_multi = {
        'current_model': None,
        'gpu_coordination': {
            'enabled': True,
            'multi_gpu': True,
            'default_gpu': 'gpu1',
            'held': False,
            'owner': None,
            'queue': [],
            'gpus': {
                'gpu0': {'enabled': True, 'held': True, 'owner': {'kind': 'image', 'reason': 'job'}, 'queue': []},
                'gpu1': {'enabled': True, 'held': False, 'owner': None, 'queue': []},
            },
        },
    }
    monkeypatch.setattr('urllib.request.urlopen', lambda url, timeout: io.StringIO(json.dumps(legacy_multi)))
    assert turn_engine.local_gpu_busy(dep('swift27b')) == turn_engine.GPU_BUSY
    assert turn_engine.local_gpu_busy(dep('qwen38-gsq')) == turn_engine.GPU_BUSY
    # Once all GPUs are free, legacy multi-GPU gateway returns None.
    legacy_multi['gpu_coordination']['gpus']['gpu0'] = {'enabled': True, 'held': False, 'owner': None, 'queue': []}
    assert turn_engine.local_gpu_busy(dep('swift27b')) is None


def test_per_gpu_reservation_cli_describe_and_disjoint_routing(monkeypatch, capsys):
    res = {'id': 'r1', 'name': 'bench', 'holder': 'acer', 'fence': 2, 'seconds_left': 600, 'gpus': ['gpu1']}
    status = {
        'current_model': 'qwen38-gsq',
        'default_model': 'qwen38-gsq',
        'model_gpus': {'swift27b': ['gpu0'], 'qwen38-gsq': ['gpu1'], 'dual': ['gpu0', 'gpu1']},
        'resident_slots': {
            'gpu0': {'model': 'swift27b', 'gpus': ['gpu0'], 'healthy': True, 'backend_load': {'admitted': 0}},
            'gpu1': {'model': 'qwen38-gsq', 'gpus': ['gpu1'], 'healthy': True, 'backend_load': {'admitted': 0}},
        },
        'gpu_coordination': {
            'enabled': True, 'multi_gpu': True, 'default_gpu': 'gpu1',
            'held': True, 'owner': {'kind': 'text', 'reason': 'bench'}, 'queue': [],
            'reservation': res,
            'gpus': {
                'gpu0': {'enabled': True, 'held': False, 'owner': None, 'queue': []},
                'gpu1': {'enabled': True, 'held': True, 'owner': {'kind': 'text', 'reason': 'bench'},
                         'queue': [], 'reservation': res, 'eta_seconds': 600},
            },
        },
    }
    text = gpu.describe(status)
    assert '[gpu0] GPU free; model loaded: swift27b' in text
    assert 'reserved for bench by acer' in text and text.count('reserved for bench by acer') == 1

    monkeypatch.setattr('relay.challenger.local', lambda deployment: True)
    monkeypatch.delenv('TARE_GPU_RESERVATION_ID', raising=False)
    monkeypatch.setattr('urllib.request.urlopen', lambda url, timeout: io.StringIO(json.dumps(status)))
    dep = lambda model: {'native_profile': {'endpoint': 'http://127.0.0.1:8080/v1', 'model': model}}
    # Disjoint gpu0 stays FREE while gpu1 and dual-GPU models are GPU_RESERVED!
    assert turn_engine.local_gpu_busy(dep('swift27b')) is None
    assert turn_engine.local_gpu_busy(dep('qwen38-gsq')).diagnostic['code'] == 'GPU_RESERVED'
    assert turn_engine.local_gpu_busy(dep('dual')).diagnostic['code'] == 'GPU_RESERVED'
    # Holder of the reservation passes on gpu1 too.
    monkeypatch.setenv('TARE_GPU_RESERVATION_ID', 'r1')
    assert turn_engine.local_gpu_busy(dep('qwen38-gsq')) is None

    # CLI --gpu forwards parsed list through real compute_plane.gpu_lease_client.hold (not a **kw stub).
    from compute_plane import gpu_lease_client as lease_client
    monkeypatch.setenv(gpu.TOKEN, 'tok')
    monkeypatch.setattr('relay.native_catalog.local_gateway', lambda: 'http://127.0.0.1:8080')
    wire_calls = []
    def fake_call(origin, path, token, body, *, method='POST', timeout=30):
        wire_calls.append((method, path, body))
        if method == 'POST' and path == '/v1/gpu/reservations':
            return 201, {'id': 'r1', 'secret': 'sec', 'fence': 1, 'hard_until': 1000, 'gpus': body.get('gpus')}, {}
        return 200, {}, {}
    monkeypatch.setattr(lease_client, '_call', fake_call)
    monkeypatch.setattr('subprocess.call', lambda cmd, env=None: 0)
    assert gpu.main(['run', 'bench', '10m', '--gpu', 'gpu1', '--', 'echo', 'ok']) == 0
    assert wire_calls[0][2]['gpus'] == ['gpu1']
    assert wire_calls[-1][0] == 'DELETE'
    assert 'GPU (gpu1) reserved for bench' in capsys.readouterr().err
