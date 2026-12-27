"""Read-only Linux physical-input activity detection using evdev.

Only non-virtual kernel input devices are observed. This module never grabs,
injects, or suppresses input. Any incomplete observation fails closed.
"""
from __future__ import annotations

import math
from pathlib import Path
import threading
import time
from typing import Callable, Iterable

from age_new.input_activity import InputActivitySnapshot, InputActivityState


class LinuxEvdevPhysicalInputMonitor:
    """Observe physical Linux input devices without consuming their events.

    A device is considered physical only when its sysfs target is beneath
    /sys/devices and has no virtual path component. Virtual uinput devices
    (including automation-created devices) are excluded. The monitor requires
    an uninterrupted warm-up interval after startup or hotplug before it can
    report IDLE. Missing permissions, missing devices, or read errors yield
    UNKNOWN rather than an unsafe idle assertion.
    """

    EV_KEY = 1
    EV_REL = 2
    EV_ABS = 3
    EV_SW = 5

    def __init__(
        self,
        *,
        device_enumerator: Callable[[], Iterable[str]] | None = None,
        device_factory: Callable[[str], object] | None = None,
        sysfs_input_root: str | Path = "/sys/class/input",
        monotonic: Callable[[], float] = time.monotonic,
        max_events_per_poll: int = 256,
    ) -> None:
        if (
            isinstance(max_events_per_poll, bool)
            or not isinstance(max_events_per_poll, int)
            or max_events_per_poll < 1
        ):
            raise ValueError("max_events_per_poll must be a positive integer")
        self._max_events_per_poll = max_events_per_poll
        self._clock = monotonic
        self._sysfs_input_root = Path(sysfs_input_root)
        self._devices: dict[str, object] = {}
        # Include sysfs inode identity so eventN reuse/replug cannot retain a stale fd.
        self._device_targets: dict[str, tuple[str, int, int]] = {}
        self._last_activity_at: float | None = None
        self._ready_at: float | None = None
        self._lock = threading.RLock()
        self._closed = False
        self._initialization_error: str | None = None

        if device_enumerator is None or device_factory is None:
            try:
                import evdev
            except ImportError:
                self._initialization_error = "evdev_unavailable"
            else:
                device_enumerator = device_enumerator or evdev.list_devices
                device_factory = device_factory or evdev.InputDevice

        self._enumerate = device_enumerator
        self._open_device = device_factory

    def _refresh_devices(self, now: float, idle_window_seconds: float) -> bool:
        """Refresh descriptors and detect event-node reuse. Return incomplete status."""
        if self._enumerate is None or self._open_device is None:
            return True
        try:
            paths = set(self._enumerate())
        except Exception:
            return True

        incomplete = False

        def close_path(path: str) -> None:
            device = self._devices.pop(path, None)
            self._device_targets.pop(path, None)
            if device is not None:
                try:
                    device.close()
                except Exception:
                    nonlocal_incomplete[0] = True

        nonlocal_incomplete = [False]
        for stale_path in set(self._devices) - paths:
            close_path(stale_path)

        devices_root = self._sysfs_input_root.parent.parent / "devices"
        for path in paths:
            name = Path(path).name
            if not name.startswith("event"):
                continue
            sysfs_device = self._sysfs_input_root / name / "device"
            try:
                target = sysfs_device.resolve(strict=True)
                root = devices_root.resolve(strict=True)
                relative = target.relative_to(root)
                stat = target.stat()
                identity = (str(target), stat.st_dev, stat.st_ino)
            except (OSError, RuntimeError, ValueError):
                # An unresolved identity must never leave an old descriptor trusted.
                close_path(path)
                incomplete = True
                continue

            if "virtual" in relative.parts:
                close_path(path)
                continue

            if path in self._devices and self._device_targets.get(path) == identity:
                continue

            # The kernel reused eventN for a different device (or its sysfs inode changed).
            if path in self._devices:
                close_path(path)

            device = None
            try:
                device = self._open_device(path)
                capabilities = device.capabilities()
                if not ({self.EV_KEY, self.EV_REL, self.EV_ABS, self.EV_SW} & set(capabilities)):
                    device.close()
                    continue
            except Exception:
                if device is not None:
                    try:
                        device.close()
                    except Exception:
                        pass
                incomplete = True
                continue

            self._devices[path] = device
            self._device_targets[path] = identity
            # A newly attached device may have had activity before we opened it.
            self._ready_at = max(self._ready_at or now, now + idle_window_seconds)

        return incomplete or nonlocal_incomplete[0]

    def poll(self, idle_window_seconds: float = 1.0) -> InputActivitySnapshot:
        """Sample pending physical events and report ACTIVE, IDLE, or UNKNOWN."""
        if (
            isinstance(idle_window_seconds, bool)
            or not isinstance(idle_window_seconds, (int, float))
            or not math.isfinite(idle_window_seconds)
            or idle_window_seconds <= 0
        ):
            raise ValueError("idle_window_seconds must be a finite positive number")

        with self._lock:
            now = self._clock()
            if self._closed:
                return InputActivitySnapshot(
                    InputActivityState.UNKNOWN, now, self._last_activity_at,
                    len(self._devices), "monitor_closed",
                )
            if self._initialization_error:
                return InputActivitySnapshot(
                    InputActivityState.UNKNOWN, now, self._last_activity_at,
                    0, self._initialization_error,
                )

            incomplete = self._refresh_devices(now, float(idle_window_seconds))
            observed_activity = False
            processed_events = 0
            for device in tuple(self._devices.values()):
                try:
                    while processed_events < self._max_events_per_poll:
                        event = device.read_one()
                        if event is None:
                            break
                        processed_events += 1
                        if event.type in {self.EV_KEY, self.EV_REL, self.EV_ABS, self.EV_SW}:
                            observed_activity = True
                    if processed_events >= self._max_events_per_poll:
                        # We cannot prove the remaining queue is empty without
                        # exceeding this poll's work budget. Never infer IDLE
                        # from a partially drained event stream.
                        incomplete = True
                        break
                except Exception:
                    incomplete = True

            if observed_activity:
                self._last_activity_at = now

            if self._last_activity_at is not None and now - self._last_activity_at < idle_window_seconds:
                state = InputActivityState.ACTIVE
                reason = "physical_input_observed"
            elif incomplete:
                state = InputActivityState.UNKNOWN
                reason = "incomplete_device_observation"
            elif not self._devices:
                state = InputActivityState.UNKNOWN
                reason = "no_accessible_physical_input_devices"
            elif self._ready_at is None or now < self._ready_at:
                state = InputActivityState.UNKNOWN
                reason = "warmup_or_hotplug_window"
            else:
                state = InputActivityState.IDLE
                reason = "all_physical_devices_observed_idle"

            return InputActivitySnapshot(
                state, now, self._last_activity_at, len(self._devices), reason,
            )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for device in tuple(self._devices.values()):
                try:
                    device.close()
                except Exception:
                    pass
            self._devices.clear()
            self._device_targets.clear()

    def __enter__(self) -> "LinuxEvdevPhysicalInputMonitor":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
