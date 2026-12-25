import threading
import unittest
from datetime import datetime, timedelta, timezone

from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.inference_dispatch import RateLimitedInferenceDispatcher
from age_new.inference_idempotency import (
    IdempotencyCapacityExceeded, IdempotencyConflict, InferenceIdempotencyDispatcher,
    InferenceIdempotencyStore, InferenceOutcomeUnknown, InferenceRequestInProgress,
)
from age_new.inference_retry import (
    InferenceRetryDispatcher, InferenceRetryPolicy, ProviderTransientError,
)
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse, ModelCapability,
    ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
)
from age_new.rate_limits import (
    QuotaExceeded, QuotaReservation, QuotaScope, RateLimitManager, RateLimitPolicy,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind


class FakeClock:
    def __init__(self):
        self.monotonic = 100.0
        self.wall = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    def __call__(self):
        return self.monotonic
    def advance(self, seconds):
        self.monotonic += seconds
        self.wall += timedelta(seconds=seconds)


class FakeProvider:
    provider_ref = "provider-a"
    def __init__(self, response):
        self.response = response
        self.calls = 0
        self.error = None
        self.errors = []
        self.entered = threading.Event()
        self.release = threading.Event()
    def generate(self, descriptor, request):
        self.calls += 1
        self.entered.set()
        if self.errors:
            raise self.errors.pop(0)
        if self.error is not None:
            raise self.error
        if self.release.is_set():
            self.release.wait(timeout=1)
        return self.response


class InferenceIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.model = ModelDescriptor(
            ModelId("model-a"), "provider-a", "provider-model-a", 100, 30,
            "tokenizer-v1", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="private prompt", included_segment_ids=("runtime",), omitted_segment_ids=(),
            included_evidence_ids=("evidence-1",), omitted_evidence_ids=(),
            included_source_refs=("source-1",), omitted_source_refs=(),
            input_tokens=10, available_input_tokens=70, reserved_output_tokens=20,
            safety_margin_tokens=10, tokenizer_id="tokenizer-v1",
            token_count_exact=True, complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest("request-1", self.model.model_id, self.context, 20)
        usage = TokenUsageRecord(
            "provider-a", "provider-model-a", "request-1", 10, 5, 15,
            TokenUsageSource.PROVIDER_REPORTED, self.clock.wall,
        )
        response = InferenceResponse(
            "request-1", self.model.model_id, "provider-request-1", "answer",
            "stop", usage, self.clock.wall,
        )
        self.provider = FakeProvider(response)
        models = ModelRegistry()
        models.register(self.model)
        providers = ProviderRegistry()
        providers.register(self.provider)
        base = InferenceDispatcher(models, providers, clock=lambda: self.clock.wall)
        self.manager = RateLimitManager(clock=self.clock)
        self.rate_limited = RateLimitedInferenceDispatcher(base, self.manager)
        self.reservation = QuotaReservation(
            QuotaScope("provider-a", "credential-ref", "provider-model-a"),
            RateLimitPolicy(max_concurrent=2, requests_per_minute=10, tokens_per_minute=100),
        )
        self.store = InferenceIdempotencyStore(ttl_seconds=10, max_entries=4, clock=self.clock)
        self.telemetry = InMemoryTelemetrySink()
        self.dispatcher = InferenceIdempotencyDispatcher(
            self.rate_limited, self.store, clock=lambda: self.clock.wall,
            telemetry=self.telemetry,
        )

    def dispatch(self, request=None, reservations=None, task_scope_ref="task-1"):
        return self.dispatcher.dispatch(
            request or self.request,
            reservations or (self.reservation,),
            task_scope_ref=task_scope_ref,
        )

    def test_completed_duplicate_reuses_result_without_new_provider_call_or_quota_charge(self):
        first = self.dispatch()
        second = self.dispatch()
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertIs(first.dispatch_result, second.dispatch_result)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.IDEMPOTENCY_REPLAY)

    def test_same_request_reference_with_changed_semantic_payload_conflicts(self):
        self.dispatch()
        changed = InferenceRequest(
            "request-1", self.model.model_id,
            CompiledContext(
                text="changed prompt", included_segment_ids=("runtime",), omitted_segment_ids=(),
                included_evidence_ids=("evidence-1",), omitted_evidence_ids=(),
                included_source_refs=("source-1",), omitted_source_refs=(),
                input_tokens=10, available_input_tokens=70, reserved_output_tokens=20,
                safety_margin_tokens=10, tokenizer_id="tokenizer-v1",
                token_count_exact=True, complete=True, incomplete_reason=None,
            ), 20,
        )
        with self.assertRaises(IdempotencyConflict):
            self.dispatch(changed)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.IDEMPOTENCY_CONFLICT)

    def test_task_scope_and_quota_policy_are_part_of_request_identity(self):
        self.dispatch()
        with self.assertRaises(IdempotencyConflict):
            self.dispatch(task_scope_ref="task-2")
        changed_policy = QuotaReservation(
            self.reservation.scope,
            RateLimitPolicy(max_concurrent=2, requests_per_minute=9, tokens_per_minute=100),
        )
        with self.assertRaises(IdempotencyConflict):
            self.dispatch(reservations=(changed_policy,))
        self.assertEqual(self.provider.calls, 1)

    def test_unknown_provider_outcome_fails_closed(self):
        self.provider.error = RuntimeError("connection lost after submit")
        with self.assertRaisesRegex(RuntimeError, "connection lost"):
            self.dispatch()
        with self.assertRaises(InferenceOutcomeUnknown):
            self.dispatch()
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.IDEMPOTENCY_OUTCOME_UNKNOWN)

    def test_unknown_outcome_survives_ttl_and_requires_explicit_reconciliation(self):
        self.provider.error = RuntimeError("connection lost after submit")
        with self.assertRaises(RuntimeError):
            self.dispatch()
        self.clock.advance(10_000)
        with self.assertRaises(InferenceOutcomeUnknown):
            self.dispatch()
        self.assertEqual(self.provider.calls, 1)
        with self.assertRaises(InferenceOutcomeUnknown):
            self.store.invalidate("request-1")
        with self.assertRaises(RuntimeError):
            self.store.clear()
        self.assertTrue(self.store.invalidate("request-1", outcome_reconciled=True))
        self.provider.error = None
        result = self.dispatch()
        self.assertFalse(result.replayed)
        self.assertEqual(self.provider.calls, 2)

    def test_unknown_outcomes_are_not_evicted_under_capacity_pressure(self):
        store = InferenceIdempotencyStore(max_entries=1, clock=self.clock)
        store.reserve("unknown", "a" * 64)
        store.mark_outcome_unknown("unknown")
        self.clock.advance(100_000)
        with self.assertRaises(InferenceOutcomeUnknown):
            store.reserve("unknown", "a" * 64)
        with self.assertRaises(IdempotencyCapacityExceeded):
            store.reserve("other", "b" * 64)
        self.assertEqual(len(store), 1)

    def test_provider_explicitly_safe_retry_releases_reservation(self):
        class SafeRetryError(RuntimeError):
            retry_safe = True
        self.provider.error = SafeRetryError("provider confirms not accepted")
        with self.assertRaises(SafeRetryError):
            self.dispatch()
        self.provider.error = None
        result = self.dispatch()
        self.assertFalse(result.replayed)
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.IDEMPOTENCY_SAFE_RETRY)

    def test_idempotency_wraps_safe_retry_without_duplicate_final_provider_call(self):
        self.provider.errors = [
            ProviderTransientError("provider confirmed not accepted", retry_safe=True)
        ]
        retry = InferenceRetryDispatcher(
            self.rate_limited,
            InferenceRetryPolicy(
                max_attempts=2, base_delay_seconds=0.001,
                max_delay_seconds=0.01, jitter_fraction=0.0,
            ),
            sleeper=lambda delay: None,
            clock=lambda: self.clock.wall,
        )
        store = InferenceIdempotencyStore(ttl_seconds=10, max_entries=4, clock=self.clock)
        idempotent = InferenceIdempotencyDispatcher(
            retry, store, clock=lambda: self.clock.wall, telemetry=self.telemetry,
        )
        first = idempotent.dispatch(
            self.request, (self.reservation,), task_scope_ref="task-1",
        )
        replay = idempotent.dispatch(
            self.request, (self.reservation,), task_scope_ref="task-1",
        )
        self.assertFalse(first.replayed)
        self.assertTrue(replay.replayed)
        self.assertIs(first.dispatch_result, replay.dispatch_result)
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.IDEMPOTENCY_REPLAY)

    def test_quota_rejection_does_not_poison_idempotency_identity(self):
        leases = (
            self.manager.acquire((self.reservation,), estimated_tokens=1),
            self.manager.acquire((self.reservation,), estimated_tokens=1),
        )
        with self.assertRaises(QuotaExceeded):
            self.dispatch()
        for lease in leases:
            self.manager.release(lease, actual_tokens=1)
        result = self.dispatch()
        self.assertFalse(result.replayed)
        self.assertEqual(self.provider.calls, 1)

    def test_in_flight_duplicate_is_rejected_without_second_provider_call(self):
        self.provider.release.set()
        self.provider.release.clear()
        entered = threading.Event()
        release = threading.Event()
        original_generate = self.provider.generate
        def blocking_generate(descriptor, request):
            entered.set()
            release.wait(timeout=2)
            return original_generate(descriptor, request)
        self.provider.generate = blocking_generate
        worker = threading.Thread(
            target=lambda: self.dispatch()
        )
        worker.start()
        self.assertTrue(entered.wait(timeout=1))
        with self.assertRaises(InferenceRequestInProgress):
            self.dispatch()
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.IDEMPOTENCY_IN_PROGRESS)
        release.set()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.provider.calls, 1)

    def test_cancellation_is_checked_before_replay(self):
        self.dispatch()
        token = CancellationToken()
        token.cancel("stop")
        cancelled = InferenceRequest(
            "request-1", self.model.model_id, self.context, 20,
            cancellation_token=token,
        )
        with self.assertRaises(InferenceCancelled):
            self.dispatch(cancelled)

    def test_expiry_and_explicit_invalidation_allow_a_new_attempt(self):
        self.dispatch()
        self.clock.advance(11)
        result = self.dispatch()
        self.assertFalse(result.replayed)
        self.assertEqual(self.provider.calls, 2)
        self.assertTrue(self.store.invalidate("request-1"))
        third = self.dispatch()
        self.assertFalse(third.replayed)
        self.assertEqual(self.provider.calls, 3)

    def test_store_never_evicts_in_flight_entries(self):
        store = InferenceIdempotencyStore(max_entries=1, clock=self.clock)
        store.reserve("one", "a" * 64)
        with self.assertRaises(IdempotencyCapacityExceeded):
            store.reserve("two", "b" * 64)


if __name__ == "__main__":
    unittest.main()
