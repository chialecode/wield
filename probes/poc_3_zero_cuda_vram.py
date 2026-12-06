# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "nvidia-ml-py>=12.560",
#     "psutil>=6.0",
#     "httpx>=0.28",
#     "fastapi>=0.115",
#     "uvicorn>=0.32",
# ]
# ///
"""POC-3 probe: Zero-CUDA L1 gateway, Per-Slot Windows Job Object, and NVML/PDH VRAM telemetry.

Reproducible verification probe for Wield Issue #6 (POC-3):
- Verification A: Headless L1 FastAPI/Uvicorn control plane idle RSS (<60 MiB) and 0 MiB VRAM.
- Verification B: Real RTX VRAM allocation (512 MiB via nvcuda.dll) inside a Per-Slot Windows
  Job Object (CREATE_SUSPENDED -> AssignProcessToJobObject(KILL_ON_JOB_CLOSE) -> ResumeThread),
  measured with nvidia-ml-py global telemetry and locale-independent ctypes PdhAddEnglishCounterW
  (\\GPU Process Memory(*)\\Dedicated Usage & Shared Usage) without administrator privileges.
- Verification C: Deterministic <1.5s VRAM zeroing and 0 orphan processes under both
  (1) normal slot eviction / Panic Free VRAM via TerminateJobObject and
  (2) simulated Task Manager hard-kill of the L1 parent process via TerminateProcess.

Pure-Python telemetry parsing, WDDM safety margin / Sysmem overflow detection, and Per-Slot
arbitrator state-machine helpers live at module scope using only the Python standard library so
offline unit tests can import and verify them on any OS (Windows or Linux CI) with zero GPU usage.

Usage:
    uv run --no-project probes/poc_3_zero_cuda_vram.py --json
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Mapping
import contextlib
import ctypes
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
import json
import locale
import os
import platform
import re
import socket
import subprocess
import sys
import time
from typing import Any, Literal, Protocol

# =============================================================================
# Constants & Pure-Python Domain Models (stdlib-only, OS-independent)
# =============================================================================

MIB = 1024 * 1024

L1_RSS_LIMIT_MIB = 60.0
VRAM_CLEANUP_LIMIT_MS = 1500.0
DEFAULT_ALLOC_MIB = 512
DEFAULT_WDDM_MIN_MARGIN_MIB = 1024.0
DEFAULT_WDDM_MARGIN_RATIO = 0.10
DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB = 512.0

PDH_GPU_PROCESS_OBJECT = "GPU Process Memory"
PDH_GPU_ADAPTER_OBJECT = "GPU Adapter Memory"
PDH_METRIC_DEDICATED = "Dedicated Usage"
PDH_METRIC_SHARED = "Shared Usage"

PDH_GPU_PROCESS_DEDICATED_PATH = r"\GPU Process Memory(*)\Dedicated Usage"
PDH_GPU_PROCESS_SHARED_PATH = r"\GPU Process Memory(*)\Shared Usage"

FORBIDDEN_L1_CONTROL_PLANE_MODULES: frozenset[str] = frozenset(
    {
        "torch",
        "torchaudio",
        "torchvision",
        "onnxruntime",
        "ctranslate2",
        "rapidocr",
        "sherpa_onnx",
        "llama_cpp",
        "PySide6",
        "shiboken6",
        "pynvml",
    }
)

_PDH_INSTANCE_RE = re.compile(
    r"^pid_(?P<pid>\d+)_luid_(?P<luid_high>0x[0-9a-fA-F]+)_(?P<luid_low>0x[0-9a-fA-F]+)_phys_(?P<phys>\d+)"
    r"(?:_[^\s#]+)?(?:#(?P<suffix>\d+))?$"
)


def bytes_to_mib(num_bytes: int | float) -> float:
    """Convert raw byte count to MiB rounded to 2 decimal places."""
    return round(float(num_bytes) / MIB, 2)


@dataclass(frozen=True, slots=True)
class PdhGpuInstance:
    """Parsed Windows WDDM PDH GPU Process Memory counter instance identifier."""

    pid: int
    luid_high: str
    luid_low: str
    phys: int
    raw_name: str
    suffix: int | None = None

    @property
    def luid(self) -> tuple[str, str]:
        return (self.luid_high, self.luid_low)


@dataclass(frozen=True, slots=True)
class ProcessGpuMemory:
    """Per-PID GPU memory usage aggregated across WDDM PDH instances."""

    pid: int
    dedicated_bytes: int = 0
    shared_bytes: int = 0
    instance_count: int = 0
    instance_names: tuple[str, ...] = ()

    @property
    def dedicated_mib(self) -> float:
        return bytes_to_mib(self.dedicated_bytes)

    @property
    def shared_mib(self) -> float:
        return bytes_to_mib(self.shared_bytes)


@dataclass(frozen=True, slots=True)
class GlobalVramReading:
    """Global GPU memory snapshot (NVML or injected stub)."""

    total_mib: float
    used_mib: float
    free_mib: float


@dataclass(frozen=True, slots=True)
class VramBudgetSnapshot:
    """WDDM-aware VRAM headroom budget snapshot."""

    total_vram_mib: float
    external_used_mib: float
    managed_used_mib: float
    wddm_safety_margin_mib: float
    net_available_mib: float


@dataclass(frozen=True, slots=True)
class SysmemOverflowAlert:
    """Alert raised when a process spills beyond the WDDM Shared Usage threshold."""

    pid: int
    dedicated_mib: float
    shared_mib: float
    threshold_mib: float
    severity: Literal["warning", "critical"]


@dataclass(frozen=True, slots=True)
class PdhFallbackEstimate:
    """Fallback telemetry estimate when PDH performance counters are unavailable."""

    degraded: bool
    nvml_free_mib: float
    managed_ledger_mib: float
    estimated_available_mib: float
    remediation_hint: str


def build_pdh_gpu_counter_path(
    metric: Literal["Dedicated Usage", "Shared Usage"],
    *,
    object_name: str = PDH_GPU_PROCESS_OBJECT,
    instance: str = "*",
) -> str:
    """Build a canonical English Windows PDH counter path for PdhAddEnglishCounterW.

    Always returns an ASCII English counter path intended strictly for `PdhAddEnglishCounterW`
    (never `PdhAddCounterW`, which fails on localized Windows such as zh-CN).
    """
    cleaned_object = object_name.strip()
    cleaned_instance = instance.strip()
    if cleaned_object not in {PDH_GPU_PROCESS_OBJECT, PDH_GPU_ADAPTER_OBJECT}:
        raise ValueError(f"Unsupported PDH GPU object name: {object_name!r}")
    if metric not in {PDH_METRIC_DEDICATED, PDH_METRIC_SHARED}:
        raise ValueError(f"Unsupported PDH GPU metric: {metric!r}")
    if not cleaned_instance or any(ch in cleaned_instance for ch in ("\\", "\r", "\n", "\x00")):
        raise ValueError(f"Invalid PDH instance selector: {instance!r}")
    return rf"\{cleaned_object}({cleaned_instance})\{metric}"


def parse_pdh_gpu_instance_name(instance_name: str) -> PdhGpuInstance | None:
    """Parse a Windows PDH `GPU Process Memory` instance string into structured fields.

    Examples:
        - `pid_12345_luid_0x00000000_0x00012ABC_phys_0`
        - `pid_12345_luid_0x00000000_0x00012abc_phys_0#1`
    Returns None for `_Total` or malformed instance strings.
    """
    cleaned = instance_name.strip()
    if not cleaned:
        return None
    match = _PDH_INSTANCE_RE.match(cleaned)
    if match is None:
        return None
    suffix_raw = match.group("suffix")
    return PdhGpuInstance(
        pid=int(match.group("pid")),
        luid_high=match.group("luid_high").lower(),
        luid_low=match.group("luid_low").lower(),
        phys=int(match.group("phys")),
        raw_name=cleaned,
        suffix=int(suffix_raw) if suffix_raw is not None else None,
    )


def aggregate_pdh_gpu_memory_by_pid(
    dedicated_items: Mapping[str, int],
    shared_items: Mapping[str, int],
    *,
    target_pid: int | None = None,
    luid_filter: tuple[str, str] | None = None,
) -> dict[int, ProcessGpuMemory]:
    """Aggregate PDH Dedicated Usage and Shared Usage byte maps by PID."""
    normalized_luid = (luid_filter[0].lower(), luid_filter[1].lower()) if luid_filter is not None else None
    acc: dict[int, list[int]] = {}  # pid -> [dedicated_bytes, shared_bytes, count]
    seen_instances: dict[int, set[str]] = {}

    def _consume(items: Mapping[str, int], slot_idx: int) -> None:
        for raw_name, raw_bytes in items.items():
            parsed = parse_pdh_gpu_instance_name(raw_name)
            if parsed is None:
                continue
            if target_pid is not None and parsed.pid != target_pid:
                continue
            if normalized_luid is not None and parsed.luid != normalized_luid:
                continue
            bucket = acc.setdefault(parsed.pid, [0, 0, 0])
            bucket[slot_idx] += max(0, int(raw_bytes))
            seen = seen_instances.setdefault(parsed.pid, set())
            if parsed.raw_name not in seen:
                seen.add(parsed.raw_name)
                bucket[2] += 1

    _consume(dedicated_items, 0)
    _consume(shared_items, 1)

    return {
        pid: ProcessGpuMemory(
            pid=pid,
            dedicated_bytes=vals[0],
            shared_bytes=vals[1],
            instance_count=vals[2],
            instance_names=tuple(sorted(seen_instances.get(pid, ()))),
        )
        for pid, vals in acc.items()
    }


def compute_wddm_safety_margin_mib(
    total_vram_mib: float,
    *,
    min_margin_mib: float = DEFAULT_WDDM_MIN_MARGIN_MIB,
    ratio: float = DEFAULT_WDDM_MARGIN_RATIO,
) -> float:
    """Compute WDDM reserved safety margin: max(1024 MiB, 10% * total_vram_mib)."""
    if total_vram_mib < 0:
        raise ValueError("total_vram_mib must be non-negative")
    if min_margin_mib < 0 or ratio < 0:
        raise ValueError("margin parameters must be non-negative")
    return round(max(min_margin_mib, total_vram_mib * ratio), 2)


def evaluate_vram_budget(
    total_vram_mib: float,
    external_used_mib: float,
    managed_used_mib: float = 0.0,
    *,
    min_margin_mib: float = DEFAULT_WDDM_MIN_MARGIN_MIB,
    ratio: float = DEFAULT_WDDM_MARGIN_RATIO,
) -> VramBudgetSnapshot:
    """Compute net available VRAM after external usage, managed slots, and WDDM safety margin."""
    if external_used_mib < 0 or managed_used_mib < 0:
        raise ValueError("VRAM usage values must be non-negative")
    margin = compute_wddm_safety_margin_mib(total_vram_mib, min_margin_mib=min_margin_mib, ratio=ratio)
    net_avail = max(0.0, round(total_vram_mib - external_used_mib - managed_used_mib - margin, 2))
    return VramBudgetSnapshot(
        total_vram_mib=round(total_vram_mib, 2),
        external_used_mib=round(external_used_mib, 2),
        managed_used_mib=round(managed_used_mib, 2),
        wddm_safety_margin_mib=margin,
        net_available_mib=net_avail,
    )


def detect_sysmem_overflow(
    process_memory: Mapping[int, ProcessGpuMemory],
    *,
    managed_pids: Collection[int] | None = None,
    threshold_mib: float = DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB,
) -> list[SysmemOverflowAlert]:
    """Detect WDDM Shared Usage (Sysmem Fallback) overflow exceeding 512 MiB."""
    if threshold_mib <= 0:
        raise ValueError("threshold_mib must be positive")
    managed_set = set(managed_pids) if managed_pids is not None else None
    alerts: list[SysmemOverflowAlert] = []
    for pid in sorted(process_memory):
        if managed_set is not None and pid not in managed_set:
            continue
        usage = process_memory[pid]
        if usage.shared_mib > threshold_mib:
            severity: Literal["warning", "critical"] = (
                "critical" if usage.shared_mib >= threshold_mib * 2 else "warning"
            )
            alerts.append(
                SysmemOverflowAlert(
                    pid=pid,
                    dedicated_mib=usage.dedicated_mib,
                    shared_mib=usage.shared_mib,
                    threshold_mib=round(threshold_mib, 2),
                    severity=severity,
                )
            )
    return alerts


def build_pdh_fallback_estimate(
    nvml_reading: GlobalVramReading,
    managed_ledger_mib: float,
    *,
    min_margin_mib: float = DEFAULT_WDDM_MIN_MARGIN_MIB,
    ratio: float = DEFAULT_WDDM_MARGIN_RATIO,
) -> PdhFallbackEstimate:
    """Fallback VRAM estimate when PDH registry is damaged, including `lodctr /R` guidance."""
    margin = compute_wddm_safety_margin_mib(nvml_reading.total_mib, min_margin_mib=min_margin_mib, ratio=ratio)
    est_avail = max(0.0, round(nvml_reading.free_mib - margin, 2))
    return PdhFallbackEstimate(
        degraded=True,
        nvml_free_mib=round(nvml_reading.free_mib, 2),
        managed_ledger_mib=round(max(0.0, managed_ledger_mib), 2),
        estimated_available_mib=est_avail,
        remediation_hint=(
            "Windows PDH counters unavailable; run 'lodctr /R' as administrator to rebuild counter registry."
        ),
    )


# =============================================================================
# Per-Slot State Machine & Priority Eviction Arbitrator (Pure Python + Stubs)
# =============================================================================


class SlotResidency(IntEnum):
    """Three-tier slot residency policy (lower numeric rank is evicted first)."""

    JIT_TTL = 0
    MANUAL = 1
    PINNED = 2


class SlotPriority(IntEnum):
    """Four-tier request priority (lower numeric value = higher priority)."""

    P0_INTERACTIVE = 0
    P1_EXTERNAL_API = 1
    P2_BATCH_MEDIA = 2
    P3_BACKGROUND = 3


class SlotState(StrEnum):
    """Lifecycle states for a managed Per-Slot worker."""

    STARTING = "STARTING"
    ACTIVE = "ACTIVE"
    IDLE = "IDLE"
    EVICTING = "EVICTING"
    TERMINATED = "TERMINATED"


_ALLOWED_SLOT_TRANSITIONS: Mapping[SlotState, frozenset[SlotState]] = {
    SlotState.STARTING: frozenset({SlotState.ACTIVE, SlotState.TERMINATED}),
    SlotState.ACTIVE: frozenset({SlotState.IDLE, SlotState.EVICTING}),
    SlotState.IDLE: frozenset({SlotState.ACTIVE, SlotState.EVICTING}),
    SlotState.EVICTING: frozenset({SlotState.TERMINATED}),
    SlotState.TERMINATED: frozenset(),
}


class SlotTransitionError(RuntimeError):
    """Raised when an invalid slot lifecycle transition is attempted."""


class InsufficientVramError(RuntimeError):
    """Raised when VRAM headroom cannot satisfy a request even after eligible evictions."""


@dataclass(slots=True)
class ManagedSlot:
    """In-memory ledger entry for a single Per-Slot worker bound to its own Job Object."""

    slot_id: str
    model_id: str
    pid: int
    estimated_vram_mib: float
    residency: SlotResidency
    priority: SlotPriority
    state: SlotState = SlotState.STARTING
    active_leases: int = 0
    last_used_at: float = 0.0
    history: list[SlotState] = field(default_factory=list)

    def transition(self, next_state: SlotState) -> None:
        if next_state not in _ALLOWED_SLOT_TRANSITIONS[self.state]:
            raise SlotTransitionError(f"Slot {self.slot_id}: invalid transition {self.state} -> {next_state}")
        self.history.append(next_state)
        self.state = next_state


class SlotJobBackend(Protocol):
    """Injectable process/Job-Object backend for Per-Slot worker lifecycle."""

    def spawn_slot(self, slot_id: str, model_id: str, estimated_vram_mib: float) -> int: ...

    def terminate_slot(self, slot_id: str) -> None: ...


class TelemetryBackend(Protocol):
    """Injectable hardware VRAM telemetry backend (NVML + PDH)."""

    def read_global_vram_mib(self) -> GlobalVramReading: ...

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]: ...


@dataclass(frozen=True, slots=True)
class AcquireResult:
    """Outcome of an arbitrator acquire_slot call."""

    slot: ManagedSlot
    reused: bool
    evicted_slot_ids: tuple[str, ...]
    budget_after: VramBudgetSnapshot
    overflow_alerts: tuple[SysmemOverflowAlert, ...] = ()


class VramArbitrator:
    """Single-nucleus L1 VRAM arbitrator enforcing WDDM headroom, Per-Slot isolation, and eviction order."""

    def __init__(
        self,
        job_backend: SlotJobBackend,
        telemetry: TelemetryBackend,
        *,
        clock: Callable[[], float] = time.monotonic,
        wddm_min_margin_mib: float = DEFAULT_WDDM_MIN_MARGIN_MIB,
        wddm_margin_ratio: float = DEFAULT_WDDM_MARGIN_RATIO,
        sysmem_overflow_threshold_mib: float = DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB,
    ) -> None:
        self._jobs = job_backend
        self._telemetry = telemetry
        self._clock = clock
        self._min_margin_mib = wddm_min_margin_mib
        self._margin_ratio = wddm_margin_ratio
        self._sysmem_threshold_mib = sysmem_overflow_threshold_mib
        self._slots: dict[str, ManagedSlot] = {}
        self._seq = 0

    @property
    def slots(self) -> Mapping[str, ManagedSlot]:
        return self._slots

    def _live_slots(self) -> list[ManagedSlot]:
        return [s for s in self._slots.values() if s.state != SlotState.TERMINATED]

    def _compute_budget_and_alerts(self) -> tuple[VramBudgetSnapshot, tuple[SysmemOverflowAlert, ...]]:
        global_mem = self._telemetry.read_global_vram_mib()
        live = self._live_slots()
        live_pids = [s.pid for s in live]
        proc_mem = self._telemetry.read_process_vram_mib(live_pids) if live_pids else {}

        managed_used_mib = 0.0
        for slot in live:
            pm = proc_mem.get(slot.pid)
            managed_used_mib += (
                pm.dedicated_mib if pm is not None and pm.dedicated_bytes > 0 else slot.estimated_vram_mib
            )

        external_used_mib = max(0.0, round(global_mem.used_mib - managed_used_mib, 2))
        budget = evaluate_vram_budget(
            total_vram_mib=global_mem.total_mib,
            external_used_mib=external_used_mib,
            managed_used_mib=managed_used_mib,
            min_margin_mib=self._min_margin_mib,
            ratio=self._margin_ratio,
        )
        alerts = tuple(
            detect_sysmem_overflow(
                proc_mem,
                managed_pids=live_pids,
                threshold_mib=self._sysmem_threshold_mib,
            )
        )
        return budget, alerts

    def _eviction_candidates(self) -> list[ManagedSlot]:
        """Return evictable IDLE non-PINNED slots sorted by (residency, lowest priority, oldest LRU)."""
        eligible = [
            slot
            for slot in self._slots.values()
            if slot.state == SlotState.IDLE and slot.active_leases == 0 and slot.residency != SlotResidency.PINNED
        ]
        # Evict JIT_TTL before MANUAL; within same residency evict lower priority first
        # (P3=3 > P2=2 > P1=1 > P0=0, so sort by -priority); tie-break by oldest last_used_at.
        eligible.sort(key=lambda s: (int(s.residency), -int(s.priority), s.last_used_at, s.slot_id))
        return eligible

    def _evict_slot(self, slot: ManagedSlot) -> None:
        slot.transition(SlotState.EVICTING)
        self._jobs.terminate_slot(slot.slot_id)
        slot.active_leases = 0
        slot.transition(SlotState.TERMINATED)

    def acquire_slot(
        self,
        model_id: str,
        estimated_vram_mib: float,
        *,
        priority: SlotPriority = SlotPriority.P1_EXTERNAL_API,
        residency: SlotResidency = SlotResidency.JIT_TTL,
    ) -> AcquireResult:
        """Acquire or reuse a managed slot, evicting lower-priority IDLE slots if needed."""
        if estimated_vram_mib < 0:
            raise ValueError("estimated_vram_mib must be non-negative")

        now = self._clock()

        # 1. Zero-reload reuse when the same model is already live (ACTIVE or IDLE).
        for existing in self._slots.values():
            if existing.model_id == model_id and existing.state in {SlotState.ACTIVE, SlotState.IDLE}:
                if existing.state == SlotState.IDLE:
                    existing.transition(SlotState.ACTIVE)
                existing.active_leases += 1
                existing.last_used_at = now
                if priority < existing.priority:
                    existing.priority = priority
                budget, alerts = self._compute_budget_and_alerts()
                return AcquireResult(
                    slot=existing,
                    reused=True,
                    evicted_slot_ids=(),
                    budget_after=budget,
                    overflow_alerts=alerts,
                )

        # 2. Check current headroom; deterministically evict eligible IDLE slots until it fits.
        evicted: list[str] = []
        budget, alerts = self._compute_budget_and_alerts()
        if budget.net_available_mib < estimated_vram_mib:
            for candidate in self._eviction_candidates():
                self._evict_slot(candidate)
                evicted.append(candidate.slot_id)
                budget, alerts = self._compute_budget_and_alerts()
                if budget.net_available_mib >= estimated_vram_mib:
                    break

        if budget.net_available_mib < estimated_vram_mib:
            raise InsufficientVramError(
                f"Cannot fit {model_id!r} ({estimated_vram_mib:.1f} MiB): "
                f"net available {budget.net_available_mib:.1f} MiB "
                f"(WDDM margin {budget.wddm_safety_margin_mib:.1f} MiB, "
                f"external {budget.external_used_mib:.1f} MiB)"
            )

        # 3. Spawn new Per-Slot worker.
        self._seq += 1
        slot_id = f"slot-{self._seq:03d}"
        slot = ManagedSlot(
            slot_id=slot_id,
            model_id=model_id,
            pid=0,
            estimated_vram_mib=estimated_vram_mib,
            residency=residency,
            priority=priority,
            state=SlotState.STARTING,
            active_leases=0,
            last_used_at=now,
            history=[SlotState.STARTING],
        )
        self._slots[slot_id] = slot
        try:
            pid = self._jobs.spawn_slot(slot_id, model_id, estimated_vram_mib)
        except Exception:
            slot.transition(SlotState.TERMINATED)
            raise

        slot.pid = pid
        slot.active_leases = 1
        slot.transition(SlotState.ACTIVE)
        budget_after, alerts_after = self._compute_budget_and_alerts()
        return AcquireResult(
            slot=slot,
            reused=False,
            evicted_slot_ids=tuple(evicted),
            budget_after=budget_after,
            overflow_alerts=alerts_after,
        )

    def release_slot(self, slot_id: str) -> ManagedSlot:
        """Release one lease; transitions ACTIVE -> IDLE when active_leases hits 0."""
        slot = self._slots.get(slot_id)
        if slot is None:
            raise KeyError(f"Unknown slot_id: {slot_id!r}")
        if slot.state != SlotState.ACTIVE or slot.active_leases <= 0:
            raise SlotTransitionError(f"Slot {slot_id} is not ACTIVE with an open lease (state={slot.state})")
        slot.active_leases -= 1
        slot.last_used_at = self._clock()
        if slot.active_leases == 0:
            slot.transition(SlotState.IDLE)
        return slot

    def panic_free_vram(self) -> tuple[str, ...]:
        """Terminate EVERY live Per-Slot Job Object (including ACTIVE and PINNED slots)."""
        evicted: list[str] = []
        for slot in list(self._live_slots()):
            if slot.state == SlotState.STARTING:
                self._jobs.terminate_slot(slot.slot_id)
                slot.active_leases = 0
                slot.transition(SlotState.TERMINATED)
            else:
                self._evict_slot(slot)
            evicted.append(slot.slot_id)
        return tuple(evicted)


# =============================================================================
# Windows Native Primitives: Pure ctypes PDH (PdhAddEnglishCounterW) & Job Object
# =============================================================================

if sys.platform == "win32":
    from ctypes import wintypes

    ERROR_SUCCESS = 0
    PDH_MORE_DATA = 0x800007D2
    PDH_CSTATUS_VALID_DATA = 0x00000000
    PDH_CSTATUS_NEW_DATA = 0x00000001
    PDH_FMT_LARGE = 0x00000400

    CREATE_SUSPENDED = 0x00000004
    CREATE_NO_WINDOW = 0x08000000
    STARTF_USESTDHANDLES = 0x00000100
    HANDLE_FLAG_INHERIT = 0x00000001
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    PROCESS_TERMINATE = 0x0001
    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0x00000000
    STD_INPUT_HANDLE = -10
    STD_OUTPUT_HANDLE = -11
    STD_ERROR_HANDLE = -12
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
        _fields_ = [
            ("CStatus", wintypes.DWORD),
            ("largeValue", ctypes.c_int64),
        ]

    class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
        _fields_ = [
            ("szName", wintypes.LPWSTR),
            ("FmtValue", _PDH_FMT_COUNTERVALUE),
        ]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _load_kernel32() -> ctypes.WinDLL:
        k32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

        k32.CreateJobObjectW.argtypes = [ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE

        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL

        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL

        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL

        k32.CreateProcessW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            wintypes.BOOL,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW),
            ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        k32.CreateProcessW.restype = wintypes.BOOL

        k32.ResumeThread.argtypes = [wintypes.HANDLE]
        k32.ResumeThread.restype = wintypes.DWORD

        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE

        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL

        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD

        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        k32.CreatePipe.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            wintypes.DWORD,
        ]
        k32.CreatePipe.restype = wintypes.BOOL

        k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        k32.SetHandleInformation.restype = wintypes.BOOL

        k32.GetStdHandle.argtypes = [wintypes.DWORD]
        k32.GetStdHandle.restype = wintypes.HANDLE

        k32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.PeekNamedPipe.restype = wintypes.BOOL

        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wintypes.BOOL

        return k32

    def _load_pdh() -> ctypes.WinDLL:
        """Load pdh.dll exposing ONLY locale-independent PdhAddEnglishCounterW (never PdhAddCounterW)."""
        pdh = ctypes.WinDLL("pdh.dll", use_last_error=True)

        pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
        pdh.PdhOpenQueryW.restype = ctypes.c_uint32

        pdh.PdhAddEnglishCounterW.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        pdh.PdhAddEnglishCounterW.restype = ctypes.c_uint32

        pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        pdh.PdhCollectQueryData.restype = ctypes.c_uint32

        pdh.PdhGetFormattedCounterArrayW.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_uint32

        pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
        pdh.PdhCloseQuery.restype = ctypes.c_uint32

        return pdh

    class WindowsPdhGpuTelemetry:
        """Pure ctypes Windows PDH GPU memory reader using strictly PdhAddEnglishCounterW."""

        def __init__(self) -> None:
            self._pdh = _load_pdh()
            self._dedicated_path = build_pdh_gpu_counter_path(PDH_METRIC_DEDICATED)
            self._shared_path = build_pdh_gpu_counter_path(PDH_METRIC_SHARED)

        def _read_counter_array(self, h_counter: ctypes.c_void_p) -> dict[str, int]:
            for _ in range(4):
                buf_size = wintypes.DWORD(0)
                item_count = wintypes.DWORD(0)
                status = self._pdh.PdhGetFormattedCounterArrayW(
                    h_counter,
                    PDH_FMT_LARGE,
                    ctypes.byref(buf_size),
                    ctypes.byref(item_count),
                    None,
                )
                if status == ERROR_SUCCESS and item_count.value == 0:
                    return {}
                if status != PDH_MORE_DATA:
                    raise OSError(f"PdhGetFormattedCounterArrayW size query failed: 0x{status:08X}")
                if buf_size.value == 0:
                    return {}

                raw_buf = ctypes.create_string_buffer(buf_size.value)
                status2 = self._pdh.PdhGetFormattedCounterArrayW(
                    h_counter,
                    PDH_FMT_LARGE,
                    ctypes.byref(buf_size),
                    ctypes.byref(item_count),
                    ctypes.byref(raw_buf),
                )
                if status2 == PDH_MORE_DATA:
                    continue
                if status2 != ERROR_SUCCESS:
                    raise OSError(f"PdhGetFormattedCounterArrayW read failed: 0x{status2:08X}")

                array_type = _PDH_FMT_COUNTERVALUE_ITEM_W * item_count.value
                items = array_type.from_buffer(raw_buf)
                out: dict[str, int] = {}
                for idx in range(item_count.value):
                    item = items[idx]
                    cstatus = int(item.FmtValue.CStatus)
                    if cstatus in {PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA} and item.szName:
                        out[str(item.szName)] = max(0, int(item.FmtValue.largeValue))
                return out
            raise OSError("PdhGetFormattedCounterArrayW exceeded retries due to dynamic buffer growth")

        def snapshot(self, *, target_pid: int | None = None) -> dict[int, ProcessGpuMemory]:
            """Collect a fresh, non-cached snapshot of per-PID GPU Dedicated & Shared memory."""
            h_query = ctypes.c_void_p(0)
            status = self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(h_query))
            if status != ERROR_SUCCESS:
                raise OSError(f"PdhOpenQueryW failed: 0x{status:08X}")
            try:
                h_dedicated = ctypes.c_void_p(0)
                status = self._pdh.PdhAddEnglishCounterW(
                    h_query,
                    self._dedicated_path,
                    0,
                    ctypes.byref(h_dedicated),
                )
                if status != ERROR_SUCCESS:
                    raise OSError(f"PdhAddEnglishCounterW(Dedicated Usage) failed: 0x{status:08X}")

                h_shared = ctypes.c_void_p(0)
                status = self._pdh.PdhAddEnglishCounterW(
                    h_query,
                    self._shared_path,
                    0,
                    ctypes.byref(h_shared),
                )
                if status != ERROR_SUCCESS:
                    raise OSError(f"PdhAddEnglishCounterW(Shared Usage) failed: 0x{status:08X}")

                status = self._pdh.PdhCollectQueryData(h_query)
                if status != ERROR_SUCCESS:
                    raise OSError(f"PdhCollectQueryData failed: 0x{status:08X}")

                dedicated_raw = self._read_counter_array(h_dedicated)
                shared_raw = self._read_counter_array(h_shared)
                return aggregate_pdh_gpu_memory_by_pid(
                    dedicated_raw,
                    shared_raw,
                    target_pid=target_pid,
                )
            finally:
                self._pdh.PdhCloseQuery(h_query)

        def read_pid(self, pid: int) -> ProcessGpuMemory:
            snap = self.snapshot(target_pid=pid)
            return snap.get(pid, ProcessGpuMemory(pid=pid))

    class PerSlotJobProcess:
        """Win32 child process bound atomically to an exclusive KILL_ON_JOB_CLOSE Job Object.

        Sequence: CreateJobObjectW (non-inheritable) -> SetInformationJobObject(KILL_ON_JOB_CLOSE) ->
        CreateProcessW(CREATE_SUSPENDED | CREATE_NO_WINDOW) -> AssignProcessToJobObject -> ResumeThread.
        """

        def __init__(self, argv: list[str]) -> None:
            self._k32 = _load_kernel32()
            self.h_job: int | None = None
            self.h_process: int | None = None
            self.h_stdout_read: int | None = None
            self.h_stderr_read: int | None = None
            self.pid: int = 0
            self._spawn(argv)

        def _spawn(self, argv: list[str]) -> None:
            k32 = self._k32

            # 1. Create non-inheritable Job Object so child NEVER holds a handle to its own Job!
            job_sa = _SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=None,
                bInheritHandle=False,
            )
            h_job = k32.CreateJobObjectW(ctypes.byref(job_sa), None)
            if not h_job:
                raise OSError(f"CreateJobObjectW failed: WinError {ctypes.get_last_error()}")
            self.h_job = int(h_job)
            if not k32.SetHandleInformation(self.h_job, HANDLE_FLAG_INHERIT, 0):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetHandleInformation(h_job) failed: WinError {err}")

            ext_info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            ext_info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                self.h_job,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(ext_info),
                ctypes.sizeof(ext_info),
            )
            if not ok:
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetInformationJobObject(KILL_ON_JOB_CLOSE) failed: WinError {err}")

            # 2. Prevent parent's own std handles from leaking into child when bInheritHandles=True.
            for std_id in (STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE):
                std_h = k32.GetStdHandle(std_id)
                if std_h and std_h != INVALID_HANDLE_VALUE:
                    k32.SetHandleInformation(std_h, HANDLE_FLAG_INHERIT, 0)

            pipe_sa = _SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=None,
                bInheritHandle=True,
            )
            out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
            err_r, err_w = wintypes.HANDLE(), wintypes.HANDLE()
            if not k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(pipe_sa), 0):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"CreatePipe(stdout) failed: WinError {err}")
            if not k32.CreatePipe(ctypes.byref(err_r), ctypes.byref(err_w), ctypes.byref(pipe_sa), 0):
                err = ctypes.get_last_error()
                k32.CloseHandle(out_r)
                k32.CloseHandle(out_w)
                self.close()
                raise OSError(f"CreatePipe(stderr) failed: WinError {err}")

            k32.SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0)
            k32.SetHandleInformation(err_r, HANDLE_FLAG_INHERIT, 0)
            self.h_stdout_read = int(out_r.value)
            self.h_stderr_read = int(err_r.value)

            si = _STARTUPINFOW()
            si.cb = ctypes.sizeof(_STARTUPINFOW)
            si.dwFlags = STARTF_USESTDHANDLES
            si.hStdInput = None
            si.hStdOutput = out_w
            si.hStdError = err_w
            pi = _PROCESS_INFORMATION()

            cmdline_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            created = k32.CreateProcessW(
                None,
                cmdline_buf,
                None,
                None,
                True,
                CREATE_SUSPENDED | CREATE_NO_WINDOW,
                None,
                None,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            # Parent immediately closes write ends so EOF works cleanly.
            k32.CloseHandle(out_w)
            k32.CloseHandle(err_w)

            if not created:
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"CreateProcessW(CREATE_SUSPENDED) failed: WinError {err}")

            self.h_process = int(pi.hProcess)
            self.pid = int(pi.dwProcessId)
            h_thread = int(pi.hThread)

            try:
                if not k32.AssignProcessToJobObject(self.h_job, self.h_process):
                    err = ctypes.get_last_error()
                    k32.TerminateProcess(self.h_process, 1)
                    raise OSError(f"AssignProcessToJobObject failed: WinError {err}")
                prev_suspend = k32.ResumeThread(h_thread)
                if prev_suspend == 0xFFFFFFFF:
                    err = ctypes.get_last_error()
                    k32.TerminateJobObject(self.h_job, 1)
                    raise OSError(f"ResumeThread failed: WinError {err}")
            except Exception:
                self.close()
                raise
            finally:
                k32.CloseHandle(h_thread)

        def read_stdout_line(self, timeout_sec: float = 15.0) -> str:
            """Read a single UTF-8 line from child stdout with bounded timeout."""
            if self.h_stdout_read is None:
                raise RuntimeError("stdout handle already closed")
            deadline = time.monotonic() + timeout_sec
            buf = bytearray()
            chunk = ctypes.create_string_buffer(1)
            avail = wintypes.DWORD(0)
            read_bytes = wintypes.DWORD(0)

            while time.monotonic() < deadline:
                ok = self._k32.PeekNamedPipe(self.h_stdout_read, None, 0, None, ctypes.byref(avail), None)
                if not ok:
                    break
                if avail.value > 0:
                    if not self._k32.ReadFile(self.h_stdout_read, chunk, 1, ctypes.byref(read_bytes), None):
                        break
                    if read_bytes.value == 0:
                        break
                    b = chunk.raw[0]
                    if b == 0x0A:  # '\n'
                        return buf.decode("utf-8", errors="replace").rstrip("\r")
                    buf.append(b)
                else:
                    if self.h_process is not None and self._k32.WaitForSingleObject(self.h_process, 0) == WAIT_OBJECT_0:
                        # Process exited; drain any remaining bytes.
                        ok2 = self._k32.PeekNamedPipe(self.h_stdout_read, None, 0, None, ctypes.byref(avail), None)
                        if not ok2 or avail.value == 0:
                            break
                    time.sleep(0.005)
            if buf:
                return buf.decode("utf-8", errors="replace").rstrip("\r")
            stderr_text = self.drain_stderr()
            raise TimeoutError(f"Timed out waiting for stdout handshake from PID {self.pid}. stderr={stderr_text!r}")

        def drain_stderr(self) -> str:
            if self.h_stderr_read is None:
                return ""
            avail = wintypes.DWORD(0)
            out = bytearray()
            while True:
                ok = self._k32.PeekNamedPipe(self.h_stderr_read, None, 0, None, ctypes.byref(avail), None)
                if not ok or avail.value == 0:
                    break
                to_read = min(4096, int(avail.value))
                buf = ctypes.create_string_buffer(to_read)
                got = wintypes.DWORD(0)
                if not self._k32.ReadFile(self.h_stderr_read, buf, to_read, ctypes.byref(got), None) or got.value == 0:
                    break
                out.extend(buf.raw[: got.value])
            return out.decode("utf-8", errors="replace").strip()

        def terminate_job(self, exit_code: int = 0) -> None:
            if self.h_job is not None:
                if not self._k32.TerminateJobObject(self.h_job, exit_code):
                    raise OSError(f"TerminateJobObject failed: WinError {ctypes.get_last_error()}")

        def is_exited(self) -> bool:
            if self.h_process is None:
                return True
            return self._k32.WaitForSingleObject(self.h_process, 0) == WAIT_OBJECT_0

        def close(self) -> None:
            for attr in ("h_stdout_read", "h_stderr_read", "h_process", "h_job"):
                handle = getattr(self, attr, None)
                if handle is not None:
                    self._k32.CloseHandle(handle)
                    setattr(self, attr, None)

    def _hard_kill_pid_like_task_manager(pid: int) -> None:
        """Directly invoke Win32 TerminateProcess (identical to Task Manager 'End Task')."""
        k32 = _load_kernel32()
        h_proc = k32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
        if not h_proc:
            raise OSError(f"OpenProcess(PID={pid}) failed: WinError {ctypes.get_last_error()}")
        try:
            if not k32.TerminateProcess(h_proc, 1):
                raise OSError(f"TerminateProcess(PID={pid}) failed: WinError {ctypes.get_last_error()}")
            k32.WaitForSingleObject(h_proc, 2000)
        finally:
            k32.CloseHandle(h_proc)


# =============================================================================
# Subprocess Roles (L1 Control Plane / CUDA Worker / Mock L1 Parent)
# =============================================================================


def _run_role_l1_control_plane() -> int:
    """Minimal headless FastAPI + Uvicorn L1 control plane (zero CUDA, zero PySide6)."""
    import asyncio
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.setblocking(False)
    bound_port = int(sock.getsockname()[1])

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loaded_forbidden = sorted(FORBIDDEN_L1_CONTROL_PLANE_MODULES & set(sys.modules))
        handshake = {
            "role": "l1-control-plane",
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": bound_port,
            "loaded_forbidden_modules": loaded_forbidden,
            "ready": True,
        }
        sys.stdout.write(json.dumps(handshake) + "\n")
        sys.stdout.flush()
        yield

    app = FastAPI(
        title="Wield POC-3 L1 Control Plane",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        loaded_forbidden = sorted(FORBIDDEN_L1_CONTROL_PLANE_MODULES & set(sys.modules))
        return {
            "status": "ok",
            "pid": os.getpid(),
            "zero_cuda_control_plane": len(loaded_forbidden) == 0,
            "loaded_forbidden_modules": loaded_forbidden,
        }

    config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=bound_port,
        log_level="critical",
        access_log=False,
    )
    server = uvicorn.Server(config)

    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        sock.close()
    return 0


def _run_role_cuda_worker(alloc_mib: int, device_index: int) -> int:
    """Isolated CUDA worker allocating real dedicated VRAM via ctypes nvcuda.dll."""
    if sys.platform != "win32":
        raise RuntimeError("CUDA worker role requires Windows with NVIDIA driver")

    nvcuda = ctypes.WinDLL("nvcuda.dll")

    nvcuda.cuInit.argtypes = [ctypes.c_uint]
    nvcuda.cuInit.restype = ctypes.c_int

    nvcuda.cuDriverGetVersion.argtypes = [ctypes.POINTER(ctypes.c_int)]
    nvcuda.cuDriverGetVersion.restype = ctypes.c_int

    nvcuda.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    nvcuda.cuDeviceGet.restype = ctypes.c_int

    cu_ctx_create = getattr(nvcuda, "cuCtxCreate_v2", nvcuda.cuCtxCreate)
    cu_ctx_create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint, ctypes.c_int]
    cu_ctx_create.restype = ctypes.c_int

    cu_mem_alloc = getattr(nvcuda, "cuMemAlloc_v2", nvcuda.cuMemAlloc)
    cu_mem_alloc.argtypes = [ctypes.POINTER(ctypes.c_uint64), ctypes.c_size_t]
    cu_mem_alloc.restype = ctypes.c_int

    cu_memset_d8 = getattr(nvcuda, "cuMemsetD8_v2", nvcuda.cuMemsetD8)
    cu_memset_d8.argtypes = [ctypes.c_uint64, ctypes.c_uint8, ctypes.c_size_t]
    cu_memset_d8.restype = ctypes.c_int

    nvcuda.cuCtxSynchronize.argtypes = []
    nvcuda.cuCtxSynchronize.restype = ctypes.c_int

    def _cu_check(rc: int, fn_name: str) -> None:
        if rc != 0:
            raise RuntimeError(f"{fn_name} failed with CUresult={rc}")

    t0 = time.perf_counter()
    _cu_check(nvcuda.cuInit(0), "cuInit")
    driver_ver = ctypes.c_int(0)
    _cu_check(nvcuda.cuDriverGetVersion(ctypes.byref(driver_ver)), "cuDriverGetVersion")

    dev = ctypes.c_int(0)
    _cu_check(nvcuda.cuDeviceGet(ctypes.byref(dev), device_index), "cuDeviceGet")

    ctx = ctypes.c_void_p(0)
    _cu_check(cu_ctx_create(ctypes.byref(ctx), 0, dev), "cuCtxCreate_v2")

    alloc_bytes = alloc_mib * MIB
    dptr = ctypes.c_uint64(0)
    _cu_check(cu_mem_alloc(ctypes.byref(dptr), alloc_bytes), "cuMemAlloc_v2")
    # Touch all allocated pages so Windows WDDM physically commits the entire buffer in Dedicated VRAM.
    _cu_check(cu_memset_d8(dptr, 0xA5, alloc_bytes), "cuMemsetD8_v2")
    _cu_check(nvcuda.cuCtxSynchronize(), "cuCtxSynchronize")
    init_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    handshake = {
        "role": "cuda-worker",
        "pid": os.getpid(),
        "device_index": device_index,
        "cuda_driver_version": driver_ver.value,
        "allocated_mib": alloc_mib,
        "init_ms": init_ms,
        "ready": True,
    }
    sys.stdout.write(json.dumps(handshake) + "\n")
    sys.stdout.flush()

    # Hold allocation until terminated by Per-Slot Job Object.
    while True:
        time.sleep(0.5)


def _run_role_mock_l1_parent(alloc_mib: int, device_index: int) -> int:
    """Simulated L1 gateway parent holding a child CUDA worker inside a Per-Slot Job Object.

    Deliberately keeps the parent free of any CUDA imports; intended to be hard-killed via
    Win32 TerminateProcess to verify OS kernel KILL_ON_JOB_CLOSE cascade cleanup.
    """
    if sys.platform != "win32":
        raise RuntimeError("Mock L1 parent role requires Windows")

    worker_cmd = [
        sys.executable,
        "-B",
        os.path.abspath(__file__),
        "--role",
        "cuda-worker",
        "--alloc-mib",
        str(alloc_mib),
        "--device-index",
        str(device_index),
    ]
    worker = PerSlotJobProcess(worker_cmd)
    try:
        line = worker.read_stdout_line(timeout_sec=15.0)
        worker_info = json.loads(line)
        handshake = {
            "role": "mock-l1-parent",
            "mock_l1_pid": os.getpid(),
            "worker_pid": int(worker_info["pid"]),
            "allocated_mib": int(worker_info["allocated_mib"]),
            "worker_init_ms": float(worker_info["init_ms"]),
            "ready": True,
        }
        sys.stdout.write(json.dumps(handshake) + "\n")
        sys.stdout.flush()
        # Stay alive holding worker.h_job until externally hard-killed by TerminateProcess.
        while True:
            time.sleep(0.5)
    finally:
        with contextlib.suppress(OSError):
            worker.terminate_job(0)
        worker.close()


# =============================================================================
# Live Hardware Probe Orchestrator (Verifications A, B, C)
# =============================================================================


def _is_pid_alive(pid: int) -> bool:
    import psutil

    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except psutil.AccessDenied:
        return True


def _decode_nvml_str(val: bytes | str) -> str:
    return val.decode("utf-8", errors="replace") if isinstance(val, bytes) else str(val)


def _read_nvml_snapshot(handle: Any) -> dict[str, Any]:
    import pynvml

    mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
    compute_procs: list[dict[str, Any]] = []
    try:
        for proc in pynvml.nvmlDeviceGetComputeRunningProcesses(handle):
            used = getattr(proc, "usedGpuMemory", None)
            compute_procs.append(
                {
                    "pid": int(proc.pid),
                    "used_gpu_memory_bytes": None if used is None else int(used),
                }
            )
    except Exception:
        compute_procs = []

    return {
        "total_mib": bytes_to_mib(mem.total),
        "used_mib": bytes_to_mib(mem.used),
        "free_mib": bytes_to_mib(mem.free),
        "compute_processes": compute_procs,
    }


def _poll_until_vram_reclaimed(
    *,
    worker_pid: int,
    parent_pid: int | None,
    nvml_handle: Any,
    pdh_reader: Any,
    baseline_nvml_used_mib: float,
    worker_nvml_delta_mib: float,
    t0: float,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Poll after termination until PIDs exit, PDH reaches 0 MiB, and NVML reclaims worker delta."""
    reclaim_target_mib = baseline_nvml_used_mib + max(64.0, worker_nvml_delta_mib * 0.15)
    parent_exit_ms: float | None = None
    worker_exit_ms: float | None = None
    pdh_zero_ms: float | None = None
    nvml_reclaimed_ms: float | None = None

    last_pdh = ProcessGpuMemory(pid=worker_pid)
    last_nvml = _read_nvml_snapshot(nvml_handle)

    deadline = t0 + timeout_sec
    while time.perf_counter() < deadline:
        if parent_pid is not None and parent_exit_ms is None and not _is_pid_alive(parent_pid):
            parent_exit_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if worker_exit_ms is None and not _is_pid_alive(worker_pid):
            worker_exit_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        last_pdh = pdh_reader.read_pid(worker_pid)
        if pdh_zero_ms is None and last_pdh.dedicated_bytes == 0 and last_pdh.shared_bytes == 0:
            pdh_zero_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        last_nvml = _read_nvml_snapshot(nvml_handle)
        if nvml_reclaimed_ms is None and last_nvml["used_mib"] <= reclaim_target_mib:
            nvml_reclaimed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        parent_done = parent_pid is None or parent_exit_ms is not None
        if parent_done and worker_exit_ms is not None and pdh_zero_ms is not None and nvml_reclaimed_ms is not None:
            break
        time.sleep(0.02)

    orphans = int(_is_pid_alive(worker_pid)) + (int(_is_pid_alive(parent_pid)) if parent_pid is not None else 0)
    milestones = [m for m in (parent_exit_ms, worker_exit_ms, pdh_zero_ms, nvml_reclaimed_ms) if m is not None]
    all_cleared = (
        orphans == 0
        and worker_exit_ms is not None
        and pdh_zero_ms is not None
        and nvml_reclaimed_ms is not None
        and (parent_pid is None or parent_exit_ms is not None)
    )
    total_cleanup_ms = max(milestones) if all_cleared and milestones else round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "parent_exit_ms": parent_exit_ms,
        "worker_exit_ms": worker_exit_ms,
        "pdh_zero_ms": pdh_zero_ms,
        "nvml_reclaimed_ms": nvml_reclaimed_ms,
        "total_cleanup_ms": round(total_cleanup_ms, 2),
        "post_pdh_dedicated_mib": last_pdh.dedicated_mib,
        "post_pdh_shared_mib": last_pdh.shared_mib,
        "post_nvml_used_mib": last_nvml["used_mib"],
        "post_nvml_free_mib": last_nvml["free_mib"],
        "nvml_reclaim_target_mib": round(reclaim_target_mib, 2),
        "orphan_count": orphans,
        "passed": all_cleared and total_cleanup_ms < VRAM_CLEANUP_LIMIT_MS,
    }


def _get_windows_ui_locale() -> str:
    if sys.platform == "win32":
        try:
            k32 = ctypes.WinDLL("kernel32.dll")
            k32.GetUserDefaultLocaleName.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
            k32.GetUserDefaultLocaleName.restype = ctypes.c_int
            buf = ctypes.create_unicode_buffer(85)
            if k32.GetUserDefaultLocaleName(buf, len(buf)):
                return buf.value
        except OSError:
            pass
    return locale.getlocale()[0] or "unknown"


def _spawn_subprocess_quiet(argv: list[str]) -> subprocess.Popen[str]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(argv, **kwargs)


def run_live_probe(*, alloc_mib: int = DEFAULT_ALLOC_MIB, device_index: int = 0) -> dict[str, Any]:
    """Execute live hardware Verifications A, B, and C on Windows + NVIDIA RTX."""
    if sys.platform != "win32":
        raise RuntimeError("POC-3 live hardware probe requires Windows 10/11 with NVIDIA GPU")

    import httpx
    import psutil
    import pynvml

    pynvml.nvmlInit()
    try:
        nvml_handle = pynvml.nvmlDeviceGetHandleByIndex(device_index)
        gpu_name = _decode_nvml_str(pynvml.nvmlDeviceGetName(nvml_handle))
        driver_version = _decode_nvml_str(pynvml.nvmlSystemGetDriverVersion())
        pdh_reader = WindowsPdhGpuTelemetry()
        initial_nvml = _read_nvml_snapshot(nvml_handle)

        # -----------------------------------------------------------------
        # Verification A: Zero-CUDA L1 Control Plane (<60 MiB RSS, 0 MiB VRAM)
        # -----------------------------------------------------------------
        l1_proc = _spawn_subprocess_quiet(
            [sys.executable, "-B", os.path.abspath(__file__), "--role", "l1-control-plane"]
        )
        try:
            assert l1_proc.stdout is not None
            raw_handshake = l1_proc.stdout.readline()
            if not raw_handshake:
                err_out = l1_proc.stderr.read() if l1_proc.stderr else ""
                raise RuntimeError(f"L1 control plane exited early: {err_out}")
            l1_handshake = json.loads(raw_handshake)
            l1_pid = int(l1_handshake["pid"])
            l1_port = int(l1_handshake["port"])

            with httpx.Client(trust_env=False, timeout=5.0) as client:
                resp = client.get(f"http://127.0.0.1:{l1_port}/healthz")
                resp.raise_for_status()
                health_payload = resp.json()

            # Sample RSS after serving /healthz so lazy FastAPI/Starlette objects are resident.
            l1_ps = psutil.Process(l1_pid)
            l1_rss_mib = bytes_to_mib(l1_ps.memory_info().rss)
            l1_uss_mib: float | None = None
            with contextlib.suppress(psutil.Error, AttributeError):
                l1_uss_mib = bytes_to_mib(l1_ps.memory_full_info().uss)
            l1_pdh = pdh_reader.read_pid(l1_pid)

            ver_a = {
                "pid": l1_pid,
                "port": l1_port,
                "healthz_status": resp.status_code,
                "zero_cuda_control_plane": bool(health_payload.get("zero_cuda_control_plane")),
                "loaded_forbidden_modules": health_payload.get("loaded_forbidden_modules", []),
                "idle_rss_mib": l1_rss_mib,
                "idle_uss_mib": l1_uss_mib,
                "rss_limit_mib": L1_RSS_LIMIT_MIB,
                "pdh_dedicated_mib": l1_pdh.dedicated_mib,
                "pdh_shared_mib": l1_pdh.shared_mib,
                "passed": (
                    resp.status_code == 200
                    and bool(health_payload.get("zero_cuda_control_plane"))
                    and l1_rss_mib < L1_RSS_LIMIT_MIB
                    and l1_pdh.dedicated_bytes == 0
                    and l1_pdh.shared_bytes == 0
                ),
            }
        finally:
            if l1_proc.poll() is None:
                l1_proc.terminate()
                try:
                    l1_proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    l1_proc.kill()
                    l1_proc.wait(timeout=3.0)

        # -----------------------------------------------------------------
        # Verification B + C1: Per-Slot Job Object + Real 512 MiB VRAM + TerminateJobObject
        # -----------------------------------------------------------------
        baseline_c1 = _read_nvml_snapshot(nvml_handle)
        worker_cmd = [
            sys.executable,
            "-B",
            os.path.abspath(__file__),
            "--role",
            "cuda-worker",
            "--alloc-mib",
            str(alloc_mib),
            "--device-index",
            str(device_index),
        ]
        slot_job = PerSlotJobProcess(worker_cmd)
        try:
            worker_handshake = json.loads(slot_job.read_stdout_line(timeout_sec=15.0))
            worker_pid = int(worker_handshake["pid"])

            # Give WDDM/PDH a brief settle cycle so process GPU counter instance appears deterministically.
            worker_pdh = ProcessGpuMemory(pid=worker_pid)
            pdh_deadline = time.monotonic() + 2.0
            while time.monotonic() < pdh_deadline:
                worker_pdh = pdh_reader.read_pid(worker_pid)
                if worker_pdh.dedicated_mib >= alloc_mib * 0.9:
                    break
                time.sleep(0.05)

            active_nvml_c1 = _read_nvml_snapshot(nvml_handle)
            nvml_delta_c1 = round(active_nvml_c1["used_mib"] - baseline_c1["used_mib"], 2)
            nvml_proc_entry = next(
                (p for p in active_nvml_c1["compute_processes"] if p["pid"] == worker_pid),
                None,
            )

            overflow_alerts = detect_sysmem_overflow({worker_pid: worker_pdh}, managed_pids=(worker_pid,))

            ver_b = {
                "worker_pid": worker_pid,
                "requested_alloc_mib": alloc_mib,
                "worker_init_ms": float(worker_handshake["init_ms"]),
                "cuda_driver_version": int(worker_handshake["cuda_driver_version"]),
                "pdh_counter_paths": {
                    "dedicated": PDH_GPU_PROCESS_DEDICATED_PATH,
                    "shared": PDH_GPU_PROCESS_SHARED_PATH,
                },
                "pdh_api": "PdhAddEnglishCounterW",
                "pdh_dedicated_mib": worker_pdh.dedicated_mib,
                "pdh_shared_mib": worker_pdh.shared_mib,
                "pdh_instance_count": worker_pdh.instance_count,
                "pdh_instance_names": list(worker_pdh.instance_names),
                "pdh_sysmem_overflow_detected": len(overflow_alerts) > 0,
                "nvml_baseline_used_mib": baseline_c1["used_mib"],
                "nvml_active_used_mib": active_nvml_c1["used_mib"],
                "nvml_delta_mib": nvml_delta_c1,
                "nvml_compute_process_entry": nvml_proc_entry,
                "passed": (
                    worker_pdh.dedicated_mib >= alloc_mib * 0.95
                    and nvml_delta_c1 >= alloc_mib * 0.85
                    and worker_pdh.instance_count >= 1
                ),
            }

            # Scenario C1: Normal slot eviction / Panic Free VRAM via TerminateJobObject
            t0_c1 = time.perf_counter()
            slot_job.terminate_job(0)
            c1_result = _poll_until_vram_reclaimed(
                worker_pid=worker_pid,
                parent_pid=None,
                nvml_handle=nvml_handle,
                pdh_reader=pdh_reader,
                baseline_nvml_used_mib=baseline_c1["used_mib"],
                worker_nvml_delta_mib=max(float(alloc_mib), nvml_delta_c1),
                t0=t0_c1,
            )
            c1_result["scenario"] = "terminate_job_object_eviction"
            c1_result["nvml_baseline_used_mib"] = baseline_c1["used_mib"]
            c1_result["nvml_before_kill_used_mib"] = active_nvml_c1["used_mib"]
            c1_result["nvml_reclaimed_mib"] = round(active_nvml_c1["used_mib"] - c1_result["post_nvml_used_mib"], 2)
        finally:
            with contextlib.suppress(OSError):
                slot_job.terminate_job(0)
            slot_job.close()

        # -----------------------------------------------------------------
        # Verification C2: Simulated Task Manager Hard-Kill of L1 Gateway (TerminateProcess)
        # -----------------------------------------------------------------
        baseline_c2 = _read_nvml_snapshot(nvml_handle)
        mock_l1_proc = _spawn_subprocess_quiet(
            [
                sys.executable,
                "-B",
                os.path.abspath(__file__),
                "--role",
                "mock-l1-parent",
                "--alloc-mib",
                str(alloc_mib),
                "--device-index",
                str(device_index),
            ]
        )
        c2_worker_pid: int | None = None
        try:
            assert mock_l1_proc.stdout is not None
            raw_c2 = mock_l1_proc.stdout.readline()
            if not raw_c2:
                err_out = mock_l1_proc.stderr.read() if mock_l1_proc.stderr else ""
                raise RuntimeError(f"Mock L1 parent exited early: {err_out}")
            c2_handshake = json.loads(raw_c2)
            mock_l1_pid = int(c2_handshake["mock_l1_pid"])
            c2_worker_pid = int(c2_handshake["worker_pid"])

            # Confirm child worker is holding real VRAM while mock L1 parent holds 0 MiB VRAM.
            c2_worker_pdh = ProcessGpuMemory(pid=c2_worker_pid)
            pdh_deadline = time.monotonic() + 2.0
            while time.monotonic() < pdh_deadline:
                c2_worker_pdh = pdh_reader.read_pid(c2_worker_pid)
                if c2_worker_pdh.dedicated_mib >= alloc_mib * 0.9:
                    break
                time.sleep(0.05)

            mock_l1_pdh = pdh_reader.read_pid(mock_l1_pid)
            active_nvml_c2 = _read_nvml_snapshot(nvml_handle)
            nvml_delta_c2 = round(active_nvml_c2["used_mib"] - baseline_c2["used_mib"], 2)

            # Hard-kill ONLY the mock L1 parent process via Win32 TerminateProcess (Task Manager semantics).
            t0_c2 = time.perf_counter()
            _hard_kill_pid_like_task_manager(mock_l1_pid)
            c2_result = _poll_until_vram_reclaimed(
                worker_pid=c2_worker_pid,
                parent_pid=mock_l1_pid,
                nvml_handle=nvml_handle,
                pdh_reader=pdh_reader,
                baseline_nvml_used_mib=baseline_c2["used_mib"],
                worker_nvml_delta_mib=max(float(alloc_mib), nvml_delta_c2),
                t0=t0_c2,
            )
            c2_result["scenario"] = "hard_kill_l1_kernel_job_cascade"
            c2_result["mock_l1_pid"] = mock_l1_pid
            c2_result["worker_pid"] = c2_worker_pid
            c2_result["mock_l1_pdh_dedicated_mib"] = mock_l1_pdh.dedicated_mib
            c2_result["worker_before_kill_pdh_dedicated_mib"] = c2_worker_pdh.dedicated_mib
            c2_result["worker_before_kill_pdh_shared_mib"] = c2_worker_pdh.shared_mib
            c2_result["nvml_baseline_used_mib"] = baseline_c2["used_mib"]
            c2_result["nvml_before_kill_used_mib"] = active_nvml_c2["used_mib"]
            c2_result["nvml_delta_mib"] = nvml_delta_c2
            c2_result["nvml_reclaimed_mib"] = round(active_nvml_c2["used_mib"] - c2_result["post_nvml_used_mib"], 2)
            c2_result["passed"] = bool(
                c2_result["passed"]
                and mock_l1_pdh.dedicated_bytes == 0
                and c2_worker_pdh.dedicated_mib >= alloc_mib * 0.95
            )
        finally:
            if mock_l1_proc.poll() is None:
                mock_l1_proc.kill()
                mock_l1_proc.wait(timeout=3.0)
            if c2_worker_pid is not None and _is_pid_alive(c2_worker_pid):
                with contextlib.suppress(OSError):
                    _hard_kill_pid_like_task_manager(c2_worker_pid)

        overall_passed = bool(ver_a["passed"] and ver_b["passed"] and c1_result["passed"] and c2_result["passed"])
        return {
            "poc": "POC-3",
            "environment": {
                "os": platform.platform(),
                "python": platform.python_version(),
                "windows_locale": _get_windows_ui_locale(),
                "gpu_name": gpu_name,
                "driver_version": driver_version,
                "gpu_total_vram_mib": initial_nvml["total_mib"],
                "wddm_safety_margin_mib": compute_wddm_safety_margin_mib(initial_nvml["total_mib"]),
                "is_admin": bool(ctypes.windll.shell32.IsUserAnAdmin()),
            },
            "thresholds": {
                "l1_rss_limit_mib": L1_RSS_LIMIT_MIB,
                "cleanup_limit_ms": VRAM_CLEANUP_LIMIT_MS,
                "wddm_min_margin_mib": DEFAULT_WDDM_MIN_MARGIN_MIB,
                "sysmem_overflow_threshold_mib": DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB,
            },
            "verification_a_l1_zero_cuda": ver_a,
            "verification_b_pdh_nvml_telemetry": ver_b,
            "verification_c_deterministic_cleanup": {
                "scenario_1_terminate_job_object": c1_result,
                "scenario_2_hard_kill_l1_cascade": c2_result,
                "passed": bool(c1_result["passed"] and c2_result["passed"]),
            },
            "overall_passed": overall_passed,
        }
    finally:
        pynvml.nvmlShutdown()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wield POC-3 Zero-CUDA Gateway & Per-Slot VRAM Probe")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON verification report to stdout.")
    parser.add_argument(
        "--alloc-mib",
        type=int,
        default=DEFAULT_ALLOC_MIB,
        help=f"Real VRAM allocation size in MiB for the managed CUDA worker (default: {DEFAULT_ALLOC_MIB}).",
    )
    parser.add_argument(
        "--device-index",
        type=int,
        default=0,
        help="NVIDIA CUDA/NVML GPU index to target (default: 0).",
    )
    parser.add_argument(
        "--role",
        choices=("harness", "l1-control-plane", "cuda-worker", "mock-l1-parent"),
        default="harness",
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.role == "l1-control-plane":
        return _run_role_l1_control_plane()
    if args.role == "cuda-worker":
        return _run_role_cuda_worker(alloc_mib=args.alloc_mib, device_index=args.device_index)
    if args.role == "mock-l1-parent":
        return _run_role_mock_l1_parent(alloc_mib=args.alloc_mib, device_index=args.device_index)

    report = run_live_probe(alloc_mib=args.alloc_mib, device_index=args.device_index)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        env = report["environment"]
        va = report["verification_a_l1_zero_cuda"]
        vb = report["verification_b_pdh_nvml_telemetry"]
        vc1 = report["verification_c_deterministic_cleanup"]["scenario_1_terminate_job_object"]
        vc2 = report["verification_c_deterministic_cleanup"]["scenario_2_hard_kill_l1_cascade"]
        print(f"Wield POC-3 Probe ({env['gpu_name']}, driver {env['driver_version']}, locale={env['windows_locale']})")
        print(
            f"  [A] L1 Control Plane: RSS={va['idle_rss_mib']} MiB (<{va['rss_limit_mib']}), "
            f"PDH Dedicated={va['pdh_dedicated_mib']} MiB, passed={va['passed']}"
        )
        print(
            f"  [B] CUDA Worker Telemetry: PDH Dedicated={vb['pdh_dedicated_mib']} MiB, "
            f"Shared={vb['pdh_shared_mib']} MiB, NVML Delta=+{vb['nvml_delta_mib']} MiB, passed={vb['passed']}"
        )
        print(
            f"  [C1] TerminateJobObject: total={vc1['total_cleanup_ms']} ms (<1500), "
            f"orphans={vc1['orphan_count']}, passed={vc1['passed']}"
        )
        print(
            f"  [C2] Hard-Kill L1 Cascade: total={vc2['total_cleanup_ms']} ms (<1500), "
            f"orphans={vc2['orphan_count']}, passed={vc2['passed']}"
        )
        print(f"Overall: {'PASS' if report['overall_passed'] else 'FAIL'}")
    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
