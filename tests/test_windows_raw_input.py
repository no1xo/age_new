"""Fail-closed contract tests for the Windows Raw Input monitor."""
from __future__ import annotations

import os
import queue
import unittest
from unittest.mock import patch

from age_new.linux_physical_input import InputActivityState
from age_new.windows_raw_input import WindowsRawInputMonitor


class _Clock:
    def __init__(self) -> None:
        self.value = 10.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class WindowsRawInputMonitorTests(unittest.TestCase):
    def test_protocol_accepts_only_known_messages_and_nonnegative_integer_counts(self):
        self.assertIsNotNone(WindowsRawInputMonitor._parse({"type": "ready", "device_count": 2}))
        self.assertIsNotNone(WindowsRawInputMonitor._parse({"type": "activity", "device_count": 0}))
        for value in (
            None,
            [],
            {},
            {"type": "key", "device_count": 1},
            {"type": "ready", "device_count": -1},
            {"type": "ready", "device_count": True},
            {"type": "ready", "device_count": "2"},
        ):
            self.assertIsNone(WindowsRawInputMonitor._parse(value))

    def test_non_windows_platform_fails_closed(self):
        if os.name == "nt":
            self.skipTest("platform guard applies outside Windows")
        monitor = WindowsRawInputMonitor()
        try:
            snapshot = monitor.poll()
            self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
            self.assertEqual(snapshot.reason, "windows_only")
            self.assertIsNone(snapshot.user_input_idle)
        finally:
            monitor.close()

    def test_no_raw_input_never_proves_physical_user_idle(self):
        monitor = WindowsRawInputMonitor()
        try:
            snapshot = monitor.poll()
            self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
            self.assertIsNone(snapshot.user_input_idle)
        finally:
            monitor.close()

    def test_observed_raw_input_is_active_then_returns_to_unknown(self):
        clock = _Clock()
        monitor = WindowsRawInputMonitor(monotonic=clock)
        monitor._error = None
        monitor._queue = queue.Queue()
        monitor._queue.put({"type": "activity", "device_count": 1})
        active = monitor.poll(idle_window_seconds=1.0)
        self.assertIs(active.state, InputActivityState.ACTIVE)
        self.assertIs(active.user_input_idle, False)

        clock.advance(1.1)
        expired = monitor.poll(idle_window_seconds=1.0)
        self.assertIs(expired.state, InputActivityState.UNKNOWN)
        self.assertIsNone(expired.user_input_idle)
        self.assertEqual(expired.reason, "physical_device_identity_unverified")

    def test_malformed_ipc_fails_closed(self):
        monitor = WindowsRawInputMonitor()
        monitor._error = None
        monitor._queue = queue.Queue()
        monitor._queue.put({"type": "ready", "device_count": "not-an-integer"})
        snapshot = monitor.poll()
        self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
        self.assertEqual(snapshot.reason, "malformed_helper_message")

    def test_helper_exit_fails_closed(self):
        monitor = WindowsRawInputMonitor()
        monitor._error = None
        monitor._queue = queue.Queue()
        monitor._queue.put(None)
        snapshot = monitor.poll()
        self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
        self.assertEqual(snapshot.reason, "helper_process_exited")

    def test_process_start_failure_fails_closed(self):
        def fail_to_start(*args, **kwargs):
            raise OSError("process creation denied")

        with patch("age_new.windows_raw_input.os.name", "nt"):
            monitor = WindowsRawInputMonitor(process_factory=fail_to_start)
        try:
            snapshot = monitor.poll()
            self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
            self.assertEqual(snapshot.reason, "helper_startup_failed")
        finally:
            monitor.close()

    def test_close_is_idempotent_and_unknown(self):
        monitor = WindowsRawInputMonitor()
        monitor.close()
        monitor.close()
        snapshot = monitor.poll()
        self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
        self.assertEqual(snapshot.reason, "monitor_closed")

    def test_idle_window_must_be_finite_and_positive(self):
        monitor = WindowsRawInputMonitor()
        try:
            for value in (0, -1, float("inf"), float("nan"), True):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    monitor.poll(value)
        finally:
            monitor.close()


if __name__ == "__main__":
    unittest.main()
