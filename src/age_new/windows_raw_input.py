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
                    break
                if parsed.kind == "error":
                    self._error = "raw_input_registration_failed"
                    break
            else:
                self._error = "helper_startup_timeout"
            if self._error is None and not self._queue.empty():
                pass
            elif self._error is None and self._process.poll() is not None:
                self._error = "helper_process_exited"
        except Exception:
            self._error = "helper_startup_failed"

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
        if self._process is not None:
            try:
                self._process.terminate()
                self._process.wait(timeout=1)
            except Exception:
                try:
                    self._process.kill()
                    self._process.wait(timeout=1)
                except Exception:
                    pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def _helper_main() -> int:
    """Win32 message-only window receiving Raw Input without payload inspection."""
    if sys.platform != "win32":
        return 2
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    instance = kernel32.GetModuleHandleW(None)
    WM_INPUT, WM_INPUT_DEVICE_CHANGE = 0x00FF, 0x00FE
    WM_CLOSE, WM_DESTROY = 0x0010, 0x0002
    RID_INPUT, RIDEV_INPUTSINK, RIDEV_DEVNOTIFY = 0x10000003, 0x100, 0x2000
    RIM_TYPEMOUSE, RIM_TYPEKEYBOARD = 0, 1
    HWND_MESSAGE = wintypes.HWND(-3)

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT),
                    ("dwFlags", wintypes.DWORD), ("hwndTarget", wintypes.HWND)]

    class RAWINPUTDEVICELIST(ctypes.Structure):
        _fields_ = [("hDevice", wintypes.HANDLE), ("dwType", wintypes.DWORD)]

    class RAWINPUTHEADER(ctypes.Structure):
        _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD),
                    ("hDevice", wintypes.HANDLE), ("wParam", wintypes.WPARAM)]

    def count_devices():
        count = wintypes.UINT(0)
        user32.GetRawInputDeviceList(None, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST))
        if not count.value:
            return 0
        items = (RAWINPUTDEVICELIST * count.value)()
        result = user32.GetRawInputDeviceList(items, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST))
        if result == 0xFFFFFFFF:
            raise OSError("GetRawInputDeviceList failed")
        return sum(x.dwType in (RIM_TYPEMOUSE, RIM_TYPEKEYBOARD) for x in items[:count.value])

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    def emit(kind):
        print(json.dumps({"type": kind, "device_count": count_devices()}), flush=True)

    @WNDPROC
    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_INPUT:
            size = wintypes.UINT(0)
            result = user32.GetRawInputData(wintypes.HANDLE(lparam), RID_INPUT, None,
                                            ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER))
            if result == 0xFFFFFFFF or size.value < ctypes.sizeof(RAWINPUTHEADER):
                emit("error")
            else:
                emit("activity")
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == WM_INPUT_DEVICE_CHANGE:
            emit("devices_changed")
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    name = "AgeNewRawInputWindow"
    wc = WNDCLASSW()
    wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = wndproc, instance, name
    if not user32.RegisterClassW(ctypes.byref(wc)) and ctypes.get_last_error() != 1410:
        emit("error")
        return 3
    hwnd = user32.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0, HWND_MESSAGE, None, instance, None)
    if not hwnd:
        emit("error")
        return 4
    devices = (RAWINPUTDEVICE * 2)(
        RAWINPUTDEVICE(1, 2, RIDEV_INPUTSINK | RIDEV_DEVNOTIFY, hwnd),
        RAWINPUTDEVICE(1, 6, RIDEV_INPUTSINK | RIDEV_DEVNOTIFY, hwnd),
    )
    if not user32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(RAWINPUTDEVICE)):
        user32.DestroyWindow(hwnd)
        emit("error")
        return 5
    emit("ready")
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


if __name__ == "__main__" and "--helper" in sys.argv:
    raise SystemExit(_helper_main())
