"""Unit & offscreen GUI tests for zero-copy read-only external local GGUF model directory mounts.

Verifies:
1. Scanning nested external directories (Ollama / LM Studio / custom folders) groups split shards
   (`*-00001-of-00003.gguf`) into a single `LocalLlmModelRecord` with summed `size_bytes`, parses
   GGUF v3 metadata safely, tolerates corrupt/truncated `.gguf` files without crashing, and ignores
   symlinks / temp `.part` files.
2. Hard safety fence (`ReadOnlyAssetError`): every record from a mounted directory carries
   `readonly=True` and `mount_id`, and ANY attempt to delete or overwrite a mounted file raises
   `ReadOnlyAssetError` leaving 100% of files intact.
3. Removing a mount (`remove_readonly_model_mount` and UI "移除挂载") ONLY removes the index entry
   from `config.toml` and NEVER deletes, moves, or modifies any `.gguf` file on disk!
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import struct
import subprocess
import sys
from typing import cast

import pytest

from wield.core.config import (
    ConfigManager,
    ReadonlyModelMountEntry,
    config_path_for,
    load_config,
)
from wield.core.paths import WieldPaths, resolve_paths
from wield.media.downloader import AssetDownloader, ReadOnlyAssetError
from wield.media.llm_catalog import LLM_READY_STATUS_HINT_ZH
from wield.media.local_llm_scanner import (
    assert_not_readonly_llm_path,
    is_path_within_readonly_mounts,
    scan_gguf_directory,
    scan_local_llm_models,
)
from wield.platform import NullWindowChromeBackend
from wield.sdk.model_types import AssetKind, ExternalModelMount, ManagedAssetSpec
from wield.tools.model_hub.controller import ModelHubController

_SKIP_NO_EGL_EXIT_CODE = 77


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def _make_paths(tmp_path: Path) -> WieldPaths:
    env = {"WIELD_HOME": str(tmp_path / "wield_home")}
    paths = resolve_paths(channel="wield-dev-test", env=env, source_run=False)
    paths.ensure_dirs()
    return paths


def _build_gguf_v3(
    *,
    architecture: str = "qwen3",
    name: str = "Qwen3-8B",
    size_label: str = "8B",
    context_length: int = 32768,
    file_type: int = 15,
    extra_pad: bytes = b"\x00" * 128,
) -> bytes:
    def _pstr(text: str) -> bytes:
        raw = text.encode("utf-8")
        return struct.pack("<Q", len(raw)) + raw

    kvs = [
        _pstr("general.architecture") + struct.pack("<I", 8) + _pstr(architecture),
        _pstr("general.name") + struct.pack("<I", 8) + _pstr(name),
        _pstr("general.size_label") + struct.pack("<I", 8) + _pstr(size_label),
        _pstr("general.file_type") + struct.pack("<I", 4) + struct.pack("<I", file_type),
        _pstr(f"{architecture}.context_length") + struct.pack("<I", 4) + struct.pack("<I", context_length),
    ]
    return b"GGUF" + struct.pack("<IQQ", 3, 2, len(kvs)) + b"".join(kvs) + extra_pad


def _create_offscreen_qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    runner = (
        "import importlib.util, os, pathlib, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('WIELD_QUIET', '1')\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    msg = str(exc)\n"
        "    if sys.platform.startswith('linux') and ('libEGL.so.1' in msg or 'libGL.so.1' in msg):\n"
        "        print(f'headless Linux runner lacks EGL for PySide6: {msg}')\n"
        f"        raise SystemExit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "spec = importlib.util.spec_from_file_location('_wield_ro_mounts_gui_child', sys.argv[1])\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "getattr(mod, sys.argv[2])(pathlib.Path(sys.argv[3]))\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_QUIET"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", runner, str(Path(__file__).resolve()), func_name, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        timeout=60.0,
        check=False,
    )
    if proc.returncode == _SKIP_NO_EGL_EXIT_CODE and sys.platform.startswith("linux"):
        pytest.skip(proc.stdout.strip() or "headless Linux runner lacks EGL for PySide6")
    if proc.returncode != 0:
        detail = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
        pytest.fail(f"Isolated GUI test {func_name} exited with {proc.returncode}:\n{detail}")


# =============================================================================
# 1. Pure-Python Scanner, Split Shards, Hard Safety Fence & Index-Only Unmount
# =============================================================================


def test_readonly_mount_nested_split_shards_corrupt_tolerance_and_symlink_guard(tmp_path: Path) -> None:
    ext_root = tmp_path / "external_lmstudio_models"
    nested_qwen = ext_root / "Qwen" / "Qwen2.5-7B-Instruct-GGUF"
    nested_ds = ext_root / "DeepSeek"
    nested_qwen.mkdir(parents=True)
    nested_ds.mkdir(parents=True)

    # 3-shard split GGUF inside nested subdirectory
    shard1 = nested_qwen / "qwen2.5-7b-instruct-q4_k_m-00001-of-00003.gguf"
    shard2 = nested_qwen / "qwen2.5-7b-instruct-q4_k_m-00002-of-00003.gguf"
    shard3 = nested_qwen / "qwen2.5-7b-instruct-q4_k_m-00003-of-00003.gguf"
    shard1.write_bytes(
        _build_gguf_v3(architecture="qwen2", name="Qwen2.5-7B-Instruct", size_label="7B", extra_pad=b"A" * 512)
    )
    shard2.write_bytes(b"SHARD2-" * 256)
    shard3.write_bytes(b"SHARD3-" * 128)

    # Single GGUF file in another nested folder
    single = nested_ds / "DeepSeek-R1-Distill-Qwen-7B-Q5_K_M.gguf"
    single.write_bytes(
        _build_gguf_v3(architecture="qwen2", name="DeepSeek-R1-7B", size_label="7B", context_length=65536, file_type=17)
    )

    # Corrupt/truncated .gguf must NEVER crash scanner
    corrupt = ext_root / "broken-Q4_K_M.gguf"
    corrupt.write_bytes(b"NOT_A_GGUF_HEADER")

    # Ignored artifacts: .wield.part, .tmp, zero-byte .gguf, and .wield-staging directory
    (ext_root / "partial.gguf.wield.part").write_bytes(b"PARTIAL")
    (ext_root / "temp.tmp").write_bytes(b"TMP")
    (ext_root / "empty.gguf").write_bytes(b"")
    staging = ext_root / "wip.wield-staging"
    staging.mkdir()
    (staging / "ignored.gguf").write_bytes(_build_gguf_v3())

    # Attempt symlink escape outside mount (skip cleanly if OS forbids unprivileged symlink creation)
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    outside_gguf = outside_dir / "escape-Q4_K_M.gguf"
    outside_gguf.write_bytes(_build_gguf_v3(name="Escaped"))
    symlink_created = False
    try:
        (ext_root / "linked_escape.gguf").symlink_to(outside_gguf)
        symlink_created = True
    except OSError:
        symlink_created = False

    records = scan_gguf_directory(ext_root, mount_id="lmstudio", source="readonly_mount", readonly=False)
    # Even if caller passes readonly=False, mount_id forces readonly=True!
    assert all(rec.readonly is True for rec in records)
    assert all(rec.mount_id == "lmstudio" for rec in records)
    assert all(rec.source == "readonly_mount" for rec in records)
    if symlink_created:
        assert all("Escaped" not in rec.display_name and "escape" not in rec.primary_path.lower() for rec in records)

    # 3 expected records: 1 merged 3-shard Qwen2.5, 1 single DeepSeek, 1 gracefully-handled corrupt .gguf
    assert len(records) == 3

    split_rec = next(r for r in records if len(r.shard_paths) == 3)
    assert split_rec.primary_path == str(shard1.resolve())
    assert split_rec.shard_paths == (str(shard1.resolve()), str(shard2.resolve()), str(shard3.resolve()))
    assert split_rec.size_bytes == shard1.stat().st_size + shard2.stat().st_size + shard3.stat().st_size
    assert split_rec.quant_label == "Q4_K_M"
    assert split_rec.architecture == "qwen2"
    assert split_rec.parameter_label == "7B"

    single_rec = next(r for r in records if r.quant_label == "Q5_K_M")
    assert single_rec.primary_path == str(single.resolve())
    assert single_rec.shard_paths == (str(single.resolve()),)
    assert single_rec.context_length == 65536
    assert single_rec.architecture == "qwen2"


def test_readonly_mount_hard_safety_fence_and_index_only_removal_preserves_all_files(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('# keep my mount comment\ntheme = "dark"\n', encoding="utf-8")

    # External Ollama / LM Studio GGUF directory with nested split shards
    user_dir = tmp_path / "my_ollama_ggufs"
    sub = user_dir / "qwen3"
    sub.mkdir(parents=True)
    f1 = sub / "qwen3-8b-q4_k_m-00001-of-00002.gguf"
    f2 = sub / "qwen3-8b-q4_k_m-00002-of-00002.gguf"
    f3 = user_dir / "standalone-Q8_0.gguf"
    f1.write_bytes(_build_gguf_v3(name="Qwen3-8B", size_label="8B"))
    f2.write_bytes(b"SHARD-TWO-DATA" * 128)
    f3.write_bytes(_build_gguf_v3(name="Standalone", size_label="4B", file_type=7))

    original_hashes = {f: _sha256_file(f) for f in (f1, f2, f3)}

    # Model contracts reject readonly=False
    with pytest.raises(ValueError, match="readonly"):
        ReadonlyModelMountEntry(mount_id="bad", path=str(user_dir), readonly=False)
    with pytest.raises(ValueError, match="readonly=True"):
        ExternalModelMount(mount_id="bad", path=str(user_dir), readonly=False)

    ctrl = ModelHubController(paths)
    mount = ctrl.add_readonly_model_mount(user_dir, label="本地 Ollama 权重")
    assert mount.readonly is True
    assert mount.discovered_count == 2  # 1 grouped 2-shard model + 1 single model
    assert mount.total_size_bytes == sum(f.stat().st_size for f in (f1, f2, f3))

    # Persisted cleanly in config.toml while preserving comments
    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert "# keep my mount comment" in raw_toml
    assert "[[readonly_model_mounts]]" in raw_toml
    loaded = load_config(cfg_path)
    assert len(loaded.readonly_model_mounts) == 1
    assert loaded.readonly_model_mounts[0].readonly is True
    assert loaded.readonly_model_mounts[0].mount_id == mount.mount_id

    mounted_records = ctrl.list_local_llm_models(readonly_only=True)
    assert len(mounted_records) == 2
    assert all(r.readonly is True and r.mount_id == mount.mount_id for r in mounted_records)

    # Hard safety fence blocks EVERY deletion attempt on mounted records & paths!
    assert is_path_within_readonly_mounts(f1, [mount]) is True
    with pytest.raises(ReadOnlyAssetError):
        assert_not_readonly_llm_path(f1, [mount])
    for rec in mounted_records:
        with pytest.raises(ReadOnlyAssetError):
            ctrl.delete_local_llm_model(rec.model_id)
        with pytest.raises(ReadOnlyAssetError):
            ctrl.delete_local_llm_model(rec.primary_path)
    with pytest.raises(ReadOnlyAssetError):
        ctrl.delete_local_llm_model(f2)

    # Downloader hard fence also refuses deleting a managed spec pointing inside the mount
    ro_spec = ManagedAssetSpec(
        asset_id="test-ro-target",
        kind=AssetKind.LLM_MODEL,
        display_name="RO Target",
        relative_target="models/llm/ro-target",
    )
    ro_paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(tmp_path / "ro_home"), "WIELD_MODELS_DIR": str(user_dir)},
        source_run=False,
    )
    ro_dl = AssetDownloader(ro_paths, readonly_mounts=[user_dir], catalog=(ro_spec,))
    with pytest.raises(ReadOnlyAssetError):
        ro_dl.delete_asset(ro_spec)

    # Bidirectional containment guard: deleting a parent managed directory that contains a nested
    # read-only mount MUST also be refused so `shutil.rmtree` can never wipe the nested mount!
    parent_target = ro_paths.models / "llm" / "parent-container"
    nested_mount = parent_target / "nested_ro_dir"
    nested_mount.mkdir(parents=True, exist_ok=True)
    nested_gguf = nested_mount / "keep-me.gguf"
    nested_gguf.write_bytes(b"PROTECTED-NESTED-MOUNT")
    parent_spec = ManagedAssetSpec(
        asset_id="test-parent-container",
        kind=AssetKind.LLM_MODEL,
        display_name="Parent Container",
        relative_target="models/llm/parent-container",
    )
    nested_dl = AssetDownloader(ro_paths, readonly_mounts=[nested_mount], catalog=(parent_spec,))
    assert nested_dl.is_readonly_path(parent_target) is True
    with pytest.raises(ReadOnlyAssetError):
        nested_dl.delete_asset(parent_spec)
    assert nested_gguf.read_bytes() == b"PROTECTED-NESTED-MOUNT"

    # Fail-closed precedence: if a mount overlaps <models_dir>/llm, records stay readonly=True
    overlap_records, _ = scan_local_llm_models(
        user_dir,
        [ReadonlyModelMountEntry(mount_id="overlap", path=str(user_dir), readonly=True)],
    )
    assert overlap_records and all(r.readonly is True for r in overlap_records)

    # Removing the mount ONLY deletes the index entry in config.toml — 100% of disk files remain untouched!
    assert ctrl.remove_readonly_model_mount(mount.mount_id) is True
    assert load_config(cfg_path).readonly_model_mounts == []
    assert ctrl.list_readonly_mounts() == []
    assert ctrl.list_local_llm_models(readonly_only=True) == []
    assert "# keep my mount comment" in cfg_path.read_text(encoding="utf-8")

    # Verify 100% of original .gguf files still exist with bit-for-bit identical SHA-256!
    for file_path, expected_hash in original_hashes.items():
        assert file_path.is_file(), f"Original user GGUF file was unexpectedly removed: {file_path}"
        assert _sha256_file(file_path) == expected_hash


# =============================================================================
# 2. Offscreen Qt GUI Test: Mount Picker, Readonly Badge & Index-Only Unmount
# =============================================================================


def _gui_case_readonly_mount_picker_badge_and_safe_unmount(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QAbstractButton

    from wield.tools.model_hub import ModelHubModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)

    ext_folder = tmp_path / "lm_studio_cache"
    ext_folder.mkdir(parents=True)
    gguf_a = ext_folder / "Qwen3-4B-Q4_K_M-00001-of-00002.gguf"
    gguf_b = ext_folder / "Qwen3-4B-Q4_K_M-00002-of-00002.gguf"
    gguf_a.write_bytes(_build_gguf_v3(name="Qwen3-4B", size_label="4B", context_length=32768))
    gguf_b.write_bytes(b"SHARD-B-CONTENT-" * 64)
    hash_a = _sha256_file(gguf_a)
    hash_b = _sha256_file(gguf_b)

    mgr = ConfigManager(config_path_for(paths))
    ctrl = ModelHubController(paths, config_manager=mgr)
    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    opened_dirs: list[Path] = []
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    hub = ModelHubModule(
        paths=paths,
        theme=theme,
        controller=ctrl,
        directory_opener=opened_dirs.append,
        mount_dir_picker=lambda _title, _start: str(ext_folder),
        delete_confirmer=lambda _t, _b: True,
    )
    hub.register_on(win)
    win.activate_module("model_hub")
    win.show()
    qapp.processEvents()

    # 1. Click "挂载本地 GGUF 目录..." -> scans read-only, displays badge & honest status!
    hub.right_sidebar.add_readonly_mount_button.click()
    qapp.processEvents()

    mounts = ctrl.list_readonly_mounts()
    assert len(mounts) == 1
    mount_id = mounts[0].mount_id
    assert mounts[0].discovered_count == 1  # 2 shards grouped into 1 record!

    # Switch to 大模型工作台 / llm_model filter -> mounted card is shown with 只读外部目录 badge
    hub.left_sidebar.app_button("ai_workbench").click()
    qapp.processEvents()
    visible_mounted = hub.main_panel.visible_mounted_llm_ids()
    assert len(visible_mounted) == 1
    mounted_card = hub.main_panel.mounted_llm_card_for(visible_mounted[0])
    assert mounted_card is not None
    assert "只读外部目录" in mounted_card.badge_label.text()
    assert "2 分片" in mounted_card.meta_label.text()
    assert LLM_READY_STATUS_HINT_ZH in mounted_card.status_hint_label.text()
    # Mounted card has ZERO "删除" file button — only "打开目录" and "移除挂载"!
    card_btn_texts = [btn.text() for btn in mounted_card.findChildren(QAbstractButton)]
    assert "移除挂载" in card_btn_texts
    assert all("删除" not in text for text in card_btn_texts)

    # Accessibility & >=32x32 hit-target audit with mounted section & sidebar mount row visible!
    for pane in (hub.left_sidebar, hub.main_panel, hub.right_sidebar):
        for btn in pane.findChildren(QAbstractButton):
            if not btn.isVisibleTo(pane):
                continue
            assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
            assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
            assert max(btn.width(), btn.minimumWidth()) >= 32
            assert max(btn.height(), btn.minimumHeight()) >= 32

    # 2. Click "移除挂载" in right sidebar -> removes config index ONLY; original files untouched!
    remove_btn = hub.right_sidebar.readonly_mount_remove_button(mount_id)
    assert remove_btn is not None
    remove_btn.click()
    qapp.processEvents()

    assert load_config(config_path_for(paths)).readonly_model_mounts == []
    assert hub.main_panel.visible_mounted_llm_ids() == []
    assert gguf_a.is_file() and _sha256_file(gguf_a) == hash_a
    assert gguf_b.is_file() and _sha256_file(gguf_b) == hash_b

    hub.shutdown()
    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_readonly_model_mounts_ui_picker_badge_and_safe_unmount(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_readonly_mount_picker_badge_and_safe_unmount", tmp_path)
