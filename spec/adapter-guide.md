English | [简体中文](adapter-guide.zh-CN.md)

# GameJack v1.0 Adapter Guide & Best Practices

This guide collects field-tested engineering patterns from integrating real game engines (Unity, Godot, Unreal, SMAPI) with **GameJack v1.0**. All genre-specific fields described below live inside the open `state` object (or `events[].data`) rather than the core protocol envelope.

---

## 1. Spatial Coordinates & Visibility (Information Parity)

1. **Physics Collider Center vs. Parent Pivot (1-Tile Offset Trap)**
   - In many 2D engines, a parent `Transform.position` is only a visual or animation pivot while the actual `Collider2D` carries a local `offset`.
   - **Avoid**: Reading `transform.position`, or reading `collider.bounds.center` only when enabled (inactive colliders can collapse to `(0, 0, 0)` and collide with unrelated entities).
   - **Prefer**: `collider.transform.TransformPoint(collider.offset)`, which returns the true world center whether or not the collider is active.
2. **Main Camera Viewport Culling (Off-Screen Leaks)**
   - Scenes often hold staged objects, far anchors, or decorative blocks outside the camera frustum.
   - Filter every object through the camera viewport (`WorldToViewportPoint` in `[0, 1]`) and rendering visibility (`Renderer.enabled`, `alpha > 0.05`, non-zero scale, `isVisible`), and crop grid bounds `[min_x..max_x, min_y..max_y]` to the visible region.
3. **Deactivated Child vs. Lingering Parent (Ghost Targets)**
   - Engines frequently destroy breakable targets by calling `SetActive(false)` on a child renderer/collider while keeping the parent `Transform` in scene lists.
   - Verify that the actual interactive/rendered child component is still active in the hierarchy and visible before emitting it in `state`.
4. **Overlapping Entities on the Same Tile**
   - When floor traps, pickups, crates, enemies, goals, and the player share a cell, a single-character grid can show only one symbol.
   - **Prefer**: Render the primary grid by visual occlusion priority (dynamic entities over static triggers), expose secondary layers (e.g., `state.spike_rows`, `state.hazard_rows`), and attach `overlapped_by` on entity records.

---

## 2. Real-Time, Bullet-Hell & Animation-Driven Levels

1. **Step-Gated Mode for Cloud Latency**
   - When remote LLM round-trip latency (1-3 s) exceeds in-game reaction windows (0.3-0.8 s), full-speed real-time play is physically infeasible.
   - Expose optional step-gated metadata in `state` (`state.is_realtime = true`, `state.step_gated = true`, `state.step_duration_ms = 250`):
     - Freeze simulation time (`Time.timeScale = 0`) while waiting for an action;
     - Include a `wait` action in `actions` so agents can hold position for one tick;
     - Resume simulation for one time slice per action, settle, freeze, and push the next `frame`;
     - Track a dedicated `_isStepFrozen` flag so you never overwrite the game's native pause menu, and unfreeze immediately on disconnect or when leaving the puzzle state.
2. **Scaled Game Clock vs. Wall Clock**
   - Wall time keeps growing while frozen and cannot measure cycle phases.
   - Emit scaled clocks in `state` such as `state.game_time_ms` (frozen when paused, advancing strictly by `step_duration_ms`) and `state.level_time_ms` (resetting to 0 on reload/death for reliable reset detection).
3. **Transition Protection & Brief Invulnerability**
   - If a step ends inside a short movement or animation lock (`phase: "transition"`), do not sleep blindly and re-poll — hazards would advance during unactionable frames.
   - **Prefer**: Poll playability every engine frame, refreeze and push on the first actionable frame, grant temporary invulnerability only when the actor had none, and mark transitional frames with `state.stale = true` and `state.transition_reason`.
4. **Avoid Freezing Inside Ultra-Short Lethal Windows**
   - If a lethal hitbox is active for only ~20 ms, allow ~30 ms extra before freezing so damage resolves cleanly.

---

## 3. Hazards, Animation & Event Semantics

1. **Semantic Animation Progress (No Internal Names)**
   - Express visible motion trends with `anim_phase` (`rising` / `retracting` / `charging` / `active` / `idle`), normalized `anim_progress` (`0.0..1.0`), and `state.environment_motion`.
2. **Three-State Hazards & Jitter Buffer**
   - Distinguish `telegraph` (with `ms_until_active`), `active` (lethal), and `retracting` (safe cooldown).
   - For coroutine-timed hazards (`WaitForSeconds(T)`), track instance spawn times against the scaled game clock rather than guessing from clip `normalizedTime`, and keep a ~40 ms jitter buffer on `retracting`.
3. **Explicit Hit Spans for Area Hazards**
   - For row/column-spanning hazards, emit `axis`, `span` (`full_row` / `full_column`), and `affected_row` / `affected_column`, deduplicating overlapping instances by severity (`active > telegraph > retracting`).
4. **Cross-Action Delta Events**
   - Run HP-change, death, and reset detection across all actions (including `wait`) and background updates. Scope entity-count diffs strictly to the same scene and phase to avoid false events across transitions.
5. **Spoiler-Free Discovery Mode**
   - When evaluating autonomous rule discovery, keep `joined.rules` limited to basic controls, coordinate conventions, and visual legends — do not spoil hidden trap rules. Rely on objective `events` so agents induce mechanics from feedback.

---

## 4. Closed-Source Mods, Scripted Events & UI-Menu Games (File IPC)

1. **File-IPC Side-Channel Isolation**
   - When an in-game mod communicates with an external GameJack server via local files (e.g., `state.json`), writing hidden truth directly to disk leaks spoilers to local agents with filesystem access.
   - **Prefer**: Never write `omniscient_*` fields to disk by default; emit them only when an explicit server-side opt-in flag file is active, and strip/downgrade all `omniscient` requests to `public` under strict isolation.
2. **Complete UI Mapping & Class-Name Stripping**
   - Verify with offline tests that every declared UI widget type maps to a handler mode, and log deduplicated warnings for any visible unmapped widget containing buttons.
   - **MUST NOT** leak engine class names or internal IDs in player or public `state.ui` payloads — keep only semantic `kind`, visible text, and button `index`/`label`.
3. **Synthesized Delta Events**
   - When currency, HP, caps, or threshold failures happen solely through visuals/audio without text logs, synthesize `trust: "system"` delta events from snapshot comparisons so agents see why the situation changed.
4. **Async Cutscenes & Scripted Callbacks**
   - Bind to native script command callbacks (e.g., `WaitChoice::HandleChoiceSelected`) rather than synthetic clicks when script-driven popups expect them.
   - Offer an explicit `wait` action during cutscenes, absorb benign flip races on `dialogue_next`, and signal waiting states via `state.stale = true` or a concise `ack.message`.

---

## 5. Non-Intrusive Godot Injection, In-Process WebSocket & Rich Text Grids

1. **Zero-`.pck`-Edit Injection (`override.cfg` AutoLoad)**
   - For unencrypted Godot 3.x games that honor `override.cfg`, place `override.cfg` beside the executable and register a local `.gd` script under `[autoload]`. Removing `override.cfg` restores the game cleanly.
2. **Two Common In-Process `WebSocketServer` Pitfalls**
   - Set `pause_mode = Node.PAUSE_MODE_PROCESS` inside `_ready()`; otherwise `get_tree().paused = true` halts `_server.poll()` and freezes WebSocket handling.
   - Avoid bare TCP port probes before handshakes — connect directly with WebSocket retry backoff.
3. **Low-Token Styled Character Grids**
   - Emit compact `state.grid_rows` (string array) plus sparse `state.styled_cells` for abnormal colors, rotations, typewriter text (`typed`), or page markers (`dialog_end`) instead of verbose per-cell JSON objects.
   - Never expose unrevealed puzzle rules or unopened hint databases; emit only visibly rendered highlights and revealed text.
4. **Snapshot Sync & Immediate Post-Action Push**
   - Handle `sync` and token reconnects without incrementing `seq`, syncing any internal state-signature cache (`_last_state_sig`) so background polling does not emit redundant frames.
   - After a valid `action`, send `ack` (`ok: true`) followed immediately by the resulting `frame`; duplicate `id` responses (`duplicate: true`) **MUST NOT** push a frame.

---

## 6. Full-Playthrough Information Parity & Multimedia Cues

1. **Clock-Synced Captions for Pre-Rendered Cutscene Video**
   - Extract on-screen text with `(t, end)` timestamps offline and bind display strictly to the engine's live playback clock (e.g., `VideoPlayer.stream_position` / `VideoPlayer.time`).
   - Emit captions into `state` only while `t <= position <= end` (no early spoilers), firing a single incremental event per caption index change.
2. **Internal Placeholders vs. Visible Glyphs**
   - Map internal protagonist placeholders (e.g., full-width `Ｍ`) to the glyph actually rendered on screen. Clients and spectators **MUST** locate the player using `self.public.position`, never global character search-and-replace.
3. **Four Often-Missed Non-Text Channels**
   - Baked/sprite text on backgrounds or animated icons;
   - Free-moving non-grid entities (`state.moving_entities`);
   - Full-screen transitions (`screen_fade`, `screen_whirl`, shake, autosave indicators);
   - Audio narrative cues (BGM track changes and deduplicated one-shot SFX).
4. **Cutscene Debounce & Hold-Lock Guards**
   - Debounce transient 1-3 frame `event_running` flickers for 3-4 consecutive frames before switching `phase` to `"cutscene"`.
   - Monitor sustained hold/pull locks and emit a system event if window focus loss silently releases them.
5. **Fail-Fast Batching & Expected-vs-Actual Telemetry**
   - If a client or MCP wrapper implements multi-step batching, abort immediately on `blocked`, `no_effect`, or phase changes and return the updated `frame`.
   - Log side-by-side expected vs. actual frame diffs during testing to spot 1-tile offsets and stale locks quickly.
6. **UI Buttons, Locking Rules & Sparse Omission**
   - Keep visible locked/disabled buttons in place inside `state.ui.buttons[]` with `enabled: false` (plus optional `lock_reason`) so indices never shift.
   - Include only `enabled: true` targets in `actions`.
   - Reject forced clicks on disabled buttons explicitly with `ack.code = "illegal_action"` and a concise `ack.message` (never fake `ok: true`).
   - Emit optional flags (`selected`, `checked`, `cost`, `destructive`, `ready`, `badge`) only when meaningful; omit empty placeholder fields and never expose hidden widgets.
   - Keep clue-gated locations faithful to screen appearance: do not put unrevealed hints inside labels, and emit hidden locations only once unlocked/visible.

---

## 7. Single-Point Projection Pattern (`project_frame`)

Never serialize authoritative `full_state` (all hands, `seed`, internal debug fields) directly to WebSocket clients. Route every outgoing player and spectator frame through one pure whitelist projection function, verified externally by `gj check`:

```python
from copy import deepcopy
from typing import Any


def _sanitize_event(ev: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"text": ev["text"]}
    if "urgency" in ev and ev["urgency"] != "normal":
        out["urgency"] = ev["urgency"]
    if ev.get("trust") == "player":
        out["trust"] = "player"
        out["from"] = ev["from"]
    if isinstance(ev.get("data"), dict):
        out["data"] = deepcopy(ev["data"])
    return out


def project_frame(
    full_state: dict[str, Any],
    *,
    role: str = "player",
    seat: str | None = None,
    view: str = "public",
    allow_omniscient: bool = False,
) -> dict[str, Any]:
    """Build a sanitized v1.0 frame for a player seat or spectator.

    Never serialize `full_state` directly to WebSocket clients.
    """
    is_spectator = role == "spectator"
    is_omniscient = is_spectator and view == "omniscient" and allow_omniscient
    is_seat_spectator = is_spectator and view == "seat" and seat in full_state["seats"]

    safe_state = deepcopy(full_state["public_state"])
    safe_state.pop("seed", None)
    safe_state.pop("thought", None)

    frame: dict[str, Any] = {
        "type": "frame",
        "seq": full_state["seq"],
        "state": safe_state,
    }

    phase = full_state.get("phase", "playing")
    if phase != "playing":
        frame["phase"] = phase

    events = [
        _sanitize_event(ev)
        for ev in full_state.get("events", [])
        if is_omniscient
        or ev.get("visibility", "public") == "public"
        or ((not is_spectator or is_seat_spectator) and seat is not None and ev.get("to") == seat)
    ]
    if events:
        frame["events"] = events

    if not is_spectator and seat is not None:
        sdata = full_state["seats"][seat]
        priv = deepcopy(sdata.get("private", {}))
        pub = deepcopy(sdata.get("public", {}))
        if priv or pub:
            self_obj: dict[str, Any] = {"seat": seat}
            if priv:
                self_obj["private"] = priv
            if pub:
                self_obj["public"] = pub
            frame["self"] = self_obj
        frame["actions"] = (
            deepcopy(sdata.get("actions", []))
            if full_state.get("active_seat") == seat and phase == "playing"
            else []
        )
    elif is_seat_spectator and seat is not None:
        sdata = full_state["seats"][seat]
        frame["role"] = "spectator"
        frame["view"] = "seat"
        frame["self"] = {
            "seat": seat,
            "private": deepcopy(sdata.get("private", {})),
            "public": deepcopy(sdata.get("public", {})),
        }
        frame["actions"] = []
    elif is_omniscient:
        frame["role"] = "spectator"
        frame["view"] = "omniscient"
        frame["state"]["players"] = {
            sid: {
                "public": deepcopy(s.get("public", {})),
                "private": deepcopy(s.get("private", {})),
            }
            for sid, s in full_state["seats"].items()
        }
        frame["actions"] = []
    else:
        frame["role"] = "spectator"
        frame["view"] = "public"
        frame["actions"] = []

    return frame
```

- **Whitelist first**: Place only public tabletop data in `full_state["public_state"]` rather than copying everything and deleting sensitive keys with `pop()`.
- **Safe default downgrade**: When `allow_omniscient=False`, even a request for `view="omniscient"` safely falls into the `public` branch.
- **Keep `seed` post-match**: Expose `seed` and full logs only via optional post-match `GET /replay`, never in a live `frame`.

---

## 8. Commercial Desktop Engine Mod Checklist

Lessons distilled from live testing on *Stardew Valley* 1.6 (SMAPI 4.x):

1. **Grid Diffs & Static Metadata Deduplication**:
   - In a `17x13` local tile window, single-tile actions can shrink the grid payload itself by ~84% when using sparse diffs.
   - Do not repeat static legends, warps, or verbose `actions[].description` on every frame; send static legends once in `joined` or only on map transitions.
2. **Unfocused Pause & Cursor Decoupling**:
   - Disable pause-on-unfocus (e.g., `Game1.options.pauseWhenOutOfFocus = false`) so animations and action settlement continue while an agent runs in another window.
   - Write logical target coordinates before triggering cursor-dependent tools/actions, and distinguish plain walkable tiles (`.`) from tillable soil (`d`).
3. **Settlement Order, Reconnect `seq` & Seat Protection**:
   - Send `ack` (carrying settled `seq`) **before** broadcasting the new `frame`.
   - Reconnecting with a valid `token` **MUST NOT** increment `seq`.
   - Reject unauthenticated `join` attempts while seats are occupied (`error` with `code: "seat_taken"`), and keep `view: "seat"` spectators strictly read-only without kicking the active player.
