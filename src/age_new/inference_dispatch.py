"""Inference dispatch wrapper that performs quota admission and usage reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Callable

from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse,
)
from age_new.rate_limits import (
    QuotaExceeded, QuotaReconciliation, QuotaReservation, RateLimitManager,
)
from age_new.cancellation import InferenceCancelled
from age_new.circuit_breaker import CircuitOpen
from age_new.telemetry import (
    TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry, utc_now,
)


@dataclass(frozen=True, slots=True)
class RateLimitedInferenceResult:
    response: InferenceResponse
    quota_reconciliation: QuotaReconciliation


class RateLimitedInferenceDispatcher:
    """Enforces caller-supplied provider/credential/model quota scopes before dispatch."""

    def __init__(
        self,
        dispatcher: InferenceDispatcher,
        quota_manager: RateLimitManager,
        *,
        telemetry: TelemetrySink | None = None,
        clock: Callable[[], datetime] = utc_now,
        duration_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(dispatcher, InferenceDispatcher):
            raise TypeError("dispatcher must be InferenceDispatcher")
        if not isinstance(quota_manager, RateLimitManager):
            raise TypeError("quota_manager must be RateLimitManager")
        self.dispatcher = dispatcher
        if telemetry is not None and not callable(getattr(telemetry, "record", None)):
            raise TypeError("telemetry must implement record(event)")
        if not callable(clock) or not callable(duration_clock):
            raise TypeError("clock and duration_clock must be callable")
        self.telemetry = telemetry
        self.clock = clock
        self.duration_clock = duration_clock
        self.quota_manager = quota_manager

    def dispatch(
        self,
        request: InferenceRequest,
        reservations: tuple[QuotaReservation, ...],
    ) -> RateLimitedInferenceResult:
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        reservations = tuple(reservations)
        if not reservations or any(not isinstance(item, QuotaReservation) for item in reservations):
            raise ValueError("one or more typed quota reservations are required")
        descriptor = self.dispatcher.models.get(request.model_id)
        for item in reservations:
            if item.scope.provider_ref != descriptor.provider_ref:
                raise ValueError("quota reservation provider does not match selected model")
            if item.scope.model_ref is not None and item.scope.model_ref != descriptor.provider_model_ref:
                raise ValueError("model-specific quota reservation does not match selected provider model")

        estimated_tokens = request.context.input_tokens + request.max_output_tokens
        try:
            lease = self.quota_manager.acquire(
                reservations,
                estimated_tokens=estimated_tokens,
            )
        except QuotaExceeded as error:
            record_telemetry(self.telemetry, TelemetryEvent(
                kind=TelemetryKind.QUOTA_REJECTED,
                observed_at=self.clock(),
                request_ref=request.request_ref,
                provider_ref=descriptor.provider_ref,
                model_ref=descriptor.provider_model_ref,
                estimated_input_tokens=request.context.input_tokens,
                reserved_output_tokens=request.max_output_tokens,
                quota_dimension=error.dimension,
            ))
            raise

        try:
            active_concurrency = self.quota_manager.active_concurrency(reservations[0].scope)
        except Exception:
            active_concurrency = None
        record_telemetry(self.telemetry, TelemetryEvent(
            kind=TelemetryKind.INFERENCE_ADMITTED,
            observed_at=self.clock(),
            request_ref=request.request_ref,
            provider_ref=descriptor.provider_ref,
            model_ref=descriptor.provider_model_ref,
            estimated_input_tokens=request.context.input_tokens,
            reserved_output_tokens=request.max_output_tokens,
            active_concurrency=active_concurrency,
        ))
        started = self.duration_clock()
        try:
            response = self.dispatcher.dispatch(request)
        except BaseException as error:
            # Unknown provider outcome retains the conservative reservation estimate.
            self.quota_manager.release(lease)
            kind = (
                TelemetryKind.INFERENCE_CANCELLED if isinstance(error, InferenceCancelled)
                else TelemetryKind.CIRCUIT_OPEN if isinstance(error, CircuitOpen)
                else TelemetryKind.INFERENCE_FAILED
            )
            record_telemetry(self.telemetry, TelemetryEvent(
                kind=kind,
                observed_at=self.clock(),
                request_ref=request.request_ref,
                provider_ref=descriptor.provider_ref,
                model_ref=descriptor.provider_model_ref,
                duration_ms=max(0, int((self.duration_clock() - started) * 1000)),
                estimated_input_tokens=request.context.input_tokens,
                reserved_output_tokens=request.max_output_tokens,
                context_segment_count=len(request.context.included_segment_ids),
                context_source_count=len(request.context.included_source_refs),
                omitted_segment_count=len(request.context.omitted_segment_ids),
                error_code=type(error).__name__,
            ))
            raise

        reconciliation = self.quota_manager.release(
            lease,
            actual_tokens=response.usage.total_tokens,
        )
        record_telemetry(self.telemetry, TelemetryEvent(
            kind=TelemetryKind.INFERENCE_SUCCEEDED,
            observed_at=self.clock(),
            request_ref=request.request_ref,
            provider_ref=descriptor.provider_ref,
            model_ref=descriptor.provider_model_ref,
            duration_ms=max(0, int((self.duration_clock() - started) * 1000)),
            estimated_input_tokens=request.context.input_tokens,
            reserved_output_tokens=request.max_output_tokens,
            provider_input_tokens=response.usage.input_tokens,
            provider_output_tokens=response.usage.output_tokens,
            context_segment_count=len(request.context.included_segment_ids),
            context_source_count=len(request.context.included_source_refs),
            omitted_segment_count=len(request.context.omitted_segment_ids),
            budget_overrun=reconciliation.token_delta > 0,
        ))
        return RateLimitedInferenceResult(
            response=response,
            quota_reconciliation=reconciliation,
        )
