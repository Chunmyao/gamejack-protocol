# GameJack In Protocol

Core control-plane vocabulary for external operators sending discrete actions, continuous signals, and multi-tick goals into a simulated world (In direction, v1.5+).

## Core Language

**Actor**:
The sole logical operator identity (AI agent, human peripheral, or accessibility device) authenticated to send inputs into the world; multi-unit control is addressed through action parameters rather than a protocol-level `Target`.
_Avoid_: Seat (legacy `RFC-1.0` term), client, player

**Act**:
An indivisible, instantaneous discrete action settled within a single simulation tick.
_Avoid_: Command, event

**Signal**:
A continuous input (`state` with a **Lease**, or one-shot `delta`) applied over time without per-packet acknowledgements. Same-tick `state` signals overwrite; same-tick `delta` signals are all preserved or accumulated without overwriting.
_Avoid_: Stream, input state

**Goal**:
A multi-tick task contract (such as pathfinding or gathering) started and optionally cancelled by an **Actor** using a unique `goal_id` (not reusable within the deduplication window), settled by the game world into a terminal status (`succeeded`, `failed`, or `cancelled`).
_Avoid_: Task, job, intent

**Exposed Controls**:
The per-**Actor** set of currently controllable semantic actions published by the game world, decoupled from frontend UX rendering or AX tool wrapping; serves as the zero-exception controllability gate for In messages (including explicit signal revokes and cancelling running **Goals**). Disappearing controls reset active `state` **Signals** but leave running **Goals** to the game world.
_Avoid_: Game state table, `available_in`, phase

**State Sequence (`state_seq`)**:
The monotonically increasing tick number on which an **Actor** based a decision, checked for exact match on `act` and `goal.start` (not `goal.cancel`) when `strict_seq` is enabled, and never resetting across level transitions.
_Avoid_: `seq` (legacy `RFC-1.0` wire name), frame ID

**Lease (`ttl_ms`)**:
The monotonic wall-clock validity window during which a `state` **Signal** remains active before automatically resetting to its default value.
_Avoid_: Timeout, expiry, duration

**Real Disconnect**:
The confirmed loss of an **Actor**'s current connection generation; Core immediately resets that **Actor**'s active `state` **Signals** and notifies the game world, leaving running **Goals** entirely to game logic (no protocol-reserved `disconnected` goal reason).
_Avoid_: Stale disconnect (from a superseded connection generation)

## Co-Pilot Extension

**Target**:
The shared in-world entity (such as `player_1` or `vehicle_1`) contended by multiple **Actors** in Co-Pilot mode; not part of the Core In message layer.
_Avoid_: Character, unit, subject, 控制对象

**Channel**:
A named logical control dimension (such as `move`, `aim`, or `ui`) declared on an action definition in Co-Pilot mode to group mutually competing inputs on a shared **Target**.
_Avoid_: Axis, lane

**Slot**:
The internal arbitration unit formed by pairing a **Target** with a **Channel** when multiple **Actors** co-pilot the same **Target**, owned by at most one **Actor** at a time.
_Avoid_: Lock, lease

**Hold Window (`hold_ms`)**:
The wall-clock protection window after an **Actor** claims or refreshes a **Slot** in Co-Pilot mode, preventing lower-priority **Actors** from reclaiming it during brief pauses in input.
_Avoid_: Cooldown, grace period, lock duration, 滞留期
