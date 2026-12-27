"""Fail-closed contract tests for the macOS IOHID activity monitor."""
from __future__ import annotations

import os
import queue
import unittest
from unittest.mock import patch

from age_new.linux_physical_input import InputActivityState
from age_new.macos_physical_input import MacOSIOHIDInputMonitor


class _Clock:
    def __init__(self) -> None:
        self.value = 20.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class MacOSIOHIDInputMonitorTests(unittest.TestCase):
    def test_protocol_accepts_only_known_messages_and_error_codes(self):
        self.assertIsNotNone(MacOSIOHIDInputMonitor._parse({"type": "ready"}))
        self.assertIsNotNone(MacOSIOHIDInputMonitor._parse({"type": "activity"}))
        self.assertIsNotNone(MacOSIOHIDInputMonitor._parse({
            "type": "error", "code": "input_monitoring_permission_denied"
        }))
        self.assertIsNone(MacOSIOHIDInputMonitor._parse({"type": "ready", "code": "unexpected"}))
        self.assertIsNone(MacOSIOHIDInputMonitor._parse({"type": "error", "code": "anything"}))
        self.assertIsNone(MacOSIOHIDInputMonitor._parse({"type": "activity", "code": "error"}))
        self.assertIsNone(MacOSIOHIDInputMonitor._parse({"type": "key", "value": "secret"}))

    def test_non_macos_platform_fails_closed(self):
        if os.sys.platform == "darwin":
            self.skipTest("platform guard applies outside macOS")
        monitor = MacOSIOHIDInputMonitor()
        try:
            snapshot = monitor.poll()
            self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
            self.assertEqual(snapshot.reason, "macos_only")
            self.assertIsNone(snapshot.user_input_idle)
        finally:
            monitor.close()

    def test_no_hid_activity_never_proves_physical_user_idle(self):
        monitor = MacOSIOHIDInputMonitor()
        try:
            snapshot = monitor.poll()
            self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
            self.assertIsNone(snapshot.user_input_idle)
        finally:
            monitor.close()

    def test_observed_hid_activity_is_active_then_returns_to_unknown(self):
        clock = _Clock()
        monitor = MacOSIOHIDInputMonitor(monotonic=clock)
        monitor._error = None
        monitor._queue = queue.Queue()
        monitor._queue.put({"type": "activity"})
        active = monitor.poll(idle_window_seconds=1.0)
        self.assertIs(active.state, InputActivityState.ACTIVE)
        self.assertIs(active.user_input_idle, False)

        clock.advance(1.1)
        expired = monitor.poll(idle_window_seconds=1.0)
        self.assertIs(expired.state, InputActivityState.UNKNOWN)
        self.assertIsNone(expired.user_input_idle)
        self.assertEqual(expired.reason, "physical_device_identity_unverified")

    def test_permission_denied_and_unknown_fail_closed_without_fallback(self):
        for code in (
            "input_monitoring_permission_denied",
            "input_monitoring_permission_unknown",
        ):
            with self.subTest(code=code):
                monitor = MacOSIOHIDInputMonitor()
                monitor._error = None
                monitor._queue = queue.Queue()
                monitor._queue.put({"type": "error", "code": code})
                snapshot = monitor.poll()
                self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
                self.assertEqual(snapshot.reason, code)
                self.assertIsNone(snapshot.user_input_idle)

    def test_malformed_ipc_fails_closed(self):
        monitor = MacOSIOHIDInputMonitor()
        monitor._error = None
        monitor._queue = queue.Queue()
        monitor._queue.put({"type": "error", "code": "unrecognized"})
        snapshot = monitor.poll()
        self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
        self.assertEqual(snapshot.reason, "malformed_helper_message")

    def test_helper_exit_fails_closed(self):
        monitor = MacOSIOHIDInputMonitor()
        monitor._error = None
        monitor._queue = queue.Queue()
        monitor._queue.put(None)
        snapshot = monitor.poll()
        self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
        self.assertEqual(snapshot.reason, "helper_process_exited")

    def test_process_start_failure_fails_closed(self):
        def fail_to_start(*args, **kwargs):
            raise OSError("process creation denied")

        with patch("age_new.macos_physical_input.sys.platform", "darwin"):
            monitor = MacOSIOHIDInputMonitor(process_factory=fail_to_start)
        try:
            snapshot = monitor.poll()
            self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
            self.assertEqual(snapshot.reason, "helper_startup_failed")
        finally:
            monitor.close()

    def test_close_is_idempotent_and_unknown(self):
        monitor = MacOSIOHIDInputMonitor()
        monitor.close()
        monitor.close()
        snapshot = monitor.poll()
        self.assertIs(snapshot.state, InputActivityState.UNKNOWN)
        self.assertEqual(snapshot.reason, "monitor_closed")

    def test_idle_window_must_be_finite_and_positive(self):
        monitor = MacOSIOHIDInputMonitor()
        try:
            for value in (0, -1, float("inf"), float("nan"), True):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    monitor.poll(value)
        finally:
            monitor.close()


if __name__ == "__main__":
    unittest.main()
