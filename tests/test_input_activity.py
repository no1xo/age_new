"""Contract tests for cross-platform physical-input arbitration."""
from __future__ import annotations

import unittest

from age_new.input_activity import (
    InputActivitySnapshot,
    InputActivityState as State,
    arbitrate_input_activity,
)


def snap(state=State.IDLE, *, at=10.0, activity=None, devices=1, reason="test"):
    return InputActivitySnapshot(state, at, activity, devices, reason)


class InputActivityArbitrationTests(unittest.TestCase):
    def test_all_required_sources_idle(self):
        result = arbitrate_input_activity(
            [snap(), snap(devices=2)], now=10.2, max_age_seconds=1.0
        )
        self.assertIs(result.state, State.IDLE)
        self.assertIs(result.user_input_idle, True)
        self.assertEqual(result.device_count, 3)
        self.assertEqual(result.reason, "all_required_input_sources_idle")

    def test_any_fresh_active_source_wins_over_idle(self):
        result = arbitrate_input_activity(
            [snap(), snap(State.ACTIVE, activity=9.9)], now=10.0
        )
        self.assertIs(result.state, State.ACTIVE)
        self.assertIs(result.user_input_idle, False)

    def test_fresh_active_wins_over_unknown_source(self):
        result = arbitrate_input_activity(
            [snap(State.UNKNOWN, devices=0), snap(State.ACTIVE, activity=9.9)],
            now=10.0,
        )
        self.assertIs(result.state, State.ACTIVE)

    def test_unknown_blocks_idle(self):
        result = arbitrate_input_activity(
            [snap(), snap(State.UNKNOWN, devices=0)], now=10.0
        )
        self.assertIs(result.state, State.UNKNOWN)
        self.assertIsNone(result.user_input_idle)

    def test_empty_sources_fail_closed(self):
        self.assertIs(
            arbitrate_input_activity([], now=10.0).state, State.UNKNOWN
        )

    def test_stale_source_blocks_idle(self):
        result = arbitrate_input_activity(
            [snap(at=8.0), snap()], now=10.0, max_age_seconds=1.0
        )
        self.assertIs(result.state, State.UNKNOWN)

    def test_future_sample_blocks_idle(self):
        result = arbitrate_input_activity([snap(at=10.1)], now=10.0)
        self.assertIs(result.state, State.UNKNOWN)

    def test_invalid_active_does_not_override_uncertainty(self):
        result = arbitrate_input_activity(
            [snap(State.ACTIVE, activity=11.0), snap()], now=10.0
        )
        self.assertIs(result.state, State.UNKNOWN)

    def test_idle_without_devices_is_unknown(self):
        result = arbitrate_input_activity([snap(devices=0)], now=10.0)
        self.assertIs(result.state, State.UNKNOWN)
        self.assertEqual(result.reason, "idle_without_observed_devices")

    def test_active_requires_activity_evidence(self):
        result = arbitrate_input_activity(
            [snap(State.ACTIVE, activity=None)], now=10.0
        )
        self.assertIs(result.state, State.UNKNOWN)

    def test_invalid_last_activity_timestamp_fails_closed(self):
        result = arbitrate_input_activity(
            [snap(State.IDLE, activity=10.1)], now=10.0
        )
        self.assertIs(result.state, State.UNKNOWN)

    def test_malformed_source_fails_closed(self):
        result = arbitrate_input_activity([snap(), object()], now=10.0)
        self.assertIs(result.state, State.UNKNOWN)

    def test_bad_clock_arguments_are_rejected(self):
        for now in (True, float("nan"), float("inf")):
            with self.subTest(now=now), self.assertRaises(ValueError):
                arbitrate_input_activity([snap()], now=now)
        for age in (True, 0, -1, float("nan"), float("inf")):
            with self.subTest(age=age), self.assertRaises(ValueError):
                arbitrate_input_activity([snap()], now=10.0, max_age_seconds=age)


if __name__ == "__main__":
    unittest.main()
