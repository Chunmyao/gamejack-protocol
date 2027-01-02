"""Unified GameJack CLI (`gj`).

Subcommands:
- `gj check <uri> [--protocol auto|2|1] [--actors N] [--read-only] [--check-leave] [--skip-origin-check]`
- `gj list [--registry-dir PATH] [--json]`
- `gj mcp [--uri ws://127.0.0.1:8765]` (legacy v1.0 stdio MCP bridge)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from gamejack.check import run_v10_conformance
from gamejack.mcp import run_stdio
from gamejack.v2.check import probe_protocol_version, run_v2_conformance
from gamejack.v2.discovery import list_live_instances


def _cmd_check(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gj check",
        description="Run black-box GameJack conformance checks (auto-detects v2 or legacy v1.0).",
    )
    parser.add_argument("uri", help="WebSocket server URI, e.g. ws://127.0.0.1:8765")
    parser.add_argument(
        "--protocol",
        choices=("auto", "2", "1"),
        default="auto",
        help="Target wire protocol version (default: auto)",
    )
    parser.add_argument(
        "--actors",
        "--players",
        dest="actors",
        type=int,
        default=1,
        help="Number of actor/player slots to connect (default: 1)",
    )
    parser.add_argument(
        "--skip-origin-check",
        action="store_true",
        help="Skip cross-origin WebSocket rejection check",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Skip live state-mutating act check (v2 only)",
    )
    parser.add_argument(
        "--check-leave",
        action="store_true",
        help="Test voluntary leave token revocation at the end (retires actor slot, v2 only)",
    )
    args = parser.parse_args(argv)

    try:
        proto = args.protocol
        if proto == "auto":
            proto = asyncio.run(probe_protocol_version(args.uri))

        if proto == "2":
            result = asyncio.run(
                run_v2_conformance(
                    args.uri,
                    actors=args.actors,
                    skip_origin_check=args.skip_origin_check,
                    read_only=args.read_only,
                    check_leave=args.check_leave,
                )
            )
        else:
            result = asyncio.run(
                run_v10_conformance(
                    args.uri,
                    players=args.actors,
                    skip_origin_check=args.skip_origin_check,
                )
            )
    except Exception as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    for item in result["passed"]:
        print(f"[PASS] {item}")
    print(f"ALL CHECKS PASSED ({len(result['passed'])}/{len(result['passed'])}) [protocol v{proto}]")
    return 0


def _cmd_list(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="gj list",
        description="List live auto-discovered local GameJack v2 game instances.",
    )
    parser.add_argument("--registry-dir", default=None, help="Override discovery directory (default: GJ_REGISTRY_DIR or OS default)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON array")
    args = parser.parse_args(argv)

    instances = list_live_instances(registry_dir=args.registry_dir, prune_stale=True)
    if args.as_json:
        print(json.dumps(instances, ensure_ascii=False, indent=2))
        return 0
    if not instances:
        print("No live GameJack instances discovered.")
        return 0
    for inst in instances:
        mode = f" mode={inst['mode']}" if inst.get("mode") else ""
        print(
            f"- {inst.get('game_id')} ({inst.get('game_name')} v{inst.get('game_version')}) "
            f"uri={inst.get('uri')} pid={inst.get('pid')}{mode}"
        )
    return 0


def _cmd_mcp(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gj mcp", description="Start the legacy stdio MCP bridge for a GJ v1.0 server.")
    parser.add_argument("--uri", default="ws://127.0.0.1:8765", help="Default WebSocket URI (default: ws://127.0.0.1:8765)")
    parser.add_argument(
        "--thought-mode",
        choices=["auto", "required", "off"],
        default="auto",
        help="Control optional action.thought submission: auto (agent decides), required (force on), off (hide & drop).",
    )
    default_session = str(Path(tempfile.gettempdir()) / "gamejack-mcp-session.json")
    parser.add_argument(
        "--session-file",
        default=default_session,
        help=f"Persist reconnect token per URI across MCP restarts (default: {default_session}; pass '' to disable).",
    )
    args = parser.parse_args(argv)
    return run_stdio(
        default_uri=args.uri,
        thought_mode=args.thought_mode,
        session_file=(args.session_file or None),
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print("usage: gj <command> [args...]\n")
        print("GameJack (GJ) developer CLI\n")
        print("commands:")
        print("  check    Run black-box conformance checks against a live server (v2 / auto v1.0).")
        print("  list     List live auto-discovered local GameJack v2 instances.")
        print("  mcp      Start the legacy stdio MCP bridge for a GJ v1.0 server.")
        print("\nRun `gj <command> --help` for command-specific options.")
        return 0

    cmd, rest = args[0], args[1:]
    if cmd == "check":
        return _cmd_check(rest)
    if cmd == "list":
        return _cmd_list(rest)
    if cmd == "mcp":
        return _cmd_mcp(rest)

    print(f"Unknown command: {cmd!r}. Expected 'check', 'list', or 'mcp'.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
