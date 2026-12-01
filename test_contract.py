"""Offline boundary checks: python -m unittest -v test_contract.py."""
from datetime import datetime, timedelta, timezone
import unittest
import uuid
from mqtt_common import sample, validate_sample, presence


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.payload = sample(str(uuid.uuid4()), 0, 0.0)

    def test_cardinal_and_wrap_boundaries(self):
        for heading in (0, 90, 180, 270, 359.999):
            with self.subTest(heading=heading):
                validate_sample(dict(self.payload, heading_deg=heading))

    def test_invalid_headings(self):
        for heading in (-0.1, 360, float("nan"), float("inf"), True, "90", None):
            with self.subTest(heading=heading):
                with self.assertRaises(ValueError):
                    validate_sample(dict(self.payload, heading_deg=heading))

    def test_sensor_failure_requires_null(self):
        validate_sample(dict(self.payload, status="sensor_error", heading_deg=None))
        with self.assertRaises(ValueError):
            validate_sample(dict(self.payload, status="sensor_error", heading_deg=0))

    def test_old_measurement_age_is_preserved(self):
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.assertGreater(validate_sample(dict(self.payload, measured_at=stamp)), 9)

    def test_future_measurement_rejected(self):
        stamp = (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with self.assertRaises(ValueError):
            validate_sample(dict(self.payload, measured_at=stamp))

    def test_invalid_identity_and_sequence(self):
        for patch in ({"device_id": "demo-002"}, {"schema_version": True},
                      {"seq": True}, {"seq": -1}, {"seq": 1.5},
                      {"session_id": "not-a-uuid"}, {"heading_reference": "true"}):
            with self.subTest(patch=patch):
                with self.assertRaises(ValueError):
                    validate_sample(dict(self.payload, **patch))

    def test_last_will_never_claims_a_disconnect_time(self):
        will = presence(self.payload["session_id"], "offline", "connection_lost", timestamp=False)
        self.assertIsNone(will["timestamp"])


if __name__ == "__main__":
    unittest.main()
