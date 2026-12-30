"""Validate static JSON fixtures against spec/gamejack-1.0.schema.json and verify SDK schema parity."""

from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA_PATH = _REPO_ROOT / "spec" / "gamejack-1.0.schema.json"
_SDK_SCHEMA_PATH = _REPO_ROOT / "sdk" / "python" / "src" / "gamejack" / "schemas" / "gamejack-1.0.schema.json"
_FIXTURES_DIR = _REPO_ROOT / "conformance" / "fixtures"


def main() -> int:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)

    valid_files = sorted((_FIXTURES_DIR / "valid").glob("*.json"))
    invalid_files = sorted((_FIXTURES_DIR / "invalid").glob("*.json"))
    assert valid_files, "No valid v1.0 fixtures found"
    assert invalid_files, "No invalid v1.0 fixtures found"

    failed = 0

    for path in valid_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        errors = list(validator.iter_errors(payload))
        if errors:
            failed += 1
            print(f"[FAIL] valid/{path.name}: {errors[0].message}")
        else:
            print(f"[PASS] valid/{path.name}")

    for path in invalid_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        errors = list(validator.iter_errors(payload))
        if not errors:
            failed += 1
            print(f"[FAIL] invalid/{path.name}: unexpectedly passed schema validation")
        else:
            print(f"[PASS] invalid/{path.name} (rejected)")

    if failed:
        print(f"FAILED: {failed} v1.0 fixture(s) did not match expected outcome")
        return 1

    assert _SDK_SCHEMA_PATH.is_file(), f"Missing bundled SDK schema: {_SDK_SCHEMA_PATH}"
    assert _SCHEMA_PATH.read_bytes() == _SDK_SCHEMA_PATH.read_bytes(), (
        "Schema drift detected between spec/gamejack-1.0.schema.json and "
        "sdk/python/src/gamejack/schemas/gamejack-1.0.schema.json"
    )
    print("[PASS] schema parity (spec/ == sdk/python/src/gamejack/schemas/)")

    print(f"{len(valid_files)} valid, {len(invalid_files)} invalid — ALL v1.0 SCHEMA FIXTURES PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
