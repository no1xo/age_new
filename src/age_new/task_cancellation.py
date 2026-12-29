"""In-memory cooperative cancellation for active Task execution attempts."""
from __future__ import annotations

from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.domain.ids import TaskId


class TaskCancelled(InferenceCancelled):
    """A Task execution attempt was cooperatively cancelled."""


class TaskCancellationToken(CancellationToken):
    """One-way cancellation signal linked to the Task and optional caller token."""

    def __init__(self, linked_token: CancellationToken | None = None) -> None:
        super().__init__()
        if linked_token is not None and not isinstance(linked_token, CancellationToken):
            raise TypeError("linked_token must be CancellationToken or None")
        if linked_token is self:
            raise ValueError("a cancellation token cannot be linked to itself")
        self._linked_token = linked_token

    @property
    def linked_token(self) -> CancellationToken | None:
        return self._linked_token

    @property
    def is_cancelled(self) -> bool:
        return super().is_cancelled or bool(
            self._linked_token is not None and self._linked_token.is_cancelled
        )

    @property
    def reason(self) -> str | None:
        if super().is_cancelled:
            return super().reason
        if self._linked_token is not None:
            return self._linked_token.reason
        return None

    def raise_if_cancelled(self) -> None:
        if super().is_cancelled:
            raise TaskCancelled(super().reason or "task_cancelled")
        if self._linked_token is not None:
            self._linked_token.raise_if_cancelled()


class TaskCancellationRegistry:
    """Tracks only currently registered in-process Task execution tokens.

    Cancellation is best-effort and transient. Durable Task state and fenced lease
    validation remain authoritative across process restarts.
    """

    def __init__(self) -> None:
        import threading
        self._lock = threading.RLock()
        self._tokens: dict[TaskId, TaskCancellationToken] = {}

    def register(
        self,
        task_id: TaskId,
        *,
        linked_token: CancellationToken | None = None,
    ) -> TaskCancellationToken:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if linked_token is not None and not isinstance(linked_token, CancellationToken):
            raise TypeError("linked_token must be CancellationToken or None")
        with self._lock:
            token = self._tokens.get(task_id)
            if token is None:
                token = TaskCancellationToken(linked_token)
                self._tokens[task_id] = token
            elif linked_token is not None and token.linked_token is not linked_token:
                raise RuntimeError("Task already has an active execution with a different cancellation token")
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
