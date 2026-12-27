"""Fail-closed macOS Input Monitoring activity observer.

The helper uses IOKit IOHIDManager in a dedicated process. It checks the
existing TCC Input Monitoring decision and never requests permission itself.
It reports activity only; HID element values and key contents are never read.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

from age_new.linux_physical_input import InputActivitySnapshot, InputActivityState


@dataclass(frozen=True, slots=True)
class _Message:
    kind: str
    code: str | None = None


_ERROR_CODES = {
    "input_monitoring_permission_denied",
    "input_monitoring_permission_unknown",
    "input_monitoring_api_unavailable",
    "iohid_manager_create_failed",
    "iohid_manager_open_failed",
    "iohid_runtime_error",
}


class MacOSIOHIDInputMonitor:
    """Observe HID activity without reading values or changing system input."""

    def __init__(
        self,
        *,
        process_factory: Callable[..., object] = subprocess.Popen,
        monotonic: Callable[[], float] = time.monotonic,
        startup_timeout: float = 3.0,
    ) -> None:
        if (
            isinstance(startup_timeout, bool)
            or not isinstance(startup_timeout, (int, float))
            or not math.isfinite(startup_timeout)
            or startup_timeout <= 0
        ):
            raise ValueError("startup_timeout must be finite and positive")
        self._clock = monotonic
        self._queue: queue.Queue[dict | None] = queue.Queue()
        self._last_activity: float | None = None
        self._closed = False
        self._process = None
        self._reader: threading.Thread | None = None
        self._error = None if sys.platform == "darwin" else "macos_only"
        if self._error is not None:
            return
        try:
            self._process = process_factory(
                [sys.executable, "-m", "age_new.macos_physical_input", "--helper"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
            self._reader = threading.Thread(
                target=self._read_messages,
                name="age-new-macos-hid-reader",
                daemon=True,
            )
            self._reader.start()
            deadline = self._clock() + startup_timeout
            ready = False
            while self._clock() < deadline:
                try:
                    raw = self._queue.get(
                        timeout=min(0.05, max(0.0, deadline - self._clock()))
                    )
                except queue.Empty:
                    if self._process.poll() is not None:
                        break
                    continue
                message = self._parse(raw)
                if message is None:
                    self._error = "malformed_helper_message"
                    break
                if message.kind == "ready":
                    ready = True
                    break
                if message.kind == "error":
                    self._error = message.code or "iohid_runtime_error"
                    break
            if not ready and self._error is None:
                self._error = (
                    "helper_process_exited"
                    if self._process.poll() is not None
                    else "helper_startup_timeout"
                )
            if self._error is not None:
                self._stop_process()
        except Exception:
            self._error = "helper_startup_failed"
            self._stop_process()

    def _stop_process(self) -> None:
        if self._process is None:
            return
        try:
            self._process.terminate()
            self._process.wait(timeout=1.0)
        except Exception:
            try:
                self._process.kill()
                self._process.wait(timeout=1.0)
            except Exception:
                pass

    @staticmethod
    def _parse(raw: object) -> _Message | None:
        if not isinstance(raw, dict):
            return None
        kind = raw.get("type")
        if kind not in {"ready", "activity", "error"}:
            return None
        code = raw.get("code")
        if kind == "error":
            if code not in _ERROR_CODES:
                return None
        elif code is not None:
            return None
        return _Message(kind, code)

    def _read_messages(self) -> None:
        try:
            for line in self._process.stdout:
                try:
                    self._queue.put(json.loads(line))
                except (TypeError, ValueError):
                    self._queue.put({})
        except Exception:
            pass
        finally:
            self._queue.put(None)

    def poll(self, idle_window_seconds: float = 1.0) -> InputActivitySnapshot:
        if (
            isinstance(idle_window_seconds, bool)
            or not isinstance(idle_window_seconds, (int, float))
            or not math.isfinite(idle_window_seconds)
            or idle_window_seconds <= 0
        ):
            raise ValueError("idle_window_seconds must be finite and positive")
        now = self._clock()
        if self._closed:
            return InputActivitySnapshot(
                InputActivityState.UNKNOWN, now, self._last_activity, 0, "monitor_closed"
            )
        if self._error:
            return InputActivitySnapshot(
                InputActivityState.UNKNOWN, now, self._last_activity, 0, self._error
            )
        while True:
            try:
                raw = self._queue.get_nowait()
            except queue.Empty:
                break
            if raw is None:
                self._error = "helper_process_exited"
                break
            message = self._parse(raw)
            if message is None:
                self._error = "malformed_helper_message"
                break
            if message.kind == "activity":
                self._last_activity = now
            elif message.kind == "error":
                self._error = message.code or "iohid_runtime_error"

        if self._error:
            state, reason = InputActivityState.UNKNOWN, self._error
        elif self._last_activity is not None and now - self._last_activity < idle_window_seconds:
            state, reason = InputActivityState.ACTIVE, "hid_input_activity_observed"
        else:
            # We cannot yet prove that every observed HID source is physical.
            state, reason = InputActivityState.UNKNOWN, "physical_device_identity_unverified"
        return InputActivitySnapshot(state, now, self._last_activity, 0, reason)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_process()

    def __enter__(self) -> "MacOSIOHIDInputMonitor":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


def _helper_main() -> int:
    """Run IOHIDManager in a child process after a non-prompting TCC check."""
    if sys.platform != "darwin":
        return 2

    try:
        iokit = ctypes.CDLL(
            "/System/Library/Frameworks/IOKit.framework/IOKit", use_errno=True
        )
        core_foundation = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation",
            use_errno=True,
        )
        check_access = iokit.IOHIDCheckAccess
    except (OSError, AttributeError):
        print(json.dumps({"type": "error", "code": "input_monitoring_api_unavailable"}), flush=True)
        return 3

    # IOHIDRequestTypeListenEvent = 1; AccessType: granted=0, denied=1, unknown=2.
    check_access.argtypes = [ctypes.c_uint32]
    check_access.restype = ctypes.c_uint32
    access = check_access(1)
    if access == 1:
        print(json.dumps({"type": "error", "code": "input_monitoring_permission_denied"}), flush=True)
        return 4
    if access == 2:
        print(json.dumps({"type": "error", "code": "input_monitoring_permission_unknown"}), flush=True)
        return 5
    if access != 0:
        print(json.dumps({"type": "error", "code": "input_monitoring_api_unavailable"}), flush=True)
        return 6

    try:
        manager_create = iokit.IOHIDManagerCreate
        manager_create.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        manager_create.restype = ctypes.c_void_p
        manager = manager_create(None, 0)
        if not manager:
            raise RuntimeError("IOHIDManagerCreate returned NULL")

        set_matching = iokit.IOHIDManagerSetDeviceMatching
        set_matching.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        set_matching.restype = None
        set_matching(manager, None)  # Enumerate HID devices; classify conservatively.

        callback_type = ctypes.CFUNCTYPE(
            None, ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p
        )

        def emit(kind: str, code: str | None = None) -> None:
            message = {"type": kind}
            if code is not None:
                message["code"] = code
            print(json.dumps(message), flush=True)

        @callback_type
        def on_input_value(context, result, sender, value):
            # Never inspect IOHIDValue or its element value; event presence is enough.
            if result == 0:
                emit("activity")
            else:
                emit("error", "iohid_runtime_error")

        register_callback = iokit.IOHIDManagerRegisterInputValueCallback
        register_callback.argtypes = [ctypes.c_void_p, callback_type, ctypes.c_void_p]
        register_callback.restype = None
        register_callback(manager, on_input_value, None)

        run_loop_get_current = core_foundation.CFRunLoopGetCurrent
        run_loop_get_current.argtypes = []
        run_loop_get_current.restype = ctypes.c_void_p
        run_loop_run = core_foundation.CFRunLoopRun
        run_loop_run.argtypes = []
        run_loop_run.restype = None
        run_loop_mode = ctypes.c_void_p.in_dll(
            core_foundation, "kCFRunLoopDefaultMode"
        ).value
        if not run_loop_mode:
            raise RuntimeError("CFRunLoop default mode unavailable")

        run_loop = run_loop_get_current()
        schedule = iokit.IOHIDManagerScheduleWithRunLoop
        schedule.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        schedule.restype = None
        schedule(manager, run_loop, run_loop_mode)

        manager_open = iokit.IOHIDManagerOpen
        manager_open.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        manager_open.restype = ctypes.c_int32
        result = manager_open(manager, 0)
        if result != 0:
            emit("error", "iohid_manager_open_failed")
            return 7

        emit("ready")
        run_loop_run()
        return 0
    except Exception:
        print(json.dumps({"type": "error", "code": "iohid_manager_create_failed"}), flush=True)
        return 8


if __name__ == "__main__" and "--helper" in sys.argv:
    raise SystemExit(_helper_main())
