"""Local-first lowercase channel path resolution and atomic file writes for Wield.

Resolution precedence (strict):
1. `WIELD_HOME` environment variable
2. `.wield-portable` marker next to the application root (`<app_root>/data/...`)
3. Source-run sandbox (`<repo_root>/.local/wield-dev/`, or `<temp_dir>/wield-source-dev/`
   when outside a repository checkout); source-run mode never reads or writes installed
   production `wield` data
4. Standard OS directories (`platformdirs` with lowercase `wield` / `wield-dev`, and
   isolated `<temp_dir>/wield-dev-test/` for installation rehearsal)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import tempfile
from typing import Literal
import uuid

from platformdirs import user_data_path

Channel = Literal["wield", "wield-dev", "wield-dev-test"]
PathMode = Literal["env_home", "portable", "source_dev", "system"]

VALID_CHANNELS: frozenset[str] = frozenset({"wield", "wield-dev", "wield-dev-test"})
PORTABLE_MARKER = ".wield-portable"


@dataclass(frozen=True, slots=True)
class WieldPaths:
    """Resolved local-first directory layout for a specific Wield channel."""

    channel: Channel
    mode: PathMode
    root: Path
    config: Path
    secrets: Path
    workspace: Path
    models: Path
    cache: Path
    bin: Path
    envs: Path
    run: Path
    logs: Path

    def all_directories(self) -> tuple[Path, ...]:
        """Return all nine managed data directories in canonical order."""
        return (
            self.config,
            self.secrets,
            self.workspace,
            self.models,
            self.cache,
            self.bin,
            self.envs,
            self.run,
            self.logs,
        )

    def ensure_dirs(self) -> None:
        """Create all managed directories if they do not exist."""
        for directory in self.all_directories():
            directory.mkdir(parents=True, exist_ok=True)


def _validate_channel(channel: str) -> Channel:
    if channel == "wield":
        return "wield"
    if channel == "wield-dev":
        return "wield-dev"
    if channel == "wield-dev-test":
        return "wield-dev-test"
    raise ValueError(f"Invalid Wield channel {channel!r}; expected one of {sorted(VALID_CHANNELS)} (strict lowercase).")


def _detect_source_repo_root() -> Path | None:
    """Locate the Wield monorepo root when running directly from a source checkout."""
    if getattr(sys, "frozen", False):
        return None
    candidate = Path(__file__).resolve()
    for parent in candidate.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "packages" / "wield-app").is_dir():
            return parent
    return None


def _build_unified_paths(
    *,
    channel: Channel,
    mode: PathMode,
    base: Path,
    models_override: Path | None,
) -> WieldPaths:
    return WieldPaths(
        channel=channel,
        mode=mode,
        root=base,
        config=base / "config",
        secrets=base / "secrets",
        workspace=base / "workspace",
        models=models_override if models_override is not None else (base / "models"),
        cache=base / "cache",
        bin=base / "bin",
        envs=base / "envs",
        run=base / "run",
        logs=base / "logs",
    )


def resolve_paths(
    *,
    channel: Channel = "wield-dev",
    env: Mapping[str, str] | None = None,
    app_root: Path | None = None,
    repo_root: Path | None = None,
    source_run: bool | None = None,
    temp_dir: Path | None = None,
) -> WieldPaths:
    """Resolve Wield data directories honoring channel isolation and precedence rules."""
    validated_channel = _validate_channel(channel)
    effective_env = env if env is not None else os.environ
    resolved_temp = (temp_dir if temp_dir is not None else Path(tempfile.gettempdir())).resolve()

    raw_models = effective_env.get("WIELD_MODELS_DIR", "").strip()
    models_override = Path(raw_models).expanduser().resolve() if raw_models else None

    # 1. Explicit WIELD_HOME override (highest priority)
    raw_home = effective_env.get("WIELD_HOME", "").strip()
    if raw_home:
        home_base = Path(raw_home).expanduser().resolve()
        return _build_unified_paths(
            channel=validated_channel,
            mode="env_home",
            base=home_base,
            models_override=models_override,
        )

    # 2. Portable mode marker next to app_root
    if app_root is not None:
        resolved_app_root = app_root.expanduser().resolve()
        if (resolved_app_root / PORTABLE_MARKER).exists():
            return _build_unified_paths(
                channel=validated_channel,
                mode="portable",
                base=resolved_app_root / "data",
                models_override=models_override,
            )

    # 3. Source-run sandbox (.local/wield-dev/ or temp fallback)
    if source_run is True:
        in_source_run = True
        effective_repo = repo_root.expanduser().resolve() if repo_root is not None else None
    elif source_run is None:
        effective_repo = repo_root.expanduser().resolve() if repo_root is not None else _detect_source_repo_root()
        in_source_run = effective_repo is not None
    else:
        in_source_run = False
        effective_repo = None

    if in_source_run:
        if validated_channel == "wield":
            raise ValueError(
                "Source-run mode cannot target production channel 'wield'; "
                "use channel='wield-dev' or set WIELD_HOME explicitly."
            )
        if validated_channel == "wield-dev-test":
            return _build_unified_paths(
                channel=validated_channel,
                mode="source_dev",
                base=resolved_temp / "wield-dev-test",
                models_override=models_override,
            )
        source_base = (
            (effective_repo / ".local" / "wield-dev")
            if effective_repo is not None
            else (resolved_temp / "wield-source-dev")
        )
        return _build_unified_paths(
            channel=validated_channel,
            mode="source_dev",
            base=source_base,
            models_override=models_override,
        )

    # 4. Standard OS directories (with rehearsal channel isolated in temp_dir)
    if validated_channel == "wield-dev-test":
        return _build_unified_paths(
            channel=validated_channel,
            mode="system",
            base=resolved_temp / "wield-dev-test",
            models_override=models_override,
        )

    roaming_base = user_data_path(appname=validated_channel, appauthor=False, roaming=True)
    local_base = user_data_path(appname=validated_channel, appauthor=False, roaming=False)
    return WieldPaths(
        channel=validated_channel,
        mode="system",
        root=roaming_base,
        config=roaming_base / "config",
        secrets=roaming_base / "secrets",
        workspace=roaming_base / "workspace",
        models=models_override if models_override is not None else (local_base / "models"),
        cache=local_base / "cache",
        bin=local_base / "bin",
        envs=local_base / "envs",
        run=local_base / "run",
        logs=local_base / "logs",
    )


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes via a same-directory temporary file + flush + fsync + os.replace."""
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.wield-tmp")
    try:
        with tmp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text (no BOM, LF line endings) via same-directory os.replace."""
    normalized = text.replace("\r\n", "\n")
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.wield-tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(normalized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
