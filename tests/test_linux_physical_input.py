"""Tests for fail-closed Linux physical input activity monitoring."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from age_new.linux_physical_input import (
    InputActivityState,
    LinuxEvdevPhysicalInputMonitor,
)


class _Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class _Device:
    def __init__(self, events=()):
        self.events = list(events)
        self.closed = False

    def capabilities(self):
        return {1: [30], 2: [0]}

    def read_one(self):
        return self.events.pop(0) if self.events else None

    def close(self):
        self.closed = True


class _FloodDevice(_Device):
    def __init__(self, event_type):
        super().__init__()
        self.event_type = event_type
        self.read_count = 0

    def read_one(self):
        self.read_count += 1
        return SimpleNamespace(type=self.event_type)


class LinuxPhysicalInputMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sysfs = self.root / "sys" / "class" / "input"
        self.devices_root = self.root / "sys" / "devices"
        self.clock = _Clock()
        self.paths = []
        self.opened = {}

    def tearDown(self):
        self.temp.cleanup()

    def _add_device(self, event_name="event0", *, virtual=False, events=()):
        physical_root = self.devices_root / ("virtual" if virtual else "platform") / "input" / event_name
        physical_root.mkdir(parents=True)
        class_entry = self.sysfs / event_name
        class_entry.mkdir(parents=True)
        (class_entry / "device").symlink_to(physical_root, target_is_directory=True)
        path = "/dev/input/" + event_name
        self.paths.append(path)
        self.opened[path] = _Device(events)
        return path

    def _monitor(self, *, fail_open=False, fail_enumerate=False, max_events_per_poll=256):
        def enumerate_devices():
            if fail_enumerate:
                raise OSError("input subsystem unavailable")
            return list(self.paths)

        def open_device(path):
            if fail_open:
                raise PermissionError("permission denied")
            return self.opened[path]

        return LinuxEvdevPhysicalInputMonitor(
            device_enumerator=enumerate_devices,
            device_factory=open_device,
            sysfs_input_root=self.sysfs,
            monotonic=self.clock,
            max_events_per_poll=max_events_per_poll,
        )

    def test_requires_warmup_then_reports_idle(self):
        self._add_device()
        monitor = self._monitor()
        try:
            first = monitor.poll(1.0)
            self.assertEqual(first.state, InputActivityState.UNKNOWN)
            self.clock.advance(1.1)
            second = monitor.poll(1.0)
            self.assertEqual(second.state, InputActivityState.IDLE)
            self.assertIs(second.user_input_idle, True)
        finally:
            monitor.close()

    def test_physical_key_or_pointer_event_reports_active(self):
        path = self._add_device(events=[SimpleNamespace(type=1)])
        monitor = self._monitor()
        try:
            result = monitor.poll(1.0)
            self.assertEqual(result.state, InputActivityState.ACTIVE)
            self.assertIs(result.user_input_idle, False)
            self.assertEqual(result.device_count, 1)
            self.assertFalse(self.opened[path].closed)
        finally:
            monitor.close()

    def test_event_flood_is_bounded_and_observed_activity_wins(self):
        path = self._add_device()
        flood = _FloodDevice(LinuxEvdevPhysicalInputMonitor.EV_KEY)
        self.opened[path] = flood
        monitor = self._monitor(max_events_per_poll=7)
        try:
            result = monitor.poll(1.0)
            self.assertEqual(flood.read_count, 7)
            self.assertEqual(result.state, InputActivityState.ACTIVE)
            self.assertIs(result.user_input_idle, False)
        finally:
            monitor.close()

    def test_event_budget_exhaustion_without_activity_fails_closed(self):
        path = self._add_device()
        # EV_SYN is not itself evidence of physical user activity, but an
        # unbounded stream still means this sample was not fully observed.
        flood = _FloodDevice(0)
        self.opened[path] = flood
        monitor = self._monitor(max_events_per_poll=5)
        try:
            result = monitor.poll(1.0)
            self.assertEqual(flood.read_count, 5)
            self.assertEqual(result.state, InputActivityState.UNKNOWN)
            self.assertEqual(result.reason, "incomplete_device_observation")
            self.assertIsNone(result.user_input_idle)
        finally:
            monitor.close()

    def test_max_events_per_poll_must_be_a_positive_integer(self):
        for value in (0, -1, 1.5, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    LinuxEvdevPhysicalInputMonitor(
                        device_enumerator=lambda: (),
                        device_factory=lambda _path: None,
                        max_events_per_poll=value,
                    )

    def test_virtual_uinput_device_is_excluded(self):
        self._add_device(virtual=True, events=[SimpleNamespace(type=1)])
        monitor = self._monitor()
        try:
            result = monitor.poll(1.0)
            self.assertEqual(result.state, InputActivityState.UNKNOWN)
            self.assertEqual(result.reason, "no_accessible_physical_input_devices")
            self.assertEqual(result.device_count, 0)
        finally:
            monitor.close()

    def test_missing_device_permissions_fail_closed(self):
        self._add_device()
        monitor = self._monitor(fail_open=True)
        try:
            self.assertEqual(monitor.poll().state, InputActivityState.UNKNOWN)
        finally:
            monitor.close()

    def test_enumeration_failure_fails_closed(self):
        monitor = self._monitor(fail_enumerate=True)
        try:
            result = monitor.poll()
            self.assertEqual(result.state, InputActivityState.UNKNOWN)
            self.assertEqual(result.reason, "incomplete_device_observation")
        finally:
            monitor.close()

    def test_hotplug_restarts_idle_warmup(self):
        self._add_device()
        monitor = self._monitor()
        try:
            monitor.poll(1.0)
            self.clock.advance(1.1)
            self.assertEqual(monitor.poll(1.0).state, InputActivityState.IDLE)
            self._add_device("event1")
            self.assertEqual(monitor.poll(1.0).state, InputActivityState.UNKNOWN)
            self.clock.advance(1.1)
            self.assertEqual(monitor.poll(1.0).state, InputActivityState.IDLE)
        finally:
            monitor.close()

    def test_reused_event_path_reopens_replugged_device(self):
        path = self._add_device()
        monitor = self._monitor()
        old_device = self.opened[path]
        try:
            monitor.poll(1.0)
            self.clock.advance(1.1)
            self.assertEqual(monitor.poll(1.0).state, InputActivityState.IDLE)

            replacement_root = self.devices_root / "usb" / "input" / "event0"
            replacement_root.mkdir(parents=True)
            link = self.sysfs / "event0" / "device"
            link.unlink()
            link.symlink_to(replacement_root, target_is_directory=True)
            replacement_device = _Device()
            self.opened[path] = replacement_device

            result = monitor.poll(1.0)
            self.assertEqual(result.state, InputActivityState.UNKNOWN)
            self.assertEqual(result.reason, "warmup_or_hotplug_window")
            self.assertTrue(old_device.closed)
            self.assertFalse(replacement_device.closed)
            self.clock.advance(1.1)
            self.assertEqual(monitor.poll(1.0).state, InputActivityState.IDLE)
        finally:
            monitor.close()

    def test_capability_failure_closes_newly_opened_descriptor(self):
        self._add_device()

        class BrokenCapabilitiesDevice(_Device):
            def capabilities(self):
                raise OSError("capability query failed")

        broken = BrokenCapabilitiesDevice()
        monitor = LinuxEvdevPhysicalInputMonitor(
            device_enumerator=lambda: list(self.paths),
            device_factory=lambda _path: broken,
            sysfs_input_root=self.sysfs,
            monotonic=self.clock,
        )
        try:
            result = monitor.poll()
            self.assertEqual(result.state, InputActivityState.UNKNOWN)
            self.assertTrue(broken.closed)
            self.assertEqual(result.device_count, 0)
        finally:
            monitor.close()

    def test_read_error_fails_closed_unless_activity_was_observed(self):
        self._add_device()
        monitor = self._monitor()
        device = self.opened["/dev/input/event0"]
        try:
            monitor.poll(1.0)
            self.clock.advance(1.1)
            device.read_one = lambda: (_ for _ in ()).throw(OSError("read failed"))
            result = monitor.poll(1.0)
            self.assertEqual(result.state, InputActivityState.UNKNOWN)
            self.assertEqual(result.reason, "incomplete_device_observation")
        finally:
            monitor.close()

    def test_closed_monitor_is_unknown(self):
        self._add_device()
        monitor = self._monitor()
        monitor.close()
        self.assertEqual(monitor.poll().state, InputActivityState.UNKNOWN)

    def test_invalid_idle_window_is_rejected(self):
        monitor = self._monitor()
        try:
            for value in (0, -1, float("inf"), float("nan"), True):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        monitor.poll(value)
        finally:
            monitor.close()


if __name__ == "__main__":
    unittest.main()
