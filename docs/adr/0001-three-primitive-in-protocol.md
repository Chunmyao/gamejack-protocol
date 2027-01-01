# Adopt three-primitive In protocol as the sole next-generation input baseline

GameJack adopts the three-primitive `in-protocol` (`act`, `signal`, `goal.*`) with `Actor`, `Target`, **Exposed Controls**, and `state_seq` as the sole next-generation In-direction baseline (to be paired with a matching Out spec), superseding the legacy single-primitive `RFC-1.0` input surface (`action`, `seat`, `seq`) rather than maintaining two permanent parallel input specs.

## Considered Options

- **Keep `RFC-1.0` (turn-based profile) and `in-protocol` (real-time profile) as permanent parallel specs**: Rejected because maintaining two incompatible wire vocabularies (`seat`/`seq`/`phase` vs `actor`/`state_seq`/exposed controls) splits SDKs, conformance suites, and adapter guides permanently.
- **Extend `RFC-1.0`'s single `action` primitive with `sync: "immediate"` and light-switch state toggles**: Rejected because real-time games and native integrations still need first-class continuous leases (`ttl_ms`) and tracked multi-tick `Goal` lifecycles that cannot be cleanly emulated on stateless discrete actions.

## Consequences

- Turn-based games map cleanly onto the `act` primitive alone (with `strict_seq: true`) without implementing `signal` or `goal.*` handlers, preserving low adoption friction while speaking the same protocol.
- Legacy `RFC-1.0` terms (`seat`, `seq`, `phase`) are retired in `GLOSSARY.md` and will be replaced once the paired Out specification is written.
