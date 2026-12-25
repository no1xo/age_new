import unittest
from datetime import datetime, timedelta, timezone

from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.inference_dispatch import RateLimitedInferenceDispatcher
from age_new.inference_retry import (
    InferenceRetryDispatcher, InferenceRetryPolicy, ProviderTransientError,
)
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse,
    ModelCapability, ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
)
from age_new.rate_limits import (
    QuotaExceeded, QuotaReservation, QuotaScope, RateLimitManager, RateLimitPolicy,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    def __call__(self):
        return self.now
    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class FlakyProvider:
    provider_ref = "provider-a"
    def __init__(self, response, failures):
        self.response = response
        self.failures = list(failures)
        self.calls = 0
        self.request_refs = []
    def generate(self, descriptor, request):
        self.calls += 1
        self.request_refs.append(request.request_ref)
        if self.failures:
            raise self.failures.pop(0)
        return self.response


class InferenceRetryTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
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
        self.request = InferenceRequest("stable-request-1", self.model.model_id, self.context, 20)
        usage = TokenUsageRecord(
            "provider-a", "provider-model-a", "stable-request-1", 10, 5, 15,
            TokenUsageSource.PROVIDER_REPORTED, self.clock(),
        )
        response = InferenceResponse(
            "stable-request-1", self.model.model_id, "provider-request-1",
            "answer", "stop", usage, self.clock(),
        )
        self.provider = FlakyProvider(response, ())
        models = ModelRegistry()
        models.register(self.model)
        providers = ProviderRegistry()
        providers.register(self.provider)
        base = InferenceDispatcher(models, providers, clock=self.clock)
        manager = RateLimitManager(clock=lambda: 1000.0)
        self.rate_limited = RateLimitedInferenceDispatcher(base, manager)
        self.scope = QuotaScope("provider-a", "credential-ref-a", "provider-model-a")
        self.policy = RateLimitPolicy(max_concurrent=1, requests_per_minute=5, tokens_per_minute=500)
        self.reservations = (QuotaReservation(self.scope, self.policy),)
        self.sleeps = []
        self.retry_policy = InferenceRetryPolicy(3, 0.5, 4.0, 0.0)
        self.retry_telemetry = InMemoryTelemetrySink()
        self.retry = InferenceRetryDispatcher(
            self.rate_limited, self.retry_policy,
            sleeper=self.sleeps.append, random_source=lambda: 0.5, clock=self.clock,
            telemetry=self.retry_telemetry,
        )

    def test_safe_transient_failures_retry_with_bounded_exponential_backoff(self):
        self.provider.failures = [
            ProviderTransientError("temporary", retry_safe=True),
            ProviderTransientError("temporary again", retry_safe=True),
        ]
        result = self.retry.dispatch(self.request, self.reservations)
        self.assertEqual(result.response.output_text, "answer")
        self.assertEqual(self.provider.calls, 3)
        self.assertEqual(self.provider.request_refs, ["stable-request-1"] * 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        events = self.retry_telemetry.snapshot()
        self.assertEqual([item.kind for item in events], [TelemetryKind.RETRY_SCHEDULED] * 2)
        self.assertEqual([item.retry_attempt for item in events], [2, 3])
        self.assertEqual([item.retry_delay_ms for item in events], [500, 1000])

    def test_unsafe_or_unknown_provider_outcome_is_never_retried(self):
        self.provider.failures = [
            ProviderTransientError("request outcome unknown", retry_safe=False)
        ]
        with self.assertRaises(ProviderTransientError):
            self.retry.dispatch(self.request, self.reservations)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_attempt_limit_is_strict(self):
        self.provider.failures = [
            ProviderTransientError("one", retry_safe=True),
            ProviderTransientError("two", retry_safe=True),
            ProviderTransientError("three", retry_safe=True),
        ]
        with self.assertRaises(ProviderTransientError):
            self.retry.dispatch(self.request, self.reservations)
        self.assertEqual(self.provider.calls, 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])

    def test_deadline_prevents_retry_when_backoff_would_exceed_it(self):
        self.provider.failures = [
            ProviderTransientError("temporary", retry_safe=True)
        ]
        request = InferenceRequest(
            self.request.request_ref, self.model.model_id, self.context, 20,
            deadline_at=self.clock() + timedelta(seconds=0.25),
        )
        with self.assertRaises(InferenceCancelled):
            self.retry.dispatch(request, self.reservations)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_cancellation_during_backoff_prevents_next_attempt(self):
        token = CancellationToken()
        self.provider.failures = [
            ProviderTransientError("temporary", retry_safe=True)
        ]
        def sleep(delay):
            self.sleeps.append(delay)
            token.cancel("stop retrying")
        request = InferenceRequest(
            self.request.request_ref, self.model.model_id, self.context, 20,
            cancellation_token=token,
        )
        retry = InferenceRetryDispatcher(
            self.rate_limited, self.retry_policy, sleeper=sleep,
            random_source=lambda: 0.5, clock=self.clock,
        )
        with self.assertRaises(InferenceCancelled):
            retry.dispatch(request, self.reservations)
        self.assertEqual(self.provider.calls, 1)

    def test_each_retry_attempt_is_independently_quota_admitted(self):
        strict = (QuotaReservation(
            self.scope, RateLimitPolicy(max_concurrent=1, requests_per_minute=1, tokens_per_minute=100)
        ),)
        self.provider.failures = [
            ProviderTransientError("temporary", retry_safe=True)
        ]
        with self.assertRaises(QuotaExceeded):
            self.retry.dispatch(self.request, strict)
        self.assertEqual(self.provider.calls, 1)


if __name__ == "__main__":
    unittest.main()
