English | [简体中文](README.zh-CN.md)

# GameJack (GJ) v1.0 Draft

> [!IMPORTANT]
> **Naming & Non-Affiliation**: This project (`gamejack-protocol`) is a **non-visual, semantic-native game peripheral protocol**. It is **not affiliated** with the GameJack disc-imaging software by Engelmann Software.

> [!NOTE]
> **Branch Status**: `v1` holds the unfinalized **v1.0 (`1.0.0-alpha.1`) draft**, independent of `v0.4` on `main`.

**GameJack (GJ)** is a **non-visual, semantic-native peripheral protocol** for games and step-driven interactive environments: a **WebSocket control plane** (6 core messages: push-frame + command/ack) paired with an optional **same-port HTTP data plane** (`/health`, `/assets/<id>`, `/query/<topic>`, `/replay`, and optional `POST /debug/state`).

---

## Repository Layout

```text
gamejack-protocol/
├── spec/
│   ├── RFC-1.0.md                  # One-page core specification (English)
│   ├── RFC-1.0.zh-CN.md            # One-page core specification (Simplified Chinese)
│   ├── gamejack-1.0.schema.json    # Single source of truth (Draft 2020-12)
│   ├── adapter-guide.md            # Genre modeling & engine adapter guide (English)
│   └── adapter-guide.zh-CN.md      # Genre modeling & engine adapter guide (Simplified Chinese)
├── conformance/
│   ├── fixtures/                   # Language-agnostic valid/ & invalid/ JSON fixtures
│   ├── test_schema.py              # Fixture validation & SDK schema parity check
│   └── test_core.py                # End-to-end server, HTTP, MCP, and CLI tests
├── sdk/
│   └── python/                     # Installable `gamejack` Python SDK (`src/` layout)
│       ├── pyproject.toml          # websockets>=14.0; bundles schema
│       └── src/gamejack/
│           ├── protocol.py         # Constants, param validation, frame normalization
│           ├── adapter.py          # GameAdapter base class
│           ├── server.py           # Same-port WS + HTTP reference server
│           ├── client.py           # Async WS + HTTP client (`async with` supported)
│           ├── check.py            # Black-box conformance checker (with schema validation)
│           ├── mcp.py              # Thin v1.0 stdio MCP bridge (5 tools)
│           └── cli.py              # `gj check` / `gj mcp`
└── examples/
    ├── guess.py                    # Minimal single-player example
    ├── mini_poker.py               # Minimal 2-player hidden-card + HTTP data-plane example
    ├── 2048/                       # Isolated 2048 example (default ports 8765/8766)
    │   ├── game_2048.py            # Zero-dependency 2048 v1.0 adapter (HTTP stats/replay/debug)
    │   ├── ai_driver_2048.py       # Built-in LLM driver for 2048 Web UI
    │   ├── game_2048.html          # Single-file dark 2048 Web UI & v1.0 protocol inspector
    │   └── start_2048.bat          # Windows one-click launcher
    └── undercover/                 # Isolated Who is the Undercover example (default ports 8775/8776)
        ├── undercover.py           # 4-8 player adapter (Blank, tie-break PK, thoughts)
        ├── ai_driver_undercover.py # Built-in multi-bot LLM driver for Undercover Web UI
        ├── undercover_words.json   # Curated Chinese word pairs
        ├── undercover.html         # Single-file dark Web UI & spectator console
        └── start_undercover.bat    # Windows one-click launcher
```

---

## Quick Start

```bash
# Install the Python SDK with dev validation dependencies
python -m pip install -e "./sdk/python[dev]"

# Run schema fixtures and end-to-end conformance tests
python conformance/test_schema.py
python conformance/test_core.py

# Run an example server
python examples/guess.py

# Black-box check any server implementation (language-agnostic)
gj check ws://127.0.0.1:8765 --players 1

# Start the stdio MCP bridge for any MCP-compatible agent
gj mcp --uri ws://127.0.0.1:8765
```

---

## Protocol Summary

- **Specification**: [spec/RFC-1.0.md](spec/RFC-1.0.md) and [spec/gamejack-1.0.schema.json](spec/gamejack-1.0.schema.json).
- **6 Core WS Messages**: `join`, `joined`, `frame`, `action`, `ack`, `error` (plus optional `sync`, `reset`).
- **5 Action Error Codes**: `stale_frame`, `illegal_action`, `invalid_params`, `not_your_turn`, `seat_invalid`.
- **Security Invariants**: Loopback bind by default, `Host`/`Origin` validation, `Authorization: Bearer` only (query `?token=` rejected), no CORS header by default, hard per-seat hidden-state isolation, and default-off `POST /debug/state` guarded by an independent `debug_token`.
