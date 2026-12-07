"""Comfy execution-boundary tests without importing torch or using a GPU."""
from contextlib import contextmanager
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tare_node import comfy_gpu


@pytest.fixture
def rig(monkeypatch):
    events = []

    class Lease:
        active = False
        cancel_wait = False

        @contextmanager
        def hold(self, kind, request_id, *, cancelled=None):
            assert kind == 'image'
            if self.cancel_wait:
                memory.interrupted = True
                assert cancelled()
                raise InterruptedError()
            self.active = True
            events.append('acquired')
            try:
                yield {'nonce': 'receipt'}
            finally:
                events.append('released')
                self.active = False

        def status(self):
            return {'active': self.active}

    class Memory:
        interrupted = False
        current_loaded_models = []
        fail_cleanup = False

        class InterruptProcessingException(BaseException):
            pass

        def interrupt_current_processing(self, flag):
            self.interrupted = flag

        def processing_interrupted(self):
            return self.interrupted

        def synchronize(self):
            assert lease.active
            events.append('sync')

        def unload_all_models(self):
            assert lease.active
            events.append('unload')
            if self.fail_cleanup:
                raise RuntimeError('fixture cleanup failed')

        def soft_empty_cache(self, force):
            assert lease.active and force
            events.append('empty')

    class Executor:
        fail = False

        def __init__(self):
            self.server = SimpleNamespace(client_id=None)
            self.reset()

        def reset(self):
            self.success = True
            self.status_messages = []
            self.history_result = {}
            events.append('reset')

        def add_message(self, kind, data, broadcast):
            self.status_messages.append((kind, data))

        def execute(self, prompt, prompt_id, extra_data, execute_outputs):
            assert lease.active and events.index('yield_text') < len(events)
            events.append('execute')
            if self.fail:
                raise RuntimeError('fixture node failed')
            self.success = True
            self.history_result = {'outputs': {'image': 'kept'}}
            self.add_message('execution_success', {'prompt_id': prompt_id}, False)

    lease, memory = Lease(), Memory()

    def yield_backend(url, nonce):
        assert lease.active and nonce == 'receipt'
        events.append('yield_text')

    monkeypatch.setattr(comfy_gpu, 'yield_text_backend', yield_backend)
    execution = SimpleNamespace(PromptExecutor=Executor)
    coordinator = comfy_gpu.ComfyCoordinator(lease, 'http://127.0.0.1:8080')
    coordinator.install_executor(execution, memory)
    return SimpleNamespace(events=events, lease=lease, memory=memory,
                           coordinator=coordinator, execution=execution, executor=Executor())


@pytest.mark.parametrize('origin', ['browser', 'api'])
def test_job_unloads_text_then_images_and_preserves_history(rig, origin):
    rig.executor.execute({}, origin, {'client_id': origin}, [])
    assert rig.executor.success
    assert rig.executor.history_result == {'outputs': {'image': 'kept'}}
    assert rig.executor.status_messages[-1][0] == 'execution_success'
    assert rig.events.index('yield_text') < rig.events.index('execute') < rig.events.index('unload')
    assert rig.events[-2:] == ['empty', 'released']
    assert not rig.lease.active


def test_node_failure_still_cleans_up_before_release(rig):
    rig.executor.fail = True
    rig.executor.execute({}, 'job')
    assert not rig.executor.success
    assert rig.executor.status_messages[-1][0] == 'execution_error'
    assert rig.events[-2:] == ['empty', 'released']


def test_cancel_while_waiting_does_not_execute_or_clear_cancellation(rig):
    rig.lease.cancel_wait = True
    rig.executor.execute({}, 'job')
    assert 'execute' not in rig.events and 'yield_text' not in rig.events
    assert rig.executor.status_messages[-1][0] == 'execution_interrupted'
    assert rig.memory.interrupted


def test_cleanup_failure_retains_lease_and_refuses_next_job(rig):
    rig.memory.fail_cleanup = True
    rig.executor.execute({}, 'one')
    assert rig.lease.active and not rig.executor.success
    assert rig.coordinator.status()['cleanup_blocked']
    assert rig.executor.history_result == {'outputs': {'image': 'kept'}}
    rig.executor.execute({}, 'two')
    assert rig.events.count('execute') == 1
    assert not rig.executor.success and rig.lease.active
    # Test teardown only: real quarantine lasts until the managed process exits.
    rig.coordinator.quarantine.pop().__exit__(None, None, None)


def test_changed_executor_cannot_silently_bypass_coordination(rig):
    rig.execution.PromptExecutor.execute = lambda *a: None
    with pytest.raises(RuntimeError, match='replaced'):
        rig.coordinator.verify_executor(rig.execution)


@pytest.mark.parametrize('gateway', ['http://gpu-node:8080', 'https://127.0.0.1',
                                     'http://user:pass@127.0.0.1', 'http://127.0.0.1/path'])
def test_internal_release_requires_loopback_gateway(gateway):
    with pytest.raises(ValueError, match='loopback'):
        comfy_gpu.yield_text_backend(gateway, 'nonce')


def test_prompt_uses_secondary_gpu_classification():
    normal = {
        '1': {'class_type': 'CheckpointLoaderSimple', 'inputs': {'ckpt_name': 'sdxl.safetensors'}},
        '2': {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'flux.safetensors', 'device': 'cuda:0'}},
        '3': {'class_type': 'KSampler', 'inputs': {'steps': 20}},
    }
    assert comfy_gpu.prompt_uses_secondary_gpu(normal) is False

    distorch = {
        '1': {'class_type': 'UNETLoaderDisTorch2MultiGPU', 'inputs': {'device': 'cuda:0', 'virtual_vram_gb': 14.0}},
    }
    assert comfy_gpu.prompt_uses_secondary_gpu(distorch) is True

    clip_multi = {
        '1': {'class_type': 'CLIPLoaderMultiGPU', 'inputs': {'device': 'cuda:1'}},
    }
    assert comfy_gpu.prompt_uses_secondary_gpu(clip_multi) is True

    custom_cuda1 = {
        '1': {'class_type': 'MiniMaxH3Loader', 'inputs': {'allocations': 'cuda:0,20gb;cuda:1,14gb'}},
    }
    assert comfy_gpu.prompt_uses_secondary_gpu(custom_cuda1) is True

    assert comfy_gpu.prompt_uses_secondary_gpu(None) is True


def test_multi_gpu_coordinator_locks_primary_for_normal_and_all_for_offload(tmp_path, monkeypatch):
    from tare_node.gpu_lease import MultiGpuLease, _get_fcntl

    if _get_fcntl() is None:
        pytest.skip('fcntl flock requires POSIX')

    l0 = tmp_path / 'gpu-0.lock'
    l1 = tmp_path / 'gpu-1.lock'
    lease = MultiGpuLease({'gpu0': l0, 'gpu1': l1}, default_gpu='gpu1', image_gpu='gpu1')
    yielded = []
    held_during_exec = []

    class Memory:
        interrupted = False
        current_loaded_models = []

        class InterruptProcessingException(BaseException):
            pass

        def interrupt_current_processing(self, flag):
            self.interrupted = flag

        def processing_interrupted(self):
            return self.interrupted

        def synchronize(self):
            pass

        def unload_all_models(self):
            pass

        def soft_empty_cache(self, force):
            assert force

    class Executor:
        def __init__(self):
            self.server = SimpleNamespace(client_id=None)
            self.reset()

        def reset(self):
            self.success = True
            self.status_messages = []
            self.history_result = {}

        def add_message(self, kind, data, broadcast):
            self.status_messages.append((kind, data))

        def execute(self, prompt, prompt_id, extra_data, execute_outputs):
            st = lease.status()
            held_during_exec.append({g: bool(st['gpus'][g]['held']) for g in ('gpu0', 'gpu1')})
            self.success = True

    monkeypatch.setattr(
        comfy_gpu,
        'yield_text_backend',
        lambda url, nonce, *, gpu_id=None: yielded.append((gpu_id, nonce)),
    )
    cleared_all = []
    monkeypatch.setattr(comfy_gpu, '_clear_all_cuda_devices', lambda: cleared_all.append(True))
    execution = SimpleNamespace(PromptExecutor=Executor)
    coord = comfy_gpu.ComfyCoordinator(lease, 'http://127.0.0.1:8080', primary_gpu='gpu1')
    coord.install_executor(execution, Memory())

    st0 = coord.status()
    assert st0['primary_gpu'] == 'gpu1'
    assert Path(st0['gpu']['path']).resolve() == l1.resolve()

    ex = Executor()
    # 1. Normal workflow: locks ONLY gpu1 (3090), leaves gpu0 (5070 Ti) free AND does not touch secondary CUDA cleanup!
    ex.execute({'1': {'class_type': 'UNETLoader', 'inputs': {'unet_name': 'a.safetensors'}}}, 'job-normal', {}, [])
    assert ex.success
    assert held_during_exec[-1] == {'gpu0': False, 'gpu1': True}
    assert [g for g, _ in yielded] == ['gpu1']
    assert cleared_all == []

    yielded.clear()
    # 2. Multi-GPU DisTorch2 workflow: locks BOTH gpu0 and gpu1, yields both, AND clears all active CUDA caches!
    ex.execute(
        {'1': {'class_type': 'UNETLoaderDisTorch2MultiGPU', 'inputs': {'device': 'cuda:0', 'virtual_vram_gb': 14}}},
        'job-video', {}, [],
    )
    assert ex.success
    assert held_during_exec[-1] == {'gpu0': True, 'gpu1': True}
    assert [g for g, _ in yielded] == ['gpu0', 'gpu1']
    assert cleared_all == [True]
    assert lease.leases['gpu0'].status()['held'] is False
    assert lease.leases['gpu1'].status()['held'] is False
