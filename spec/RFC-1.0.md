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
| **`action`** | Client -> Server | `type`, `id`, `name` | `seq` (required for `strict` actions, optional for `immediate`), `params` (default `{}`), `token` (optional on authenticated WS) |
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

- `role: "player"` **MUST NOT** specify `view` or `seat`.
- Spectating (`role: "spectator"`) and view modes (`view: "public" | "seat" | "omniscient"`) are optional (**MAY**):
  - When spectating is disabled, the server **MUST** reject with `error` (`code: "spectator_disabled"`).
  - Seat-follow spectators (`view: "seat"`) and omniscient spectators (`view: "omniscient"`) **MUST** authenticate by passing an independent read-only credential (`spectator_token`, configured out-of-band) in the **`join.token`** wire field, and **MUST NOT** accept a player's write `token`.
  - Seat-follow spectators **MUST** also specify `seat`, receive read-only mirrored frames (`actions: []`), and **MUST NOT** disconnect the active player on that seat.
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

- `seq` is a monotonically increasing non-negative integer that **MUST NOT** reset on `reset` (preventing stale in-flight actions from mutating a new match).
- `phase` is an open string (default `"playing"`; terminal state `"finished"`). Clients **MUST** determine playability solely from whether `actions` is non-empty (supporting meta-games such as fake title screens).
- `state` is an open game-layer object with no protocol-reserved keys other than forbidden `state.seed` and `state.thought`.
- Each item in `events[]` requires `text`; optional fields are `urgency` (`"interrupt" | "normal" | "background"`, default `"normal"`), `trust` (`"system" | "player"`, default `"system"`; when `"player"`, `from` **MUST** be present), and `data`.
- Each item in `actions[]` requires `name`; optional fields are `params` (default `{}`; `object` and flat `object[]` specs **MUST** use `properties` with primitive values only; `enum` specs **MUST** define non-empty unique scalar `values`), `label`, `description`, `destructive` (default `false`), and `sync` (`"strict" | "immediate"`, default `"strict"`).
- Live player frames (`role` omitted or `"player"`) **MUST NOT** contain `frame.seed`, `state.seed`, `thought`, `thoughts`, top-level `intent`, top-level `intents`, `token`, or top-level `rules`. (Nested business keys such as `state.inventory[0].seed` or `state.enemy.intent` are permitted.)
- Spectator frames (`role: "spectator"`) **MAY** carry optional `thoughts` and `intents` (maps of `seat -> string`) when enabled by the server (`capabilities.thoughts: true`).

### 1.3 `action` / `ack` / `error`

```json
{ "type": "action", "id": "a1", "seq": 1, "name": "pass" }
{ "type": "ack", "id": "a1", "ok": true, "seq": 2, "message": "Turn passed." }
{ "type": "ack", "id": "a2", "ok": false, "code": "stale_frame", "message": "Expected seq 2, got 1" }
{ "type": "error", "code": "version_mismatch", "message": "Server supports 1.0, got 99.0" }
```

- `action` **MUST NOT** contain unknown fields; an authenticated WebSocket connection **MAY** omit `token` (an explicitly mismatched `token` **MUST** fail with `seat_invalid`).
- For actions with `sync: "strict"` (default), `action.seq` **MUST** be provided and match the seat's latest frame `seq` (missing `seq` returns `invalid_params`; mismatched `seq` returns `stale_frame`). For actions with `sync: "immediate"`, clients **MAY** omit `seq` to execute against the latest state immediately; if `seq` is explicitly provided, it is still validated against the latest frame `seq`. Replays (`/replay`) **SHOULD** record the effective settled `seq` of immediate actions.
- `action` **MAY** carry optional `thought` (`string`) and optional `intent` (`string`) as reasoning/short labels for spectators/replays. Servers **MAY** enforce configurable length limits (returning `invalid_params` when exceeded), decide exposure via policy (default off; exposed servers **SHOULD** set `capabilities.thoughts: true` in `joined`), and **MUST NOT** deliver `thought`, `thoughts`, top-level `intent`, or `intents` in any player frame.
- Servers **SHOULD** send `ack` before broadcasting the resulting `frame`.
- **Idempotency**: Within a bounded per-seat retention window in the current match (cleared on `reset`), servers **MUST** cache successful (`ok: true`) acks bound to `(seq, name, params)` (with `seq = null` when omitted on an `immediate` action). Retrying an identical `(id, seq, name, params)` within that window **MUST** return `duplicate: true` without re-executing or pushing a new frame; reusing an `id` with a different payload **MUST** fail with `invalid_params`. Failed acks **SHOULD NOT** be cached so transient errors (e.g., `stale_frame`) remain retryable.
- In-game `ack.code` values **MUST** be one of the 5 codes: `stale_frame`, `illegal_action`, `invalid_params`, `not_your_turn`, `seat_invalid`.
- Standard control-plane `error.code` values: `version_mismatch`, `invalid_message`, `seat_taken`, `seat_invalid`, `spectator_disabled`, `spectator_view_denied`, `spectator_limit`, `reset_disabled`, `internal_error`.
- `capabilities.error_recovery`: `"legal_list"` attaches current `actions` to `illegal_action` / `invalid_params` acks; `"stop"` and `"silent"` omit them.

---

## 2. Optional Control Messages (2 Messages, MAY)

- **`sync`**: `{ "type": "sync" }` — fetches the latest snapshot frame without advancing `seq` (optional `token`; read-only spectators **MAY** also send `sync` to fetch their current view snapshot).
- **`reset`**: `{ "type": "reset", "seed": 42 }` — restarts or reloads the match while keeping `seq` monotonically increasing; disabled by default (optional `token` and `int | string` `seed`).

---

## 3. Same-Port HTTP Data Plane (Optional, MAY)

Cold queries, binary assets, post-match replays, and optional local debug injection run over standard HTTP on the same port instead of enlarging the WebSocket control plane:

- `GET /health`: Lightweight liveness probe (loopback `Host` still enforced).
- `GET /assets/<id>`: Binary asset visible to the current seat (`frame` carries only relative paths and `alt`, and **MUST NOT** inline Base64 data).
- `GET /query/<topic>`: On-demand query for large structured data (tech trees, inventory details, etc.).
- `GET /replay`: Post-match replay JSON (`type: "replay"`), available only when explicitly enabled and `phase == "finished"`.
- `POST /debug/state` (disabled by default, **MAY**): Local test/repro state-injection endpoint. On success, the server advances `seq` and broadcasts updated frames. It **MUST** require an independent `debug_token` via `Authorization: Bearer <debug_token>`, **MUST** reject player/spectator tokens with HTTP `403`, and **MUST NOT** be exposed in the WebSocket control plane.

**Security Invariants**:
- **WebSocket Control Plane**: Servers **MUST** bind to a loopback interface by default, **MUST** reject non-loopback `Origin` headers on loopback, and **MUST** use `wss://` when exposed beyond loopback.
- **HTTP Data Plane**: Servers **MUST** validate loopback `Host`, **MUST** authenticate exclusively via `Authorization: Bearer <token>`, **MUST NOT** accept URL query tokens (reject `?token=` with HTTP `403`), **MUST NOT** emit `Access-Control-Allow-Origin` by default, **MUST** emit `Cache-Control: private, no-store` on private responses, and **MUST** share the WS per-seat visibility whitelist.
- **Standard HTTP Status Codes**: `401` missing/empty Bearer, `403` invalid token / forbidden `Host` / query token / seat denied / disabled endpoint, `404` resource not found, `405` disallowed HTTP method, `413` payload exceeds limit.

---

## 4. Non-Goals

- Genre-specific extensions (step-gated clocks, transition reasons, tile grid diffs, hazard timers, etc.) stay inside the open `state` object and [`adapter-guide.md`](adapter-guide.md), outside the core Schema.
- The control plane does not support incremental `register`/`unregister` action mutation; `frame.actions` remains self-contained on every frame.
