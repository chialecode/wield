"""Unit tests for `wield.core.paths` channel isolation, precedence, and atomic writes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from wield.core.paths import (
    PORTABLE_MARKER,
    atomic_write_bytes,
    atomic_write_text,
    resolve_paths,
)


def test_wield_home_overrides_portable_source_and_system(tmp_path: Path) -> None:
    app_root = tmp_path / "portable-app"
    app_root.mkdir()
    (app_root / PORTABLE_MARKER).write_text("", encoding="utf-8", newline="\n")

    custom_home = tmp_path / "custom-home"
    custom_models = tmp_path / "external-models"
    paths = resolve_paths(
        channel="wield-dev",
        env={"WIELD_HOME": str(custom_home), "WIELD_MODELS_DIR": str(custom_models)},
        app_root=app_root,
        repo_root=tmp_path / "repo",
        source_run=True,
    )
    assert paths.mode == "env_home"
    assert paths.root == custom_home.resolve()
    assert paths.config == custom_home.resolve() / "config"
    assert paths.secrets == custom_home.resolve() / "secrets"
    assert paths.workspace == custom_home.resolve() / "workspace"
    assert paths.models == custom_models.resolve()
    assert paths.cache == custom_home.resolve() / "cache"
    assert paths.bin == custom_home.resolve() / "bin"
    assert paths.envs == custom_home.resolve() / "envs"
    assert paths.run == custom_home.resolve() / "run"
    assert paths.logs == custom_home.resolve() / "logs"

    paths.ensure_dirs()
    for directory in paths.all_directories():
        assert directory.is_dir()


def test_portable_marker_takes_precedence_over_source_run(tmp_path: Path) -> None:
    app_root = tmp_path / "portable-app"
    app_root.mkdir()
    (app_root / PORTABLE_MARKER).write_text("", encoding="utf-8", newline="\n")

    paths = resolve_paths(
        channel="wield-dev",
        env={},
        app_root=app_root,
        repo_root=tmp_path / "repo",
        source_run=True,
    )
    expected_base = app_root.resolve() / "data"
    assert paths.mode == "portable"
    assert paths.root == expected_base
    assert paths.config == expected_base / "config"
    assert paths.models == expected_base / "models"


def test_source_run_uses_repo_local_sandbox_or_temp_fallback(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    fake_temp = tmp_path / "temp"
    fake_temp.mkdir()

    in_repo = resolve_paths(
        channel="wield-dev",
        env={},
        repo_root=fake_repo,
        source_run=True,
        temp_dir=fake_temp,
    )
    assert in_repo.mode == "source_dev"
    assert in_repo.root == fake_repo.resolve() / ".local" / "wield-dev"
    assert in_repo.config == fake_repo.resolve() / ".local" / "wield-dev" / "config"

    outside_repo = resolve_paths(
        channel="wield-dev",
        env={},
        repo_root=None,
        source_run=True,
        temp_dir=fake_temp,
    )
    assert outside_repo.mode == "source_dev"
    assert outside_repo.root == fake_temp.resolve() / "wield-source-dev"

    # Source-run mode (both explicit and auto-detected inside a source checkout)
    # must never silently resolve installed production `wield` paths.
    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(channel="wield", env={}, repo_root=fake_repo, source_run=True)

    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(channel="wield", env={}, repo_root=fake_repo)

    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(channel="wield", env={})

    # Explicit WIELD_HOME or portable marker still overrides source-run detection safely.
    sandbox_prod = resolve_paths(channel="wield", env={"WIELD_HOME": str(tmp_path / "prod-sandbox")})
    assert sandbox_prod.mode == "env_home"
    assert sandbox_prod.channel == "wield"


def test_lowercase_three_channel_physical_isolation(tmp_path: Path) -> None:
    fake_temp = tmp_path / "temp"
    fake_temp.mkdir()

    prod = resolve_paths(channel="wield", env={}, source_run=False, temp_dir=fake_temp)
    dev = resolve_paths(channel="wield-dev", env={}, source_run=False, temp_dir=fake_temp)
    rehearsal = resolve_paths(channel="wield-dev-test", env={}, source_run=False, temp_dir=fake_temp)

    assert prod.mode == "system"
    assert dev.mode == "system"
    assert rehearsal.mode == "system"

    # All three channels must occupy distinct lowercase directories.
    assert prod.config != dev.config
    assert dev.config != rehearsal.config
    assert prod.config != rehearsal.config
    assert prod.run != dev.run
    assert prod.config.parent.name == "wield"
    assert dev.config.parent.name == "wield-dev"
    assert rehearsal.root == fake_temp.resolve() / "wield-dev-test"

    bad_channel: Any = "Wield"
    with pytest.raises(ValueError, match="strict lowercase"):
        resolve_paths(channel=bad_channel, env={}, source_run=False)


def test_atomic_write_text_preserves_lf_and_protects_existing_file_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "config" / "settings.toml"
    atomic_write_text(target, "line1 = true\r\nline2 = 'ok'\n")
    raw = target.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    assert raw == b"line1 = true\nline2 = 'ok'\n"

    # Existing file must stay intact and leave no temp artifacts when os.replace fails.
    def _boom(_src: object, _dst: object) -> None:
        raise OSError("simulated disk replacement failure")

    monkeypatch.setattr("os.replace", _boom)
    with pytest.raises(OSError, match="simulated disk replacement failure"):
        atomic_write_text(target, "corrupted = true\n")
    assert target.read_bytes() == b"line1 = true\nline2 = 'ok'\n"
    assert [p.name for p in target.parent.iterdir()] == ["settings.toml"]

    # Also test atomic_write_bytes failure cleanup.
    bin_target = tmp_path / "config" / "blob.bin"
    monkeypatch.undo()
    atomic_write_bytes(bin_target, b"\x00\x01\x02")
    assert bin_target.read_bytes() == b"\x00\x01\x02"

    monkeypatch.setattr("os.replace", _boom)
    with pytest.raises(OSError, match="simulated disk replacement failure"):
        atomic_write_bytes(bin_target, b"\xff\xff")
    assert bin_target.read_bytes() == b"\x00\x01\x02"
    assert sorted(p.name for p in target.parent.iterdir()) == ["blob.bin", "settings.toml"]
