# Freeze v1 Core wire baseline and evolve platform features via additive boolean capabilities

GameJack freezes the Core wire contract at major version `v="1"` (Session, `act`/`signal`/`goal`, **Exposed Controls**, `frame`/`ack`/`goal_event`/`warn`/`error`) and delivers platform-grade capabilities (`spectator`, `auth`, `thought`, `spectator_omniscient`, `dynamic_actions`, `handoff`) strictly as opt-in additive extensions negotiated through `join.extensions` and `joined.capabilities`. Release packaging uses SemVer pre-releases (`1.0.0a2` / `v1.0.0-alpha.2`) while validating these extensions in real multi-game hosts before tagging `v1.0.0`, while individual SDKs, docks, and game adapters version independently and declare compatibility by `Protocol: v1` plus supported capability names.

## Considered Options

- **Date-stamped wire versions (like MCP `YYYY-MM-DD`)**: Rejected because game engine plugins in C++, C#, and GDScript ship on long release cycles; date-stamped wire snapshots fragment compatibility matrices across games that only need the minimal Core.
- **Bundled `MAJOR.MINOR` wire negotiation (`"1.0"`, `"1.1"`, `"1.2"`)**: Rejected because bundling forces single-player games that want only one extension (such as `dynamic_actions`) to either implement unrelated server features (such as `auth` or `handoff`) or ship partial, non-conformant minor versions.
- **Revert `v` to `"1-draft"` / `"0"` before stabilizing**: Rejected because Core was already slimmed and stabilized by ADR-0001 and ADR-0002; keeping `v="1"` frozen for Core and incubating extensions under `1.0.0a2` avoids churn for existing `v="1"` tools and `gj check`.
- **Keep `dynamic_actions`, `auth`, `thought`, `spectator_omniscient`, and `handoff` inside a specific platform (e.g. OKAME) instead of GJ extensions**: Rejected because cross-network auth (`TBD-5`), anti-cheat delayed omniscient spectating (`TBD-12`), UGC action-table transitions, and cross-server transfers are reusable across any multiplayer or UGC GameJack host while keeping Core minimal for single-player games.

## Consequences

- Breaking changes to Core require incrementing `v` to `"2"`; breaking changes to an individual extension introduce a new capability key (for example `auth_v2`) rather than mutating existing capability semantics or changing `capabilities` from `dict[str, bool]`.
- Product-specific identity concepts (such as human/AI badges, passports, or pet roles) remain outside GameJack Core and `auth`, which only transports opaque `(scheme, credential)` payloads and preserves driver blindness.
- Legacy `v0.2`–`v0.4` adapters remain classified as Legacy `v0.x` and are not conflated with `v="1"` conformance.
