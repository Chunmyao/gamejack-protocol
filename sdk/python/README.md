# gamejack (Python SDK)

Official Python SDK for the **GameJack (GJ) v1.0** draft protocol (`1.0.0-alpha.1`).

Includes:
- `GameAdapter` base class & same-port WS + HTTP `GameJackServer`
- Async `GameJackClient` (`async with` supported)
- Black-box conformance checker (`gj check <uri>`) with bundled v1.0 JSON Schema
- Thin 5-tool stdio MCP bridge (`gj mcp --uri <uri>`)

See the repository root `README.md` and `spec/RFC-1.0.md` for full protocol documentation.
