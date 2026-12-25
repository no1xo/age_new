"""Bounded request-level inference idempotency and duplicate suppression."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import math
import threading
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Callable

from age_new.cancellation import InferenceCancelled
from age_new.circuit_breaker import CircuitOpen
from age_new.model_registry import InferenceRequest
from age_new.rate_limits import QuotaExceeded, QuotaReservation
from age_new.telemetry import (
    TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry, utc_now,
)


class IdempotencyConflict(RuntimeError):
    """A request reference was reused with different semantic input."""


class InferenceRequestInProgress(RuntimeError):
    """An identical request is already being dispatched; no duplicate was started."""


class InferenceOutcomeUnknown(RuntimeError):
    """A prior dispatch may have reached the provider; re-execution is blocked."""


class IdempotencyCapacityExceeded(RuntimeError):
    """The bounded store is full of non-evictable in-flight requests."""


class _EntryState(StrEnum):
    IN_FLIGHT = "in_flight"
    COMPLETED = "completed"
    OUTCOME_UNKNOWN = "outcome_unknown"


@dataclass(slots=True)
class _Entry:
    payload_digest: str
    state: _EntryState
    expires_at: float | None = None
    result: object | None = None


@dataclass(frozen=True, slots=True)
class IdempotentInferenceResult:
    """Dispatch result plus an explicit indication that no provider call was made."""

    dispatch_result: object
    replayed: bool


def _canonical(value):
    if is_dataclass(value):
        return {item.name: _canonical(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("idempotency datetime values must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _canonical(value[key]) for key in sorted(value, key=str)}
    if hasattr(value, "value") and isinstance(value.value, (str, int)):
        return value.value
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("idempotency payload cannot contain non-finite numbers")
        return value
    raise TypeError(f"unsupported idempotency payload value: {type(value).__name__}")


class InferenceIdempotencyStore:
    """Thread-safe process-local store with bounded TTL and no in-flight eviction."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        max_entries: int = 1024,
        clock: Callable[[], float],
    ) -> None:
        if not isinstance(ttl_seconds, (int, float)) or isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a finite positive number")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    def _now(self) -> float:
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("idempotency clock must return a finite monotonic timestamp")
        return float(now)

    def _prune(self, now: float) -> None:
        for request_ref, entry in tuple(self._entries.items()):
            if entry.state is _EntryState.COMPLETED and entry.expires_at is not None and entry.expires_at <= now:
                self._entries.pop(request_ref, None)

    def reserve(self, request_ref: str, payload_digest: str) -> tuple[str, object | None]:
        if not isinstance(request_ref, str) or not request_ref.strip():
            raise ValueError("request_ref must be non-empty")
        if not isinstance(payload_digest, str) or len(payload_digest) != 64:
            raise ValueError("payload_digest must be a SHA-256 hex digest")
        now = self._now()
        with self._lock:
            self._prune(now)
            existing = self._entries.get(request_ref)
            if existing is not None:
                if existing.payload_digest != payload_digest:
                    raise IdempotencyConflict("request_ref was already used with different semantic input")
                self._entries.move_to_end(request_ref)
                if existing.state is _EntryState.IN_FLIGHT:
                    raise InferenceRequestInProgress("an identical request is already in flight")
                if existing.state is _EntryState.OUTCOME_UNKNOWN:
                    raise InferenceOutcomeUnknown("the previous provider outcome is unknown; re-execution is blocked")
                return "replay", existing.result

            while len(self._entries) >= self.max_entries:
                evictable = next(
                    (key for key, item in self._entries.items() if item.state is _EntryState.COMPLETED),
                    None,
                )
                if evictable is None:
                    raise IdempotencyCapacityExceeded("all idempotency entries are in flight")
                self._entries.pop(evictable, None)
            self._entries[request_ref] = _Entry(payload_digest, _EntryState.IN_FLIGHT)
            return "reserved", None

    def complete(self, request_ref: str, result: object) -> None:
        now = self._now()
        with self._lock:
            entry = self._entries.get(request_ref)
            if entry is None or entry.state is not _EntryState.IN_FLIGHT:
                raise RuntimeError("idempotency reservation is no longer active")
            entry.state = _EntryState.COMPLETED
            entry.result = result
            entry.expires_at = now + self.ttl_seconds
            self._entries.move_to_end(request_ref)

    def mark_outcome_unknown(self, request_ref: str) -> None:
        now = self._now()
        with self._lock:
            entry = self._entries.get(request_ref)
            if entry is None or entry.state is not _EntryState.IN_FLIGHT:
                raise RuntimeError("idempotency reservation is no longer active")
            entry.state = _EntryState.OUTCOME_UNKNOWN
            # Unknown provider outcomes require explicit reconciliation; never TTL-evict. 
            entry.expires_at = None
            self._entries.move_to_end(request_ref)

    def release_for_safe_retry(self, request_ref: str) -> bool:
        """Release only when no provider execution occurred or provider declared retry safe."""
        with self._lock:
            entry = self._entries.get(request_ref)
            if entry is None or entry.state is not _EntryState.IN_FLIGHT:
                return False
            self._entries.pop(request_ref, None)
            return True

    def invalidate(self, request_ref: str, *, outcome_reconciled: bool = False) -> bool:
        if not isinstance(outcome_reconciled, bool):
            raise TypeError("outcome_reconciled must be bool")
        if not isinstance(request_ref, str) or not request_ref.strip():
            raise ValueError("request_ref must be non-empty")
        with self._lock:
            entry = self._entries.get(request_ref)
            if entry is None or entry.state is _EntryState.IN_FLIGHT:
                return False
            if entry.state is _EntryState.OUTCOME_UNKNOWN and not outcome_reconciled:
                raise InferenceOutcomeUnknown(
                    "explicit provider-outcome reconciliation is required before invalidation"
                )
            self._entries.pop(request_ref, None)
            return True

    def clear(self) -> None:
        with self._lock:
            if any(
                item.state in {_EntryState.IN_FLIGHT, _EntryState.OUTCOME_UNKNOWN}
                for item in self._entries.values()
            ):
                raise RuntimeError(
                    "cannot clear idempotency store while requests are in flight or outcomes are unknown"
                )
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            self._prune(self._now())
            return len(self._entries)


class InferenceIdempotencyDispatcher:
    """Suppresses duplicate provider work around a rate-limited or retry dispatcher.

    The store is process-local. A completed replay is explicitly marked and does not
    perform a new quota admission or provider call. Unknown outcomes fail closed.
    """

    def __init__(
        self,
        dispatcher,
        store: InferenceIdempotencyStore,
        *,
        clock: Callable[[], datetime] = utc_now,
        telemetry: TelemetrySink | None = None,
    ) -> None:
        if not callable(getattr(dispatcher, "dispatch", None)):
            raise TypeError("dispatcher must implement dispatch(request, reservations)")
        if not isinstance(store, InferenceIdempotencyStore):
            raise TypeError("store must be InferenceIdempotencyStore")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if telemetry is not None and not callable(getattr(telemetry, "record", None)):
            raise TypeError("telemetry must implement record(event)")
        self.dispatcher = dispatcher
        self.store = store
        self.clock = clock
        self.telemetry = telemetry

    def _model_registry(self):
        current = self.dispatcher
        for _ in range(4):
            if hasattr(current, "models"):
                return current.models
            current = getattr(current, "dispatcher", None)
            if current is None:
                break
        raise TypeError("dispatcher chain does not expose a model registry")

    def _record(self, kind: TelemetryKind, request: InferenceRequest, error_code: str | None = None) -> None:
        try:
            descriptor = self._model_registry().get(request.model_id)
            record_telemetry(self.telemetry, TelemetryEvent(
                kind=kind,
                observed_at=self.clock(),
                request_ref=request.request_ref,
                provider_ref=descriptor.provider_ref,
                model_ref=descriptor.provider_model_ref,
                error_code=error_code,
            ))
        except Exception:
            # Idempotency correctness must not depend on diagnostic delivery.
            return

    def _check_liveness(self, request: InferenceRequest) -> None:
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("idempotency clock must return a timezone-aware datetime")
        if request.deadline_at is not None and now.astimezone(timezone.utc) >= request.deadline_at:
            raise InferenceCancelled("inference deadline has expired")

    def _payload_digest(
        self,
        request: InferenceRequest,
        reservations: tuple[QuotaReservation, ...],
        task_scope_ref: str,
    ) -> str:
        descriptor = self._model_registry().get(request.model_id)
        if not isinstance(task_scope_ref, str) or not task_scope_ref.strip():
            raise ValueError("task_scope_ref must be non-empty")
        payload = {
            "request_ref": request.request_ref,
            "task_scope_ref": task_scope_ref,
            "model_descriptor": descriptor,
            "context": request.context,
            "max_output_tokens": request.max_output_tokens,
            "required_capabilities": request.required_capabilities,
            "quota_reservations": tuple(sorted(
                reservations,
                key=lambda item: (
                    item.scope.provider_ref, item.scope.credential_ref, item.scope.model_ref or ""
                ),
            )),
        }
        encoded = json.dumps(_canonical(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _safe_to_release(error: BaseException) -> bool:
        if isinstance(error, (QuotaExceeded, CircuitOpen)):
            return True
        return getattr(error, "retry_safe", None) is True

    def dispatch(
        self,
        request: InferenceRequest,
        reservations: tuple[QuotaReservation, ...],
        *,
        task_scope_ref: str,
    ) -> IdempotentInferenceResult:
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        reservations = tuple(reservations)
        if not reservations or any(not isinstance(item, QuotaReservation) for item in reservations):
            raise ValueError("one or more typed quota reservations are required")
        # A cancelled/expired request must not consume an idempotency slot or replay a result.
        self._check_liveness(request)
        digest = self._payload_digest(request, reservations, task_scope_ref)
        try:
            disposition, prior = self.store.reserve(request.request_ref, digest)
        except IdempotencyConflict:
            self._record(TelemetryKind.IDEMPOTENCY_CONFLICT, request, "semantic_payload_mismatch")
            raise
        except InferenceRequestInProgress:
            self._record(TelemetryKind.IDEMPOTENCY_IN_PROGRESS, request, "duplicate_in_flight")
            raise
        except InferenceOutcomeUnknown:
            self._record(TelemetryKind.IDEMPOTENCY_OUTCOME_UNKNOWN, request, "previous_outcome_unknown")
            raise
        if disposition == "replay":
            self._check_liveness(request)
            self._record(TelemetryKind.IDEMPOTENCY_REPLAY, request)
            return IdempotentInferenceResult(prior, True)
        try:
            result = self.dispatcher.dispatch(request, reservations)
        except BaseException as error:
            if self._safe_to_release(error):
                self.store.release_for_safe_retry(request.request_ref)
                self._record(TelemetryKind.IDEMPOTENCY_SAFE_RETRY, request, type(error).__name__)
            else:
                self.store.mark_outcome_unknown(request.request_ref)
                self._record(TelemetryKind.IDEMPOTENCY_OUTCOME_UNKNOWN, request, type(error).__name__)
            raise
        self.store.complete(request.request_ref, result)
        return IdempotentInferenceResult(result, False)
