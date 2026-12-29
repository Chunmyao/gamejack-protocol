# GameJack v0.4 Static Conformance Fixtures

Canonical JSON fixtures validated against [`../../schemas/gamejack-0.4.schema.json`](../../schemas/gamejack-0.4.schema.json):

- `valid/`: messages that **MUST** pass schema validation.
- `invalid/`: malformed or invariant-violating messages that **MUST** fail schema validation.

Run validation:

```bash
python conformance/test_schema_fixtures.py
```
