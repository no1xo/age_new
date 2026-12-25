import unittest
from datetime import datetime, timezone

from age_new.circuit_breaker import CircuitBreakerPolicy, CircuitOpen, ProviderCircuitBreaker
from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse, ModelCapability,
    ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
)
from age_new.provider_errors import ProviderFailure
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class FakeClock:
    def __init__(self):
        self.value = 100.0
    def __call__(self):
        return self.value
    def advance(self, seconds):
        self.value += seconds


class Provider:
    provider_ref = "provider-circuit"
    def __init__(self, response):
        self.response = response
        self.fail = True
        self.calls = 0
    def generate(self, descriptor, request):
        self.calls += 1
        if self.fail:
            raise ProviderFailure("provider down")
        return self.response


class CircuitBreakerDispatchTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        now = datetime(2026, 12, 25, tzinfo=timezone.utc)
        model = ModelDescriptor(
            ModelId("model-circuit"), "provider-circuit", "model-v1", 100, 20,
            "tokenizer-v1", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        context = CompiledContext(
            text="hello",
            included_segment_ids=("runtime",),
            omitted_segment_ids=(),
            included_evidence_ids=(),
            omitted_evidence_ids=(),
            included_source_refs=(),
            omitted_source_refs=(),
            input_tokens=1,
            available_input_tokens=80,
            reserved_output_tokens=10,
            safety_margin_tokens=10,
            tokenizer_id="tokenizer-v1",
            token_count_exact=True,
            complete=True,
            incomplete_reason=None,
        )
        self.request = InferenceRequest("request-circuit", model.model_id, context, 10)
        usage = TokenUsageRecord(
            "provider-circuit", "model-v1", "request-circuit", 1, 1, 2,
            TokenUsageSource.PROVIDER_REPORTED, now,
        )
        response = InferenceResponse(
            "request-circuit", model.model_id, "provider-request", "ok", "stop", usage, now,
        )
        self.provider = Provider(response)
        models, providers = ModelRegistry(), ProviderRegistry()
        models.register(model)
        providers.register(self.provider)
        self.dispatcher = InferenceDispatcher(
            models, providers, clock=lambda: now,
            circuit_breaker=ProviderCircuitBreaker(
                CircuitBreakerPolicy(2, 5), clock=self.clock,
            ),
        )

    def test_open_circuit_fails_before_provider_and_half_open_recovers(self):
        for _ in range(2):
            with self.assertRaises(ProviderFailure):
                self.dispatcher.dispatch(self.request)
        self.assertEqual(self.provider.calls, 2)
        with self.assertRaises(CircuitOpen):
            self.dispatcher.dispatch(self.request)
        self.assertEqual(self.provider.calls, 2)
        self.clock.advance(5)
        self.provider.fail = False
        result = self.dispatcher.dispatch(self.request)
        self.assertEqual(result.output_text, "ok")
        self.assertEqual(self.provider.calls, 3)


if __name__ == "__main__":
    unittest.main()
