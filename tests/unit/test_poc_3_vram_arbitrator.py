"""Quiet, pure-Python unit tests for POC-3 PDH telemetry, WDDM budgets, and Per-Slot VRAM arbitration.

Runs completely offline with zero GPU, zero CUDA, zero popups, and full Linux/Windows CI compatibility.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Mapping
import importlib.util
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = REPO_ROOT / "probes" / "poc_3_zero_cuda_vram.py"
MIB = 1024 * 1024


def _load_probe_module() -> Any:
    module_name = "wield_poc_3_zero_cuda_vram"
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


poc3 = _load_probe_module()


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += delta
        return self.now


class _StubJobAndTelemetryBackend:
    """In-memory stub simulating Per-Slot Job Objects + NVML/PDH GPU telemetry with zero hardware."""

    def __init__(self, *, total_vram_mib: float, external_used_mib: float = 0.0) -> None:
        self.total_vram_mib = total_vram_mib
        self.external_used_mib = external_used_mib
        self.next_pid = 40000
        self.spawn_calls: list[tuple[str, str, float]] = []
        self.terminate_calls: list[str] = []
        self.fail_next_spawn = False
        self._slot_pids: dict[str, int] = {}
        self._pid_dedicated_mib: dict[int, float] = {}
        self._pid_shared_mib: dict[int, float] = {}

    def spawn_slot(self, slot_id: str, model_id: str, estimated_vram_mib: float) -> int:
        if self.fail_next_spawn:
            self.fail_next_spawn = False
            raise OSError("simulated worker startup failure")
        pid = self.next_pid
        self.next_pid += 1
        self._slot_pids[slot_id] = pid
        self._pid_dedicated_mib[pid] = estimated_vram_mib
        self._pid_shared_mib[pid] = 32.0
        self.spawn_calls.append((slot_id, model_id, estimated_vram_mib))
        return pid

    def terminate_slot(self, slot_id: str) -> None:
        self.terminate_calls.append(slot_id)
        pid = self._slot_pids.pop(slot_id, None)
        if pid is not None:
            self._pid_dedicated_mib.pop(pid, None)
            self._pid_shared_mib.pop(pid, None)

    def set_shared_mib(self, pid: int, shared_mib: float) -> None:
        self._pid_shared_mib[pid] = shared_mib

    def read_global_vram_mib(self) -> Any:
        managed = sum(self._pid_dedicated_mib.values())
        used = round(self.external_used_mib + managed, 2)
        free = max(0.0, round(self.total_vram_mib - used, 2))
        return poc3.GlobalVramReading(total_mib=self.total_vram_mib, used_mib=used, free_mib=free)

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, Any]:
        out: dict[int, Any] = {}
        for pid in pids:
            ded = int(self._pid_dedicated_mib.get(pid, 0.0) * MIB)
            shr = int(self._pid_shared_mib.get(pid, 0.0) * MIB)
            out[pid] = poc3.ProcessGpuMemory(
                pid=pid,
                dedicated_bytes=ded,
                shared_bytes=shr,
                instance_count=1 if (ded or shr) else 0,
            )
        return out


# =============================================================================
# 1. PDH English Counter Path Construction & Static Redline Audit
# =============================================================================


def test_build_pdh_gpu_counter_paths_and_validation() -> None:
    assert poc3.build_pdh_gpu_counter_path("Dedicated Usage") == r"\GPU Process Memory(*)\Dedicated Usage"
    assert poc3.build_pdh_gpu_counter_path("Shared Usage") == r"\GPU Process Memory(*)\Shared Usage"
    assert (
        poc3.build_pdh_gpu_counter_path(
            "Dedicated Usage",
            object_name="GPU Adapter Memory",
            instance="luid_0x00000000_0x0000D2C8_phys_0",
        )
        == r"\GPU Adapter Memory(luid_0x00000000_0x0000D2C8_phys_0)\Dedicated Usage"
    )

    with pytest.raises(ValueError, match="Unsupported PDH GPU object"):
        poc3.build_pdh_gpu_counter_path("Dedicated Usage", object_name="GPU 进程内存")
    with pytest.raises(ValueError, match="Unsupported PDH GPU metric"):
        poc3.build_pdh_gpu_counter_path("Local Usage")
    with pytest.raises(ValueError, match="Invalid PDH instance"):
        poc3.build_pdh_gpu_counter_path("Dedicated Usage", instance="")
    with pytest.raises(ValueError, match="Invalid PDH instance"):
        poc3.build_pdh_gpu_counter_path("Dedicated Usage", instance=r"bad\instance")


def test_probe_script_strictly_uses_pdh_english_counter_and_never_localized_counter() -> None:
    source = PROBE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(PROBE_PATH))

    called_attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            called_attrs.add(node.attr)

    assert "PdhAddEnglishCounterW" in called_attrs
    assert "PdhAddCounterW" not in called_attrs
    assert "PdhAddCounterA" not in called_attrs


# =============================================================================
# 2. PDH Instance PID Parsing & Aggregation
# =============================================================================


def test_parse_pdh_gpu_instance_name_valid_and_invalid() -> None:
    parsed = poc3.parse_pdh_gpu_instance_name("pid_35452_luid_0x00000000_0x0000D2C8_phys_0")
    assert parsed is not None
    assert parsed.pid == 35452
    assert parsed.luid == ("0x00000000", "0x0000d2c8")
    assert parsed.phys == 0
    assert parsed.suffix is None

    indexed = poc3.parse_pdh_gpu_instance_name("pid_4200_luid_0x00000000_0x0001ABCD_phys_1#2")
    assert indexed is not None
    assert indexed.pid == 4200
    assert indexed.luid == ("0x00000000", "0x0001abcd")
    assert indexed.phys == 1
    assert indexed.suffix == 2

    for bad in (
        "",
        "   ",
        "_Total",
        "luid_0x00000000_0x0000D2C8_phys_0",
        "pid_notanint_luid_0x00000000_0x0000D2C8_phys_0",
        "pid_100_invalid",
    ):
        assert poc3.parse_pdh_gpu_instance_name(bad) is None


def test_aggregate_pdh_gpu_memory_by_pid_sums_multi_instances_and_filters() -> None:
    dedicated = {
        "pid_1001_luid_0x00000000_0x0000D2C8_phys_0": 512 * MIB,
        "pid_1001_luid_0x00000000_0x0000D2C8_phys_0#1": 161 * MIB,
        "pid_1001_luid_0x00000000_0x0000AAAA_phys_1": 10 * MIB,
        "pid_2002_luid_0x00000000_0x0000D2C8_phys_0": -50,  # negative reading clamped to 0
        "_Total": 9999 * MIB,
    }
    shared = {
        "pid_1001_luid_0x00000000_0x0000D2C8_phys_0": 64 * MIB,
        "pid_1001_luid_0x00000000_0x0000D2C8_phys_0#1": 12 * MIB,
        "pid_2002_luid_0x00000000_0x0000D2C8_phys_0": 600 * MIB,
    }

    all_pids = poc3.aggregate_pdh_gpu_memory_by_pid(dedicated, shared)
    assert set(all_pids) == {1001, 2002}
    assert all_pids[1001].dedicated_mib == 683.0
    assert all_pids[1001].shared_mib == 76.0
    assert all_pids[1001].instance_count == 3
    assert all_pids[2002].dedicated_bytes == 0
    assert all_pids[2002].shared_mib == 600.0

    filtered = poc3.aggregate_pdh_gpu_memory_by_pid(
        dedicated,
        shared,
        target_pid=1001,
        luid_filter=("0x00000000", "0x0000d2c8"),
    )
    assert set(filtered) == {1001}
    assert filtered[1001].dedicated_mib == 673.0
    assert filtered[1001].shared_mib == 76.0
    assert filtered[1001].instance_count == 2


# =============================================================================
# 3. WDDM Safety Margin (>=1024 MiB), Shared Usage (>512 MiB), & PDH Fallback
# =============================================================================


def test_wddm_safety_margin_and_vram_budget_enforce_1024_mib_floor() -> None:
    # 8 GiB GPU -> 10% is 819.2 MiB, clamped up to >=1024 MiB WDDM floor.
    assert poc3.compute_wddm_safety_margin_mib(8192.0) == 1024.0
    # 12 GiB RTX 4070 SUPER -> 10% is 1228.2 MiB (>1024 MiB).
    assert poc3.compute_wddm_safety_margin_mib(12282.0) == 1228.2
    # 24 GiB GPU -> 10% is 2457.6 MiB.
    assert poc3.compute_wddm_safety_margin_mib(24576.0) == 2457.6

    budget = poc3.evaluate_vram_budget(total_vram_mib=12282.0, external_used_mib=2500.0, managed_used_mib=4000.0)
    assert budget.wddm_safety_margin_mib == 1228.2
    assert budget.net_available_mib == 4553.8

    oversubscribed = poc3.evaluate_vram_budget(total_vram_mib=8192.0, external_used_mib=7500.0, managed_used_mib=500.0)
    assert oversubscribed.net_available_mib == 0.0

    with pytest.raises(ValueError):
        poc3.compute_wddm_safety_margin_mib(-1.0)
    with pytest.raises(ValueError):
        poc3.evaluate_vram_budget(total_vram_mib=8192.0, external_used_mib=-10.0)


def test_detect_sysmem_overflow_threshold_512_mib_and_managed_filter() -> None:
    proc_map = {
        101: poc3.ProcessGpuMemory(pid=101, dedicated_bytes=512 * MIB, shared_bytes=512 * MIB),  # exact boundary -> ok
        102: poc3.ProcessGpuMemory(pid=102, dedicated_bytes=2048 * MIB, shared_bytes=513 * MIB),  # warning
        103: poc3.ProcessGpuMemory(pid=103, dedicated_bytes=4096 * MIB, shared_bytes=1200 * MIB),  # critical
        999: poc3.ProcessGpuMemory(pid=999, dedicated_bytes=1024 * MIB, shared_bytes=2048 * MIB),  # external process
    }

    managed_alerts = poc3.detect_sysmem_overflow(proc_map, managed_pids=(101, 102, 103))
    assert [a.pid for a in managed_alerts] == [102, 103]
    assert managed_alerts[0].severity == "warning"
    assert managed_alerts[0].shared_mib == 513.0
    assert managed_alerts[1].severity == "critical"
    assert managed_alerts[1].shared_mib == 1200.0

    all_alerts = poc3.detect_sysmem_overflow(proc_map)
    assert [a.pid for a in all_alerts] == [102, 103, 999]

    with pytest.raises(ValueError):
        poc3.detect_sysmem_overflow(proc_map, threshold_mib=0.0)


def test_pdh_fallback_estimate_includes_lodctr_guidance() -> None:
    nvml = poc3.GlobalVramReading(total_mib=8192.0, used_mib=3072.0, free_mib=5120.0)
    fallback = poc3.build_pdh_fallback_estimate(nvml, managed_ledger_mib=1536.0)
    assert fallback.degraded is True
    assert fallback.estimated_available_mib == 4096.0  # 5120 - 1024 WDDM margin
    assert fallback.managed_ledger_mib == 1536.0
    assert "lodctr /R" in fallback.remediation_hint


# =============================================================================
# 4. Per-Slot State Machine & Priority Eviction Logic (Injected Stubs)
# =============================================================================


def test_per_slot_state_machine_lifecycle_reuse_and_invalid_transitions() -> None:
    clock = _FakeClock(10.0)
    backend = _StubJobAndTelemetryBackend(total_vram_mib=12282.0, external_used_mib=2000.0)
    arb = poc3.VramArbitrator(backend, backend, clock=clock)

    # Acquire fresh slot: STARTING -> ACTIVE
    res1 = arb.acquire_slot(
        "whisper-large-v3",
        3000.0,
        priority=poc3.SlotPriority.P2_BATCH_MEDIA,
        residency=poc3.SlotResidency.JIT_TTL,
    )
    assert res1.reused is False
    assert res1.slot.state == poc3.SlotState.ACTIVE
    assert res1.slot.active_leases == 1
    assert res1.slot.history == [poc3.SlotState.STARTING, poc3.SlotState.ACTIVE]

    # Release last lease: ACTIVE -> IDLE
    clock.advance(5.0)
    released = arb.release_slot(res1.slot.slot_id)
    assert released.state == poc3.SlotState.IDLE
    assert released.active_leases == 0

    # Double release rejected
    with pytest.raises(poc3.SlotTransitionError):
        arb.release_slot(res1.slot.slot_id)
    with pytest.raises(KeyError):
        arb.release_slot("slot-unknown")

    # Zero-reload reuse of IDLE slot by higher-priority P0 caller: IDLE -> ACTIVE
    clock.advance(5.0)
    res2 = arb.acquire_slot(
        "whisper-large-v3",
        3000.0,
        priority=poc3.SlotPriority.P0_INTERACTIVE,
    )
    assert res2.reused is True
    assert res2.slot.slot_id == res1.slot.slot_id
    assert res2.slot.active_leases == 1
    assert res2.slot.priority == poc3.SlotPriority.P0_INTERACTIVE
    assert len(backend.spawn_calls) == 1

    # Concurrent second lease on same ACTIVE slot
    res3 = arb.acquire_slot("whisper-large-v3", 3000.0)
    assert res3.reused is True
    assert res3.slot.active_leases == 2
    arb.release_slot(res1.slot.slot_id)
    assert res1.slot.state == poc3.SlotState.ACTIVE
    arb.release_slot(res1.slot.slot_id)
    assert res1.slot.state == poc3.SlotState.IDLE

    # Spawn failure transitions STARTING -> TERMINATED cleanly
    backend.fail_next_spawn = True
    with pytest.raises(OSError, match="simulated worker startup failure"):
        arb.acquire_slot("broken-model", 1000.0)
    failed_slot = next(s for s in arb.slots.values() if s.model_id == "broken-model")
    assert failed_slot.state == poc3.SlotState.TERMINATED
    assert failed_slot.history == [poc3.SlotState.STARTING, poc3.SlotState.TERMINATED]
    with pytest.raises(poc3.SlotTransitionError):
        failed_slot.transition(poc3.SlotState.ACTIVE)


def test_priority_residency_lru_eviction_order_and_pinned_protection() -> None:
    clock = _FakeClock(100.0)
    # Total 12000 MiB, WDDM margin 1200 MiB, external 800 MiB -> 10000 MiB usable for managed slots.
    backend = _StubJobAndTelemetryBackend(total_vram_mib=12000.0, external_used_mib=800.0)
    arb = poc3.VramArbitrator(backend, backend, clock=clock)

    # Populate 6 IDLE slots totaling 9500 MiB across residencies, priorities, and LRU timestamps.
    s_pinned = arb.acquire_slot(
        "rapidocr-pinned",
        1000.0,
        priority=poc3.SlotPriority.P3_BACKGROUND,
        residency=poc3.SlotResidency.PINNED,
    ).slot
    clock.advance(1.0)
    arb.release_slot(s_pinned.slot_id)

    s_manual = arb.acquire_slot(
        "manual-keepalive",
        1500.0,
        priority=poc3.SlotPriority.P3_BACKGROUND,
        residency=poc3.SlotResidency.MANUAL,
    ).slot
    clock.advance(1.0)
    arb.release_slot(s_manual.slot_id)

    s_p0 = arb.acquire_slot(
        "jit-p0",
        1500.0,
        priority=poc3.SlotPriority.P0_INTERACTIVE,
        residency=poc3.SlotResidency.JIT_TTL,
    ).slot
    clock.advance(1.0)
    arb.release_slot(s_p0.slot_id)

    s_p2_old = arb.acquire_slot(
        "jit-p2-old",
        2000.0,
        priority=poc3.SlotPriority.P2_BATCH_MEDIA,
        residency=poc3.SlotResidency.JIT_TTL,
    ).slot
    clock.advance(1.0)
    arb.release_slot(s_p2_old.slot_id)

    s_p2_new = arb.acquire_slot(
        "jit-p2-new",
        2000.0,
        priority=poc3.SlotPriority.P2_BATCH_MEDIA,
        residency=poc3.SlotResidency.JIT_TTL,
    ).slot
    clock.advance(1.0)
    arb.release_slot(s_p2_new.slot_id)

    s_p3 = arb.acquire_slot(
        "jit-p3",
        1500.0,
        priority=poc3.SlotPriority.P3_BACKGROUND,
        residency=poc3.SlotResidency.JIT_TTL,
    ).slot
    clock.advance(1.0)
    arb.release_slot(s_p3.slot_id)

    # Remaining net available = 10000 - 9500 = 500 MiB.
    # Requesting a 7200 MiB model requires evicting >= 6700 MiB:
    # Expected strict order:
    #   1. jit-p3 (1500 -> avail 2000)
    #   2. jit-p2-old (2000 -> avail 4000)
    #   3. jit-p2-new (2000 -> avail 6000)
    #   4. jit-p0 (1500 -> avail 7500 >= 7200 -> STOP before touching MANUAL or PINNED!)
    big_res = arb.acquire_slot("qwen-14b-q4", 7200.0, priority=poc3.SlotPriority.P0_INTERACTIVE)
    assert big_res.evicted_slot_ids == (
        s_p3.slot_id,
        s_p2_old.slot_id,
        s_p2_new.slot_id,
        s_p0.slot_id,
    )
    assert backend.terminate_calls == list(big_res.evicted_slot_ids)
    assert s_manual.state == poc3.SlotState.IDLE
    assert s_pinned.state == poc3.SlotState.IDLE

    # Release big_res and request 8600 MiB -> now MANUAL must also be evicted, while PINNED remains protected!
    arb.release_slot(big_res.slot.slot_id)
    huge_res = arb.acquire_slot("qwen-32b-q4", 8600.0, priority=poc3.SlotPriority.P0_INTERACTIVE)
    assert huge_res.evicted_slot_ids == (big_res.slot.slot_id, s_manual.slot_id)
    assert s_manual.state == poc3.SlotState.TERMINATED
    assert s_pinned.state == poc3.SlotState.IDLE

    # Requesting 9500 MiB while huge_res (8600) is ACTIVE and s_pinned (1000) is PINNED must fail safely
    # rather than evicting ACTIVE/PINNED or overflowing into WDDM Sysmem.
    with pytest.raises(poc3.InsufficientVramError):
        arb.acquire_slot("too-large-model", 9500.0)
    assert s_pinned.state == poc3.SlotState.IDLE
    assert huge_res.slot.state == poc3.SlotState.ACTIVE


def test_panic_free_vram_terminates_active_and_pinned_and_surfaces_sysmem_alerts() -> None:
    clock = _FakeClock(50.0)
    backend = _StubJobAndTelemetryBackend(total_vram_mib=12282.0, external_used_mib=1000.0)
    arb = poc3.VramArbitrator(backend, backend, clock=clock)

    s_pinned = arb.acquire_slot(
        "rapidocr",
        400.0,
        priority=poc3.SlotPriority.P0_INTERACTIVE,
        residency=poc3.SlotResidency.PINNED,
    ).slot
    arb.release_slot(s_pinned.slot_id)

    s_active = arb.acquire_slot("whisper-turbo", 2200.0, priority=poc3.SlotPriority.P1_EXTERNAL_API).slot

    # Inject Sysmem overflow (>512 MiB Shared Usage) on s_active and verify alert propagation.
    backend.set_shared_mib(s_active.pid, 768.0)
    reuse_res = arb.acquire_slot("whisper-turbo", 2200.0)
    assert len(reuse_res.overflow_alerts) == 1
    assert reuse_res.overflow_alerts[0].pid == s_active.pid
    assert reuse_res.overflow_alerts[0].shared_mib == 768.0
    assert reuse_res.overflow_alerts[0].severity == "warning"

    # Panic Free VRAM deterministically terminates EVERY live slot including ACTIVE and PINNED.
    evicted = arb.panic_free_vram()
    assert set(evicted) == {s_pinned.slot_id, s_active.slot_id}
    assert s_pinned.state == poc3.SlotState.TERMINATED
    assert s_active.state == poc3.SlotState.TERMINATED
    assert s_active.active_leases == 0
    assert backend.read_global_vram_mib().used_mib == 1000.0
