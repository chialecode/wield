"""Hardware VRAM telemetry using `nvidia-ml-py` and locale-independent Windows PDH (`PdhAddEnglishCounterW`).

Architecture rules:
- Zero GUI imports and zero CUDA context creation (`torch` / `onnxruntime` / `sherpa_onnx`).
- On Windows, per-process VRAM uses pure `ctypes` `pdh.dll` calling strictly
  `PdhAddEnglishCounterW` (locale-independent on zh-CN Windows, non-admin).
- Gracefully degrades to `nvml-only` (with `lodctr /R` hint) or structured `cpu-only`
  telemetry on machines without NVIDIA GPU, damaged PDH registries, quiet tests, or Linux/macOS.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
import ctypes
from dataclasses import dataclass
from datetime import UTC, datetime
import importlib
import os
import re
import sys
from typing import Any, Literal, Protocol

from wield.sdk.events import GatewayEventKind, VramTelemetryEvent

MIB = 1024 * 1024

DEFAULT_WDDM_MIN_MARGIN_MIB = 1024.0
DEFAULT_WDDM_MARGIN_RATIO = 0.10
DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB = 512.0

PDH_GPU_PROCESS_OBJECT = "GPU Process Memory"
PDH_GPU_ADAPTER_OBJECT = "GPU Adapter Memory"
PDH_METRIC_DEDICATED = "Dedicated Usage"
PDH_METRIC_SHARED = "Shared Usage"

PDH_GPU_PROCESS_DEDICATED_PATH = r"\GPU Process Memory(*)\Dedicated Usage"
PDH_GPU_PROCESS_SHARED_PATH = r"\GPU Process Memory(*)\Shared Usage"

_PDH_INSTANCE_RE = re.compile(
    r"^pid_(?P<pid>\d+)_luid_(?P<luid_high>0x[0-9a-fA-F]+)_(?P<luid_low>0x[0-9a-fA-F]+)_phys_(?P<phys>\d+)"
    r"(?:_[^\s#]+)?(?:#(?P<suffix>\d+))?$"
)


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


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

    def to_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "dedicated_mib": self.dedicated_mib,
            "shared_mib": self.shared_mib,
            "instance_count": self.instance_count,
        }


@dataclass(frozen=True, slots=True)
class GlobalVramReading:
    """Global GPU memory & utilization snapshot (NVML, adapter PDH, or CPU-only fallback)."""

    total_mib: float
    used_mib: float
    free_mib: float
    gpu_name: str = ""
    driver_version: str = ""
    available: bool = True
    backend: str = "nvml"
    gpu_util_percent: int | None = None


@dataclass(frozen=True, slots=True)
class VramBudgetSnapshot:
    """WDDM-aware VRAM headroom budget snapshot."""

    total_vram_mib: float
    external_used_mib: float
    managed_used_mib: float
    wddm_safety_margin_mib: float
    net_available_mib: float

    def to_dict(self) -> dict[str, object]:
        return {
            "total_vram_mib": self.total_vram_mib,
            "external_used_mib": self.external_used_mib,
            "managed_used_mib": self.managed_used_mib,
            "wddm_safety_margin_mib": self.wddm_safety_margin_mib,
            "net_available_mib": self.net_available_mib,
        }


@dataclass(frozen=True, slots=True)
class SysmemOverflowAlert:
    """Alert raised when a process spills beyond the WDDM Shared Usage threshold."""

    pid: int
    dedicated_mib: float
    shared_mib: float
    threshold_mib: float
    severity: Literal["warning", "critical"]

    def to_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "dedicated_mib": self.dedicated_mib,
            "shared_mib": self.shared_mib,
            "threshold_mib": self.threshold_mib,
            "severity": self.severity,
        }


@dataclass(frozen=True, slots=True)
class PdhFallbackEstimate:
    """Fallback telemetry estimate when PDH performance counters are unavailable."""

    degraded: bool
    nvml_free_mib: float
    managed_ledger_mib: float
    estimated_available_mib: float
    remediation_hint: str


@dataclass(frozen=True, slots=True)
class HardwareTelemetrySnapshot:
    """Normalized hardware telemetry snapshot returned by `HardwareTelemetryProvider`."""

    timestamp_utc: str
    available: bool
    backend: str
    gpu_name: str
    driver_version: str
    dedicated_total_mb: int
    dedicated_used_mb: int
    dedicated_free_mb: int
    shared_used_mb: int
    wddm_safety_margin_mb: int
    net_available_mb: int
    degraded_pdh: bool = False
    remediation_hint: str = ""
    process_memory: tuple[ProcessGpuMemory, ...] = ()
    overflow_alerts: tuple[SysmemOverflowAlert, ...] = ()
    gpu_util_percent: int | None = None

    def to_vram_event(self, *, active_slots: Collection[str] = ()) -> VramTelemetryEvent:
        return VramTelemetryEvent(
            timestamp_utc=self.timestamp_utc,
            dedicated_used_mb=self.dedicated_used_mb,
            dedicated_total_mb=self.dedicated_total_mb,
            shared_used_mb=self.shared_used_mb,
            active_slots=tuple(active_slots),
            gpu_util_percent=self.gpu_util_percent,
            event_type=GatewayEventKind.VRAM_UPDATED,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "available": self.available,
            "backend": self.backend,
            "gpu_name": self.gpu_name,
            "driver_version": self.driver_version,
            "gpu_util_percent": self.gpu_util_percent,
            "dedicated_total_mb": self.dedicated_total_mb,
            "dedicated_used_mb": self.dedicated_used_mb,
            "dedicated_free_mb": self.dedicated_free_mb,
            "shared_used_mb": self.shared_used_mb,
            "wddm_safety_margin_mb": self.wddm_safety_margin_mb,
            "net_available_mb": self.net_available_mb,
            "degraded_pdh": self.degraded_pdh,
            "remediation_hint": self.remediation_hint,
            "process_memory": [item.to_dict() for item in self.process_memory],
            "overflow_alerts": [alert.to_dict() for alert in self.overflow_alerts],
        }


def build_pdh_gpu_counter_path(
    metric: Literal["Dedicated Usage", "Shared Usage"],
    *,
    object_name: str = PDH_GPU_PROCESS_OBJECT,
    instance: str = "*",
) -> str:
    """Build a canonical ASCII English Windows PDH counter path for `PdhAddEnglishCounterW`."""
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
    """Parse a Windows PDH `GPU Process Memory` instance string into structured fields."""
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
    acc: dict[int, list[int]] = {}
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
    """Compute WDDM reserved safety margin: `max(1024 MiB, 10% * total_vram_mib)` (0 if total is 0)."""
    if total_vram_mib < 0:
        raise ValueError("total_vram_mib must be non-negative")
    if min_margin_mib < 0 or ratio < 0:
        raise ValueError("margin parameters must be non-negative")
    if total_vram_mib == 0:
        return 0.0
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
    """Detect WDDM Shared Usage (Sysmem Fallback) overflow exceeding `threshold_mib`."""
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


class TelemetryBackend(Protocol):
    """Injectable hardware VRAM telemetry backend used by `VramArbitrator` and gateway routes."""

    def read_global_vram_mib(self) -> GlobalVramReading: ...

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]: ...


if sys.platform == "win32":
    from ctypes import wintypes

    _ERROR_SUCCESS = 0
    _PDH_MORE_DATA = 0x800007D2
    _PDH_CSTATUS_VALID_DATA = 0x00000000
    _PDH_CSTATUS_NEW_DATA = 0x00000001
    _PDH_FMT_LARGE = 0x00000400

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

    def _load_pdh() -> ctypes.WinDLL:
        """Load `pdh.dll` exposing strictly locale-independent `PdhAddEnglishCounterW`."""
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
        """Pure `ctypes` Windows PDH GPU memory reader using strictly `PdhAddEnglishCounterW`."""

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
                    _PDH_FMT_LARGE,
                    ctypes.byref(buf_size),
                    ctypes.byref(item_count),
                    None,
                )
                if status == _ERROR_SUCCESS and item_count.value == 0:
                    return {}
                if status != _PDH_MORE_DATA:
                    raise OSError(f"PdhGetFormattedCounterArrayW size query failed: 0x{status:08X}")
                if buf_size.value == 0:
                    return {}

                raw_buf = ctypes.create_string_buffer(buf_size.value)
                status2 = self._pdh.PdhGetFormattedCounterArrayW(
                    h_counter,
                    _PDH_FMT_LARGE,
                    ctypes.byref(buf_size),
                    ctypes.byref(item_count),
                    ctypes.byref(raw_buf),
                )
                if status2 == _PDH_MORE_DATA:
                    continue
                if status2 != _ERROR_SUCCESS:
                    raise OSError(f"PdhGetFormattedCounterArrayW read failed: 0x{status2:08X}")

                array_type = _PDH_FMT_COUNTERVALUE_ITEM_W * item_count.value
                items = array_type.from_buffer(raw_buf)
                out: dict[str, int] = {}
                for idx in range(item_count.value):
                    item = items[idx]
                    cstatus = int(item.FmtValue.CStatus)
                    if cstatus in {_PDH_CSTATUS_VALID_DATA, _PDH_CSTATUS_NEW_DATA} and item.szName:
                        out[str(item.szName)] = max(0, int(item.FmtValue.largeValue))
                return out
            raise OSError("PdhGetFormattedCounterArrayW exceeded retries due to dynamic buffer growth")

        def snapshot(self, *, target_pid: int | None = None) -> dict[int, ProcessGpuMemory]:
            """Collect a fresh, short-lived snapshot of per-PID GPU Dedicated & Shared memory."""
            h_query = ctypes.c_void_p(0)
            status = self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(h_query))
            if status != _ERROR_SUCCESS:
                raise OSError(f"PdhOpenQueryW failed: 0x{status:08X}")
            try:
                h_dedicated = ctypes.c_void_p(0)
                status = self._pdh.PdhAddEnglishCounterW(
                    h_query,
                    self._dedicated_path,
                    0,
                    ctypes.byref(h_dedicated),
                )
                if status != _ERROR_SUCCESS:
                    raise OSError(f"PdhAddEnglishCounterW(Dedicated Usage) failed: 0x{status:08X}")

                h_shared = ctypes.c_void_p(0)
                status = self._pdh.PdhAddEnglishCounterW(
                    h_query,
                    self._shared_path,
                    0,
                    ctypes.byref(h_shared),
                )
                if status != _ERROR_SUCCESS:
                    raise OSError(f"PdhAddEnglishCounterW(Shared Usage) failed: 0x{status:08X}")

                status = self._pdh.PdhCollectQueryData(h_query)
                if status != _ERROR_SUCCESS:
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


class NvmlGlobalVramReader:
    """Lazy `nvidia-ml-py` global VRAM reader (zero CUDA context, graceful fallback)."""

    def __init__(self, *, device_index: int = 0) -> None:
        self._device_index = device_index
        self._pynvml: Any | None = None
        self._initialized = False

    def _ensure_initialized(self) -> Any | None:
        if self._initialized:
            return self._pynvml
        try:
            mod = importlib.import_module("pynvml")
            mod.nvmlInit()
        except Exception:
            self._pynvml = None
            self._initialized = False
            return None
        self._pynvml = mod
        self._initialized = True
        return mod

    def read(self) -> GlobalVramReading:
        mod = self._ensure_initialized()
        if mod is None:
            return GlobalVramReading(
                total_mib=0.0,
                used_mib=0.0,
                free_mib=0.0,
                available=False,
                backend="cpu-only",
            )
        try:
            handle = mod.nvmlDeviceGetHandleByIndex(self._device_index)
            mem = mod.nvmlDeviceGetMemoryInfo(handle)
            raw_name = mod.nvmlDeviceGetName(handle)
            gpu_name = raw_name.decode("utf-8", errors="replace") if isinstance(raw_name, bytes) else str(raw_name)
            raw_driver = mod.nvmlSystemGetDriverVersion()
            driver = raw_driver.decode("utf-8", errors="replace") if isinstance(raw_driver, bytes) else str(raw_driver)
            gpu_util: int | None = None
            try:
                util = mod.nvmlDeviceGetUtilizationRates(handle)
                gpu_util = max(0, min(100, int(util.gpu)))
            except Exception:
                gpu_util = None
            return GlobalVramReading(
                total_mib=bytes_to_mib(mem.total),
                used_mib=bytes_to_mib(mem.used),
                free_mib=bytes_to_mib(mem.free),
                gpu_name=gpu_name,
                driver_version=driver,
                available=True,
                backend="nvml",
                gpu_util_percent=gpu_util,
            )
        except Exception:
            return GlobalVramReading(
                total_mib=0.0,
                used_mib=0.0,
                free_mib=0.0,
                available=False,
                backend="cpu-only",
            )

    def close(self) -> None:
        if self._initialized and self._pynvml is not None:
            try:
                self._pynvml.nvmlShutdown()
            except Exception:
                pass
            finally:
                self._initialized = False


class _ProcessVramReader(Protocol):
    def snapshot(self, *, target_pid: int | None = None) -> dict[int, ProcessGpuMemory]: ...


class _GlobalVramReader(Protocol):
    def read(self) -> GlobalVramReading: ...


class HardwareTelemetryProvider:
    """Unified L1 hardware VRAM telemetry provider combining `nvidia-ml-py` and Windows PDH.

    - Gracefully returns structured `cpu-only` telemetry on machines without NVIDIA GPU,
      Linux/macOS CI, or quiet tests (`WIELD_QUIET=1` unless `enable_native_probes=True`).
    - Supports dependency injection of `global_reader` and `pdh_reader` for 100% offline tests.
    """

    def __init__(
        self,
        *,
        device_index: int = 0,
        enable_native_probes: bool | None = None,
        global_reader: _GlobalVramReader | None = None,
        pdh_reader: _ProcessVramReader | None = None,
        wddm_min_margin_mib: float = DEFAULT_WDDM_MIN_MARGIN_MIB,
        wddm_margin_ratio: float = DEFAULT_WDDM_MARGIN_RATIO,
        sysmem_overflow_threshold_mib: float = DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB,
    ) -> None:
        self._device_index = device_index
        self._enable_native_probes = (
            enable_native_probes if enable_native_probes is not None else (os.environ.get("WIELD_QUIET") != "1")
        )
        self._global_reader: _GlobalVramReader | None = global_reader
        self._pdh_reader: _ProcessVramReader | None = pdh_reader
        self._owns_nvml = False
        self._pdh_failed = False
        self._pdh_error = ""
        self._wddm_min_margin_mib = wddm_min_margin_mib
        self._wddm_margin_ratio = wddm_margin_ratio
        self._sysmem_threshold_mib = sysmem_overflow_threshold_mib

    def _get_global_reader(self) -> _GlobalVramReader | None:
        if self._global_reader is not None:
            return self._global_reader
        if not self._enable_native_probes or sys.platform != "win32":
            return None
        self._global_reader = NvmlGlobalVramReader(device_index=self._device_index)
        self._owns_nvml = True
        return self._global_reader

    def _get_pdh_reader(self) -> _ProcessVramReader | None:
        if self._pdh_reader is not None:
            return self._pdh_reader
        if not self._enable_native_probes or sys.platform != "win32":
            return None
        try:
            self._pdh_reader = WindowsPdhGpuTelemetry()
        except Exception as exc:
            self._pdh_failed = True
            self._pdh_error = str(exc)
            return None
        return self._pdh_reader

    def read_global_vram_mib(self) -> GlobalVramReading:
        reader = self._get_global_reader()
        if reader is None:
            return GlobalVramReading(
                total_mib=0.0,
                used_mib=0.0,
                free_mib=0.0,
                available=False,
                backend="cpu-only",
            )
        return reader.read()

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
        pid_set = {int(pid) for pid in pids if int(pid) > 0}
        if not pid_set:
            return {}
        reader = self._get_pdh_reader()
        if reader is None:
            return {}
        try:
            snap = reader.snapshot()
            self._pdh_failed = False
            self._pdh_error = ""
        except Exception as exc:
            self._pdh_failed = True
            self._pdh_error = str(exc)
            return {}
        return {pid: snap[pid] for pid in pid_set if pid in snap}

    def sample(
        self,
        *,
        managed_pids: Collection[int] = (),
        managed_ledger_mib: float = 0.0,
    ) -> HardwareTelemetrySnapshot:
        """Collect a complete structured hardware VRAM snapshot with fallback & overflow checks."""
        global_reading = self.read_global_vram_mib()
        pdh_map: Mapping[int, ProcessGpuMemory] = {}
        degraded_pdh = False
        remediation_hint = ""

        pdh_reader = self._get_pdh_reader()
        if pdh_reader is not None:
            try:
                all_proc = pdh_reader.snapshot()
                self._pdh_failed = False
                self._pdh_error = ""
                if managed_pids:
                    pid_set = {int(p) for p in managed_pids if int(p) > 0}
                    pdh_map = {pid: all_proc[pid] for pid in sorted(pid_set) if pid in all_proc}
                else:
                    pdh_map = all_proc
            except Exception as exc:
                self._pdh_failed = True
                self._pdh_error = str(exc)
                degraded_pdh = True
        elif self._pdh_failed:
            degraded_pdh = True

        if degraded_pdh and global_reading.available:
            fallback = build_pdh_fallback_estimate(
                global_reading,
                managed_ledger_mib,
                min_margin_mib=self._wddm_min_margin_mib,
                ratio=self._wddm_margin_ratio,
            )
            remediation_hint = fallback.remediation_hint

        managed_used_mib = managed_ledger_mib
        if managed_pids and pdh_map:
            measured_managed = sum(pm.dedicated_mib for pm in pdh_map.values())
            if measured_managed > 0:
                managed_used_mib = measured_managed

        external_used_mib = max(0.0, round(global_reading.used_mib - managed_used_mib, 2))
        budget = evaluate_vram_budget(
            total_vram_mib=global_reading.total_mib,
            external_used_mib=external_used_mib,
            managed_used_mib=managed_used_mib,
            min_margin_mib=self._wddm_min_margin_mib,
            ratio=self._wddm_margin_ratio,
        )
        alerts = tuple(
            detect_sysmem_overflow(
                pdh_map,
                managed_pids=managed_pids if managed_pids else None,
                threshold_mib=self._sysmem_threshold_mib,
            )
        )
        shared_used_mib = round(sum(pm.shared_mib for pm in pdh_map.values()), 2)

        if global_reading.available and pdh_reader is not None and not degraded_pdh:
            backend = "nvml+pdh"
        elif global_reading.available:
            backend = "nvml-only"
        elif pdh_reader is not None and not degraded_pdh and pdh_map:
            backend = "pdh-only"
        else:
            backend = "cpu-only"

        return HardwareTelemetrySnapshot(
            timestamp_utc=utc_now_iso(),
            available=global_reading.available,
            backend=backend,
            gpu_name=global_reading.gpu_name,
            driver_version=global_reading.driver_version,
            dedicated_total_mb=int(round(global_reading.total_mib)),
            dedicated_used_mb=int(round(global_reading.used_mib)),
            dedicated_free_mb=int(round(global_reading.free_mib)),
            shared_used_mb=int(round(shared_used_mib)),
            wddm_safety_margin_mb=int(round(budget.wddm_safety_margin_mib)),
            net_available_mb=int(round(budget.net_available_mib)),
            degraded_pdh=degraded_pdh,
            remediation_hint=remediation_hint,
            process_memory=tuple(pdh_map.values()),
            overflow_alerts=alerts,
            gpu_util_percent=global_reading.gpu_util_percent,
        )

    def close(self) -> None:
        if self._owns_nvml and isinstance(self._global_reader, NvmlGlobalVramReader):
            self._global_reader.close()
