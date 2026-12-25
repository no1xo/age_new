import unittest
from datetime import datetime, timezone

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse,
    ModelCapability, ModelDescriptor, ModelModality, ModelRegistry,
    ProviderRegistry,
)
from age_new.rate_limits import (
    QuotaExceeded, QuotaReservation, QuotaScope, RateLimitManager, RateLimitPolicy,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
from age_new.inference_dispatch import RateLimitedInferenceDispatcher
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind


class FakeClock:
    def __init__(self):
        self.now = 100.0
    def __call__(self):
        return self.now


class FakeProvider:
    provider_ref = "provider-a"
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = 0
    def generate(self, descriptor, request):
        self.calls += 1
        if self.error:
            raise self.error
        return self.response


class RateLimitedDispatchTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.model = ModelDescriptor(
            ModelId("model-a"), "provider-a", "provider-model-a", 100, 30,
            "test-tokenizer-v1", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="context", included_segment_ids=("runtime",), omitted_segment_ids=(),
            included_evidence_ids=(), omitted_evidence_ids=(),
            included_source_refs=(), omitted_source_refs=(),
            input_tokens=10, available_input_tokens=70, reserved_output_tokens=20,
            safety_margin_tokens=10, tokenizer_id="test-tokenizer-v1",
            token_count_exact=True, complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest("request-1", self.model.model_id, self.context, 20)
        self.usage = TokenUsageRecord(
            provider_ref="provider-a", model_ref="provider-model-a",
            request_ref="request-1", input_tokens=11, output_tokens=5,
            total_tokens=16, source=TokenUsageSource.PROVIDER_REPORTED,
            observed_at=self.now,
        )
        self.response = InferenceResponse(
            request_ref="request-1", model_id=self.model.model_id,
            provider_request_ref="provider-request-1", output_text="answer",
            finish_reason="stop", usage=self.usage, received_at=self.now,
        )
        models = ModelRegistry()
        models.register(self.model)
        self.provider = FakeProvider(self.response)
        providers = ProviderRegistry()
        providers.register(self.provider)
        self.dispatcher = InferenceDispatcher(models, providers)
        self.clock = FakeClock()
        self.manager = RateLimitManager(clock=self.clock)
        self.telemetry = InMemoryTelemetrySink()
        self.wrapper = RateLimitedInferenceDispatcher(
            self.dispatcher, self.manager, telemetry=self.telemetry,
            clock=lambda: self.now, duration_clock=lambda: self.clock.now,
        )
        self.scope = QuotaScope("provider-a", "credential-ref-a", "provider-model-a")
        self.policy = RateLimitPolicy(max_concurrent=1, requests_per_minute=5, tokens_per_minute=100)

    def reservation(self, scope=None, policy=None):
        return QuotaReservation(scope or self.scope, policy or self.policy)

    def test_dispatch_reserves_estimate_and_reconciles_provider_usage(self):
        result = self.wrapper.dispatch(self.request, (self.reservation(),))
        self.assertEqual(result.response.output_text, "answer")
        self.assertEqual(result.quota_reconciliation.estimated_tokens, 30)
        self.assertEqual(result.quota_reconciliation.actual_tokens, 16)
        self.assertEqual(result.quota_reconciliation.token_delta, -14)
        event = self.telemetry.snapshot()[-1]
        self.assertEqual(event.kind, TelemetryKind.INFERENCE_SUCCEEDED)
        admitted = self.telemetry.snapshot()[0]
        self.assertEqual(admitted.kind, TelemetryKind.INFERENCE_ADMITTED)
        self.assertEqual(admitted.active_concurrency, 1)
        self.assertEqual(event.provider_input_tokens, 11)
        self.assertEqual(event.provider_output_tokens, 5)
        self.assertEqual(event.context_segment_count, 1)
        self.assertFalse(event.budget_overrun)

    def test_quota_rejection_happens_before_provider_invocation(self):
        restrictive = RateLimitPolicy(max_concurrent=1, requests_per_minute=1, tokens_per_minute=20)
        with self.assertRaises(QuotaExceeded):
            self.wrapper.dispatch(self.request, (self.reservation(policy=restrictive),))
        self.assertEqual(self.provider.calls, 0)
        event = self.telemetry.snapshot()[-1]
        self.assertEqual(event.kind, TelemetryKind.QUOTA_REJECTED)
        self.assertEqual(event.quota_dimension, "tokens_per_minute")

    def test_provider_exception_releases_concurrency_and_keeps_estimate(self):
        self.provider.error = RuntimeError("provider unavailable")
        with self.assertRaisesRegex(RuntimeError, "provider unavailable"):
            self.wrapper.dispatch(self.request, (self.reservation(),))
        self.provider.error = None
        self.provider.response = self.response
        # The first unknown outcome consumed one request and its estimated tokens,
        # but the concurrency lease is released so a later request can be admitted.
        result = self.wrapper.dispatch(self.request, (self.reservation(),))
        self.assertEqual(result.response.output_text, "answer")
        failed = next(
            event for event in self.telemetry.snapshot()
            if event.kind is TelemetryKind.INFERENCE_FAILED
        )
        self.assertEqual(failed.kind, TelemetryKind.INFERENCE_FAILED)
        self.assertEqual(failed.error_code, "RuntimeError")

    def test_quota_scope_must_match_selected_provider_and_model(self):
        wrong_provider = QuotaScope("provider-b", "credential-ref-a", "provider-model-a")
        with self.assertRaises(ValueError):
            self.wrapper.dispatch(self.request, (self.reservation(wrong_provider),))
        wrong_model = QuotaScope("provider-a", "credential-ref-a", "different-model")
        with self.assertRaises(ValueError):
            self.wrapper.dispatch(self.request, (self.reservation(wrong_model),))
        self.assertEqual(self.provider.calls, 0)


if __name__ == "__main__":
    unittest.main()
