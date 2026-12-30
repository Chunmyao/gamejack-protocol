English | [简体中文](RFC-1.0.zh-CN.md)

# RFC: GameJack (GJ) v1.0 Draft — One-Page Core & Dual-Plane Split

- **Status**: Draft (unfinalized `v1` branch specification)
- **Target Version**: `1.0` (package version `1.0.0-alpha.1`; breaking rename refactor, independent of `v0.4` on `main`)
- **JSON Schema**: [`gamejack-1.0.schema.json`](gamejack-1.0.schema.json)
- **Static Fixtures**: [`../conformance/fixtures/`](../conformance/fixtures/) (verify with `python conformance/test_schema.py`)
- **Transport Model**: WebSocket push-frame + command/ack control plane, paired with an optional same-port HTTP data plane.
- **Normative Language**: The key words **MUST**, **MUST NOT**, **SHOULD**, **SHOULD NOT**, and **MAY** are to be interpreted as described in RFC 2119.

---

## 1. WebSocket Control Plane (6 Core Messages)

| Message | Direction | Required Fields | Optional Fields (omit when default) |
| :--- | :--- | :--- | :--- |
| **`join`** | Client -> Server | `type`, `v` | `name`, `token`, `role` (`player`\|`spectator`), `view` (`public`\|`seat`\|`omniscient`), `seat` |
| **`joined`** | Server -> Client | `type`, `v` (players also require `seat`, `token`) | `game`, `role`, `view`, `rules` (sent once), `capabilities` (`error_recovery`, `reset`, `http_data`) |
| **`frame`** | Server -> Client | `type`, `seq`, `state`, `actions` | `v`, `phase` (default `"playing"`), `self` (`private`, `public`, `seat`), `events`, `role`, `view` |
| **`action`** | Client -> Server | `type`, `id`, `seq`, `name` | `params` (default `{}`), `token` (optional on authenticated WS) |
| **`ack`** | Server -> Client | `type`, `id`, `ok` (`code` required when `ok=false`) | `seq` (settled sequence), `message`, `duplicate`, `actions` (`legal_list` recovery) |
| **`error`** | Server -> Client | `type`, `code` | `message` |

### 1.1 `join` / `joined`

```json
{ "type": "join", "v": "1.0", "name": "Agent-Alpha" }
```

```json
{
  "type": "joined",
  "v": "1.0",
  "game": "guess-number",
  "seat": "player_1",
  "token": "tok_a1b2c3",
  "rules": "Guess an integer from 1 to 10.",
  "capabilities": { "error_recovery": "legal_list", "reset": true, "http_data": false }
}
```

- Spectating (`role: "spectator"`) and view modes (`view: "public" | "seat" | "omniscient"`) are optional (**MAY**):
  - When spectating is disabled, the server **MUST** reject with `error` (`code: "spectator_disabled"`).
  - Seat-follow spectators (`view: "seat"`) **MUST** provide both `seat` and a valid `token`, receive read-only mirrored frames (`actions: []`), and **MUST NOT** disconnect the active player on that seat.
  - Omniscient spectating (`view: "omniscient"`) **MUST** be disabled by default; unauthorized requests **MUST** return `spectator_view_denied` or downgrade to `"public"`.

### 1.2 `frame`

A minimal valid frame requires only 4 fields:

```json
{
  "type": "frame",
  "seq": 1,
  "state": { "steps": 0 },
  "actions": [{ "name": "pass" }]
}
```

- `phase` is an open string (default `"playing"`; terminal state `"finished"`). Clients **MUST** determine playability solely from whether `actions` is non-empty (supporting meta-games such as fake title screens).
- `state` is an open game-layer object with no protocol-reserved keys other than the forbidden `seed`.
- Each item in `events[]` requires `text`; optional fields are `urgency` (`"interrupt" | "normal" | "background"`, default `"normal"`), `trust` (`"system" | "player"`, default `"system"`; when `"player"`, `from` **MUST** be present), and `data`.
- Each item in `actions[]` requires `name`; optional fields are `params` (default `{}`; `object` specs **MUST** use `properties`), `label`, `description`, and `destructive` (default `false`).
- A live `frame` **MUST NOT** contain `seed` or `thought` at any nesting depth, and **MUST NOT** repeat top-level `rules`.

### 1.3 `action` / `ack` / `error`

```json
{ "type": "action", "id": "a1", "seq": 1, "name": "pass" }
{ "type": "ack", "id": "a1", "ok": true, "seq": 2, "message": "Turn passed." }
{ "type": "ack", "id": "a2", "ok": false, "code": "stale_frame", "message": "Expected seq 2, got 1" }
{ "type": "error", "code": "version_mismatch", "message": "Server supports 1.0, got 99.0" }
```

- `action` **MUST NOT** contain unknown fields; an authenticated WebSocket connection **MAY** omit `token` (an explicitly mismatched `token` **MUST** fail with `seat_invalid`).
- Servers **SHOULD** send `ack` before broadcasting the resulting `frame`; duplicate `id` values **MUST** execute at most once and return `duplicate: true` without pushing a new frame.
- In-game `ack.code` values **MUST** be one of the 5 codes: `stale_frame`, `illegal_action`, `invalid_params`, `not_your_turn`, `seat_invalid`.

---

## 2. Optional Control Messages (2 Messages, MAY)

- **`sync`**: `{ "type": "sync" }` — fetches the latest snapshot frame without advancing `seq` (optional `token`).
- **`reset`**: `{ "type": "reset", "seed": 42 }` — restarts or reloads the match; disabled by default (optional `token`, `seed`).

---

## 3. Same-Port HTTP Data Plane (Optional, MAY)

Cold queries, binary assets, post-match replays, and optional local debug injection run over standard HTTP on the same port instead of enlarging the WebSocket control plane:

- `GET /assets/<id>`: Binary asset visible to the current seat (`frame` carries only relative paths and `alt`, and **MUST NOT** inline Base64 data).
- `GET /query/<topic>`: On-demand query for large structured data (tech trees, inventory details, etc.).
- `GET /replay`: Post-match replay JSON, available only when explicitly enabled and `phase == "finished"`.
- `POST /debug/state` (disabled by default, **MAY**): Local test/repro state-injection endpoint (e.g., setting HP, skipping stages, granting items). On success, the server advances `seq` and broadcasts updated frames. It **MUST** require an independent `debug_token` via `Authorization: Bearer <debug_token>`, **MUST** reject player/spectator tokens with HTTP `403`, and **MUST NOT** be exposed in the WebSocket control plane.

**Security Invariants**: Implementations enabling the HTTP data plane:
- **MUST** bind to a loopback interface by default and validate that `Host` is a loopback address.
- **MUST** authenticate exclusively via `Authorization: Bearer <token>` and **MUST NOT** accept tokens in URL query parameters (reject `?token=` with HTTP `403`).
- **MUST NOT** emit `Access-Control-Allow-Origin` headers by default.
- **MUST** share the WebSocket per-seat visibility whitelist, returning HTTP `403` on unauthorized access and HTTP `413` when payloads exceed configured limits.

---

## 4. Non-Goals

- Genre-specific extensions (step-gated clocks, transition reasons, tile grid diffs, hazard timers, etc.) stay inside the open `state` object and [`adapter-guide.md`](adapter-guide.md), outside the core Schema.
- The control plane does not support incremental `register`/`unregister` action mutation; `frame.actions` remains self-contained on every frame.
