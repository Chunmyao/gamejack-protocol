"""Validate static JSON fixtures against schemas/gamejack-0.4.schema.json."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA_PATH = _REPO_ROOT / "schemas" / "gamejack-0.4.schema.json"
_FIXTURES_DIR = _REPO_ROOT / "conformance" / "fixtures"


def main() -> int:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)

    valid_files = sorted((_FIXTURES_DIR / "valid").glob("*.json"))
    invalid_files = sorted((_FIXTURES_DIR / "invalid").glob("*.json"))
    assert valid_files, "No valid fixtures found"
    assert invalid_files, "No invalid fixtures found"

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
        print(f"FAILED: {failed} fixture(s) did not match expected outcome")
        return 1

    print(f"{len(valid_files)} valid, {len(invalid_files)} invalid — ALL SCHEMA FIXTURES PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
