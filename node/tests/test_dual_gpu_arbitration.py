"""Tests for multi-GPU lease arbitration, disjoint-GPU yield, and PCI_BUS_ID enforcement."""
from __future__ import annotations

import contextlib
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tare_node import comfy_routes, gpu as gpu_cli, qualified_fleet, qualified_model_gateway as gw
from tare_node.gpu_lease import GpuBusy, MultiGpuLease, SharedGpuLease, _get_fcntl, parse_gpu_locks

FCNTL = _get_fcntl()
requires_linux_flock = pytest.mark.skipif(
    FCNTL is None, reason="fcntl flock requires Linux/POSIX environment"
)


def _sample_dual_catalog(tmp_path: Path) -> dict:
    w1 = tmp_path / "m_3090.gguf"
    w2 = tmp_path / "m_5070.gguf"
    w3 = tmp_path / "m_dual.gguf"
    for p in (w1, w2, w3):
        p.write_bytes(b"weights")
    return {
        "schema_version": 1,
        "fleet": {
            "name": "dual-gpu-test",
            "default_model": "model-3090",
            "max_resident_models": 1,
        },
        "aliases": {"default": "model-3090"},
        "models": {
            "model-3090": {
                "artifact": {"path": str(w1)},
                "runtime": {
                    "kind": "llama",
                    "binary": "/usr/bin/llama-server",
                    "environment": {"CUDA_VISIBLE_DEVICES": "GPU-3090-UUID"},
                    "args": [],
                    "gpus": ["gpu1"],
                },
            },
            "model-5070": {
                "artifact": {"path": str(w2)},
                "runtime": {
                    "kind": "llama",
                    "binary": "/usr/bin/llama-server",
                    "environment": {"CUDA_VISIBLE_DEVICES": "GPU-5070-UUID"},
                    "args": [],
                    "gpus": ["gpu0"],
                },
            },
            "model-dual": {
                "artifact": {"path": str(w3)},
                "runtime": {
                    "kind": "llama",
                    "binary": "/usr/bin/llama-server",
                    "environment": {"CUDA_VISIBLE_DEVICES": "GPU-5070-UUID,GPU-3090-UUID"},
                    "args": [],
                    "gpus": ["gpu1", "gpu0"],
                },
            },
        },
    }


def test_parse_gpu_locks_and_canonical_ordering(tmp_path: Path) -> None:
    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    parsed = parse_gpu_locks(f"gpu1={l1},gpu0={l0}")
    assert list(parsed) == ["gpu0", "gpu1"]
    assert parsed["gpu0"] == l0 and parsed["gpu1"] == l1

    multi = MultiGpuLease(parsed, default_gpu="gpu1", image_gpu="gpu0")
    assert multi.resolve_gpus(None) == ["gpu1"]
    assert multi.resolve_gpus("all") == ["gpu0", "gpu1"]
    assert multi.resolve_gpus(["gpu1", "gpu0"]) == ["gpu0", "gpu1"]
    assert multi.image_lease().path == l0
    assert multi.path == l1

    with pytest.raises(ValueError, match="Duplicate lock path"):
        parse_gpu_locks(f"gpu0={l0},gpu1={l0}")
    with pytest.raises(ValueError, match="Unknown GPU"):
        multi.resolve_gpus(["gpu9"])
    with pytest.raises(ValueError, match="cannot combine 'all'"):
        multi.resolve_gpus(["all", "gpu0"])


def test_qualified_fleet_validates_runtime_gpus(tmp_path: Path) -> None:
    cat = _sample_dual_catalog(tmp_path)
    qualified_fleet.validate_registry(cat)
    pub = qualified_fleet.public_card("model-dual", cat["models"]["model-dual"])
    assert pub["gpus"] == ["gpu1", "gpu0"]

    bad = _sample_dual_catalog(tmp_path)
    bad["models"]["model-dual"]["runtime"]["gpus"] = ["gpu0", "gpu0"]
    with pytest.raises(qualified_fleet.FleetConfigError, match="runtime.gpus"):
        qualified_fleet.validate_registry(bad)

    bad2 = _sample_dual_catalog(tmp_path)
    bad2["models"]["model-dual"]["runtime"]["gpus"] = ["all"]
    with pytest.raises(qualified_fleet.FleetConfigError, match="runtime.gpus"):
        qualified_fleet.validate_registry(bad2)


def test_ensure_model_injects_pci_bus_id_when_cuda_visible_devices_set(tmp_path: Path, monkeypatch) -> None:
    cat = _sample_dual_catalog(tmp_path)
    multi = MultiGpuLease(
        {"gpu0": tmp_path / "gpu-0.lock", "gpu1": tmp_path / "gpu-1.lock"},
        default_gpu="gpu1",
        image_gpu="gpu0",
    )
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18991,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
    )
    captured: dict = {}

    class FakeProc:
        pid = 42424

        def poll(self):
            return None

        def terminate(self):
            pass

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs["env"]
        return FakeProc()

    monkeypatch.setattr(gw, "wait_until_bindable", lambda *a, **k: None)
    monkeypatch.setattr(gw.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(rt, "backend_health", lambda timeout=2.0: True)
    monkeypatch.setattr(rt, "_verify_identity", lambda mid, card: True)
    monkeypatch.delenv("CUDA_DEVICE_ORDER", raising=False)

    model_id, _ = rt.ensure_model("model-3090")
    assert model_id == "model-3090"
    assert rt.resident_gpus == ("gpu1",)
    assert captured["env"]["CUDA_VISIBLE_DEVICES"] == "GPU-3090-UUID"
    assert captured["env"]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"


def test_ensure_model_masks_unmasked_card_and_overrides_service_cuda_env(tmp_path: Path, monkeypatch) -> None:
    cat = _sample_dual_catalog(tmp_path)
    cat["models"]["model-unmasked-gpu1"] = {
        "artifact": {"path": cat["models"]["model-3090"]["artifact"]["path"]},
        "runtime": {"kind": "llama", "binary": "/usr/bin/llama-server", "environment": {}, "args": [], "gpus": ["gpu1"]},
    }
    cat["models"]["model-default-no-env"] = {
        "artifact": {"path": cat["models"]["model-3090"]["artifact"]["path"]},
        "runtime": {"kind": "llama", "binary": "/usr/bin/llama-server", "args": []},
    }
    cat["models"]["model-unmasked-dual"] = {
        "artifact": {"path": cat["models"]["model-dual"]["artifact"]["path"]},
        "runtime": {
            "kind": "llama", "binary": "/usr/bin/llama-server", "environment": {}, "args": [], "gpus": ["gpu1", "gpu0"],
        },
    }
    multi = MultiGpuLease(
        {"gpu0": tmp_path / "gpu-0.lock", "gpu1": tmp_path / "gpu-1.lock"},
        default_gpu="gpu1",
        image_gpu="gpu0",
    )
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18992,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
    )
    captured: list[dict[str, str]] = []

    class FakeProc:
        pid = 42425

        def __init__(self):
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def kill(self):
            self._rc = -9

    monkeypatch.setattr(gw, "wait_until_bindable", lambda *a, **k: None)
    monkeypatch.setattr(gw.subprocess, "Popen", lambda cmd, **kw: (captured.append(kw["env"]), FakeProc())[1])
    monkeypatch.setattr(rt, "backend_health", lambda timeout=2.0: True)
    monkeypatch.setattr(rt, "_verify_identity", lambda mid, card: True)
    monkeypatch.setattr(rt, "stop_backend", lambda: None)
    # Service process itself has CUDA_VISIBLE_DEVICES=0 and FASTEST_FIRST: backend MUST NOT inherit them.
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "FASTEST_FIRST")

    rt.ensure_model("model-unmasked-gpu1")
    assert captured[-1]["CUDA_VISIBLE_DEVICES"] == "1"
    assert captured[-1]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"

    rt.ensure_model("model-default-no-env")
    assert captured[-1]["CUDA_VISIBLE_DEVICES"] == "1"
    assert captured[-1]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"

    rt.ensure_model("model-unmasked-dual")
    assert captured[-1]["CUDA_VISIBLE_DEVICES"] == "0,1"
    assert captured[-1]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"


def test_ensure_model_refuses_non_numeric_multi_gpu_without_cuda_mask(tmp_path: Path, monkeypatch) -> None:
    cat = _sample_dual_catalog(tmp_path)
    cat["models"]["model-opaque"] = {
        "artifact": {"path": cat["models"]["model-3090"]["artifact"]["path"]},
        "runtime": {"kind": "llama", "binary": "/usr/bin/llama-server", "environment": {}, "args": [], "gpus": ["ampere"]},
    }
    multi = MultiGpuLease(
        {"blackwell": tmp_path / "b.lock", "ampere": tmp_path / "a.lock"},
        default_gpu="ampere",
        image_gpu="blackwell",
    )
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18993,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
    )
    called = {"popen": False, "stopped": False}
    monkeypatch.setattr(gw.subprocess, "Popen", lambda *a, **k: called.__setitem__("popen", True))
    monkeypatch.setattr(rt, "stop_backend", lambda: called.__setitem__("stopped", True))

    with pytest.raises(qualified_fleet.FleetConfigError, match="CUDA_VISIBLE_DEVICES"):
        rt.ensure_model("model-opaque")
    assert called == {"popen": False, "stopped": False}

    # Conflicting card CUDA_DEVICE_ORDER=FASTEST_FIRST with a derived numeric mask must fail closed too.
    cat["models"]["model-fastest"] = {
        "artifact": {"path": cat["models"]["model-3090"]["artifact"]["path"]},
        "runtime": {
            "kind": "llama", "binary": "/usr/bin/llama-server",
            "environment": {"CUDA_DEVICE_ORDER": "FASTEST_FIRST"}, "args": [], "gpus": ["gpu1"],
        },
    }
    rt_num = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18994,
        state_dir=tmp_path / "state2",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=MultiGpuLease(
            {"gpu0": tmp_path / "g0.lock", "gpu1": tmp_path / "g1.lock"},
            default_gpu="gpu1",
            image_gpu="gpu0",
        ),
    )
    with pytest.raises(qualified_fleet.FleetConfigError, match="PCI_BUS_ID"):
        rt_num.ensure_model("model-fastest")
    assert called == {"popen": False, "stopped": False}


def test_gpu_cli_multi_gpu_status_rendering(tmp_path: Path, capsys) -> None:
    locks = {"gpu0": tmp_path / "gpu-0.lock", "gpu1": tmp_path / "gpu-1.lock"}
    st = gpu_cli.status(gpu_locks=locks)
    assert st["multi_gpu"] is True
    assert set(st["gpus"]) == {"gpu0", "gpu1"}
    gpu_cli.show(st)
    out = capsys.readouterr().out
    assert "[gpu0] GPU free" in out
    assert "[gpu1] GPU free" in out


@requires_linux_flock
def test_multi_gpu_concurrent_disjoint_and_atomic_unwind(tmp_path: Path) -> None:
    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    ready = tmp_path / "ready"
    exit_file = tmp_path / "exit"

    # External process holds image lease on gpu0 (e.g. ComfyUI on RTX 5070 Ti).
    child = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from tare_node.gpu_lease import SharedGpuLease
with SharedGpuLease({str(l0)!r}).hold("image", "comfy-job-1") as r:
    Path({str(ready)!r}).write_text(r["nonce"])
    while not Path({str(exit_file)!r}).exists():
        time.sleep(0.03)
"""
    proc = subprocess.Popen([sys.executable, "-c", child])
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert ready.exists()
        nonce0 = ready.read_text().strip()

        multi = MultiGpuLease({"gpu0": l0, "gpu1": l1}, default_gpu="gpu1", image_gpu="gpu0")
        assert multi.find_image_lease_gpu(nonce0) == "gpu0"
        assert multi.validate_image_lease(nonce0, gpu_id="gpu0") is True
        assert multi.validate_image_lease(nonce0, gpu_id="gpu1") is False

        # Text on gpu1 (RTX 3090) succeeds CONCURRENTLY while ComfyUI holds gpu0!
        with multi.hold("text", "llm-3090", gpus=["gpu1"], timeout=1.0, yield_to_image=0.1) as rec:
            assert rec["gpus"] == ["gpu1"]
            assert multi.status()["gpus"]["gpu0"]["held"] is True
            assert multi.status()["gpus"]["gpu1"]["held"] is True

        # Dual-GPU text (Strata ["gpu1", "gpu0"]) must fail fast with GpuBusy without leaking gpu1!
        with pytest.raises(GpuBusy):
            with multi.hold("text", "strata-dual", gpus=["gpu1", "gpu0"], timeout=1.0, yield_to_image=0.05):
                pass
        assert multi.status()["gpus"]["gpu1"]["held"] is False

        # Release gpu0 -> dual-GPU text acquires BOTH in canonical order.
        exit_file.write_text("go")
        proc.wait(timeout=5)
        with multi.hold("text", "strata-dual", gpus=["gpu1", "gpu0"], timeout=2.0) as rec_both:
            assert rec_both["gpus"] == ["gpu0", "gpu1"]
            assert set(rec_both["nonces"]) == {"gpu0", "gpu1"}
    finally:
        exit_file.write_text("go")
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=2)


@requires_linux_flock
def test_gateway_yield_preserves_disjoint_gpu_backend_and_stops_overlapping(tmp_path: Path, monkeypatch) -> None:
    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    cat = _sample_dual_catalog(tmp_path)
    multi = MultiGpuLease({"gpu0": l0, "gpu1": l1}, default_gpu="gpu1", image_gpu="gpu0")
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18992,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
    )
    stopped: list[str] = []

    class AliveProc:
        pid = 51515

        def poll(self):
            return None

    def fake_stop():
        stopped.append(rt.model_id or "")
        rt.process = None
        rt.model_id = None
        rt.resident_gpus = ()

    monkeypatch.setattr(rt, "stop_backend", fake_stop)
    monkeypatch.setattr(gw, "RUNTIME", rt, raising=False)
    monkeypatch.setattr(gw, "ALLOWED_NETWORKS", None)
    monkeypatch.setattr(gw, "REQUIRE_TOKEN_ALL", False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), gw.Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    ready = tmp_path / "ready_yield"
    exit_file = tmp_path / "exit_yield"
    child = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from tare_node.gpu_lease import SharedGpuLease
with SharedGpuLease({str(l0)!r}).hold("image", "comfy-yield-test") as r:
    Path({str(ready)!r}).write_text(r["nonce"])
    while not Path({str(exit_file)!r}).exists():
        time.sleep(0.03)
"""
    proc = subprocess.Popen([sys.executable, "-c", child])
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        nonce0 = ready.read_text().strip()

        def post_yield(payload: dict) -> tuple[int, dict]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/internal/gpu/yield", body=json.dumps(payload),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        # 1. Resident LLM on gpu1 (3090), ComfyUI yields gpu0 (5070 Ti): MUST NOT stop gpu1!
        rt.process = AliveProc()
        rt.model_id = "model-3090"
        rt.resident_gpus = ("gpu1",)
        code, data = post_yield({"nonce": nonce0})
        assert code == 200
        assert data["status"] == "released" and data["backend_pid"] is None
        assert data["gpu_id"] == "gpu0" and data["preserved_gpus"] == ["gpu1"]
        assert stopped == [] and rt.process is not None

        # 2. Resident dual-GPU LLM on (gpu0, gpu1), ComfyUI yields gpu0: MUST stop backend!
        rt.model_id = "model-dual"
        rt.resident_gpus = ("gpu0", "gpu1")
        code, data = post_yield({"nonce": nonce0, "gpu_id": "gpu0"})
        assert code == 200
        assert data["status"] == "released" and data["backend_pid"] is None
        assert stopped == ["model-dual"] and rt.process is None

        # 3. Mismatched gpu_id proof is rejected with 403.
        code, _ = post_yield({"nonce": nonce0, "gpu_id": "gpu1"})
        assert code == 403
    finally:
        exit_file.write_text("go")
        server.shutdown()
        server.server_close()
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=2)


@requires_linux_flock
def test_multi_gpu_failed_acquire_drops_linger_and_status_for_prefers_image_blocker(tmp_path: Path) -> None:
    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    ready = tmp_path / "ready_img1"
    exit_file = tmp_path / "exit_img1"

    # External image job holds gpu1 (with known ETA ticket or owner), while gpu0 is free.
    child = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from tare_node.gpu_lease import SharedGpuLease
with SharedGpuLease({str(l1)!r}).hold("image", "img-on-gpu1", expected_seconds=120) as r:
    Path({str(ready)!r}).write_text(r["nonce"])
    while not Path({str(exit_file)!r}).exists():
        time.sleep(0.03)
"""
    proc = subprocess.Popen([sys.executable, "-c", child])
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert ready.exists()

        multi = MultiGpuLease({"gpu0": l0, "gpu1": l1}, default_gpu="gpu0", image_gpu="gpu1")
        # Dual-GPU acquisition with linger=30s fails on gpu1 -> MUST drop linger on gpu0!
        with pytest.raises(GpuBusy):
            with multi.hold("text", "dual-req", gpus=["gpu0", "gpu1"], timeout=1.0,
                            yield_to_image=0.05, linger=30.0):
                pass
        assert multi.leases["gpu0"].status()["held"] is False

        # Even if gpu0 is held by text, status_for(["gpu0", "gpu1"]) must surface the image blocker on gpu1.
        with multi.hold("text", "text-on-gpu0", gpus=["gpu0"], timeout=1.0):
            st = multi.status_for(["gpu0", "gpu1"])
            assert st["owner"]["kind"] == "image"
            assert st["owner"]["request_id"] == "img-on-gpu1"
    finally:
        exit_file.write_text("go")
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=2)


@requires_linux_flock
def test_inherited_lease_enforces_required_gpu_subset_and_supports_multi_gpu_parent(tmp_path: Path, monkeypatch) -> None:
    from tare_node import gpu_lease_run as runner

    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    ready = tmp_path / "ready_inh"
    exit_file = tmp_path / "exit_inh"

    # Spawn a parent process holding gpu0 ONLY, which then checks inherited_lease as a child.
    child_code = f"""
import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from tare_node.gpu_lease import MultiGpuLease, SharedGpuLease
from tare_node import gpu_lease_run as runner

# Case 1: Parent holds ONLY gpu0 -> child asking for gpu0 succeeds; child asking for gpu1 fails closed.
with SharedGpuLease({str(l0)!r}).hold("image", "p-gpu0") as r0:
    ctx0 = {{'path': str(Path({str(l0)!r}).resolve()), 'gateway': 'http://127.0.0.1:8080', 'pid': os.getpid(), 'nonce': r0['nonce']}}
    env0 = {{**os.environ, runner.LEASE_CONTEXT: json.dumps(ctx0)}}
    ok = subprocess.run([sys.executable, '-c',
        "import sys; sys.path.insert(0, {str(ROOT)!r}); from tare_node import gpu_lease_run as r; "
        "assert r.inherited_lease(required_paths=[{str(l0)!r}]) is not None"], env=env0)
    assert ok.returncode == 0
    bad = subprocess.run([sys.executable, '-c',
        "import sys; sys.path.insert(0, {str(ROOT)!r}); from tare_node import gpu_lease_run as r; "
        "r.inherited_lease(required_paths=[{str(l1)!r}])"], env=env0, capture_output=True)
    assert bad.returncode != 0

# Case 2: Parent holds BOTH gpu0 and gpu1 -> nested child asking for gpu0, gpu1, or both succeeds!
multi = MultiGpuLease({{'gpu0': {str(l0)!r}, 'gpu1': {str(l1)!r}}})
with multi.hold("image", "p-both", gpus="all") as rb:
    ctx_both = {{
        'locks': {{str(Path(rb['paths'][g]).resolve()): rb['nonces'][g] for g in rb['gpus']}},
        'gateway': 'http://127.0.0.1:8080',
        'pid': os.getpid(),
    }}
    env_both = {{**os.environ, runner.LEASE_CONTEXT: json.dumps(ctx_both)}}
    ok_both = subprocess.run([sys.executable, '-c',
        "import sys; sys.path.insert(0, {str(ROOT)!r}); from tare_node import gpu_lease_run as r; "
        "assert r.inherited_lease(required_paths=[{str(l0)!r}, {str(l1)!r}]) is not None; "
        "assert r.inherited_lease(lock_path={str(l1)!r}) is not None"], env=env_both)
    assert ok_both.returncode == 0
print("INHERITED_MULTI_OK")
"""
    res = subprocess.run([sys.executable, "-c", child_code], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr + res.stdout
    assert "INHERITED_MULTI_OK" in res.stdout


def test_multi_gpu_per_gpu_resident_slots_coexist_and_evict_selectively(tmp_path: Path, monkeypatch) -> None:
    cat = _sample_dual_catalog(tmp_path)
    cat["models"]["model-5070"]["runtime"]["idle_unload_seconds"] = 60
    cat["models"]["model-3090"]["runtime"]["idle_unload_seconds"] = 600
    multi = MultiGpuLease(
        {"gpu0": tmp_path / "gpu-0.lock", "gpu1": tmp_path / "gpu-1.lock"},
        default_gpu="gpu1",
        image_gpu="gpu0",
    )
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18995,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
    )
    spawned: list[tuple[list[str], object]] = []
    next_pid = [60000]

    class TrackedProc:
        def __init__(self, pid: int):
            self.pid = pid
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def kill(self):
            self._rc = -9

    def fake_popen(cmd, **kw):
        next_pid[0] += 1
        p = TrackedProc(next_pid[0])
        spawned.append((cmd, p))
        return p

    monkeypatch.setattr(gw, "wait_until_bindable", lambda *a, **k: None)
    monkeypatch.setattr(gw.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(rt, "backend_health", lambda timeout=2.0: True)
    monkeypatch.setattr(rt, "_verify_identity", lambda mid, card: True)

    # 1. Load model-3090 (gpu1 -> port 18996) and model-5070 (gpu0 -> port 18995): BOTH coexist!
    rt.ensure_model("model-3090")
    rt.ensure_model("model-5070")
    assert len(spawned) == 2
    cmd_3090, proc_3090 = spawned[0]
    cmd_5070, proc_5070 = spawned[1]
    assert cmd_3090[cmd_3090.index("--port") + 1] == "18996"
    assert cmd_5070[cmd_5070.index("--port") + 1] == "18995"
    assert proc_3090.poll() is None and proc_5070.poll() is None

    st = rt.status()
    assert st["max_resident_models"] == 2
    assert st["current_model"] == "model-3090"  # default_gpu primary
    assert st["resident_gpus"] == ["gpu0", "gpu1"]
    assert st["resident_slots"]["gpu0"]["model"] == "model-5070"
    assert st["resident_slots"]["gpu0"]["port"] == 18995
    assert st["resident_slots"]["gpu1"]["model"] == "model-3090"
    assert st["resident_slots"]["gpu1"]["port"] == 18996

    # Fast-path hit on either GPU must not respawn or evict the other.
    _, dt0 = rt.ensure_model("model-5070")
    _, dt1 = rt.ensure_model("model-3090")
    assert dt0 == 0.0 and dt1 == 0.0 and len(spawned) == 2

    # 2. Idle unload evicts ONLY idle gpu0, leaving active gpu1 resident.
    rt._gpu_slots["gpu0"].last_used = time.monotonic() - 120
    rt._gpu_slots["gpu1"].last_used = time.monotonic() - 10
    assert rt.unload_if_idle() is True
    assert proc_5070.poll() is not None
    assert proc_3090.poll() is None
    assert rt.status()["resident_slots"]["gpu0"] is None
    assert rt.status()["resident_slots"]["gpu1"]["model"] == "model-3090"

    # 3. Reload gpu0, then load dual-GPU model-dual: stops BOTH single-GPU slots and binds primary port.
    rt.ensure_model("model-5070")
    proc_5070_b = spawned[-1][1]
    rt.ensure_model("model-dual")
    cmd_dual, proc_dual = spawned[-1]
    assert proc_3090.poll() is not None and proc_5070_b.poll() is not None
    assert cmd_dual[cmd_dual.index("--port") + 1] == "18995"
    assert rt.status()["resident_gpus"] == ["gpu0", "gpu1"]
    assert rt.status()["resident_slots"]["gpu0"]["model"] == "model-dual"
    assert rt.status()["resident_slots"]["gpu1"]["model"] == "model-dual"

    # 4. Loading model-3090 steps down cleanly: stops model-dual and leaves gpu0 free.
    rt.ensure_model("model-3090")
    assert proc_dual.poll() is not None
    st_after = rt.status()
    assert st_after["resident_gpus"] == ["gpu1"]
    assert st_after["resident_slots"]["gpu0"] is None
    assert st_after["resident_slots"]["gpu1"]["model"] == "model-3090"


def test_multi_gpu_text_queue_runs_disjoint_gpus_concurrently_and_serializes_dual() -> None:
    q = gw.TextQueue()
    caller = {"address": "127.0.0.1", "client": "test"}
    gpu1_entered = threading.Event()
    gpu0_entered = threading.Event()
    release_gpu1 = threading.Event()
    release_gpu0 = threading.Event()
    dual_entered = threading.Event()
    big_gpu0_entered = threading.Event()
    both_running_snapshot: dict = {}

    def run_gpu1():
        with q.turn(100, 5.0, {**caller, "model": "m1"}, gpus=["gpu1"]):
            gpu1_entered.set()
            release_gpu1.wait(5.0)

    def run_gpu0():
        assert gpu1_entered.wait(2.0)
        with q.turn(100, 5.0, {**caller, "model": "m0"}, gpus=["gpu0"]):
            gpu0_entered.set()
            both_running_snapshot.update(q.status())
            release_gpu0.wait(5.0)

    def run_dual():
        assert gpu0_entered.wait(2.0)
        with q.turn(50, 5.0, {**caller, "model": "mdual"}, gpus=["gpu0", "gpu1"]):
            dual_entered.set()

    def run_big_gpu0():
        assert gpu0_entered.wait(2.0)
        time.sleep(0.05)  # arrive behind waiting dual request (size 50 < 500)
        with q.turn(500, 5.0, {**caller, "model": "m0-big"}, gpus=["gpu0"]):
            assert dual_entered.is_set(), "dual-GPU waiter must not be starved by larger gpu0 request"
            big_gpu0_entered.set()

    threads = [
        threading.Thread(target=run_gpu1),
        threading.Thread(target=run_gpu0),
        threading.Thread(target=run_dual),
        threading.Thread(target=run_big_gpu0),
    ]
    for t in threads:
        t.start()
    assert gpu0_entered.wait(2.0), "gpu0 must enter concurrently while gpu1 is running"
    assert set(both_running_snapshot.get("running_by_gpu", {})) == {"gpu0", "gpu1"}
    time.sleep(0.1)
    assert not dual_entered.is_set()
    release_gpu0.set()
    time.sleep(0.05)
    assert not dual_entered.is_set()  # still waiting on gpu1
    assert not big_gpu0_entered.is_set()  # waiting behind smaller dual waiter
    release_gpu1.set()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()
    assert dual_entered.is_set() and big_gpu0_entered.is_set()


@requires_linux_flock
def test_gateway_concurrent_dual_gpu_http_inference_and_selective_yield(tmp_path: Path, monkeypatch) -> None:
    from http.server import BaseHTTPRequestHandler

    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    cat = _sample_dual_catalog(tmp_path)

    gpu1_in_flight = threading.Event()
    release_gpu1 = threading.Event()
    events: list[str] = []

    def make_backend(model_id: str, model_path: str, block: bool):
        class BackendHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/health":
                    body = json.dumps({"status": "ok"}).encode()
                elif self.path == "/props":
                    body = json.dumps({"model_path": model_path}).encode()
                else:
                    body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                if block:
                    gpu1_in_flight.set()
                    release_gpu1.wait(5.0)
                events.append(f"served:{model_id}")
                body = json.dumps({
                    "id": f"resp-{model_id}",
                    "model": model_id,
                    "choices": [{"message": {"role": "assistant", "content": model_id}}],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), BackendHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    b0 = make_backend("model-5070", cat["models"]["model-5070"]["artifact"]["path"], block=False)
    b1 = make_backend("model-3090", cat["models"]["model-3090"]["artifact"]["path"], block=True)
    port_by_gpu = {"gpu0": b0.server_port, "gpu1": b1.server_port}

    multi = MultiGpuLease({"gpu0": l0, "gpu1": l1}, default_gpu="gpu1", image_gpu="gpu0")
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=b0.server_port,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
        text_idle_grace=0.0,
    )
    rt._gpu_ports = dict(port_by_gpu)

    procs: dict[str, object] = {}

    class LiveFakeProc:
        def __init__(self, pid: int, name: str):
            self.pid = pid
            self.name = name
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0
            events.append(f"stopped:{self.name}")

        def kill(self):
            self._rc = -9

    pid_counter = [70000]

    def fake_popen(cmd, **kw):
        pid_counter[0] += 1
        alias = cmd[cmd.index("--alias") + 1]
        p = LiveFakeProc(pid_counter[0], alias)
        procs[alias] = p
        return p

    real_popen = subprocess.Popen
    monkeypatch.setattr(gw, "wait_until_bindable", lambda *a, **k: None)
    monkeypatch.setattr(gw.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(gw, "RUNTIME", rt, raising=False)
    monkeypatch.setattr(gw, "TEXT_QUEUE", gw.TextQueue())
    monkeypatch.setattr(gw, "ALLOWED_NETWORKS", None)
    monkeypatch.setattr(gw, "REQUIRE_TOKEN_ALL", False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), gw.Handler)
    gw_port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post_json(path: str, payload: dict) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=10)
        conn.request("POST", path, body=json.dumps(payload), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    ready = tmp_path / "ready_img0"
    exit_img = tmp_path / "exit_img0"
    img_proc = None
    try:
        gpu1_res: dict = {}

        def call_gpu1():
            code, data = post_json("/v1/chat/completions", {
                "model": "model-3090", "messages": [{"role": "user", "content": "hi"}],
            })
            gpu1_res["code"] = code
            gpu1_res["data"] = data

        t1 = threading.Thread(target=call_gpu1)
        t1.start()
        assert gpu1_in_flight.wait(5.0), "model-3090 did not reach gpu1 backend"

        # While gpu1 is blocked mid-request, gpu0 MUST complete immediately in parallel!
        code0, data0 = post_json("/v1/chat/completions", {
            "model": "model-5070", "messages": [{"role": "user", "content": "hi"}],
        })
        assert code0 == 200 and data0["model"] == "model-5070"
        assert procs["model-3090"].poll() is None and procs["model-5070"].poll() is None

        # Now ComfyUI acquires gpu0 image lease and yields gpu0 WHILE gpu1 is STILL mid-request!
        child = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from tare_node.gpu_lease import SharedGpuLease
with SharedGpuLease({str(l0)!r}).hold("image", "comfy-concurrent") as r:
    Path({str(ready)!r}).write_text(r["nonce"])
    while not Path({str(exit_img)!r}).exists():
        time.sleep(0.03)
"""
        img_proc = real_popen([sys.executable, "-c", child])
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        nonce0 = ready.read_text().strip()

        y_code, y_data = post_json("/internal/gpu/yield", {"nonce": nonce0, "gpu_id": "gpu0"})
        assert y_code == 200
        assert y_data["gpu_id"] == "gpu0"
        assert y_data["preserved_gpus"] == ["gpu1"]
        assert procs["model-5070"].poll() is not None  # gpu0 stopped
        assert procs["model-3090"].poll() is None      # gpu1 STILL running!

        # Finish gpu1 request cleanly and release gpu0 image lease.
        release_gpu1.set()
        t1.join(timeout=5.0)
        assert not t1.is_alive()
        assert gpu1_res["code"] == 200 and gpu1_res["data"]["model"] == "model-3090"
        exit_img.write_text("go")
        img_proc.wait(timeout=5.0)
        img_proc = None

        # Alias retargeted to a different GPU while waiting must return 409 without evicting the other GPU.
        cat["aliases"]["default"] = "model-5070"
        orig_hold = rt.hold_gpu_locks

        @contextlib.contextmanager
        def mutating_hold(gpus=None, **kw):
            with orig_hold(gpus, **kw):
                cat["aliases"]["default"] = "model-3090"
                yield

        monkeypatch.setattr(rt, "hold_gpu_locks", mutating_hold)
        c_stale, d_stale = post_json("/v1/chat/completions", {
            "model": "default", "messages": [{"role": "user", "content": "hi"}],
        })
        assert c_stale == 409 and d_stale["error"]["type"] == "fleet_changed_during_wait"
        assert procs["model-3090"].poll() is None
    finally:
        release_gpu1.set()
        exit_img.write_text("go")
        server.shutdown()
        server.server_close()
        b0.shutdown()
        b0.server_close()
        b1.shutdown()
        b1.server_close()
        if img_proc is not None:
            with contextlib.suppress(Exception):
                img_proc.terminate()
                img_proc.wait(timeout=2)


def test_multi_gpu_status_payload_exposes_model_gpus_and_aliases(tmp_path: Path) -> None:
    lease = MultiGpuLease(
        {"gpu0": tmp_path / "gpu-0.lock", "gpu1": tmp_path / "gpu-1.lock"},
        default_gpu="gpu1",
        image_gpu="gpu1",
    )
    catalog = {
        "fleet": {"default_model": "model-b"},
        "aliases": {"default": "model-b", "fast": "model-a"},
        "models": {
            "model-a": {"runtime": {"gpus": ["gpu0"], "args": []}},
            "model-b": {"runtime": {"gpus": ["gpu1"], "args": []}},
            "model-dual": {"runtime": {"gpus": ["gpu0", "gpu1"], "args": []}},
            "model-implicit": {"runtime": {"args": []}},
        },
    }
    rt = gw.FleetRuntime(
        catalog,
        backend_host="127.0.0.1",
        backend_port=18080,
        state_dir=tmp_path,
        load_timeout=10,
        stop_timeout=5,
        gpu_lease=lease,
    )
    payload = rt.status()
    assert payload["model_gpus"] == {
        "model-a": ["gpu0"],
        "model-b": ["gpu1"],
        "model-dual": ["gpu0", "gpu1"],
        "model-implicit": ["gpu1"],
        "default": ["gpu1"],
        "fast": ["gpu0"],
    }


def test_default_request_params_validation_and_non_destructive_merge() -> None:
    from tare_node.qualified_fleet import (
        FleetConfigError,
        apply_default_request_params,
        ninfer_chat_request,
        validate_registry,
    )

    card = {
        "artifact": {"path": "/models/daisy.ninfer"},
        "runtime": {
            "kind": "ninfer",
            "binary": "/opt/ninfer/ninfer-serve",
            "args": [],
            "default_request_params": {
                "temperature": 1.0,
                "top_p": 0.95,
                "top_k": 20,
                "min_p": 0.0,
                "chat_template_kwargs": {"reasoning_effort": "medium"},
            },
        },
    }
    reg = {
        "schema_version": 1,
        "fleet": {"max_resident_models": 1, "default_model": "daisy"},
        "aliases": {"default": "daisy"},
        "models": {"daisy": card},
    }
    validate_registry(reg)

    # 1. Bare request inherits defaults and NInfer promotes reasoning_effort to top level.
    bare = ninfer_chat_request(apply_default_request_params(card, {"model": "daisy", "messages": []}))
    assert bare["temperature"] == 1.0 and bare["top_p"] == 0.95 and bare["top_k"] == 20 and bare["min_p"] == 0.0
    assert bare["reasoning_effort"] == "medium" and "chat_template_kwargs" not in bare

    # 2. Client-supplied sampling and explicit reasoning_effort / enable_thinking override defaults.
    custom = ninfer_chat_request(apply_default_request_params(card, {
        "model": "daisy", "messages": [], "temperature": 0.2,
        "chat_template_kwargs": {"reasoning_effort": "low", "enable_thinking": False},
    }))
    assert custom["temperature"] == 0.2
    assert custom["reasoning_effort"] == "low" and custom["enable_thinking"] is False

    # 3. Client top-level reasoning_effort is never clobbered by default chat_template_kwargs.
    top_override = ninfer_chat_request(apply_default_request_params(card, {
        "model": "daisy", "messages": [], "reasoning_effort": "xhigh",
    }))
    assert top_override["reasoning_effort"] == "xhigh"

    # 4. Disallowed keys (such as messages/model/tools) fail closed in validate_registry().
    bad_card = {**card, "runtime": {**card["runtime"], "default_request_params": {"messages": []}}}
    with pytest.raises(FleetConfigError, match="disallowed key"):
        validate_registry({**reg, "models": {"daisy": bad_card}})

    # 5. Fleet-count digest parity: applying defaults to both count request and chat generation keeps binding hashes identical.
    from tare_node.fleet_count import digest
    wire = {"model": "daisy", "messages": [{"role": "user", "content": "OK"}], "stream": False}
    counted_req = apply_default_request_params(card, wire)
    gen_req = apply_default_request_params(card, wire)
    assert digest(counted_req) == digest(gen_req)


def test_per_gpu_remote_reservation_api_and_status_view(tmp_path: Path, monkeypatch) -> None:
    import os
    cat = _sample_dual_catalog(tmp_path)
    multi = MultiGpuLease(
        {"gpu0": tmp_path / "gpu-0.lock", "gpu1": tmp_path / "gpu-1.lock"},
        default_gpu="gpu1",
        image_gpu="gpu1",
    )
    rt = gw.FleetRuntime(
        cat,
        backend_host="127.0.0.1",
        backend_port=18995,
        state_dir=tmp_path / "state",
        load_timeout=5.0,
        stop_timeout=2.0,
        gpu_lease=multi,
    )
    if not hasattr(os, "O_DIRECTORY"):
        rt.state_dir = None  # Windows lacks POSIX dir fsync used by next_fence()
    else:
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    reserved_calls: list[dict] = []
    ended_ids: list[str] = []
    monkeypatch.setattr(multi, "reserve", lambda rid, secs, *, wait, reason="", gpus=None: reserved_calls.append(
        {"id": rid, "secs": secs, "wait": wait, "reason": reason, "gpus": multi.resolve_gpus("all" if gpus is None else gpus)}
    ))
    monkeypatch.setattr(multi, "end_reservation", lambda rid, wait=2.0: ended_ids.append(rid) or True)
    monkeypatch.setattr(gw, "RUNTIME", rt, raising=False)
    monkeypatch.setattr(gw, "RESERVATION", None)
    monkeypatch.setattr(gw, "FENCE", 0)

    # Invalid GPU id fails closed with 400 before taking any lease.
    st_bad, body_bad, _ = gw.reserve_request({"name": "bench", "max_seconds": 60, "gpus": ["gpu9"]}, "127.0.0.1")
    assert st_bad == 400 and body_bad["error"]["type"] == "invalid_reservation"
    assert not reserved_calls

    # Reserve ONLY gpu0: status exposes per-GPU reservation on gpu0 only and leaves gpu1 clean!
    st_ok, body_ok, _ = gw.reserve_request({"name": "bench", "holder": "acer", "max_seconds": 300, "gpus": ["gpu0"]}, "127.0.0.1")
    assert st_ok == 201 and body_ok["gpus"] == ["gpu0"]
    assert reserved_calls[-1]["gpus"] == ["gpu0"]
    status = gw.with_reservation(rt.status())
    coord = status["gpu_coordination"]
    assert coord["reservation"]["gpus"] == ["gpu0"]
    assert coord["gpus"]["gpu0"]["reservation"]["name"] == "bench"
    assert "reservation" not in coord["gpus"]["gpu1"]
    assert coord.get("eta_seconds") is None  # default_gpu is gpu1, which is not reserved

    # Release cleanly.
    st_rel, _, _ = gw.release_request(body_ok["id"], {"secret": body_ok["secret"], "fence": body_ok["fence"]})
    assert st_rel == 200 and ended_ids == [body_ok["id"]]

    # Omitting gpus on multi-GPU reserves ALL configured GPUs.
    st_all, body_all, _ = gw.reserve_request({"name": "full", "max_seconds": 300}, "127.0.0.1")
    assert st_all == 201 and body_all["gpus"] == ["gpu0", "gpu1"]
    status_all = gw.with_reservation(rt.status())
    assert status_all["gpu_coordination"]["gpus"]["gpu0"]["reservation"]["name"] == "full"
    assert status_all["gpu_coordination"]["gpus"]["gpu1"]["reservation"]["name"] == "full"
    assert status_all["gpu_coordination"]["eta_seconds"] == status_all["gpu_coordination"]["reservation"]["seconds_left"]
    gw.release_request(body_all["id"], {"secret": body_all["secret"], "fence": body_all["fence"]})


@requires_linux_flock
def test_multi_gpu_zero_wait_reserve_probes_all_idle_gpus_and_unwinds_on_contention(tmp_path: Path) -> None:
    l0 = tmp_path / "gpu-0.lock"
    l1 = tmp_path / "gpu-1.lock"
    multi = MultiGpuLease({"gpu0": l0, "gpu1": l1}, default_gpu="gpu1", image_gpu="gpu1")

    # 1. Even with wait=0 (1ms floor) across multiple GPUs, real flock+fsync on gpu0 must not
    # starve gpu1 before gpu1 gets its non-blocking probe.
    for idx in range(3):
        rid = f"zero-wait-ok-{idx}"
        multi.reserve(rid, 30, wait=0, reason="idle-all", gpus="all")
        try:
            st = multi.status()
            assert st["gpus"]["gpu0"]["held"] is True
            assert st["gpus"]["gpu1"]["held"] is True
        finally:
            assert multi.end_reservation(rid) is True
            assert multi.status()["gpus"]["gpu0"]["held"] is False
            assert multi.status()["gpus"]["gpu1"]["held"] is False

    # 2. When gpu1 is actually held by another process, wait=0 must fail fast with TimeoutError
    # AND cleanly unwind gpu0 without leaving a partial lock behind.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import sys, time\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                f"from tare_node.gpu_lease import SharedGpuLease\n"
                f"lease = SharedGpuLease({str(l1)!r})\n"
                "with lease.hold('image', 'ext-gpu1'):\n"
                "    print('LOCKED', flush=True)\n"
                "    time.sleep(10)\n"
            ),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            multi.reserve("zero-wait-busy", 30, wait=0, reason="contended", gpus="all")
        assert time.monotonic() - t0 < 2.0
        st_after = multi.status()
        assert st_after["gpus"]["gpu0"]["held"] is False
        assert st_after["gpus"]["gpu1"]["held"] is True
    finally:
        holder.terminate()
        holder.wait(timeout=5)

