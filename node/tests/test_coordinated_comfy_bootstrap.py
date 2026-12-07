"""Exercise the real launcher against a small Comfy-compatible module tree."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('comfy_bootstrap_fixture', ROOT/'tare_node/coordinated_comfy.py')
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path/'comfy-root'; root.mkdir()
    (root/'comfy').mkdir()
    (root/'comfy/__init__.py').write_text('')
    (root/'comfy/model_management.py').write_text('')
    (root/'execution.py').write_text('import comfy.model_management\nclass PromptExecutor:\n def execute(self,*args): pass\n')
    (root/'server.py').write_text('''class Routes:
 def get(self, path):
  assert path == '/tare/gpu/status'
  return lambda function: function
class PromptServer:
 def __init__(self):
  import threading
  from types import SimpleNamespace
  self.routes=Routes()
  self.prompt_queue=SimpleNamespace(mutex=threading.RLock(),history={})
 async def start_multi_address(self):
  import builtins
  builtins.comfy_bootstrap_events.append('listening')
''')
    (root/'main.py').write_text('''import asyncio,execution,server
assert hasattr(execution.PromptExecutor.execute, '__wrapped__')
asyncio.run(server.PromptServer().start_multi_address())
''')
    manifest = tmp_path/'sources.json'

    def seal():
        manifest.write_text(json.dumps({name:hashlib.sha256((root/name).read_bytes()).hexdigest()
            for name in ('main.py','server.py','execution.py','comfy/model_management.py')}))

    seal()
    events = []
    import builtins
    monkeypatch.setattr(builtins, 'comfy_bootstrap_events', events, raising=False)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setattr(sys, 'argv', list(sys.argv))
    for name in ('execution','server','comfy','comfy.model_management'):
        monkeypatch.delitem(sys.modules, name, raising=False)

    class Lease:
        def __init__(self, *args, **kwargs): pass
        @contextmanager
        def hold(self, kind, request_id):
            events.append('acquired')
            try: yield {'nonce':'test'}
            finally: events.append('released')

    monkeypatch.setattr(bootstrap, 'SharedGpuLease', Lease)
    monkeypatch.setattr(bootstrap, 'yield_text_backend', lambda *args: events.append('yield_text'))
    monkeypatch.setattr(bootstrap, 'release_models', lambda *args: events.append('cleanup'))
    argv=['--comfy-root',str(root),'--gpu-lock',str(tmp_path/'gpu.lock'),
          '--source-manifest',str(manifest),'--','--port','8188']
    yield root, argv, events, seal
    for name in ('execution','server','comfy','comfy.model_management'):
        sys.modules.pop(name, None)
    for coordinator in bootstrap._STARTUP_QUARANTINE:
        for context in coordinator.quarantine:
            context.__exit__(None, None, None)
    bootstrap._STARTUP_QUARANTINE.clear()


def test_bootstrap_coordinates_startup_before_listening(installation):
    _, argv, events, _ = installation
    bootstrap.main(argv)
    assert events == ['acquired','yield_text','cleanup','released','listening']


def test_changed_upstream_source_refuses_before_gpu_acquisition(installation):
    root, argv, events, _ = installation
    (root/'execution.py').write_text('raise AssertionError("must not import")')
    with pytest.raises(ValueError, match='ComfyUI changed'):
        bootstrap.main(argv)
    assert not events


def test_custom_node_cannot_replace_executor_and_start_unmanaged(installation):
    root, argv, events, seal = installation
    (root/'main.py').write_text('''import asyncio,execution,server
execution.PromptExecutor.execute=lambda *args: None
asyncio.run(server.PromptServer().start_multi_address())
''')
    seal()
    with pytest.raises(RuntimeError, match='replaced'):
        bootstrap.main(argv)
    assert events == ['acquired','yield_text']
    assert bootstrap._STARTUP_QUARANTINE


def test_completed_history_is_imported_once_after_successful_bind(installation):
    root, argv, events, seal = installation
    snapshot=root.parent/'history.json'
    snapshot.write_text(json.dumps({'prior-job':{'outputs':{'saved':True}}}))
    (root/'main.py').write_text("import asyncio,execution,server\ns=server.PromptServer()\nassert s.prompt_queue.history['prior-job']['outputs']['saved'] is True\nasyncio.run(s.start_multi_address())\n")
    seal()
    i=argv.index('--'); argv[i:i]=['--history-snapshot',str(snapshot)]
    bootstrap.main(argv)
    assert not snapshot.exists()
    assert json.loads(snapshot.with_suffix('.imported.json').read_text())['prior-job']['outputs']['saved']
    assert events[-1]=='listening'


def test_bootstrap_multi_gpu_acquires_all_locks_on_startup_and_yields_each(installation, monkeypatch, tmp_path):
    root, _, events, _ = installation
    yielded = []

    class FakeMultiLease:
        def __init__(self, locks, *, default_gpu=None, image_gpu=None, timeout=600):
            self.leases = locks
            self.image_gpu = image_gpu or sorted(locks)[0]
            self.path = locks[self.image_gpu]

        @contextmanager
        def hold(self, kind, request_id, *, gpus='all', cancelled=None):
            assert gpus == 'all'
            events.append(('acquired', sorted(self.leases)))
            try:
                yield {
                    'gpus': sorted(self.leases),
                    'nonces': {g: f'nonce-{g}' for g in self.leases},
                }
            finally:
                events.append(('released', sorted(self.leases)))

        def status(self):
            return {'enabled': True, 'path': str(self.path), 'multi_gpu': True}

    monkeypatch.setattr(bootstrap, 'MultiGpuLease', FakeMultiLease)
    monkeypatch.setattr(
        bootstrap,
        'yield_text_backend',
        lambda gw, nonce, *, gpu_id=None: yielded.append((gpu_id, nonce)),
    )
    monkeypatch.delenv('CUDA_VISIBLE_DEVICES', raising=False)
    monkeypatch.delenv('CUDA_DEVICE_ORDER', raising=False)
    argv = [
        '--comfy-root', str(root),
        '--gpu-locks', f"gpu0={tmp_path/'gpu-0.lock'},gpu1={tmp_path/'gpu-1.lock'}",
        '--primary-gpu', 'gpu1',
        '--source-manifest', str(tmp_path/'sources.json'),
        '--', '--port', '8188',
    ]
    bootstrap.main(argv)
    import os as _os
    assert _os.environ['CUDA_VISIBLE_DEVICES'] == '1,0'
    assert _os.environ['CUDA_DEVICE_ORDER'] == 'PCI_BUS_ID'
    assert yielded == [('gpu0', 'nonce-gpu0'), ('gpu1', 'nonce-gpu1')]
    assert events == [
        ('acquired', ['gpu0', 'gpu1']),
        'cleanup',
        ('released', ['gpu0', 'gpu1']),
        'listening',
    ]


def test_configure_multi_gpu_cuda_env_validates_primary_mapping():
    env = {}
    bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu1', env)
    assert env == {'CUDA_VISIBLE_DEVICES': '1,0', 'CUDA_DEVICE_ORDER': 'PCI_BUS_ID'}

    # Explicit matching numeric list (including valid subset starting at primary) is accepted.
    subset_env = {'CUDA_VISIBLE_DEVICES': '1'}
    bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu1', subset_env)
    assert subset_env == {'CUDA_VISIBLE_DEVICES': '1', 'CUDA_DEVICE_ORDER': 'PCI_BUS_ID'}

    # Explicit mismatched primary GPU must fail closed.
    with pytest.raises(ValueError, match='not primary GPU'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu1', {'CUDA_VISIBLE_DEVICES': '0,1'})

    # Explicit mask exposing any unlocked secondary GPU (e.g. 0,2 with locks gpu0,gpu1) must fail closed.
    with pytest.raises(ValueError, match='exposes unlocked GPU'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu0', {'CUDA_VISIBLE_DEVICES': '0,2'})
    with pytest.raises(ValueError, match='exposes unlocked GPU'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu1', {'CUDA_VISIBLE_DEVICES': '1,2'})

    # More visible GPUs than locks, duplicates, trailing/empty tokens, mixed tokens, or wrong device order fail closed.
    with pytest.raises(ValueError, match='exceeding'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu0', {'CUDA_VISIBLE_DEVICES': '0,1,2'})
    with pytest.raises(ValueError, match='duplicate'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu0', {'CUDA_VISIBLE_DEVICES': '0,0'})
    with pytest.raises(ValueError, match='non-empty comma-separated'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu0', {'CUDA_VISIBLE_DEVICES': '0,'})
    with pytest.raises(ValueError, match='either numeric PCI_BUS_ID indices or GPU-/MIG- UUIDs'):
        bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu0', {'CUDA_VISIBLE_DEVICES': '0,GPU-abc'})
    with pytest.raises(ValueError, match='exceeding'):
        bootstrap.configure_multi_gpu_cuda_env(
            ['gpu0', 'gpu1'], 'gpu1', {'CUDA_VISIBLE_DEVICES': 'GPU-a,GPU-b,GPU-c'},
        )
    with pytest.raises(ValueError, match='PCI_BUS_ID'):
        bootstrap.configure_multi_gpu_cuda_env(
            ['gpu0', 'gpu1'], 'gpu0', {'CUDA_VISIBLE_DEVICES': '0,1', 'CUDA_DEVICE_ORDER': 'FASTEST_FIRST'},
        )
    with pytest.raises(ValueError, match='requires numeric gpuN lock ids'):
        bootstrap.configure_multi_gpu_cuda_env(['alpha', 'beta'], 'alpha', {'CUDA_VISIBLE_DEVICES': '0,1'})

    # Explicit UUID list (including MIG-GPU-<uuid>/<gi>/<ci>) matching lock count is preserved and gets PCI_BUS_ID.
    uuid_env = {'CUDA_VISIBLE_DEVICES': 'GPU-primary-UUID,GPU-secondary-UUID'}
    bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu1', uuid_env)
    assert uuid_env == {'CUDA_VISIBLE_DEVICES': 'GPU-primary-UUID,GPU-secondary-UUID', 'CUDA_DEVICE_ORDER': 'PCI_BUS_ID'}
    mig_env = {'CUDA_VISIBLE_DEVICES': 'MIG-GPU-1234abcd-5678/0/0,MIG-GPU-90ef1234-5678/1/0'}
    bootstrap.configure_multi_gpu_cuda_env(['gpu0', 'gpu1'], 'gpu0', mig_env)
    assert mig_env == {
        'CUDA_VISIBLE_DEVICES': 'MIG-GPU-1234abcd-5678/0/0,MIG-GPU-90ef1234-5678/1/0',
        'CUDA_DEVICE_ORDER': 'PCI_BUS_ID',
    }


def test_bootstrap_rejects_unlocked_secondary_cuda_mask_before_starting_comfy(installation, monkeypatch, tmp_path):
    root, _, events, _ = installation

    class FakeMultiLease:
        def __init__(self, locks, *, default_gpu=None, image_gpu=None, timeout=600):
            self.leases = locks
            self.image_gpu = image_gpu or sorted(locks)[0]
            self.path = locks[self.image_gpu]

        @contextmanager
        def hold(self, kind, request_id, *, gpus='all', cancelled=None):
            events.append(('acquired', sorted(self.leases)))
            try:
                yield {'gpus': sorted(self.leases), 'nonces': {g: f'n-{g}' for g in self.leases}}
            finally:
                events.append(('released', sorted(self.leases)))

        def status(self):
            return {'enabled': True, 'path': str(self.path), 'multi_gpu': True}

    monkeypatch.setattr(bootstrap, 'MultiGpuLease', FakeMultiLease)
    monkeypatch.setenv('CUDA_VISIBLE_DEVICES', '0,2')
    monkeypatch.delenv('CUDA_DEVICE_ORDER', raising=False)
    argv = [
        '--comfy-root', str(root),
        '--gpu-locks', f"gpu0={tmp_path/'gpu-0.lock'},gpu1={tmp_path/'gpu-1.lock'}",
        '--primary-gpu', 'gpu0',
        '--source-manifest', str(tmp_path/'sources.json'),
        '--', '--port', '8188',
    ]
    with pytest.raises(ValueError, match='exposes unlocked GPU'):
        bootstrap.main(argv)
    assert events == []
