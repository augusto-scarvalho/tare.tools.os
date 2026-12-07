"""Coordinate the managed ComfyUI executor with the local text gateway.

The lease covers execution and GPU cleanup. A failed cleanup retains ownership
until the ComfyUI process exits; elapsed time is never proof of released VRAM.
"""
from __future__ import annotations

import functools
import gc
import json
import re
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from tare_node.gpu_lease import MultiGpuLease

_MULTI_GPU_CLASS_TOKENS = (
    'multigpu',
    'distorch',
    'deviceoverride',
    'override_device',
    'device_selector',
)
_SECONDARY_CUDA_RE = re.compile(r'\bcuda:[1-9][0-9]*\b', re.IGNORECASE)


def _contains_secondary_cuda(value) -> bool:
    if isinstance(value, str):
        return bool(_SECONDARY_CUDA_RE.search(value))
    if isinstance(value, dict):
        return any(_contains_secondary_cuda(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_secondary_cuda(v) for v in value)
    return False


def prompt_uses_secondary_gpu(prompt) -> bool:
    """Return True when a ComfyUI prompt may allocate on a secondary GPU (fail-safe on non-dict prompts)."""
    if not isinstance(prompt, dict):
        return True
    for node in prompt.values():
        if not isinstance(node, dict):
            continue
        class_type = node.get('class_type')
        if isinstance(class_type, str):
            lowered = class_type.lower()
            if any(token in lowered for token in _MULTI_GPU_CLASS_TOKENS):
                return True
        if _contains_secondary_cuda(node.get('inputs')):
            return True
    return False


def yield_text_backend(gateway, nonce, *, gpu_id=None):
    parsed = urlsplit(gateway)
    if (parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', '::1'}
            or parsed.username or parsed.password or parsed.path not in {'', '/'}
            or parsed.query or parsed.fragment):
        raise ValueError('GPU coordination requires a loopback HTTP gateway.')
    body = {'nonce': nonce} if gpu_id is None else {'nonce': nonce, 'gpu_id': gpu_id}
    request = Request(gateway.rstrip('/') + '/internal/gpu/yield',
                      data=json.dumps(body).encode(),
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=110) as response:
        raw = response.read(4097)
        if len(raw) > 4096:
            raise ValueError('GPU release response exceeded its limit.')
        receipt = json.loads(raw)
    if receipt.get('status') != 'released' or receipt.get('backend_pid') is not None:
        raise ValueError('Text backend release was not confirmed.')


def yield_text_backends(gateway, receipt):
    """Yield every GPU covered by a single- or multi-GPU lease receipt."""
    if isinstance(receipt, dict) and 'nonces' in receipt and 'gpus' in receipt:
        for gpu_id in receipt['gpus']:
            yield_text_backend(gateway, receipt['nonces'][gpu_id], gpu_id=gpu_id)
        return
    yield_text_backend(gateway, receipt['nonce'])


def _clear_all_cuda_devices() -> None:
    """Synchronize and empty allocator caches on every active CUDA device after a multi-GPU job."""
    torch = sys.modules.get('torch')
    if torch is None or not hasattr(torch, 'cuda') or not torch.cuda.is_available():
        return
    count = torch.cuda.device_count()
    if count <= 1:
        return
    for idx in range(count):
        # Never initialize a CUDA context on a secondary GPU that allocated nothing.
        if idx > 0 and torch.cuda.memory_reserved(idx) == 0 and torch.cuda.memory_allocated(idx) == 0:
            continue
        with torch.cuda.device(idx):
            torch.cuda.synchronize(idx)
            torch.cuda.empty_cache()
            if hasattr(torch.cuda, 'ipc_collect'):
                torch.cuda.ipc_collect()


def release_models(memory, executor=None, *, clear_all_cuda: bool = False):
    """Discard executor GPU caches while preserving the completed job history."""
    memory.synchronize()
    memory.unload_all_models()
    if executor is not None:
        saved = {name: getattr(executor, name) for name in
                 ('history_result', 'status_messages', 'success')}
        executor.reset()
        for name, value in saved.items():
            setattr(executor, name, value)
    gc.collect()
    memory.unload_all_models()
    memory.synchronize()
    memory.soft_empty_cache(force=True)
    if clear_all_cuda:
        _clear_all_cuda_devices()
    if memory.current_loaded_models:
        raise RuntimeError('ComfyUI still reports resident models after cleanup.')


class ComfyCoordinator:
    def __init__(self, lease, gateway, *, primary_gpu=None):
        self.lease = lease
        self.gateway = gateway
        if isinstance(lease, MultiGpuLease):
            self.primary_gpu = primary_gpu or lease.image_gpu
            if self.primary_gpu not in lease.leases:
                raise ValueError(f'Unknown primary GPU {self.primary_gpu!r} (known: {sorted(lease.leases)})')
        else:
            self.primary_gpu = None
        self.quarantine = []
        self.execute_wrapper = None

    def status(self):
        out = {'role': 'tare-comfy-gpu-coordinator',
               'cleanup_blocked': bool(self.quarantine),
               'gpu': self.lease.status()}
        if self.primary_gpu is not None:
            out['primary_gpu'] = self.primary_gpu
        return out

    def _report(self, executor, prompt_id, message, *, interrupted=False):
        executor.success = False
        if interrupted:
            executor.add_message('execution_interrupted', {
                'prompt_id': prompt_id, 'node_id': None, 'node_type': 'GpuCoordination',
                'executed': []}, broadcast=True)
        else:
            executor.add_message('execution_error', {
                'prompt_id': prompt_id, 'node_id': None, 'node_type': 'GpuCoordination',
                'executed': [], 'exception_message': message,
                'exception_type': 'GpuCoordinationError', 'traceback': [],
                'current_inputs': {}, 'current_outputs': []}, broadcast=True)

    def _gpus_for_prompt(self, prompt):
        if not isinstance(self.lease, MultiGpuLease):
            return None
        return 'all' if prompt_uses_secondary_gpu(prompt) else [self.primary_gpu]

    def install_executor(self, execution, memory):
        original = execution.PromptExecutor.execute
        if self.execute_wrapper is not None:
            raise RuntimeError('GPU executor was already installed.')

        @functools.wraps(original)
        def execute(executor, prompt, prompt_id, extra_data=None, execute_outputs=None):
            extra_data = {} if extra_data is None else extra_data
            execute_outputs = [] if execute_outputs is None else execute_outputs
            executor.status_messages = []
            executor.history_result = {'outputs': {}, 'meta': {}}
            executor.success = False
            executor.server.client_id = extra_data.get('client_id')
            if self.quarantine:
                self._report(executor, prompt_id,
                             'GPU cleanup is unconfirmed. Restart the managed ComfyUI service.')
                return
            memory.interrupt_current_processing(False)
            target_gpus = self._gpus_for_prompt(prompt)
            if target_gpus is not None:
                context = self.lease.hold('image', str(prompt_id), gpus=target_gpus,
                                          cancelled=memory.processing_interrupted)
            else:
                context = self.lease.hold('image', str(prompt_id),
                                          cancelled=memory.processing_interrupted)
            acquired = False
            try:
                receipt = context.__enter__()
                acquired = True
                yield_text_backends(self.gateway, receipt)
                if memory.processing_interrupted():
                    raise InterruptedError('Image job cancelled while waiting for the GPU.')
                return original(executor, prompt, prompt_id, extra_data, execute_outputs)
            except (InterruptedError, memory.InterruptProcessingException):
                self._report(executor, prompt_id, '', interrupted=True)
            except Exception as exc:
                self._report(executor, prompt_id,
                             f'GPU coordination failed ({type(exc).__name__}). Check gateway health and retry.')
            finally:
                if acquired:
                    try:
                        release_models(memory, executor, clear_all_cuda=(target_gpus == 'all'))
                    except BaseException:
                        # Keep the generator/context alive: its finalizer must not
                        # release ownership while model cleanup is unconfirmed.
                        self.quarantine.append(context)
                        self._report(executor, prompt_id,
                                     'GPU cleanup is unconfirmed. Restart the managed ComfyUI service.')
                    else:
                        context.__exit__(None, None, None)

        self.execute_wrapper = execute
        execution.PromptExecutor.execute = execute

    def verify_executor(self, execution):
        if execution.PromptExecutor.execute is not self.execute_wrapper:
            raise RuntimeError('The coordinated ComfyUI executor was replaced during startup.')
