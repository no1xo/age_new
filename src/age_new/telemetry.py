"""Structured, bounded, in-memory inference telemetry without prompt or secret capture."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import re
import threading
from typing import Protocol


class TelemetryKind(StrEnum):
    INFERENCE_SUCCEEDED = "inference_succeeded"
    INFERENCE_FAILED = "inference_failed"
    INFERENCE_CANCELLED = "inference_cancelled"
    QUOTA_REJECTED = "quota_rejected"
    CIRCUIT_OPEN = "circuit_open"
    RETRY_SCHEDULED = "retry_scheduled"
    CONTEXT_COMPILED = "context_compiled"
    CONTEXT_COMPILATION_FAILED = "context_compilation_failed"
    CACHE_HIT = "cache_hit"
    CACHE_MISS = "cache_miss"
    INFERENCE_ADMITTED = "inference_admitted"
    QUEUE_ENQUEUED = "queue_enqueued"
    QUEUE_CLAIMED = "queue_claimed"
    QUEUE_CANCELLED = "queue_cancelled"
    QUEUE_EXPIRED = "queue_expired"
    QUEUE_REJECTED = "queue_rejected"
    IDEMPOTENCY_REPLAY = "idempotency_replay"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    IDEMPOTENCY_IN_PROGRESS = "idempotency_in_progress"
    IDEMPOTENCY_OUTCOME_UNKNOWN = "idempotency_outcome_unknown"
    IDEMPOTENCY_SAFE_RETRY = "idempotency_safe_retry"
    GRAPH_REBUILD_SUCCEEDED = "graph_rebuild_succeeded"
    GRAPH_REBUILD_FAILED = "graph_rebuild_failed"


@dataclass(frozen=True, slots=True)
class TelemetryEvent:
    kind: TelemetryKind
    observed_at: datetime
    request_ref: str | None = None
    provider_ref: str | None = None
    model_ref: str | None = None
    duration_ms: int | None = None
    estimated_input_tokens: int | None = None
    reserved_output_tokens: int | None = None
    provider_input_tokens: int | None = None
    provider_output_tokens: int | None = None
    context_segment_count: int | None = None
    context_source_count: int | None = None
    omitted_segment_count: int | None = None
    retry_attempt: int | None = None
    retry_delay_ms: int | None = None
    queue_wait_ms: int | None = None
    queue_depth: int | None = None
    active_concurrency: int | None = None
    quota_dimension: str | None = None
    error_code: str | None = None
    budget_overrun: bool | None = None
    context_token_count: int | None = None
    tokenizer_id: str | None = None
    token_count_exact: bool | None = None
    context_complete: bool | None = None
    context_layer_segment_counts: tuple[tuple[str, int], ...] = ()
    projection_name: str | None = None
    projection_event_count: int | None = None
    projection_high_watermark: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TelemetryKind):
            raise TypeError("kind must be TelemetryKind")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        object.__setattr__(self, "observed_at", self.observed_at.astimezone(timezone.utc))
        for name in ("request_ref", "provider_ref", "model_ref", "quota_dimension", "error_code", "projection_name"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} must be non-empty when supplied")
            if name == "error_code" and value is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value):
                raise ValueError("error_code must be a short machine-readable code")
            if name == "projection_name" and value is not None and value != "context-graph":
                raise ValueError("projection_name must be a registered low-cardinality value")
        for name in (
            "duration_ms", "estimated_input_tokens", "reserved_output_tokens",
            "provider_input_tokens", "provider_output_tokens", "context_segment_count",
            "context_source_count", "omitted_segment_count", "retry_attempt", "retry_delay_ms",
            "queue_wait_ms", "queue_depth", "active_concurrency",
            "projection_event_count", "projection_high_watermark",
        ):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError(f"{name} must be a non-negative integer")
        if self.budget_overrun is not None and not isinstance(self.budget_overrun, bool):
            raise TypeError("budget_overrun must be bool or None")
        if self.token_count_exact is not None and not isinstance(self.token_count_exact, bool):
            raise TypeError("token_count_exact must be bool or None")
        if self.context_complete is not None and not isinstance(self.context_complete, bool):
            raise TypeError("context_complete must be bool or None")
        if self.tokenizer_id is not None and (not isinstance(self.tokenizer_id, str) or not self.tokenizer_id.strip()):
            raise ValueError("tokenizer_id must be non-empty when supplied")
        if self.context_token_count is not None and (
            isinstance(self.context_token_count, bool) or not isinstance(self.context_token_count, int) or self.context_token_count < 0
        ):
            raise ValueError("context_token_count must be a non-negative integer")
        layer_counts = tuple(self.context_layer_segment_counts)
        for item in layer_counts:
            if (not isinstance(item, tuple) or len(item) != 2 or not isinstance(item[0], str) or not item[0].strip() or isinstance(item[1], bool) or not isinstance(item[1], int) or item[1] < 0):
                raise ValueError("context_layer_segment_counts must contain (layer, non-negative count) pairs")
        object.__setattr__(self, "context_layer_segment_counts", layer_counts)


class TelemetrySink(Protocol):
    def record(self, event: TelemetryEvent) -> None:
        """Accept one immutable, content-free telemetry event."""


class InMemoryTelemetrySink:
    """Bounded session-scoped telemetry; events are never persisted by this sink."""

    def __init__(self, *, max_events: int = 1000) -> None:
        if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 1:
            raise ValueError("max_events must be a positive integer")
        self._events: deque[TelemetryEvent] = deque(maxlen=max_events)
        self._lock = threading.Lock()

    def record(self, event: TelemetryEvent) -> None:
        if not isinstance(event, TelemetryEvent):
            raise TypeError("event must be TelemetryEvent")
        with self._lock:
            self._events.append(event)

    def snapshot(self) -> tuple[TelemetryEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


def record_telemetry(sink: TelemetrySink | None, event: TelemetryEvent) -> None:
    """Telemetry failure must never change inference or resource-control outcomes."""
    if sink is None:
        return
    try:
        sink.record(event)
    except Exception:
        # Diagnostics are deliberately best-effort and must not mask the primary result.
        return


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
