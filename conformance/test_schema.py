"""Official schema conformance test across all 46 fixtures in spec/conformance/."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import jsonschema

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "spec" / "schema" / "protocol.schema.json"
SDK_SCHEMA_PATH = REPO_ROOT / "sdk" / "python" / "src" / "gamejack" / "schemas" / "protocol.schema.json"
CONFORMANCE_DIR = REPO_ROOT / "spec" / "conformance"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class TestOfficialSchemaFixtures(unittest.TestCase):
    def test_sdk_bundled_schema_matches_spec(self) -> None:
        self.assertTrue(SDK_SCHEMA_PATH.is_file(), f"Missing bundled SDK schema: {SDK_SCHEMA_PATH}")
        self.assertEqual(
            SDK_SCHEMA_PATH.read_text(encoding="utf-8"),
            SCHEMA_PATH.read_text(encoding="utf-8"),
        )

    def test_all_valid_fixtures_pass_schema(self) -> None:
        valid_dir = CONFORMANCE_DIR / "valid"
        files = sorted(valid_dir.glob("*.json"))
        self.assertGreaterEqual(len(files), 33, "Expected at least 33 valid fixtures")
        for path in files:
            with self.subTest(fixture=path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                jsonschema.validate(data, SCHEMA)

    def test_all_invalid_fixtures_fail_schema(self) -> None:
        invalid_dir = CONFORMANCE_DIR / "invalid"
        files = sorted(invalid_dir.glob("*.json"))
        self.assertGreaterEqual(len(files), 27, "Expected at least 27 invalid fixtures")
        for path in files:
            with self.subTest(fixture=path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                with self.assertRaises(jsonschema.ValidationError):
                    jsonschema.validate(data, SCHEMA)


if __name__ == "__main__":
    unittest.main()
