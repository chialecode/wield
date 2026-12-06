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
from collections.abc import Sequence
import os
import sys

from wield.core.lifecycle import (
    request_quit_for_update,
    resolve_launcher_exe,
    resolve_runtime_version,
    run_gui_app,
)
from wield.core.paths import Channel, resolve_paths
from wield.sdk.manifest import (
    get_tool_manifest,
    is_standalone_tool,
    list_tool_manifests,
)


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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Wield entrypoint and return a standard process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    launcher_exe = resolve_launcher_exe()
    app_root = launcher_exe.parent if launcher_exe is not None else None
    runtime_version = resolve_runtime_version(launcher_exe=launcher_exe)

    if args.version:
        print(f"wield {runtime_version}")
        return 0

    if args.list_tools:
        for manifest in list_tool_manifests():
            kind = "standalone" if manifest.is_standalone else "dock-only"
            print(
                f"{manifest.tool_id:<16s} {manifest.standalone_mode:<20s} "
                f"{manifest.process_layer:<3s} {manifest.stage:<6s} ({kind})"
            )
        return 0

    channel: Channel = args.channel

    if args.quit_for_update:
        return request_quit_for_update(channel)

    if args.tool is not None:
        tool_id = str(args.tool).strip()
        try:
            manifest = get_tool_manifest(tool_id)
        except KeyError:
            print(f"error: unknown tool_id {tool_id!r}", file=sys.stderr)
            return 2

        if not is_standalone_tool(manifest.tool_id):
            print(
                f"error: tool {manifest.tool_id!r} is locked to {manifest.standalone_mode!r} "
                "and cannot be launched standalone",
                file=sys.stderr,
            )
            return 2

        try:
            paths = resolve_paths(channel=channel, app_root=app_root)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(
            f"wield {runtime_version}: tool={manifest.tool_id} mode={manifest.standalone_mode} "
            f"layer={manifest.process_layer} channel={paths.channel}"
        )
        return 0

    try:
        paths = resolve_paths(channel=channel, app_root=app_root)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    cli_forced = args.cli or os.environ.get("WIELD_CLI_MODE", "").strip() == "1"
    if not cli_forced and (args.background or args.gui):
        return run_gui_app(
            paths=paths,
            background=bool(args.background),
            version=runtime_version,
            launcher_exe=launcher_exe,
        )

    print(f"wield {runtime_version}: dock ready (channel={paths.channel}, mode={paths.mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
