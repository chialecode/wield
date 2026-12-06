"""Offline ASGI unit tests for `wield.gateway` headless health endpoint."""

from __future__ import annotations

import os

import httpx

from wield.gateway import GATEWAY_VERSION, GatewayConfig, create_gateway_app
from wield.sdk.gateway_types import DEFAULT_GATEWAY_HOST, DEFAULT_GATEWAY_PORT, GATEWAY_HEALTH_PATH


def test_gateway_config_defaults_enforce_loopback_and_no_proxy_env() -> None:
    cfg = GatewayConfig()
    assert cfg.host == DEFAULT_GATEWAY_HOST == "127.0.0.1"
    assert cfg.port == DEFAULT_GATEWAY_PORT == 11480
    assert cfg.channel == "wield-dev"
    assert cfg.privacy_lock is False
    assert cfg.trust_env is False
    assert cfg.version == GATEWAY_VERSION
    assert cfg.instance_id != ""


async def test_gateway_healthz_offline_default_and_custom_config() -> None:
    default_app = create_gateway_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=default_app),
        base_url="http://127.0.0.1",
        trust_env=False,
    ) as client:
        resp = await client.get(GATEWAY_HEALTH_PATH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"] == GATEWAY_VERSION
    assert body["channel"] == "wield-dev"
    assert body["privacy_lock"] is False
    assert body["pid"] == os.getpid()
    assert isinstance(body["instance_id"], str) and body["instance_id"]

    custom_cfg = GatewayConfig(
        channel="wield-dev-test",
        privacy_lock=True,
        instance_id="test-instance-42",
    )
    custom_app = create_gateway_app(custom_cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=custom_app),
        base_url="http://127.0.0.1",
        trust_env=False,
    ) as client:
        resp2 = await client.get(GATEWAY_HEALTH_PATH)

    assert resp2.status_code == 200
    assert resp2.json() == {
        "status": "ok",
        "version": GATEWAY_VERSION,
        "channel": "wield-dev-test",
        "privacy_lock": True,
        "pid": os.getpid(),
        "instance_id": "test-instance-42",
    }
