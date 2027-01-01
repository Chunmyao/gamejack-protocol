# GameJack In Protocol

Core control-plane vocabulary for external operators sending actions, continuous signals, and multi-tick goals into a simulated world (In direction, v1.4+).

## Language

**Actor**:
A logical operator (AI agent, human peripheral, or accessibility device) authenticated to send inputs into the world, bound to a **Target** and an integer priority.
_Avoid_: Seat (legacy `RFC-1.0` term), client, player

**Target**:
The in-world entity (such as `player_1` or `vehicle_1`) that an **Actor** controls; multiple **Actors** bound to the same **Target** co-pilot it, while distinct **Targets** are isolated.
_Avoid_: Character, unit, subject

**Channel**:
A named logical control dimension (such as `move`, `aim`, or `ui`) declared on an action definition to group mutually competing inputs.
_Avoid_: Axis, lane

**Slot**:
The internal arbitration unit formed by pairing a **Target** with a **Channel**, owned by at most one **Actor** at a time.
_Avoid_: Lock, lease

**Act**:
An indivisible, instantaneous discrete action settled within a single simulation tick.
_Avoid_: Command, event

**Signal**:
A continuous physical value or held state (`absolute`, `rate`, or `delta`) applied over time without per-packet acknowledgements.
_Avoid_: Stream, input state

**Goal**:
A multi-tick task contract (such as pathfinding or bow-charging) tracked by an **Actor**-scoped instance ID until it reaches a terminal status.
_Avoid_: Task, job, intent

**State Sequence (`state_seq`)**:
The monotonically increasing simulation tick number on which an **Actor** based a decision, checked against staleness limits without resetting across level transitions.
_Avoid_: `seq` (legacy `RFC-1.0` wire name), frame ID
