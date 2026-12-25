"""Inference dispatch wrapper that reserves host resources around quota admission."""
from __future__ import annotations

from age_new.inference_dispatch import RateLimitedInferenceDispatcher, RateLimitedInferenceResult
from age_new.model_registry import InferenceRequest
from age_new.resource_governor import ResourceGovernor, ResourceRequest


class ResourceLimitedInferenceDispatcher:
    """Reserves host resources before quota/provider dispatch and always releases them."""

    def __init__(
        self,
        dispatcher: RateLimitedInferenceDispatcher,
        governor: ResourceGovernor,
    ) -> None:
        if not isinstance(dispatcher, RateLimitedInferenceDispatcher):
            raise TypeError("dispatcher must be RateLimitedInferenceDispatcher")
        if not isinstance(governor, ResourceGovernor):
            raise TypeError("governor must be ResourceGovernor")
        self.dispatcher = dispatcher
        self.governor = governor

    def dispatch(
        self,
        request: InferenceRequest,
        quota_reservations,
        resource_request: ResourceRequest,
    ) -> RateLimitedInferenceResult:
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        if not isinstance(resource_request, ResourceRequest):
            raise TypeError("resource_request must be ResourceRequest")
        lease = self.governor.acquire(resource_request)
        try:
            return self.dispatcher.dispatch(request, quota_reservations)
        finally:
            self.governor.release(lease)
