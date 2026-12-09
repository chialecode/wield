"""L1 offline Mandarin ASR job queue, Per-Slot worker runner, and SSE event emitter."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
import time
from typing import Protocol
import uuid

from wield.gateway.config import GatewayConfig, RuntimeConfigOverrides, read_runtime_config_overrides
from wield.gateway.env_manager import ComponentEnvManager
from wield.gateway.events_sse import GatewayEventBus
from wield.gateway.telemetry import utc_now_iso
from wield.gateway.vram_arbitrator import (
    ArbitratorSlotState,
    InsufficientVramError,
    ManagedSlotProcess,
    PerSlotJobManager,
    SlotPriority,
    VramArbitrator,
    spawn_slot_process,
)
from wield.gateway.workers import ASR_WORKER_SCRIPT
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobProgressEvent,
    AsrJobStartedEvent,
    AsrSegmentReadyEvent,
    GatewayEventKind,
)
from wield.sdk.gateway_types import CapabilitySlot, SlotResidency
from wield.sdk.media_types import (
    AsrEngineKind,
    AsrJobProgress,
    AsrJobRequest,
    TranscriptSegment,
    TranscriptStatus,
)

logger = logging.getLogger("wield.gateway.asr")

DEFAULT_MODEL_ID_BY_ENGINE: Mapping[AsrEngineKind, str] = {
    AsrEngineKind.SENSEVOICE: "sensevoice-small-int8",
    AsrEngineKind.PARAFORMER: "paraformer-zh-int8",
    AsrEngineKind.FIRERED_ASR2_CTC: "firered-asr2-ctc-int8",
    AsrEngineKind.FIRERED_ASR2_AED: "firered-asr2-aed-int8",
    AsrEngineKind.FUNASR_NANO: "funasr-nano-int8",
    AsrEngineKind.QWEN3_ASR: "qwen3-asr-0.6b-int8",
    AsrEngineKind.QWEN3_ASR_TORCH: "qwen3-asr-1.7b-hf",
    AsrEngineKind.WHISPER: "whisper-large-v3-turbo-int8",
    AsrEngineKind.WHISPER_TORCH: "anime-whisper-hf",
    AsrEngineKind.TRANSDUCER: "",
    AsrEngineKind.COHERE_TRANSCRIBE: "",
}

DEFAULT_FORCED_ALIGNER_MODEL_ID = "qwen3-forced-aligner-0.6b-hf"
QWEN3_TORCH_ENV_NAME = "asr-torch-cuda"
QWEN3_TORCH_VRAM_NO_ALIGNER_MIB = 5120.0
QWEN3_TORCH_VRAM_WITH_ALIGNER_MIB = 7168.0
QWEN3_TORCH_BASE_MIN_AVAIL_MIB = 5200.0
QWEN3_TORCH_ALIGNER_MIN_AVAIL_MIB = 7200.0
WHISPER_TORCH_VRAM_MIB = 3072.0
DEFAULT_ASR_LINE_TIMEOUT_SEC = 90.0
TORCH_ASR_LINE_TIMEOUT_SEC = 180.0
QWEN3_TORCH_LOAD_TIMEOUT_SEC = 120.0
VRAM_SETTLE_WINDOW_SEC = 5.0
VRAM_SETTLE_MAX_WAIT_SEC = 3.5
VRAM_SETTLE_POLL_SEC = 0.25
MAX_ASR_PROMPT_CHARS = 4096
PROMPT_CAPABLE_ASR_ENGINES: frozenset[AsrEngineKind] = frozenset({AsrEngineKind.QWEN3_ASR_TORCH})
_TORCH_CUDA_ASR_ENGINES: frozenset[AsrEngineKind] = frozenset(
    {
        AsrEngineKind.QWEN3_ASR_TORCH,
        AsrEngineKind.WHISPER_TORCH,
    }
)
_MAX_LOGGED_STDERR_CHARS = 4000
_ASR_WORKER_OFFLINE_ENV: Mapping[str, str] = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "USE_KERNELS": "0",
    "TQDM_DISABLE": "1",
    "HF_HUB_DISABLE_PROGRESS_BARS": "1",
}

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TQDM_LINE_RE = re.compile(
    r"(?:^\s*(?:Loading weights|Fetching\s+\d+\s+files?|Downloading|Map|Generating)\b.*\d+%\s*\|"
    r"|\|\s*[\d.]+[kMGTPE]?/[\d.]+[kMGTPE]?\s*\[.*(?:it/s|s/it|B/s)\])"
)


def summarize_worker_stderr(raw_stderr: str, *, max_chars: int = 240) -> str:
    """Extract a concise single-line diagnostic from worker stderr, stripping ANSI and tqdm bars."""
    if not raw_stderr:
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_stderr).replace("\r\n", "\n")
    meaningful: list[str] = []
    for raw_line in cleaned.split("\n"):
        # Carriage-return progress bars overwrite the same line; keep only the final segment.
        parts = [p.strip() for p in raw_line.split("\r") if p.strip()]
        if not parts:
            continue
        candidate = parts[-1]
        if _TQDM_LINE_RE.search(candidate):
            continue
        if candidate.startswith("Loading weights:") and "%|" in candidate:
            continue
        meaningful.append(candidate)
    if not meaningful:
        return ""
    summary = " ".join(meaningful[-1].split())
    if len(summary) > max_chars:
        summary = summary[: max(1, max_chars - 1)].rstrip() + "…"
    return summary


def normalize_asr_prompt(raw: str | None) -> str:
    """Normalize an optional ASR hotword/context prompt (stripped, NUL-free, bounded <= 4096 chars)."""
    if raw is None:
        return ""
    if "\x00" in raw:
        raise ValueError("ASR prompt must not contain NUL bytes")
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) > MAX_ASR_PROMPT_CHARS:
        cleaned = cleaned[:MAX_ASR_PROMPT_CHARS].strip()
    return cleaned


def _is_hf_safetensors_dir(directory: Path) -> bool:
    """Return True iff `directory` contains a Transformers safetensors checkpoint (`config.json` + `*.safetensors`)."""
    if not directory.is_dir():
        return False
    if not (directory / "config.json").is_file():
        return False
    return any(p.is_file() for p in directory.glob("*.safetensors"))


@dataclass(frozen=True, slots=True)
class AsrWorkerLaunchPlan:
    """Resolved worker command, isolated env, VRAM estimate, and optional aligner downgrade note."""

    argv: tuple[str, ...]
    env: Mapping[str, str]
    env_name: str
    estimated_vram_mib: float
    aligner_dir: Path | None = None
    aligner_skipped_reason: str = ""
    startup_timeout_sec: float = DEFAULT_ASR_LINE_TIMEOUT_SEC


def _sanitize_hf_repo_for_dir(repo_id: str) -> str:
    cleaned = repo_id.strip().strip("/")
    owner, sep, repo = cleaned.partition("/")
    if not sep:
        return _SAFE_SLUG_RE.sub("-", cleaned).strip(".-")
    safe_owner = _SAFE_SLUG_RE.sub("-", owner).strip(".-")
    safe_repo = _SAFE_SLUG_RE.sub("-", repo).strip(".-")
    if not safe_owner or not safe_repo:
        raise ValueError(f"Unsafe Hugging Face model identifier: {repo_id!r}")
    return f"{safe_owner}--{safe_repo}"


def _resolve_relative_under_models(models_root: Path, raw_rel: str) -> Path:
    cleaned = raw_rel.replace("\\", "/").strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError(f"Invalid custom ASR relative_target: {raw_rel!r}")
    rel = PurePosixPath(cleaned)
    if rel.is_absolute() or any(part in ("", ".", "..") or ":" in part for part in rel.parts):
        raise ValueError(f"Unsafe custom ASR relative_target: {raw_rel!r}")
    parts = rel.parts[1:] if rel.parts[0] == "models" else rel.parts
    if not parts:
        raise ValueError(f"Empty custom ASR relative_target: {raw_rel!r}")
    base = models_root.resolve()
    candidate = base.joinpath(*parts).resolve()
    if not candidate.is_relative_to(base):
        raise ValueError(f"Custom ASR relative_target escapes models root: {raw_rel!r}")
    return candidate


class AsrJobCancelledError(RuntimeError):
    """Raised internally when an active ASR worker is cancelled or panic-evicted."""


@dataclass(frozen=True, slots=True)
class AsrWorkerRunResult:
    """Final completion summary produced by an `AsrWorkerRunner`."""

    segment_count: int
    duration_ms: int


class AsrWorkerRunner(Protocol):
    """Pluggable runner executing an ASR request and streaming incremental segments."""

    async def run(
        self,
        request: AsrJobRequest,
        *,
        cancel_event: asyncio.Event,
        on_segment: Callable[[TranscriptSegment, int, int, float], None],
        on_progress: Callable[[int, int, float], None],
    ) -> AsrWorkerRunResult: ...


def parse_worker_ndjson_line(line: str) -> dict[str, object] | None:
    """Parse a single NDJSON line emitted by `workers/asr_worker.py`."""
    stripped = line.strip()
    if not stripped:
        return None
    raw = json.loads(stripped)
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object from ASR worker, got {type(raw).__name__}")
    return {str(k): v for k, v in raw.items()}


def _coerce_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value)
    return default


def _coerce_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return default


class SubprocessAsrWorkerRunner:
    """Runs `workers/asr_worker.py` inside isolated `envs/asr-*` and a Per-Slot Job Object."""

    def __init__(
        self,
        *,
        config: GatewayConfig,
        vram_arbitrator: VramArbitrator,
        env_manager: ComponentEnvManager,
        worker_script: Path | None = None,
        env_name: str = "asr-cpu",
        python_override: Path | None = None,
        vad_model_override: Path | None = None,
        model_dir_override: Path | None = None,
        ffmpeg_override: Path | None = None,
        line_timeout_sec: float = DEFAULT_ASR_LINE_TIMEOUT_SEC,
        torch_line_timeout_sec: float | None = None,
        qwen3_load_timeout_sec: float = QWEN3_TORCH_LOAD_TIMEOUT_SEC,
        vram_settle_max_wait_sec: float = VRAM_SETTLE_MAX_WAIT_SEC,
        vram_settle_poll_sec: float = VRAM_SETTLE_POLL_SEC,
    ) -> None:
        self._config = config
        self._arbitrator = vram_arbitrator
        self._env_manager = env_manager
        self._worker_script = worker_script if worker_script is not None else ASR_WORKER_SCRIPT
        self._env_name = env_name
        self._python_override = python_override
        self._vad_model_override = vad_model_override
        self._model_dir_override = model_dir_override
        self._ffmpeg_override = ffmpeg_override
        self._line_timeout_sec = float(line_timeout_sec)
        self._custom_line_timeout = float(line_timeout_sec) != DEFAULT_ASR_LINE_TIMEOUT_SEC
        self._explicit_torch_line_timeout = torch_line_timeout_sec is not None
        self._torch_line_timeout_sec = (
            float(torch_line_timeout_sec) if torch_line_timeout_sec is not None else TORCH_ASR_LINE_TIMEOUT_SEC
        )
        self._qwen3_load_timeout_sec = float(qwen3_load_timeout_sec)
        self._vram_settle_max_wait_sec = max(0.0, float(vram_settle_max_wait_sec))
        self._vram_settle_poll_sec = max(0.01, float(vram_settle_poll_sec))
        self._last_cuda_release_monotonic: float = 0.0

    def effective_startup_timeout_sec(self, request: AsrJobRequest) -> float:
        """Return initial worker model-load timeout (`120s` default for PyTorch CUDA ASR engines)."""
        if request.engine in _TORCH_CUDA_ASR_ENGINES:
            return max(self._line_timeout_sec, self._qwen3_load_timeout_sec)
        return self._line_timeout_sec

    def effective_line_timeout_sec(self, request: AsrJobRequest) -> float:
        """Return streaming inference inactivity timeout (`180s` default for Torch CUDA, `90s` CPU)."""
        if request.engine in _TORCH_CUDA_ASR_ENGINES:
            if self._explicit_torch_line_timeout:
                return self._torch_line_timeout_sec
            if self._custom_line_timeout:
                return self._line_timeout_sec
            return max(self._line_timeout_sec, self._torch_line_timeout_sec)
        return self._line_timeout_sec

    def _load_runtime_overrides(self) -> RuntimeConfigOverrides:
        return read_runtime_config_overrides(self._config.config_file)

    def _resolve_ffmpeg(self, overrides: RuntimeConfigOverrides | None = None) -> Path:
        if self._ffmpeg_override is not None:
            return self._ffmpeg_override
        if self._config.ffmpeg_path is not None:
            return self._config.ffmpeg_path
        effective_overrides = overrides if overrides is not None else self._load_runtime_overrides()
        if effective_overrides.ffmpeg_path is not None and effective_overrides.ffmpeg_path.is_file():
            return effective_overrides.ffmpeg_path
        bin_dir = self._config.bin_dir or (self._config.data_dir / "bin" if self._config.data_dir else None)
        if bin_dir is not None:
            for rel in ("ffmpeg/ffmpeg.exe", "ffmpeg/ffmpeg", "ffmpeg.exe", "ffmpeg"):
                candidate = bin_dir / rel
                if candidate.is_file():
                    return candidate
        found = shutil.which("ffmpeg")
        if found:
            return Path(found)
        raise FileNotFoundError("ffmpeg executable not found; install FFmpeg via Model Hub or configure tool_paths.")

    def _resolve_models_root(self, overrides: RuntimeConfigOverrides | None = None) -> Path:
        effective_overrides = overrides if overrides is not None else self._load_runtime_overrides()
        if effective_overrides.models_dir is not None:
            return effective_overrides.models_dir
        if self._config.models_dir is not None:
            return self._config.models_dir
        if self._config.data_dir is not None:
            return self._config.data_dir / "models"
        return Path(".local") / self._config.channel / "models"

    def _resolve_vad_model(self, overrides: RuntimeConfigOverrides | None = None) -> Path:
        if self._vad_model_override is not None:
            return self._vad_model_override
        vad_dir = self._resolve_models_root(overrides) / "vad"
        for name in ("silero_vad_v5.onnx", "silero_vad.onnx"):
            candidate = vad_dir / name
            if candidate.is_file():
                return candidate
        return vad_dir

    def _resolve_named_asr_dir(
        self,
        model_id: str,
        overrides: RuntimeConfigOverrides,
    ) -> Path:
        models_root = self._resolve_models_root(overrides)
        cleaned_id = model_id.strip()
        if not cleaned_id or "\x00" in cleaned_id or ".." in cleaned_id or ":" in cleaned_id:
            raise ValueError(f"Unsafe or empty ASR model_id: {cleaned_id!r}")

        custom_rel = overrides.custom_asr_targets.get(cleaned_id)
        if custom_rel:
            return _resolve_relative_under_models(models_root, custom_rel)

        asr_root = (models_root / "asr").resolve()
        hf_root = (asr_root / "hf").resolve()

        normalized_id = cleaned_id.replace("\\", "/").strip("/")
        if normalized_id.startswith("hf/"):
            hf_tail = normalized_id[len("hf/") :]
            if not hf_tail or "/" in hf_tail:
                hf_tail = _sanitize_hf_repo_for_dir(hf_tail)
            candidate_hf = (hf_root / hf_tail).resolve()
            if not candidate_hf.is_relative_to(hf_root):
                raise ValueError(f"Unsafe HF model_id: {cleaned_id!r}")
            return candidate_hf

        if "/" not in normalized_id:
            direct = (asr_root / normalized_id).resolve()
            if not direct.is_relative_to(asr_root):
                raise ValueError(f"Unsafe ASR model_id: {cleaned_id!r}")
            if direct.is_dir():
                return direct
            hf_direct = (hf_root / normalized_id).resolve()
            if hf_direct.is_relative_to(hf_root) and hf_direct.is_dir():
                return hf_direct
            return direct

        # Direct Hugging Face `owner/repo` slug -> `models/asr/hf/<owner>--<repo>`.
        slug = _sanitize_hf_repo_for_dir(normalized_id)
        hf_slug_dir = (hf_root / slug).resolve()
        if not hf_slug_dir.is_relative_to(hf_root):
            raise ValueError(f"Unsafe HF model_id: {cleaned_id!r}")
        return hf_slug_dir

    def _resolve_model_dir(self, request: AsrJobRequest, overrides: RuntimeConfigOverrides | None = None) -> Path:
        if self._model_dir_override is not None:
            return self._model_dir_override
        effective_overrides = overrides if overrides is not None else self._load_runtime_overrides()
        model_id = request.model_id.strip() or DEFAULT_MODEL_ID_BY_ENGINE.get(request.engine, "sensevoice-small-int8")
        return self._resolve_named_asr_dir(model_id, effective_overrides)

    def _resolve_env_name(self, request: AsrJobRequest) -> str:
        if request.engine in _TORCH_CUDA_ASR_ENGINES:
            return QWEN3_TORCH_ENV_NAME
        return self._env_name

    def _resolve_aligner_dir(
        self,
        request: AsrJobRequest,
        overrides: RuntimeConfigOverrides,
    ) -> Path | None:
        if request.engine != AsrEngineKind.QWEN3_ASR_TORCH:
            return None
        config_enabled = overrides.use_forced_aligner if overrides.use_forced_aligner is not None else True
        if not (request.use_forced_aligner and config_enabled):
            return None
        aligner_id = request.aligner_model_id.strip() or DEFAULT_FORCED_ALIGNER_MODEL_ID
        candidate = self._resolve_named_asr_dir(aligner_id, overrides)
        if _is_hf_safetensors_dir(candidate):
            return candidate
        return None

    def plan_worker_launch(self, request: AsrJobRequest) -> AsrWorkerLaunchPlan:
        """Resolve isolated env, optional forced aligner, VRAM reservation, and worker argv."""
        overrides = self._load_runtime_overrides()
        ffmpeg_path = self._resolve_ffmpeg(overrides)
        model_dir = self._resolve_model_dir(request, overrides)
        model_id = request.model_id or DEFAULT_MODEL_ID_BY_ENGINE.get(request.engine, "sensevoice-small-int8")
        num_threads = (
            overrides.asr_num_threads if overrides.asr_num_threads is not None else self._config.asr_num_threads
        )
        env_name = self._resolve_env_name(request)

        aligner_dir: Path | None = None
        aligner_skipped_reason = ""
        estimated_vram_mib = self._config.asr_slot_vram_estimate_mib

        if request.engine == AsrEngineKind.QWEN3_ASR_TORCH:
            aligner_dir = self._resolve_aligner_dir(request, overrides)
            vram_status = self._arbitrator.status_snapshot()
            gpu_available = vram_status.telemetry.available and vram_status.budget.total_vram_mib > 0.0
            if gpu_available:
                evictable_mib = sum(
                    slot.estimated_vram_mib
                    for slot in vram_status.slots
                    if (
                        slot.state == ArbitratorSlotState.IDLE
                        and slot.active_leases == 0
                        and slot.residency != SlotResidency.PINNED
                    )
                )
                available_vram_mb = vram_status.budget.net_available_mib + evictable_mib
                if aligner_dir is not None:
                    if QWEN3_TORCH_BASE_MIN_AVAIL_MIB <= available_vram_mb < QWEN3_TORCH_ALIGNER_MIN_AVAIL_MIB:
                        aligner_skipped_reason = (
                            f"Skipping Qwen3-ForcedAligner: available VRAM {available_vram_mb:.1f} MiB is between "
                            f"{QWEN3_TORCH_BASE_MIN_AVAIL_MIB:.0f} and {QWEN3_TORCH_ALIGNER_MIN_AVAIL_MIB:.0f} MiB; "
                            f"reserving {QWEN3_TORCH_VRAM_NO_ALIGNER_MIB:.0f} MiB for Qwen3-ASR-1.7B only."
                        )
                        logger.info("%s", aligner_skipped_reason)
                        aligner_dir = None
                        estimated_vram_mib = QWEN3_TORCH_VRAM_NO_ALIGNER_MIB
                    else:
                        estimated_vram_mib = QWEN3_TORCH_VRAM_WITH_ALIGNER_MIB
                else:
                    estimated_vram_mib = QWEN3_TORCH_VRAM_NO_ALIGNER_MIB
            else:
                # CPU-only or quiet headless environment without GPU telemetry: reserve 0 VRAM.
                estimated_vram_mib = 0.0
        elif request.engine == AsrEngineKind.WHISPER_TORCH:
            vram_status = self._arbitrator.status_snapshot()
            gpu_available = vram_status.telemetry.available and vram_status.budget.total_vram_mib > 0.0
            estimated_vram_mib = WHISPER_TORCH_VRAM_MIB if gpu_available else 0.0

        worker_args: list[str] = [
            "--media",
            request.media_path,
            "--ffmpeg",
            str(ffmpeg_path),
            "--model-dir",
            str(model_dir),
            "--engine",
            request.engine.value,
            "--model-id",
            model_id,
            "--language",
            request.language or "zh",
            "--num-threads",
            str(num_threads),
        ]
        if request.engine in _TORCH_CUDA_ASR_ENGINES:
            worker_args.extend(["--device", "auto"])
            if request.engine == AsrEngineKind.QWEN3_ASR_TORCH and aligner_dir is not None:
                worker_args.extend(["--aligner-dir", str(aligner_dir)])
        cleaned_prompt = normalize_asr_prompt(request.prompt)
        if cleaned_prompt:
            if request.engine in PROMPT_CAPABLE_ASR_ENGINES:
                # Use inline `=` so leading-dash / Markdown-bullet prompts never confuse argparse.
                worker_args.append(f"--prompt={cleaned_prompt}")
            elif request.engine == AsrEngineKind.WHISPER_TORCH:
                logger.info(
                    "Skipping user ASR prompt for whisper_torch (job_id=%s, model_id=%s) "
                    "to prevent anime-whisper hallucination degradation.",
                    request.job_id,
                    model_id,
                )
            else:
                logger.info(
                    "Skipping user ASR prompt for engine=%s (job_id=%s, model_id=%s): "
                    "engine does not support context prompts.",
                    request.engine.value,
                    request.job_id,
                    model_id,
                )
        if request.vad_enabled:
            worker_args.extend(["--vad-model", str(self._resolve_vad_model(overrides))])
        else:
            worker_args.append("--no-vad")

        argv, env = self._env_manager.build_worker_command(
            env_name,
            self._worker_script,
            worker_args,
            python_override=self._python_override,
            extra_env=_ASR_WORKER_OFFLINE_ENV,
        )
        if self._python_override is None and not Path(argv[0]).is_file():
            missing_asset = "asr-env-torch-cuda" if env_name == QWEN3_TORCH_ENV_NAME else "asr-env-cpu"
            raise FileNotFoundError(
                f"Isolated ASR runtime environment not installed ({argv[0]}); "
                f"install '{missing_asset}' in Model Hub before running offline transcription."
            )
        return AsrWorkerLaunchPlan(
            argv=tuple(argv),
            env=env,
            env_name=env_name,
            estimated_vram_mib=estimated_vram_mib,
            aligner_dir=aligner_dir,
            aligner_skipped_reason=aligner_skipped_reason,
            startup_timeout_sec=self.effective_startup_timeout_sec(request),
        )

    def build_command(self, request: AsrJobRequest) -> tuple[list[str], dict[str, str]]:
        """Build isolated `python -I -X utf8 asr_worker.py ...` command and sanitized env."""
        plan = self.plan_worker_launch(request)
        return list(plan.argv), dict(plan.env)

    async def run(
        self,
        request: AsrJobRequest,
        *,
        cancel_event: asyncio.Event,
        on_segment: Callable[[TranscriptSegment, int, int, float], None],
        on_progress: Callable[[int, int, float], None],
    ) -> AsrWorkerRunResult:
        model_id = request.model_id or DEFAULT_MODEL_ID_BY_ENGINE.get(request.engine, "sensevoice-small-int8")
        proc_holder: list[ManagedSlotProcess] = []
        loop = asyncio.get_running_loop()

        def _within_cuda_release_window() -> bool:
            return (
                self._last_cuda_release_monotonic > 0.0
                and (time.monotonic() - self._last_cuda_release_monotonic) <= VRAM_SETTLE_WINDOW_SEC
            )

        async def _wait_settle_slice(deadline: float) -> None:
            if cancel_event.is_set():
                raise AsrJobCancelledError("ASR job cancelled while waiting for VRAM reclamation")
            sleep_for = min(self._vram_settle_poll_sec, max(0.01, deadline - time.monotonic()))
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=sleep_for)
            except TimeoutError:
                return
            raise AsrJobCancelledError("ASR job cancelled while waiting for VRAM reclamation")

        settle_deadline = time.monotonic() + self._vram_settle_max_wait_sec
        while True:
            if cancel_event.is_set():
                raise AsrJobCancelledError("ASR job cancelled before launch")
            plan = self.plan_worker_launch(request)
            # If a recent CUDA worker exit caused a transient aligner downgrade, let WDDM finish reclaiming VRAM
            # before locking into a no-aligner launch plan.
            if (
                plan.aligner_skipped_reason
                and plan.estimated_vram_mib > 0.0
                and _within_cuda_release_window()
                and time.monotonic() < settle_deadline
            ):
                await _wait_settle_slice(settle_deadline)
                continue

            argv = list(plan.argv)
            env = dict(plan.env)
            proc_holder.clear()

            def _spawn(slot_id: str, _argv: list[str] = argv, _env: dict[str, str] = env) -> int:
                job_backend = self._arbitrator.job_backend
                if isinstance(job_backend, PerSlotJobManager):
                    proc = job_backend.spawn_process_in_slot(slot_id, _argv, env=_env)
                else:
                    proc = spawn_slot_process(_argv, env=_env)
                proc_holder.append(proc)
                return proc.pid

            try:
                acquire = self._arbitrator.acquire_slot(
                    model_id=f"{request.engine.value}:{model_id}",
                    estimated_vram_mib=plan.estimated_vram_mib,
                    capability=CapabilitySlot.ASR_BATCH,
                    priority=SlotPriority.P2_BATCH_MEDIA,
                    residency=SlotResidency.JIT_TTL,
                    allow_reuse=False,
                    spawn_fn=_spawn,
                )
                break
            except InsufficientVramError:
                if cancel_event.is_set():
                    raise AsrJobCancelledError("ASR job cancelled while waiting for VRAM reclamation") from None
                recently_released_cuda = plan.estimated_vram_mib > 0.0 and _within_cuda_release_window()
                if not recently_released_cuda or time.monotonic() >= settle_deadline:
                    raise
                # Windows WDDM asynchronously reclaims VRAM for ~150-500ms after a CUDA worker exits.
                await _wait_settle_slice(settle_deadline)

        logger.info(
            "Launching ASR worker (job_id=%s, engine=%s, model_id=%s, env=%s, "
            "vram_reservation_mib=%.1f, aligner=%s, startup_timeout_s=%.1f)",
            request.job_id,
            request.engine.value,
            model_id,
            plan.env_name,
            plan.estimated_vram_mib,
            "on" if plan.aligner_dir is not None else "off",
            plan.startup_timeout_sec,
        )

        slot_id = acquire.slot.slot_id
        proc = proc_holder[0]
        stop_flag = threading.Event()
        stream_line_timeout = self.effective_line_timeout_sec(request)

        def _cancel_watcher() -> None:
            stop_flag.set()
            self._arbitrator.evict_slot(slot_id)
            proc.terminate_job(1)

        cancel_task: asyncio.Task[None] | None = None

        async def _watch_cancel() -> None:
            await cancel_event.wait()
            _cancel_watcher()

        def _read_stream() -> AsrWorkerRunResult:
            segment_count = 0
            duration_ms = 0
            worker_error: str | None = None
            seen_first_segment = False
            last_activity = time.monotonic()

            while not stop_flag.is_set():
                active_timeout = plan.startup_timeout_sec if not seen_first_segment else stream_line_timeout
                poll_slice = max(0.05, min(0.25, active_timeout))
                try:
                    line = proc.read_stdout_line(timeout_sec=poll_slice)
                except TimeoutError:
                    if proc.is_exited():
                        break
                    elapsed_idle = time.monotonic() - last_activity
                    if active_timeout > 0.0 and elapsed_idle >= active_timeout:
                        proc.terminate_job(1)
                        with contextlib.suppress(Exception):
                            proc.wait(timeout_sec=3.0)
                        stderr_tail = proc.drain_stderr().strip()[-_MAX_LOGGED_STDERR_CHARS:]
                        stderr_summary = summarize_worker_stderr(stderr_tail)
                        timeout_msg = (
                            f"ASR 识别进程超时（{elapsed_idle:.0f}s 无输出，上限 {active_timeout:.0f}s，"
                            f"engine={request.engine.value}, model_id={model_id}）"
                        )
                        logger.error(
                            "ASR worker timeout (job_id=%s, engine=%s, model_id=%s, env=%s): %s%s",
                            request.job_id,
                            request.engine.value,
                            model_id,
                            plan.env_name,
                            timeout_msg,
                            f" | stderr: {stderr_tail}" if stderr_tail else "",
                        )
                        raise TimeoutError(
                            f"{timeout_msg}：{stderr_summary}" if stderr_summary else timeout_msg
                        ) from None
                    continue
                if line is None:
                    break
                last_activity = time.monotonic()
                msg = parse_worker_ndjson_line(line)
                if msg is None:
                    continue
                msg_type = str(msg.get("type", ""))
                if msg_type == "segment":
                    raw_seg = msg.get("segment")
                    if isinstance(raw_seg, Mapping):
                        seen_first_segment = True
                        segment = TranscriptSegment.from_dict(raw_seg)
                        processed_ms = _coerce_int(msg.get("processed_ms"), segment.end_ms)
                        total_ms = _coerce_int(msg.get("total_ms"), 0)
                        ratio = _coerce_float(msg.get("progress_ratio"), 0.0)
                        segment_count += 1
                        duration_ms = max(duration_ms, segment.end_ms, processed_ms)
                        loop.call_soon_threadsafe(on_segment, segment, processed_ms, total_ms, ratio)
                elif msg_type == "progress":
                    processed_ms = _coerce_int(msg.get("processed_ms"), 0)
                    total_ms = _coerce_int(msg.get("total_ms"), 0)
                    ratio = _coerce_float(msg.get("progress_ratio"), 0.0)
                    duration_ms = max(duration_ms, processed_ms)
                    loop.call_soon_threadsafe(on_progress, processed_ms, total_ms, ratio)
                elif msg_type == "ready":
                    seen_first_segment = True
                    ready_total_ms = _coerce_int(msg.get("total_ms"), 0)
                    if ready_total_ms > 0:
                        loop.call_soon_threadsafe(on_progress, 0, ready_total_ms, 0.0)
                elif msg_type == "heartbeat":
                    continue
                elif msg_type == "done":
                    segment_count = _coerce_int(msg.get("segment_count"), segment_count)
                    duration_ms = max(duration_ms, _coerce_int(msg.get("duration_ms"), duration_ms))
                    break
                elif msg_type == "error":
                    worker_error = str(msg.get("message", "ASR worker reported an unknown error"))
                    break

            if stop_flag.is_set():
                raise AsrJobCancelledError("ASR job cancelled")

            if worker_error is not None:
                with contextlib.suppress(Exception):
                    proc.wait(timeout_sec=2.0)
                stderr_tail = proc.drain_stderr().strip()[-_MAX_LOGGED_STDERR_CHARS:]
                logger.error(
                    "ASR worker error (job_id=%s, engine=%s, model_id=%s, env=%s): %s%s",
                    request.job_id,
                    request.engine.value,
                    model_id,
                    plan.env_name,
                    worker_error,
                    f" | stderr: {stderr_tail}" if stderr_tail else "",
                )
                raise RuntimeError(worker_error)

            exit_code = proc.wait(timeout_sec=5.0)
            if exit_code != 0:
                stderr_text = proc.drain_stderr().strip()
                stderr_tail = stderr_text[-_MAX_LOGGED_STDERR_CHARS:]
                stderr_summary = summarize_worker_stderr(stderr_tail)
                err_msg = (
                    f"ASR 识别进程异常退出（code={exit_code}）：{stderr_summary}"
                    if stderr_summary
                    else f"ASR 识别进程异常退出（code={exit_code}），详情请查看运行日志"
                )
                logger.error(
                    "ASR worker exited abnormally (job_id=%s, engine=%s, model_id=%s, env=%s): code=%s | stderr: %s",
                    request.job_id,
                    request.engine.value,
                    model_id,
                    plan.env_name,
                    exit_code,
                    stderr_tail or "no stderr output",
                )
                raise RuntimeError(err_msg)
            return AsrWorkerRunResult(segment_count=segment_count, duration_ms=duration_ms)

        try:
            cancel_task = asyncio.create_task(_watch_cancel())
            return await asyncio.to_thread(_read_stream)
        finally:
            stop_flag.set()
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
                try:
                    await cancel_task
                except asyncio.CancelledError:
                    pass
            # Deterministic Per-Slot teardown: wait briefly for OS process exit before freeing VRAM slot.
            if not proc.is_exited():
                proc.terminate_job(1)
                with contextlib.suppress(Exception):
                    proc.wait(timeout_sec=3.0)
            self._arbitrator.evict_slot(slot_id)
            proc.close()
            if plan.estimated_vram_mib > 0.0:
                self._last_cuda_release_monotonic = time.monotonic()


@dataclass(slots=True)
class _AsrJobRecord:
    request: AsrJobRequest
    media_key: str
    progress: AsrJobProgress
    segments: list[TranscriptSegment] = field(default_factory=list)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    terminal_emitted: bool = False
    cancel_reason: str = ""


class AsrService:
    """Serial offline ASR job orchestrator emitting real-time SSE events."""

    def __init__(
        self,
        *,
        event_bus: GatewayEventBus,
        worker_runner: AsrWorkerRunner,
    ) -> None:
        self._event_bus = event_bus
        self._runner = worker_runner
        self._jobs: dict[str, _AsrJobRecord] = {}
        self._order: list[str] = []
        self._queue: asyncio.Queue[str] | None = None
        self._consumer_task: asyncio.Task[None] | None = None
        self._active_job_id: str | None = None

    def _ensure_started(self) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue()
        if self._consumer_task is None or self._consumer_task.done():
            self._consumer_task = asyncio.create_task(self._consume_loop(), name="wield-asr-consumer")

    def submit_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
        """Validate and enqueue a new offline ASR job, returning its initial `QUEUED` snapshot."""
        if not request.media_path.strip():
            raise ValueError("media_path must not be empty")

        job_id = request.job_id.strip() or f"asr-{uuid.uuid4().hex[:12]}"
        if job_id in self._jobs:
            raise FileExistsError(f"ASR job_id {job_id!r} already exists")

        effective_model_id = request.model_id or DEFAULT_MODEL_ID_BY_ENGINE.get(request.engine, "sensevoice-small-int8")
        normalized_prompt = normalize_asr_prompt(request.prompt)
        normalized_req = AsrJobRequest(
            job_id=job_id,
            media_path=request.media_path,
            language=request.language or "zh",
            engine=request.engine,
            model_id=effective_model_id,
            vad_enabled=request.vad_enabled,
            use_forced_aligner=request.use_forced_aligner,
            aligner_model_id=request.aligner_model_id,
            prompt=normalized_prompt,
        )
        initial = AsrJobProgress(
            job_id=job_id,
            status=TranscriptStatus.QUEUED,
            progress_ratio=0.0,
            processed_ms=0,
            total_ms=0,
            latest_segment=None,
            error_message="",
        )
        record = _AsrJobRecord(
            request=normalized_req,
            media_key=media_key or request.media_path,
            progress=initial,
        )
        self._jobs[job_id] = record
        self._order.append(job_id)

        self._ensure_started()
        assert self._queue is not None
        self._queue.put_nowait(job_id)
        return initial

    def get_job(self, job_id: str) -> AsrJobProgress | None:
        rec = self._jobs.get(job_id)
        return rec.progress if rec is not None else None

    def get_job_segments(self, job_id: str) -> tuple[TranscriptSegment, ...] | None:
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
        return tuple(rec.segments)

    def list_jobs(self) -> list[AsrJobProgress]:
        return [self._jobs[job_id].progress for job_id in self._order if job_id in self._jobs]

    def _emit_terminal_failure(self, rec: _AsrJobRecord, *, error_message: str, cancelled: bool) -> None:
        if rec.terminal_emitted:
            return
        rec.terminal_emitted = True
        rec.progress = AsrJobProgress(
            job_id=rec.request.job_id,
            status=TranscriptStatus.CANCELLED if cancelled else TranscriptStatus.FAILED,
            progress_ratio=rec.progress.progress_ratio,
            processed_ms=rec.progress.processed_ms,
            total_ms=rec.progress.total_ms,
            latest_segment=rec.progress.latest_segment,
            error_message=error_message,
        )
        self._event_bus.publish(
            GatewayEventKind.ASR_JOB_FAILED,
            AsrJobFailedEvent(
                timestamp_utc=utc_now_iso(),
                job_id=rec.request.job_id,
                error_message=error_message,
                cancelled=cancelled,
                event_type=GatewayEventKind.ASR_JOB_FAILED,
            ),
        )

    def cancel_job(self, job_id: str, *, reason: str = "Job cancelled by request") -> AsrJobProgress | None:
        """Cancel a queued or running ASR job and broadcast `asr.job.failed` (`cancelled=True`)."""
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
        if rec.progress.status in {
            TranscriptStatus.COMPLETED,
            TranscriptStatus.FAILED,
            TranscriptStatus.CANCELLED,
        }:
            return rec.progress

        rec.cancel_reason = reason
        rec.cancel_event.set()
        self._emit_terminal_failure(rec, error_message=reason, cancelled=True)
        return rec.progress

    def cancel_all_active(self, *, reason: str = "Panic Free VRAM triggered") -> list[str]:
        """Cancel all queued and running ASR jobs (called during `Panic Free VRAM`)."""
        cancelled_ids: list[str] = []
        for job_id in list(self._order):
            rec = self._jobs.get(job_id)
            if rec is None:
                continue
            if rec.progress.status in {TranscriptStatus.QUEUED, TranscriptStatus.RUNNING}:
                self.cancel_job(job_id, reason=reason)
                cancelled_ids.append(job_id)
        return cancelled_ids

    async def _consume_loop(self) -> None:
        assert self._queue is not None
        while True:
            job_id = await self._queue.get()
            try:
                rec = self._jobs.get(job_id)
                if rec is None or rec.cancel_event.is_set() or rec.terminal_emitted:
                    continue
                await self._run_single_job(rec)
            finally:
                self._queue.task_done()

    async def _run_single_job(self, rec: _AsrJobRecord) -> None:
        req = rec.request
        self._active_job_id = req.job_id
        rec.progress = AsrJobProgress(
            job_id=req.job_id,
            status=TranscriptStatus.RUNNING,
            progress_ratio=0.0,
            processed_ms=0,
            total_ms=0,
            latest_segment=None,
            error_message="",
        )
        self._event_bus.publish(
            GatewayEventKind.ASR_JOB_STARTED,
            AsrJobStartedEvent(
                timestamp_utc=utc_now_iso(),
                job_id=req.job_id,
                media_path=req.media_path,
                language=req.language,
                engine=req.engine,
                model_id=req.model_id,
                total_ms=0,
                event_type=GatewayEventKind.ASR_JOB_STARTED,
            ),
        )

        def _on_segment(segment: TranscriptSegment, processed_ms: int, total_ms: int, progress_ratio: float) -> None:
            if rec.cancel_event.is_set() or rec.terminal_emitted:
                return
            rec.segments.append(segment)
            effective_total = max(total_ms, rec.progress.total_ms)
            effective_processed = max(processed_ms, segment.end_ms, rec.progress.processed_ms)
            effective_ratio = progress_ratio
            if effective_ratio <= 0.0 and effective_total > 0 and effective_processed > 0:
                effective_ratio = round(min(1.0, max(0.0, effective_processed / float(effective_total))), 4)
            effective_ratio = max(effective_ratio, rec.progress.progress_ratio)
            rec.progress = AsrJobProgress(
                job_id=req.job_id,
                status=TranscriptStatus.RUNNING,
                progress_ratio=effective_ratio,
                processed_ms=effective_processed,
                total_ms=effective_total,
                latest_segment=segment,
                error_message="",
            )
            self._event_bus.publish(
                GatewayEventKind.ASR_SEGMENT_READY,
                AsrSegmentReadyEvent(
                    timestamp_utc=utc_now_iso(),
                    job_id=req.job_id,
                    segment=segment,
                    progress_ratio=effective_ratio,
                    processed_ms=effective_processed,
                    total_ms=effective_total,
                    event_type=GatewayEventKind.ASR_SEGMENT_READY,
                ),
            )

        last_progress_emit_mono = 0.0
        last_progress_emit_ratio = -1.0
        last_progress_emit_total = 0

        def _on_progress(processed_ms: int, total_ms: int, progress_ratio: float) -> None:
            nonlocal last_progress_emit_mono, last_progress_emit_ratio, last_progress_emit_total
            if rec.cancel_event.is_set() or rec.terminal_emitted:
                return
            eff_total = max(total_ms, rec.progress.total_ms)
            eff_processed = max(processed_ms, rec.progress.processed_ms)
            computed_ratio = progress_ratio
            if computed_ratio <= 0.0 and eff_total > 0 and eff_processed > 0:
                computed_ratio = round(min(1.0, max(0.0, eff_processed / float(eff_total))), 4)
            eff_ratio = max(computed_ratio, rec.progress.progress_ratio)
            rec.progress = AsrJobProgress(
                job_id=req.job_id,
                status=TranscriptStatus.RUNNING,
                progress_ratio=eff_ratio,
                processed_ms=eff_processed,
                total_ms=eff_total,
                latest_segment=rec.progress.latest_segment,
                error_message="",
            )
            now_mono = time.monotonic()
            has_meaningful_progress = eff_processed > 0 or eff_ratio > 0.0
            should_publish = has_meaningful_progress and (
                (eff_total > 0 and last_progress_emit_total == 0)
                or (eff_ratio - last_progress_emit_ratio >= 0.01)
                or (now_mono - last_progress_emit_mono >= 1.5)
            )
            if should_publish:
                last_progress_emit_mono = now_mono
                last_progress_emit_ratio = eff_ratio
                last_progress_emit_total = eff_total
                self._event_bus.publish(
                    GatewayEventKind.ASR_JOB_PROGRESS,
                    AsrJobProgressEvent(
                        timestamp_utc=utc_now_iso(),
                        job_id=req.job_id,
                        progress_ratio=eff_ratio,
                        processed_ms=eff_processed,
                        total_ms=eff_total,
                        status="running",
                        event_type=GatewayEventKind.ASR_JOB_PROGRESS,
                    ),
                )

        try:
            logger.info(
                "ASR job started (job_id=%s, engine=%s, model_id=%s, language=%s, vad=%s)",
                req.job_id,
                req.engine.value,
                req.model_id,
                req.language,
                req.vad_enabled,
            )
            result = await self._runner.run(
                req,
                cancel_event=rec.cancel_event,
                on_segment=_on_segment,
                on_progress=_on_progress,
            )
            if rec.cancel_event.is_set() or rec.terminal_emitted:
                logger.info(
                    "ASR job cancelled (job_id=%s, engine=%s, model_id=%s, reason=%s)",
                    req.job_id,
                    req.engine.value,
                    req.model_id,
                    rec.cancel_reason or "Job cancelled",
                )
                self._emit_terminal_failure(
                    rec,
                    error_message=rec.cancel_reason or "Job cancelled",
                    cancelled=True,
                )
                return

            final_duration = max(result.duration_ms, rec.progress.processed_ms, rec.progress.total_ms)
            final_segments = max(result.segment_count, len(rec.segments))
            rec.terminal_emitted = True
            rec.progress = AsrJobProgress(
                job_id=req.job_id,
                status=TranscriptStatus.COMPLETED,
                progress_ratio=1.0,
                processed_ms=final_duration,
                total_ms=final_duration,
                latest_segment=rec.progress.latest_segment,
                error_message="",
            )
            logger.info(
                "ASR job completed (job_id=%s, engine=%s, model_id=%s, segments=%d, duration_ms=%d)",
                req.job_id,
                req.engine.value,
                req.model_id,
                final_segments,
                final_duration,
            )
            self._event_bus.publish(
                GatewayEventKind.ASR_JOB_COMPLETED,
                AsrJobCompletedEvent(
                    timestamp_utc=utc_now_iso(),
                    job_id=req.job_id,
                    media_key=rec.media_key,
                    segment_count=final_segments,
                    duration_ms=final_duration,
                    engine=req.engine,
                    model_id=req.model_id,
                    event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                ),
            )
        except (AsrJobCancelledError, asyncio.CancelledError):
            logger.info(
                "ASR job cancelled (job_id=%s, engine=%s, model_id=%s, reason=%s)",
                req.job_id,
                req.engine.value,
                req.model_id,
                rec.cancel_reason or "Job cancelled",
            )
            self._emit_terminal_failure(
                rec,
                error_message=rec.cancel_reason or "Job cancelled",
                cancelled=True,
            )
        except Exception as exc:
            logger.error(
                "ASR job failed (job_id=%s, engine=%s, model_id=%s): %s",
                req.job_id,
                req.engine.value,
                req.model_id,
                exc,
            )
            self._emit_terminal_failure(
                rec,
                error_message=str(exc),
                cancelled=False,
            )
        finally:
            if self._active_job_id == req.job_id:
                self._active_job_id = None

    async def shutdown(self) -> None:
        """Cancel pending/running jobs and stop the background consumer task cleanly."""
        self.cancel_all_active(reason="Gateway shutting down")
        task = self._consumer_task
        self._consumer_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
