"""Thread-safe cooperative cancellation signal for bounded inference work."""
from __future__ import annotations

import threading


class InferenceCancelled(RuntimeError):
    """Inference was cancelled or its deadline expired."""


class CancellationToken:
    """One-way cancellation signal; provider adapters should observe it during I/O."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason = "cancelled"

    def cancel(self, reason: str = "cancelled") -> bool:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("cancellation reason must be non-empty")
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._event.set()
            return True

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        if not self._event.is_set():
            return None
        with self._lock:
            return self._reason

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise InferenceCancelled(self.reason or "cancelled")
