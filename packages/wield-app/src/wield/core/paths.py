"""Local-first lowercase channel path resolution and atomic file writes for WIELD.

Resolution precedence (strict):
1. `WIELD_HOME` environment variable (`<WIELD_HOME>/{config,...,documents/exports}`)
2. `.wield-portable` marker next to the application root (`<app_root>/data/...`)
3. Source-run sandbox (`<repo_root>/.local/wield-dev/`, or `<temp_dir>/wield-source-dev/`
   when outside a repository checkout); source-run mode never reads or writes installed
   production `wield` app-data or user-documents directories
4. Standard OS directories:
   - Unified local app data (`%LOCALAPPDATA%\\<channel>\\` on Windows via
     `platformdirs.user_data_path(..., roaming=False)` — no Roaming `%APPDATA%` split)
   - User documents & exports (`<Documents>\\<channel>\\` via Win32
     `SHGetKnownFolderPath(FOLDERID_Documents)` with `WIELD_DOCUMENTS_DIR` override)
   - Isolated rehearsal channel `wield-dev-test` under `<temp_dir>/wield-dev-test/`
     (never touches real `%LOCALAPPDATA%` or `<Documents>`)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import ctypes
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


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


# Windows FOLDERID_Documents: {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
_FOLDERID_DOCUMENTS = _GUID(
    0xFDD39AD0,
    0x238F,
    0x46AF,
    (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7),
)


@dataclass(frozen=True, slots=True)
class WieldPaths:
    """Resolved local-first directory layout for a specific WIELD channel."""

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
    documents: Path
    exports: Path

    def all_directories(self) -> tuple[Path, ...]:
        """Return all eleven managed data and user-document directories in canonical order."""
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
            self.documents,
            self.exports,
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
    raise ValueError(f"Invalid WIELD channel {channel!r}; expected one of {sorted(VALID_CHANNELS)} (strict lowercase).")


def _resolve_windows_documents_root() -> Path | None:
    """Resolve Windows `FOLDERID_Documents` via Win32 `SHGetKnownFolderPath` (`ctypes`)."""
    if sys.platform != "win32":
        return None
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        sh_get = shell32.SHGetKnownFolderPath
        sh_get.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        sh_get.restype = ctypes.c_long
        co_free = ole32.CoTaskMemFree
        co_free.argtypes = [ctypes.c_void_p]
        co_free.restype = None

        path_ptr = ctypes.c_void_p()
        hr = int(sh_get(ctypes.byref(_FOLDERID_DOCUMENTS), 0, None, ctypes.byref(path_ptr)))
        try:
            if hr == 0 and path_ptr.value:
                raw_path = ctypes.wstring_at(path_ptr.value).strip()
                if raw_path:
                    return Path(raw_path)
        finally:
            if path_ptr.value:
                co_free(path_ptr)
    except OSError:
        return None
    return None


def _resolve_os_documents_root() -> Path:
    """Resolve the OS user Documents base directory without environment overrides."""
    win_docs = _resolve_windows_documents_root()
    if win_docs is not None:
        return win_docs.expanduser().resolve()
    return (Path.home() / "Documents").expanduser().resolve()


def resolve_user_documents_root(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the base user Documents directory (honoring `WIELD_DOCUMENTS_DIR` override)."""
    effective_env = env if env is not None else os.environ
    raw_override = effective_env.get("WIELD_DOCUMENTS_DIR", "").strip()
    if raw_override:
        return Path(raw_override).expanduser().resolve()
    return _resolve_os_documents_root()


def _normalized_path_parts(path: Path) -> tuple[str, ...]:
    """Resolve `path` and case-fold each segment for cross-platform containment checks."""
    resolved = path.expanduser().resolve()
    return tuple(part.casefold() for part in resolved.parts)


def _is_same_or_descendant(candidate: Path, protected_root: Path) -> bool:
    """Return True if `candidate` equals or lies inside `protected_root` (case-insensitive)."""
    cand_parts = _normalized_path_parts(candidate)
    root_parts = _normalized_path_parts(protected_root)
    if len(cand_parts) < len(root_parts):
        return False
    return cand_parts[: len(root_parts)] == root_parts


def production_protected_roots(
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return resolved production (`wield`) app-data and user-documents roots."""
    effective_env = env if env is not None else os.environ
    candidates = (
        user_data_path(appname="wield", appauthor=False, roaming=False).resolve(),
        resolve_user_documents_root(effective_env) / "wield",
        _resolve_os_documents_root() / "wield",
    )
    unique: list[Path] = []
    seen: set[tuple[str, ...]] = set()
    for root in candidates:
        resolved = root.expanduser().resolve()
        key = _normalized_path_parts(resolved)
        if key not in seen:
            seen.add(key)
            unique.append(resolved)
    return tuple(unique)


def assert_channel_path_isolated(
    path: Path,
    *,
    channel: Channel,
    mode: PathMode | None = None,
    env: Mapping[str, str] | None = None,
    protected_roots: Sequence[Path] | None = None,
) -> Path:
    """Verify non-production channels and source-run mode never target production `wield` roots.

    Resolves symlinks, parent traversals (`..`), and case variants (`Wield` / `WIELD`).
    Returns the resolved path when isolated, or raises `ValueError` on violation.
    """
    validated_channel = _validate_channel(channel)
    resolved = path.expanduser().resolve()
    if validated_channel == "wield" and mode != "source_dev":
        return resolved

    forbidden = (
        tuple(root.expanduser().resolve() for root in protected_roots)
        if protected_roots is not None
        else production_protected_roots(env=env)
    )
    for prod_root in forbidden:
        if _is_same_or_descendant(resolved, prod_root):
            raise ValueError(
                f"Channel {validated_channel!r} (mode={mode or 'any'}) cannot target production "
                "channel 'wield' app-data or user-documents directory."
            )
    return resolved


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
    documents_base: Path | None = None,
) -> WieldPaths:
    docs_root = documents_base if documents_base is not None else (base / "documents")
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
        documents=docs_root,
        exports=docs_root / "exports",
    )


def _enforce_paths_isolation(paths: WieldPaths, *, env: Mapping[str, str]) -> WieldPaths:
    if paths.channel == "wield" and paths.mode != "source_dev":
        return paths
    protected = production_protected_roots(env=env)
    for directory in (paths.root, *paths.all_directories()):
        assert_channel_path_isolated(
            directory,
            channel=paths.channel,
            mode=paths.mode,
            env=env,
            protected_roots=protected,
        )
    return paths


def resolve_paths(
    *,
    channel: Channel = "wield-dev",
    env: Mapping[str, str] | None = None,
    app_root: Path | None = None,
    repo_root: Path | None = None,
    source_run: bool | None = None,
    temp_dir: Path | None = None,
) -> WieldPaths:
    """Resolve WIELD data and user-document directories honoring channel isolation and precedence."""
    validated_channel = _validate_channel(channel)
    effective_env = env if env is not None else os.environ
    resolved_temp = (temp_dir if temp_dir is not None else Path(tempfile.gettempdir())).resolve()

    raw_models = effective_env.get("WIELD_MODELS_DIR", "").strip()
    models_override = Path(raw_models).expanduser().resolve() if raw_models else None

    # 1. Explicit WIELD_HOME override (highest priority)
    raw_home = effective_env.get("WIELD_HOME", "").strip()
    if raw_home:
        home_base = Path(raw_home).expanduser().resolve()
        return _enforce_paths_isolation(
            _build_unified_paths(
                channel=validated_channel,
                mode="env_home",
                base=home_base,
                models_override=models_override,
            ),
            env=effective_env,
        )

    # 2. Portable mode marker next to app_root
    if app_root is not None:
        resolved_app_root = app_root.expanduser().resolve()
        if (resolved_app_root / PORTABLE_MARKER).exists():
            return _enforce_paths_isolation(
                _build_unified_paths(
                    channel=validated_channel,
                    mode="portable",
                    base=resolved_app_root / "data",
                    models_override=models_override,
                ),
                env=effective_env,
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
            return _enforce_paths_isolation(
                _build_unified_paths(
                    channel=validated_channel,
                    mode="source_dev",
                    base=resolved_temp / "wield-dev-test",
                    models_override=models_override,
                ),
                env=effective_env,
            )
        source_base = (
            (effective_repo / ".local" / "wield-dev")
            if effective_repo is not None
            else (resolved_temp / "wield-source-dev")
        )
        return _enforce_paths_isolation(
            _build_unified_paths(
                channel=validated_channel,
                mode="source_dev",
                base=source_base,
                models_override=models_override,
            ),
            env=effective_env,
        )

    # 4. Standard OS directories (with rehearsal channel strictly isolated in temp_dir)
    if validated_channel == "wield-dev-test":
        return _enforce_paths_isolation(
            _build_unified_paths(
                channel=validated_channel,
                mode="system",
                base=resolved_temp / "wield-dev-test",
                models_override=models_override,
            ),
            env=effective_env,
        )

    local_base = user_data_path(appname=validated_channel, appauthor=False, roaming=False).resolve()
    documents_base = resolve_user_documents_root(effective_env) / validated_channel
    return _enforce_paths_isolation(
        _build_unified_paths(
            channel=validated_channel,
            mode="system",
            base=local_base,
            models_override=models_override,
            documents_base=documents_base,
        ),
        env=effective_env,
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
