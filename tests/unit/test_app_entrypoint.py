"""Unit tests for `wield.entrypoint` CLI parsing and fixed standalone enforcement."""

from __future__ import annotations

import json

import pytest

from wield.core.terminal_safety import format_safe_json, sanitize_terminal_text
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
    code = main(["--channel", "wield-sandbox", "--tool", tool_id])
    captured = capsys.readouterr()
    assert code == 0
    assert f"tool={tool_id}" in captured.out
    assert "channel=wield-sandbox" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("tool_id", ["ai_workbench", "model_hub", "settings_center"])
def test_tool_flag_rejects_dock_only_modules(
    tool_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["--channel", "wield-sandbox", "--tool", tool_id])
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


def test_terminal_control_character_sanitizer_escapes_c0_del_c1_and_preserves_utf8() -> None:
    raw = "字幕\x1b[31mred\x07bell\x7fdel\x9b2Jcsi\x85nel\r\n"
    cleaned = sanitize_terminal_text(raw)
    assert "字幕" in cleaned
    assert "\\x1b[31m" in cleaned
    assert "\\x07" in cleaned
    assert "\\x7f" in cleaned
    assert "\\x9b2J" in cleaned
    assert "\\x85" in cleaned
    assert "\\x0d\\x0a" in cleaned
    for ch in cleaned:
        code = ord(ch)
        assert not (code <= 0x1F or code == 0x7F or 0x80 <= code <= 0x9F)

    # Preserve newlines when requested while still stripping ESC/BEL/C1
    multiline = sanitize_terminal_text("ok\n\x1b[2J\t\x07\x9bH", preserve_newlines=True)
    assert "\n" in multiline and "\t" in multiline
    assert "\x1b" not in multiline and "\x07" not in multiline and "\x9b" not in multiline

    encoded_json = format_safe_json({"title": "a\x1b]0;spoof\x07b", "nested": ["\x9b31m"]})
    assert "\x1b" not in encoded_json and "\x07" not in encoded_json and "\x9b" not in encoded_json
    parsed = json.loads(encoded_json)
    assert parsed["title"] == "a\\x1b]0;spoof\\x07b"
    assert parsed["nested"] == ["\\x9b31m"]


def test_cli_text_and_json_outputs_escape_malicious_control_sequences(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    malicious_version = "0.1.0\x1b]0;hijack\x07\x9b2J"
    monkeypatch.setenv("WIELD_APP_VERSION", malicious_version)

    # Text --version escapes C0/C1 sequences
    assert main(["--version"]) == 0
    cap_txt = capsys.readouterr()
    assert "\x1b" not in cap_txt.out and "\x07" not in cap_txt.out and "\x9b" not in cap_txt.out
    assert "\\x1b]0;hijack\\x07\\x9b2J" in cap_txt.out

    # JSON --version emits valid JSON with zero raw control characters
    assert main(["--version", "--json"]) == 0
    cap_ver_json = capsys.readouterr()
    assert "\x1b" not in cap_ver_json.out and "\x07" not in cap_ver_json.out and "\x9b" not in cap_ver_json.out
    ver_obj = json.loads(cap_ver_json.out)
    assert ver_obj["ok"] is True
    assert ver_obj["version"] == "0.1.0\\x1b]0;hijack\\x07\\x9b2J"

    # Malicious --tool input in both text and JSON diagnostic error paths
    evil_tool = "bad\x1b[31m\x07\x9b2Jtool"
    assert main(["--tool", evil_tool]) == 2
    cap_err_txt = capsys.readouterr()
    assert "\x1b" not in cap_err_txt.err and "\x07" not in cap_err_txt.err and "\x9b" not in cap_err_txt.err
    assert "unknown tool_id" in cap_err_txt.err

    assert main(["--tool", evil_tool, "--json"]) == 2
    cap_err_json = capsys.readouterr()
    assert "\x1b" not in cap_err_json.err and "\x07" not in cap_err_json.err and "\x9b" not in cap_err_json.err
    err_obj = json.loads(cap_err_json.err)
    assert err_obj["ok"] is False
    assert "\\x1b[31m" in err_obj["error"]

    # Clean --list-tools --json and default --json outputs
    monkeypatch.delenv("WIELD_APP_VERSION", raising=False)
    assert main(["--list-tools", "--json"]) == 0
    tools_obj = json.loads(capsys.readouterr().out)
    assert tools_obj["ok"] is True
    assert len(tools_obj["tools"]) >= len(STANDALONE_TOOL_IDS)

    assert main(["--channel", "wield-sandbox", "--json"]) == 0
    ready_obj = json.loads(capsys.readouterr().out)
    assert ready_obj["ok"] is True
    assert ready_obj["status"] == "dock_ready"
    assert ready_obj["channel"] == "wield-sandbox"
