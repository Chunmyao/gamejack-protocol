# GameJack Protocol

Domain vocabulary for GameJack's non-visual, semantic-native game peripheral protocol across its Core control plane and optional capability extensions.

## Core Language

**Driver**:
The decision maker (human or LLM) behind a **Terminal**, sitting strictly outside the protocol so neither the **Host** nor the game detects or identifies what kind of **Driver** is connected.
_Avoid_: Operator, user, brain

**Terminal**:
A device or network endpoint (agent client, physical gamepad, keyboard, or accessibility device) that translates a **Driver**'s decisions into semantic primitives for a **Host** and consumes outbound feedback.
_Avoid_: Controller, bot, peripheral

**Actor**:
A game-side control slot bound to a **Terminal**, owning an independent **Exposed Controls** gate, **Current Sequence (`current_seq`)**, deduplication window, and active **Goal** set; not a human, device, or **Driver**. The identifiers `spectator`, `spectator_omniscient`, and `$system` are protocol-reserved and cannot be declared as ordinary **Actor** slots.
_Avoid_: Seat (legacy `RFC-1.0` term), client, player, operator identity

**Host**:
The game-side runtime kernel that owns **Actor** slots, enforces **Exposed Controls** and parameter validation over a unified FIFO queue, and routes outbound semantic frames and local haptics.
_Avoid_: Server (except when referring strictly to the WebSocket wire role), adapter

**Act**:
An indivisible, instantaneous discrete action settled within a single simulation tick.
_Avoid_: Command, event

**Signal**:
A continuous input (`state` with a **Lease**, or one-shot `delta`) applied over time without per-packet acknowledgements; same-tick `state` signals overwrite while same-tick `delta` signals are all preserved.
_Avoid_: Stream, input state

**Goal**:
A multi-tick task contract (such as pathfinding or gathering) started and optionally cancelled for an **Actor** using a unique `goal_id`, settled by the game world into `succeeded`, `failed`, or `cancelled`.
_Avoid_: Task, job, intent

**Exposed Controls**:
The per-**Actor** set of currently controllable semantic actions published by the game world, serving as the controllability gate for inputs (with `goal.cancel` as the sole protocol exception) and zeroing removed `state` **Signals**.
_Avoid_: Game state table, `available_in`, phase

**Current Sequence (`current_seq`)**:
The monotonically non-decreasing decision-state counter maintained by the **Host** independently for each **Actor**, advancing only on decision-state changes and never resetting across level transitions.
_Avoid_: Tick counter, frame counter

**Frame Sequence (`seq`)**:
The snapshot of an **Actor**'s **Current Sequence (`current_seq`)** stamped onto an outbound `frame` when emitted.
_Avoid_: Frame ID, `state_seq`

**State Sequence (`state_seq`)**:
The **Frame Sequence (`seq`)** that a **Terminal** echoes back on `act` or `goal.start` when `strict_seq` is enabled, matched strictly against the **Actor**'s **Current Sequence (`current_seq`)**.
_Avoid_: `seq` (legacy `RFC-1.0` wire name), frame ID

**Lease (`ttl_ms`)**:
The integer monotonic wall-clock validity window during which a network `state` **Signal** remains active before automatically resetting to its default value (forced resets, removals, disconnects, and lease expirations suppress release-edge triggers so only explicit releases fire them).
_Avoid_: Timeout, expiry, duration

**Real Disconnect**:
The confirmed loss of an **Actor**'s current connection generation; the **Host** immediately resets that **Actor**'s active `state` **Signals** and notifies the game world while leaving running **Goals** to game logic.
_Avoid_: Stale disconnect (from a superseded connection generation)

## Spectator & Thought Extensions

**Spectator**:
A read-only network **Terminal** joined without occupying an **Actor** slot or receiving a slot `token`, receiving only public game state and rejected on any mutating input or **Thought**.
_Avoid_: Observer, viewer, ghost actor

**Omniscient Spectator**:
An authorized **Spectator** granted gameplay-level hidden state and **Thought** events under a server-enforced release policy (`live`, `delayed`, or `post_match`), while still isolated from debug fields, random seeds, and device identifiers.
_Avoid_: God mode, admin client, debug view

**Release Watermark**:
The server-enforced boundary of **Omniscient Spectator** frames and **Thought** events that have cleared the active delay or `post_match` lock; `sync` never returns state beyond this boundary.
_Avoid_: Buffer head, latest cache

**Thought**:
An optional, unacknowledged monologue sent upstream by an **Actor**'s **Terminal**, strictly isolated from all player frames and public **Spectator** frames and routed only to game recording or authorized **Omniscient Spectators** (diagnostics use the reserved `warn.action` identifier `$thought`).
_Avoid_: Reasoning field, chat, internal log

## Auth, Dynamic Actions & Handoff Extensions

**Auth Credential**:
An opaque `(scheme, credential)` pair presented during `join` under the `auth` extension for pluggable **Host**-side verification, role authorization, and optional **Actor** slot binding.
_Avoid_: Seat token, session token, passport (product-layer concept)

**Dynamic Actions**:
A per-**Actor** runtime update (`actions_updated`) that adds, replaces, or removes action definitions during context transitions while acting as an ordering barrier and zeroing removed `state` **Signals**.
_Avoid_: Dynamic exposure, phase switch

**Handoff**:
A make-before-break directive telling a **Terminal** to establish a new **Host** session at a validated target URI before issuing `leave` on the source **Host**, preserving the source **Actor** slot if the transfer fails.
_Avoid_: Redirect, kick-transfer, force reconnect

## Co-Pilot Extension

**Target**:
The shared in-world entity (such as `player_1` or `vehicle_1`) contended by multiple **Actors** in Co-Pilot mode; not part of Core.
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
