"""Headless L1 local AI gateway control plane for Wield.

Architecture hard rules:
- Strictly zero GUI imports (`PySide6`, `PyQt6`, `shiboken6`, `tkinter`, etc.).
- Strictly zero CUDA/AI runtime imports (`torch`, `onnxruntime`, `ctranslate2`, etc.)
  in the control plane; all local compute runs in isolated per-slot worker subprocesses.
"""

from __future__ import annotations

from wield.gateway.app import GatewayHealthResponse, create_gateway_app
from wield.gateway.config import GATEWAY_VERSION, GatewayChannel, GatewayConfig

__all__ = [
    "GATEWAY_VERSION",
    "GatewayChannel",
    "GatewayConfig",
    "GatewayHealthResponse",
    "create_gateway_app",
]
