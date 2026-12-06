"""Minimal headless FastAPI factory for the L1 Wield local AI gateway."""

from __future__ import annotations

import os

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from wield.gateway.config import GatewayConfig
from wield.sdk.gateway_types import GATEWAY_HEALTH_PATH, GatewayHealth, HealthStatus


class GatewayHealthResponse(BaseModel):
    """HTTP response schema for `GET /healthz`, aligned with `wield.sdk.GatewayHealth`."""

    model_config = ConfigDict(frozen=True)

    status: HealthStatus
    version: str
    channel: str
    privacy_lock: bool
    pid: int
    instance_id: str = ""


def create_gateway_app(config: GatewayConfig | None = None) -> FastAPI:
    """Create the headless L1 gateway FastAPI application without binding a socket."""
    effective_config = config if config is not None else GatewayConfig()
    app = FastAPI(
        title="Wield Local AI Gateway",
        version=effective_config.version,
        docs_url=None,
        redoc_url=None,
    )
    app.state.config = effective_config

    @app.get(GATEWAY_HEALTH_PATH, response_model=GatewayHealthResponse)
    async def healthz() -> GatewayHealthResponse:
        cfg: GatewayConfig = app.state.config
        contract = GatewayHealth(
            status="ok",
            version=cfg.version,
            channel=cfg.channel,
            privacy_lock=cfg.privacy_lock,
            pid=os.getpid(),
            instance_id=cfg.instance_id,
        )
        return GatewayHealthResponse(
            status=contract.status,
            version=contract.version,
            channel=contract.channel,
            privacy_lock=contract.privacy_lock,
            pid=contract.pid,
            instance_id=contract.instance_id,
        )

    return app
