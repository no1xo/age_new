"""Inference dispatch wrapper that performs quota admission and usage reconciliation."""
from __future__ import annotations

from dataclasses import dataclass

from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse,
)
from age_new.rate_limits import (
    QuotaReconciliation, QuotaReservation, RateLimitManager,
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
    ) -> None:
        if not isinstance(dispatcher, InferenceDispatcher):
            raise TypeError("dispatcher must be InferenceDispatcher")
        if not isinstance(quota_manager, RateLimitManager):
            raise TypeError("quota_manager must be RateLimitManager")
        self.dispatcher = dispatcher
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
        lease = self.quota_manager.acquire(
            reservations,
            estimated_tokens=estimated_tokens,
        )
        try:
            response = self.dispatcher.dispatch(request)
        except BaseException:
            # Unknown provider outcome retains the conservative reservation estimate.
            self.quota_manager.release(lease)
            raise

        reconciliation = self.quota_manager.release(
            lease,
            actual_tokens=response.usage.total_tokens,
        )
        return RateLimitedInferenceResult(
            response=response,
            quota_reconciliation=reconciliation,
        )
