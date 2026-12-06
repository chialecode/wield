"""Isolated compute worker scripts executed in per-slot child processes."""

from __future__ import annotations

from pathlib import Path

ASR_WORKER_SCRIPT: Path = Path(__file__).resolve().with_name("asr_worker.py")

__all__ = ["ASR_WORKER_SCRIPT"]
