"""Offline contract checks for issue #19. No broker or database required."""

import hashlib
import json
import math
import unittest
from pathlib import Path

import rfc8785
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
MAX_BYTES = 65536


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def finite_number(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite number")
    return value


def validate_wire(raw, validator):
    if "snapshots" in validator.schema["properties"] and len(raw) > MAX_BYTES:
        raise ValueError("Oversized body")
    payload = json.loads(
        raw.decode("utf-8"), object_pairs_hook=unique_keys,
        parse_float=finite_number, parse_constant=finite_number,
    )
    validator.validate(payload)
    if "snapshots" in payload:
        nodes = {item["node_id"] for item in payload["snapshots"]}
        if len(nodes) != 1:
            raise ValueError("Mixed nodes")
    return payload


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = read_json(FIXTURES / "telemetry.json")
        cls.validators = {}
        for version, filename in [("v1", "mqtt_v1"), ("v2", "telemetry_v2")]:
            schema = read_json(ROOT / (filename + ".schema.json"))
            Draft202012Validator.check_schema(schema)
            cls.validators[version] = Draft202012Validator(
                schema, format_checker=FormatChecker()
            )

    def test_fixtures(self):
        for version, cases in self.fixtures.items():
            validator = self.validators[version]
            for name, item in cases["valid"].items():
                with self.subTest(version=version, name=name):
                    validate_wire(json.dumps(item).encode(), validator)
            for name, item in cases["invalid"].items():
                with self.subTest(version=version, name=name):
                    with self.assertRaises(ValidationError):
                        validator.validate(item)

    def test_invalid_wire(self):
        for version, cases in read_json(FIXTURES / "invalid-wire.json").items():
            for name, raw in cases.items():
                with self.subTest(version=version, name=name):
                    with self.assertRaises(ValueError):
                        validate_wire(raw.encode(), self.validators[version])

    def test_receipts(self):
        schema = self.validators["v2"].schema
        for shape, cases in read_json(FIXTURES / "receipts.json").items():
            validator = Draft202012Validator(
                {"$defs": schema["$defs"], "$ref": "#/$defs/" + shape},
                format_checker=FormatChecker(),
            )
            for name, response in cases["valid"].items():
                with self.subTest(shape=shape, name=name):
                    validator.validate(response)
            for name, response in cases["invalid"].items():
                with self.subTest(shape=shape, name=name):
                    with self.assertRaises(ValidationError):
                        validator.validate(response)

    def test_sensor_limits(self):
        batch = self.fixtures["v2"]["valid"]["live"]
        snapshot = batch["snapshots"][0]
        sensors = self.validators["v1"].schema["properties"]["sensor"]["enum"]
        readings = dict.fromkeys(sensors[:8], 1)
        self.validators["v2"].validate(
            dict(batch, snapshots=[dict(snapshot, readings=readings)])
        )
        for sensor, value in [("aqi", 0), ("aqi", 6), ("vibration_trip", 2)]:
            with self.subTest(sensor=sensor, value=value):
                with self.assertRaises(ValidationError):
                    self.validators["v1"].validate(
                        dict(self.fixtures["v1"]["valid"]["reading"], sensor=sensor, value=value)
                    )
                with self.assertRaises(ValidationError):
                    self.validators["v2"].validate(
                        dict(batch, snapshots=[dict(snapshot, readings={sensor: value})])
                    )

    def test_batch_limits_and_node_binding(self):
        validator = self.validators["v2"]
        batch = self.fixtures["v2"]["valid"]["live"]
        first = batch["snapshots"][0]
        items = [dict(first, sample_id=index) for index in range(101)]
        validator.validate(dict(batch, snapshots=items[:100]))
        with self.assertRaises(ValidationError):
            validator.validate(dict(batch, snapshots=items))
        raw = json.dumps(batch).encode().ljust(MAX_BYTES)
        validate_wire(raw, validator)
        with self.assertRaises(ValueError):
            validate_wire(raw + b" ", validator)
        mixed = dict(batch, snapshots=[first, dict(first, node_id="node_2")])
        with self.assertRaises(ValueError):
            validate_wire(json.dumps(mixed).encode(), validator)

    def test_canonical_hashes(self):
        vectors = read_json(FIXTURES / "canonical-hashes.json")
        for name, vector in vectors.items():
            with self.subTest(name=name):
                snapshot = vector["snapshot"]
                self.validators["v2"].validate(
                    {"schema_version": "2.0", "snapshots": [snapshot]}
                )
                readings = {
                    sensor: value for sensor, value in snapshot["readings"].items()
                    if value is not None
                }
                canonical = rfc8785.dumps(dict(snapshot, readings=readings))
                self.assertEqual(canonical.decode(), vector["canonical"])
                self.assertEqual(hashlib.sha256(canonical).hexdigest(), vector["sha256"])
        original = vectors["original"]["sha256"]
        self.assertEqual(original, vectors["null_and_reordered"]["sha256"])
        for name in ["changed_value", "changed_time", "replay"]:
            self.assertNotEqual(original, vectors[name]["sha256"])

    def test_legacy_vocabulary(self):
        v1 = self.validators["v1"].schema["properties"]["sensor"]["enum"]
        v2 = self.validators["v2"].schema["$defs"]["snapshot"]["properties"]
        self.assertEqual(set(v1), set(v2["readings"]["propertyNames"]["enum"]))


if __name__ == "__main__":
    unittest.main()
