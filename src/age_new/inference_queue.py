"""Bounded deterministic inference queue with priority aging and task-scope fairness."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import IntEnum
import math
import threading
from typing import Callable

from age_new.cancellation import InferenceCancelled
from age_new.model_registry import InferenceRequest, ModelRegistry
from age_new.rate_limits import QuotaReservation
from age_new.telemetry import TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry


class InferencePriority(IntEnum):
    LOW = 0
    NORMAL = 1
    HIGH = 2
    CRITICAL = 3


class InferenceQueueFull(RuntimeError):
    """A bounded queue admission limit was reached."""

    def __init__(self, dimension: str, limit: int) -> None:
        super().__init__(f"inference queue is full: {dimension} (limit={limit})")
        self.dimension = dimension
        self.limit = limit


class InferenceQueueConflict(RuntimeError):
    """A request reference is already pending in the queue."""


@dataclass(frozen=True, slots=True)
class QueuedInference:
    request: InferenceRequest
    reservations: tuple[QuotaReservation, ...]
    task_scope_ref: str
    provider_ref: str
    model_ref: str
    priority: InferencePriority
    enqueued_at: float
    sequence: int


@dataclass(frozen=True, slots=True)
class QueueDiscard:
    request_ref: str
    reason: str


class InferenceQueue:
    """Process-local pending queue; it does not own task state or resource leases.

    Priority aging raises a waiting request by one class per aging interval, capped
    at CRITICAL. Equal effective priorities use least-recently-served task-scope
    ordering, then FIFO sequence. Admission is non-blocking and explicitly bounded.
    """

    def __init__(
        self,
        models: ModelRegistry,
        *,
        max_pending: int = 256,
        max_pending_per_provider: int = 64,
        max_pending_per_task_scope: int = 16,
        aging_interval_seconds: float = 30.0,
        clock: Callable[[], float],
        wall_clock: Callable[[], datetime],
        telemetry: TelemetrySink | None = None,
    ) -> None:
        if not isinstance(models, ModelRegistry):
            raise TypeError("models must be ModelRegistry")
        for name, value in (
            ("max_pending", max_pending),
            ("max_pending_per_provider", max_pending_per_provider),
            ("max_pending_per_task_scope", max_pending_per_task_scope),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if max_pending_per_provider > max_pending or max_pending_per_task_scope > max_pending:
            raise ValueError("per-provider and per-task limits cannot exceed max_pending")
        if not isinstance(aging_interval_seconds, (int, float)) or isinstance(aging_interval_seconds, bool) or not math.isfinite(aging_interval_seconds) or aging_interval_seconds <= 0:
            raise ValueError("aging_interval_seconds must be finite and positive")
        if not callable(clock) or not callable(wall_clock):
            raise TypeError("clock and wall_clock must be callable")
        self.models = models
        self.max_pending = max_pending
        self.max_pending_per_provider = max_pending_per_provider
        self.max_pending_per_task_scope = max_pending_per_task_scope
        self.aging_interval_seconds = float(aging_interval_seconds)
        self._clock = clock
        if telemetry is not None and not callable(getattr(telemetry, "record", None)):
            raise TypeError("telemetry must implement record(event)")
        self.telemetry = telemetry
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._pending: OrderedDict[str, QueuedInference] = OrderedDict()
        self._last_served: dict[str, int] = {}
        self._sequence = 0

    def _now(self) -> float:
        value = self._clock()
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("queue clock must return a finite monotonic timestamp")
        return float(value)

    def _wall_now(self) -> datetime:
        value = self._wall_clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("queue wall_clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _record(
        self,
        kind: TelemetryKind,
        request_ref: str,
        *,
        provider_ref: str | None = None,
        model_ref: str | None = None,
        queue_depth: int | None = None,
        queue_wait_ms: int | None = None,
        error_code: str | None = None,
    ) -> None:
        try:
            record_telemetry(self.telemetry, TelemetryEvent(
                kind=kind,
                observed_at=self._wall_now(),
                request_ref=request_ref,
                provider_ref=provider_ref,
                model_ref=model_ref,
                queue_depth=queue_depth,
                queue_wait_ms=queue_wait_ms,
                error_code=error_code,
            ))
        except Exception:
            # Queue decisions must not depend on diagnostics or wall-clock telemetry.
            return

    def enqueue(
        self,
        request: InferenceRequest,
        reservations: tuple[QuotaReservation, ...],
        *,
        task_scope_ref: str,
        priority: InferencePriority = InferencePriority.NORMAL,
    ) -> QueuedInference:
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        reservations = tuple(reservations)
        if not reservations or any(not isinstance(item, QuotaReservation) for item in reservations):
            raise ValueError("one or more typed quota reservations are required")
        if not isinstance(task_scope_ref, str) or not task_scope_ref.strip():
            raise ValueError("task_scope_ref must be non-empty")
        if not isinstance(priority, InferencePriority):
            raise TypeError("priority must be InferencePriority")
        if request.cancellation_token is not None and request.cancellation_token.is_cancelled:
            self._record(TelemetryKind.QUEUE_REJECTED, request.request_ref, error_code="cancelled_before_enqueue")
            request.cancellation_token.raise_if_cancelled()
        wall_now = self._wall_now()
        if request.deadline_at is not None and wall_now >= request.deadline_at:
            self._record(TelemetryKind.QUEUE_REJECTED, request.request_ref, error_code="deadline_expired_before_enqueue")
            raise InferenceCancelled("inference deadline has expired")
        descriptor = self.models.get(request.model_id)
        if any(item.scope.provider_ref != descriptor.provider_ref for item in reservations):
            raise ValueError("quota reservation provider does not match selected model")
        if any(
            item.scope.model_ref is not None
            and item.scope.model_ref != descriptor.provider_model_ref
            for item in reservations
        ):
            raise ValueError("model-specific quota reservation does not match selected provider model")
        now = self._now()
        with self._lock:
            if request.request_ref in self._pending:
                self._record(TelemetryKind.QUEUE_REJECTED, request.request_ref, provider_ref=descriptor.provider_ref, model_ref=descriptor.provider_model_ref, queue_depth=len(self._pending), error_code="duplicate_request")
                raise InferenceQueueConflict("request_ref is already pending")
            if len(self._pending) >= self.max_pending:
                self._record(TelemetryKind.QUEUE_REJECTED, request.request_ref, provider_ref=descriptor.provider_ref, model_ref=descriptor.provider_model_ref, queue_depth=len(self._pending), error_code="global_pending")
                raise InferenceQueueFull("global_pending", self.max_pending)
            provider_count = sum(item.provider_ref == descriptor.provider_ref for item in self._pending.values())
            if provider_count >= self.max_pending_per_provider:
                self._record(TelemetryKind.QUEUE_REJECTED, request.request_ref, provider_ref=descriptor.provider_ref, model_ref=descriptor.provider_model_ref, queue_depth=len(self._pending), error_code="provider_pending")
                raise InferenceQueueFull("provider_pending", self.max_pending_per_provider)
            scope_count = sum(item.task_scope_ref == task_scope_ref for item in self._pending.values())
            if scope_count >= self.max_pending_per_task_scope:
                self._record(TelemetryKind.QUEUE_REJECTED, request.request_ref, provider_ref=descriptor.provider_ref, model_ref=descriptor.provider_model_ref, queue_depth=len(self._pending), error_code="task_scope_pending")
                raise InferenceQueueFull("task_scope_pending", self.max_pending_per_task_scope)
            self._sequence += 1
            item = QueuedInference(
                request=request,
                reservations=reservations,
                task_scope_ref=task_scope_ref,
                provider_ref=descriptor.provider_ref,
                model_ref=descriptor.provider_model_ref,
                priority=priority,
                enqueued_at=now,
                sequence=self._sequence,
            )
            self._pending[request.request_ref] = item
            self._record(TelemetryKind.QUEUE_ENQUEUED, request.request_ref, provider_ref=item.provider_ref, model_ref=item.model_ref, queue_depth=len(self._pending))
            return item

    def _discard_invalid(self, now: datetime) -> tuple[QueueDiscard, ...]:
        discarded = []
        for request_ref, item in tuple(self._pending.items()):
            if item.request.cancellation_token is not None and item.request.cancellation_token.is_cancelled:
                self._pending.pop(request_ref, None)
                discarded.append(QueueDiscard(request_ref, "cancelled"))
                self._record(TelemetryKind.QUEUE_CANCELLED, request_ref, provider_ref=item.provider_ref, model_ref=item.model_ref, queue_depth=len(self._pending), error_code="cancelled_while_queued")
            elif item.request.deadline_at is not None and now >= item.request.deadline_at:
                self._pending.pop(request_ref, None)
                discarded.append(QueueDiscard(request_ref, "deadline_expired"))
                self._record(TelemetryKind.QUEUE_EXPIRED, request_ref, provider_ref=item.provider_ref, model_ref=item.model_ref, queue_depth=len(self._pending), error_code="deadline_expired")
        self._prune_fairness()
        return tuple(discarded)

    def _prune_fairness(self) -> None:
        active_scopes = {item.task_scope_ref for item in self._pending.values()}
        for scope in tuple(self._last_served):
            if scope not in active_scopes:
                self._last_served.pop(scope, None)

    def prune(self) -> tuple[QueueDiscard, ...]:
        """Remove cancelled/expired pending requests and report each discard."""
        with self._lock:
            return self._discard_invalid(self._wall_now())

    def _effective_priority(self, item: QueuedInference, now: float) -> int:
        age = max(0.0, now - item.enqueued_at)
        promotions = int(age // self.aging_interval_seconds)
        return min(int(InferencePriority.CRITICAL), int(item.priority) + promotions)

    def claim_next(self) -> QueuedInference | None:
        """Remove and return the next eligible request; return None when empty."""
        now = self._now()
        wall_now = self._wall_now()
        with self._lock:
            self._discard_invalid(wall_now)
            if not self._pending:
                return None
            selected = min(
                self._pending.values(),
                key=lambda item: (
                    -self._effective_priority(item, now),
                    self._last_served.get(item.task_scope_ref, 0),
                    item.sequence,
                ),
            )
            self._pending.pop(selected.request.request_ref)
            self._last_served[selected.task_scope_ref] = selected.sequence
            self._prune_fairness()
            self._record(
                TelemetryKind.QUEUE_CLAIMED,
                selected.request.request_ref,
                provider_ref=selected.provider_ref,
                model_ref=selected.model_ref,
                queue_depth=len(self._pending),
                queue_wait_ms=max(0, int((now - selected.enqueued_at) * 1000)),
            )
            return selected

    def cancel(self, request_ref: str) -> bool:
        if not isinstance(request_ref, str) or not request_ref.strip():
            raise ValueError("request_ref must be non-empty")
        with self._lock:
            item = self._pending.pop(request_ref, None)
            removed = item is not None
            self._prune_fairness()
            if item is not None:
                self._record(TelemetryKind.QUEUE_CANCELLED, request_ref, provider_ref=item.provider_ref, model_ref=item.model_ref, queue_depth=len(self._pending), error_code="cancelled_by_caller")
            return removed

    def snapshot(self) -> tuple[QueuedInference, ...]:
        with self._lock:
            return tuple(sorted(self._pending.values(), key=lambda item: item.sequence))

    def __len__(self) -> int:
        with self._lock:
            return len(self._pending)
