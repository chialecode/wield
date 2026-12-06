"""Unit tests for `wield.entrypoint` CLI parsing and fixed standalone enforcement."""

from __future__ import annotations

import pytest

from wield.entrypoint import main
from wield.sdk.manifest import STANDALONE_TOOL_IDS
from wield.version import __version__


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--version"])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.strip() == f"wield {__version__}"
    assert captured.err == ""


def test_list_tools_includes_standalone_and_dock_only(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--list-tools"])
    captured = capsys.readouterr()
    assert code == 0
    for tool_id in STANDALONE_TOOL_IDS:
        assert tool_id in captured.out
    assert "ai_workbench" in captured.out
    assert "dock-only" in captured.out


@pytest.mark.parametrize("tool_id", sorted(STANDALONE_TOOL_IDS))
def test_tool_flag_accepts_every_fixed_standalone_tool(
    tool_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["--channel", "wield-dev", "--tool", tool_id])
    captured = capsys.readouterr()
    assert code == 0
    assert f"tool={tool_id}" in captured.out
    assert "channel=wield-dev" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("tool_id", ["ai_workbench", "model_hub", "settings_center"])
def test_tool_flag_rejects_dock_only_modules(
    tool_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["--channel", "wield-dev", "--tool", tool_id])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "dock_only" in captured.err


def test_tool_flag_rejects_unknown_tool_id(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--tool", "not_a_real_tool"])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "unknown tool_id" in captured.err


def test_source_run_cli_rejects_production_wield_channel_without_wield_home(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: object,
) -> None:
    monkeypatch.delenv("WIELD_HOME", raising=False)

    code_dock = main(["--channel", "wield"])
    cap_dock = capsys.readouterr()
    assert code_dock == 2
    assert cap_dock.out == ""
    assert "production channel 'wield'" in cap_dock.err

    code_tool = main(["--channel", "wield", "--tool", "snap_pin"])
    cap_tool = capsys.readouterr()
    assert code_tool == 2
    assert cap_tool.out == ""
    assert "production channel 'wield'" in cap_tool.err

    # Explicit WIELD_HOME sandbox permits targeting channel='wield' safely.
    monkeypatch.setenv("WIELD_HOME", str(tmp_path))
    code_sandbox = main(["--channel", "wield", "--tool", "snap_pin"])
    cap_sandbox = capsys.readouterr()
    assert code_sandbox == 0
    assert "channel=wield" in cap_sandbox.out
