"""Immutable configuration schema for the headless L1 Wield gateway."""

from __future__ import annotations

from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from wield.sdk.gateway_types import DEFAULT_GATEWAY_HOST, DEFAULT_GATEWAY_PORT

GATEWAY_VERSION = "0.1.0.dev0"
GatewayChannel = Literal["wield", "wield-dev", "wield-dev-test"]


class GatewayConfig(BaseModel):
    """Runtime settings for the headless L1 gateway control plane."""

    model_config = ConfigDict(frozen=True)

    host: str = DEFAULT_GATEWAY_HOST
    port: int = Field(default=DEFAULT_GATEWAY_PORT, ge=0, le=65535)
    channel: GatewayChannel = "wield-dev"
    privacy_lock: bool = False
    trust_env: bool = False
    version: str = GATEWAY_VERSION
    instance_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
