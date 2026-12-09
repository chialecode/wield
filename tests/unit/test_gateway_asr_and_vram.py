"""Offline quiet unit tests for L1 gateway Mandarin ASR, SSE, privacy lock, and VRAM arbitrator."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable, Collection, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import psutil
import pytest

from wield.gateway import (
    GATEWAY_VERSION,
    OFFLINE_PRIVACY_ERROR_CODE,
    AsrJobCancelledError,
    AsrWorkerRunResult,
    ComponentEnvManager,
    GatewayConfig,
    GatewayEventBus,
    GlobalVramReading,
    HardwareTelemetryProvider,
    InsufficientVramError,
    OfflinePrivacyBlockedError,
    PerSlotJobManager,
    ProcessGpuMemory,
    SlotPriority,
    SubprocessAsrWorkerRunner,
    VramArbitrator,
    create_gateway_app,
    create_guarded_async_client,
    heal_pyvenv_cfg,
    is_host_allowed_under_privacy_lock,
    remove_gateway_discovery,
    validate_env_packages,
    write_gateway_discovery,
)
from wield.gateway.env_manager import CommandOutput, parse_pyvenv_cfg
from wield.gateway.telemetry import (
    PDH_METRIC_DEDICATED,
    PDH_METRIC_SHARED,
    aggregate_pdh_gpu_memory_by_pid,
    build_pdh_fallback_estimate,
    build_pdh_gpu_counter_path,
    compute_wddm_safety_margin_mib,
    detect_sysmem_overflow,
    parse_pdh_gpu_instance_name,
)
from wield.gateway.workers import asr_worker
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobProgressEvent,
    AsrJobStartedEvent,
    AsrSegmentReadyEvent,
    GatewayEvent,
    GatewayEventKind,
    PrivacyLockChangedEvent,
)
from wield.sdk.gateway_types import (
    GATEWAY_ASR_JOBS_PATH,
    GATEWAY_EVENTS_PATH,
    GATEWAY_HEALTH_PATH,
    GATEWAY_PRIVACY_LOCK_PATH,
    GATEWAY_VRAM_PANIC_FREE_PATH,
    GATEWAY_VRAM_STATUS_PATH,
    GatewayDiscovery,
    SlotResidency,
)
from wield.sdk.media_types import (
    AsrEngineKind,
    AsrJobProgress,
    AsrJobRequest,
    TranscriptSegment,
    TranscriptStatus,
    TranscriptToken,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_SRC_DIR = REPO_ROOT / "packages" / "wield-gateway" / "src" / "wield" / "gateway"


def _parse_sse_frames(raw_text: str) -> list[GatewayEvent]:
    events: list[GatewayEvent] = []
    for block in raw_text.split("\n\n"):
        lines = [line for line in block.splitlines() if line and not line.startswith(":")]
        if not lines:
            continue
        data_parts = [line[len("data:") :].strip() for line in lines if line.startswith("data:")]
        if not data_parts:
            continue
        payload = json.loads("\n".join(data_parts))
        events.append(GatewayEvent.from_dict(payload))
    return events


class _StubGlobalReader:
    def __init__(self, reading: GlobalVramReading) -> None:
        self.reading = reading

    def read(self) -> GlobalVramReading:
        return self.reading


class _StubPdhReader:
    def __init__(self, mapping: dict[int, ProcessGpuMemory] | None = None, *, fail: bool = False) -> None:
        self.mapping = mapping or {}
        self.fail = fail

    def snapshot(self, *, target_pid: int | None = None) -> dict[int, ProcessGpuMemory]:
        if self.fail:
            raise OSError("PDH counter registry damaged")
        if target_pid is not None:
            item = self.mapping.get(target_pid)
            return {target_pid: item} if item is not None else {}
        return dict(self.mapping)


class _FakeJobBackend:
    def __init__(self, used_holder: list[float]) -> None:
        self._used = used_holder
        self._slot_vram: dict[str, float] = {}
        self._next_pid = 40000
        self.terminated: list[str] = []

    def spawn_slot(self, slot_id: str, model_id: str, estimated_vram_mib: float) -> int:
        del model_id
        self._next_pid += 1
        self._slot_vram[slot_id] = estimated_vram_mib
        self._used[0] += estimated_vram_mib
        return self._next_pid

    def terminate_slot(self, slot_id: str) -> None:
        self.terminated.append(slot_id)
        freed = self._slot_vram.pop(slot_id, 0.0)
        self._used[0] = max(0.0, self._used[0] - freed)


class _FakeTelemetryBackend:
    def __init__(self, total_mib: float, used_holder: list[float]) -> None:
        self._total = total_mib
        self._used = used_holder

    def read_global_vram_mib(self) -> GlobalVramReading:
        used = self._used[0]
        return GlobalVramReading(
            total_mib=self._total,
            used_mib=used,
            free_mib=max(0.0, self._total - used),
            gpu_name="Synthetic RTX Test GPU",
            driver_version="621.14",
            available=True,
            backend="nvml+pdh",
        )

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
        del pids
        return {}


class _DeterministicMandarinRunner:
    """Offline fake ASR worker emitting synthetic Mandarin segments with optional pause."""

    def __init__(
        self,
        *,
        segments: list[TranscriptSegment] | None = None,
        step_delay_sec: float = 0.01,
        hold_until_cancel: bool = False,
        fail_message: str | None = None,
    ) -> None:
        self._segments = segments or [
            TranscriptSegment(
                index=0,
                start_ms=1000,
                end_ms=2800,
                text="大家好。",
                tokens=(TranscriptToken("大家", 1000, 1900), TranscriptToken("好", 1900, 2800)),
            ),
            TranscriptSegment(
                index=1,
                start_ms=3200,
                end_ms=7500,
                text="今天是2026年12月6日，我们正在测试离线语音转字幕。",
                tokens=(TranscriptToken("今天", 3200, 3900),),
            ),
            TranscriptSegment(
                index=2,
                start_ms=8000,
                end_ms=10000,
                text="点击时间戳即可精准跳转播放。",
                tokens=(),
            ),
        ]
        self._step_delay_sec = step_delay_sec
        self._hold_until_cancel = hold_until_cancel
        self._fail_message = fail_message
        self.started_event = asyncio.Event()
        self.seen_requests: list[AsrJobRequest] = []

    async def run(
        self,
        request: AsrJobRequest,
        *,
        cancel_event: asyncio.Event,
        on_segment: Callable[[TranscriptSegment, int, int, float], None],
        on_progress: Callable[[int, int, float], None],
    ) -> AsrWorkerRunResult:
        self.seen_requests.append(request)
        self.started_event.set()
        if self._fail_message is not None:
            raise RuntimeError(self._fail_message)

        total_ms = 10000
        if self._hold_until_cancel:
            on_progress(500, total_ms, 0.05)
            await cancel_event.wait()
            raise AsrJobCancelledError("Cancelled while running")

        emitted = 0
        for idx, seg in enumerate(self._segments, start=1):
            if cancel_event.is_set():
                raise AsrJobCancelledError("Cancelled between segments")
            if self._step_delay_sec > 0:
                await asyncio.sleep(self._step_delay_sec)
            if cancel_event.is_set():
                raise AsrJobCancelledError("Cancelled between segments")
            ratio = round(idx / len(self._segments), 4)
            on_segment(seg, seg.end_ms, total_ms, ratio)
            emitted += 1
        return AsrWorkerRunResult(segment_count=emitted, duration_ms=total_ms)


# =============================================================================
# 1. Static AST & Runtime Zero-CUDA / Zero-GUI / PdhAddEnglishCounterW Checks
# =============================================================================


def test_control_plane_ast_forbids_gui_cuda_ai_and_localized_pdh() -> None:
    forbidden_roots = {
        "pyside6",
        "pyqt6",
        "pyqt5",
        "shiboken6",
        "torch",
        "torchaudio",
        "torchvision",
        "onnxruntime",
        "sherpa_onnx",
        "ctranslate2",
        "rapidocr",
        "cv2",
    }
    control_plane_files = [p for p in sorted(GATEWAY_SRC_DIR.rglob("*.py")) if "workers" not in p.parts]
    assert len(control_plane_files) >= 6

    found_english_pdh = False
    for py_file in control_plane_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0].lower() not in forbidden_roots, f"{py_file}: {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0].lower() not in forbidden_roots, f"{py_file}: {node.module}"
            elif isinstance(node, ast.Attribute):
                assert node.attr != "PdhAddCounterW", f"Localized PdhAddCounterW forbidden in {py_file}"
                if node.attr == "PdhAddEnglishCounterW":
                    found_english_pdh = True
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr == "import_module" and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        assert arg0.value.split(".")[0].lower() not in forbidden_roots, f"{py_file}: {arg0.value}"

    assert found_english_pdh, "telemetry.py must use locale-independent PdhAddEnglishCounterW"
    for mod_name in ("PySide6", "torch", "onnxruntime", "sherpa_onnx", "ctranslate2"):
        assert mod_name not in sys.modules


# =============================================================================
# 2. Offline Privacy Lock (OfflineGuardedTransport + HTTP_PROXY 0-Byte Defense)
# =============================================================================


def test_privacy_lock_host_validation_anti_dns_rebinding_and_hosts_hijack() -> None:
    dns_called = False

    def _forbid_dns(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
        nonlocal dns_called
        dns_called = True
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    assert is_host_allowed_under_privacy_lock("127.0.0.1", resolver=_forbid_dns) is True
    assert is_host_allowed_under_privacy_lock("::1", resolver=_forbid_dns) is True
    assert is_host_allowed_under_privacy_lock("192.168.1.25", allowed_lan_ips=("192.168.1.25",)) is True
    assert is_host_allowed_under_privacy_lock("api.openai.com", resolver=_forbid_dns) is False
    assert dns_called is False, "External domain must be blocked without triggering DNS lookup"

    # Hijacked localhost pointing to a public IP must be blocked.
    assert is_host_allowed_under_privacy_lock("localhost", resolver=_forbid_dns) is False
    assert dns_called is True

    # Legitimate loopback localhost is permitted.
    def _loopback_dns(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
        del host, port
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    assert is_host_allowed_under_privacy_lock("localhost", resolver=_loopback_dns) is True


async def test_offline_guarded_transport_zero_bytes_to_http_proxy_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy_bytes_received = 0
    proxy_ready = threading.Event()
    proxy_stop = threading.Event()
    proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_sock.bind(("127.0.0.1", 0))
    proxy_port = int(proxy_sock.getsockname()[1])
    proxy_sock.listen(4)
    proxy_sock.settimeout(0.05)

    def _run_proxy_stub() -> None:
        nonlocal proxy_bytes_received
        proxy_ready.set()
        while not proxy_stop.is_set():
            try:
                conn, _ = proxy_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.2)
                try:
                    data = conn.recv(4096)
                    proxy_bytes_received += len(data)
                except OSError:
                    pass

    proxy_thread = threading.Thread(target=_run_proxy_stub, daemon=True)
    proxy_thread.start()
    proxy_ready.wait(timeout=2.0)

    class _OkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    local_server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    local_port = int(local_server.server_address[1])
    local_thread = threading.Thread(target=local_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    local_thread.start()

    try:
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv("HTTPS_PROXY", proxy_url)
        monkeypatch.setenv("ALL_PROXY", proxy_url)

        async with create_guarded_async_client(privacy_lock_getter=lambda: True) as client:
            with pytest.raises(OfflinePrivacyBlockedError) as exc_info:
                await client.get("http://example.invalid/v1/models")
            assert exc_info.value.code == OFFLINE_PRIVACY_ERROR_CODE

            # Loopback succeeds directly with trust_env=False and sends 0 bytes to proxy.
            ok_resp = await client.get(f"http://127.0.0.1:{local_port}/ping")
            assert ok_resp.status_code == 200
            assert ok_resp.json() == {"ok": True}

        assert proxy_bytes_received == 0
    finally:
        proxy_stop.set()
        proxy_sock.close()
        proxy_thread.join(timeout=2.0)
        local_server.shutdown()
        local_server.server_close()
        local_thread.join(timeout=2.0)


def test_atomic_gateway_discovery_write_and_remove(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    path = write_gateway_discovery(
        run_dir,
        host="127.0.0.1",
        port=11480,
        instance_id="inst-abc",
        channel="wield-dev-test",
        launched_by="standalone",
    )
    assert path.is_file()
    dto = GatewayDiscovery.from_dict(json.loads(path.read_text(encoding="utf-8")))
    assert dto.port == 11480
    assert dto.instance_id == "inst-abc"
    assert dto.launched_by == "standalone"
    assert remove_gateway_discovery(run_dir, instance_id="different-id") is False
    assert path.is_file()
    assert remove_gateway_discovery(run_dir, instance_id="inst-abc") is True
    assert not path.exists()


# =============================================================================
# 3. Telemetry & VRAM Arbitrator + Real Per-Slot Job Object Teardown
# =============================================================================


def test_telemetry_pdh_parsing_wddm_margin_overflow_and_degraded_fallback() -> None:
    assert build_pdh_gpu_counter_path(PDH_METRIC_DEDICATED) == r"\GPU Process Memory(*)\Dedicated Usage"
    assert build_pdh_gpu_counter_path(PDH_METRIC_SHARED) == r"\GPU Process Memory(*)\Shared Usage"

    parsed = parse_pdh_gpu_instance_name("pid_1234_luid_0x00000000_0x0000D2C8_phys_0#1")
    assert parsed is not None
    assert parsed.pid == 1234
    assert parsed.suffix == 1
    assert parse_pdh_gpu_instance_name("_Total") is None

    mib = 1024 * 1024
    by_pid = aggregate_pdh_gpu_memory_by_pid(
        {"pid_1234_luid_0x00000000_0x0000D2C8_phys_0": 600 * mib},
        {"pid_1234_luid_0x00000000_0x0000D2C8_phys_0": 640 * mib},
    )
    alerts = detect_sysmem_overflow(by_pid, managed_pids=[1234])
    assert len(alerts) == 1
    assert alerts[0].severity == "warning"
    assert compute_wddm_safety_margin_mib(8192.0) == 1024.0
    assert compute_wddm_safety_margin_mib(12282.0) == 1228.2

    # Combined NVML + degraded PDH fallback with lodctr /R hint.
    nvml_reading = GlobalVramReading(total_mib=12282.0, used_mib=3000.0, free_mib=9282.0, gpu_name="RTX 4070")
    fallback = build_pdh_fallback_estimate(nvml_reading, managed_ledger_mib=512.0)
    assert fallback.degraded is True
    assert "lodctr /R" in fallback.remediation_hint

    provider_degraded = HardwareTelemetryProvider(
        global_reader=_StubGlobalReader(nvml_reading),
        pdh_reader=_StubPdhReader(fail=True),
    )
    snap = provider_degraded.sample(managed_pids=[1234], managed_ledger_mib=512.0)
    assert snap.available is True
    assert snap.backend == "nvml-only"
    assert snap.degraded_pdh is True
    assert "lodctr /R" in snap.remediation_hint

    # CPU-only fallback when native probes are disabled.
    provider_cpu = HardwareTelemetryProvider(enable_native_probes=False)
    cpu_snap = provider_cpu.sample()
    assert cpu_snap.available is False
    assert cpu_snap.backend == "cpu-only"
    assert cpu_snap.dedicated_total_mb == 0


def test_vram_arbitrator_eviction_order_reuse_and_panic_free() -> None:
    now = [100.0]
    used_vram = [1000.0]  # 1000 MiB external apps on a 12000 MiB card (1200 MiB WDDM margin -> 9800 net)
    backend = _FakeJobBackend(used_vram)
    telemetry = _FakeTelemetryBackend(12000.0, used_vram)
    arb = VramArbitrator(backend, telemetry, clock=lambda: now[0])

    s_pinned = arb.acquire_slot("ocr-v5", 1000.0, residency=SlotResidency.PINNED, priority=SlotPriority.P0_INTERACTIVE)
    arb.release_slot(s_pinned.slot.slot_id)
    now[0] += 10.0

    s_manual = arb.acquire_slot(
        "llm-manual", 3000.0, residency=SlotResidency.MANUAL, priority=SlotPriority.P1_EXTERNAL_API
    )
    arb.release_slot(s_manual.slot.slot_id)
    now[0] += 10.0

    s_jit_bg = arb.acquire_slot(
        "embed-bg", 3000.0, residency=SlotResidency.JIT_TTL, priority=SlotPriority.P3_BACKGROUND
    )
    arb.release_slot(s_jit_bg.slot.slot_id)
    now[0] += 10.0

    s_jit_hi = arb.acquire_slot("asr-hi", 2500.0, residency=SlotResidency.JIT_TTL, priority=SlotPriority.P0_INTERACTIVE)
    # Reuse active slot without reloading.
    reused = arb.acquire_slot("asr-hi", 2500.0, residency=SlotResidency.JIT_TTL, priority=SlotPriority.P0_INTERACTIVE)
    assert reused.reused is True
    assert reused.slot.active_leases == 2
    arb.release_slot(s_jit_hi.slot.slot_id)
    arb.release_slot(s_jit_hi.slot.slot_id)

    # Request 5000 MiB -> must evict JIT_TTL P3 first, then JIT_TTL P0 (leaving MANUAL & PINNED intact).
    acquired = arb.acquire_slot(
        "whisper-turbo", 5000.0, residency=SlotResidency.JIT_TTL, priority=SlotPriority.P2_BATCH_MEDIA
    )
    assert acquired.evicted_slot_ids == (s_jit_bg.slot.slot_id, s_jit_hi.slot.slot_id)

    # Requesting impossible size must raise InsufficientVramError without killing ACTIVE or PINNED.
    with pytest.raises(InsufficientVramError):
        arb.acquire_slot("huge-model", 10500.0, residency=SlotResidency.JIT_TTL)

    # Panic Free VRAM terminates ALL remaining live slots (including ACTIVE and PINNED).
    panic = arb.panic_free_vram()
    assert s_pinned.slot.slot_id in panic.evicted_slot_ids
    assert acquired.slot.slot_id in panic.evicted_slot_ids
    assert panic.orphans_remaining == 0


def test_real_per_slot_job_object_panic_free_leaves_zero_orphans() -> None:
    job_mgr = PerSlotJobManager()
    telemetry = HardwareTelemetryProvider(enable_native_probes=False)
    arb = VramArbitrator(job_backend=job_mgr, telemetry=telemetry)

    sleeper_code = "import sys, time; print('ready', flush=True); time.sleep(60)"
    argv = [sys.executable, "-I", "-X", "utf8", "-c", sleeper_code]

    def _spawn(slot_id: str) -> int:
        proc = job_mgr.spawn_process_in_slot(slot_id, argv)
        line = proc.read_stdout_line(timeout_sec=5.0)
        assert line == "ready"
        return proc.pid

    res = arb.acquire_slot("sleeper-test", 0.0, residency=SlotResidency.PINNED, spawn_fn=_spawn)
    child_pid = res.slot.pid
    assert child_pid > 0
    assert psutil.pid_exists(child_pid)

    t0 = time.perf_counter()
    panic = arb.panic_free_vram()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert res.slot.slot_id in panic.evicted_slot_ids
    assert elapsed_ms < 1500.0
    assert panic.orphans_remaining == 0
    assert not psutil.pid_exists(child_pid)


# =============================================================================
# 4. Isolated Component Venv Manager (`pyvenv.cfg` Self-Heal & `-I -X utf8`)
# =============================================================================


def test_pyvenv_cfg_atomic_self_heal_and_isolated_worker_command(tmp_path: Path) -> None:
    old_runtime = tmp_path / "old-runtime" / "python"
    new_runtime = tmp_path / "moved-dir" / "中文路径 [v1]" / "runtime" / "python"
    new_runtime.mkdir(parents=True)
    envs_dir = tmp_path / "envs"
    asr_env = envs_dir / "asr-cpu"
    py_exe = asr_env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("", encoding="utf-8")

    cfg_path = asr_env / "pyvenv.cfg"
    cfg_path.write_text(
        (
            "# Wield portable venv\n"
            f"home = {old_runtime}\n"
            f"base-prefix = {old_runtime}\n"
            "include-system-site-packages = false\n"
            "version = 3.12.16\n"
        ),
        encoding="utf-8",
        newline="\n",
    )

    healed = heal_pyvenv_cfg(cfg_path, new_runtime)
    assert healed.changed is True
    assert healed.old_home == str(old_runtime)
    assert healed.new_home == str(new_runtime)
    parsed = parse_pyvenv_cfg(cfg_path.read_text(encoding="utf-8"))
    assert parsed["home"] == str(new_runtime)
    assert parsed["base-prefix"] == str(new_runtime)
    assert parsed["include-system-site-packages"] == "false"

    # Second heal is byte-idempotent (changed=False).
    healed_again = heal_pyvenv_cfg(cfg_path, new_runtime)
    assert healed_again.changed is False

    # ComponentEnvManager builds `-I -X utf8` command, strips PYTHONPATH, and sets UTF-8 flags.
    manager = ComponentEnvManager(envs_dir=envs_dir, runtime_python_dir=new_runtime)
    worker_path = tmp_path / "asr_worker.py"
    argv, env = manager.build_worker_command("asr-cpu", worker_path, ["--engine", "sensevoice"])
    assert argv[:4] == [str(py_exe), "-I", "-X", "utf8"]
    assert argv[4:] == [str(worker_path), "--engine", "sensevoice"]
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"
    assert "PYTHONPATH" not in env


def test_env_manager_blocks_forbidden_packages_and_enforces_privacy_lock(tmp_path: Path) -> None:
    for bad in ("av>=12", "faster-whisper", "PyQt6", "PySide6-Fluent-Widgets"):
        with pytest.raises(ValueError, match="Forbidden package"):
            validate_env_packages([bad])

    with pytest.raises(ValueError, match="Conflicting onnxruntime"):
        validate_env_packages(["onnxruntime", "onnxruntime-gpu"])

    assert validate_env_packages(["sherpa-onnx>=2.0.3", "numpy>=2.0"]) == ("sherpa-onnx>=2.0.3", "numpy>=2.0")

    invoked_cmds: list[list[str]] = []

    def _fake_uv(cmd: list[str], cwd: Path | None, env: dict[str, str]) -> CommandOutput:
        del cwd, env
        invoked_cmds.append(cmd)
        if len(cmd) >= 3 and cmd[1] == "venv":
            env_root = Path(cmd[2])
            (env_root / "pyvenv.cfg").parent.mkdir(parents=True, exist_ok=True)
            (env_root / "pyvenv.cfg").write_text("home = placeholder\n", encoding="utf-8")
            exe = env_root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("", encoding="utf-8")
        return CommandOutput(0, "ok", "")

    manager = ComponentEnvManager(
        envs_dir=tmp_path / "envs",
        uv_executable="uv",
        command_runner=_fake_uv,
    )
    with pytest.raises(OfflinePrivacyBlockedError):
        manager.ensure_env("asr-cpu", privacy_lock=True)
    assert invoked_cmds == []

    py_path = manager.ensure_env("asr-cpu", privacy_lock=False)
    assert py_path.is_file()
    assert len(invoked_cmds) == 2
    assert invoked_cmds[0][:2] == ["uv", "venv"]
    assert invoked_cmds[1][:3] == ["uv", "pip", "install"]
    assert "sherpa-onnx>=2.0.3" in invoked_cmds[1]
    assert "--index-url" not in invoked_cmds[1]


# =============================================================================
# 5. Mandarin ASR Worker Timeline Mapping, Streaming Pipeline & Engine Dispatch
# =============================================================================


def test_asr_worker_ffmpeg_command_f32le_decode_and_timeline_mapping() -> None:
    cmd = asr_worker.build_ffmpeg_pcm_command("ffmpeg", "recording.ts")
    assert cmd[-8:] == ["-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"]

    raw_pcm = struct.pack("<4f", 0.0, 0.25, -0.5, 0.75)
    decoded = asr_worker.decode_f32le_bytes(raw_pcm, use_numpy=False)
    assert decoded == (0.0, 0.25, -0.5, 0.75)

    # Verify exact timeline mapping formula: abs_ms = round((seg.start / 16000 + tok_ts) * 1000)
    # Segment starts at 3.25s (52000 samples) and lasts 2.0s (32000 samples).
    rec = asr_worker.AsrRecognitionResult(
        text="<|zh|><|NEUTRAL|><|Speech|><|withitn|>今天是2026年12月6日。",
        tokens=("今", "天", "是", "2026"),
        timestamps=(0.12, 0.35, 0.50, 0.80),
        durations=(0.20, 0.15, 0.20, 0.40),
    )
    mapped = asr_worker.map_segment_to_timeline(
        segment_index=3,
        seg_start_sample=52000,
        seg_num_samples=32000,
        result=rec,
    )
    assert mapped is not None
    assert mapped["index"] == 3
    assert mapped["text"] == "今天是2026年12月6日。"
    assert mapped["start_ms"] == 3370  # round((3.25 + 0.12) * 1000)
    assert mapped["end_ms"] == 5250  # round((3.25 + 2.0) * 1000)
    tokens = mapped["tokens"]
    assert isinstance(tokens, list) and len(tokens) == 4
    assert tokens[0] == {"text": "今", "start_ms": 3370, "end_ms": 3570}
    assert tokens[3] == {"text": "2026", "start_ms": 4050, "end_ms": 4450}

    # Empty / tag-only silence returns None (anti-hallucination).
    blank = asr_worker.AsrRecognitionResult(text="<|zh|><|nospeech|>   ")
    assert (
        asr_worker.map_segment_to_timeline(segment_index=0, seg_start_sample=0, seg_num_samples=8000, result=blank)
        is None
    )


def test_asr_worker_streaming_vad_pipeline_and_sensevoice_use_itn_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Stream VAD -> ASR -> NDJSON emit loop.
    class _FakeVad:
        def __init__(self) -> None:
            self._seen = 0
            self._ready: list[asr_worker.VadSpeechSegment] = []

        def accept_waveform(self, samples: object) -> None:
            assert isinstance(samples, tuple)
            self._seen += len(samples)
            if self._seen == 16000:
                self._ready.append(asr_worker.VadSpeechSegment(start_sample=8000, samples=(0.1,) * 8000))

        def flush(self) -> None:
            self._ready.append(asr_worker.VadSpeechSegment(start_sample=24000, samples=(0.1,) * 16000))

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._ready)
            self._ready.clear()
            return out

    class _FakeEngine:
        def __init__(self) -> None:
            self._calls = 0

        def recognize(self, samples: object, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del samples, sample_rate
            self._calls += 1
            if self._calls == 1:
                return asr_worker.AsrRecognitionResult(text="第一段字幕。", tokens=("第一段",), timestamps=(0.05,))
            return asr_worker.AsrRecognitionResult(text="第二段字幕。", tokens=("第二段",), timestamps=(0.10,))

    emitted: list[dict[str, object]] = []
    chunks = [(0.0,) * 8000 for _ in range(5)]  # 2.5s total
    count, dur = asr_worker.stream_vad_and_asr(
        pcm_chunks=chunks,
        vad_driver=_FakeVad(),
        engine=_FakeEngine(),
        emit=emitted.append,
        total_ms=2500,
        progress_step_ms=0,
    )
    assert count == 2
    assert dur == 2500
    assert [e["type"] for e in emitted] == ["segment", "segment", "done"]
    seg0 = emitted[0]["segment"]
    seg1 = emitted[1]["segment"]
    assert isinstance(seg0, dict) and seg0["start_ms"] == 550 and seg0["text"] == "第一段字幕。"
    assert isinstance(seg1, dict) and seg1["start_ms"] == 1600 and seg1["text"] == "第二段字幕。"

    # 2. Verify create_asr_engine calls OfflineRecognizer.from_sense_voice(..., language="zh", use_itn=True).
    model_dir = tmp_path / "sensevoice-small-int8"
    model_dir.mkdir()
    (model_dir / "model.int8.onnx").write_bytes(b"stub")
    (model_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    captured_kwargs: dict[str, object] = {}

    class _StubOfflineRecognizer:
        @staticmethod
        def from_sense_voice(**kwargs: object) -> object:
            captured_kwargs.update(kwargs)
            return SimpleNamespace()

        @staticmethod
        def from_paraformer(**kwargs: object) -> object:
            captured_kwargs.update(kwargs)
            return SimpleNamespace()

    stub_sherpa = SimpleNamespace(OfflineRecognizer=_StubOfflineRecognizer)
    orig_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name == "sherpa_onnx":
            return stub_sherpa
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)
    asr_worker.create_asr_engine("sensevoice", model_dir=model_dir, language="zh", num_threads=4)
    assert captured_kwargs["use_itn"] is True
    assert captured_kwargs["language"] == "zh"
    assert captured_kwargs["num_threads"] == 4
    assert str(captured_kwargs["model"]).endswith("model.int8.onnx")

    captured_kwargs.clear()
    asr_worker.create_asr_engine("paraformer", model_dir=model_dir, num_threads=2)
    assert str(captured_kwargs["paraformer"]).endswith("model.int8.onnx")


# =============================================================================
# 6. FastAPI Endpoints, Live SSE Streaming, Cancellation & Subprocess NDJSON
# =============================================================================


async def test_gateway_asr_sse_streaming_privacy_lock_and_vram_endpoints() -> None:
    runner = _DeterministicMandarinRunner(step_delay_sec=0.01)
    cfg = GatewayConfig(channel="wield-dev-test", instance_id="asr-sse-test-1")
    app = create_gateway_app(cfg, asr_worker_runner=runner)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        trust_env=False,
    ) as client:
        # 1. Healthz still adheres to exact GatewayHealth contract.
        health = await client.get(GATEWAY_HEALTH_PATH)
        assert health.status_code == 200
        assert health.json()["version"] == GATEWAY_VERSION
        assert health.json()["privacy_lock"] is False

        # 2. Submit ASR job and consume SSE events (started -> 3x segment -> completed).
        create_resp = await client.post(
            GATEWAY_ASR_JOBS_PATH,
            json={
                "job_id": "job-zh-001",
                "media_path": "recordings/live_01.ts",
                "language": "zh",
                "engine": "sensevoice",
                "media_key": "media-key-01",
            },
        )
        assert create_resp.status_code == 202
        initial = AsrJobProgress.from_dict(create_resp.json())
        assert initial.job_id == "job-zh-001"
        assert initial.status == TranscriptStatus.QUEUED

        # Stream 5 events starting from sequence 0 via Last-Event-ID replay + live delivery.
        sse_chunks: list[str] = []
        async with client.stream(
            "GET",
            GATEWAY_EVENTS_PATH,
            headers={"Last-Event-ID": "0"},
            params={"max_events": 5},
        ) as stream_resp:
            assert stream_resp.status_code == 200
            assert stream_resp.headers["content-type"].startswith("text/event-stream")
            async for chunk in stream_resp.aiter_text():
                sse_chunks.append(chunk)

        events = _parse_sse_frames("".join(sse_chunks))
        assert [ev.event_type for ev in events] == [
            GatewayEventKind.ASR_JOB_STARTED,
            GatewayEventKind.ASR_SEGMENT_READY,
            GatewayEventKind.ASR_SEGMENT_READY,
            GatewayEventKind.ASR_SEGMENT_READY,
            GatewayEventKind.ASR_JOB_COMPLETED,
        ]
        assert isinstance(events[0].payload, AsrJobStartedEvent)
        assert events[0].payload.engine == AsrEngineKind.SENSEVOICE
        assert isinstance(events[1].payload, AsrSegmentReadyEvent)
        assert events[1].payload.segment.text == "大家好。"
        assert isinstance(events[4].payload, AsrJobCompletedEvent)
        assert events[4].payload.segment_count == 3
        assert events[4].payload.media_key == "media-key-01"

        # Query completed job status & segments.
        status_resp = await client.get(f"{GATEWAY_ASR_JOBS_PATH}/job-zh-001")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["status"] == TranscriptStatus.COMPLETED.value
        assert len(status_body["segments"]) == 3

        # 3. Toggle privacy lock -> updates /healthz and broadcasts privacy.lock_changed over SSE.
        seq_before = events[-1].sequence
        lock_resp = await client.post(
            GATEWAY_PRIVACY_LOCK_PATH,
            json={"enabled": True, "reason": "user_status_bar_toggle"},
        )
        assert lock_resp.status_code == 200
        assert lock_resp.json()["enabled"] is True

        lock_get = await client.get(GATEWAY_PRIVACY_LOCK_PATH)
        assert lock_get.status_code == 200
        assert lock_get.json()["enabled"] is True

        health_after = await client.get(GATEWAY_HEALTH_PATH)
        assert health_after.json()["privacy_lock"] is True

        lock_sse: list[str] = []
        async with client.stream(
            "GET",
            GATEWAY_EVENTS_PATH,
            headers={"Last-Event-ID": str(seq_before)},
            params={"max_events": 1},
        ) as stream_resp:
            async for chunk in stream_resp.aiter_text():
                lock_sse.append(chunk)
        lock_events = _parse_sse_frames("".join(lock_sse))
        assert len(lock_events) == 1
        assert isinstance(lock_events[0].payload, PrivacyLockChangedEvent)
        assert lock_events[0].payload.enabled is True

        # 4. VRAM status & panic-free endpoints.
        vram_resp = await client.get(GATEWAY_VRAM_STATUS_PATH)
        assert vram_resp.status_code == 200
        assert "telemetry" in vram_resp.json()

        panic_resp = await client.post(GATEWAY_VRAM_PANIC_FREE_PATH)
        assert panic_resp.status_code == 200
        assert panic_resp.json()["orphans_remaining"] == 0

    await app.state.asr_service.shutdown()


async def test_gateway_asr_job_cancellation_and_privacy_403_handler() -> None:
    runner = _DeterministicMandarinRunner(hold_until_cancel=True)
    app = create_gateway_app(GatewayConfig(privacy_lock=True), asr_worker_runner=runner)

    # Register a test-only route that triggers OfflinePrivacyBlockedError to verify HTTP 403 handler.
    @app.get("/internal/_test_outbound")
    async def _test_outbound() -> dict[str, object]:
        await app.state.guarded_client.get("http://example.invalid/blocked")
        return {"ok": True}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            trust_env=False,
        ) as client:
            blocked = await client.get("/internal/_test_outbound")
            assert blocked.status_code == 403
            assert blocked.json()["error"] == OFFLINE_PRIVACY_ERROR_CODE

            # Submit two jobs to serial queue: first runs & holds, second stays queued.
            r1 = await client.post(GATEWAY_ASR_JOBS_PATH, json={"job_id": "cancel-run", "media_path": "a.mp4"})
            r2 = await client.post(GATEWAY_ASR_JOBS_PATH, json={"job_id": "cancel-queue", "media_path": "b.mp4"})
            assert r1.status_code == 202 and r2.status_code == 202

            await asyncio.wait_for(runner.started_event.wait(), timeout=2.0)

            # Cancel queued job first, then running job.
            del_q = await client.delete(f"{GATEWAY_ASR_JOBS_PATH}/cancel-queue")
            assert del_q.status_code == 200
            assert del_q.json()["status"] == TranscriptStatus.CANCELLED.value

            del_r = await client.delete(f"{GATEWAY_ASR_JOBS_PATH}/cancel-run")
            assert del_r.status_code == 200
            assert del_r.json()["status"] == TranscriptStatus.CANCELLED.value

            # Verify SSE emitted started, progress (500/10000ms), and asr.job.failed with cancelled=True for both.
            sse_text: list[str] = []
            async with client.stream(
                "GET",
                GATEWAY_EVENTS_PATH,
                headers={"Last-Event-ID": "0"},
                params={"max_events": 4},
            ) as resp:
                async for chunk in resp.aiter_text():
                    sse_text.append(chunk)
            evs = _parse_sse_frames("".join(sse_text))
            progress_evs = [ev.payload for ev in evs if isinstance(ev.payload, AsrJobProgressEvent)]
            assert len(progress_evs) == 1
            assert progress_evs[0].processed_ms == 500
            assert progress_evs[0].total_ms == 10000
            failed = [ev.payload for ev in evs if isinstance(ev.payload, AsrJobFailedEvent)]
            assert len(failed) == 2
            assert all(item.cancelled is True for item in failed)
            assert {item.job_id for item in failed} == {"cancel-queue", "cancel-run"}
    finally:
        await app.state.asr_service.shutdown()


async def test_subprocess_asr_worker_runner_real_ndjson_over_per_slot_job(tmp_path: Path) -> None:
    fake_worker = tmp_path / "fake_ndjson_worker.py"
    fake_worker.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\\n')",
                "    sys.stdout.flush()",
                "emit({'type': 'ready', 'pid': os.getpid(), 'total_ms': 4000})",
                (
                    "emit({'type': 'segment', 'segment': {'index': 0, 'start_ms': 500, 'end_ms': 2000, "
                    "'text': '子进程流式字幕测试。', 'tokens': []}, "
                    "'processed_ms': 2000, 'total_ms': 4000, 'progress_ratio': 0.5})"
                ),
                "emit({'type': 'done', 'segment_count': 1, 'duration_ms': 4000})",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_text("", encoding="utf-8")
    fake_vad = tmp_path / "silero_vad_v5.onnx"
    fake_vad.write_bytes(b"vad")
    fake_model_dir = tmp_path / "model"
    fake_model_dir.mkdir()

    cfg = GatewayConfig(data_dir=tmp_path)
    bus = GatewayEventBus(channel="wield-dev-test")
    job_mgr = PerSlotJobManager()
    arb = VramArbitrator(job_backend=job_mgr, telemetry=HardwareTelemetryProvider(enable_native_probes=False))
    env_mgr = ComponentEnvManager(envs_dir=tmp_path / "envs")

    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=fake_worker,
        python_override=Path(sys.executable),
        ffmpeg_override=fake_ffmpeg,
        vad_model_override=fake_vad,
        model_dir_override=fake_model_dir,
    )
    app = create_gateway_app(
        cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        asr_worker_runner=runner,
        event_bus=bus,
    )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            trust_env=False,
        ) as client:
            resp = await client.post(
                GATEWAY_ASR_JOBS_PATH,
                json={"job_id": "subproc-01", "media_path": "demo.flv"},
            )
            assert resp.status_code == 202

            sse_parts: list[str] = []
            async with client.stream(
                "GET",
                GATEWAY_EVENTS_PATH,
                headers={"Last-Event-ID": "0"},
                params={"max_events": 3},
            ) as stream_resp:
                async for chunk in stream_resp.aiter_text():
                    sse_parts.append(chunk)

            events = _parse_sse_frames("".join(sse_parts))
            assert [ev.event_type for ev in events] == [
                GatewayEventKind.ASR_JOB_STARTED,
                GatewayEventKind.ASR_SEGMENT_READY,
                GatewayEventKind.ASR_JOB_COMPLETED,
            ]
            assert isinstance(events[1].payload, AsrSegmentReadyEvent)
            assert events[1].payload.segment.text == "子进程流式字幕测试。"

            final_state = (await client.get(f"{GATEWAY_ASR_JOBS_PATH}/subproc-01")).json()
            assert final_state["status"] == TranscriptStatus.COMPLETED.value
            assert len(final_state["segments"]) == 1
            assert final_state["segments"][0]["text"] == "子进程流式字幕测试。"
            assert arb.status_snapshot().active_slot_ids == ()
    finally:
        await app.state.asr_service.shutdown()


def test_per_slot_job_process_drains_large_stderr_without_deadlock(tmp_path: Path) -> None:
    """Regression test: child emitting >70 KiB stderr + NDJSON stdout never deadlocks 4 KiB Win32 pipe."""
    noisy_worker = tmp_path / "noisy_stderr_worker.py"
    noisy_worker.write_text(
        "\n".join(
            [
                "import json, sys",
                "# Exceed Windows 4 KiB pipe buffer AND 64 KiB cap before/between stdout NDJSON writes.",
                "sys.stderr.write(('W' * 1023 + '\\n') * 40)",
                "sys.stderr.flush()",
                (
                    "sys.stdout.write(json.dumps({'type': 'segment', 'index': 0, 'text': '首段无死锁。'}, "
                    "ensure_ascii=False) + '\\n')"
                ),
                "sys.stdout.flush()",
                "sys.stderr.write(('E' * 1023 + '\\n') * 32 + 'STDERR_TAIL_MARKER\\n')",
                "sys.stderr.flush()",
                "sys.stdout.write(json.dumps({'type': 'done', 'segment_count': 1}) + '\\n')",
                "sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    job_mgr = PerSlotJobManager()
    proc = job_mgr.spawn_process_in_slot(
        "slot-noisy",
        [sys.executable, "-I", "-X", "utf8", str(noisy_worker)],
    )
    try:
        lines: list[dict[str, object]] = []
        while True:
            line = proc.read_stdout_line(timeout_sec=5.0)
            if line is None:
                break
            lines.append(json.loads(line))
        assert proc.wait(timeout_sec=5.0) == 0
        assert len(lines) == 2
        assert lines[0]["text"] == "首段无死锁。"
        assert lines[1]["type"] == "done"

        stderr_tail = proc.drain_stderr()
        assert "STDERR_TAIL_MARKER" in stderr_tail
        assert len(stderr_tail.encode("utf-8")) <= 64 * 1024
    finally:
        job_mgr.terminate_slot("slot-noisy")


def test_iter_ffmpeg_f32le_chunks_drains_large_stderr_without_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test: ffmpeg emitting >32 KiB stderr alongside f32le PCM never deadlocks."""
    fake_ffmpeg = tmp_path / "fake_ffmpeg_noisy.py"
    fake_ffmpeg.write_text(
        "\n".join(
            [
                "import struct, sys",
                "mode = sys.argv[1]",
                "sys.stderr.write(('corrupt ts packet warning ' * 40 + '\\n') * 24)",
                "sys.stderr.flush()",
                "pcm = struct.pack('<1024f', *([0.25] * 1024))",
                "sys.stdout.buffer.write(pcm)",
                "sys.stdout.buffer.flush()",
                "sys.stderr.write(('more decode warning ' * 40 + '\\n') * 20 + 'FFMPEG_TAIL_MARKER\\n')",
                "sys.stderr.flush()",
                "raise SystemExit(0 if mode == 'ok' else 1)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    monkeypatch.setattr(
        asr_worker,
        "build_ffmpeg_pcm_command",
        lambda _ff, media: [sys.executable, "-I", "-X", "utf8", str(fake_ffmpeg), str(media)],
    )

    chunks = list(asr_worker.iter_ffmpeg_f32le_chunks("ffmpeg", "ok", chunk_samples=512))
    assert len(chunks) == 2
    assert sum(len(c) for c in chunks) == 1024

    with pytest.raises(RuntimeError, match="FFMPEG_TAIL_MARKER"):
        list(asr_worker.iter_ffmpeg_f32le_chunks("ffmpeg", "fail", chunk_samples=512))
