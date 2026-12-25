"""Bounded retry coordination for provider-declared safe inference retries."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import random
import re
import time
from typing import Callable

from age_new.cancellation import InferenceCancelled
from age_new.inference_dispatch import (
    RateLimitedInferenceDispatcher, RateLimitedInferenceResult,
)
from age_new.model_registry import InferenceRequest
from age_new.rate_limits import QuotaReservation
from age_new.telemetry import TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry
from age_new.provider_errors import ProviderFailure


class ProviderTransientError(ProviderFailure):
    """Transient provider failure with explicit retry-safety declaration."""

    def __init__(
        self,
        message: str,
        *,
        retry_safe: bool,
        retry_after_seconds: float | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        if not isinstance(retry_safe, bool):
            raise TypeError("retry_safe must be bool")
        if retry_after_seconds is not None and (
            not isinstance(retry_after_seconds, (int, float))
            or isinstance(retry_after_seconds, bool)
            or not math.isfinite(retry_after_seconds)
            or retry_after_seconds < 0
        ):
            raise ValueError("retry_after_seconds must be a finite non-negative number")
        if error_code is not None and (
            not isinstance(error_code, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", error_code)
        ):
            raise ValueError("error_code must be a short machine-readable code")
        self.retry_safe = retry_safe
        self.retry_after_seconds = retry_after_seconds
        self.error_code = error_code


@dataclass(frozen=True, slots=True)
class InferenceRetryPolicy:
    max_attempts: int = 3
    base_delay_seconds: float = 0.25
    max_delay_seconds: float = 8.0
    jitter_fraction: float = 0.2

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or not 1 <= self.max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")
        for name, value in (
            ("base_delay_seconds", self.base_delay_seconds),
            ("max_delay_seconds", self.max_delay_seconds),
            ("jitter_fraction", self.jitter_fraction),
        ):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        if self.base_delay_seconds <= 0 or self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("retry delays must satisfy 0 < base_delay <= max_delay")
        if self.jitter_fraction > 1:
            raise ValueError("jitter_fraction cannot exceed 1")


class InferenceRetryDispatcher:
    """Retries only when the provider explicitly confirms that retry is safe.

    Each attempt passes through quota admission independently. The same request_ref
    is retained across attempts so provider adapters can apply their idempotency
    contract where supported.
    """

    def __init__(
        self,
        dispatcher: RateLimitedInferenceDispatcher,
        policy: InferenceRetryPolicy,
        *,
        sleeper: Callable[[float], None] = time.sleep,
        random_source: Callable[[], float] = random.random,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        telemetry: TelemetrySink | None = None,
    ) -> None:
        if not isinstance(dispatcher, RateLimitedInferenceDispatcher):
            raise TypeError("dispatcher must be RateLimitedInferenceDispatcher")
        if not isinstance(policy, InferenceRetryPolicy):
            raise TypeError("policy must be InferenceRetryPolicy")
        if not callable(sleeper) or not callable(random_source) or not callable(clock):
            raise TypeError("sleeper, random_source, and clock must be callable")
        self.dispatcher = dispatcher
        self.policy = policy
        self.sleeper = sleeper
        self.random_source = random_source
        if telemetry is not None and not callable(getattr(telemetry, "record", None)):
            raise TypeError("telemetry must implement record(event)")
        self.telemetry = telemetry
        self.clock = clock

    def _check_liveness(self, request: InferenceRequest) -> None:
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("retry clock must return a timezone-aware datetime")
        if request.deadline_at is not None and now >= request.deadline_at:
            raise InferenceCancelled("inference deadline has expired")

    def _delay(self, attempt: int, error: ProviderTransientError) -> float:
        exponential = min(
            self.policy.max_delay_seconds,
            self.policy.base_delay_seconds * (2 ** (attempt - 1)),
        )
        sample = self.random_source()
        if not isinstance(sample, (int, float)) or isinstance(sample, bool) or not 0 <= sample <= 1:
            raise ValueError("random_source must return a value between 0 and 1")
        jittered = exponential * (
            1 + self.policy.jitter_fraction * (2 * sample - 1)
        )
        delay = max(0.0, jittered)
        if error.retry_after_seconds is not None:
            if error.retry_after_seconds > self.policy.max_delay_seconds:
                return self.policy.max_delay_seconds + 1
            delay = max(delay, error.retry_after_seconds)
        return min(self.policy.max_delay_seconds, delay)

    def dispatch(
        self,
        request: InferenceRequest,
        reservations: tuple[QuotaReservation, ...],
    ) -> RateLimitedInferenceResult:
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        for attempt in range(1, self.policy.max_attempts + 1):
            self._check_liveness(request)
            try:
                return self.dispatcher.dispatch(request, reservations)
            except ProviderTransientError as error:
                if not error.retry_safe or attempt >= self.policy.max_attempts:
                    raise
                delay = self._delay(attempt, error)
                if delay > self.policy.max_delay_seconds:
                    raise
                if request.deadline_at is not None and self.clock() + __import__("datetime").timedelta(seconds=delay) >= request.deadline_at:
                    raise InferenceCancelled("deadline cannot accommodate the provider retry delay") from error
                self._check_liveness(request)
                descriptor = self.dispatcher.dispatcher.models.get(request.model_id)
                record_telemetry(self.telemetry, TelemetryEvent(
                    kind=TelemetryKind.RETRY_SCHEDULED,
                    observed_at=self.clock(),
                    request_ref=request.request_ref,
                    provider_ref=descriptor.provider_ref,
                    model_ref=descriptor.provider_model_ref,
                    retry_attempt=attempt + 1,
                    retry_delay_ms=int(delay * 1000),
                    error_code=error.error_code or type(error).__name__,
                ))
                self.sleeper(delay)
        raise RuntimeError("unreachable retry state")
