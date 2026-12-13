"""Unified CLI & GUI entrypoint for Wield.

Enforces the official Fixed Selective Standalone list via `wield.sdk.manifest`:
only the eight statically registered standalone tool IDs are accepted by `--tool`;
all `dock_only` management modules and unknown IDs are rejected with a non-zero exit code.

Supports `--gui`, `--background`, `--quit-for-update`, and `--cli` modes so
installed channel launchers (`wield.exe` / `wield-dev.exe` / `wield-dev-test.exe`)
share a single deterministic entrypoint without breaking CLI-only invocations.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import os
import sys
from typing import Any, TextIO

from wield.core.lifecycle import (
    request_quit_for_update,
    resolve_launcher_exe,
    resolve_runtime_version,
    run_gui_app,
)
from wield.core.paths import Channel, resolve_paths
from wield.core.terminal_safety import format_safe_json, sanitize_terminal_text
from wield.sdk.manifest import (
    get_tool_manifest,
    is_standalone_tool,
    list_tool_manifests,
)


def _emit_line(text: str, *, stream: TextIO | None = None) -> None:
    target = stream if stream is not None else sys.stdout
    print(sanitize_terminal_text(text), file=target)


def _emit_json(payload: Mapping[str, Any], *, stream: TextIO | None = None) -> None:
    target = stream if stream is not None else sys.stdout
    print(format_safe_json(payload), file=target)


def build_parser() -> argparse.ArgumentParser:
    """Construct the unified CLI/GUI argument parser."""
    parser = argparse.ArgumentParser(
        prog="wield",
        description="Wield Integrated Extensible Local Dock — unified entrypoint.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print the Wield version and exit.",
    )
    parser.add_argument(
        "--channel",
        choices=("wield", "wield-dev", "wield-dev-test"),
        default="wield-dev",
        help="Lowercase runtime channel identity (default: wield-dev).",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="List all built-in tools and their fixed standalone modes.",
    )
    parser.add_argument(
        "--tool",
        metavar="TOOL_ID",
        help="Directly target one of the fixed official standalone tool IDs.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Launch the native Qt Widgets single-instance GUI shell.",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Start quietly directly into the system tray without showing a main window.",
    )
    parser.add_argument(
        "--quit-for-update",
        action="store_true",
        help="Signal the running channel instance to save and exit cleanly (0=ok, 3=busy, 5=unreachable).",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Force non-GUI CLI mode even when launched with --gui.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit sanitized machine-readable JSON output for CLI queries and diagnostics.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Wield entrypoint and return a standard process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(args.json)

    launcher_exe = resolve_launcher_exe()
    app_root = launcher_exe.parent if launcher_exe is not None else None
    runtime_version = resolve_runtime_version(launcher_exe=launcher_exe)

    if args.version:
        if as_json:
            _emit_json({"ok": True, "version": runtime_version})
        else:
            _emit_line(f"wield {runtime_version}")
        return 0

    if args.list_tools:
        manifests = list_tool_manifests()
        if as_json:
            _emit_json(
                {
                    "ok": True,
                    "tools": [
                        {
                            "tool_id": m.tool_id,
                            "standalone_mode": m.standalone_mode,
                            "process_layer": m.process_layer,
                            "stage": m.stage,
                            "standalone": m.is_standalone,
                        }
                        for m in manifests
                    ],
                }
            )
        else:
            for manifest in manifests:
                kind = "standalone" if manifest.is_standalone else "dock-only"
                _emit_line(
                    f"{manifest.tool_id:<16s} {manifest.standalone_mode:<20s} "
                    f"{manifest.process_layer:<3s} {manifest.stage:<6s} ({kind})"
                )
        return 0

    channel: Channel = args.channel

    if args.quit_for_update:
        return request_quit_for_update(channel)

    if args.tool is not None:
        tool_id = str(args.tool).strip()
        safe_tool_id = sanitize_terminal_text(tool_id)
        try:
            manifest = get_tool_manifest(tool_id)
        except KeyError:
            if as_json:
                _emit_json({"ok": False, "error": f"unknown tool_id '{safe_tool_id}'"}, stream=sys.stderr)
            else:
                _emit_line(f"error: unknown tool_id {safe_tool_id!r}", stream=sys.stderr)
            return 2

        if not is_standalone_tool(manifest.tool_id):
            msg = (
                f"tool {manifest.tool_id!r} is locked to {manifest.standalone_mode!r} and cannot be launched standalone"
            )
            if as_json:
                _emit_json({"ok": False, "error": msg, "tool_id": manifest.tool_id}, stream=sys.stderr)
            else:
                _emit_line(f"error: {msg}", stream=sys.stderr)
            return 2

        try:
            paths = resolve_paths(channel=channel, app_root=app_root)
        except ValueError as exc:
            if as_json:
                _emit_json({"ok": False, "error": str(exc)}, stream=sys.stderr)
            else:
                _emit_line(f"error: {exc}", stream=sys.stderr)
            return 2
        if as_json:
            _emit_json(
                {
                    "ok": True,
                    "version": runtime_version,
                    "tool": manifest.tool_id,
                    "mode": manifest.standalone_mode,
                    "layer": manifest.process_layer,
                    "channel": paths.channel,
                }
            )
        else:
            _emit_line(
                f"wield {runtime_version}: tool={manifest.tool_id} mode={manifest.standalone_mode} "
                f"layer={manifest.process_layer} channel={paths.channel}"
            )
        return 0

    try:
        paths = resolve_paths(channel=channel, app_root=app_root)
    except ValueError as exc:
        if as_json:
            _emit_json({"ok": False, "error": str(exc)}, stream=sys.stderr)
        else:
            _emit_line(f"error: {exc}", stream=sys.stderr)
        return 2

    cli_forced = args.cli or os.environ.get("WIELD_CLI_MODE", "").strip() == "1"
    if not cli_forced and (args.background or args.gui):
        return run_gui_app(
            paths=paths,
            background=bool(args.background),
            version=runtime_version,
            launcher_exe=launcher_exe,
        )

    if as_json:
        _emit_json(
            {
                "ok": True,
                "version": runtime_version,
                "status": "dock_ready",
                "channel": paths.channel,
                "mode": paths.mode,
            }
        )
    else:
        _emit_line(f"wield {runtime_version}: dock ready (channel={paths.channel}, mode={paths.mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
