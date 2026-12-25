import unittest
from datetime import datetime, timedelta, timezone

from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.inference_queue import (
    InferencePriority, InferenceQueue, InferenceQueueConflict, InferenceQueueFull,
)
from age_new.model_registry import (
    InferenceRequest, ModelCapability, ModelDescriptor, ModelModality, ModelRegistry,
)
from age_new.rate_limits import QuotaReservation, QuotaScope, RateLimitPolicy
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind


class FakeClock:
    def __init__(self):
        self.monotonic = 100.0
        self.wall = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    def __call__(self):
        return self.monotonic
    def wall_now(self):
        return self.wall
    def advance(self, seconds):
        self.monotonic += seconds
        self.wall += timedelta(seconds=seconds)


def make_request(request_ref):
    context = CompiledContext(
        text=f"context for {request_ref}", included_segment_ids=("runtime",),
        omitted_segment_ids=(), included_evidence_ids=(), omitted_evidence_ids=(),
        included_source_refs=(), omitted_source_refs=(), input_tokens=10,
        available_input_tokens=70, reserved_output_tokens=20,
        safety_margin_tokens=10, tokenizer_id="tokenizer-v1",
        token_count_exact=True, complete=True, incomplete_reason=None,
    )
    return InferenceRequest(request_ref, ModelId("model-a"), context, 20)


class InferenceQueueTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.models = ModelRegistry()
        self.models.register(ModelDescriptor(
            ModelId("model-a"), "provider-a", "provider-model-a", 100, 30,
            "tokenizer-v1", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        ))
        self.reservation = QuotaReservation(
            QuotaScope("provider-a", "credential-ref", "provider-model-a"),
            RateLimitPolicy(max_concurrent=2),
        )
        self.telemetry = InMemoryTelemetrySink()
        self.queue = InferenceQueue(
            self.models, max_pending=4, max_pending_per_provider=4,
            max_pending_per_task_scope=2, aging_interval_seconds=10,
            clock=self.clock, wall_clock=self.clock.wall_now, telemetry=self.telemetry,
        )

    def enqueue(self, ref, scope="task-a", priority=InferencePriority.NORMAL):
        return self.queue.enqueue(
            make_request(ref), (self.reservation,), task_scope_ref=scope, priority=priority,
        )

    def test_priority_classes_select_highest_first(self):
        self.enqueue("low", scope="task-low", priority=InferencePriority.LOW)
        self.enqueue("normal", scope="task-normal", priority=InferencePriority.NORMAL)
        self.enqueue("critical", scope="task-critical", priority=InferencePriority.CRITICAL)
        self.assertEqual(self.queue.claim_next().request.request_ref, "critical")
        self.assertEqual(self.queue.claim_next().request.request_ref, "normal")
        self.assertEqual(self.queue.claim_next().request.request_ref, "low")

    def test_queue_telemetry_records_depth_wait_and_expiry(self):
        self.enqueue("telemetry")
        self.clock.advance(1.25)
        claimed = self.queue.claim_next()
        self.assertEqual(claimed.request.request_ref, "telemetry")
        events = self.telemetry.snapshot()
        self.assertEqual([item.kind for item in events], [
            TelemetryKind.QUEUE_ENQUEUED, TelemetryKind.QUEUE_CLAIMED,
        ])
        self.assertEqual(events[0].queue_depth, 1)
        self.assertEqual(events[1].queue_depth, 0)
        self.assertEqual(events[1].queue_wait_ms, 1250)

    def test_priority_aging_prevents_indefinite_low_priority_starvation(self):
        self.enqueue("low", priority=InferencePriority.LOW)
        self.enqueue("high-1", priority=InferencePriority.HIGH, scope="task-b")
        self.clock.advance(30)
        self.enqueue("high-2", priority=InferencePriority.HIGH, scope="task-c")
        self.assertEqual(self.queue.claim_next().request.request_ref, "low")

    def test_equal_priority_uses_task_scope_round_robin_then_fifo(self):
        self.enqueue("a-1", scope="task-a")
        self.enqueue("a-2", scope="task-a")
        self.enqueue("b-1", scope="task-b")
        self.enqueue("c-1", scope="task-c")
        self.assertEqual(self.queue.claim_next().request.request_ref, "a-1")
        self.assertEqual(self.queue.claim_next().request.request_ref, "b-1")
        self.assertEqual(self.queue.claim_next().request.request_ref, "c-1")
        self.assertEqual(self.queue.claim_next().request.request_ref, "a-2")

    def test_global_provider_and_task_scope_capacity_are_bounded(self):
        self.enqueue("a-1", scope="task-a")
        self.enqueue("a-2", scope="task-a")
        with self.assertRaises(InferenceQueueFull) as scope_error:
            self.enqueue("a-3", scope="task-a")
        self.assertEqual(scope_error.exception.dimension, "task_scope_pending")
        self.enqueue("b-1", scope="task-b")
        self.enqueue("c-1", scope="task-c")
        with self.assertRaises(InferenceQueueFull) as global_error:
            self.enqueue("d-1", scope="task-d")
        self.assertEqual(global_error.exception.dimension, "global_pending")

    def test_provider_capacity_is_bounded_independently(self):
        queue = InferenceQueue(
            self.models, max_pending=4, max_pending_per_provider=2,
            max_pending_per_task_scope=4, aging_interval_seconds=10,
            clock=self.clock, wall_clock=self.clock.wall_now,
        )
        for ref, scope in (("p-1", "task-a"), ("p-2", "task-b")):
            queue.enqueue(make_request(ref), (self.reservation,), task_scope_ref=scope)
        with self.assertRaises(InferenceQueueFull) as error:
            queue.enqueue(make_request("p-3"), (self.reservation,), task_scope_ref="task-c")
        self.assertEqual(error.exception.dimension, "provider_pending")

    def test_duplicate_pending_request_reference_is_rejected(self):
        self.enqueue("same")
        with self.assertRaises(InferenceQueueConflict):
            self.enqueue("same")
        self.assertEqual(self.telemetry.snapshot()[-1].kind, TelemetryKind.QUEUE_REJECTED)

    def test_provider_and_model_quota_scope_must_match_selected_model(self):
        wrong = QuotaReservation(
            QuotaScope("provider-b", "credential-ref", "provider-model-a"),
            RateLimitPolicy(max_concurrent=1),
        )
        with self.assertRaises(ValueError):
            self.queue.enqueue(make_request("wrong"), (wrong,), task_scope_ref="task-a")

    def test_cancelled_and_expired_requests_are_pruned_before_claim(self):
        token = CancellationToken()
        cancelled = make_request("cancelled")
        cancelled = InferenceRequest(
            cancelled.request_ref, cancelled.model_id, cancelled.context,
            cancelled.max_output_tokens, cancellation_token=token,
        )
        self.queue.enqueue(cancelled, (self.reservation,), task_scope_ref="task-a")
        token.cancel("caller_cancelled")
        expired = InferenceRequest(
            "expired", self.models.get(ModelId("model-a")).model_id,
            make_request("expired").context, 20,
            deadline_at=self.clock.wall + timedelta(seconds=1),
        )
        self.queue.enqueue(expired, (self.reservation,), task_scope_ref="task-b")
        self.clock.advance(2)
        discarded = self.queue.prune()
        self.assertEqual({item.reason for item in discarded}, {"cancelled", "deadline_expired"})
        self.assertIsNone(self.queue.claim_next())
        self.assertEqual(len(self.queue), 0)
        kinds = [item.kind for item in self.telemetry.snapshot()]
        self.assertIn(TelemetryKind.QUEUE_CANCELLED, kinds)
        self.assertIn(TelemetryKind.QUEUE_EXPIRED, kinds)

    def test_cancel_removes_only_pending_request(self):
        self.enqueue("one")
        self.enqueue("two", scope="task-b")
        self.assertTrue(self.queue.cancel("one"))
        self.assertFalse(self.queue.cancel("one"))
        self.assertEqual(self.queue.claim_next().request.request_ref, "two")

    def test_enqueue_rejects_already_cancelled_or_expired_requests(self):
        token = CancellationToken()
        token.cancel("already_cancelled")
        request = make_request("cancelled")
        request = InferenceRequest(
            request.request_ref, request.model_id, request.context,
            request.max_output_tokens, cancellation_token=token,
        )
        with self.assertRaises(InferenceCancelled):
            self.queue.enqueue(request, (self.reservation,), task_scope_ref="task-a")
        expired = InferenceRequest(
            "expired", self.models.get(ModelId("model-a")).model_id,
            make_request("expired").context, 20,
            deadline_at=self.clock.wall - timedelta(seconds=1),
        )
        with self.assertRaises(InferenceCancelled):
            self.queue.enqueue(expired, (self.reservation,), task_scope_ref="task-a")


if __name__ == "__main__":
    unittest.main()
