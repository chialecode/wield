"""Unified CLI entrypoint skeleton for Wield.

Enforces the official Fixed Selective Standalone list via `wield.sdk.manifest`:
only the eight statically registered standalone tool IDs are accepted by `--tool`;
all `dock_only` management modules and unknown IDs are rejected with a non-zero exit code.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import sys

from wield.core.paths import Channel, resolve_paths
from wield.sdk.manifest import (
    get_tool_manifest,
    is_standalone_tool,
    list_tool_manifests,
)
from wield.version import __version__


def build_parser() -> argparse.ArgumentParser:
    """Construct the unified CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="wield",
        description="Wield Integrated Extensible Local Dock — unified CLI entrypoint.",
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Wield CLI entrypoint and return a standard process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.version:
        print(f"wield {__version__}")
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
            paths = resolve_paths(channel=channel)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(
            f"wield {__version__}: tool={manifest.tool_id} mode={manifest.standalone_mode} "
            f"layer={manifest.process_layer} channel={paths.channel}"
        )
        return 0

    try:
        paths = resolve_paths(channel=channel)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"wield {__version__}: dock ready (channel={paths.channel}, mode={paths.mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
