"""Unified GameJack CLI (`gj`).

Subcommands:
- `gj check [args...]` -> conformance/check_server.py
- `gj mcp [args...]`   -> mcp_bridge.py
- `gj play [args...]`  -> ai_driver.py
- `gj serve [args...]` -> server.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

_COMMANDS: dict[str, tuple[str, str]] = {
    "check": ("conformance/check_server.py", "Run the black-box conformance checker against a live server."),
    "mcp": ("mcp_bridge.py", "Start the stdio MCP bridge forwarding to a GameJack WebSocket server."),
    "play": ("ai_driver.py", "Run the generic AI player driver (mock / ollama / openai / gemini)."),
    "serve": ("server.py", "Launch the built-in reference GameJack WebSocket server."),
}


def _print_help() -> None:
    print("usage: gj <command> [args...]")
    print()
    print("GameJack (GJ) unified developer CLI")
    print()
    print("commands:")
    for name, (_, desc) in _COMMANDS.items():
        print(f"  {name:<8} {desc}")
    print()
    print("Run `gj <command> --help` to see command-specific options.")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        _print_help()
        return 0

    cmd = args[0]
    if cmd not in _COMMANDS:
        print(f"Unknown command: {cmd!r}\n", file=sys.stderr)
        _print_help()
        return 2

    rel_script, _ = _COMMANDS[cmd]
    script_path = _REPO_ROOT / rel_script
    if not script_path.is_file():
        print(f"Script not found: {script_path}", file=sys.stderr)
        return 1

    proc = subprocess.run([sys.executable, str(script_path), *args[1:]])
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
