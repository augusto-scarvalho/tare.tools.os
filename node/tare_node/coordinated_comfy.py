#!/usr/bin/env python3
"""Run the installed ComfyUI normally, with mandatory shared GPU admission."""
from __future__ import annotations

import argparse
import hashlib
import importlib.abc
import importlib.machinery
import json
import os
from pathlib import Path
import re
import runpy
import sys
from uuid import uuid4

from tare_node.comfy_gpu import ComfyCoordinator, release_models, yield_text_backend
from tare_node.gpu_lease import MultiGpuLease, SharedGpuLease, parse_gpu_locks

_NUMERIC_GPU_RE = re.compile(r'^(?:gpu)?([0-9]+)$')
_UUID_GPU_RE = re.compile(r'^(?:GPU-[0-9A-Za-z-]+|MIG-(?:GPU-)?[0-9A-Za-z-]+(?:/[0-9]+/[0-9]+)?)$')
_STARTUP_QUARANTINE = []


def configure_multi_gpu_cuda_env(gpu_ids, primary_gpu, env=None):
    """Ensure ComfyUI's visible CUDA devices stay strictly within the locked GPUs with `primary_gpu` at cuda:0."""
    target = os.environ if env is None else env
    ordered = [primary_gpu, *[g for g in gpu_ids if g != primary_gpu]]
    parsed = []
    for gpu_id in ordered:
        match = _NUMERIC_GPU_RE.fullmatch(gpu_id)
        parsed.append(match.group(1) if match is not None else None)
    explicit = target.get('CUDA_VISIBLE_DEVICES')
    if explicit is None:
        if any(idx is None for idx in parsed):
            raise ValueError(
                f'multi-GPU ComfyUI locks {list(gpu_ids)} require CUDA_VISIBLE_DEVICES or numeric gpuN ids'
            )
        if target.get('CUDA_DEVICE_ORDER') not in (None, 'PCI_BUS_ID'):
            raise ValueError('derived multi-GPU CUDA_VISIBLE_DEVICES requires CUDA_DEVICE_ORDER=PCI_BUS_ID')
        target['CUDA_VISIBLE_DEVICES'] = ','.join(parsed)
        target['CUDA_DEVICE_ORDER'] = 'PCI_BUS_ID'
        return
    raw_tokens = [item.strip() for item in explicit.split(',')]
    if not explicit.strip() or any(not tok for tok in raw_tokens):
        raise ValueError(
            'CUDA_VISIBLE_DEVICES must be a non-empty comma-separated device list in multi-GPU ComfyUI mode'
        )
    if len(set(raw_tokens)) != len(raw_tokens):
        raise ValueError(f'CUDA_VISIBLE_DEVICES={explicit!r} contains duplicate GPU entries')
    if len(raw_tokens) > len(ordered):
        raise ValueError(
            f'CUDA_VISIBLE_DEVICES={explicit!r} exposes {len(raw_tokens)} GPUs, '
            f'exceeding the {len(ordered)} locked GPUs {list(ordered)}'
        )
    if all(tok.isdigit() for tok in raw_tokens):
        if target.get('CUDA_DEVICE_ORDER') not in (None, 'PCI_BUS_ID'):
            raise ValueError('numeric CUDA_VISIBLE_DEVICES in multi-GPU ComfyUI requires CUDA_DEVICE_ORDER=PCI_BUS_ID')
        if any(idx is None for idx in parsed):
            raise ValueError(
                f'numeric CUDA_VISIBLE_DEVICES={explicit!r} requires numeric gpuN lock ids, got {list(gpu_ids)}'
            )
        if raw_tokens[0] != parsed[0]:
            raise ValueError(
                f'CUDA_VISIBLE_DEVICES={explicit!r} maps cuda:0 to GPU {raw_tokens[0]}, '
                f'not primary GPU {primary_gpu!r} (index {parsed[0]})'
            )
        allowed = set(parsed)
        unexpected = [tok for tok in raw_tokens if tok not in allowed]
        if unexpected:
            raise ValueError(
                f'CUDA_VISIBLE_DEVICES={explicit!r} exposes unlocked GPU(s) {unexpected}; '
                f'locked GPUs are {list(ordered)} (indices {parsed})'
            )
    elif not all(_UUID_GPU_RE.fullmatch(tok) for tok in raw_tokens):
        raise ValueError(
            f'CUDA_VISIBLE_DEVICES={explicit!r} must list either numeric PCI_BUS_ID indices '
            f'or GPU-/MIG- UUIDs in multi-GPU ComfyUI mode'
        )
    target.setdefault('CUDA_DEVICE_ORDER', 'PCI_BUS_ID')

class AfterImport(importlib.abc.MetaPathFinder):
    def __init__(self, root, callbacks):
        self.root = root
        self.callbacks = callbacks

    def find_spec(self, fullname, path=None, target=None):
        callback = self.callbacks.get(fullname)
        if callback is None:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or Path(spec.origin).resolve() != self.root / (fullname + '.py'):
            raise ImportError('Unexpected ComfyUI module origin: ' + fullname)
        original = spec.loader

        class Loader(importlib.abc.Loader):
            def create_module(self, spec):
                return original.create_module(spec)

            def exec_module(self, module):
                original.exec_module(module)
                callback(module)

        spec.loader = Loader()
        return spec


def verify_sources(root, manifest):
    expected = json.loads(manifest.read_text())
    paths = {'main.py', 'execution.py', 'server.py', 'comfy/model_management.py'}
    if set(expected) != paths:
        raise ValueError('A complete ComfyUI compatibility manifest is required.')
    for name, digest in expected.items():
        path = root / name
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('ComfyUI changed; review GPU integration before starting: ' + name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--comfy-root', type=Path, required=True)
    parser.add_argument('--gateway', default='http://127.0.0.1:8080')
    lock_group = parser.add_mutually_exclusive_group(required=True)
    lock_group.add_argument('--gpu-lock')
    lock_group.add_argument('--gpu-locks',
                            help="multi-GPU lock map 'gpu0=/path/gpu-0.lock,gpu1=/path/gpu-1.lock'")
    parser.add_argument('--primary-gpu', default=None,
                        help='primary GPU id for single-GPU ComfyUI jobs (with --gpu-locks)')
    parser.add_argument('--gpu-wait', type=float, default=600)
    parser.add_argument('--source-manifest', type=Path, required=True)
    parser.add_argument('--history-snapshot', type=Path)
    parser.add_argument('comfy_args', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.primary_gpu and not args.gpu_locks:
        parser.error('--primary-gpu requires --gpu-locks')
    root = args.comfy_root.resolve(strict=True)
    verify_sources(root, args.source_manifest)
    history = None
    if args.history_snapshot and args.history_snapshot.exists():
        raw = args.history_snapshot.read_bytes()
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError('ComfyUI history snapshot exceeded its limit.')
        history = json.loads(raw)
        if not isinstance(history, dict):
            raise ValueError('ComfyUI history snapshot must be an object.')
    if args.gpu_locks:
        locks_map = parse_gpu_locks(args.gpu_locks)
        lease = MultiGpuLease(locks_map, default_gpu=args.primary_gpu, image_gpu=args.primary_gpu,
                              timeout=args.gpu_wait)
        coordinator = ComfyCoordinator(lease, args.gateway, primary_gpu=args.primary_gpu)
        configure_multi_gpu_cuda_env(list(lease.leases), coordinator.primary_gpu or lease.image_gpu)
        startup = coordinator.lease.hold('image', 'comfy-startup-' + uuid4().hex, gpus='all')
    else:
        coordinator = ComfyCoordinator(SharedGpuLease(args.gpu_lock, timeout=args.gpu_wait), args.gateway)
        startup = coordinator.lease.hold('image', 'comfy-startup-' + uuid4().hex)
    receipt = startup.__enter__()
    released = False
    hook = None
    try:
        if isinstance(receipt, dict) and 'nonces' in receipt and 'gpus' in receipt:
            for gpu_id in receipt['gpus']:
                yield_text_backend(args.gateway, receipt['nonces'][gpu_id], gpu_id=gpu_id)
        else:
            yield_text_backend(args.gateway, receipt['nonce'])

        def install_execution(module):
            coordinator.install_executor(module, sys.modules['comfy.model_management'])

        def install_server(module):
            constructor = module.PromptServer.__init__
            start = module.PromptServer.start_multi_address

            def init(server, *positional, **keywords):
                constructor(server, *positional, **keywords)
                if history is not None:
                    with server.prompt_queue.mutex:
                        server.prompt_queue.history.update(history)

                async def status(request):
                    from aiohttp import web
                    return web.json_response(coordinator.status())

                server.routes.get('/tare/gpu/status')(status)

            async def start_managed(server, *positional, **keywords):
                nonlocal released
                coordinator.verify_executor(sys.modules['execution'])
                if not released:
                    release_models(sys.modules['comfy.model_management'])
                    startup.__exit__(None, None, None)
                    released = True
                result = await start(server, *positional, **keywords)
                if history is not None and args.history_snapshot.exists():
                    # Consume only after a successful bind. Keep the private
                    # backup, without re-importing deleted history on restart.
                    args.history_snapshot.rename(args.history_snapshot.with_suffix('.imported.json'))
                return result

            module.PromptServer.__init__ = init
            module.PromptServer.start_multi_address = start_managed

        hook = AfterImport(root, {'execution': install_execution, 'server': install_server})
        sys.meta_path.insert(0, hook)
        sys.path.insert(0, str(root))
        arguments = args.comfy_args
        if arguments[:1] == ['--']:
            arguments = arguments[1:]
        sys.argv = [str(root / 'main.py'), *arguments]
        runpy.run_path(str(root / 'main.py'), run_name='__main__')
    finally:
        if hook in sys.meta_path:
            sys.meta_path.remove(hook)
        if not released:
            # Startup may have allocated VRAM before failing. Keep the lease
            # alive until process exit instead of promising successful cleanup.
            coordinator.quarantine.append(startup)
            _STARTUP_QUARANTINE.append(coordinator)


if __name__ == '__main__':
    main()
