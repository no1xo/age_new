"""Bounded, deterministic fair scheduling for ready Task admission.

This scheduler is process-local. Durable Task state remains canonical; callers rebuild
its waiting set from READY/QUEUED Task records after restart.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import math
import threading
from typing import Callable

from age_new.domain.tasks import Task


class PriorityClass(IntEnum):
    CRITICAL = 0
    HIGH = 1
    NORMAL = 2
    BACKGROUND = 3


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    task_id: str
    workspace_id: str
    priority: PriorityClass
    enqueued_at: float
    sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError("task_id must be non-empty")
        if not isinstance(self.workspace_id, str) or not self.workspace_id.strip():
            raise ValueError("workspace_id must be non-empty")
        if not isinstance(self.priority, PriorityClass):
            raise TypeError("priority must be PriorityClass")
        if not isinstance(self.enqueued_at, (int, float)) or isinstance(self.enqueued_at, bool) or not math.isfinite(self.enqueued_at):
            raise ValueError("enqueued_at must be finite")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise ValueError("sequence must be positive")


class SchedulerQueueFull(RuntimeError):
    """The bounded waiting queue has no remaining capacity."""


class DuplicateScheduledTask(ValueError):
    """A Task may appear only once in the waiting queue."""


class FairTaskScheduler:
    """Bounded priority scheduler with workspace round-robin and starvation aging.

    Lower numeric priority is more urgent. Every aging interval promotes a waiting
    task by one class, capped at CRITICAL. Within the best effective class, workspaces
    are served round-robin; tasks within each workspace retain FIFO order.
    """

    def __init__(
        self,
        *,
        max_queue_size: int,
        aging_interval_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int) or max_queue_size < 1:
            raise ValueError("max_queue_size must be a positive integer")
        if not isinstance(aging_interval_seconds, (int, float)) or isinstance(aging_interval_seconds, bool) or not math.isfinite(aging_interval_seconds) or aging_interval_seconds <= 0:
            raise ValueError("aging_interval_seconds must be finite and positive")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.max_queue_size = max_queue_size
        self.aging_interval_seconds = float(aging_interval_seconds)
        self._clock = clock
        self._lock = threading.RLock()
        self._items: dict[str, ScheduledTask] = {}
        self._next_sequence = 1
        self._last_workspace_by_priority: dict[PriorityClass, str] = {}

    def _now(self) -> float:
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("scheduler clock must return a finite monotonic timestamp")
        return float(now)

    def enqueue(
        self,
        task_id: str,
        workspace_id: str,
        priority: PriorityClass = PriorityClass.NORMAL,
    ) -> ScheduledTask:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be non-empty")
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("workspace_id must be non-empty")
        if not isinstance(priority, PriorityClass):
            raise TypeError("priority must be PriorityClass")
        now = self._now()
        with self._lock:
            if task_id in self._items:
                raise DuplicateScheduledTask(task_id)
            if len(self._items) >= self.max_queue_size:
                raise SchedulerQueueFull("bounded Task queue is full")
            item = ScheduledTask(task_id, workspace_id, priority, now, self._next_sequence)
            self._next_sequence += 1
            self._items[task_id] = item
            return item

    def enqueue_task(self, task: Task) -> ScheduledTask:
        """Enqueue a durable Task using its persisted priority and workspace scope."""
        if not isinstance(task, Task):
            raise TypeError("task must be Task")
        return self.enqueue(
            str(task.contract.task_id),
            str(task.contract.workspace_id),
            PriorityClass[task.contract.priority.name],
        )

    def _effective_priority(self, item: ScheduledTask, now: float) -> PriorityClass:
        age = max(0.0, now - item.enqueued_at)
        promotions = int(age // self.aging_interval_seconds)
        return PriorityClass(max(int(PriorityClass.CRITICAL), int(item.priority) - promotions))

    def dequeue(self) -> ScheduledTask | None:
        now = self._now()
        with self._lock:
            if not self._items:
                return None
            effective = {
                item.task_id: self._effective_priority(item, now)
                for item in self._items.values()
            }
            best_priority = min(effective.values())
            candidates = [
                item for item in self._items.values()
                if effective[item.task_id] is best_priority
            ]
            workspace_heads: dict[str, ScheduledTask] = {}
            for item in candidates:
                current = workspace_heads.get(item.workspace_id)
                if current is None or item.sequence < current.sequence:
                    workspace_heads[item.workspace_id] = item

            workspaces = sorted(workspace_heads)
            last = self._last_workspace_by_priority.get(best_priority)
            next_workspaces = [workspace for workspace in workspaces if last is None or workspace > last]
            selected_workspace = next_workspaces[0] if next_workspaces else workspaces[0]
            selected = workspace_heads[selected_workspace]
            self._last_workspace_by_priority[best_priority] = selected_workspace
            del self._items[selected.task_id]
            return selected

    def cancel(self, task_id: str) -> bool:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be non-empty")
        with self._lock:
            return self._items.pop(task_id, None) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)
