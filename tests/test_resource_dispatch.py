import unittest
from datetime import datetime, timezone

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.inference_dispatch import RateLimitedInferenceDispatcher
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse,
    ModelCapability, ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
)
from age_new.rate_limits import QuotaReservation, QuotaScope, RateLimitManager, RateLimitPolicy
from age_new.resource_dispatch import ResourceLimitedInferenceDispatcher
from age_new.resource_governor import (
    ResourceCapacity, ResourceGovernor, ResourceLimitExceeded, ResourceRequest, ResourceVector,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class FakeProvider:
    provider_ref = "provider-a"
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, 0
    def generate(self, descriptor, request):
        self.calls += 1
        if self.error:
            raise self.error
        return self.response


class ResourceDispatchTests(unittest.TestCase):
    def setUp(self):
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        model = ModelDescriptor(
            ModelId("model-a"), "provider-a", "provider-model-a", 100, 30,
            "test-tokenizer-v1", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        context = CompiledContext(
            text="context", included_segment_ids=("runtime",), omitted_segment_ids=(),
            included_evidence_ids=(), omitted_evidence_ids=(),
            included_source_refs=(), omitted_source_refs=(),
            input_tokens=10, available_input_tokens=70, reserved_output_tokens=20,
            safety_margin_tokens=10, tokenizer_id="test-tokenizer-v1",
            token_count_exact=True, complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest("request-resource", model.model_id, context, 20)
        usage = TokenUsageRecord(
            "provider-a", "provider-model-a", "request-resource", 10, 5, 15,
            TokenUsageSource.PROVIDER_REPORTED, now,
        )
        response = InferenceResponse(
            "request-resource", model.model_id, "provider-request", "answer", "stop", usage, now,
        )
        self.provider = FakeProvider(response)
        models, providers = ModelRegistry(), ProviderRegistry()
        models.register(model)
        providers.register(self.provider)
        base = InferenceDispatcher(models, providers)
        self.quota_manager = RateLimitManager(clock=lambda: 100.0)
        self.rate_limited = RateLimitedInferenceDispatcher(base, self.quota_manager)
        self.reservations = (QuotaReservation(
            QuotaScope("provider-a", "credential-ref"),
            RateLimitPolicy(max_concurrent=1),
        ),)
        self.governor = ResourceGovernor(
            ResourceCapacity(4000, 8000, 0, 1), clock=lambda: 100.0,
        )
        self.wrapper = ResourceLimitedInferenceDispatcher(self.rate_limited, self.governor)
        self.resource_request = ResourceRequest(ResourceVector(1000, 1000, 0, 1))

    def test_resource_admission_wraps_quota_and_provider_dispatch(self):
        result = self.wrapper.dispatch(self.request, self.reservations, self.resource_request)
        self.assertEqual(result.response.output_text, "answer")
        # The single inference slot is released after dispatch.
        next_lease = self.governor.acquire(self.resource_request)
        self.governor.release(next_lease)

    def test_resource_rejection_happens_before_provider_invocation(self):
        occupied = self.governor.acquire(self.resource_request)
        with self.assertRaises(ResourceLimitExceeded):
            self.wrapper.dispatch(self.request, self.reservations, self.resource_request)
        self.assertEqual(self.provider.calls, 0)
        self.governor.release(occupied)

    def test_quota_rejection_releases_resource_reservation(self):
        quota_lease = self.quota_manager.acquire(self.reservations, estimated_tokens=0)
        with self.assertRaises(Exception):
            self.wrapper.dispatch(self.request, self.reservations, self.resource_request)
        self.assertEqual(self.provider.calls, 0)
        # Quota admission failed after resource admission; the resource lease is still released.
        resource_lease = self.governor.acquire(self.resource_request)
        self.governor.release(resource_lease)
        self.quota_manager.release(quota_lease)

    def test_provider_exception_releases_resource_reservation(self):
        self.provider.error = RuntimeError("provider failed")
        with self.assertRaisesRegex(RuntimeError, "provider failed"):
            self.wrapper.dispatch(self.request, self.reservations, self.resource_request)
        resource_lease = self.governor.acquire(self.resource_request)
        self.governor.release(resource_lease)


if __name__ == "__main__":
    unittest.main()
