English | [简体中文](RFC-next.zh-CN.md)

# RFC-Next: GameJack Next-Gen Evolution Draft (Universal Peripheral Bus & Complex Games)

- **Status**: Exploratory Draft (design notes; not yet frozen in the core Schema)
- **Goal**: Capture the architecture direction toward **"connecting all games + compatibility with existing physical peripherals + large-map colony/strategy sims"**, while keeping the **core protocol one-page minimal and treating peripherals and agent frontends as parallel client plugins**.

---

## 1. Core Metaphor & Four-Layer Decoupling

GameJack (GJ) acts as a **bidirectional semantic neural bus / universal game peripheral**:

| Layer | Role | Responsibility |
| :--- | :--- | :--- |
| **Brain** | Human / LLM / RL / Script | Decision making |
| **Frontend Plugins** | `gj mcp` / `gj gamepad` / `gj workspace` / Web UI / Accessibility switches | Translate device- or agent-specific I/O into standard GJ messages |
| **Neural Bus (Core)** | **GameJack Protocol** (WS control plane + same-port HTTP data plane) | Minimal, stable, language-agnostic state & command bus |
| **Muscles (Game Side)** | Native GJ SDK / In-process Mod (Harmony, SMAPI, etc.) | Execute actions against game logic and project semantic state |

> **Key Boundary**: GJ does **not** tunnel raw USB/Bluetooth HID byte reports in the core protocol or maintain hardware mapping tables inside game servers. Hardware differences are normalized by client-side peripheral bridges (e.g., an SDL-based `gj gamepad` plugin).

---

## 2. Input Plane (`gj in`) Evolution

### 2.1 Already Landed in v1.0 Draft
1. **Flat `object[]` parameters**: Unlocks polyline waypoints (`points: [{x, y}]`) and batch build lists (`builds: [{id, x, y, rot}]`), forbidding recursive nesting and recommending `max_items` bounds.
2. **Per-action `sync: "strict" | "immediate"` (optional `seq`)**:
   - `strict` (default): Requires matching `seq` to guard stateful decisions against stale frames.
   - `immediate`: Allows omitting `seq` for instant execution (pause/e-stop/realtime movement/physical peripherals), with idempotency supporting `seq = null` and `/replay` recording the effective settled `seq`.

### 2.2 Physical Gamepads & Continuous Movement ("Light-Switch" Model)
Instead of forcing a `down/up` held-key state machine into the core protocol, pair **edge/vector translation on the peripheral client** with **level-triggered state reading inside the game**:

1. **Peripheral Bridge (`gj gamepad` / `gj hid`)**:
   - Reads any HID gamepad, keyboard, or accessibility switch via SDL / Gamepad API;
   - Emits messages only on state transitions (zero 60Hz spam while held);
   - Computes net directional vectors (e.g., left `-1`, right `+1`, both `0`, release left while holding right -> `+1`) and sends `sync: "immediate"` state-override actions such as `set_move(vx, vy)`.
2. **Game-Side Execution (3-line level logic + 3 safety invariants)**:
   - The game loop (`Update()`) reads the current input switch every frame (`player.x += curr_input.vx * speed * dt`), matching native gamepad feel;
   - **Main-thread queue**: Background WS threads only enqueue; the main loop consumes;
   - **Disconnect auto-zero**: Reset all continuous input switches to `0` immediately on disconnect;
   - **Phase-change auto-zero**: Reset continuous inputs when entering pause/menu/cutscene phases.

### 2.3 Optional Gamepad Slot Profile (Convention, Outside Core Schema)
For gamepad-native games (puzzles, RPGs, tactics, menu-driven titles):
- Adapters may use canonical slot names (`dpad_up/down/left/right`, `btn_a/b/x/y`, `btn_lb/rb`, `btn_start`) for zero-config physical gamepad passthrough;
- Each frame fills `actions[].label` with the contextual meaning (e.g., `"Confirm"`, `"Move left"`, `"Restart level"`) so AI agents understand every button immediately.

### 2.4 Deferred (Revisit Only When Needed)
- **`mode: "pulse" | "down" | "up"` + `holdable` allowlist**: Revisit only if many real-time action games require protocol-native held-key semantics, avoiding premature state-machine burden on turn-based servers.
- **Heterogeneous atomic `batch`**: Homogeneous batches use `object[]`; multi-kind action plans are expanded sequentially by client/bridge layers while paused, keeping `ack` idempotency simple.

---

## 3. Logical Read/Write Decoupling & AI Aggregator Layer

The transport stays a single full-duplex WebSocket + same-port HTTP server, while logically supporting independent read/write usage:
- **Read-only**: `spectator` views, recording, telemetry;
- **Write-only**: Physical peripheral bridges (`gj gamepad`), web remotes, or vision-AI reading the real screen while issuing commands over GJ;
- **AI Aggregator**: Combines read and write streams client-side into `gj mcp`, turn drivers, or a workspace projection.

---

## 4. Large-Map Colony/Strategy Observation & Workspace (Next: `gj out`)

For high-density simulation games (e.g., *Oxygen Not Included*, *RimWorld*, *Factorio*):
1. **Four-Tier Observation**:
   - WS `frame.state`: Ultra-lean dashboard (cycle, vital trends, active alerts);
   - WS `frame.events`: Event-driven wakeups (`urgency: "interrupt"` for suffocation/entombment/overheat);
   - HTTP `/query/<topic>`: Engine-computed semantic summaries (rooms, power/pipe networks, build queues) and on-demand regional ASCII map slices;
   - HTTP `/assets/<id>`: On-demand coordinate-gridded viewport screenshots for multimodal models.
2. **Client-Side Repository Projection (`gj workspace`, Concept)**:
   - A client plugin parallel to `gj mcp` that projects `frame` + `/query/*` into a local read/write-separated directory (read-only `status.md`, `rooms/`, `map/chunk_*.txt` + writable `orders/next.yaml`);
   - Watches `orders/` edits, translates them sequentially into GJ `action` calls using the latest `seq`, and writes back receipts;
   - Optionally auto-commits with Git at each pause point so coding agents can inspect diffs (`git diff`) and command complex sims natively without bloating the GJ core protocol.
