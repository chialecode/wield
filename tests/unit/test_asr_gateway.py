"""Quiet offline unit tests for all 10 ASR engine builders, PyTorch CUDA slot & gateway model-dir resolution."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
import contextlib
import importlib
import io
import json
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from wield.gateway import (
    BUILTIN_COMPONENT_ENVS,
    FORBIDDEN_ASR_ENV_PACKAGES,
    ComponentEnvManager,
    GatewayConfig,
    GlobalVramReading,
    HardwareTelemetryProvider,
    InsufficientVramError,
    PerSlotJobManager,
    ProcessGpuMemory,
    VramArbitrator,
    build_asr_torch_cuda_env_spec,
    build_install_command,
    create_gateway_app,
    validate_env_packages,
)
from wield.gateway.asr_service import (
    DEFAULT_ASR_LINE_TIMEOUT_SEC,
    DEFAULT_MODEL_ID_BY_ENGINE,
    MAX_ASR_PROMPT_CHARS,
    QWEN3_TORCH_LOAD_TIMEOUT_SEC,
    QWEN3_TORCH_VRAM_NO_ALIGNER_MIB,
    QWEN3_TORCH_VRAM_WITH_ALIGNER_MIB,
    WHISPER_TORCH_VRAM_MIB,
    AsrWorkerRunResult,
    SubprocessAsrWorkerRunner,
)
from wield.gateway.env_manager import CommandOutput
from wield.gateway.workers import asr_worker
from wield.sdk.gateway_types import GATEWAY_ASR_JOBS_PATH
from wield.sdk.media_types import AsrEngineKind, AsrJobRequest, TranscriptSegment


def _install_stub_sherpa(
    monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, dict[str, object]]], *, whisper_supports_ts: bool = True
) -> None:
    class _StubOfflineRecognizer:
        @staticmethod
        def from_sense_voice(**kwargs: object) -> object:
            calls.append(("from_sense_voice", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_paraformer(**kwargs: object) -> object:
            calls.append(("from_paraformer", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_fire_red_asr_ctc(**kwargs: object) -> object:
            calls.append(("from_fire_red_asr_ctc", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_fire_red_asr(**kwargs: object) -> object:
            calls.append(("from_fire_red_asr", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_funasr_nano(**kwargs: object) -> object:
            calls.append(("from_funasr_nano", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_qwen3_asr(**kwargs: object) -> object:
            calls.append(("from_qwen3_asr", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_transducer(**kwargs: object) -> object:
            calls.append(("from_transducer", dict(kwargs)))
            return SimpleNamespace()

        @staticmethod
        def from_cohere_transcribe(**kwargs: object) -> object:
            calls.append(("from_cohere_transcribe", dict(kwargs)))
            return SimpleNamespace()

    def _from_whisper_with_ts(
        *,
        encoder: str,
        decoder: str,
        tokens: str,
        language: str = "en",
        task: str = "transcribe",
        num_threads: int = 1,
        debug: bool = False,
        provider: str = "cpu",
        enable_token_timestamps: bool = False,
        enable_segment_timestamps: bool = False,
    ) -> object:
        calls.append(
            (
                "from_whisper",
                {
                    "encoder": encoder,
                    "decoder": decoder,
                    "tokens": tokens,
                    "language": language,
                    "task": task,
                    "num_threads": num_threads,
                    "debug": debug,
                    "provider": provider,
                    "enable_token_timestamps": enable_token_timestamps,
                    "enable_segment_timestamps": enable_segment_timestamps,
                },
            )
        )
        return SimpleNamespace()

    def _from_whisper_legacy(
        *,
        encoder: str,
        decoder: str,
        tokens: str,
        language: str = "en",
        task: str = "transcribe",
        num_threads: int = 1,
        debug: bool = False,
        provider: str = "cpu",
    ) -> object:
        calls.append(
            (
                "from_whisper",
                {
                    "encoder": encoder,
                    "decoder": decoder,
                    "tokens": tokens,
                    "language": language,
                    "task": task,
                    "num_threads": num_threads,
                    "debug": debug,
                    "provider": provider,
                },
            )
        )
        return SimpleNamespace()

    stub_recognizer = SimpleNamespace(
        from_sense_voice=_StubOfflineRecognizer.from_sense_voice,
        from_paraformer=_StubOfflineRecognizer.from_paraformer,
        from_fire_red_asr_ctc=_StubOfflineRecognizer.from_fire_red_asr_ctc,
        from_fire_red_asr=_StubOfflineRecognizer.from_fire_red_asr,
        from_funasr_nano=_StubOfflineRecognizer.from_funasr_nano,
        from_qwen3_asr=_StubOfflineRecognizer.from_qwen3_asr,
        from_transducer=_StubOfflineRecognizer.from_transducer,
        from_cohere_transcribe=_StubOfflineRecognizer.from_cohere_transcribe,
        from_whisper=_from_whisper_with_ts if whisper_supports_ts else _from_whisper_legacy,
    )
    stub_sherpa = SimpleNamespace(OfflineRecognizer=stub_recognizer)
    orig_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name == "sherpa_onnx":
            return stub_sherpa
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)


def test_create_asr_engine_dispatches_all_9_engines_and_aliases_with_exact_kwargs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    _install_stub_sherpa(monkeypatch, calls, whisper_supports_ts=True)

    # 1. SenseVoice & Paraformer & FireRedASR2-CTC (single model + tokens, prefers .int8.onnx over .onnx)
    single_dir = tmp_path / "single"
    single_dir.mkdir()
    (single_dir / "model.onnx").write_bytes(b"fp32")
    (single_dir / "model.int8.onnx").write_bytes(b"int8")
    (single_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    asr_worker.create_asr_engine("sensevoice", model_dir=single_dir, language="zh", num_threads=4)
    assert calls[-1][0] == "from_sense_voice"
    assert str(calls[-1][1]["model"]).endswith("model.int8.onnx")
    assert calls[-1][1]["use_itn"] is True

    asr_worker.create_asr_engine("paraformer", model_dir=single_dir, num_threads=3)
    assert calls[-1][0] == "from_paraformer"
    assert str(calls[-1][1]["paraformer"]).endswith("model.int8.onnx")

    asr_worker.create_asr_engine("firered_asr2_ctc", model_dir=single_dir, num_threads=6)
    assert calls[-1][0] == "from_fire_red_asr_ctc"
    assert calls[-1][1]["decoding_method"] == "greedy_search"
    assert calls[-1][1]["num_threads"] == 6
    assert str(calls[-1][1]["model"]).endswith("model.int8.onnx")

    # Alias "firered" routes to FireRedASR2-CTC cleanly.
    asr_worker.create_asr_engine("firered", model_dir=single_dir, num_threads=2)
    assert calls[-1][0] == "from_fire_red_asr_ctc"

    # 2. FireRedASR2-AED (encoder + decoder + tokens)
    aed_dir = tmp_path / "aed"
    aed_dir.mkdir()
    (aed_dir / "encoder.int8.onnx").write_bytes(b"enc")
    (aed_dir / "decoder.int8.onnx").write_bytes(b"dec")
    (aed_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    asr_worker.create_asr_engine("firered_asr2_aed", model_dir=aed_dir, num_threads=4)
    assert calls[-1][0] == "from_fire_red_asr"
    assert str(calls[-1][1]["encoder"]).endswith("encoder.int8.onnx")
    assert str(calls[-1][1]["decoder"]).endswith("decoder.int8.onnx")
    assert str(calls[-1][1]["tokens"]).endswith("tokens.txt")

    # 3. FunASR-Nano (encoder_adaptor + llm + embedding + auto-discovered Qwen3-0.6B tokenizer subdir)
    nano_dir = tmp_path / "funasr-nano"
    (nano_dir / "Qwen3-0.6B").mkdir(parents=True)
    (nano_dir / "encoder_adaptor.int8.onnx").write_bytes(b"ea")
    (nano_dir / "llm.int8.onnx").write_bytes(b"llm")
    (nano_dir / "embedding.int8.onnx").write_bytes(b"emb")
    (nano_dir / "Qwen3-0.6B" / "tokenizer.json").write_text("{}", encoding="utf-8")

    asr_worker.create_asr_engine("funasr_nano", model_dir=nano_dir, language="zh", num_threads=4)
    assert calls[-1][0] == "from_funasr_nano"
    assert str(calls[-1][1]["encoder_adaptor"]).endswith("encoder_adaptor.int8.onnx")
    assert str(calls[-1][1]["llm"]).endswith("llm.int8.onnx")
    assert str(calls[-1][1]["embedding"]).endswith("embedding.int8.onnx")
    assert Path(str(calls[-1][1]["tokenizer"])) == nano_dir / "Qwen3-0.6B"
    assert calls[-1][1]["feature_dim"] == 80
    assert calls[-1][1]["itn"] is True
    assert calls[-1][1]["language"] == "zh"

    # Alias "funasr-nano" with language="auto" maps to empty string (auto).
    asr_worker.create_asr_engine("funasr-nano", model_dir=nano_dir, language="auto", num_threads=2)
    assert calls[-1][0] == "from_funasr_nano"
    assert calls[-1][1]["language"] == ""

    # 4. Qwen3-ASR (conv_frontend + encoder + decoder + tokenizer subdir + feature_dim=128)
    qwen_dir = tmp_path / "qwen3-asr"
    (qwen_dir / "tokenizer").mkdir(parents=True)
    (qwen_dir / "conv_frontend.onnx").write_bytes(b"cf")
    (qwen_dir / "encoder.int8.onnx").write_bytes(b"enc")
    (qwen_dir / "decoder.int8.onnx").write_bytes(b"dec")
    (qwen_dir / "tokenizer" / "vocab.json").write_text("{}", encoding="utf-8")

    asr_worker.create_asr_engine("qwen3_asr", model_dir=qwen_dir, num_threads=4)
    assert calls[-1][0] == "from_qwen3_asr"
    assert str(calls[-1][1]["conv_frontend"]).endswith("conv_frontend.onnx")
    assert str(calls[-1][1]["encoder"]).endswith("encoder.int8.onnx")
    assert str(calls[-1][1]["decoder"]).endswith("decoder.int8.onnx")
    assert Path(str(calls[-1][1]["tokenizer"])) == qwen_dir / "tokenizer"
    assert calls[-1][1]["feature_dim"] == 128

    asr_worker.create_asr_engine("qwen3-asr", model_dir=qwen_dir, num_threads=2)
    assert calls[-1][0] == "from_qwen3_asr"

    # 5. Transducer (encoder + decoder + joiner + tokens)
    trans_dir = tmp_path / "transducer"
    trans_dir.mkdir()
    (trans_dir / "encoder-epoch-99-avg-1.int8.onnx").write_bytes(b"enc")
    (trans_dir / "decoder-epoch-99-avg-1.onnx").write_bytes(b"dec")
    (trans_dir / "joiner-epoch-99-avg-1.int8.onnx").write_bytes(b"join")
    (trans_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    asr_worker.create_asr_engine("transducer", model_dir=trans_dir, num_threads=4)
    assert calls[-1][0] == "from_transducer"
    assert str(calls[-1][1]["encoder"]).endswith("encoder-epoch-99-avg-1.int8.onnx")
    assert str(calls[-1][1]["decoder"]).endswith("decoder-epoch-99-avg-1.onnx")
    assert str(calls[-1][1]["joiner"]).endswith("joiner-epoch-99-avg-1.int8.onnx")

    # 6. Cohere Transcribe (encoder + decoder + tokens + use_punct=True, use_itn=True)
    cohere_dir = tmp_path / "cohere"
    cohere_dir.mkdir()
    (cohere_dir / "encoder.int8.onnx").write_bytes(b"enc")
    (cohere_dir / "decoder.int8.onnx").write_bytes(b"dec")
    (cohere_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    asr_worker.create_asr_engine("cohere_transcribe", model_dir=cohere_dir, language="zh", num_threads=4)
    assert calls[-1][0] == "from_cohere_transcribe"
    assert calls[-1][1]["use_punct"] is True
    assert calls[-1][1]["use_itn"] is True
    assert calls[-1][1]["language"] == "zh"

    # 7. Whisper with INT8 preference + native timestamps enabled
    whisper_dir = tmp_path / "whisper"
    whisper_dir.mkdir()
    (whisper_dir / "turbo-encoder.onnx").write_bytes(b"fp32")
    (whisper_dir / "turbo-encoder.int8.onnx").write_bytes(b"int8")
    (whisper_dir / "turbo-decoder.int8.onnx").write_bytes(b"int8")
    (whisper_dir / "turbo-tokens.txt").write_text("a 0\n", encoding="utf-8")

    asr_worker.create_asr_engine("whisper", model_dir=whisper_dir, language="zh", num_threads=4)
    assert calls[-1][0] == "from_whisper"
    assert str(calls[-1][1]["encoder"]).endswith("turbo-encoder.int8.onnx")
    assert calls[-1][1]["enable_token_timestamps"] is True
    assert calls[-1][1]["enable_segment_timestamps"] is True

    # Whisper gracefully falls back when an older sherpa-onnx / mock lacks timestamp kwargs.
    calls.clear()
    _install_stub_sherpa(monkeypatch, calls, whisper_supports_ts=False)
    asr_worker.create_asr_engine("whisper", model_dir=whisper_dir, language="auto", num_threads=2)
    assert calls[-1][0] == "from_whisper"
    assert calls[-1][1]["language"] == ""
    assert "enable_token_timestamps" not in calls[-1][1]

    # CLI argument parser accepts every AsrEngineKind value.
    for kind in AsrEngineKind:
        parsed = asr_worker.parse_worker_args(
            ["--media", "a.wav", "--ffmpeg", "ffmpeg", "--model-dir", str(single_dir), "--engine", kind.value]
        )
        assert parsed.engine == kind.value


def test_asr_service_default_model_map_and_custom_hf_model_dir_resolution(tmp_path: Path) -> None:
    # Curated engines map to their official HF catalog IDs.
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.SENSEVOICE] == "sensevoice-small-int8"
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.FIRERED_ASR2_CTC] == "firered-asr2-ctc-int8"
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.FIRERED_ASR2_AED] == "firered-asr2-aed-int8"
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.FUNASR_NANO] == "funasr-nano-int8"
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.QWEN3_ASR] == "qwen3-asr-0.6b-int8"
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.PARAFORMER] == "paraformer-zh-int8"
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.WHISPER] == "whisper-large-v3-turbo-int8"

    models_root = tmp_path / "models"
    hf_dir = models_root / "asr" / "hf" / "csukuangfj--sherpa-onnx-rumble-2-flash-int8-2026-12-04"
    hf_dir.mkdir(parents=True)
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")

    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "\n".join(
            [
                "[[custom_asr_models]]",
                'asset_id = "hf-rumble-2-flash"',
                'display_name = "Rumble 2 Flash"',
                'hf_repo_id = "csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04"',
                'engine = "qwen3_asr"',
                'relative_target = "models/asr/hf/csukuangfj--sherpa-onnx-rumble-2-flash-int8-2026-12-04"',
                "size_bytes = 650000000",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    cfg = GatewayConfig(
        data_dir=tmp_path,
        models_dir=models_root,
        config_file=config_file,
        ffmpeg_path=fake_ffmpeg,
    )
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=HardwareTelemetryProvider(enable_native_probes=False),
    )
    env_mgr = ComponentEnvManager(envs_dir=tmp_path / "envs")
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        python_override=Path(sys.executable),
    )

    # 1. Standard curated engine resolves to models/asr/<default_id>
    req_curated = AsrJobRequest(job_id="j1", media_path="a.ts", engine=AsrEngineKind.FIRERED_ASR2_CTC)
    assert runner._resolve_model_dir(req_curated) == (models_root / "asr" / "firered-asr2-ctc-int8").resolve()

    # 2. Custom model registered in config.toml resolves by asset_id AND by hf_repo_id
    req_by_asset = AsrJobRequest(
        job_id="j2",
        media_path="a.ts",
        engine=AsrEngineKind.QWEN3_ASR,
        model_id="hf-rumble-2-flash",
    )
    assert runner._resolve_model_dir(req_by_asset) == hf_dir.resolve()

    req_by_repo = AsrJobRequest(
        job_id="j3",
        media_path="a.ts",
        engine=AsrEngineKind.QWEN3_ASR,
        model_id="csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
    )
    assert runner._resolve_model_dir(req_by_repo) == hf_dir.resolve()

    # 3. Direct slug on disk under models/asr/hf/<slug> resolves cleanly even without config entry
    req_slug = AsrJobRequest(
        job_id="j4",
        media_path="a.ts",
        engine=AsrEngineKind.QWEN3_ASR,
        model_id="csukuangfj--sherpa-onnx-rumble-2-flash-int8-2026-12-04",
    )
    assert runner._resolve_model_dir(req_slug) == hf_dir.resolve()

    # 4. Path traversal is strictly rejected.
    req_bad = AsrJobRequest(job_id="j5", media_path="a.ts", engine=AsrEngineKind.SENSEVOICE, model_id="../../etc")
    with pytest.raises(ValueError, match="Unsafe"):
        runner._resolve_model_dir(req_bad)


def test_env_manager_asr_torch_cuda_spec_torch_backend_and_banned_packages(tmp_path: Path) -> None:
    spec = build_asr_torch_cuda_env_spec()
    assert spec.env_name == "asr-torch-cuda"
    assert spec.torch_backend == "auto"
    assert "torch>=2.6" in spec.packages
    assert "transformers>=5.13.0" in spec.packages
    assert "sherpa-onnx>=2.0.3" in spec.packages
    assert BUILTIN_COMPONENT_ENVS["asr-torch-cuda"] == spec

    assert {
        "qwen-asr",
        "soynlp",
        "qwen-omni-utils",
        "librosa",
        "soundfile",
        "soxr",
    }.issubset(FORBIDDEN_ASR_ENV_PACKAGES)
    for banned in ("qwen-asr==0.0.6", "soynlp", "qwen_omni_utils", "librosa>=1.0", "soundfile", "soxr"):
        with pytest.raises(ValueError, match="Forbidden package"):
            validate_env_packages(["torch>=2.6", banned])

    # `build_install_command` emits `--torch-backend auto` and NEVER `--extra-index-url` for PyTorch!
    cmd = build_install_command(
        "uv", tmp_path / "python", spec, extra_index_url="https://download.pytorch.org/whl/cu128"
    )
    assert cmd[:5] == ["uv", "pip", "install", "--python", str(tmp_path / "python")]
    assert "--torch-backend" in cmd
    assert cmd[cmd.index("--torch-backend") + 1] == "auto"
    assert "--extra-index-url" not in cmd

    # Passing a PyTorch URL as `--extra-index-url` on a non-torch_backend spec is also hard-rejected!
    for pytorch_url in (
        "https://download.pytorch.org/whl/cu128",
        "https://DOWNLOAD.PYTORCH.ORG./whl/cu128",
        "download.pytorch.org/whl/cu128",
    ):
        with pytest.raises(ValueError, match="torch_backend"):
            build_install_command(
                "uv",
                tmp_path / "python",
                BUILTIN_COMPONENT_ENVS["asr-cpu"],
                extra_index_url=pytorch_url,
            )

    # Non-PyTorch hosts remain allowed even when query/path contains substring `download.pytorch.org`.
    custom_index_cmd = build_install_command(
        "uv",
        tmp_path / "python",
        BUILTIN_COMPONENT_ENVS["asr-cpu"],
        extra_index_url="https://packages.example.org/simple/?mirror=download.pytorch.org",
    )
    assert "--extra-index-url" in custom_index_cmd

    # ComponentEnvManager.ensure_env("asr-torch-cuda") invokes uv with `--torch-backend auto`.
    invoked: list[list[str]] = []

    def _fake_runner(argv: list[str], cwd: Path | None, env: dict[str, str]) -> CommandOutput:
        del cwd, env
        invoked.append(list(argv))
        if len(argv) >= 3 and argv[1] == "venv":
            env_dir = Path(argv[2])
            env_dir.mkdir(parents=True, exist_ok=True)
            (env_dir / "pyvenv.cfg").write_text("home = placeholder\n", encoding="utf-8", newline="\n")
            exe = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("", encoding="utf-8")
        return CommandOutput(0, "ok", "")

    mgr = ComponentEnvManager(envs_dir=tmp_path / "envs", uv_executable="uv", command_runner=_fake_runner)
    py_exe = mgr.ensure_env("asr-torch-cuda", privacy_lock=False)
    assert py_exe.is_file()
    assert len(invoked) == 2
    assert "--torch-backend" in invoked[1]
    assert invoked[1][invoked[1].index("--torch-backend") + 1] == "auto"
    assert "--extra-index-url" not in invoked[1]
    marker = json.loads((tmp_path / "envs" / "asr-torch-cuda" / ".wield-env-ready.json").read_text(encoding="utf-8"))
    assert marker["torch_backend"] == "auto"


def test_qwen3_asr_torch_engine_transcription_forced_alignment_and_ja_ko_stdlib_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Language normalization checks
    assert asr_worker.normalize_qwen3_torch_language("zh") == "Chinese"
    assert asr_worker.normalize_qwen3_torch_language("zh-cn") == "Chinese"
    assert asr_worker.normalize_qwen3_torch_language("en") == "English"
    assert asr_worker.normalize_qwen3_torch_language("yue") == "Cantonese"
    assert asr_worker.normalize_qwen3_torch_language("ja") == "Japanese"
    assert asr_worker.normalize_qwen3_torch_language("ko") == "Korean"
    assert asr_worker.normalize_qwen3_torch_language("") is None
    assert asr_worker.normalize_qwen3_torch_language("auto") is None
    assert asr_worker.normalize_qwen3_torch_language("spanish") == "Spanish"

    model_dir = tmp_path / "qwen3-asr-1.7b-hf"
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"model_type": "qwen3_asr"}', encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"weights")

    aligner_dir = tmp_path / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir()
    (aligner_dir / "config.json").write_text('{"model_type": "qwen3_asr"}', encoding="utf-8")
    (aligner_dir / "model.safetensors").write_bytes(b"aligner-weights")

    trace: dict[str, Any] = {
        "from_pretrained": [],
        "transcription_calls": [],
        "generate_calls": [],
        "aligner_input_calls": [],
        "decode_align_calls": [],
    }

    class _FakeArray:
        def __init__(self, data: list[float]) -> None:
            self._data = list(data)
            self.ndim = 1
            self.size = len(self._data)
            self.shape = (len(self._data),)

        def __len__(self) -> int:
            return len(self._data)

        def reshape(self, *_args: int) -> _FakeArray:
            return self

    class _FakeTensor2D:
        def __init__(self, rows: list[list[int]]) -> None:
            self.rows = rows
            self.shape = (len(rows), len(rows[0]) if rows else 0)

        def __getitem__(self, key: tuple[slice, slice]) -> _FakeTensor2D:
            row_slice, col_slice = key
            return _FakeTensor2D([row[col_slice] for row in self.rows[row_slice]])

    class _FakeBatchEncoding(dict[str, Any]):
        def to(self, device: object, dtype: object) -> _FakeBatchEncoding:
            self["moved_device"] = device
            self["moved_dtype"] = dtype
            return self

    class _FakeAsrProcessor:
        def apply_transcription_request(
            self,
            *,
            audio: object,
            language: str | None = None,
            prompt: str | None = None,
        ) -> _FakeBatchEncoding:
            trace["transcription_calls"].append({"audio_len": len(audio), "language": language, "prompt": prompt})  # type: ignore[arg-type]
            return _FakeBatchEncoding({"input_ids": _FakeTensor2D([[10, 11, 12]])})

        def decode(self, generated_ids: _FakeTensor2D, *, return_format: str = "text") -> list[dict[str, str]]:
            assert return_format == "parsed"
            assert generated_ids.rows == [[101, 102]]
            lang_resp = trace.get("mock_detected_lang", "Chinese")
            text_resp = trace.get("mock_text", "你好 世界")
            return [{"language": lang_resp, "transcription": text_resp}]

    class _FakeAlignerProcessor:
        def prepare_forced_aligner_inputs(
            self,
            *,
            audio: object,
            transcript: str,
            language: str | None = None,
        ) -> tuple[_FakeBatchEncoding, list[list[str]]]:
            trace["aligner_input_calls"].append(
                {"audio_len": len(audio), "transcript": transcript, "language": language}  # type: ignore[arg-type]
            )
            return _FakeBatchEncoding({"input_ids": _FakeTensor2D([[1, 151705, 151705]])}), [["你好", "世界"]]

        def decode_forced_alignment(
            self,
            *,
            logits: object,
            input_ids: object,
            word_lists: list[list[str]],
            timestamp_token_id: int,
        ) -> list[list[dict[str, object]]]:
            trace["decode_align_calls"].append(
                {
                    "logits": logits,
                    "input_ids": input_ids,
                    "word_lists": word_lists,
                    "timestamp_token_id": timestamp_token_id,
                }
            )
            return [
                [
                    {"text": "你好", "start_time": 0.16, "end_time": 0.56},
                    {"text": "世界", "start_time": 0.64, "end_time": 1.12},
                ]
            ]

    class _FakeAsrModel:
        def __init__(self, device: str, dtype: str) -> None:
            self.device = device
            self.dtype = dtype
            self.eval_called = False

        def eval(self) -> None:
            self.eval_called = True

        def generate(self, **kwargs: object) -> _FakeTensor2D:
            trace["generate_calls"].append(dict(kwargs))
            return _FakeTensor2D([[10, 11, 12, 101, 102]])

    class _FakeAlignerModel:
        def __init__(self, device: str, dtype: str) -> None:
            self.device = device
            self.dtype = dtype
            self.config = SimpleNamespace(timestamp_token_id=151705)
            self.eval_called = False

        def eval(self) -> None:
            self.eval_called = True

        def __call__(self, **kwargs: object) -> SimpleNamespace:
            del kwargs
            return SimpleNamespace(logits="fake-logits")

    class _FakeAutoProcessor:
        @staticmethod
        def from_pretrained(path_str: str, *, local_files_only: bool = False) -> object:
            trace["from_pretrained"].append(("AutoProcessor", path_str, local_files_only))
            if Path(path_str) == aligner_dir:
                return _FakeAlignerProcessor()
            return _FakeAsrProcessor()

    class _FakeConditionalGen:
        @staticmethod
        def from_pretrained(
            path_str: str,
            *,
            dtype: str,
            device_map: str,
            local_files_only: bool = False,
        ) -> _FakeAsrModel:
            trace["from_pretrained"].append(
                ("Qwen3ASRForConditionalGeneration", path_str, dtype, device_map, local_files_only)
            )
            return _FakeAsrModel(device=device_map, dtype=dtype)

    class _FakeTokenCls:
        @staticmethod
        def from_pretrained(
            path_str: str,
            *,
            dtype: str,
            device_map: str,
            local_files_only: bool = False,
        ) -> _FakeAlignerModel:
            trace["from_pretrained"].append(
                ("Qwen3ASRForTokenClassification", path_str, dtype, device_map, local_files_only)
            )
            return _FakeAlignerModel(device=device_map, dtype=dtype)

    fake_torch = SimpleNamespace(
        bfloat16="bf16",
        float16="fp16",
        float32="fp32",
        cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True),
        inference_mode=contextlib.nullcontext,
    )
    fake_transformers = SimpleNamespace(
        AutoProcessor=_FakeAutoProcessor,
        Qwen3ASRForConditionalGeneration=_FakeConditionalGen,
        Qwen3ASRForTokenClassification=_FakeTokenCls,
    )
    fake_numpy = SimpleNamespace(
        float32="f32",
        asarray=lambda data, dtype=None: _FakeArray(list(data)),
    )

    orig_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name == "torch":
            return fake_torch
        if name == "transformers":
            return fake_transformers
        if name == "numpy":
            return fake_numpy
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)

    # 2. Chinese recognition WITH optional forced aligner + exact timeline mapping
    engine = asr_worker.create_asr_engine(
        "qwen3-asr-torch",
        model_dir=model_dir,
        aligner_dir=aligner_dir,
        language="zh",
        device="auto",
        prompt="专业术语",
    )
    rec = engine.recognize([0.1] * 8000, sample_rate=16000)
    assert rec.text == "你好 世界"
    assert rec.language == "Chinese"
    assert rec.tokens == ("你好", "世界")
    assert rec.timestamps == (0.16, 0.64)
    assert rec.durations == pytest.approx((0.40, 0.48))

    assert ("AutoProcessor", str(model_dir), True) in trace["from_pretrained"]
    assert ("Qwen3ASRForConditionalGeneration", str(model_dir), "bf16", "cuda", True) in trace["from_pretrained"]
    assert ("Qwen3ASRForTokenClassification", str(aligner_dir), "bf16", "cuda", True) in trace["from_pretrained"]
    assert trace["transcription_calls"][-1] == {"audio_len": 8000, "language": "Chinese", "prompt": "专业术语"}
    assert trace["generate_calls"][-1]["max_new_tokens"] == 512
    assert trace["aligner_input_calls"][-1]["language"] == "Chinese"
    assert trace["decode_align_calls"][-1]["timestamp_token_id"] == 151705

    mapped = asr_worker.map_segment_to_timeline(
        segment_index=0,
        seg_start_sample=16_000,  # 1.000 s
        seg_num_samples=24_000,  # 1.500 s -> seg_end = 2.500 s
        result=rec,
        sample_rate=16_000,
    )
    assert mapped is not None
    assert mapped["tokens"] == [
        {"text": "你好", "start_ms": 1160, "end_ms": 1560},
        {"text": "世界", "start_ms": 1640, "end_ms": 2120},
    ]

    # 3. Japanese & Korean MUST pass language=None to forced aligner (stdlib unicodedata; zero nagisa / GPL soynlp!).
    for lang_code, detected in (("ja", "Japanese"), ("ko", "Korean")):
        trace["mock_detected_lang"] = detected
        trace["mock_text"] = "テスト" if lang_code == "ja" else "테스트"
        ja_ko_engine = asr_worker.create_qwen3_asr_torch_engine(
            model_dir,
            aligner_dir=aligner_dir,
            language=lang_code,
            device="cuda",
        )
        ja_ko_engine.recognize([0.05] * 4000)
        assert trace["aligner_input_calls"][-1]["language"] is None

    # 4. CLI accepts --engine qwen3_asr_torch --aligner-dir ... --device ...
    cli = asr_worker.parse_worker_args(
        [
            "--media",
            "clip.ts",
            "--ffmpeg",
            "ffmpeg",
            "--model-dir",
            str(model_dir),
            "--engine",
            "qwen3_asr_torch",
            "--aligner-dir",
            str(aligner_dir),
            "--device",
            "cuda",
        ]
    )
    assert cli.engine == "qwen3_asr_torch"
    assert cli.aligner_dir == aligner_dir
    assert cli.device == "cuda"
    assert "torch" not in sys.modules


def test_subprocess_runner_routes_qwen3_torch_env_aligner_and_vram_arbitration(tmp_path: Path) -> None:
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.QWEN3_ASR_TORCH] == "qwen3-asr-1.7b-hf"

    models_root = tmp_path / "models"
    asr_dir = models_root / "asr" / "qwen3-asr-1.7b-hf"
    asr_dir.mkdir(parents=True)
    (asr_dir / "config.json").write_text("{}", encoding="utf-8")
    (asr_dir / "model.safetensors").write_bytes(b"asr")

    aligner_dir = models_root / "asr" / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir(parents=True)
    (aligner_dir / "config.json").write_text("{}", encoding="utf-8")
    (aligner_dir / "model.safetensors").write_bytes(b"aligner")

    envs_dir = tmp_path / "envs"
    for env_name in ("asr-cpu", "asr-torch-cuda"):
        env_root = envs_dir / env_name
        py_exe = env_root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        py_exe.parent.mkdir(parents=True)
        py_exe.write_bytes(b"fake-py")
        (env_root / "pyvenv.cfg").write_text("home = placeholder\n", encoding="utf-8")

    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")
    config_file = tmp_path / "config.toml"
    config_file.write_text("[asr]\nuse_forced_aligner = true\n", encoding="utf-8", newline="\n")

    class _StubTelemetry:
        def __init__(self, total_mib: float, used_mib: float) -> None:
            self.total_mib = total_mib
            self.used_mib = used_mib

        def read_global_vram_mib(self) -> GlobalVramReading:
            return GlobalVramReading(
                total_mib=self.total_mib,
                used_mib=self.used_mib,
                free_mib=max(0.0, self.total_mib - self.used_mib),
                gpu_name="Synthetic Test GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    cfg = GatewayConfig(
        data_dir=tmp_path,
        models_dir=models_root,
        envs_dir=envs_dir,
        config_file=config_file,
        ffmpeg_path=fake_ffmpeg,
    )
    env_mgr = ComponentEnvManager(envs_dir=envs_dir)
    req_torch = AsrJobRequest(job_id="q1", media_path="clip.ts", engine=AsrEngineKind.QWEN3_ASR_TORCH)
    req_cpu = AsrJobRequest(job_id="c1", media_path="clip.ts", engine=AsrEngineKind.SENSEVOICE)

    # 1. 12 GB GPU (net avail = 12288 - 1000 - 1228.8 = 10059.2 >= 7200) -> env=asr-torch-cuda, --aligner-dir, 7168 MiB
    arb_12g = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StubTelemetry(12288.0, 1000.0))
    runner_12g = SubprocessAsrWorkerRunner(config=cfg, vram_arbitrator=arb_12g, env_manager=env_mgr)
    plan_12g = runner_12g.plan_worker_launch(req_torch)
    assert plan_12g.env_name == "asr-torch-cuda"
    assert "asr-torch-cuda" in plan_12g.argv[0]
    assert "--aligner-dir" in plan_12g.argv
    assert plan_12g.argv[plan_12g.argv.index("--aligner-dir") + 1] == str(aligner_dir.resolve())
    assert plan_12g.estimated_vram_mib == QWEN3_TORCH_VRAM_WITH_ALIGNER_MIB
    assert plan_12g.aligner_skipped_reason == ""

    # ONNX CPU engine stays routed to `envs/asr-cpu` without `--aligner-dir` and 0 VRAM.
    plan_cpu = runner_12g.plan_worker_launch(req_cpu)
    assert plan_cpu.env_name == "asr-cpu"
    assert "asr-cpu" in plan_cpu.argv[0]
    assert "--aligner-dir" not in plan_cpu.argv
    assert plan_cpu.estimated_vram_mib == 0.0

    # 2. Disabling `use_forced_aligner` via config.toml omits `--aligner-dir` and reserves 5120 MiB.
    config_file.write_text("[asr]\nuse_forced_aligner = false\n", encoding="utf-8", newline="\n")
    plan_no_aligner_cfg = runner_12g.plan_worker_launch(req_torch)
    assert "--aligner-dir" not in plan_no_aligner_cfg.argv
    assert plan_no_aligner_cfg.estimated_vram_mib == QWEN3_TORCH_VRAM_NO_ALIGNER_MIB
    config_file.write_text("[asr]\nuse_forced_aligner = true\n", encoding="utf-8", newline="\n")

    # 3. 8 GB GPU (total=8192, used=800, margin=1024 -> net_avail=6368 in [5200, 7200)) gracefully skips aligner!
    arb_8g = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StubTelemetry(8192.0, 800.0))
    runner_8g = SubprocessAsrWorkerRunner(config=cfg, vram_arbitrator=arb_8g, env_manager=env_mgr)
    plan_8g = runner_8g.plan_worker_launch(req_torch)
    assert plan_8g.env_name == "asr-torch-cuda"
    assert "--aligner-dir" not in plan_8g.argv
    assert plan_8g.estimated_vram_mib == QWEN3_TORCH_VRAM_NO_ALIGNER_MIB
    assert "Skipping Qwen3-ForcedAligner" in plan_8g.aligner_skipped_reason

    # 4. End-to-end `run()` reserves GPU VRAM in VramArbitrator under a real Per-Slot Job Object and cleans up!
    fake_worker = tmp_path / "stub_torch_worker.py"
    fake_worker.write_text(
        "\n".join(
            [
                "import json",
                "seg = {'index': 0, 'start_ms': 100, 'end_ms': 900, 'text': '端到端测试', 'tokens': []}",
                "payload = {'type': 'segment', 'segment': seg, 'processed_ms': 900,",
                "           'total_ms': 1000, 'progress_ratio': 0.9}",
                "print(json.dumps(payload, ensure_ascii=False), flush=True)",
                "print(json.dumps({'type': 'done', 'segment_count': 1, 'duration_ms': 1000}), flush=True)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    reserved_vram: list[float] = []
    orig_acquire = arb_8g.acquire_slot

    def _spy_acquire(*args: Any, **kwargs: Any) -> Any:
        reserved_vram.append(float(kwargs["estimated_vram_mib"]))
        return orig_acquire(*args, **kwargs)

    arb_8g.acquire_slot = _spy_acquire
    runner_exec = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_8g,
        env_manager=env_mgr,
        worker_script=fake_worker,
        python_override=Path(sys.executable),
    )
    seen_segs: list[TranscriptSegment] = []

    async def _exec() -> None:
        res = await runner_exec.run(
            req_torch,
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, _p, _t, _r: seen_segs.append(seg),
            on_progress=lambda _p, _t, _r: None,
        )
        assert res.segment_count == 1
        assert len(seen_segs) == 1
        assert seen_segs[0].text == "端到端测试"

    asyncio.run(_exec())
    assert reserved_vram == [QWEN3_TORCH_VRAM_NO_ALIGNER_MIB]
    assert arb_8g.status_snapshot().active_slot_ids == ()

    # 5. Insufficient VRAM (< 5120 MiB) raises InsufficientVramError cleanly without spawning worker.
    arb_4g = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StubTelemetry(4096.0, 500.0))
    runner_4g = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_4g,
        env_manager=env_mgr,
        worker_script=fake_worker,
        python_override=Path(sys.executable),
    )
    with pytest.raises(InsufficientVramError):
        asyncio.run(
            runner_4g.run(
                req_torch,
                cancel_event=asyncio.Event(),
                on_segment=lambda *_args: None,
                on_progress=lambda *_args: None,
            )
        )

    assert "torch" not in sys.modules


def test_qwen3_asr_torch_forces_use_kernels_false_offline_env_and_loading_heartbeat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #52: Qwen3-ASR Torch loader sets offline env, passes use_kernels=False, and emits loading heartbeat."""
    model_dir = tmp_path / "qwen3-asr-1.7b-hf"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"weights")

    aligner_dir = tmp_path / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir()
    (aligner_dir / "config.json").write_text("{}", encoding="utf-8")
    (aligner_dir / "model.safetensors").write_bytes(b"aligner")

    for var in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "USE_KERNELS"):
        monkeypatch.delenv(var, raising=False)

    env_at_load: list[dict[str, str | None]] = []
    kw_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeProc:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> object:
            env_at_load.append(
                {
                    "HF_HUB_OFFLINE": os.environ.get("HF_HUB_OFFLINE"),
                    "TRANSFORMERS_OFFLINE": os.environ.get("TRANSFORMERS_OFFLINE"),
                    "USE_KERNELS": os.environ.get("USE_KERNELS"),
                }
            )
            kw_calls.append(("AutoProcessor", {"path": path_str, **kwargs}))
            return SimpleNamespace()

    class _FakeCondGen:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> object:
            kw_calls.append(("Qwen3ASRForConditionalGeneration", {"path": path_str, **kwargs}))
            return SimpleNamespace(device="cuda", dtype="bf16", eval=lambda: None)

    class _FakeTokenCls:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> object:
            kw_calls.append(("Qwen3ASRForTokenClassification", {"path": path_str, **kwargs}))
            return SimpleNamespace(
                device="cuda",
                dtype="bf16",
                config=SimpleNamespace(timestamp_token_id=151705),
                eval=lambda: None,
            )

    fake_torch = SimpleNamespace(
        bfloat16="bf16",
        float16="fp16",
        float32="fp32",
        cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True),
        inference_mode=contextlib.nullcontext,
    )
    fake_transformers = SimpleNamespace(
        AutoProcessor=_FakeProc,
        Qwen3ASRForConditionalGeneration=_FakeCondGen,
        Qwen3ASRForTokenClassification=_FakeTokenCls,
    )
    orig_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name == "torch":
            return fake_torch
        if name == "transformers":
            return fake_transformers
        if name == "numpy":
            return SimpleNamespace(float32="f32", asarray=lambda data, dtype=None: data)
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)

    asr_worker.create_qwen3_asr_torch_engine(model_dir, aligner_dir=aligner_dir, language="zh", device="auto")

    # 1. Hard offline env vars were set BEFORE every from_pretrained() call (both ASR & aligner)!
    expected_env = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "USE_KERNELS": "0"}
    assert len(env_at_load) == 2
    assert all(entry == expected_env for entry in env_at_load)
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert os.environ["USE_KERNELS"] == "0"

    # 2. BOTH model loaders explicitly passed local_files_only=True AND use_kernels=False!
    cond_kwargs = next(kw for name, kw in kw_calls if name == "Qwen3ASRForConditionalGeneration")
    align_kwargs = next(kw for name, kw in kw_calls if name == "Qwen3ASRForTokenClassification")
    assert cond_kwargs["local_files_only"] is True
    assert cond_kwargs["use_kernels"] is False
    assert align_kwargs["local_files_only"] is True
    assert align_kwargs["use_kernels"] is False

    # 3. asr_worker.main() emits a `loading_model` progress heartbeat BEFORE invoking create_asr_engine()!
    order: list[str] = []
    stdout_buf = io.StringIO()

    def _stub_create_engine(*_args: Any, **_kwargs: Any) -> Any:
        # Verify the heartbeat was ALREADY flushed to stdout before engine construction starts!
        order.append("create_engine")
        lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert lines and lines[0]["type"] == "progress" and lines[0]["status"] == "loading_model"
        return SimpleNamespace(recognize=lambda *_a, **_k: asr_worker.AsrRecognitionResult(text=""))

    media_file = tmp_path / "clip.mp4"
    media_file.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")

    monkeypatch.setattr(asr_worker, "create_asr_engine", _stub_create_engine)
    monkeypatch.setattr(asr_worker, "iter_ffmpeg_f32le_chunks", lambda *_a, **_k: iter(()))
    monkeypatch.setattr(sys, "stdout", stdout_buf)

    rc = asr_worker.main(
        [
            "--media",
            str(media_file),
            "--ffmpeg",
            str(fake_ffmpeg),
            "--model-dir",
            str(model_dir),
            "--engine",
            "qwen3_asr_torch",
            "--no-vad",
        ]
    )
    assert rc == 0
    assert order == ["create_engine"]
    emitted = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    assert emitted[0] == {
        "type": "progress",
        "processed_ms": 0,
        "total_ms": 0,
        "progress_ratio": 0.0,
        "status": "loading_model",
    }
    assert emitted[-1]["type"] == "done"


def test_subprocess_runner_injects_offline_env_120s_qwen3_timeout_and_logs_stderr(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Issue #52: Gateway injects offline env into worker, uses 120s startup timeout for Qwen3, and logs full stderr."""
    models_root = tmp_path / "models"
    for rel, files in (
        ("asr/qwen3-asr-1.7b-hf", ("config.json", "model.safetensors")),
        ("asr/sensevoice-small-int8", ("model.int8.onnx", "tokens.txt")),
    ):
        d = models_root / rel
        d.mkdir(parents=True)
        for fname in files:
            (d / fname).write_bytes(b"ok")

    envs_dir = tmp_path / "envs"
    for env_name in ("asr-cpu", "asr-torch-cuda"):
        env_root = envs_dir / env_name
        py_exe = env_root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        py_exe.parent.mkdir(parents=True)
        py_exe.write_bytes(b"fake-py")
        (env_root / "pyvenv.cfg").write_text("home = placeholder\n", encoding="utf-8")

    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")

    class _StubTelemetry:
        def read_global_vram_mib(self) -> GlobalVramReading:
            return GlobalVramReading(
                total_mib=12288.0,
                used_mib=1000.0,
                free_mib=11288.0,
                gpu_name="Synthetic Test GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    cfg = GatewayConfig(
        data_dir=tmp_path,
        models_dir=models_root,
        envs_dir=envs_dir,
        ffmpeg_path=fake_ffmpeg,
    )
    arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StubTelemetry())
    env_mgr = ComponentEnvManager(envs_dir=envs_dir)
    runner = SubprocessAsrWorkerRunner(config=cfg, vram_arbitrator=arb, env_manager=env_mgr)

    req_torch = AsrJobRequest(job_id="job-qwen-env", media_path="clip.ts", engine=AsrEngineKind.QWEN3_ASR_TORCH)
    req_cpu = AsrJobRequest(job_id="job-cpu-env", media_path="clip.ts", engine=AsrEngineKind.SENSEVOICE)

    plan_torch = runner.plan_worker_launch(req_torch)
    plan_cpu = runner.plan_worker_launch(req_cpu)
    for plan in (plan_torch, plan_cpu):
        assert plan.env["HF_HUB_OFFLINE"] == "1"
        assert plan.env["TRANSFORMERS_OFFLINE"] == "1"
        assert plan.env["USE_KERNELS"] == "0"
        assert plan.env["TQDM_DISABLE"] == "1"
        assert plan.env["HF_HUB_DISABLE_PROGRESS_BARS"] == "1"
    assert plan_torch.startup_timeout_sec == QWEN3_TORCH_LOAD_TIMEOUT_SEC == 120.0
    assert plan_cpu.startup_timeout_sec == DEFAULT_ASR_LINE_TIMEOUT_SEC == 90.0
    assert runner.effective_line_timeout_sec(req_torch) == 180.0
    assert runner.effective_line_timeout_sec(req_cpu) == 90.0

    # Failing stub worker emits loading_model heartbeat + detailed stderr + error payload -> gateway logs full stderr!
    failing_worker = tmp_path / "failing_worker.py"
    failing_worker.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "assert os.environ.get('HF_HUB_OFFLINE') == '1'",
                "assert os.environ.get('TRANSFORMERS_OFFLINE') == '1'",
                "assert os.environ.get('USE_KERNELS') == '0'",
                "print(json.dumps({'type': 'progress', 'processed_ms': 0, 'total_ms': 0,",
                "                  'progress_ratio': 0.0, 'status': 'loading_model'}), flush=True)",
                "sys.stderr.write('Traceback (synthetic):\\nRuntimeError: synthetic worker boom\\n')",
                "sys.stderr.flush()",
                "print(json.dumps({'type': 'error', 'message': 'synthetic worker boom'}), flush=True)",
                "raise SystemExit(1)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    failing_runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=failing_worker,
        python_override=Path(sys.executable),
    )
    progress_calls: list[tuple[int, int, float]] = []
    with caplog.at_level(logging.INFO, logger="wield.gateway.asr"):
        with pytest.raises(RuntimeError, match="synthetic worker boom"):
            asyncio.run(
                failing_runner.run(
                    req_torch,
                    cancel_event=asyncio.Event(),
                    on_segment=lambda *_a: None,
                    on_progress=lambda p, t, r: progress_calls.append((p, t, r)),
                )
            )

    assert progress_calls == [(0, 0, 0.0)]
    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "job-qwen-env" in combined_logs
    assert "engine=qwen3_asr_torch" in combined_logs
    assert "env=asr-torch-cuda" in combined_logs
    assert "synthetic worker boom" in combined_logs
    assert "Traceback (synthetic):" in combined_logs
    assert arb.status_snapshot().active_slot_ids == ()


def test_whisper_torch_adapter_strict_offline_no_kernels_and_forbids_initial_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #55: `_WhisperTorchAdapter` loads strictly offline, sets use_kernels=False, and NEVER passes prompt."""
    assert asr_worker.normalize_whisper_torch_language("") == "japanese"
    assert asr_worker.normalize_whisper_torch_language("auto") == "japanese"
    assert asr_worker.normalize_whisper_torch_language("ja") == "japanese"
    assert asr_worker.normalize_whisper_torch_language("JP") == "japanese"
    assert asr_worker.normalize_whisper_torch_language("zh") == "chinese"
    assert asr_worker.normalize_whisper_torch_language("en") == "english"

    model_dir = tmp_path / "anime-whisper-hf"
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"model_type": "whisper"}', encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"anime-whisper-weights")

    for var in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "USE_KERNELS"):
        monkeypatch.delenv(var, raising=False)

    trace: dict[str, Any] = {
        "env_at_load": [],
        "from_pretrained": [],
        "processor_calls": [],
        "generate_calls": [],
        "batch_decode_calls": [],
    }

    class _FakeArray:
        def __init__(self, data: list[float]) -> None:
            self._data = list(data)
            self.ndim = 1
            self.size = len(self._data)
            self.shape = (len(self._data),)

        def __len__(self) -> int:
            return len(self._data)

        def reshape(self, *_args: int) -> _FakeArray:
            return self

    class _FakeFeatures:
        def __init__(self, n_samples: int) -> None:
            self.n_samples = n_samples
            self.moved_to: tuple[object, object] | None = None

        def to(self, device: object, dtype: object) -> _FakeFeatures:
            self.moved_to = (device, dtype)
            return self

    class _FakeWhisperProcessor:
        def __call__(self, audio: object, *, sampling_rate: int, return_tensors: str) -> dict[str, _FakeFeatures]:
            trace["processor_calls"].append(
                {
                    "audio_len": len(audio),  # type: ignore[arg-type]
                    "sampling_rate": sampling_rate,
                    "return_tensors": return_tensors,
                }
            )
            return {"input_features": _FakeFeatures(len(audio))}  # type: ignore[arg-type]

        def batch_decode(self, predicted_ids: object, *, skip_special_tokens: bool = False) -> list[str]:
            trace["batch_decode_calls"].append(
                {"predicted_ids": predicted_ids, "skip_special_tokens": skip_special_tokens}
            )
            return ["こんにちは、アニメの世界へようこそ！"]

    class _FakeWhisperModel:
        def __init__(self, device: str, dtype: str) -> None:
            self.device = device
            self.dtype = dtype
            self.eval_called = False
            self.generation_config = SimpleNamespace(forced_decoder_ids=[(1, 50259)])
            self.config = SimpleNamespace(forced_decoder_ids=[(1, 50259)])

        def eval(self) -> None:
            self.eval_called = True

        def generate(self, input_features: object, **kwargs: object) -> list[list[int]]:
            trace["generate_calls"].append({"input_features": input_features, "kwargs": dict(kwargs)})
            return [[50258, 50266, 1234, 50257]]

    loaded_models: list[_FakeWhisperModel] = []

    class _FakeAutoProcessor:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> _FakeWhisperProcessor:
            trace["env_at_load"].append(
                {
                    "HF_HUB_OFFLINE": os.environ.get("HF_HUB_OFFLINE"),
                    "TRANSFORMERS_OFFLINE": os.environ.get("TRANSFORMERS_OFFLINE"),
                    "USE_KERNELS": os.environ.get("USE_KERNELS"),
                }
            )
            trace["from_pretrained"].append(("AutoProcessor", path_str, dict(kwargs)))
            return _FakeWhisperProcessor()

    class _FakeSpeechSeq2Seq:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> _FakeWhisperModel:
            trace["from_pretrained"].append(("AutoModelForSpeechSeq2Seq", path_str, dict(kwargs)))
            model = _FakeWhisperModel(device=str(kwargs["device_map"]), dtype=str(kwargs["dtype"]))
            loaded_models.append(model)
            return model

    fake_torch = SimpleNamespace(
        bfloat16="bf16",
        float16="fp16",
        float32="fp32",
        cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True),
        inference_mode=contextlib.nullcontext,
    )
    fake_transformers = SimpleNamespace(
        AutoProcessor=_FakeAutoProcessor,
        AutoModelForSpeechSeq2Seq=_FakeSpeechSeq2Seq,
    )
    fake_numpy = SimpleNamespace(
        float32="f32",
        asarray=lambda data, dtype=None: _FakeArray(list(data)),
    )

    orig_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name == "torch":
            return fake_torch
        if name == "transformers":
            return fake_transformers
        if name == "numpy":
            return fake_numpy
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)

    # Dispatch via create_asr_engine with an explicit prompt -> MUST be ignored for whisper_torch!
    engine = asr_worker.create_asr_engine(
        "whisper_torch",
        model_dir=model_dir,
        language="auto",
        device="auto",
        prompt="千早爱音, 高松灯 — MUST NOT REACH MODEL.GENERATE",
    )
    rec = engine.recognize([0.05] * 16000, sample_rate=16000)
    assert rec.text == "こんにちは、アニメの世界へようこそ！"
    assert rec.language == "japanese"

    # 1. Hard offline env vars set before from_pretrained, local_files_only=True & use_kernels=False enforced.
    assert trace["env_at_load"] == [{"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "USE_KERNELS": "0"}]
    proc_call = next(kw for name, _p, kw in trace["from_pretrained"] if name == "AutoProcessor")
    model_call = next(kw for name, _p, kw in trace["from_pretrained"] if name == "AutoModelForSpeechSeq2Seq")
    assert proc_call["local_files_only"] is True
    assert model_call["local_files_only"] is True
    assert model_call["use_kernels"] is False
    assert model_call["dtype"] == "bf16"
    assert model_call["device_map"] == "cuda"
    assert loaded_models[0].eval_called is True
    assert loaded_models[0].generation_config.forced_decoder_ids is None
    assert loaded_models[0].config.forced_decoder_ids is None

    # 2. Raw 16kHz float32 PCM fed directly into AutoProcessor (zero librosa/soundfile).
    assert trace["processor_calls"] == [{"audio_len": 16000, "sampling_rate": 16000, "return_tensors": "pt"}]
    gen_call = trace["generate_calls"][-1]
    assert gen_call["input_features"].moved_to == ("cuda", "bf16")
    assert gen_call["kwargs"] == {
        "language": "japanese",
        "task": "transcribe",
        "no_repeat_ngram_size": 0,
        "repetition_penalty": 1.0,
    }
    assert "initial_prompt" not in gen_call["kwargs"]
    assert "prompt_ids" not in gen_call["kwargs"]
    assert trace["batch_decode_calls"][-1]["skip_special_tokens"] is True
    assert "torch" not in sys.modules
    assert "librosa" not in sys.modules
    assert "soundfile" not in sys.modules

    # 3. `asr_worker.main()` emits `loading_model` heartbeat before constructing whisper_torch engine.
    stdout_buf = io.StringIO()
    seen_engine_args: list[dict[str, object]] = []

    def _stub_create_engine(engine_kind: str, **kwargs: Any) -> Any:
        lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert lines and lines[0]["type"] == "progress" and lines[0]["status"] == "loading_model"
        seen_engine_args.append({"engine": engine_kind, **kwargs})
        return SimpleNamespace(recognize=lambda *_a, **_k: asr_worker.AsrRecognitionResult(text=""))

    media_file = tmp_path / "radio.mp4"
    media_file.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")
    monkeypatch.setattr(asr_worker, "create_asr_engine", _stub_create_engine)
    monkeypatch.setattr(asr_worker, "iter_ffmpeg_f32le_chunks", lambda *_a, **_k: iter(()))
    monkeypatch.setattr(sys, "stdout", stdout_buf)

    rc = asr_worker.main(
        [
            "--media",
            str(media_file),
            "--ffmpeg",
            str(fake_ffmpeg),
            "--model-dir",
            str(model_dir),
            "--engine",
            "whisper_torch",
            "--language",
            "ja",
            "--no-vad",
        ]
    )
    assert rc == 0
    assert seen_engine_args[0]["engine"] == "whisper_torch"
    assert seen_engine_args[0]["language"] == "ja"


def test_whisper_torch_vram_3072_reservation_and_prompt_passthrough_vs_stripping(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Issue #55: WHISPER_TORCH reserves 3072 MiB & strips prompt; QWEN3_ASR_TORCH forwards --language ja & --prompt."""
    assert DEFAULT_MODEL_ID_BY_ENGINE[AsrEngineKind.WHISPER_TORCH] == "anime-whisper-hf"
    assert WHISPER_TORCH_VRAM_MIB == 3072.0

    models_root = tmp_path / "models"
    for rel, files in (
        ("asr/anime-whisper-hf", ("config.json", "model.safetensors", "vocab.json")),
        ("asr/qwen3-asr-1.7b-hf", ("config.json", "model.safetensors", "tokenizer.json")),
    ):
        d = models_root / rel
        d.mkdir(parents=True)
        for fname in files:
            (d / fname).write_bytes(b"ok")

    envs_dir = tmp_path / "envs"
    env_root = envs_dir / "asr-torch-cuda"
    py_exe = env_root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_exe.parent.mkdir(parents=True)
    py_exe.write_bytes(b"fake-py")
    (env_root / "pyvenv.cfg").write_text("home = placeholder\n", encoding="utf-8")

    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")

    class _StubTelemetry:
        def __init__(self, total_mib: float, used_mib: float) -> None:
            self.total_mib = total_mib
            self.used_mib = used_mib

        def read_global_vram_mib(self) -> GlobalVramReading:
            return GlobalVramReading(
                total_mib=self.total_mib,
                used_mib=self.used_mib,
                free_mib=max(0.0, self.total_mib - self.used_mib),
                gpu_name="Synthetic Test GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    cfg = GatewayConfig(
        data_dir=tmp_path,
        models_dir=models_root,
        envs_dir=envs_dir,
        ffmpeg_path=fake_ffmpeg,
    )
    env_mgr = ComponentEnvManager(envs_dir=envs_dir)
    arb_8g = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StubTelemetry(8192.0, 1000.0))
    runner = SubprocessAsrWorkerRunner(config=cfg, vram_arbitrator=arb_8g, env_manager=env_mgr)

    hotwords = "千早爱音, 高松灯, 羊宫妃那"
    req_qwen = AsrJobRequest(
        job_id="ja-qwen-1",
        media_path="seiyuu_radio.mp4",
        language="ja",
        engine=AsrEngineKind.QWEN3_ASR_TORCH,
        prompt=f"  {hotwords}  ",
    )
    req_whisper = AsrJobRequest(
        job_id="ja-whisper-1",
        media_path="seiyuu_radio.mp4",
        language="ja",
        engine=AsrEngineKind.WHISPER_TORCH,
        prompt=hotwords,
    )

    # 1. Qwen3-ASR forwards `--language ja` and inline `--prompt=<stripped>` (leading-dash safe).
    plan_qwen = runner.plan_worker_launch(req_qwen)
    assert plan_qwen.env_name == "asr-torch-cuda"
    assert plan_qwen.argv[plan_qwen.argv.index("--language") + 1] == "ja"
    assert f"--prompt={hotwords}" in plan_qwen.argv
    worker_cli_start = plan_qwen.argv.index("--media")
    parsed_qwen = asr_worker.parse_worker_args(plan_qwen.argv[worker_cli_start:])
    assert parsed_qwen.language == "ja"
    assert parsed_qwen.prompt == hotwords

    # P1 regression: leading-dash / Markdown-bullet prompts NEVER crash argparse (`rc=2`)!
    for tricky_prompt in ("-千早爱音\n-高松灯", "--glossary--", "---", "-a -b\n--end"):
        req_dash = AsrJobRequest(
            job_id=f"ja-dash-{abs(hash(tricky_prompt)) % 10000}",
            media_path="seiyuu_radio.mp4",
            language="ja",
            engine=AsrEngineKind.QWEN3_ASR_TORCH,
            prompt=tricky_prompt,
        )
        plan_dash = runner.plan_worker_launch(req_dash)
        assert f"--prompt={tricky_prompt}" in plan_dash.argv
        parsed_dash = asr_worker.parse_worker_args(plan_dash.argv[plan_dash.argv.index("--media") :])
        assert parsed_dash.prompt == tricky_prompt

    # 2. Whisper Torch routes to `envs/asr-torch-cuda`, 3072 MiB VRAM, 120s timeout, offline env, NEVER passes --prompt!
    with caplog.at_level(logging.INFO, logger="wield.gateway.asr"):
        plan_whisper = runner.plan_worker_launch(req_whisper)
    assert plan_whisper.env_name == "asr-torch-cuda"
    assert "asr-torch-cuda" in plan_whisper.argv[0]
    assert plan_whisper.estimated_vram_mib == WHISPER_TORCH_VRAM_MIB == 3072.0
    assert plan_whisper.startup_timeout_sec == QWEN3_TORCH_LOAD_TIMEOUT_SEC == 120.0
    assert plan_whisper.env["HF_HUB_OFFLINE"] == "1"
    assert plan_whisper.env["TRANSFORMERS_OFFLINE"] == "1"
    assert plan_whisper.env["USE_KERNELS"] == "0"
    assert plan_whisper.argv[plan_whisper.argv.index("--language") + 1] == "ja"
    assert "--device" in plan_whisper.argv
    assert "--aligner-dir" not in plan_whisper.argv
    assert not any(arg == "--prompt" or arg.startswith("--prompt=") for arg in plan_whisper.argv)
    assert any("Skipping user ASR prompt for whisper_torch" in rec.getMessage() for rec in caplog.records)

    # 3. End-to-end `run()` reserves 3072 MiB under real Per-Slot Job Object and cleans up active slots!
    fake_worker = tmp_path / "stub_whisper_worker.py"
    fake_worker.write_text(
        "\n".join(
            [
                "import json, sys",
                "assert not any(a == '--prompt' or a.startswith('--prompt=') for a in sys.argv)",
                "seg = {'index': 0, 'start_ms': 0, 'end_ms': 1200, 'text': '声優ラジオテスト', 'tokens': []}",
                "print(json.dumps({'type': 'segment', 'segment': seg, 'processed_ms': 1200, "
                "'total_ms': 1200, 'progress_ratio': 1.0}, ensure_ascii=False), flush=True)",
                "print(json.dumps({'type': 'done', 'segment_count': 1, 'duration_ms': 1200}), flush=True)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    reserved_vram: list[float] = []
    orig_acquire = arb_8g.acquire_slot

    def _spy_acquire(*args: Any, **kwargs: Any) -> Any:
        reserved_vram.append(float(kwargs["estimated_vram_mib"]))
        return orig_acquire(*args, **kwargs)

    arb_8g.acquire_slot = _spy_acquire
    runner_exec = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_8g,
        env_manager=env_mgr,
        worker_script=fake_worker,
        python_override=Path(sys.executable),
    )
    segs: list[TranscriptSegment] = []

    async def _run_job() -> None:
        res = await runner_exec.run(
            req_whisper,
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, _p, _t, _r: segs.append(seg),
            on_progress=lambda _p, _t, _r: None,
        )
        assert res.segment_count == 1

    asyncio.run(_run_job())
    assert reserved_vram == [3072.0]
    assert len(segs) == 1 and segs[0].text == "声優ラジオテスト"
    assert arb_8g.status_snapshot().active_slot_ids == ()

    # 4. Insufficient VRAM (< 3072 MiB) raises InsufficientVramError without spawning worker!
    arb_2g = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StubTelemetry(2048.0, 200.0))
    runner_2g = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_2g,
        env_manager=env_mgr,
        worker_script=fake_worker,
        python_override=Path(sys.executable),
    )
    with pytest.raises(InsufficientVramError):
        asyncio.run(
            runner_2g.run(
                req_whisper,
                cancel_event=asyncio.Event(),
                on_segment=lambda *_a: None,
                on_progress=lambda *_a: None,
            )
        )


def test_gateway_http_endpoint_normalizes_bounds_and_forwards_prompt() -> None:
    """POST /internal/asr/jobs strips prompt, bounds <= 4096 chars, rejects NUL bytes, and delivers to worker runner."""
    captured: list[AsrJobRequest] = []
    done_ev = asyncio.Event()

    class _CapturingRunner:
        async def run(
            self,
            request: AsrJobRequest,
            *,
            cancel_event: asyncio.Event,
            on_segment: Any,
            on_progress: Any,
        ) -> AsrWorkerRunResult:
            del cancel_event, on_segment, on_progress
            captured.append(request)
            if len(captured) >= 2:
                done_ev.set()
            return AsrWorkerRunResult(segment_count=0, duration_ms=0)

    async def _exercise() -> None:
        app = create_gateway_app(GatewayConfig(channel="wield-dev-test"), asr_worker_runner=_CapturingRunner())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            trust_env=False,
        ) as client:
            # 1. Valid stripped Japanese + hotwords payload
            r1 = await client.post(
                GATEWAY_ASR_JOBS_PATH,
                json={
                    "job_id": "http-ja-1",
                    "media_path": "radio.mp4",
                    "language": "ja",
                    "engine": "qwen3_asr_torch",
                    "prompt": "  千早爱音\r\n高松灯  ",
                },
            )
            assert r1.status_code == 202

            # 2. Oversized prompt (> 4096 chars) is cleanly bounded to <= 4096 chars
            r2 = await client.post(
                GATEWAY_ASR_JOBS_PATH,
                json={
                    "job_id": "http-ja-2",
                    "media_path": "radio2.mp4",
                    "language": "ja",
                    "engine": "qwen3_asr_torch",
                    "prompt": "あ" * (MAX_ASR_PROMPT_CHARS + 500),
                },
            )
            assert r2.status_code == 202

            # 3. NUL byte inside prompt is rejected with 422
            r3 = await client.post(
                GATEWAY_ASR_JOBS_PATH,
                json={
                    "job_id": "http-bad-nul",
                    "media_path": "radio3.mp4",
                    "prompt": "bad\x00prompt",
                },
            )
            assert r3.status_code == 422

            await asyncio.wait_for(done_ev.wait(), timeout=2.0)

        await app.state.asr_service.shutdown()

    asyncio.run(_exercise())
    assert len(captured) == 2
    assert captured[0].language == "ja"
    assert captured[0].prompt == "千早爱音\n高松灯"
    assert len(captured[1].prompt) == MAX_ASR_PROMPT_CHARS


def test_whisper_torch_adapter_long_chunking_0d_2d_empty_and_attention_mask() -> None:
    """P2 regression: `_WhisperTorchAdapter` chunks >30s audio, handles empty/0-d/2D safely, & forwards mask."""

    class _SliceableArray:
        def __init__(self, data: list[float], *, ndim: int = 1) -> None:
            self._data = list(data)
            self.ndim = ndim
            self.size = len(self._data)

        def __len__(self) -> int:
            if self.ndim == 0:
                raise TypeError("len() of unsized object")
            return len(self._data)

        def __getitem__(self, item: slice) -> _SliceableArray:
            return _SliceableArray(self._data[item], ndim=1)

        def reshape(self, *_args: int) -> _SliceableArray:
            return _SliceableArray(self._data, ndim=1)

    class _FakeTensor:
        def __init__(self, tag: str) -> None:
            self.tag = tag
            self.moved_args: tuple[object, ...] = ()

        def to(self, *args: object) -> _FakeTensor:
            self.moved_args = args
            return self

    chunk_lengths: list[int] = []
    generate_kwargs_seen: list[dict[str, object]] = []
    decode_index = 0
    chunk_outputs = ["前半三十秒のセリフ", "後半十五秒のセリフ", "二维数组测试"]

    class _MaskCapableProcessor:
        def __call__(
            self,
            audio: _SliceableArray,
            *,
            sampling_rate: int,
            return_tensors: str,
            return_attention_mask: bool = False,
        ) -> dict[str, _FakeTensor]:
            assert sampling_rate == 16000
            assert return_tensors == "pt"
            assert return_attention_mask is True
            chunk_lengths.append(audio.size)
            return {
                "input_features": _FakeTensor(f"feat-{audio.size}"),
                "attention_mask": _FakeTensor(f"mask-{audio.size}"),
            }

        def batch_decode(self, _ids: object, *, skip_special_tokens: bool = False) -> list[str]:
            nonlocal decode_index
            assert skip_special_tokens is True
            text = chunk_outputs[decode_index]
            decode_index += 1
            return [text]

    class _StubModel:
        device = "cuda"
        dtype = "bf16"

        def generate(self, _features: object, **kwargs: object) -> list[list[int]]:
            generate_kwargs_seen.append(dict(kwargs))
            return [[1, 2, 3]]

    def _fake_asarray(data: object, dtype: object = None) -> _SliceableArray:
        del dtype
        if isinstance(data, _SliceableArray):
            return data
        return _SliceableArray(list(data))  # type: ignore[arg-type]

    adapter = asr_worker._WhisperTorchAdapter(
        torch_mod=SimpleNamespace(inference_mode=contextlib.nullcontext),
        numpy_mod=SimpleNamespace(float32="f32", asarray=_fake_asarray),
        processor=_MaskCapableProcessor(),
        model=_StubModel(),
        language="ja",
    )

    # 1. Empty [] and 0-d scalar array return empty cleanly without invoking processor or len() on 0-d!
    assert adapter.recognize([]).text == ""
    assert adapter.recognize(_SliceableArray([0.1], ndim=0)).text == ""
    assert chunk_lengths == []

    # 2. >30s audio (45s @ 16 kHz = 720,000 samples) chunks into [480_000, 240_000] & joins both transcripts!
    long_rec = adapter.recognize([0.02] * 720_000, sample_rate=16000)
    assert chunk_lengths == [480_000, 240_000]
    assert long_rec.text == "前半三十秒のセリフ 後半十五秒のセリフ"
    assert long_rec.language == "japanese"
    assert len(generate_kwargs_seen) == 2
    for gw in generate_kwargs_seen:
        assert "attention_mask" in gw
        assert gw["attention_mask"].moved_args == ("cuda",)  # type: ignore[attr-defined]
        assert "initial_prompt" not in gw
        assert "prompt_ids" not in gw

    # 3. 2D (1, N) array reshapes cleanly to 1D and decodes in a single fast-path chunk.
    rec_2d = adapter.recognize(_SliceableArray([0.05] * 8000, ndim=2), sample_rate=16000)
    assert chunk_lengths == [480_000, 240_000, 8000]
    assert rec_2d.text == "二维数组测试"


def test_summarize_worker_stderr_strips_tqdm_and_ansi() -> None:
    from wield.gateway.asr_service import summarize_worker_stderr

    tqdm_only = (
        "Loading weights:   0%|          | 0/707 [00:00<?, ?it/s]\r"
        "Loading weights:  50%|█████     | 353/707 [00:01<00:01, 200.0it/s]\r"
        "Loading weights: 100%|██████████| 707/707 [00:03<00:00, 191.6it/s]\n"
        "\x1b[?25lmodel.safetensors: 100%|██████████| 3.42G/3.42G [00:10<00:00, 340MB/s]\x1b[?25h\n"
    )
    assert summarize_worker_stderr(tqdm_only) == ""

    # Carriage-return overwrite on the same line keeps only the final segment (drops earlier text on same line).
    cr_overwritten = "stale progress line\rLoading weights: 100%|██████████| 707/707 [00:03<00:00, 191.6it/s]\n"
    assert summarize_worker_stderr(cr_overwritten) == ""

    mixed = tqdm_only + "\x1b[31mRuntimeError: CUDA out of memory while decoding chunk\x1b[0m\n"
    assert summarize_worker_stderr(mixed) == "RuntimeError: CUDA out of memory while decoding chunk"


def test_probe_media_duration_ms_ffprobe_inf_guard_and_ffmpeg_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess as _subprocess

    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    fake_ffmpeg = fake_dir / "ffmpeg.exe"
    fake_ffprobe = fake_dir / "ffprobe.exe"
    fake_ffmpeg.write_bytes(b"")
    fake_ffprobe.write_bytes(b"")

    seen_cmds: list[list[str]] = []

    def _fake_run_ok(cmd: list[str], **_kwargs: object) -> _subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        return _subprocess.CompletedProcess(cmd, 0, stdout="123.456\n", stderr="")

    monkeypatch.setattr(_subprocess, "run", _fake_run_ok)
    assert asr_worker.probe_media_duration_ms(fake_ffmpeg, "-leading-dash.mp4") == 123_456
    assert seen_cmds[-1][-2:] == ["-i", "-leading-dash.mp4"]

    # Non-finite `inf` from ffprobe falls back cleanly to `ffmpeg -hide_banner -nostdin -i` Duration header.
    seen_cmds.clear()

    def _fake_run_inf_then_ffmpeg(cmd: list[str], **_kwargs: object) -> _subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        if "ffprobe" in Path(cmd[0]).name.lower():
            return _subprocess.CompletedProcess(cmd, 0, stdout="inf\n", stderr="")
        return _subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="  Duration: 00:04:12.50, start: 0.000000, bitrate: 1200 kb/s\n",
        )

    monkeypatch.setattr(_subprocess, "run", _fake_run_inf_then_ffmpeg)
    assert asr_worker.probe_media_duration_ms(fake_ffmpeg, "clip.ts") == 252_500
    assert len(seen_cmds) == 2
    assert seen_cmds[1][:4] == [str(fake_ffmpeg), "-hide_banner", "-nostdin", "-i"]


def test_parse_ffmpeg_duration_and_stream_progress_with_dynamic_total_and_empty_segments() -> None:
    assert asr_worker.parse_ffmpeg_duration_ms("  Duration: 01:02:03.50, start: 0.000000") == 3_723_500
    assert asr_worker.parse_ffmpeg_duration_ms("Duration: N/A") == 0

    class _EmptyThenSpeechVad:
        def __init__(self) -> None:
            self._count = 0
            self._buf: list[asr_worker.VadSpeechSegment] = []

        def accept_waveform(self, samples: Any) -> None:
            self._count += 1
            if self._count in (1, 2):
                self._buf.append(asr_worker.VadSpeechSegment(start_sample=self._count * 16000, samples=samples))

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._buf)
            self._buf.clear()
            return out

        def flush(self) -> None:
            return None

    class _EmptyThenTextEngine:
        def __init__(self) -> None:
            self._calls = 0

        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del samples, sample_rate
            self._calls += 1
            if self._calls == 1:
                return asr_worker.AsrRecognitionResult(text="")
            return asr_worker.AsrRecognitionResult(text="测试真实进度条")

    emitted: list[dict[str, object]] = []
    dynamic_total = [0]

    def _chunks():
        yield [0.0] * 16000  # 1s -> empty VAD segment
        dynamic_total[0] = 10_000  # ffmpeg stderr discovered 10s duration
        yield [0.0] * 16000  # 2s -> spoken segment -> 20% progress!
        yield [0.0] * 64000  # 6s -> progress event -> 60% progress!

    seg_count, dur_ms = asr_worker.stream_vad_and_asr(
        pcm_chunks=_chunks(),
        vad_driver=_EmptyThenSpeechVad(),
        engine=_EmptyThenTextEngine(),
        emit=emitted.append,
        total_ms=0,
        total_ms_getter=lambda: dynamic_total[0],
        progress_step_ms=4000,
        heartbeat_interval_sec=0.0,
    )
    assert seg_count == 1
    assert dur_ms == 10_000
    seg_events = [e for e in emitted if e.get("type") == "segment"]
    prog_events = [e for e in emitted if e.get("type") == "progress"]
    assert len(seg_events) == 1
    assert seg_events[0]["total_ms"] == 10_000
    assert float(str(seg_events[0]["progress_ratio"])) >= 0.2
    assert any(float(str(p["progress_ratio"])) >= 0.6 for p in prog_events)


def test_vram_settle_retry_prevents_cascade_oom_after_previous_cuda_worker_release(tmp_path: Path) -> None:
    import time as _time

    from wield.gateway import GatewayEventBus
    from wield.gateway.asr_service import AsrService
    from wield.sdk.events import GatewayEventKind
    from wield.sdk.media_types import TranscriptStatus

    models_dir = tmp_path / "models"
    qwen_dir = models_dir / "asr" / "qwen3-asr-1.7b-hf"
    qwen_dir.mkdir(parents=True)
    (qwen_dir / "config.json").write_text("{}", encoding="utf-8")
    (qwen_dir / "model.safetensors").write_bytes(b"stub")
    vad_file = models_dir / "vad" / "silero_vad_v5.onnx"
    vad_file.parent.mkdir(parents=True)
    vad_file.write_bytes(b"vad")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()

    ok_worker = tmp_path / "ok_worker.py"
    ok_worker.write_text(
        "\n".join(
            [
                "import json",
                "print(json.dumps({'type': 'ready', 'total_ms': 10000}), flush=True)",
                "print(json.dumps({'type': 'progress', 'processed_ms': 5000,",
                "                  'total_ms': 10000, 'progress_ratio': 0.5}), flush=True)",
                "print(json.dumps({'type': 'segment', 'processed_ms': 9000,",
                "                  'total_ms': 10000, 'progress_ratio': 0.9,",
                "                  'segment': {'index': 0, 'start_ms': 1000,",
                "                              'end_ms': 9000, 'text': '恢复成功'}}), flush=True)",
                "print(json.dumps({'type': 'done', 'segment_count': 1, 'duration_ms': 10000}), flush=True)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    class _RecoveringTelemetry:
        def __init__(self) -> None:
            self.calls = 0

        def read_global_vram_mib(self) -> GlobalVramReading:
            self.calls += 1
            # First 2 acquire attempts see lingering WDDM VRAM from the just-exited worker; 3rd sees reclaimed VRAM!
            # (Note: plan_worker_launch also reads VRAM once before acquire_slot.)
            external_used = 7000.0 if self.calls in (2, 3) else 1000.0
            return GlobalVramReading(
                total_mib=12288.0,
                used_mib=external_used,
                free_mib=12288.0 - external_used,
                gpu_name="Synthetic Recovering GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    class _AlwaysBusyTelemetry:
        def read_global_vram_mib(self) -> GlobalVramReading:
            return GlobalVramReading(
                total_mib=12288.0,
                used_mib=10000.0,
                free_mib=2288.0,
                gpu_name="Synthetic Busy GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    cfg = GatewayConfig(
        channel="wield-dev-test",
        data_dir=tmp_path,
        models_dir=models_dir,
        envs_dir=envs_dir,
        ffmpeg_path=fake_ffmpeg,
    )
    arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_RecoveringTelemetry())
    env_mgr = ComponentEnvManager(envs_dir=envs_dir)
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=ok_worker,
        python_override=Path(sys.executable),
        vram_settle_max_wait_sec=1.5,
        vram_settle_poll_sec=0.02,
    )
    # Simulate a CUDA worker having just released milliseconds ago.
    runner._last_cuda_release_monotonic = _time.monotonic()

    bus = GatewayEventBus()
    svc = AsrService(event_bus=bus, worker_runner=runner)

    async def _run() -> list[Any]:
        req = AsrJobRequest(
            job_id="job-vram-settle-01",
            media_path="clip.mp4",
            engine=AsrEngineKind.QWEN3_ASR_TORCH,
            model_id="qwen3-asr-1.7b-hf",
            use_forced_aligner=False,
        )
        svc.submit_job(req, media_key="mk-settle")
        deadline = _time.monotonic() + 10.0
        while _time.monotonic() < deadline:
            prog = svc.get_job("job-vram-settle-01")
            if prog is not None and prog.status == TranscriptStatus.COMPLETED:
                break
            await asyncio.sleep(0.05)
        await svc.shutdown()
        sub = bus.open_subscription(last_event_id=0)
        collected: list[Any] = []
        try:
            while True:
                timed_out, ev = await sub.next_event(timeout=0.05)
                if timed_out or ev is None:
                    break
                collected.append(ev)
        finally:
            sub.close()
        return collected

    events = asyncio.run(_run())
    kinds = [ev.event_type for ev in events]
    assert GatewayEventKind.ASR_JOB_PROGRESS in kinds
    assert GatewayEventKind.ASR_SEGMENT_READY in kinds
    assert GatewayEventKind.ASR_JOB_COMPLETED in kinds
    assert GatewayEventKind.ASR_JOB_FAILED not in kinds

    # Without a recent CUDA release, genuine InsufficientVramError still fails immediately without hanging.
    low_arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_AlwaysBusyTelemetry())
    runner_low = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=low_arb,
        env_manager=env_mgr,
        worker_script=ok_worker,
        python_override=Path(sys.executable),
        vram_settle_max_wait_sec=1.5,
        vram_settle_poll_sec=0.02,
    )
    with pytest.raises(InsufficientVramError):
        asyncio.run(
            runner_low.run(
                AsrJobRequest(
                    job_id="job-vram-real-oom",
                    media_path="clip.mp4",
                    engine=AsrEngineKind.QWEN3_ASR_TORCH,
                    model_id="qwen3-asr-1.7b-hf",
                    use_forced_aligner=False,
                ),
                cancel_event=asyncio.Event(),
                on_segment=lambda *_: None,
                on_progress=lambda *_: None,
            )
        )


def test_subtitle_studio_controller_updates_progress_from_asr_progress_event_and_db_duration(tmp_path: Path) -> None:
    from wield.core.media_store import MediaStore, compute_media_key
    from wield.media.player_protocol import MockMediaPlayerBackend
    from wield.sdk.events import AsrJobProgressEvent, GatewayEvent, GatewayEventKind
    from wield.tools.subtitle_studio.controller import SubtitleStudioController

    store = MediaStore(tmp_path / "workspace.db")
    try:
        vid = tmp_path / "sample.mp4"
        vid.write_bytes(b"DEMO")
        store.scan_directory(tmp_path)
        mk = compute_media_key(vid)
        store.update_media_duration(mk, 120_000)

        ctrl = SubtitleStudioController(media_store=store, player=MockMediaPlayerBackend())
        ctrl._job_media_keys["job-p1"] = mk
        ctrl._active_asr_job_id = "job-p1"
        ctrl._active_asr_media_key = mk

        # Progress event with total_ms=0 falls back to media_store duration_ms (120_000 -> 50% at 60_000)!
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_PROGRESS,
                timestamp_utc="2026-12-10T00:00:00Z",
                sequence=1,
                payload=AsrJobProgressEvent(
                    timestamp_utc="2026-12-10T00:00:00Z",
                    job_id="job-p1",
                    progress_ratio=0.0,
                    processed_ms=60_000,
                    total_ms=0,
                    status="running",
                ),
            )
        )
        assert ctrl.asr_state.active is True
        assert ctrl.asr_state.progress_ratio == pytest.approx(0.5)
        assert ctrl.asr_state.total_ms == 120_000
        assert "50%" in ctrl.asr_state.status_text

        # Stale / finalized progress or started events MUST NOT revive a cancelled/completed job!
        ctrl._mark_job_finalized_locked("job-p1")
        ctrl._active_asr_job_id = None
        ctrl._asr_state = ctrl.asr_state.__class__(active=False)
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_PROGRESS,
                timestamp_utc="2026-12-10T00:00:01Z",
                sequence=2,
                payload=AsrJobProgressEvent(
                    timestamp_utc="2026-12-10T00:00:01Z",
                    job_id="job-p1",
                    progress_ratio=0.75,
                    processed_ms=90_000,
                    total_ms=120_000,
                    status="running",
                ),
            )
        )
        assert ctrl.asr_state.active is False
        ctrl.close()
    finally:
        store.close()


def test_vram_settle_aligner_recovery_and_cancel_during_retry(tmp_path: Path) -> None:
    import time as _time

    from wield.gateway.asr_service import AsrJobCancelledError

    models_dir = tmp_path / "models"
    qwen_dir = models_dir / "asr" / "qwen3-asr-1.7b-hf"
    qwen_dir.mkdir(parents=True)
    (qwen_dir / "config.json").write_text("{}", encoding="utf-8")
    (qwen_dir / "model.safetensors").write_bytes(b"stub")
    aligner_dir = models_dir / "asr" / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir(parents=True)
    (aligner_dir / "config.json").write_text("{}", encoding="utf-8")
    (aligner_dir / "model.safetensors").write_bytes(b"stub")
    vad_file = models_dir / "vad" / "silero_vad_v5.onnx"
    vad_file.parent.mkdir(parents=True)
    vad_file.write_bytes(b"vad")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    envs_dir = tmp_path / "envs"
    envs_dir.mkdir()

    echo_aligner_worker = tmp_path / "echo_aligner_worker.py"
    echo_aligner_worker.write_text(
        "\n".join(
            [
                "import json, sys",
                "has_aligner = '--aligner-dir' in sys.argv",
                "print(json.dumps({'type': 'ready', 'total_ms': 4000}), flush=True)",
                "print(json.dumps({'type': 'segment', 'processed_ms': 4000, 'total_ms': 4000,",
                "                  'progress_ratio': 1.0, 'segment': {'index': 0, 'start_ms': 0,",
                "                  'end_ms': 4000, 'text': 'aligner=' + str(has_aligner)}}), flush=True)",
                "print(json.dumps({'type': 'done', 'segment_count': 1, 'duration_ms': 4000}), flush=True)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    class _AlignerRecoveringTelemetry:
        def __init__(self) -> None:
            self.calls = 0

        def read_global_vram_mib(self) -> GlobalVramReading:
            self.calls += 1
            # Call 1 sees 5800 MiB free (would downgrade aligner); Call 2+ sees 10000 MiB free (reclaimed)!
            used = 5200.0 if self.calls == 1 else 1000.0
            return GlobalVramReading(
                total_mib=12288.0,
                used_mib=used,
                free_mib=12288.0 - used,
                gpu_name="Synthetic GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    cfg = GatewayConfig(
        channel="wield-dev-test",
        data_dir=tmp_path,
        models_dir=models_dir,
        envs_dir=envs_dir,
        ffmpeg_path=fake_ffmpeg,
    )
    arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_AlignerRecoveringTelemetry())
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=ComponentEnvManager(envs_dir=envs_dir),
        worker_script=echo_aligner_worker,
        python_override=Path(sys.executable),
        vram_settle_max_wait_sec=1.5,
        vram_settle_poll_sec=0.02,
    )
    runner._last_cuda_release_monotonic = _time.monotonic()
    seen_texts: list[str] = []
    asyncio.run(
        runner.run(
            AsrJobRequest(
                job_id="job-aligner-recover",
                media_path="clip.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                model_id="qwen3-asr-1.7b-hf",
                use_forced_aligner=True,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_: seen_texts.append(seg.text),
            on_progress=lambda *_: None,
        )
    )
    assert seen_texts == ["aligner=True"]

    # Cancelling while waiting for VRAM settle raises AsrJobCancelledError immediately (never InsufficientVramError).
    class _StuckBusyTelemetry:
        def read_global_vram_mib(self) -> GlobalVramReading:
            return GlobalVramReading(
                total_mib=12288.0,
                used_mib=9000.0,
                free_mib=3288.0,
                gpu_name="Synthetic Busy GPU",
                available=True,
                backend="nvml+pdh",
            )

        def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
            del pids
            return {}

    runner_cancel = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_StuckBusyTelemetry()),
        env_manager=ComponentEnvManager(envs_dir=envs_dir),
        worker_script=echo_aligner_worker,
        python_override=Path(sys.executable),
        vram_settle_max_wait_sec=3.0,
        vram_settle_poll_sec=0.5,
    )
    runner_cancel._last_cuda_release_monotonic = _time.monotonic()

    async def _run_cancel() -> None:
        ev = asyncio.Event()

        async def _trigger() -> None:
            await asyncio.sleep(0.05)
            ev.set()

        t = asyncio.create_task(_trigger())
        try:
            with pytest.raises(AsrJobCancelledError):
                await runner_cancel.run(
                    AsrJobRequest(
                        job_id="job-cancel-settle",
                        media_path="clip.mp4",
                        engine=AsrEngineKind.QWEN3_ASR_TORCH,
                        model_id="qwen3-asr-1.7b-hf",
                        use_forced_aligner=False,
                    ),
                    cancel_event=ev,
                    on_segment=lambda *_: None,
                    on_progress=lambda *_: None,
                )
        finally:
            await t

    t0 = _time.monotonic()
    asyncio.run(_run_cancel())
    assert _time.monotonic() - t0 < 1.0
