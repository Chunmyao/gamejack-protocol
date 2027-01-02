# gamejack (Python SDK)

Official Python SDK for the **GameJack (GJ)** protocol (`1.0.0a2`, wire protocol `"1"`).

Includes:
- `GameJackInHost` & `OutPipeline` (shared Host In/Out kernel, exposure gate, parameter validation, ordering barriers, frame coalescing, and UX haptic bypass)
- `AgentBackend` & `ThreadedAgentBackend` (loopback WebSocket AX server with Origin whitelist, reconnect tokens, and secret-free local auto-discovery)
- Async `GameJackClient` (`act` / `signal` / `goal`)
- Local instance discovery (`gj list`, `list_live_instances`, `register_instance`)
- Black-box conformance checker (`gj check <uri>`) with bundled `protocol.schema.json`

All public symbols are exported directly from `gamejack`.

See the repository root `README.md` and `spec/protocol.zh-CN.md` for full protocol documentation.
