"""Official schema conformance test across all 46 fixtures in v2/conformance/."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import jsonschema

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "v2" / "schema" / "protocol.schema.json"
SDK_SCHEMA_PATH = REPO_ROOT / "sdk" / "python" / "src" / "gamejack" / "schemas" / "protocol.schema.json"
CONFORMANCE_DIR = REPO_ROOT / "v2" / "conformance"
V2_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


class TestV2OfficialSchemaFixtures(unittest.TestCase):
    def test_sdk_bundled_v2_schema_matches_spec(self) -> None:
        self.assertTrue(SDK_SCHEMA_PATH.is_file(), f"Missing bundled SDK schema: {SDK_SCHEMA_PATH}")
        self.assertEqual(
            SDK_SCHEMA_PATH.read_text(encoding="utf-8"),
            SCHEMA_PATH.read_text(encoding="utf-8"),
        )

    def test_all_valid_fixtures_pass_schema(self) -> None:
        valid_dir = CONFORMANCE_DIR / "valid"
        files = sorted(valid_dir.glob("*.json"))
        self.assertGreaterEqual(len(files), 25, "Expected at least 25 valid v2 fixtures")
        for path in files:
            with self.subTest(fixture=path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                jsonschema.validate(data, V2_SCHEMA)

    def test_all_invalid_fixtures_fail_schema(self) -> None:
        invalid_dir = CONFORMANCE_DIR / "invalid"
        files = sorted(invalid_dir.glob("*.json"))
        self.assertGreaterEqual(len(files), 21, "Expected at least 21 invalid v2 fixtures")
        for path in files:
            with self.subTest(fixture=path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                with self.assertRaises(jsonschema.ValidationError):
                    jsonschema.validate(data, V2_SCHEMA)


if __name__ == "__main__":
    unittest.main()
