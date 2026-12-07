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

        def poll(self):
            return None

        def terminate(self):
            pass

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
