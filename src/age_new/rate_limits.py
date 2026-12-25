"""Thread-safe in-process provider/model quota admission and usage reconciliation."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import threading
from typing import Callable
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class QuotaScope:
    provider_ref: str
    credential_ref: str
    model_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider_ref, str) or not self.provider_ref.strip():
            raise ValueError("provider_ref must be non-empty")
        if not isinstance(self.credential_ref, str) or not self.credential_ref.strip():
            raise ValueError("credential_ref must be a non-secret, non-empty reference")
        if self.model_ref is not None and (
            not isinstance(self.model_ref, str) or not self.model_ref.strip()
        ):
            raise ValueError("model_ref must be non-empty when supplied")


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    max_concurrent: int
    requests_per_minute: int | None = None
    tokens_per_minute: int | None = None
    requests_per_day: int | None = None
    tokens_per_day: int | None = None
    lease_seconds: float = 120.0

    def __post_init__(self) -> None:
        if isinstance(self.max_concurrent, bool) or not isinstance(self.max_concurrent, int) or self.max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        for name in ("requests_per_minute", "tokens_per_minute", "requests_per_day", "tokens_per_day"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise ValueError(f"{name} must be a positive integer when supplied")
        if not isinstance(self.lease_seconds, (int, float)) or isinstance(self.lease_seconds, bool) or not math.isfinite(self.lease_seconds) or self.lease_seconds <= 0:
            raise ValueError("lease_seconds must be a finite positive number")


@dataclass(frozen=True, slots=True)
class QuotaReservation:
    scope: QuotaScope
    policy: RateLimitPolicy

    def __post_init__(self) -> None:
        if not isinstance(self.scope, QuotaScope):
            raise TypeError("scope must be QuotaScope")
        if not isinstance(self.policy, RateLimitPolicy):
            raise TypeError("policy must be RateLimitPolicy")


@dataclass(frozen=True, slots=True)
class QuotaLease:
    lease_id: str
    reservations: tuple[QuotaReservation, ...]
    estimated_tokens: int
    expires_at: float


@dataclass(frozen=True, slots=True)
class QuotaReconciliation:
    estimated_tokens: int
    actual_tokens: int
    token_delta: int
    over_limit_scopes: tuple[QuotaScope, ...]


class QuotaExceeded(RuntimeError):
    def __init__(self, scope: QuotaScope, dimension: str, retry_after_seconds: float) -> None:
        super().__init__(
            f"quota exceeded for {scope.provider_ref}/{scope.credential_ref}: {dimension}"
        )
        self.scope = scope
        self.dimension = dimension
        self.retry_after_seconds = max(0.0, retry_after_seconds)


class QuotaLeaseConflict(RuntimeError):
    """A quota lease was unknown or had already been completed."""


@dataclass(slots=True)
class _UsageEvent:
    timestamp: float
    lease_id: str
    tokens: int


@dataclass(slots=True)
class _ScopeState:
    events: deque[_UsageEvent] = field(default_factory=deque)
    active: dict[str, float] = field(default_factory=dict)


class RateLimitManager:
    """Atomic multi-scope admission with minute/day windows and expiring concurrency leases.

    State is process-local. Multiple workers/processes sharing credentials must use a
    distributed quota-ledger implementation before claiming global quota enforcement.
    """

    MINUTE_SECONDS = 60.0
    DAY_SECONDS = 86_400.0

    def __init__(self, *, clock: Callable[[], float]) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[QuotaScope, _ScopeState] = {}
        self._leases: dict[str, tuple[float, tuple[QuotaReservation, ...]]] = {}
        self._completed: dict[str, float] = {}

    def _prune(self, state: _ScopeState, now: float) -> None:
        cutoff = now - self.DAY_SECONDS
        while state.events and state.events[0].timestamp <= cutoff:
            state.events.popleft()
        for lease_id, expiry in tuple(state.active.items()):
            if expiry <= now:
                state.active.pop(lease_id, None)

    @staticmethod
    def _retry_after(events: list[_UsageEvent], window: float, now: float) -> float:
        if not events:
            return 0.0
        return max(0.0, min(item.timestamp for item in events) + window - now)

    def acquire(
        self,
        reservations: tuple[QuotaReservation, ...],
        *,
        estimated_tokens: int,
    ) -> QuotaLease:
        reservations = tuple(reservations)
        if not reservations or any(not isinstance(item, QuotaReservation) for item in reservations):
            raise ValueError("one or more typed quota reservations are required")
        scopes = [item.scope for item in reservations]
        if len(scopes) != len(set(scopes)):
            raise ValueError("quota reservation scopes must be unique")
        if isinstance(estimated_tokens, bool) or not isinstance(estimated_tokens, int) or estimated_tokens < 0:
            raise ValueError("estimated_tokens must be a non-negative integer")
        now = self._clock()
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("quota clock must return a finite monotonic timestamp")

        with self._lock:
            states = {item.scope: self._states.setdefault(item.scope, _ScopeState()) for item in reservations}
            for state in states.values():
                self._prune(state, now)
            for lease_id, (created_at, _) in tuple(self._leases.items()):
                if created_at <= now - self.DAY_SECONDS:
                    self._leases.pop(lease_id, None)
            for lease_id, expires_at in tuple(self._completed.items()):
                if expires_at <= now:
                    self._completed.pop(lease_id, None)

            # Validate every scope before reserving anything: multi-scope admission is atomic.
            for item in reservations:
                state = states[item.scope]
                policy = item.policy
                if len(state.active) >= policy.max_concurrent:
                    retry = min(state.active.values()) - now if state.active else 0.0
                    raise QuotaExceeded(item.scope, "max_concurrent", retry)

                minute = [event for event in state.events if event.timestamp > now - self.MINUTE_SECONDS]
                day = list(state.events)
                if policy.requests_per_minute is not None and len(minute) + 1 > policy.requests_per_minute:
                    raise QuotaExceeded(item.scope, "requests_per_minute", self._retry_after(minute, self.MINUTE_SECONDS, now))
                if policy.tokens_per_minute is not None and sum(e.tokens for e in minute) + estimated_tokens > policy.tokens_per_minute:
                    raise QuotaExceeded(item.scope, "tokens_per_minute", self._retry_after(minute, self.MINUTE_SECONDS, now))
                if policy.requests_per_day is not None and len(day) + 1 > policy.requests_per_day:
                    raise QuotaExceeded(item.scope, "requests_per_day", self._retry_after(day, self.DAY_SECONDS, now))
                if policy.tokens_per_day is not None and sum(e.tokens for e in day) + estimated_tokens > policy.tokens_per_day:
                    raise QuotaExceeded(item.scope, "tokens_per_day", self._retry_after(day, self.DAY_SECONDS, now))

            lease_id = str(uuid4())
            expiry = now + min(item.policy.lease_seconds for item in reservations)
            for item in reservations:
                state = states[item.scope]
                state.events.append(_UsageEvent(now, lease_id, estimated_tokens))
                state.active[lease_id] = now + item.policy.lease_seconds
            self._leases[lease_id] = (now, reservations)
            return QuotaLease(lease_id, reservations, estimated_tokens, expiry)

    def active_concurrency(self, scope: QuotaScope) -> int:
        """Return live process-local concurrency leases for one quota scope."""
        if not isinstance(scope, QuotaScope):
            raise TypeError("scope must be QuotaScope")
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("quota clock must return a finite monotonic timestamp")
        with self._lock:
            state = self._states.setdefault(scope, _ScopeState())
            self._prune(state, now)
            return len(state.active)

    def release(
        self,
        lease: QuotaLease,
        *,
        actual_tokens: int | None = None,
    ) -> QuotaReconciliation:
        if not isinstance(lease, QuotaLease):
            raise TypeError("lease must be QuotaLease")
        if actual_tokens is None:
            actual_tokens = lease.estimated_tokens
        if isinstance(actual_tokens, bool) or not isinstance(actual_tokens, int) or actual_tokens < 0:
            raise ValueError("actual_tokens must be a non-negative integer")

        with self._lock:
            if lease.lease_id in self._completed:
                raise QuotaLeaseConflict("quota lease has already been released")
            lease_record = self._leases.get(lease.lease_id)
            reservations = lease_record[1] if lease_record is not None else None
            if reservations is None or reservations != lease.reservations:
                raise QuotaLeaseConflict("quota lease is unknown or does not match its reservation")
            now = self._clock()
            over_limit = []
            for item in reservations:
                state = self._states[item.scope]
                state.active.pop(lease.lease_id, None)
                matching = next(
                    (event for event in state.events if event.lease_id == lease.lease_id),
                    None,
                )
                if matching is not None:
                    matching.tokens = actual_tokens
                policy = item.policy
                minute = [event for event in state.events if event.timestamp > now - self.MINUTE_SECONDS]
                day = list(state.events)
                exceeded = (
                    (policy.tokens_per_minute is not None and sum(e.tokens for e in minute) > policy.tokens_per_minute)
                    or (policy.tokens_per_day is not None and sum(e.tokens for e in day) > policy.tokens_per_day)
                )
                if exceeded:
                    over_limit.append(item.scope)
            self._completed[lease.lease_id] = now + self.DAY_SECONDS
            self._leases.pop(lease.lease_id, None)
            return QuotaReconciliation(
                estimated_tokens=lease.estimated_tokens,
                actual_tokens=actual_tokens,
                token_delta=actual_tokens - lease.estimated_tokens,
                over_limit_scopes=tuple(over_limit),
            )
