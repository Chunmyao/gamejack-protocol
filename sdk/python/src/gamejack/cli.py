"""Unified GameJack v1.0 CLI (`gj`).

Subcommands:
- `gj check <uri> [--players N] [--skip-origin-check]`
- `gj mcp [--uri ws://127.0.0.1:8765]`
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

from gamejack.check import run_v10_conformance
from gamejack.mcp import run_stdio


def _cmd_check(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gj check", description="Run black-box GJ v1.0 conformance checks.")
    parser.add_argument("uri", help="WebSocket server URI, e.g. ws://127.0.0.1:8765")
    parser.add_argument("--players", type=int, default=1, help="Number of player seats to connect (default: 1)")
    parser.add_argument("--skip-origin-check", action="store_true", help="Skip cross-origin WebSocket rejection check")
    args = parser.parse_args(argv)

    try:
        result = asyncio.run(
            run_v10_conformance(
                args.uri,
                players=args.players,
                skip_origin_check=args.skip_origin_check,
            )
        )
    except Exception as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    for item in result["passed"]:
        print(f"[PASS] {item}")
    print(f"ALL CHECKS PASSED ({len(result['passed'])}/{len(result['passed'])})")
    return 0


def _cmd_mcp(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gj mcp", description="Start the stdio MCP bridge for a GJ v1.0 server.")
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
        print("GameJack (GJ) v1.0 developer CLI\n")
        print("commands:")
        print("  check    Run black-box GJ v1.0 conformance checks against a live server.")
        print("  mcp      Start the stdio MCP bridge forwarding to a GJ v1.0 server.")
        print("\nRun `gj <command> --help` for command-specific options.")
        return 0

    cmd, rest = args[0], args[1:]
    if cmd == "check":
        return _cmd_check(rest)
    if cmd == "mcp":
        return _cmd_mcp(rest)

    print(f"Unknown command: {cmd!r}. Expected 'check' or 'mcp'.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
