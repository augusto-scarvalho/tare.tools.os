#!/usr/bin/env python3
"""OpenAI-compatible on-demand gateway for the qualified single-GPU fleet.

The public gateway owns port 8080. Exactly one llama-server child owns a private
loopback port. The JSON ``model`` field selects a frozen qualified card; switching
stops the old child before starting the new one, so two large models never overlap
in VRAM. Different cards may use different qualified llama-server builds.
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import http.client
import ipaddress
import itertools
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib import request as urllib_request
from urllib.parse import parse_qs, urlsplit

PACKAGE_ROOT = Path(__file__).resolve().parent

from tare_node.qualified_fleet import (  # noqa: E402
    CATALOG,
    FLEET_FILE,
    FleetConfigError,
    apply_default_request_params,
    arrived,
    compose,
    owner_fleet,
    save_fleet,
    turned_off,
    backend_kind,
    build_backend_command,
    host_mode,
    load_registry,
    ninfer_chat_request,
    public_card,
    resolve_model,
)
from tare_node.fleet_count import (  # noqa: E402
    BINDING_FIELD, BindingMismatch, check_binding, count_request, effective_profile,
)
from tare_node.gpu_lease import GpuBusy, MultiGpuLease, SharedGpuLease, eta_seconds, parse_gpu_locks  # noqa: E402
from tare_node.gpu_lease_run import PowerLog, gpu_sample  # noqa: E402
from tare_node.comfy_routes import (  # noqa: E402
    ComfyBackendError,
    ComfyRouteError,
    CoordinationError,
    ImageValidationError,
    MAX_IMAGE_BYTES,
    OutputNotFoundError,
    UncertainSubmissionError,
    cancel_image_job,
    get_image_job_status,
    get_image_model_catalog,
    get_image_public_cards,
    get_job_output_image,
    load_image_routes,
    submit_image_job,
    upload_image_input,
    validate_comfy_url,
)

DEFAULT_IMAGE_ROUTES = PACKAGE_ROOT / "config" / "comfy_image_routes.json"

LOG = logging.getLogger("qualified-model-gateway")
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}
ALLOWED_POST = {
    "/v1/chat/completions", "/v1/completions", "/completion", "/infill",
}
FLEET_POST = {'/v1/fleet/count', '/v1/fleet/profile'}
INTERNAL_POST = {'/internal/gpu/yield'}
TEXT_YIELDS_TO_IMAGE_SECONDS = 5.0
# Text keeps the GPU this long after a request, so an agent's back-to-back calls are never split by an
# image or training job (--text-idle-grace; 0 releases at once). The grace ends early, after the running
# request, once an image job has waited IMAGE_MAX_WAIT_SECONDS (--image-max-wait).
TEXT_IDLE_GRACE_SECONDS = 20.0
IMAGE_MAX_WAIT_SECONDS = 300.0
NUMERIC_GPU_RE = re.compile(r"^(?:gpu)?([0-9]+)$")


class BackendSlot:
    """One resident backend child owning a disjoint subset of GPUs on a dedicated loopback port."""

    def __init__(
        self,
        *,
        gpus: tuple[str, ...],
        port: int,
        model_id: str,
        requested_name: str,
        process: subprocess.Popen[bytes],
    ) -> None:
        self.gpus = gpus
        self.port = port
        self.model_id = model_id
        self.requested_name = requested_name
        self.process = process
        self.last_used = time.monotonic()
        self.last_switch_seconds: float | None = None


class _SlotRuntimeView:
    """Per-request view of FleetRuntime bound to one slot's backend port (used by fleet_count)."""

    def __init__(self, runtime: FleetRuntime, port: int) -> None:
        self._runtime = runtime
        self.config = runtime.config
        self.backend_host = runtime.backend_host
        self.backend_port = port

    def backend_url(self, path: str) -> str:
        return f"http://{self.backend_host}:{self.backend_port}{path}"

    def ensure_model(self, requested: str | None) -> tuple[str, float]:
        return self._runtime.ensure_model(requested)


class FleetRuntime:
    def __init__(
        self,
        config: dict[str, Any],
        *,
        backend_host: str,
        backend_port: int,
        state_dir: Path,
        load_timeout: float,
        stop_timeout: float,
        gpu_lock: Path | str | None = None,
        gpu_locks: dict[str, Path | str] | None = None,
        default_gpu: str | None = None,
        image_gpu: str | None = None,
        route_timeout: float = 60.0,
        gpu_lease: SharedGpuLease | MultiGpuLease | None = None,
        comfy_url: str | None = None,
        image_routes_path: Path | str | None = None,
        text_idle_grace: float = TEXT_IDLE_GRACE_SECONDS,
        image_max_wait: float = IMAGE_MAX_WAIT_SECONDS,
    ) -> None:
        self.config = config
        self.text_idle_grace = float(text_idle_grace)
        self.image_max_wait = float(image_max_wait)
        if not 0 <= self.text_idle_grace < float("inf"):
            raise ValueError("text idle grace must be finite and non-negative")
        if not 0 < self.image_max_wait < float("inf"):
            raise ValueError("image max wait must be finite and positive")
        self.backend_host = backend_host
        self.backend_port = backend_port
        self.state_dir = state_dir
        self.load_timeout = load_timeout
        self.stop_timeout = stop_timeout
        self.route_timeout = route_timeout
        if gpu_lease is not None:
            self.gpu_lease = gpu_lease
        elif gpu_locks:
            self.gpu_lease = MultiGpuLease(
                gpu_locks, default_gpu=default_gpu, image_gpu=image_gpu, timeout=route_timeout
            )
        elif gpu_lock is not None:
            self.gpu_lease = SharedGpuLease(Path(gpu_lock), timeout=route_timeout)
        else:
            self.gpu_lease = SharedGpuLease(None, timeout=route_timeout)
        self.request_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._gpu_slots: dict[str, BackendSlot] = {}
        if isinstance(self.gpu_lease, MultiGpuLease):
            self._gpu_ids: tuple[str, ...] = tuple(self.gpu_lease.leases.keys())
            self._gpu_ports: dict[str, int] = {
                gpu_id: backend_port + idx for idx, gpu_id in enumerate(self._gpu_ids)
            }
            self._gpu_locks: dict[str, threading.RLock] = {
                gpu_id: threading.RLock() for gpu_id in self._gpu_ids
            }
        else:
            self._gpu_ids = ()
            self._gpu_ports = {}
            self._gpu_locks = {}
        self.process: subprocess.Popen[bytes] | None = None
        self.model_id: str | None = None
        self.requested_name: str | None = None
        self.resident_gpus: tuple[str, ...] = ()
        self.last_switch_seconds: float | None = None
        self.last_error: str | None = None
        self.last_used = time.monotonic()
        if comfy_url is not None:
            self.comfy_url: str | None = validate_comfy_url(comfy_url)
            routes_file = Path(image_routes_path) if image_routes_path else DEFAULT_IMAGE_ROUTES
            self.image_routes: dict[str, Any] | None = load_image_routes(routes_file)
        else:
            self.comfy_url = None
            self.image_routes = None

    @property
    def is_multi_gpu(self) -> bool:
        return isinstance(getattr(self, "gpu_lease", None), MultiGpuLease)

    def gpus_for_model(self, model_id: str | None) -> list[str] | None:
        if not isinstance(self.gpu_lease, MultiGpuLease):
            return None
        card = self.config["models"].get(model_id) if model_id else None
        declared = (card.get("runtime") or {}).get("gpus") if isinstance(card, dict) else None
        return self.gpu_lease.resolve_gpus(declared)

    def port_for_gpus(self, gpus: list[str] | tuple[str, ...] | None) -> int:
        if not self.is_multi_gpu or not gpus:
            return self.backend_port
        canonical = self.gpu_lease.resolve_gpus(list(gpus))  # type: ignore[union-attr]
        return self._gpu_ports[canonical[0]]

    def view_for_gpus(self, gpus: list[str] | tuple[str, ...] | None) -> Any:
        if not self.is_multi_gpu:
            return self
        return _SlotRuntimeView(self, self.port_for_gpus(gpus))

    def slot_for_gpus(self, gpus: list[str] | tuple[str, ...] | None) -> BackendSlot | None:
        if not self.is_multi_gpu or not gpus:
            return None
        target = tuple(self.gpu_lease.resolve_gpus(list(gpus)))  # type: ignore[union-attr]
        with self._state_lock:
            slot = self._gpu_slots.get(target[0])
            if slot is not None and slot.gpus == target:
                return slot
            return None

    def _primary_slot_locked(self) -> BackendSlot | None:
        if not self._gpu_slots:
            return None
        if isinstance(self.gpu_lease, MultiGpuLease):
            preferred = self._gpu_slots.get(self.gpu_lease.default_gpu)
            if preferred is not None and preferred.process.poll() is None:
                return preferred
        live = [s for s in dict.fromkeys(self._gpu_slots.values()) if s.process.poll() is None]
        if not live:
            return None
        return max(live, key=lambda s: s.last_used)

    def _sync_primary_fields_locked(self) -> None:
        primary = self._primary_slot_locked()
        if primary is None:
            self.process = None
            self.model_id = None
            self.requested_name = None
            self.resident_gpus = ()
            return
        self.process = primary.process
        self.model_id = primary.model_id
        self.requested_name = primary.requested_name
        self.last_used = primary.last_used
        self.resident_gpus = tuple(
            g for g in self._gpu_ids if g in self._gpu_slots and self._gpu_slots[g].process.poll() is None
        )

    def touch_gpus(self, gpus: list[str] | tuple[str, ...] | None) -> None:
        now = time.monotonic()
        with self._state_lock:
            self.last_used = now
            if self.is_multi_gpu and gpus:
                slot = self._gpu_slots.get(gpus[0])
                if slot is not None:
                    slot.last_used = now

    @contextlib.contextmanager
    def hold_gpu_locks(
        self,
        gpus: list[str] | tuple[str, ...] | None = None,
        *,
        timeout: float | None = None,
    ):
        """Acquire per-GPU locks in canonical order covering `gpus` and any overlapping resident slot."""
        if not self.is_multi_gpu:
            if timeout is None:
                self.request_lock.acquire()
            elif not self.request_lock.acquire(timeout=timeout):
                raise TimeoutError("timed out acquiring runtime request lock")
            try:
                yield
            finally:
                self.request_lock.release()
            return

        requested = (
            self._gpu_ids
            if gpus is None
            else tuple(self.gpu_lease.resolve_gpus(list(gpus)))  # type: ignore[union-attr]
        )
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._state_lock:
                needed = set(requested)
                for g in list(needed):
                    slot = self._gpu_slots.get(g)
                    if slot is not None:
                        needed.update(slot.gpus)
            ordered = tuple(g for g in self._gpu_ids if g in needed)
            acquired: list[threading.RLock] = []
            try:
                for g in ordered:
                    lock = self._gpu_locks[g]
                    if deadline is None:
                        lock.acquire()
                    else:
                        rem = deadline - time.monotonic()
                        if rem <= 0 or not lock.acquire(timeout=rem):
                            raise TimeoutError("timed out acquiring GPU slot locks")
                    acquired.append(lock)
                with self._state_lock:
                    extra: set[str] = set()
                    for g in requested:
                        slot = self._gpu_slots.get(g)
                        if slot is not None:
                            extra.update(slot.gpus)
                if extra.issubset(needed):
                    break
            except BaseException:
                for lock in reversed(acquired):
                    lock.release()
                raise
            for lock in reversed(acquired):
                lock.release()
        try:
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()

    def image_gpu_lease(self) -> SharedGpuLease:
        if isinstance(self.gpu_lease, MultiGpuLease):
            return self.gpu_lease.image_lease()
        return self.gpu_lease

    def backend_url(self, path: str, *, port: int | None = None) -> str:
        if port is None:
            if self.is_multi_gpu:
                with self._state_lock:
                    primary = self._primary_slot_locked()
                port = primary.port if primary is not None else self.backend_port
            else:
                port = self.backend_port
        return f"http://{self.backend_host}:{port}{path}"

    def _probe_health(self, process: subprocess.Popen[bytes] | None, port: int, timeout: float = 2.0) -> bool:
        if process is None or process.poll() is not None:
            return False
        try:
            with urllib_request.urlopen(self.backend_url("/health", port=port), timeout=timeout) as response:
                body = json.load(response)
            return response.status == 200 and body.get("status") == "ok"
        except Exception:
            return False

    def slot_health(self, slot: BackendSlot, timeout: float = 2.0) -> bool:
        if slot.process is None or slot.process.poll() is not None:
            return False
        if "backend_health" in self.__dict__:
            return bool(self.backend_health(timeout=timeout))
        return self._probe_health(slot.process, slot.port, timeout=timeout)

    def backend_health(self, timeout: float = 2.0) -> bool:
        if self.is_multi_gpu:
            with self._state_lock:
                primary = self._primary_slot_locked()
            if primary is not None:
                return self._probe_health(primary.process, primary.port, timeout=timeout)
        return self._probe_health(self.process, self.backend_port, timeout=timeout)

    def _probe_load(
        self, model_id: str | None, process: subprocess.Popen[bytes] | None, port: int, timeout: float = 1.0
    ) -> dict[str, Any] | None:
        card = self.config["models"].get(model_id) if model_id else None
        if card is None or backend_kind(card) != "ninfer" or process is None or process.poll() is not None:
            return None
        try:
            with urllib_request.urlopen(self.backend_url("/v1/load", port=port), timeout=timeout) as response:
                requests = json.load(response)["requests"]
            return {key: requests[key] for key in ("admitted", "running", "waiting") if key in requests}
        except Exception:
            return None

    def backend_load(self, timeout: float = 1.0) -> dict[str, Any] | None:
        """Admitted/running/waiting requests from a NInfer backend's lock-free /v1/load, else None.

        Lets a client ask the resident model a short question only while it is idle.
        """
        if getattr(self, "is_multi_gpu", False):
            with self._state_lock:
                primary = self._primary_slot_locked()
            if primary is not None:
                return self._probe_load(primary.model_id, primary.process, primary.port, timeout=timeout)
        card = self.config["models"].get(self.model_id) if self.model_id else None
        process = self.process
        if card is None or backend_kind(card) != "ninfer" or process is None or process.poll() is not None:
            return None
        try:
            with urllib_request.urlopen(self.backend_url("/v1/load"), timeout=timeout) as response:
                requests = json.load(response)["requests"]
            return {key: requests[key] for key in ("admitted", "running", "waiting") if key in requests}
        except Exception:
            return None

    def _verify_identity_on_port(self, model_id: str, card: dict[str, Any], port: int) -> bool:
        try:
            if backend_kind(card) in ("ninfer", "strata"):
                # No /props: the backend serves what the gateway started; NInfer under --model-id,
                # Strata under the model_name its config declares.
                expected = model_id if backend_kind(card) == "ninfer" else card["runtime"]["model_name"]
                with urllib_request.urlopen(self.backend_url("/v1/models", port=port), timeout=3) as response:
                    return [m.get("id") for m in json.load(response).get("data", [])] == [expected]
            with urllib_request.urlopen(self.backend_url("/props", port=port), timeout=3) as response:
                props = json.load(response)
            return props.get("model_path") == card["artifact"]["path"]
        except Exception:
            return False

    def _verify_slot_identity(self, slot: BackendSlot, model_id: str, card: dict[str, Any]) -> bool:
        if "_verify_identity" in self.__dict__:
            return bool(self._verify_identity(model_id, card))
        return self._verify_identity_on_port(model_id, card, slot.port)

    def _verify_identity(self, model_id: str, card: dict[str, Any]) -> bool:
        return self._verify_identity_on_port(model_id, card, self.backend_port)

    def _terminate_process(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        LOG.info("stopping backend pid=%s", process.pid)
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except Exception:
            with contextlib.suppress(Exception):
                process.terminate()
        deadline = time.monotonic() + self.stop_timeout
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if process.poll() is None:
            LOG.warning("backend pid=%s exceeded graceful timeout; killing", process.pid)
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except Exception:
                with contextlib.suppress(Exception):
                    process.kill()
            kill_deadline = time.monotonic() + 5.0
            while process.poll() is None and time.monotonic() < kill_deadline:
                time.sleep(0.1)
        if process.poll() is None:
            self.last_error = f"failed to stop backend pid={process.pid}"
            raise RuntimeError(f"backend process {process.pid} could not be stopped")

    def _stop_slot(self, slot: BackendSlot) -> None:
        self._terminate_process(slot.process)
        with self._state_lock:
            for g in slot.gpus:
                if self._gpu_slots.get(g) is slot:
                    del self._gpu_slots[g]
            self._sync_primary_fields_locked()

    def stop_gpus(self, gpus: list[str] | tuple[str, ...]) -> list[str]:
        """Stop only resident backends overlapping `gpus`; return sorted GPU IDs still preserved."""
        target = set(gpus)
        with self._state_lock:
            has_slots = bool(self._gpu_slots)
            overlapping = list(dict.fromkeys(
                slot for g, slot in self._gpu_slots.items() if g in target
            ))
        if has_slots:
            for slot in overlapping:
                self._stop_slot(slot)
            with self._state_lock:
                return [
                    g for g in self._gpu_ids
                    if g in self._gpu_slots and self._gpu_slots[g].process.poll() is None
                ]
        # Legacy compatibility when a test directly assigns self.process / self.resident_gpus.
        if self.process is not None and self.process.poll() is None:
            if self.resident_gpus and set(self.resident_gpus).isdisjoint(target):
                return list(self.resident_gpus)
            self.stop_backend()
        return []

    def stop_backend(self) -> None:
        if self.is_multi_gpu:
            with self._state_lock:
                slots = list(dict.fromkeys(self._gpu_slots.values()))
            if slots:
                for slot in slots:
                    self._stop_slot(slot)
                return
        process = self.process
        if process is None or process.poll() is not None:
            self.process = None
            self.model_id = None
            self.requested_name = None
            self.resident_gpus = ()
            return
        self._terminate_process(process)
        self.process = None
        self.model_id = None
        self.requested_name = None
        self.resident_gpus = ()

    def unload_if_idle(self) -> bool:
        """Stop resident backends whose card sets idle_unload_seconds once they have been idle that long."""
        if self.is_multi_gpu:
            with self._state_lock:
                slots = list(dict.fromkeys(self._gpu_slots.values()))
            unloaded = False
            for slot in slots:
                card = self.config["models"].get(slot.model_id)
                limit = card and card["runtime"].get("idle_unload_seconds")
                if not limit or time.monotonic() - slot.last_used < limit:
                    continue
                locks = [self._gpu_locks[g] for g in slot.gpus]
                acquired: list[threading.RLock] = []
                for lock in locks:
                    if not lock.acquire(blocking=False):
                        for held in reversed(acquired):
                            held.release()
                        acquired = []
                        break
                    acquired.append(lock)
                if not acquired:
                    continue
                try:
                    with self._state_lock:
                        still_registered = any(self._gpu_slots.get(g) is slot for g in slot.gpus)
                    idle = time.monotonic() - slot.last_used
                    if not still_registered or idle < limit:
                        continue
                    LOG.info("unloading %s on %s after %.0fs idle (limit %ss)",
                             slot.model_id, ",".join(slot.gpus), idle, limit)
                    self._stop_slot(slot)
                    unloaded = True
                finally:
                    for lock in reversed(acquired):
                        lock.release()
            return unloaded

        card = self.config["models"].get(self.model_id) if self.model_id else None
        limit = card and card["runtime"].get("idle_unload_seconds")
        if not limit or self.process is None or time.monotonic() - self.last_used < limit:
            return False
        if not self.request_lock.acquire(blocking=False):   # a request is running: not idle
            return False
        try:
            idle = time.monotonic() - self.last_used
            if self.model_id is None or idle < limit:
                return False
            LOG.info("unloading %s after %.0fs idle (limit %ss)", self.model_id, idle, limit)
            self.stop_backend()
            return True
        finally:
            self.request_lock.release()

    def _backend_environment(
        self, model_id: str, card: dict[str, Any], assigned_gpus: list[str] | None
    ) -> dict[str, str]:
        card_env = {str(k): str(v) for k, v in (card["runtime"].get("environment") or {}).items()}
        environment = os.environ.copy()
        environment.update(card_env)
        if assigned_gpus is not None:
            if "CUDA_VISIBLE_DEVICES" not in card_env:
                indices = []
                for gpu_id in assigned_gpus:
                    match = NUMERIC_GPU_RE.fullmatch(gpu_id)
                    if match is None:
                        raise FleetConfigError(
                            f"{model_id}: multi-GPU lock {assigned_gpus} requires "
                            f"runtime.environment.CUDA_VISIBLE_DEVICES or numeric gpuN ids"
                        )
                    indices.append(match.group(1))
                if card_env.get("CUDA_DEVICE_ORDER") not in (None, "PCI_BUS_ID"):
                    raise FleetConfigError(
                        f"{model_id}: derived multi-GPU CUDA_VISIBLE_DEVICES requires CUDA_DEVICE_ORDER=PCI_BUS_ID"
                    )
                environment["CUDA_VISIBLE_DEVICES"] = ",".join(indices)
                environment["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
            elif "CUDA_DEVICE_ORDER" not in card_env:
                environment["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
        elif "CUDA_VISIBLE_DEVICES" in environment and "CUDA_DEVICE_ORDER" not in environment:
            environment["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
        environment.pop("GGML_CUDA_REGISTER_HOST", None)
        environment.pop("GGML_SCHED_PREFETCH_EXPERTS", None)
        return environment

    def ensure_model(self, requested: str | None) -> tuple[str, float]:
        model_id, card = resolve_model(self.config, requested)
        requested_name = requested or model_id
        assigned_gpus = self.gpus_for_model(model_id)
        if self.is_multi_gpu and assigned_gpus:
            existing = self.slot_for_gpus(assigned_gpus)
            if existing is not None and existing.model_id == model_id and self.slot_health(existing):
                with self._state_lock:
                    existing.requested_name = requested_name
                    existing.last_used = time.monotonic()
                    self._sync_primary_fields_locked()
                return model_id, 0.0
        elif self.model_id == model_id and self.backend_health():
            self.requested_name = requested_name
            return model_id, 0.0

        environment = self._backend_environment(model_id, card, assigned_gpus)
        port = self.port_for_gpus(assigned_gpus)
        if self.is_multi_gpu and assigned_gpus:
            self.stop_gpus(assigned_gpus)
        else:
            self.stop_backend()
        wait_until_bindable(self.backend_host, port,
                            reuse_address=backend_kind(card) in {'ninfer', 'strata'})
        self.state_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.state_dir / f"{model_id}.log"
        command = build_backend_command(
            model_id, card, host=self.backend_host, port=port
        )
        LOG.info("loading %s (port=%s gpus=%s): %s", model_id, port, assigned_gpus or ["default"], " ".join(command))
        started = time.monotonic()
        log_handle = log_path.open("ab", buffering=0)
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=environment,
            start_new_session=True,
        )
        log_handle.close()

        slot: BackendSlot | None = None
        if self.is_multi_gpu and assigned_gpus:
            slot = BackendSlot(
                gpus=tuple(assigned_gpus),
                port=port,
                model_id=model_id,
                requested_name=requested_name,
                process=process,
            )
            with self._state_lock:
                for g in slot.gpus:
                    self._gpu_slots[g] = slot
                self._sync_primary_fields_locked()
        else:
            self.process = process
            self.last_used = time.monotonic()
            self.model_id = model_id
            self.requested_name = requested_name
            self.resident_gpus = tuple(assigned_gpus or ())

        deadline = started + self.load_timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                if slot is not None:
                    with self._state_lock:
                        for g in slot.gpus:
                            if self._gpu_slots.get(g) is slot:
                                del self._gpu_slots[g]
                        self._sync_primary_fields_locked()
                else:
                    self.process = None
                    self.model_id = None
                    self.resident_gpus = ()
                tail = ""
                with contextlib.suppress(Exception):
                    tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-40:])
                raise RuntimeError(f"{model_id} exited while loading ({process.returncode})\n{tail}")
            healthy = self.slot_health(slot, timeout=2) if slot is not None else self.backend_health(timeout=2)
            verified = (
                self._verify_slot_identity(slot, model_id, card)
                if slot is not None
                else self._verify_identity(model_id, card)
            )
            if healthy and verified:
                elapsed = time.monotonic() - started
                if slot is not None:
                    slot.last_switch_seconds = elapsed
                self.last_switch_seconds = elapsed
                self.last_error = None
                LOG.info("model %s ready on port %s in %.2fs", model_id, port, elapsed)
                return model_id, elapsed
            time.sleep(0.5)

        if slot is not None:
            self._stop_slot(slot)
        else:
            self.stop_backend()
        raise TimeoutError(f"{model_id} did not become healthy in {self.load_timeout:.0f}s")

    def status(self) -> dict[str, Any]:
        lease = getattr(self, "gpu_lease", None)
        coord = lease.status() if lease is not None else {"enabled": False}
        if coord.get("enabled"):
            coord["eta_seconds"] = eta_seconds(coord)  # contract gpu-lease/1: until text gets the GPU
            if isinstance(coord.get("gpus"), dict):
                for gpu_state in coord["gpus"].values():
                    if isinstance(gpu_state, dict) and gpu_state.get("enabled"):
                        gpu_state["eta_seconds"] = eta_seconds(gpu_state)
        primary_port = self.backend_port
        resident_slots: dict[str, dict[str, Any] | None] | None = None
        if self.is_multi_gpu:
            with self._state_lock:
                primary = self._primary_slot_locked()
                if primary is not None:
                    primary_port = primary.port
                slot_snapshot = {g: self._gpu_slots.get(g) for g in self._gpu_ids}
            resident_slots = {}
            for g, slot in slot_snapshot.items():
                if slot is None or slot.process.poll() is not None:
                    resident_slots[g] = None
                else:
                    resident_slots[g] = {
                        "model": slot.model_id,
                        "requested_name": slot.requested_name,
                        "gpus": list(slot.gpus),
                        "port": slot.port,
                        "pid": slot.process.pid,
                        "healthy": self.slot_health(slot, timeout=1.0),
                        "backend_load": self._probe_load(slot.model_id, slot.process, slot.port, timeout=1.0),
                        "last_switch_seconds": slot.last_switch_seconds,
                    }
        payload: dict[str, Any] = {
            "status": "ok",
            "role": "qualified-model-gateway",
            "current_model": self.model_id,
            "resident_gpus": list(self.resident_gpus),
            "requested_name": self.requested_name,
            "backend_healthy": self.backend_health(),
            "backend_load": self.backend_load(),
            "backend_pid": self.process.pid if self.process and self.process.poll() is None else None,
            "backend_port": primary_port,
            "last_switch_seconds": self.last_switch_seconds,
            "last_error": self.last_error,
            "max_resident_models": len(self._gpu_ids) if self.is_multi_gpu else 1,
            "available_models": sorted(self.config["models"]),
            "default_model": self.config["fleet"]["default_model"],
            "fleet_missing": getattr(self, "fleet_missing", []),
            "gpu_coordination": coord,
            "resident_readout": "pid-bound-v1",
            "text_queue": TEXT_QUEUE.status(),
        }
        if resident_slots is not None:
            payload["resident_slots"] = resident_slots
            cfg = self.config
            model_gpus: dict[str, list[str]] = {}
            for mid, card in sorted((cfg.get("models") or {}).items()):
                declared = (card.get("runtime") or {}).get("gpus") if isinstance(card, dict) else None
                try:
                    model_gpus[mid] = list(self.gpu_lease.resolve_gpus(declared))  # type: ignore[union-attr]
                except ValueError:
                    continue
            for alias, target_mid in sorted((cfg.get("aliases") or {}).items()):
                if target_mid in model_gpus:
                    model_gpus[alias] = list(model_gpus[target_mid])
            payload["model_gpus"] = model_gpus
        return payload


class TextQueue:
    """Text requests run one at a time per GPU set, smallest waiting first, logged with their caller.

    Disjoint GPU sets (e.g. gpu0 vs gpu1) execute concurrently; overlapping or dual-GPU requests wait
    atomically under a single condition variable without hold-and-wait deadlock.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._order = itertools.count()
        self._waiting: dict[tuple[int, int], dict[str, Any]] = {}
        self._running_by_gpu: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _overlaps(a: frozenset[str], b: frozenset[str]) -> bool:
        return "_default" in a or "_default" in b or not a.isdisjoint(b)

    @contextlib.contextmanager
    def turn(
        self,
        size: int,
        timeout: float,
        caller: dict[str, Any],
        gpus: list[str] | tuple[str, ...] | None = None,
    ):
        """Wait for this request's turn on `gpus`; yields the seconds it waited. TimeoutError past timeout."""
        gpu_set = frozenset(gpus) if gpus else frozenset(("_default",))
        ticket, deadline = (size, next(self._order)), time.monotonic() + timeout
        with self._cond:
            self._waiting[ticket] = {
                **caller,
                "bytes": size,
                "since": time.monotonic(),
                "gpus": tuple(sorted(gpu_set)),
            }
            try:
                while True:
                    busy = any(
                        self._overlaps(gpu_set, frozenset((g,)))
                        for g in self._running_by_gpu
                    )
                    ahead = any(
                        other_ticket < ticket and self._overlaps(gpu_set, frozenset(other["gpus"]))
                        for other_ticket, other in self._waiting.items()
                    )
                    if not busy and not ahead:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"timed out after {timeout:.0f}s waiting behind other text requests")
                    self._cond.wait(remaining)
            except BaseException:
                del self._waiting[ticket]
                self._cond.notify_all()
                raise
            running = {**self._waiting.pop(ticket), "started": time.monotonic()}
            for g in gpu_set:
                self._running_by_gpu[g] = running
            waited = running["started"] - running["since"]
        try:
            yield waited
        finally:
            with self._cond:
                for g in gpu_set:
                    if self._running_by_gpu.get(g) is running:
                        del self._running_by_gpu[g]
                self._cond.notify_all()
            LOG.info("text %s from %s (%s): %d bytes, waited %.1fs, ran %.1fs", running.get("model"),
                     running["address"], running["client"], size, waited, time.monotonic() - running["started"])

    def status(self) -> dict[str, Any]:
        now = time.monotonic()

        def view(item: dict[str, Any], since: str) -> dict[str, Any]:
            out = {"address": item["address"], "client": item["client"], "model": item.get("model"),
                   "bytes": item["bytes"], since + "_seconds": round(now - item[since], 1)}
            gpus = [g for g in item.get("gpus", ()) if g != "_default"]
            if gpus:
                out["gpus"] = gpus
            return out

        with self._cond:
            seen: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            by_gpu: dict[str, dict[str, Any]] = {}
            for g, item in sorted(self._running_by_gpu.items()):
                v = view(item, "started")
                if g != "_default":
                    by_gpu[g] = v
                if id(item) not in seen_ids:
                    seen_ids.add(id(item))
                    seen.append(v)
            result: dict[str, Any] = {
                "running": seen[0] if seen else None,
                "waiting": [view(item, "since") for _, item in sorted(self._waiting.items())],
            }
            if by_gpu:
                result["running_by_gpu"] = by_gpu
            return result


TEXT_QUEUE = TextQueue()
RUNTIME: FleetRuntime


def send_json(handler: BaseHTTPRequestHandler, status: int, payload: Any, headers: dict | None = None) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(raw)


MAX_RETRY_AFTER = 24 * 3600  # the kernel's ceiling too (compute_plane/native_http_worker.py)


def gpu_refusal(lease, kind: str, message: str, model: Any, eta: float | None = None,
                *, gpus: list[str] | None = None) -> tuple[dict, dict]:
    """A text request refused for the GPU (contract gpu-lease/1): the body and the Retry-After header, both from the
    node's estimate of when text gets the GPU (or `eta`, a reservation's time left), as it is (5 s to 24 h: a 12-hour
    training run says so, it does not claim 10 minutes), 60 s without one."""
    if eta is None:
        if lease is not None and lease.is_enabled:
            state = lease.status_for(gpus) if isinstance(lease, MultiGpuLease) else lease.status()
            eta = eta_seconds(state)
        else:
            eta = None
    seconds = min(MAX_RETRY_AFTER, max(5, round(eta))) if eta else 60
    return ({"error": {"message": message, "type": kind, "model": model, "retry_after_seconds": seconds}},
            {"Retry-After": str(seconds)})


# Named reservations (contract gpu-lease/2): one at a time, holding the GPU for text up to MAX_RESERVATION seconds
# while its holder renews it every ttl; only requests carrying its secret in RESERVATION_HEADER use the GPU, the others
# get 503 gpu_reserved with the time left. The node's API token (--gpu-api-token-file) authorizes them; without one
# they are off. State lives in this process (a restart ends the reservation); the fence number survives in a file.
RESERVATION_HEADER = "X-Tare-GPU-Reservation"
MAX_RESERVATION, TTL_RANGE, MAX_RESERVE_WAIT = 4 * 3600, (15, 600), 120
RESERVATION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
GPU_API_TOKEN: str | None = None
REQUIRE_TOKEN_ALL: bool = False
ALLOWED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None = None
MAX_CONTROL_BODY = 1024 * 1024
RESERVATION: dict[str, Any] | None = None
POWER = PowerLog()  # the board's power, sampled while the gateway runs (GET /v1/gpu/power)
RESERVATION_LOCK = threading.Lock()
RESERVING = threading.Lock()  # one reservation being acquired at a time


def reservation_view(reservation: dict[str, Any], now: float) -> dict[str, Any]:
    """What status shows of a reservation: never its secret."""
    left = max(0, round(min(reservation["expires"], reservation["hard"]) - now))
    view: dict[str, Any] = {
        "id": reservation["id"], "name": reservation["name"], "holder": reservation["holder"],
        "fence": reservation["fence"], "expires_at": time.time() + left,
        "hard_until": reservation["hard_until"], "seconds_left": max(0, round(reservation["hard"] - now)),
    }
    if reservation.get("gpus") is not None:
        view["gpus"] = list(reservation["gpus"])
    return view


def active_reservation() -> dict[str, Any] | None:
    """The current reservation, ending it first when its holder stopped renewing or its maximum time ran out."""
    with RESERVATION_LOCK:
        current = RESERVATION
    if current is not None and time.monotonic() >= min(current["expires"], current["hard"]):
        end_reservation(current, "expired")
        return None
    return current


def fleet_view() -> dict[str, Any]:
    """GET /v1/fleet: the catalog (each card and whether its weights are on this node), the owner's fleet, what is
    served (catalog picks first) and the default."""
    catalog = RUNTIME.catalog
    return {
        "catalog": [{**public_card(m, card), "on_node": Path(card["artifact"]["path"]).exists()}
                    for m, card in catalog["models"].items()],
        "fleet": json.loads(RUNTIME.fleet_path.read_text(encoding="utf-8")),
        "served": list(RUNTIME.config["models"]),
        "default": RUNTIME.config["fleet"]["default_model"],
        "missing": RUNTIME.fleet_missing,
    }


def serve_fleet(fleet: dict[str, Any], config: dict[str, Any], missing: list[str], wait: float) -> bool:
    """Save the fleet and serve it at once, stopping any resident model it dropped; False when text requests kept
    the model switch lock for `wait` seconds."""
    if hasattr(RUNTIME, "hold_gpu_locks") and getattr(RUNTIME, "is_multi_gpu", False):
        try:
            with RUNTIME.hold_gpu_locks(None, timeout=wait):
                save_fleet(fleet, RUNTIME.fleet_path)
                RUNTIME.config, RUNTIME.fleet_missing = config, missing
                with RUNTIME._state_lock:
                    dropped = [
                        slot for slot in dict.fromkeys(RUNTIME._gpu_slots.values())
                        if slot.model_id not in config["models"]
                    ]
                for slot in dropped:
                    RUNTIME._stop_slot(slot)
        except TimeoutError:
            return False
        LOG.info("fleet now %s, default %s", ", ".join(config["models"]), config["fleet"]["default_model"])
        return True
    if not RUNTIME.request_lock.acquire(timeout=wait):
        return False
    try:
        save_fleet(fleet, RUNTIME.fleet_path)
        RUNTIME.config, RUNTIME.fleet_missing = config, missing
        if RUNTIME.model_id and RUNTIME.model_id not in config["models"]:
            RUNTIME.stop_backend()
    finally:
        RUNTIME.request_lock.release()
    LOG.info("fleet now %s, default %s", ", ".join(config["models"]), config["fleet"]["default_model"])
    return True


def fleet_edit(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """PUT /v1/fleet: the owner's new fleet, served at once. A catalog model it takes out stays off: it does not
    join again when its weights are on the node."""
    models = body.get("models", [])
    try:
        before = json.loads(RUNTIME.fleet_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        before = {}
    fleet = {"default": body.get("default"), "models": models, "custom": body.get("custom", {}),
             "off": turned_off(RUNTIME.catalog, before, models if isinstance(models, list) else [])}
    try:
        config, _ = compose(RUNTIME.catalog, fleet, strict=True)
    except FleetConfigError as exc:
        return 400, {"error": {"type": "invalid_fleet", "message": str(exc)}}
    if not serve_fleet(fleet, config, [], wait=30):
        return 409, {"error": {"type": "busy", "message": "a text request is switching models; try again"}}
    return 200, fleet_view()


def join_arrivals() -> list[str]:
    """Serve the catalog models whose weights reached the node since (the owner downloaded them), unless the owner
    turned them off; the fleet watch runs it every minute. A busy moment just waits for the next one."""
    try:
        fleet = json.loads(RUNTIME.fleet_path.read_text(encoding="utf-8"))
        new = arrived(RUNTIME.catalog, fleet)
        if not new:
            return []
        fleet = {**fleet, "models": [*fleet.get("models", []), *new]}
        config, missing = compose(RUNTIME.catalog, fleet)
    except (OSError, ValueError) as exc:  # FleetConfigError too: a hand edit the owner is still making
        LOG.warning("fleet watch: %s", exc)
        return []
    return new if serve_fleet(fleet, config, missing, wait=5) else []


def with_reservation(value: dict[str, Any]) -> dict[str, Any]:
    """/v1/fleet/status with the current reservation (contract gpu-lease/2): what it is and how long it lasts, as
    the estimate of when text gets the GPU."""
    current, coord = active_reservation(), value.get("gpu_coordination")
    if current is not None and isinstance(coord, dict):
        view = reservation_view(current, time.monotonic())
        coord["reservation"] = view
        res_gpus = current.get("gpus")
        if coord.get("multi_gpu") and isinstance(coord.get("gpus"), dict) and res_gpus is not None:
            for gid in res_gpus:
                gpu_state = coord["gpus"].get(gid)
                if isinstance(gpu_state, dict):
                    gpu_state["reservation"] = dict(view)
                    gpu_state["eta_seconds"] = view["seconds_left"]
            if coord.get("default_gpu") in res_gpus:
                coord["eta_seconds"] = view["seconds_left"]
        else:
            coord["eta_seconds"] = view["seconds_left"]
    return value


def end_reservation(reservation: dict[str, Any], why: str) -> None:
    global RESERVATION
    with RESERVATION_LOCK:
        if RESERVATION is not reservation:
            return
        RESERVATION = None
    lease = getattr(RUNTIME, "gpu_lease", None)
    if lease is not None:
        lease.end_reservation(reservation["id"])
    LOG.info("GPU reservation %s for %s ended: %s", reservation["name"], reservation["holder"], why)


FENCE = 0


def next_fence() -> int:
    """A number that grows with every reservation, across restarts when the runtime has a state directory."""
    global FENCE
    state_dir = getattr(RUNTIME, "state_dir", None)
    path = Path(state_dir) / "gpu-fence" if state_dir else None
    candidate = FENCE + 1
    if path is not None:
        try:
            stored = path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            stored = "0"  # A new state directory has no counter yet.
        if re.fullmatch(r"[0-9]+", stored) is None:
            raise ValueError("invalid fence counter")
        candidate = max(FENCE, int(stored)) + 1
        temporary = None
        try:
            # Never truncate the recoverable counter, even if writing is interrupted.
            with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent,
                                             prefix=".gpu-fence-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(str(candidate))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()
    FENCE = candidate
    return FENCE


def reserve_request(body: dict[str, Any], client: str) -> tuple[int, dict, dict]:
    """POST /v1/gpu/reservations: (status, body, headers)."""
    global RESERVATION
    name, holder = body.get("name"), str(body.get("holder") or client)[:120]
    max_seconds, ttl, wait = body.get("max_seconds"), body.get("ttl_seconds", 60), body.get("wait_seconds", 30)
    if (not isinstance(name, str) or not RESERVATION_NAME.fullmatch(name)
            or type(max_seconds) is not int or not 0 < max_seconds <= MAX_RESERVATION
            or type(ttl) is not int or not TTL_RANGE[0] <= ttl <= TTL_RANGE[1]
            or type(wait) not in (int, float) or not 0 <= wait <= MAX_RESERVE_WAIT):
        return 400, {"error": {"type": "invalid_reservation", "message": (
            f"name [A-Za-z0-9._-]{{1,64}}, max_seconds 1..{MAX_RESERVATION}, ttl_seconds {TTL_RANGE[0]}.."
            f"{TTL_RANGE[1]}, wait_seconds 0..{MAX_RESERVE_WAIT}")}}, {}
    lease = getattr(RUNTIME, "gpu_lease", None)
    if lease is None or not lease.is_enabled:
        return 400, {"error": {"type": "gpu_coordination_disabled", "message": "GPU coordination is not enabled"}}, {}
    raw_gpus = body.get("gpus")
    if raw_gpus is not None:
        if not isinstance(lease, MultiGpuLease):
            return 400, {"error": {"type": "invalid_reservation",
                                   "message": "gpus selection requires multi-GPU coordination"}}, {}
        if isinstance(raw_gpus, str):
            norm_gpus: Any = raw_gpus.strip()
        elif isinstance(raw_gpus, list) and raw_gpus and all(isinstance(g, str) and g.strip() for g in raw_gpus):
            norm_gpus = [g.strip() for g in raw_gpus]
        else:
            return 400, {"error": {"type": "invalid_reservation",
                                   "message": "gpus must be a non-empty GPU id or list of GPU ids"}}, {}
        try:
            target_gpus: list[str] | None = lease.resolve_gpus(norm_gpus)
        except ValueError as exc:
            return 400, {"error": {"type": "invalid_reservation", "message": str(exc)}}, {}
    else:
        target_gpus = lease.resolve_gpus("all") if isinstance(lease, MultiGpuLease) else None
    current = active_reservation()
    if current is not None or not RESERVING.acquire(blocking=False):
        left = (current["hard"] - time.monotonic()) if current else None
        body_, headers = gpu_refusal(lease, "gpu_reserved", "the GPU is reserved", None, eta=left, gpus=target_gpus)
        return 409, body_, headers
    try:
        # The pre-lock observation may be stale: another admission can finish before
        # we acquire RESERVING. Recheck while serialized before touching the lease.
        current = active_reservation()
        if current is not None:
            left = current["hard"] - time.monotonic()
            body_, headers = gpu_refusal(lease, "gpu_reserved", "the GPU is reserved", None, eta=left, gpus=target_gpus)
            return 409, body_, headers
        # Persist before taking the GPU: a storage failure must not leave a lease.
        try:
            fence = next_fence()
        except (OSError, ValueError) as exc:
            reason = "fence_state_invalid" if isinstance(exc, ValueError) else "fence_state_unavailable"
            return 503, {"error": {"type": reason, "message": "GPU reservation counter could not be persisted"}}, {}
        reservation_id = secrets.token_hex(8)
        try:
            if isinstance(lease, MultiGpuLease):
                lease.reserve(reservation_id, max_seconds, wait=wait, reason=name, gpus=target_gpus)
            else:
                lease.reserve(reservation_id, max_seconds, wait=wait, reason=name)
        except TimeoutError:
            body_, headers = gpu_refusal(lease, "gpu_busy", "the GPU stayed taken; no reservation", None, gpus=target_gpus)
            return 503, body_, headers
        now, wall = time.monotonic(), time.time()
        reservation = {"id": reservation_id, "secret": secrets.token_urlsafe(32), "fence": fence,
                       "name": name, "holder": holder, "ttl": ttl, "expires": now + ttl, "hard": now + max_seconds,
                       "hard_until": wall + max_seconds, "gpus": target_gpus}
        with RESERVATION_LOCK:
            RESERVATION = reservation
        LOG.info("GPU reserved (%s) for %s by %s for up to %ss (fence %s)",
                 ",".join(target_gpus) if target_gpus else "single", name, holder, max_seconds, reservation["fence"])
        resp_body: dict[str, Any] = {
            "id": reservation_id, "secret": reservation["secret"], "fence": reservation["fence"],
            "expires_at": wall + ttl, "hard_until": reservation["hard_until"],
        }
        if target_gpus is not None:
            resp_body["gpus"] = list(target_gpus)
        return 201, resp_body, {}
    finally:
        RESERVING.release()


def held_reservation(reservation_id: str, body: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple | None]:
    """The reservation a renew or release names, or the refusal: 404 when it is gone, 409 for a stale fence or a
    wrong secret (an old client never touches a newer reservation)."""
    current = active_reservation()
    if current is None or current["id"] != reservation_id:
        return None, (404, {"error": {"type": "reservation_not_found", "message": "no such reservation"}}, {})
    secret = body.get("secret")
    if (not isinstance(secret, str) or not hmac.compare_digest(secret.encode(), current["secret"].encode())
            or body.get("fence") != current["fence"]):
        return None, (409, {"error": {"type": "stale_fence", "message": "not the current reservation"}}, {})
    return current, None


def renew_request(reservation_id: str, body: dict[str, Any]) -> tuple[int, dict, dict]:
    current, refusal = held_reservation(reservation_id, body)
    if refusal:
        return refusal
    current["expires"] = min(time.monotonic() + current["ttl"], current["hard"])
    return 200, {"expires_at": time.time() + (current["expires"] - time.monotonic()), "fence": current["fence"]}, {}


def release_request(reservation_id: str, body: dict[str, Any]) -> tuple[int, dict, dict]:
    current, refusal = held_reservation(reservation_id, body)
    if refusal:
        return refusal
    end_reservation(current, "released")
    return 200, {"released": reservation_id}, {}


def proxy_request(
    handler: BaseHTTPRequestHandler,
    body: bytes,
    *,
    backend_port: int | None = None,
    fleet_observation=None,
    timeout=3600,
) -> None:
    connection = http.client.HTTPConnection(
        RUNTIME.backend_host, backend_port if backend_port is not None else RUNTIME.backend_port, timeout=timeout
    )
    headers = {
        key: value for key, value in handler.headers.items()
        if key.lower() not in HOP_HEADERS and key.lower() not in {"host", "content-length"}
    }
    headers["Content-Type"] = handler.headers.get("Content-Type", "application/json")
    headers["Content-Length"] = str(len(body))
    connection.request(handler.command, handler.path, body=body, headers=headers)
    response = connection.getresponse()
    streaming = response.getheader('Content-Type','').split(';',1)[0].strip() == 'text/event-stream'
    if fleet_observation is not None and not streaming:
        try:
            raw = response.read(8*1024*1024+1)
            if len(raw) > 8*1024*1024:
                raise ValueError('fleet_generation_response_over_budget')
            payload = json.loads(raw)
            payload['tare_fleet_observation'] = fleet_observation
            send_json(handler, response.status, payload)
            return
        finally:
            connection.close()
    handler.send_response(response.status)
    for key, value in response.getheaders():
        if key.lower() not in HOP_HEADERS and key.lower() != "content-length":
            handler.send_header(key, value)
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        if fleet_observation is not None:
            # The same request lock covers binding verification and forwarding.
            # This is route evidence, not completion or token usage.
            handler.wfile.write(b'data: '+json.dumps({'choices':[],
                'tare_fleet_observation':fleet_observation}).encode()+b'\n\n')
            handler.wfile.flush()
        while True:
            chunk = response.read1(4096)
            if not chunk:
                break
            handler.wfile.write(chunk)
            handler.wfile.flush()
    finally:
        connection.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def _has_valid_api_token(self) -> bool:
        if not GPU_API_TOKEN:
            return False
        given = (self.headers.get("Authorization") or "").encode()
        return hmac.compare_digest(given, ("Bearer " + GPU_API_TOKEN).encode())

    def _check_perimeter(self, path: str) -> bool:
        if path == "/internal/gpu/yield":
            return True
        if ALLOWED_NETWORKS is not None:
            client_ip = self.client_address[0]
            allowed = False
            try:
                addr = ipaddress.ip_address(client_ip)
                allowed = any(addr in net for net in ALLOWED_NETWORKS)
            except ValueError:
                allowed = False
            if not allowed and not self._has_valid_api_token():
                send_json(self, 403, {"error": {"type": "forbidden", "message": "client address not in allowed CIDRs"}})
                return False
        if REQUIRE_TOKEN_ALL:
            if not GPU_API_TOKEN:
                send_json(self, 404, {"error": {"type": "auth_disabled", "message": "this node has no API token"}})
                return False
            if not self._has_valid_api_token():
                send_json(self, 401, {"error": {"type": "unauthorized", "message": "Authorization: Bearer <node token>"}})
                return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not self._check_perimeter(path):
            return
        if path in {"/health", "/v1/health", "/fleet/status", "/v1/fleet/status"}:
            send_json(self, 200, with_reservation(RUNTIME.status()))
            return
        if path == "/v1/gpu/power":  # read-only, like /v1/fleet/status: average watts between two Unix times
            query = parse_qs(urlsplit(self.path).query)
            try:
                since, until = (float(query[key][0]) for key in ("since", "until"))
            except (KeyError, ValueError):
                send_json(self, 400, {"error": {"type": "invalid_request", "message": "since and until, Unix seconds"}})
                return
            send_json(self, 200, POWER.average(since, until) or {"watts": None, "samples": 0})
            return
        if path == "/v1/fleet/recommend":
            if "host_modes" not in RUNTIME.config["fleet"]:
                send_json(self, 404, {"error": {"message": "host modes not configured", "type": "not_found"}})
                return
            try:
                status = json.loads(Path(RUNTIME.config["fleet"]["host_modes"]["status_path"]).read_text())
            except (OSError, ValueError):
                status = None
            send_json(self, 200, host_mode(RUNTIME.config, status, time.time(), RUNTIME.model_id))
            return
        if path == "/v1/fleet" and getattr(RUNTIME, "catalog", None) is not None:
            send_json(self, 200, fleet_view())
            return
        if path in {"/models", "/v1/models"}:
            payload = []
            for model_id, card in RUNTIME.config["models"].items():  # catalog picks first, then the owner's own
                item = public_card(model_id, card)
                item.update({"object": "model", "owned_by": "tare.tools.local-labs"})
                payload.append(item)
            image_routes = getattr(RUNTIME, "image_routes", None)
            if image_routes is not None:
                payload.extend(get_image_public_cards(image_routes))
            send_json(self, 200, {"object": "list", "data": payload})
            return
        if path == "/props":
            status = RUNTIME.status()
            if RUNTIME.model_id:
                _, card = resolve_model(RUNTIME.config, RUNTIME.model_id)
                status["model"] = public_card(RUNTIME.model_id, card)
            send_json(self, 200, status)
            return
        if path in {"/images/models", "/v1/images/models"}:
            comfy_url = getattr(RUNTIME, "comfy_url", None)
            image_routes = getattr(RUNTIME, "image_routes", None)
            if not comfy_url or not image_routes:
                send_json(self, 404, {"error": {"message": "image routing not configured", "type": "not_found"}})
                return
            catalog = get_image_model_catalog(comfy_url, image_routes)
            send_json(self, 200, catalog)
            return
        if path.startswith("/v1/images/jobs/") or path.startswith("/images/jobs/"):
            comfy_url = getattr(RUNTIME, "comfy_url", None)
            if not comfy_url:
                send_json(self, 404, {"error": {"message": "image routing not configured", "type": "not_found"}})
                return
            rel = path.split("/images/jobs/", 1)[1].strip("/")
            if "/outputs/" in rel:
                parts = rel.split("/outputs/", 1)
                job_id, index_str = parts[0], parts[1]
                try:
                    index = int(index_str)
                    content, mime_type = get_job_output_image(comfy_url, job_id, index)
                except OutputNotFoundError as exc:
                    send_json(self, 404, {"error": {"message": str(exc), "type": "output_not_found"}})
                    return
                except (ImageValidationError, ValueError) as exc:
                    send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_request"}})
                    return
                except (CoordinationError, ComfyBackendError, TimeoutError, ConnectionError, OSError):
                    LOG.exception("failed to get output for job %s index %s", job_id, index_str)
                    send_json(self, 503, {"error": {"message": "Image retrieval from backend failed", "type": "backend_error"}})
                    return
                except Exception:
                    LOG.exception("unexpected error retrieving output for job %s index %s", job_id, index_str)
                    send_json(self, 503, {"error": {"message": "Unexpected error retrieving output", "type": "internal_error"}})
                    return

                try:
                    self.send_response(200)
                    self.send_header("Content-Type", mime_type)
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(content)
                except (ConnectionResetError, BrokenPipeError, OSError):
                    pass
                return
            else:
                job_id = rel
                try:
                    status_info = get_image_job_status(comfy_url, job_id)
                    send_json(self, 200, status_info)
                except (ImageValidationError, ValueError) as exc:
                    send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_request"}})
                except (CoordinationError, ComfyBackendError, TimeoutError, ConnectionError, OSError):
                    LOG.exception("failed to get status for job %s", job_id)
                    send_json(self, 503, {"error": {"message": "Job status check failed on backend", "type": "backend_error"}})
                except Exception:
                    LOG.exception("unexpected error getting status for job %s", job_id)
                    send_json(self, 503, {"error": {"message": "Unexpected error checking job status", "type": "internal_error"}})
                return
        send_json(self, 404, {"error": {"message": "not found", "type": "not_found"}})

    def authorized_body(self, disabled: str) -> dict[str, Any] | None:
        """The JSON object a holder of the node token sent; None once the refusal (404 `disabled`, 401, 400) is sent."""
        if not GPU_API_TOKEN:
            send_json(self, 404, {"error": {"type": disabled, "message": "this node has no API token"}})
            return None
        if not self._has_valid_api_token():
            send_json(self, 401, {"error": {"type": "unauthorized", "message": "Authorization: Bearer <node token>"}})
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > MAX_CONTROL_BODY:
                send_json(self, 413 if length > MAX_CONTROL_BODY else 400,
                          {"error": {"type": "invalid_request", "message": "invalid body length"}})
                return None
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": {"type": "invalid_json", "message": "body must be a JSON object"}})
            return None
        return body

    def reservation_api(self, path: str, method: str) -> None:
        """POST /v1/gpu/reservations, POST /v1/gpu/reservations/<id>/renew, DELETE /v1/gpu/reservations/<id>."""
        body = self.authorized_body("reservations_disabled")
        if body is None:
            return
        parts = path.split("/")  # '', 'v1', 'gpu', 'reservations', <id>, 'renew'
        if method == "POST" and len(parts) == 4:
            status, body, headers = reserve_request(body, self.client_address[0])
        elif method == "POST" and len(parts) == 6 and parts[5] == "renew":
            status, body, headers = renew_request(parts[4], body)
        elif method == "DELETE" and len(parts) == 5:
            status, body, headers = release_request(parts[4], body)
        else:
            status, body, headers = 404, {"error": {"type": "not_found", "message": path}}, {}
        send_json(self, status, body, headers)

    def do_PUT(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not self._check_perimeter(path):
            return
        if path != "/v1/fleet" or getattr(RUNTIME, "catalog", None) is None:
            send_json(self, 404, {"error": {"type": "not_found", "message": path}})
            return
        body = self.authorized_body("fleet_edit_disabled")
        if body is not None:
            send_json(self, *fleet_edit(body))

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not self._check_perimeter(path):
            return
        if path.startswith("/v1/gpu/reservations/"):
            self.reservation_api(path, "DELETE")
            return
        send_json(self, 404, {"error": {"type": "not_found", "message": path}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not self._check_perimeter(path):
            return
        if path == "/v1/gpu/reservations" or path.startswith("/v1/gpu/reservations/"):
            self.reservation_api(path, "POST")
            return
        if path == "/internal/gpu/yield":
            client_ip = self.client_address[0]
            is_loopback = False
            try:
                is_loopback = ipaddress.ip_address(client_ip).is_loopback
            except ValueError:
                is_loopback = client_ip in {"127.0.0.1", "::1", "localhost"}
            if not is_loopback:
                send_json(self, 403, {"error": {"message": "forbidden: loopback client required", "type": "forbidden"}})
                return

            lease = getattr(RUNTIME, "gpu_lease", None)
            if lease is None or not lease.is_enabled:
                send_json(self, 400, {"error": {"message": "GPU coordination is not enabled", "type": "gpu_coordination_disabled"}})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > 4096:
                send_json(self, 400, {"error": {"message": "invalid body length"}})
                return

            try:
                payload = json.loads(self.rfile.read(length))
            except Exception:
                send_json(self, 400, {"error": {"message": "body must be a JSON object"}})
                return

            allowed_keys = {"nonce", "gpu_id"}
            if (not isinstance(payload, dict) or "nonce" not in payload
                    or not set(payload.keys()).issubset(allowed_keys)
                    or not isinstance(payload.get("nonce"), str) or not payload["nonce"]
                    or ("gpu_id" in payload and (not isinstance(payload["gpu_id"], str) or not payload["gpu_id"]))):
                send_json(self, 400, {"error": {"message": "yield request must contain {'nonce': '<string>'} (and optional 'gpu_id')", "type": "invalid_request"}})
                return

            req_gpu_id = payload.get("gpu_id")
            if isinstance(lease, MultiGpuLease):
                yield_gpu = lease.find_image_lease_gpu(payload["nonce"], gpu_id=req_gpu_id)
                if yield_gpu is None:
                    send_json(self, 403, {"error": {"message": "invalid or unheld image lease proof", "type": "invalid_lease_proof"}})
                    return
            else:
                if req_gpu_id is not None:
                    send_json(self, 400, {"error": {"message": "gpu_id is only supported with multi-GPU leases", "type": "invalid_request"}})
                    return
                yield_gpu = None
                if not lease.validate_image_lease(payload["nonce"]):
                    send_json(self, 403, {"error": {"message": "invalid or unheld image lease proof", "type": "invalid_lease_proof"}})
                    return

            yield_lock = (
                RUNTIME.hold_gpu_locks([yield_gpu])
                if yield_gpu is not None and hasattr(RUNTIME, "hold_gpu_locks")
                else RUNTIME.request_lock
            )
            with yield_lock:
                try:
                    # The holder may have exited while this handler waited.
                    if isinstance(lease, MultiGpuLease):
                        if lease.find_image_lease_gpu(payload["nonce"], gpu_id=yield_gpu) != yield_gpu:
                            send_json(self, 403, {"error": {"message": "image lease is no longer held"}})
                            return
                        if hasattr(RUNTIME, "stop_gpus") and getattr(RUNTIME, "is_multi_gpu", False):
                            preserved = RUNTIME.stop_gpus([yield_gpu])
                            resp_body: dict[str, Any] = {
                                "status": "released",
                                "backend_pid": None,
                                "gpu_id": yield_gpu,
                            }
                            if preserved:
                                resp_body["preserved_gpus"] = preserved
                            send_json(self, 200, resp_body)
                            return
                        if (RUNTIME.process is not None and RUNTIME.process.poll() is None
                                and RUNTIME.resident_gpus and yield_gpu not in RUNTIME.resident_gpus):
                            send_json(self, 200, {
                                "status": "released",
                                "backend_pid": None,
                                "gpu_id": yield_gpu,
                                "preserved_gpus": list(RUNTIME.resident_gpus),
                            })
                            return
                    else:
                        if not lease.validate_image_lease(payload["nonce"]):
                            send_json(self, 403, {"error": {"message": "image lease is no longer held"}})
                            return
                    RUNTIME.stop_backend()
                    resp_body = {"status": "released", "backend_pid": None}
                    if yield_gpu is not None:
                        resp_body["gpu_id"] = yield_gpu
                    send_json(self, 200, resp_body)
                except Exception as exc:
                    RUNTIME.last_error = str(exc)
                    send_json(self, 503, {"error": {"message": str(exc), "type": "backend_stop_failed"}})
            return

        if path in {"/v1/images/inputs", "/images/inputs"}:
            comfy_url = getattr(RUNTIME, "comfy_url", None)
            image_routes = getattr(RUNTIME, "image_routes", None)
            if not comfy_url or not image_routes:
                send_json(self, 404, {"error": {"message": "image routing not configured", "type": "not_found"}})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length <= 0:
                send_json(self, 400, {"error": {"message": "invalid body length", "type": "invalid_request"}})
                return
            if length > MAX_IMAGE_BYTES:
                self.close_connection = True
                send_json(self, 413, {"error": {"message": f"image input exceeds {MAX_IMAGE_BYTES} bytes", "type": "payload_too_large"}})
                return
            raw_bytes = self.rfile.read(length)
            if len(raw_bytes) != length:
                send_json(self, 400, {"error": {"message": "truncated upload body", "type": "invalid_request"}})
                return
            content_type = self.headers.get("Content-Type", "")
            filename = self.headers.get("X-Tare-Filename")
            lease = RUNTIME.image_gpu_lease() if hasattr(RUNTIME, "image_gpu_lease") else getattr(RUNTIME, "gpu_lease", None)
            try:
                uploaded = upload_image_input(
                    comfy_url, lease, raw_bytes, content_type=content_type, filename=filename
                )
                send_json(self, 200, uploaded)
            except (ImageValidationError, ValueError) as exc:
                send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_image_input"}})
            except CoordinationError as exc:
                LOG.warning("GPU coordinator check failed during image upload: %s", exc)
                send_json(self, 503, {"error": {"message": str(exc), "type": "gpu_coordination_error"}})
            except (ComfyBackendError, TimeoutError, ConnectionError, OSError):
                LOG.warning("ComfyUI backend upload error")
                send_json(self, 503, {"error": {"message": "Image upload backend unavailable", "type": "backend_error"}})
            except Exception:
                LOG.exception("unexpected error uploading image input")
                send_json(self, 503, {"error": {"message": "Unexpected error uploading image input", "type": "internal_error"}})
            return

        if path in {"/v1/images/jobs", "/images/jobs"}:
            reserved = active_reservation()
            if reserved is not None:
                res_gpus = reserved.get("gpus")
                raw_lease = getattr(RUNTIME, "gpu_lease", None)
                image_gpu = raw_lease.image_gpu if isinstance(raw_lease, MultiGpuLease) else None
                if res_gpus is None or image_gpu is None or image_gpu in res_gpus:
                    send_json(self, 503, *gpu_refusal(None, "gpu_reserved",
                                                      f"the GPU is reserved for {reserved['name']}",
                                                      None, eta=reserved["hard"] - time.monotonic()))
                    return
            comfy_url = getattr(RUNTIME, "comfy_url", None)
            image_routes = getattr(RUNTIME, "image_routes", None)
            if not comfy_url or not image_routes:
                send_json(self, 404, {"error": {"message": "image routing not configured", "type": "not_found"}})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > 4 * 1024 * 1024:
                send_json(self, 400, {"error": {"message": "invalid body length", "type": "invalid_request"}})
                return
            try:
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("body must be a JSON object")
            except Exception as exc:
                send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_json"}})
                return

            lease = RUNTIME.image_gpu_lease() if hasattr(RUNTIME, "image_gpu_lease") else getattr(RUNTIME, "gpu_lease", None)
            try:
                job_id, status = submit_image_job(comfy_url, lease, image_routes, payload)
                send_json(self, 200, {
                    "id": job_id,
                    "status": status,
                    "model": payload.get("model"),
                    "backend": "comfyui",
                })
            except UncertainSubmissionError as exc:
                LOG.warning("uncertain image job submission: %s", exc)
                send_json(self, 503, {
                    "error": {
                        "message": str(exc),
                        "type": "uncertain_submission",
                        "job_id": exc.job_id,
                    }
                })
            except (ImageValidationError, ValueError) as exc:
                send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_image_request"}})
            except CoordinationError as exc:
                LOG.warning("GPU coordinator check failed: %s", exc)
                send_json(self, 503, {"error": {"message": str(exc), "type": "gpu_coordination_error"}})
            except (ComfyBackendError, TimeoutError, ConnectionError, OSError):
                LOG.warning("ComfyUI backend submission error")
                send_json(self, 503, {"error": {"message": "Image generation backend unavailable", "type": "backend_error"}})
            except Exception:
                LOG.exception("unexpected error submitting image job")
                send_json(self, 503, {"error": {"message": "Unexpected error submitting image job", "type": "internal_error"}})
            return

        if (path.startswith("/v1/images/jobs/") or path.startswith("/images/jobs/")) and path.endswith("/cancel"):
            comfy_url = getattr(RUNTIME, "comfy_url", None)
            if not comfy_url:
                send_json(self, 404, {"error": {"message": "image routing not configured", "type": "not_found"}})
                return
            rel = path.split("/images/jobs/", 1)[1]
            job_id = rel[: -len("/cancel")].strip("/")
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    self.rfile.read(min(length, 4096))
            except Exception:
                pass
            try:
                res = cancel_image_job(comfy_url, job_id)
                send_json(self, 200, res)
            except (ImageValidationError, ValueError) as exc:
                send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_request"}})
            except (CoordinationError, ComfyBackendError, TimeoutError, ConnectionError, OSError):
                send_json(self, 503, {"error": {"message": "Cancellation failed on backend", "type": "cancel_failed"}})
            except Exception:
                send_json(self, 503, {"error": {"message": "Unexpected error cancelling job", "type": "internal_error"}})
            return

        if path not in ALLOWED_POST | FLEET_POST:
            send_json(self, 404, {"error": {"message": "not found", "type": "not_found"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > (1024*1024 if path in FLEET_POST else 128*1024*1024):
            send_json(self, 400, {"error": {"message": "invalid body length"}})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            requested = payload.get("model") or RUNTIME.config["fleet"]["default_model"]
            if path in FLEET_POST and (not isinstance(payload.get('model'), str) or not payload['model']):
                raise ValueError('explicit_fleet_model_required')
            if not isinstance(requested, str):
                raise ValueError('model_must_be_string')
            model_id, card = resolve_model(RUNTIME.config, requested)
            if backend_kind(card) != 'llama' and (path in FLEET_POST or BINDING_FIELD in payload):
                # Fleet counting/binding read llama.cpp /props, /apply-template and /tokenize.
                raise ValueError(f'fleet_count_unavailable_for_{backend_kind(card)}_backend')
            if path in {"/v1/chat/completions", "/v1/completions"}:
                payload = apply_default_request_params(card, payload)
            if backend_kind(card) == 'ninfer' and path == '/v1/chat/completions':
                payload = ninfer_chat_request(payload)
        except (ValueError, AttributeError) as exc:
            send_json(self, 400, {"error": {"message": str(exc) if str(exc) else "body must be a JSON object"}})
            return
        except KeyError:
            send_json(self, 404, {"error": {
                "message": f"unknown or unqualified model: {requested}",
                "available_models": sorted(RUNTIME.config["models"]),
            }})
            return

        binding = payload.pop(BINDING_FIELD, None)
        resident_pid = payload.pop('_tare_resident_backend_pid', None)
        if resident_pid is not None and (path != '/completion' or binding is not None
                or type(resident_pid) is not int or resident_pid <= 0
                or payload.get('n_predict') != 1 or payload.get('stream', False) is not False):
            send_json(self, 400, {'error': {'type': 'invalid_resident_readout', 'message': 'invalid resident-only request'}})
            return
        lease = getattr(RUNTIME, "gpu_lease", None) or SharedGpuLease(None)
        route_timeout = .15 if resident_pid is not None else getattr(RUNTIME, "route_timeout", 60.0)
        request_id = str(secrets.token_hex(8))
        target_gpus = None
        if hasattr(RUNTIME, "gpus_for_model"):
            try:
                target_gpus = RUNTIME.gpus_for_model(model_id)
            except ValueError as exc:
                send_json(self, 400, {"error": {"message": str(exc), "type": "invalid_gpu_assignment"}})
                return

        # A reservation's holder shows its secret; everyone else whose model overlaps the reserved GPU(s)
        # waits for it to end (contract gpu-lease/2). Disjoint GPUs on a multi-GPU node stay free.
        reserved = active_reservation()
        reserved_gpus = reserved.get("gpus") if reserved is not None else None
        reservation_applies = (
            reserved is not None
            and (reserved_gpus is None or target_gpus is None or not set(target_gpus).isdisjoint(reserved_gpus))
        )
        secret_matches = reserved is not None and hmac.compare_digest(
            (self.headers.get(RESERVATION_HEADER) or "").encode(), reserved["secret"].encode())
        if reservation_applies and not secret_matches:
            send_json(self, 503, *gpu_refusal(lease, "gpu_reserved", f"the GPU is reserved for {reserved['name']}",
                                              requested, eta=reserved["hard"] - time.monotonic(), gpus=target_gpus))
            return
        holder = secret_matches and (
            reserved_gpus is None or (target_gpus is not None and set(target_gpus).issubset(reserved_gpus))
        )

        try:
            # Text gives way to an image job within seconds; callers escalate instead of queueing.
            # The idle grace keeps the GPU between the calls of one turn (0 when the runtime sets none;
            # resident-only probes never hold it).
            grace = 0.0 if resident_pid is not None else getattr(RUNTIME, "text_idle_grace", 0.0)
            caller = {"address": self.client_address[0], "model": model_id,
                      "client": (self.headers.get("User-Agent") or "unknown")[:120]}
            hold_kwargs: dict[str, Any] = {
                "reason": model_id,
                "yield_to_image": None if holder else TEXT_YIELDS_TO_IMAGE_SECONDS,
                "linger": grace,
                "image_max_wait": None if holder else getattr(RUNTIME, "image_max_wait", IMAGE_MAX_WAIT_SECONDS),
            }
            if isinstance(lease, MultiGpuLease):
                hold_kwargs["gpus"] = target_gpus
            req_lock = (
                RUNTIME.hold_gpu_locks(target_gpus)
                if hasattr(RUNTIME, "hold_gpu_locks")
                else RUNTIME.request_lock
            )
            slot_port = (
                RUNTIME.port_for_gpus(target_gpus)
                if hasattr(RUNTIME, "port_for_gpus")
                else RUNTIME.backend_port
            )
            slot_runtime = (
                RUNTIME.view_for_gpus(target_gpus)
                if hasattr(RUNTIME, "view_for_gpus")
                else RUNTIME
            )
            with TEXT_QUEUE.turn(0 if resident_pid is not None else length, route_timeout, caller, gpus=target_gpus) as waited, \
                    lease.hold("text", request_id, timeout=max(.001, route_timeout - waited), **hold_kwargs):
                with req_lock:
                    try:
                        # Recheck reservation under the lock so a non-holder queued right before
                        # POST /v1/gpu/reservations cannot slip past an active reservation.
                        cur_res = active_reservation()
                        if cur_res is not None:
                            cur_res_gpus = cur_res.get("gpus")
                            cur_applies = (
                                cur_res_gpus is None or target_gpus is None
                                or not set(target_gpus).isdisjoint(cur_res_gpus)
                            )
                            cur_secret_ok = hmac.compare_digest(
                                (self.headers.get(RESERVATION_HEADER) or "").encode(),
                                cur_res["secret"].encode(),
                            )
                            if cur_applies and not cur_secret_ok:
                                send_json(self, 503, *gpu_refusal(
                                    lease, "gpu_reserved", f"the GPU is reserved for {cur_res['name']}",
                                    requested, eta=cur_res["hard"] - time.monotonic(), gpus=target_gpus,
                                ))
                                return
                        if getattr(RUNTIME, "is_multi_gpu", False):
                            try:
                                cur_model_id, _ = resolve_model(RUNTIME.config, requested)
                                cur_gpus = RUNTIME.gpus_for_model(cur_model_id)
                            except (KeyError, ValueError):
                                cur_model_id, cur_gpus = None, None
                            if cur_model_id != model_id or cur_gpus != target_gpus:
                                send_json(self, 409, {'error': {
                                    'type': 'fleet_changed_during_wait',
                                    'message': 'fleet assignment changed while waiting for GPU; retry',
                                }})
                                return
                        if resident_pid is not None:
                            if getattr(RUNTIME, "is_multi_gpu", False) and hasattr(RUNTIME, "slot_for_gpus"):
                                slot = RUNTIME.slot_for_gpus(target_gpus)
                                resident_ok = (
                                    lease.is_enabled
                                    and slot is not None
                                    and slot.model_id == model_id
                                    and slot.process.pid == resident_pid
                                    and slot.process.poll() is None
                                    and RUNTIME.slot_health(slot)
                                )
                            else:
                                resident_ok = (
                                    lease.is_enabled
                                    and RUNTIME.model_id == model_id
                                    and RUNTIME.process is not None
                                    and RUNTIME.process.pid == resident_pid
                                    and RUNTIME.process.poll() is None
                                    and RUNTIME.backend_health()
                                )
                            if not resident_ok:
                                send_json(self, 409, {'error': {'type': 'resident_backend_unavailable',
                                    'message': 'resident backend changed; no model was loaded'}})
                                return
                        operations = []
                        if path == '/v1/fleet/count':
                            if set(payload) != {'model', 'request'} or binding is not None:
                                raise ValueError('fleet_count_envelope_invalid')
                            counted_req = (
                                apply_default_request_params(card, payload['request'])
                                if isinstance(payload.get('request'), dict)
                                else payload['request']
                            )
                            value = count_request(slot_runtime, requested, counted_req, operations)
                            send_json(self, 200, value)
                            return
                        if path == '/v1/fleet/profile':
                            if set(payload) != {'model'} or binding is not None:
                                raise ValueError('fleet_profile_envelope_invalid')
                            RUNTIME.ensure_model(requested)
                            send_json(self, 200, {'profile': effective_profile(slot_runtime, model_id, operations),
                                                  'backend_operations': operations})
                            return
                        if binding is not None:
                            if path != '/v1/chat/completions' or type(payload.get('stream',False)) is not bool:
                                raise ValueError('fleet_binding_requires_chat_and_boolean_stream')
                            profile = check_binding(slot_runtime, requested, payload, binding, operations)
                            observed = {'binding': binding, 'profile': profile, 'backend_operations': operations,
                                'backend_operation_coverage': 'binding_checks_only_excludes_health_loading_and_generation'}
                        elif resident_pid is None:
                            RUNTIME.ensure_model(str(requested))
                            observed = None
                        else:
                            observed = None
                        payload['model'] = model_id
                        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                        try:
                            if resident_pid is not None:
                                proxy_request(self, body, backend_port=slot_port, timeout=15)
                            else:
                                proxy_request(self, body, backend_port=slot_port, fleet_observation=observed)
                            if hasattr(RUNTIME, "touch_gpus"):
                                RUNTIME.touch_gpus(target_gpus)
                            else:
                                RUNTIME.last_used = time.monotonic()
                        except (ConnectionError, http.client.HTTPException, socket.error, OSError) as exc:
                            if lease.is_enabled:
                                LOG.warning("transport error during proxy; stopping backend under GPU lease: %s", exc)
                                if target_gpus is not None and hasattr(RUNTIME, "stop_gpus") and getattr(RUNTIME, "is_multi_gpu", False):
                                    RUNTIME.stop_gpus(target_gpus)
                                else:
                                    RUNTIME.stop_backend()
                            raise
                    except BindingMismatch as exc:
                        send_json(self, 409, {'error': {'message': str(exc), 'type': 'fleet_binding_mismatch'},
                                             'backend_operations': operations})
                    except ValueError as exc:
                        send_json(self, 400, {'error': {'message': str(exc), 'type': 'invalid_fleet_request'},
                                             'backend_operations': operations})
                    except Exception as exc:
                        RUNTIME.last_error = str(exc)
                        LOG.exception("request failed for model=%s", requested)
                        send_json(self, 503, {"error": {
                            "message": str(exc),
                            "type": "qualified_model_gateway_error",
                            "model": requested,
                        }})
        except GpuBusy:
            LOG.info("GPU busy with an image job; text request for model=%s refused", requested)
            send_json(self, 503, *gpu_refusal(lease, "gpu_busy", "GPU busy with an image job; retry elsewhere or later",
                                              requested, gpus=target_gpus))
        except TimeoutError as exc:
            LOG.warning("GPU lease timeout for model=%s: %s", requested, exc)
            send_json(self, 503, *gpu_refusal(lease, "gpu_lease_timeout",
                                              f"timed out waiting for GPU lease ({route_timeout:.0f}s)", requested,
                                              gpus=target_gpus))
        except InterruptedError as exc:
            LOG.warning("GPU lease cancelled for model=%s: %s", requested, exc)
            send_json(self, 503, *gpu_refusal(lease, "gpu_lease_cancelled", "GPU lease acquisition cancelled",
                                              requested, gpus=target_gpus))


def port_is_free(host: str, port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex((host, port)) != 0


def port_is_bindable(host: str, port: int, *, reuse_address: bool = False) -> bool:
    """Probe the next server's bind policy; Windows keeps the conservative probe."""
    with socket.socket() as sock:
        try:
            if reuse_address and os.name != 'nt':
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            return True
        except OSError:
            return False


def wait_until_bindable(host: str, port: int, timeout: float = 90.0, *, reuse_address: bool = False) -> None:
    # NInfer can leave server-side TIME_WAIT sockets. NInfer and Strata reuse
    # those addresses on POSIX; llama-server still needs the exclusive probe.
    deadline = time.monotonic() + timeout
    while not port_is_bindable(host, port, reuse_address=reuse_address):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"backend port {port} still unavailable after {timeout:.0f}s")
        time.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(CATALOG), help="the catalog of qualified models (shipped)")
    parser.add_argument("--fleet", default=str(FLEET_FILE),
                        help="the owner's fleet: which catalog models this node serves, its default, own models "
                             "(written on the first start; edited with PUT /v1/fleet, `tare fleet` or by hand)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--backend-host", default="127.0.0.1")
    parser.add_argument("--backend-port", type=int, default=18080)
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tare-qualified-models"))
    parser.add_argument("--preload", default=None, help="model or alias to load before listening")
    parser.add_argument("--load-timeout", type=float, default=600)
    parser.add_argument("--stop-timeout", type=float, default=90)
    parser.add_argument("--gpu-lock", default=None, help="path to cross-process shared GPU lock file")
    parser.add_argument("--gpu-locks", default=None,
                        help="multi-GPU lock map 'gpu0=/path/gpu-0.lock,gpu1=/path/gpu-1.lock'")
    parser.add_argument("--default-gpu", default=None,
                        help="default GPU id for text models without runtime.gpus (with --gpu-locks)")
    parser.add_argument("--image-gpu", default=None,
                        help="GPU id coordinating managed ComfyUI image jobs (with --gpu-locks)")
    parser.add_argument("--route-timeout", type=float, default=60.0, help="seconds to wait for GPU lease")
    parser.add_argument("--text-idle-grace", type=float, default=TEXT_IDLE_GRACE_SECONDS,
                        help="seconds text keeps the GPU after a request, so back-to-back calls are never split "
                             "by an image or training job (0 releases at once)")
    parser.add_argument("--image-max-wait", type=float, default=IMAGE_MAX_WAIT_SECONDS,
                        help="seconds an image or training job may wait before text stops renewing its idle grace")
    parser.add_argument("--comfy-url", default=None, help="loopback HTTP URL for managed ComfyUI instance")
    parser.add_argument("--image-routes", default=None, help="path to image routes JSON configuration")
    parser.add_argument("--gpu-api-token-file", default=None,
                        help="the node's API token for GPU reservations (default <state-dir>/api-token); none: off")
    parser.add_argument("--require-token-all", action="store_true",
                        help="require the node API token on all gateway endpoints (including /v1/chat/completions and /v1/images/jobs)")
    parser.add_argument("--allowed-cidrs", default=None,
                        help="comma-separated client CIDRs allowed without API token (e.g. 127.0.0.0/8,::1/128,100.64.0.0/10)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    catalog, fleet_path = load_registry(args.config), Path(args.fleet)
    config, missing = compose(catalog, owner_fleet(catalog, fleet_path))
    if missing:
        LOG.warning("the fleet names models the catalog no longer has: %s", ", ".join(missing))
    gpu_locks_map = parse_gpu_locks(args.gpu_locks) if args.gpu_locks else None
    backend_ports = (
        [args.backend_port + idx for idx in range(len(gpu_locks_map))]
        if gpu_locks_map
        else [args.backend_port]
    )
    for bport in backend_ports:
        if not port_is_free(args.backend_host, bport):
            raise SystemExit(f"backend port {bport} is already occupied")

    global RUNTIME
    RUNTIME = FleetRuntime(
        config,
        backend_host=args.backend_host,
        backend_port=args.backend_port,
        state_dir=Path(args.state_dir),
        load_timeout=args.load_timeout,
        stop_timeout=args.stop_timeout,
        gpu_lock=None if gpu_locks_map else args.gpu_lock,
        gpu_locks=gpu_locks_map,
        default_gpu=args.default_gpu,
        image_gpu=args.image_gpu,
        route_timeout=args.route_timeout,
        comfy_url=args.comfy_url,
        image_routes_path=args.image_routes,
        text_idle_grace=args.text_idle_grace,
        image_max_wait=args.image_max_wait,
    )
    RUNTIME.catalog, RUNTIME.fleet_path, RUNTIME.fleet_missing = catalog, fleet_path, missing
    if args.preload:
        preload = args.preload if args.preload in config["models"] or args.preload in config["aliases"] else None
        if preload is None:
            LOG.warning("--preload %s is not in the fleet; preloading the default", args.preload)
        preload_id, _ = resolve_model(config, preload)
        preload_gpus = RUNTIME.gpus_for_model(preload_id)
        preload_kwargs: dict[str, Any] = {"timeout": args.load_timeout}
        if isinstance(RUNTIME.gpu_lease, MultiGpuLease):
            preload_kwargs["gpus"] = preload_gpus
        with RUNTIME.gpu_lease.hold("text", "preload", **preload_kwargs):
            with RUNTIME.hold_gpu_locks(preload_gpus):
                RUNTIME.ensure_model(preload)

    server = ThreadingHTTPServer((args.host, args.port), Handler)

    def idle_watch() -> None:
        while True:
            time.sleep(30)
            with contextlib.suppress(Exception):
                RUNTIME.unload_if_idle()

    threading.Thread(target=idle_watch, name="idle-unload", daemon=True).start()

    def power_watch() -> None:
        while True:  # no nvidia-smi: no readings, and the route says it has none
            if (reading := gpu_sample()) is not None:
                POWER.add(reading[0])
            time.sleep(5)

    threading.Thread(target=power_watch, name="gpu-power", daemon=True).start()

    global GPU_API_TOKEN, REQUIRE_TOKEN_ALL, ALLOWED_NETWORKS
    REQUIRE_TOKEN_ALL = bool(args.require_token_all)
    if args.allowed_cidrs:
        ALLOWED_NETWORKS = tuple(
            ipaddress.ip_network(item.strip(), strict=False)
            for item in args.allowed_cidrs.split(",")
            if item.strip()
        )
    else:
        ALLOWED_NETWORKS = None
    token_file = Path(args.gpu_api_token_file or Path(args.state_dir) / "api-token")
    with contextlib.suppress(OSError):
        GPU_API_TOKEN = token_file.read_text(encoding="utf-8").strip() or None
    LOG.info("GPU reservations %s", "on" if GPU_API_TOKEN else f"off (no token in {token_file})")

    def reservation_watch() -> None:
        while True:  # a holder that stopped renewing frees the GPU within a second of its ttl
            time.sleep(1)
            with contextlib.suppress(Exception):
                active_reservation()

    threading.Thread(target=reservation_watch, name="gpu-reservation", daemon=True).start()

    def fleet_watch() -> None:
        while True:  # a qualified model downloaded to the node joins the fleet within a minute
            with contextlib.suppress(Exception):
                joined = join_arrivals()
                if joined:
                    LOG.info("joined the fleet (weights now on the node): %s", ", ".join(joined))
            time.sleep(60)

    threading.Thread(target=fleet_watch, name="fleet-watch", daemon=True).start()

    def shutdown(signum: int, _frame: Any) -> None:
        LOG.info("received signal %s", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    LOG.info("gateway listening on %s:%s; backend=%s:%s; gpu_lock=%s; comfy_url=%s", args.host, args.port,
             args.backend_host, args.backend_port, args.gpu_lock, args.comfy_url)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        with RUNTIME.hold_gpu_locks(None):
            RUNTIME.stop_backend()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
