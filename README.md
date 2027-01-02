English | [简体中文](README.zh-CN.md)

# GameJack (GJ)

> [!IMPORTANT]
> **Naming & Non-Affiliation**: This project (`gamejack-protocol`) is a **non-visual, semantic-native game peripheral protocol**. It is **not affiliated** with the GameJack disc-imaging software by Engelmann Software.

> [!NOTE]
> **Status**: `main` carries the **GameJack** protocol (wire major version `"1"` with frozen Core baseline, feature evolution via `capabilities`, UX/Host/AX split architecture, reference Python SDK `1.0.0a2` with 6 opt-in extensions, auto-discovery, black-box conformance checker `gj check` / `gj list`, and `examples/2048/`).

**GameJack (GJ)** is a **non-visual, semantic-native peripheral protocol** designed with a clean **UX / Host / AX** three-layer architecture serving **AI Agents, accessibility screen readers, and automated terminals**:

- **UX Layer**: Local human UI/window, menu navigation, physical controllers (e.g., DualSense), and dual-motor haptics — zero JSON overhead.
- **Host Layer (`GameJackInHost`)**: Shared `GJ API` kernel unifying local and network inputs in a single FIFO inbox, per-frame `exposed.actions` exposure gate, parameter validation, per-actor `current_seq`, and `OutPipeline` ordering/coalescing.
- **AX Layer (`GameJack Protocol`)**: Language-agnostic WebSocket JSON wire protocol with three primitives — **`act`** (discrete commands), **`signal`** (continuous/delta input with lease `ttl_ms` auto-zeroing), and **`goal`** (persistent high-level goals).

---

## Repository Layout

```text
gamejack-protocol/
├── spec/                           # GameJack docs, schema & conformance fixtures
│   ├── README.md                   # Reading guide (UX / Host / AX)
│   ├── architecture.zh-CN.md       # Three-layer architecture overview
│   ├── gj-api.zh-CN.md             # Game-side GJ API guide (In / Out)
│   ├── backend-api.zh-CN.md        # Backend / driver plugin guide
│   ├── protocol.zh-CN.md           # Normative GameJack Protocol spec
│   ├── integration.zh-CN.md        # Engine integration & packaging guide
│   ├── schema/protocol.schema.json # Machine-readable JSON Schema
│   └── conformance/                # Language-agnostic valid/ & invalid/ fixtures
├── sdk/python/src/gamejack/        # Reference Python SDK
│   ├── __init__.py                 # Top-level exports (`gamejack`)
│   ├── host_in.py                  # Unified In/Out Host kernel & haptic bypass
│   ├── out_pipeline.py             # Ordering barriers, frame coalescing, warn aggregation
│   ├── params.py                   # Restricted JSON Schema parameter validator
│   ├── types.py                    # Core dataclasses & GJHostProtocol
│   ├── agent_backend.py            # Loopback WS AgentBackend & ThreadedAgentBackend
│   ├── client.py                   # Async GameJackClient (`act`/`signal`/`goal`)
│   ├── discovery.py                # Local secret-free instance auto-discovery
│   ├── check.py                    # Black-box protocol conformance checker
│   ├── cli.py                      # `gj check` / `gj list` CLI
│   └── schemas/protocol.schema.json # Bundled JSON Schema
├── conformance/
│   ├── test_schema.py              # Official JSON Schema fixture validation
│   ├── test_in.py                  # In kernel tests
│   ├── test_out.py                 # Out pipeline & haptic bypass tests
│   ├── test_session.py             # Live WS handshake, reconnect, origin & modes tests
│   ├── test_discovery.py           # Auto-discovery & client goal wire-shape tests
│   ├── test_check.py               # Black-box checker & `gj` CLI tests
│   ├── test_spectator.py           # Read-only spectator extension tests
│   └── test_extensions.py          # Auth, thought, omniscient, dynamic_actions, handoff & audit regression tests
├── examples/
│   └── 2048/                       # Complete reference game (gui/headless/watch/assist)
│       ├── board_2048.py           # AX-compliant 2048 engine & GameSettings
│       ├── dualsense_backend.py    # SDL2 GameController UX backend + haptics
│       ├── play_dualsense.py       # Single-exe runner with live mode switching
│       ├── demo_bot.py             # Minimal WebSocket demo bot
│       ├── ai_console.{py,html}    # Standalone AI console (semantic view + LLM driver)
│       └── start_*.bat             # Windows quick-launchers
└── docs/adr/                       # Architecture decision records
```

---

## Quick Start

```bash
# Install the Python SDK with dev validation dependencies
python -m pip install -e "./sdk/python[dev]"

# Run conformance suite
python -m unittest discover -s conformance -v

# Run 2048 engine & standalone AI console self-tests
python examples/2048/board_2048.py
python examples/2048/ai_console.py --self-test

# Start headless 2048 server + demo bot (two terminals)
python examples/2048/play_dualsense.py --mode headless --port 8765
python examples/2048/demo_bot.py --uri ws://127.0.0.1:8765 --steps 30 --restart-on-over

# Discover running local instances & run black-box conformance check
gj list
gj check ws://127.0.0.1:8765

# (Optional) Install pygame-ce for windowed GUI / DualSense watch & assist modes
python -m pip install pygame-ce
python examples/2048/play_dualsense.py --mode gui
```

---

## Protocol Summary

- **Normative Specification**: [spec/protocol.zh-CN.md](spec/protocol.zh-CN.md) and [spec/schema/protocol.schema.json](spec/schema/protocol.schema.json).
- **Three Input Primitives**: `act` (discrete command + `ack`), `signal` (continuous/delta with lease `ttl_ms` auto-zeroing), and `goal` (`goal.start` / `goal.cancel` + `goal_event`).
- **Exposure Gate & Recovery**: Every frame declares `exposed.name` and strictly legal `exposed.actions`; `strict_seq` rejections include `current_seq` recovery hints.
- **Security Invariants**: Loopback-only bind by default, fail-closed `Origin` whitelist, 128-bit `tok_<32 hex>` reconnect tokens with constant-time comparison, and secret-free local discovery records.
