# gamejack (Python SDK)

Official Python SDK for the **GameJack (GJ)** protocol (`2.0.0a1`, wire protocol `"2"`).

Includes:
- `GameJackInHost` & `OutPipeline` (shared Host In/Out kernel, exposure gate, parameter validation, ordering barriers, frame coalescing, and UX haptic bypass)
- `AgentBackend` & `ThreadedAgentBackend` (loopback WebSocket AX server with Origin whitelist, reconnect tokens, and secret-free local auto-discovery)
- Async `GameJackClient` / `GameJackV2Client` (`act` / `signal` / `goal`)
- Local instance discovery (`gj list`, `list_live_instances`, `register_instance`)
- Black-box conformance checker (`gj check <uri>`) with bundled `protocol.schema.json`

All public symbols are exported from both `gamejack` and `gamejack.v2`.

See the repository root `README.md` and `v2/protocol.zh-CN.md` for full protocol documentation.
