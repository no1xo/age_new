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
    RETRY_SCHEDULED = "retry_scheduled"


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
    quota_dimension: str | None = None
    error_code: str | None = None
    budget_overrun: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TelemetryKind):
            raise TypeError("kind must be TelemetryKind")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        object.__setattr__(self, "observed_at", self.observed_at.astimezone(timezone.utc))
        for name in ("request_ref", "provider_ref", "model_ref", "quota_dimension", "error_code"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} must be non-empty when supplied")
            if name == "error_code" and value is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value):
                raise ValueError("error_code must be a short machine-readable code")
        for name in (
            "duration_ms", "estimated_input_tokens", "reserved_output_tokens",
            "provider_input_tokens", "provider_output_tokens", "context_segment_count",
            "context_source_count", "omitted_segment_count", "retry_attempt", "retry_delay_ms",
        ):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError(f"{name} must be a non-negative integer")
        if self.budget_overrun is not None and not isinstance(self.budget_overrun, bool):
            raise TypeError("budget_overrun must be bool or None")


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
