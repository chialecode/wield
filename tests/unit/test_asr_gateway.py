"""Quiet offline unit tests for all 9 `sherpa-onnx` ASR engine builders & gateway model-dir resolution."""

from __future__ import annotations

import importlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from wield.gateway import (
    ComponentEnvManager,
    GatewayConfig,
    HardwareTelemetryProvider,
    PerSlotJobManager,
    VramArbitrator,
)
from wield.gateway.asr_service import DEFAULT_MODEL_ID_BY_ENGINE, SubprocessAsrWorkerRunner
from wield.gateway.workers import asr_worker
from wield.sdk.media_types import AsrEngineKind, AsrJobRequest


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
