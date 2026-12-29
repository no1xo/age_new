import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import DomainEvent, TaskId, WorkspaceId
from age_new.domain.graph import GraphNode, GraphNodeType, ScopeRef, ScopeType
from age_new.domain.ids import GraphNodeId
from age_new.persistence import (
    GraphProjectionBatch,
    GraphProjector,
    OutboxDispatcher,
    OutboxLeaseConflict,
    SQLiteDatabase,
)


class FakeTransport:
    def __init__(self, *, fail_first=False, accept_then_fail=False):
        self.event_ids = []
        self.destinations = []
        self.fail_first = fail_first
        self.accept_then_fail = accept_then_fail
        self.calls = 0

    def publish(self, destination, event):
        self.calls += 1
        self.event_ids.append(event.event_id)
        self.destinations.append(destination)
        if self.fail_first and self.calls == 1:
            if self.accept_then_fail:
                raise ConnectionError("acknowledgement lost after acceptance")
            raise ConnectionError("transport unavailable")


class OutboxDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "outbox.sqlite3")
        self.database.initialize()
        self.event = DomainEvent.now(
            event_type="projection.updated",
            sequence=1,
            payload={"projection": "context-graph"},
            task_id=TaskId.new(),
            workspace_id=WorkspaceId.new(),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(self.event)
            unit_of_work.enqueue_outbox(self.event.event_id, "projection-worker")
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.temp_dir.cleanup()

    def dispatcher(self, transport, worker_id="worker-a"):
        return OutboxDispatcher(
            self.database,
            transport,
            worker_id=worker_id,
            lease_duration=timedelta(seconds=10),
            base_retry_delay=timedelta(seconds=2),
            max_retry_delay=timedelta(seconds=8),
            clock=lambda: self.now,
        )

    def test_dispatch_publishes_then_acknowledges(self):
        transport = FakeTransport()
        dispatcher = self.dispatcher(transport)
        result = dispatcher.dispatch_once()
        self.assertEqual((result.claimed, result.delivered, result.deferred), (1, 1, 0))
        self.assertEqual(transport.event_ids, [self.event.event_id])
        with self.database.transaction() as unit_of_work:
            self.assertEqual(unit_of_work.outbox.list_pending(unit_of_work.connection), ())
        self.assertEqual(dispatcher.dispatch_once().claimed, 0)

    def test_dispatcher_claims_only_configured_destinations(self):
        with self.database.transaction() as unit_of_work:
            unit_of_work.enqueue_outbox(self.event.event_id, "task-supervisor")
        transport = FakeTransport()
        dispatcher = OutboxDispatcher(
            self.database,
            transport,
            worker_id="supervisor-only",
            lease_duration=timedelta(seconds=10),
            base_retry_delay=timedelta(seconds=2),
            max_retry_delay=timedelta(seconds=8),
            clock=lambda: self.now,
            destinations=("task-supervisor",),
        )

        result = dispatcher.dispatch_once()

        self.assertEqual((result.claimed, result.delivered, result.deferred), (1, 1, 0))
        self.assertEqual(transport.destinations, ["task-supervisor"])
        with self.database.transaction() as unit_of_work:
            pending = unit_of_work.outbox.list_pending(unit_of_work.connection)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].destination, "projection-worker")

    def test_failed_publish_is_deferred_with_bounded_backoff(self):
        transport = FakeTransport(fail_first=True)
        dispatcher = self.dispatcher(transport)
        first = dispatcher.dispatch_once()
        self.assertEqual((first.deferred, first.delivered), (1, 0))
        self.assertEqual(dispatcher.dispatch_once().claimed, 0)
        self.now += timedelta(seconds=2)
        second = dispatcher.dispatch_once()
        self.assertEqual((second.claimed, second.delivered), (1, 1))
        self.assertEqual(transport.calls, 2)

    def test_delivery_may_repeat_after_acceptance_before_ack(self):
        transport = FakeTransport(fail_first=True, accept_then_fail=True)
        dispatcher = self.dispatcher(transport)
        first = dispatcher.dispatch_once()
        self.assertEqual(first.deferred, 1)
        self.now += timedelta(seconds=2)
        second = dispatcher.dispatch_once()
        self.assertEqual(second.delivered, 1)
        self.assertEqual(transport.event_ids, [self.event.event_id, self.event.event_id])

    def test_projection_effect_is_idempotent_across_outbox_redelivery_and_restart(self):
        # This is a test-only consumer contract fixture, not a production consumer.
        projection = GraphProjectionBatch(
            event_id=self.event.event_id,
            projection_name="test-outbox-consumer",
            projection_version=1,
            nodes=(
                GraphNode(
                    GraphNodeId("outbox-consumer-node"),
                    GraphNodeType.OBSERVATION,
                    1,
                    "observation:outbox-consumer",
                    ScopeRef(ScopeType.WORKSPACE, self.event.workspace_id),
                    self.event.timestamp,
                    self.event.timestamp,
                ),
            ),
        )

        class ProjectingTransport:
            def __init__(inner_self, database):
                inner_self.database = database
                inner_self.calls = 0
                inner_self.projection_changes = []

            def publish(inner_self, destination, event):
                inner_self.calls += 1
                self.assertEqual(destination, "projection-worker")
                self.assertEqual(event.event_id, self.event.event_id)
                with inner_self.database.transaction() as unit_of_work:
                    changed = GraphProjector().apply(
                        unit_of_work.connection, projection,
                    )
                inner_self.projection_changes.append(changed)
                if inner_self.calls == 1:
                    raise ConnectionError("consumer applied projection; transport ACK was lost")

        transport = ProjectingTransport(self.database)
        first = self.dispatcher(transport).dispatch_once()
        self.assertEqual((first.deferred, first.delivered), (1, 0))
        self.assertEqual(transport.projection_changes, [True])

        # A fresh database facade models process restart; the projection receipt is durable.
        self.database = SQLiteDatabase(self.database.path)
        self.database.initialize()
        transport.database = self.database
        self.now += timedelta(seconds=2)
        second = self.dispatcher(transport).dispatch_once()
        self.assertEqual((second.claimed, second.delivered, second.deferred), (1, 1, 0))
        self.assertEqual(transport.projection_changes, [True, False])

        with self.database.transaction() as unit_of_work:
            nodes = unit_of_work.graph.list_nodes(
                unit_of_work.connection,
                ScopeRef(ScopeType.WORKSPACE, self.event.workspace_id),
            )
            matching_nodes = [
                node for node in nodes
                if node.canonical_ref == "observation:outbox-consumer"
            ]
            receipt_count = unit_of_work.connection.execute(
                "SELECT COUNT(*) FROM graph_generation_receipts "
                "WHERE event_id = ? AND projection_name = ? AND projection_version = 1",
                (str(self.event.event_id), "test-outbox-consumer"),
            ).fetchone()[0]
            self.assertEqual(len(matching_nodes), 1)
            self.assertEqual(receipt_count, 1)
            self.assertEqual(unit_of_work.outbox.list_pending(unit_of_work.connection), ())

    def test_expired_claim_is_fenced_from_acknowledging(self):
        with self.database.transaction() as unit_of_work:
            first_claim = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id="worker-a",
                lease_duration=timedelta(seconds=5),
                now=self.now,
            )[0]
        self.now += timedelta(seconds=6)
        with self.database.transaction() as unit_of_work:
            second_claim = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id="worker-b",
                lease_duration=timedelta(seconds=5),
                now=self.now,
            )[0]
        self.assertNotEqual(first_claim.lease_token, second_claim.lease_token)
        with self.assertRaises(OutboxLeaseConflict):
            with self.database.transaction() as unit_of_work:
                unit_of_work.outbox.acknowledge(
                    unit_of_work.connection,
                    self.event.event_id,
                    "projection-worker",
                    lease_token=first_claim.lease_token,
                    now=self.now,
                )
        with self.database.transaction() as unit_of_work:
            self.assertTrue(
                unit_of_work.outbox.acknowledge(
                    unit_of_work.connection,
                    self.event.event_id,
                    "projection-worker",
                    lease_token=second_claim.lease_token,
                    now=self.now,
                )
            )

    def test_active_lease_can_be_renewed_without_changing_its_token(self):
        with self.database.transaction() as unit_of_work:
            claim = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id="worker-a",
                lease_duration=timedelta(seconds=5),
                now=self.now,
            )[0]
        with self.database.transaction() as unit_of_work:
            renewed_until = unit_of_work.outbox.renew_lease(
                unit_of_work.connection,
                self.event.event_id,
                "projection-worker",
                lease_token=claim.lease_token,
                lease_duration=timedelta(seconds=10),
                now=self.now + timedelta(seconds=3),
            )
        self.assertEqual(renewed_until, self.now + timedelta(seconds=13))
        with self.database.transaction() as unit_of_work:
            self.assertTrue(
                unit_of_work.outbox.acknowledge(
                    unit_of_work.connection,
                    self.event.event_id,
                    "projection-worker",
                    lease_token=claim.lease_token,
                    now=self.now + timedelta(seconds=6),
                )
            )

    def test_expired_worker_publish_is_at_least_once_and_ack_is_fenced(self):
        second_transport = FakeTransport()
        second_dispatcher = self.dispatcher(
            second_transport,
            worker_id="worker-b",
        )

        class SlowFirstTransport:
            def __init__(inner_self):
                inner_self.calls = 0
                inner_self.accepted_event_ids = []

            def publish(inner_self, destination, event):
                inner_self.calls += 1
                self.now += timedelta(seconds=11)
                takeover = second_dispatcher.dispatch_once()
                self.assertEqual(
                    (takeover.claimed, takeover.delivered, takeover.outcome_unknown),
                    (1, 1, 0),
                )
                # The original in-flight publish is accepted after the takeover.
                inner_self.accepted_event_ids.append(event.event_id)

        first_transport = SlowFirstTransport()
        first_dispatcher = self.dispatcher(
            first_transport,
            worker_id="worker-a",
        )
        first_result = first_dispatcher.dispatch_once()

        self.assertEqual(
            (
                first_result.claimed,
                first_result.delivered,
                first_result.outcome_unknown,
            ),
            (1, 1, 0),
        )
        self.assertEqual(first_transport.calls, 1)
        self.assertEqual(
            second_transport.event_ids + first_transport.accepted_event_ids,
            [self.event.event_id, self.event.event_id],
        )
        with self.database.transaction() as unit_of_work:
            self.assertEqual(
                unit_of_work.outbox.list_pending(unit_of_work.connection),
                (),
            )

    def test_active_claim_cannot_be_claimed_by_another_worker(self):
        with self.database.transaction() as unit_of_work:
            first = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id="worker-a",
                lease_duration=timedelta(seconds=10),
                now=self.now,
            )
        with self.database.transaction() as unit_of_work:
            second = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id="worker-b",
                lease_duration=timedelta(seconds=10),
                now=self.now + timedelta(seconds=1),
            )
        self.assertEqual(len(first), 1)
        self.assertEqual(second, ())


    def test_stale_publish_failure_cannot_release_a_takeover_claim(self):
        second_claims = []

        class SlowFailingFirstTransport:
            def publish(inner_self, destination, event):
                self.assertEqual(destination, "projection-worker")
                self.assertEqual(event.event_id, self.event.event_id)
                # The first worker's remote call remains in flight past its lease.
                self.now += timedelta(seconds=11)
                with self.database.transaction() as unit_of_work:
                    takeover = unit_of_work.outbox.claim_pending(
                        unit_of_work.connection,
                        worker_id="worker-b",
                        lease_duration=timedelta(seconds=10),
                        now=self.now,
                    )
                self.assertEqual(len(takeover), 1)
                second_claims.extend(takeover)
                # The remote call fails only after another worker owns the row.
                raise ConnectionError("late failure from stale publisher")

        first = self.dispatcher(SlowFailingFirstTransport()).dispatch_once()
        self.assertEqual(
            (first.claimed, first.deferred, first.outcome_unknown),
            (1, 0, 1),
        )
        self.assertEqual(len(second_claims), 1)

        with self.database.transaction() as unit_of_work:
            pending = unit_of_work.outbox.list_pending(unit_of_work.connection)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0].lease_owner, "worker-b")
            self.assertEqual(pending[0].lease_token, second_claims[0].lease_token)
            self.assertEqual(pending[0].attempts, 2)
            self.assertIsNone(pending[0].last_error)

        # The takeover worker retains authority to acknowledge the delivery.
        with self.database.transaction() as unit_of_work:
            self.assertTrue(
                unit_of_work.outbox.acknowledge(
                    unit_of_work.connection,
                    self.event.event_id,
                    "projection-worker",
                    lease_token=second_claims[0].lease_token,
                    now=self.now,
                )
            )
            self.assertEqual(
                unit_of_work.outbox.list_pending(unit_of_work.connection), ()
            )


if __name__ == "__main__":
    unittest.main()
