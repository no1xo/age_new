"""Process-local provider circuit breaker with a single half-open probe."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import math
import threading
from typing import Callable

from age_new.provider_errors import ProviderFailure


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True, slots=True)
class CircuitBreakerPolicy:
    failure_threshold: int = 5
    reset_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if isinstance(self.failure_threshold, bool) or not isinstance(self.failure_threshold, int) or self.failure_threshold < 1:
            raise ValueError("failure_threshold must be a positive integer")
        if not isinstance(self.reset_timeout_seconds, (int, float)) or isinstance(self.reset_timeout_seconds, bool) or not math.isfinite(self.reset_timeout_seconds) or self.reset_timeout_seconds <= 0:
            raise ValueError("reset_timeout_seconds must be a finite positive number")


@dataclass(frozen=True, slots=True)
class CircuitSnapshot:
    provider_ref: str
    state: CircuitState
    consecutive_failures: int
    retry_after_seconds: float


@dataclass(slots=True)
class _ProviderState:
    state: CircuitState = CircuitState.CLOSED
    failures: int = 0
    opened_at: float | None = None
    probe_in_flight: bool = False


class CircuitOpen(RuntimeError):
    def __init__(self, provider_ref: str, retry_after_seconds: float) -> None:
        super().__init__(f"provider circuit is open: {provider_ref}")
        self.provider_ref = provider_ref
        self.retry_after_seconds = max(0.0, retry_after_seconds)


class ProviderCircuitBreaker:
    """Fails fast after repeated provider failures; one probe tests recovery."""

    def __init__(
        self,
        policy: CircuitBreakerPolicy,
        *,
        clock: Callable[[], float],
        failure_classifier: Callable[[BaseException], bool] | None = None,
    ) -> None:
        if not isinstance(policy, CircuitBreakerPolicy):
            raise TypeError("policy must be CircuitBreakerPolicy")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if failure_classifier is not None and not callable(failure_classifier):
            raise TypeError("failure_classifier must be callable")
        self.policy = policy
        self._clock = clock
        self._failure_classifier = failure_classifier or (lambda error: isinstance(error, ProviderFailure))
        self._lock = threading.RLock()
        self._providers: dict[str, _ProviderState] = {}

    def _provider(self, provider_ref: str) -> _ProviderState:
        if not isinstance(provider_ref, str) or not provider_ref.strip():
            raise ValueError("provider_ref must be non-empty")
        return self._providers.setdefault(provider_ref, _ProviderState())

    def before_call(self, provider_ref: str) -> None:
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("circuit-breaker clock must return a finite monotonic timestamp")
        with self._lock:
            state = self._provider(provider_ref)
            if state.state is CircuitState.CLOSED:
                return
            if state.state is CircuitState.OPEN:
                opened_at = state.opened_at if state.opened_at is not None else now
                remaining = self.policy.reset_timeout_seconds - (now - opened_at)
                if remaining > 0:
                    raise CircuitOpen(provider_ref, remaining)
                state.state = CircuitState.HALF_OPEN
                state.probe_in_flight = False
            if state.probe_in_flight:
                raise CircuitOpen(provider_ref, self.policy.reset_timeout_seconds)
            state.probe_in_flight = True

    def record_success(self, provider_ref: str) -> None:
        with self._lock:
            state = self._provider(provider_ref)
            state.state = CircuitState.CLOSED
            state.failures = 0
            state.opened_at = None
            state.probe_in_flight = False

    def record_failure(self, provider_ref: str, error: BaseException) -> None:
        if not isinstance(error, BaseException):
            raise TypeError("error must be an exception")
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("circuit-breaker clock must return a finite monotonic timestamp")
        classified = bool(self._failure_classifier(error))
        with self._lock:
            state = self._provider(provider_ref)
            if not classified:
                if state.state is CircuitState.HALF_OPEN:
                    state.probe_in_flight = False
                return
            state.failures += 1
            if state.state is CircuitState.HALF_OPEN or state.failures >= self.policy.failure_threshold:
                state.state = CircuitState.OPEN
                state.opened_at = now
                state.probe_in_flight = False

    def snapshot(self, provider_ref: str) -> CircuitSnapshot:
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("circuit-breaker clock must return a finite monotonic timestamp")
        with self._lock:
            state = self._provider(provider_ref)
            retry_after = 0.0
            if state.state is CircuitState.OPEN and state.opened_at is not None:
                retry_after = max(0.0, self.policy.reset_timeout_seconds - (now - state.opened_at))
            return CircuitSnapshot(provider_ref, state.state, state.failures, retry_after)
