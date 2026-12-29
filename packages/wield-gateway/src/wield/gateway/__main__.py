"""Headless detached entrypoint for the L1 Wield local AI gateway (`pythonw -I -X utf8 -m wield.gateway`).

Architecture guarantees:
- Strictly zero GUI/Qt imports (`PySide6`, `PyQt6`, `shiboken6`, `tkinter`, etc.).
- Strictly zero control-plane CUDA/AI imports (`torch`, `onnxruntime`, `sherpa_onnx`, etc.).
- Safe under Windows `pythonw.exe` where `sys.stdout` / `sys.stderr` can be `None` (passes
  `log_config=None` to `uvicorn.Config` and routes logs to `logs/gateway.log` or `NullHandler`).
- Automatically falls back from an occupied preferred port (e.g. `11480`) to an ephemeral
  loopback port (`127.0.0.1:0`) before atomically publishing `<run_dir>/gateway.json`.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import contextlib
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import socket
import sys
import traceback
import uuid

import uvicorn

from wield.gateway.app import create_gateway_app
from wield.gateway.config import (
    GATEWAY_VERSION,
    GatewayChannel,
    GatewayConfig,
    read_runtime_config_overrides,
    remove_gateway_discovery,
    write_gateway_discovery,
)
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    LaunchOrigin,
)
from wield.sdk.vault_types import redact_secrets_in_text

LOGGER = logging.getLogger("wield.gateway")


class GatewaySecretRedactingFilter(logging.Filter):
    """Logging filter scrubbing Bearer tokens, API keys, and URL credentials from gateway logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_secrets_in_text(rendered)
        record.args = None
        if record.exc_text:
            record.exc_text = redact_secrets_in_text(record.exc_text)
        elif record.exc_info:
            exc_type, exc_val, exc_tb = record.exc_info
            if exc_type is not None:
                formatted_exc = "".join(traceback.format_exception(exc_type, exc_val, exc_tb)).rstrip("\n")
                record.exc_text = redact_secrets_in_text(formatted_exc)
        if record.stack_info:
            record.stack_info = redact_secrets_in_text(str(record.stack_info))
        return True


def _ensure_safe_stdio() -> None:
    """Guard against `None` stdio streams under Windows `pythonw.exe`."""
    if sys.stdin is None:
        sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def configure_gateway_logging(logs_dir: Path | None) -> list[logging.Handler]:
    """Configure silent file or null logging with zero console stream assumptions."""
    handlers: list[logging.Handler] = []
    if logs_dir is not None:
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_file = logs_dir / "gateway.log"
            file_handler = RotatingFileHandler(
                log_file,
                maxBytes=5 * 1024 * 1024,
                backupCount=2,
                encoding="utf-8",
                errors="replace",
            )
            file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
            file_handler.addFilter(GatewaySecretRedactingFilter())
            handlers.append(file_handler)
        except OSError:
            handlers.append(logging.NullHandler())
    else:
        handlers.append(logging.NullHandler())

    for logger_name in ("wield.gateway", "uvicorn", "uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(logger_name)
        target.handlers.clear()
        for handler in handlers:
            target.addHandler(handler)
        target.setLevel(logging.INFO)
        target.propagate = False
    return handlers


def bind_loopback_socket(host: str, preferred_port: int) -> tuple[socket.socket, int]:
    """Bind a TCP loopback socket to `(host, preferred_port)`, falling back to ephemeral port `0`."""
    bind_host = host.strip() or DEFAULT_GATEWAY_HOST
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET

    def _open_and_bind(port: int) -> socket.socket:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                exclusive_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive_opt is not None:
                    with contextlib.suppress(OSError):
                        sock.setsockopt(socket.SOL_SOCKET, exclusive_opt, 1)
            elif port != 0:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_host, port))
            sock.set_inheritable(True)
            return sock
        except BaseException:
            sock.close()
            raise

    try:
        sock = _open_and_bind(int(preferred_port))
    except OSError:
        if int(preferred_port) == 0:
            raise
        sock = _open_and_bind(0)

    actual_port = int(sock.getsockname()[1])
    return sock, actual_port


def _detect_bundled_runtime_dirs() -> tuple[Path | None, Path | None]:
    """Infer `$INSTDIR/runtime/python` and `$INSTDIR/runtime/uv.exe` when running in an installed venv."""
    exe_path = Path(os.path.abspath(sys.executable))
    parents = exe_path.parents
    if len(parents) < 4:
        return None, None
    install_root = parents[3]
    runtime_py = install_root / "runtime" / "python"
    py_exe = runtime_py / ("python.exe" if sys.platform == "win32" else "bin/python3")
    resolved_py_dir = runtime_py if py_exe.is_file() else None

    uv_candidate = install_root / "runtime" / ("uv.exe" if sys.platform == "win32" else "uv")
    resolved_uv = uv_candidate if uv_candidate.is_file() else None
    return resolved_py_dir, resolved_uv


def _validate_channel(raw: str) -> GatewayChannel:
    if raw == "wield":
        return "wield"
    if raw == "wield-sandbox":
        return "wield-sandbox"
    if raw == "wield-test":
        return "wield-test"
    raise ValueError(f"Unsupported channel {raw!r}; expected wield, wield-sandbox, or wield-test")


def _validate_launched_by(raw: str) -> LaunchOrigin:
    if raw == "standalone":
        return "standalone"
    if raw == "cli":
        return "cli"
    return "core"


class _DiscoveryUvicornServer(uvicorn.Server):
    """`uvicorn.Server` publishing `run/gateway.json` atomically right after socket startup."""

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        run_dir: Path | None,
        host: str,
        actual_port: int,
        instance_id: str,
        channel: GatewayChannel,
        launched_by: LaunchOrigin,
    ) -> None:
        super().__init__(config)
        self._run_dir = run_dir
        self._discovery_host = host
        self._discovery_port = actual_port
        self._instance_id: str = instance_id
        self._channel: GatewayChannel = channel
        self._launched_by: LaunchOrigin = launched_by

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        bound_port = self._discovery_port
        if self.servers:
            first_socks = getattr(self.servers[0], "sockets", None)
            if first_socks:
                bound_port = int(first_socks[0].getsockname()[1])
        if self._run_dir is not None:
            write_gateway_discovery(
                self._run_dir,
                host=self._discovery_host,
                port=bound_port,
                instance_id=self._instance_id,
                channel=self._channel,
                launched_by=self._launched_by,
            )
        LOGGER.info(
            "L1 gateway listening on http://%s:%d (channel=%s, instance_id=%s, pid=%d)",
            self._discovery_host,
            bound_port,
            self._channel,
            self._instance_id,
            os.getpid(),
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wield.gateway",
        description="Headless detached L1 local AI gateway daemon for Wield.",
    )
    parser.add_argument("--channel", choices=("wield", "wield-sandbox", "wield-test"), default="wield-sandbox")
    parser.add_argument("--host", default=DEFAULT_GATEWAY_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_GATEWAY_PORT)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--models-dir", type=Path, default=None)
    parser.add_argument("--bin-dir", type=Path, default=None)
    parser.add_argument("--envs-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--secrets-dir", type=Path, default=None)
    parser.add_argument("--logs-dir", type=Path, default=None)
    parser.add_argument("--config-file", type=Path, default=None)
    parser.add_argument("--runtime-python-dir", type=Path, default=None)
    parser.add_argument("--uv-path", type=Path, default=None)
    parser.add_argument("--launched-by", choices=("core", "standalone", "cli"), default="core")
    parser.add_argument("--instance-id", default="")
    parser.add_argument("--version", default=GATEWAY_VERSION)
    parser.add_argument("--privacy-lock", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _ensure_safe_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    channel = _validate_channel(str(args.channel))
    launched_by = _validate_launched_by(str(args.launched_by))
    host = str(args.host).strip() or DEFAULT_GATEWAY_HOST
    preferred_port = int(args.port)
    if not (0 <= preferred_port <= 65535):
        raise ValueError(f"Port must be within 0..65535, got {preferred_port}")

    run_dir: Path | None = args.run_dir.expanduser().resolve() if args.run_dir is not None else None
    models_dir: Path | None = args.models_dir.expanduser().resolve() if args.models_dir is not None else None
    bin_dir: Path | None = args.bin_dir.expanduser().resolve() if args.bin_dir is not None else None
    envs_dir: Path | None = args.envs_dir.expanduser().resolve() if args.envs_dir is not None else None
    data_dir: Path | None = args.data_dir.expanduser().resolve() if args.data_dir is not None else None
    secrets_dir: Path | None = args.secrets_dir.expanduser().resolve() if args.secrets_dir is not None else None
    logs_dir: Path | None = args.logs_dir.expanduser().resolve() if args.logs_dir is not None else None
    config_file: Path | None = args.config_file.expanduser().resolve() if args.config_file is not None else None

    if secrets_dir is None and data_dir is not None:
        secrets_dir = data_dir / "secrets"
    if logs_dir is None and data_dir is not None:
        logs_dir = data_dir / "logs"

    handlers = configure_gateway_logging(logs_dir)

    detected_py_dir, detected_uv = _detect_bundled_runtime_dirs()
    runtime_py_dir: Path | None = (
        args.runtime_python_dir.expanduser().resolve() if args.runtime_python_dir is not None else detected_py_dir
    )
    uv_path: Path | None = args.uv_path.expanduser().resolve() if args.uv_path is not None else detected_uv

    overrides = read_runtime_config_overrides(config_file)
    # Fail-closed Privacy Lock: lock if either CLI flag or persisted config.toml requests it.
    effective_privacy_lock = bool(args.privacy_lock or overrides.privacy_lock)
    effective_models_dir = overrides.models_dir if overrides.models_dir is not None else models_dir
    effective_threads = overrides.asr_num_threads if overrides.asr_num_threads is not None else 4
    instance_id = str(args.instance_id).strip() or uuid.uuid4().hex

    sock, actual_port = bind_loopback_socket(host, preferred_port)

    server_ref: list[_DiscoveryUvicornServer] = []

    def _trigger_shutdown() -> None:
        if server_ref:
            server_ref[0].should_exit = True

    gateway_cfg = GatewayConfig(
        host=host,
        port=actual_port,
        channel=channel,
        privacy_lock=effective_privacy_lock,
        trust_env=False,
        version=str(args.version).strip() or GATEWAY_VERSION,
        instance_id=instance_id,
        data_dir=data_dir,
        secrets_dir=secrets_dir,
        models_dir=effective_models_dir,
        envs_dir=envs_dir,
        bin_dir=bin_dir,
        run_dir=run_dir,
        config_file=config_file,
        runtime_python_dir=runtime_py_dir,
        uv_path=uv_path,
        asr_num_threads=effective_threads,
    )
    app = create_gateway_app(gateway_cfg, on_shutdown_requested=_trigger_shutdown)

    uv_config = uvicorn.Config(
        app,
        host=host,
        port=actual_port,
        log_config=None,
        access_log=False,
        use_colors=False,
        lifespan="on",
    )
    server = _DiscoveryUvicornServer(
        uv_config,
        run_dir=run_dir,
        host=host,
        actual_port=actual_port,
        instance_id=instance_id,
        channel=channel,
        launched_by=launched_by,
    )
    server_ref.append(server)

    try:
        server.run(sockets=[sock])
    finally:
        with contextlib.suppress(OSError):
            sock.close()
        if run_dir is not None:
            with contextlib.suppress(OSError):
                remove_gateway_discovery(run_dir, instance_id=instance_id)
        for handler in handlers:
            with contextlib.suppress(Exception):
                handler.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
