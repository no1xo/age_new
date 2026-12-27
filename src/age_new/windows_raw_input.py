"""Fail-closed Windows Raw Input activity monitor.

Raw Input registration is isolated in a helper process because registration is
process-scoped. This initial probe never reports IDLE: without a trustworthy
physical-device ancestry classifier, absence of input is not proof of user idle.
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
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

from age_new.linux_physical_input import InputActivitySnapshot, InputActivityState


@dataclass(frozen=True, slots=True)
class _Message:
    kind: str
    device_count: int


class WindowsRawInputMonitor:
    """Observe activity only; never read key values, inject, or suppress input."""

    def __init__(
        self,
        *,
        process_factory: Callable[..., object] = subprocess.Popen,
        monotonic: Callable[[], float] = time.monotonic,
        startup_timeout: float = 3.0,
    ) -> None:
        if not math.isfinite(startup_timeout) or startup_timeout <= 0:
            raise ValueError("startup_timeout must be finite and positive")
        self._clock = monotonic
        self._queue: queue.Queue[dict | None] = queue.Queue()
        self._last_activity: float | None = None
        self._device_count = 0
        self._error = None if os.name == "nt" else "windows_only"
        self._closed = False
        self._process = None
        self._reader = None
        if self._error is not None:
            return
        try:
            self._process = process_factory(
                [sys.executable, "-m", "age_new.windows_raw_input", "--helper"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
            )
            self._reader = threading.Thread(target=self._read, daemon=True)
            self._reader.start()
            deadline = self._clock() + startup_timeout
            ready = False
            while self._clock() < deadline:
                try:
                    raw = self._queue.get(timeout=min(0.05, max(0, deadline - self._clock())))
                except queue.Empty:
                    if self._process.poll() is not None:
                        break
                    continue
                parsed = self._parse(raw)
                if parsed is None:
                    self._error = "malformed_helper_message"
                    break
                if parsed.kind == "ready":
                    self._device_count = parsed.device_count
                    ready = True
                    break
                if parsed.kind == "error":
                    self._error = "raw_input_registration_failed"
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
            self._process.wait(timeout=1)
        except Exception:
            try:
                self._process.kill()
                self._process.wait(timeout=1)
            except Exception:
                pass

    @staticmethod
    def _parse(raw: object) -> _Message | None:
        if not isinstance(raw, dict):
            return None
        kind, count = raw.get("type"), raw.get("device_count", 0)
        if kind not in {"ready", "activity", "devices_changed", "error"}:
            return None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        return _Message(kind, count)

    def _read(self) -> None:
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
            return InputActivitySnapshot(InputActivityState.UNKNOWN, now, self._last_activity, self._device_count, "monitor_closed")
        if self._error:
            return InputActivitySnapshot(InputActivityState.UNKNOWN, now, self._last_activity, self._device_count, self._error)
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
            self._device_count = message.device_count
            if message.kind == "activity":
                self._last_activity = now
            elif message.kind == "error":
                self._error = "raw_input_runtime_error"
        if self._error:
            state, reason = InputActivityState.UNKNOWN, self._error
        elif self._last_activity is not None and now - self._last_activity < idle_window_seconds:
            state, reason = InputActivityState.ACTIVE, "raw_input_activity_observed"
        else:
            state, reason = InputActivityState.UNKNOWN, "physical_device_identity_unverified"
        return InputActivitySnapshot(state, now, self._last_activity, self._device_count, reason)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_process()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def _helper_main() -> int:
    """Win32 message-only window receiving activity-only Raw Input notifications."""
    if sys.platform != "win32":
        return 2

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
    instance = kernel32.GetModuleHandleW(None)

    WM_INPUT, WM_INPUT_DEVICE_CHANGE = 0x00FF, 0x00FE
    WM_CLOSE, WM_DESTROY = 0x0010, 0x0002
    RIDEV_INPUTSINK, RIDEV_DEVNOTIFY = 0x00000100, 0x00002000
    RIM_TYPEMOUSE, RIM_TYPEKEYBOARD = 0, 1
    HWND_MESSAGE = wintypes.HWND(-3)

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT),
                    ("dwFlags", wintypes.DWORD), ("hwndTarget", wintypes.HWND)]

    class RAWINPUTDEVICELIST(ctypes.Structure):
        _fields_ = [("hDevice", wintypes.HANDLE), ("dwType", wintypes.DWORD)]

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    user32.GetRawInputDeviceList.argtypes = [
        ctypes.POINTER(RAWINPUTDEVICELIST), ctypes.POINTER(wintypes.UINT), wintypes.UINT
    ]
    user32.GetRawInputDeviceList.restype = wintypes.UINT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.RegisterRawInputDevices.argtypes = [
        ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT
    ]
    user32.RegisterRawInputDevices.restype = wintypes.BOOL
    user32.DefWindowProcW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    ]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
    ]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t

    def count_devices() -> int:
        count = wintypes.UINT(0)
        result = user32.GetRawInputDeviceList(
            None, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST)
        )
        if result == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        if count.value == 0:
            return 0
        entries = (RAWINPUTDEVICELIST * count.value)()
        result = user32.GetRawInputDeviceList(
            entries, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST)
        )
        if result == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return sum(
            1 for item in entries[:count.value]
            if item.dwType in (RIM_TYPEMOUSE, RIM_TYPEKEYBOARD)
        )

    device_count = 0

    def emit(kind: str) -> None:
        sys.stdout.write(json.dumps({"type": kind, "device_count": device_count}) + "\n")
        sys.stdout.flush()

    @WNDPROC
    def wndproc(hwnd, message, wparam, lparam):
        nonlocal device_count
        if message == WM_INPUT:
            # The message itself proves input activity. Do not read RAWINPUT payload.
            emit("activity")
            # Required cleanup for foreground WM_INPUT; does not inject or suppress input.
            return user32.DefWindowProcW(hwnd, message, wparam, lparam)
        if message == WM_INPUT_DEVICE_CHANGE:
            try:
                device_count = count_devices()
                emit("devices_changed")
            except OSError:
                emit("error")
            return 0
        if message == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if message == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, message, wparam, lparam)

    class_name = f"AgeNewRawInputWindow_{os.getpid()}"
    window_class = WNDCLASSW()
    window_class.lpfnWndProc = wndproc
    window_class.hInstance = instance
    window_class.lpszClassName = class_name
    if not user32.RegisterClassW(ctypes.byref(window_class)):
        raise ctypes.WinError(ctypes.get_last_error())

    hwnd = user32.CreateWindowExW(
        0, class_name, class_name, 0, 0, 0, 0, 0,
        HWND_MESSAGE, None, instance, None,
    )
    if not hwnd:
        raise ctypes.WinError(ctypes.get_last_error())

    registrations = (RAWINPUTDEVICE * 2)(
        RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK | RIDEV_DEVNOTIFY, hwnd),
        RAWINPUTDEVICE(0x01, 0x06, RIDEV_INPUTSINK | RIDEV_DEVNOTIFY, hwnd),
    )
    if not user32.RegisterRawInputDevices(
        registrations, 2, ctypes.sizeof(RAWINPUTDEVICE)
    ):
        error = ctypes.WinError(ctypes.get_last_error())
        user32.DestroyWindow(hwnd)
        emit("error")
        raise error

    try:
        device_count = count_devices()
    except OSError:
        user32.DestroyWindow(hwnd)
        emit("error")
        return 6
    emit("ready")
    message = wintypes.MSG()
    while True:
        result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
        if result == -1:
            raise ctypes.WinError(ctypes.get_last_error())
        if result == 0:
            break
        user32.TranslateMessage(ctypes.byref(message))
        user32.DispatchMessageW(ctypes.byref(message))
    return 0

if __name__ == "__main__" and "--helper" in sys.argv:
    raise SystemExit(_helper_main())
