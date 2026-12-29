"""Unit tests for `wield.core.paths` channel isolation, precedence, and atomic writes."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any

import pytest

from wield.core import paths as paths_mod
from wield.core.paths import (
    PORTABLE_MARKER,
    assert_channel_path_isolated,
    atomic_write_bytes,
    atomic_write_text,
    production_protected_roots,
    resolve_paths,
    resolve_user_documents_root,
)


def test_wield_home_overrides_portable_source_and_system(tmp_path: Path) -> None:
    app_root = tmp_path / "portable-app"
    app_root.mkdir()
    (app_root / PORTABLE_MARKER).write_text("", encoding="utf-8", newline="\n")

    custom_home = tmp_path / "custom-home"
    custom_models = tmp_path / "external-models"
    paths = resolve_paths(
        channel="wield-sandbox",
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
    assert paths.documents == custom_home.resolve() / "documents"
    assert paths.exports == custom_home.resolve() / "documents" / "exports"

    assert len(paths.all_directories()) == 11
    assert paths.documents in paths.all_directories()
    assert paths.exports in paths.all_directories()

    paths.ensure_dirs()
    for directory in paths.all_directories():
        assert directory.is_dir()


def test_portable_marker_takes_precedence_over_source_run(tmp_path: Path) -> None:
    app_root = tmp_path / "portable-app"
    app_root.mkdir()
    (app_root / PORTABLE_MARKER).write_text("", encoding="utf-8", newline="\n")

    paths = resolve_paths(
        channel="wield-sandbox",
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
    assert paths.documents == expected_base / "documents"
    assert paths.exports == expected_base / "documents" / "exports"


def test_source_run_uses_repo_local_sandbox_or_temp_fallback(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    fake_temp = tmp_path / "temp"
    fake_temp.mkdir()
    fake_docs = tmp_path / "docs"
    fake_docs.mkdir()

    in_repo = resolve_paths(
        channel="wield-sandbox",
        env={"WIELD_DOCUMENTS_DIR": str(fake_docs)},
        repo_root=fake_repo,
        source_run=True,
        temp_dir=fake_temp,
    )
    assert in_repo.mode == "source_dev"
    assert in_repo.root == fake_repo.resolve() / ".local" / "sandbox"
    assert in_repo.config == fake_repo.resolve() / ".local" / "sandbox" / "config"
    # Source-run mode must isolate documents inside .local/sandbox and NEVER touch OS Documents.
    assert in_repo.documents == fake_repo.resolve() / ".local" / "sandbox" / "documents"
    assert in_repo.exports == in_repo.documents / "exports"

    outside_repo = resolve_paths(
        channel="wield-sandbox",
        env={"WIELD_DOCUMENTS_DIR": str(fake_docs)},
        repo_root=None,
        source_run=True,
        temp_dir=fake_temp,
    )
    assert outside_repo.mode == "source_dev"
    assert outside_repo.root == fake_temp.resolve() / "wield-source-sandbox"
    assert outside_repo.documents == fake_temp.resolve() / "wield-source-sandbox" / "documents"
    assert outside_repo.exports == outside_repo.documents / "exports"

    rehearsal_src = resolve_paths(
        channel="wield-test",
        env={"WIELD_DOCUMENTS_DIR": str(fake_docs)},
        repo_root=fake_repo,
        source_run=True,
        temp_dir=fake_temp,
    )
    assert rehearsal_src.mode == "source_dev"
    assert rehearsal_src.root == fake_temp.resolve() / "wield-test"
    assert rehearsal_src.documents == fake_temp.resolve() / "wield-test" / "documents"
    assert rehearsal_src.exports == rehearsal_src.documents / "exports"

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
    assert sandbox_prod.documents == (tmp_path / "prod-sandbox").resolve() / "documents"


def test_lowercase_three_channel_physical_isolation_and_unified_local_appdata(tmp_path: Path) -> None:
    fake_temp = tmp_path / "temp"
    fake_temp.mkdir()
    fake_docs = tmp_path / "documents"
    fake_docs.mkdir()
    custom_models = tmp_path / "models-drive"

    doc_env = {"WIELD_DOCUMENTS_DIR": str(fake_docs)}
    prod = resolve_paths(channel="wield", env=doc_env, source_run=False, temp_dir=fake_temp)
    dev = resolve_paths(channel="wield-sandbox", env=doc_env, source_run=False, temp_dir=fake_temp)
    dev_custom_models = resolve_paths(
        channel="wield-sandbox",
        env={**doc_env, "WIELD_MODELS_DIR": str(custom_models)},
        source_run=False,
        temp_dir=fake_temp,
    )
    rehearsal = resolve_paths(channel="wield-test", env=doc_env, source_run=False, temp_dir=fake_temp)

    assert prod.mode == "system"
    assert dev.mode == "system"
    assert rehearsal.mode == "system"

    # Unified local app-data layout: ALL nine app-data dirs share the exact same lowercase root
    # (zero split between %APPDATA% Roaming and %LOCALAPPDATA% Local).
    for item, expected_leaf in ((prod, "wield"), (dev, "wield-sandbox")):
        assert item.root.name == expected_leaf
        for subdir in (
            item.config,
            item.secrets,
            item.workspace,
            item.models,
            item.cache,
            item.bin,
            item.envs,
            item.run,
            item.logs,
        ):
            assert subdir.parent == item.root

    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            expected_local_root = Path(local_appdata).resolve()
            assert prod.root == expected_local_root / "wield"
            assert dev.root == expected_local_root / "wield-sandbox"

    # Models override applies cleanly without splitting the unified app-data root.
    assert dev_custom_models.root == dev.root
    assert dev_custom_models.models == custom_models.resolve()

    # User Documents & exports strictly lowercase per channel; rehearsal stays inside temp_dir.
    assert prod.documents == fake_docs.resolve() / "wield"
    assert prod.exports == fake_docs.resolve() / "wield" / "exports"
    assert dev.documents == fake_docs.resolve() / "wield-sandbox"
    assert dev.exports == fake_docs.resolve() / "wield-sandbox" / "exports"
    assert rehearsal.root == fake_temp.resolve() / "wield-test"
    assert rehearsal.documents == fake_temp.resolve() / "wield-test" / "documents"
    assert rehearsal.exports == fake_temp.resolve() / "wield-test" / "documents" / "exports"

    # All three channels occupy distinct lowercase directories.
    assert len({prod.root, dev.root, rehearsal.root}) == 3
    assert len({prod.documents, dev.documents, rehearsal.documents}) == 3
    assert prod.config != dev.config
    assert prod.run != dev.run

    bad_channel: Any = "Wield"
    with pytest.raises(ValueError, match="strict lowercase"):
        resolve_paths(channel=bad_channel, env=doc_env, source_run=False)


def test_resolve_user_documents_root_override_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_docs = tmp_path / "MyDocs"
    assert resolve_user_documents_root({"WIELD_DOCUMENTS_DIR": str(custom_docs)}) == custom_docs.resolve()

    # Non-Windows / failed Win32 fallback resolves to Path.home() / "Documents"
    monkeypatch.setattr(paths_mod, "_resolve_windows_documents_root", lambda: None)
    assert resolve_user_documents_root({}) == (Path.home() / "Documents").resolve()

    if sys.platform == "win32":
        monkeypatch.undo()
        win_docs = paths_mod._resolve_windows_documents_root()
        assert win_docs is not None
        assert win_docs.is_absolute()


def test_channel_isolation_guard_blocks_production_ancestors_and_case_variants(tmp_path: Path) -> None:
    fake_local = tmp_path / "local"
    fake_docs = tmp_path / "docs"
    prod_local = fake_local / "wield"
    prod_docs = fake_docs / "wield"
    protected = (prod_local, prod_docs)

    # Exact matches, descendants, parent traversals, and case variants MUST be rejected.
    blocked_targets = (
        prod_local,
        prod_local / "config",
        fake_local / "WIELD",
        fake_local / "Wield" / "workspace",
        fake_local / "wield-sandbox" / ".." / "wield" / "logs",
        prod_docs,
        prod_docs / "exports",
        fake_docs / "WIELD" / "exports",
    )
    for ch in ("wield-sandbox", "wield-test"):
        for target in blocked_targets:
            with pytest.raises(ValueError, match="production channel 'wield'"):
                assert_channel_path_isolated(target, channel=ch, protected_roots=protected)

    # Source-run mode rejects targeting production even if channel="wield" is passed directly.
    with pytest.raises(ValueError, match="production channel 'wield'"):
        assert_channel_path_isolated(prod_local, channel="wield", mode="source_dev", protected_roots=protected)

    # Production channel in system mode is permitted to target its own production roots.
    assert assert_channel_path_isolated(prod_local, channel="wield", mode="system", protected_roots=protected) == (
        prod_local.resolve()
    )

    # Sibling lowercase channels (prefix-similar 'wield-sandbox' / 'wield-test') MUST NOT false-positive.
    for safe_target in (fake_local / "wield-sandbox", fake_docs / "wield-sandbox", fake_local / "wield-test"):
        assert assert_channel_path_isolated(safe_target, channel="wield-sandbox", protected_roots=protected) == (
            safe_target.resolve()
        )

    # End-to-end enforcement inside resolve_paths against live production roots.
    live_prod_roots = production_protected_roots(env={"WIELD_DOCUMENTS_DIR": str(fake_docs)})
    live_prod_local = live_prod_roots[0]
    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(live_prod_local)})
    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(live_prod_local.parent / "WIELD" / "sub")})
    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(
            channel="wield-sandbox",
            env={"WIELD_HOME": str(fake_docs / "WIELD"), "WIELD_DOCUMENTS_DIR": str(fake_docs)},
        )
    with pytest.raises(ValueError, match="production channel 'wield'"):
        resolve_paths(
            channel="wield-test",
            env={"WIELD_MODELS_DIR": str(live_prod_local / "models")},
            source_run=False,
            temp_dir=tmp_path / "temp",
        )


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
