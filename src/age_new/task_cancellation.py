"""In-memory cooperative cancellation for active Task execution attempts."""
from __future__ import annotations

import threading

from age_new.domain.ids import TaskId


class TaskCancelled(RuntimeError):
    """A Task execution attempt was cooperatively cancelled."""


class TaskCancellationToken:
    """One-way cancellation signal for one Task execution owner."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason = "task_cancelled"

    def cancel(self, reason: str = "task_cancelled") -> bool:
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
            raise TaskCancelled(self.reason or "task_cancelled")


class TaskCancellationRegistry:
    """Tracks only currently registered in-process Task execution tokens.

    Cancellation is best-effort and transient. Durable Task state and fenced lease
    validation remain authoritative across process restarts.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tokens: dict[TaskId, TaskCancellationToken] = {}

    def register(self, task_id: TaskId) -> TaskCancellationToken:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        with self._lock:
            token = self._tokens.get(task_id)
            if token is None:
                token = TaskCancellationToken()
                self._tokens[task_id] = token
            return token

    def cancel(self, task_id: TaskId, *, reason: str) -> bool:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        with self._lock:
            token = self._tokens.get(task_id)
            if token is None:
                return False
            return token.cancel(reason)

    def unregister(self, task_id: TaskId, token: TaskCancellationToken) -> bool:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(token, TaskCancellationToken):
            raise TypeError("token must be TaskCancellationToken")
        with self._lock:
            if self._tokens.get(task_id) is not token:
                return False
            del self._tokens[task_id]
            return True

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._tokens)
