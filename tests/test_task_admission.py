import tempfile
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion,
    ConversationId,
    CriterionVerification,
    DomainEvent,
    Task,
    TaskAdmissionEvidence,
    TaskContract,
    TaskId,
    TaskPriority,
    TaskState,
    TabId,
    VerificationStatus,
    WorkflowId,
    WorkspaceId,
)
from age_new.fair_scheduler import FairTaskScheduler
from age_new.persistence import SQLiteDatabase
from age_new.task_admission import (
    TaskAdmissionCoordinator,
    TaskAdmissionError,
    TaskAdmissionStatus,
)
from age_new.task_assignment import TaskAssignmentService


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class FakeAdmissionGate:
    def __init__(self, *, deny=False, mutate=None):
        self.deny = deny
        self.mutate = mutate
        self.calls = []
        self.released = []

    def release(self, evidence):
        self.released.append(evidence)

    def renew(self, evidence, *, expires_at):
        renewed = TaskAdmissionEvidence(
            task_id=evidence.task_id,
            workspace_id=evidence.workspace_id,
            task_version=evidence.task_version,
            policy_decision_ref=evidence.policy_decision_ref,
            resource_reservation_ref=f"{evidence.resource_reservation_ref}:renewed",
            evaluated_at=datetime.now(timezone.utc),
            expires_at=expires_at,
        )
        return renewed

    def evaluate(self, task_record):
        self.calls.append(task_record)
        if self.deny:
            return None
        if self.mutate is not None:
            self.mutate(task_record)
        now = datetime.now(timezone.utc)
        return TaskAdmissionEvidence(
            task_id=task_record.task.contract.task_id,
            workspace_id=task_record.task.contract.workspace_id,
            task_version=task_record.version,
            policy_decision_ref="policy-decision:test-allow",
            resource_reservation_ref="resource-reservation:test-lease",
            evaluated_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=1),
        )


class TaskAdmissionCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "admission.sqlite3")
        self.database.initialize()
        self.workspace_id = WorkspaceId("workspace-admission")
        self.workflow_id = WorkflowId("workflow-admission")
        self.clock = FakeClock()
        self.scheduler = FairTaskScheduler(
            max_queue_size=10,
            aging_interval_seconds=10,
            clock=self.clock,
        )
        self.assignment = TaskAssignmentService(
            self.database,
            clock=lambda: datetime.now(timezone.utc),
        )
        self.agent_runtime = AgentRuntime(self.database)
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_agent(self, suffix, capabilities=()):
        return self.agent_runtime.ensure_primary_agent(
            self.workspace_id,
            TabId(f"tab-{suffix}"),
            ConversationId(f"conversation-{suffix}"),
            capability_refs=capabilities,
        )

    def create_ready_task(
        self,
        task_id,
        *,
        capabilities=("browser.read",),
        priority=TaskPriority.NORMAL,
        workflow_id=None,
        creator_principal_id="test-principal",
    ):
        task = Task(
            TaskContract(
                task_id=TaskId(task_id),
                workspace_id=self.workspace_id,
                goal=f"Execute {task_id}",
                scope="Admission coordinator tests",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Complete", ("test-evidence",)),
                ),
                required_capabilities=capabilities,
                priority=priority,
                created_by_principal_id=creator_principal_id,
            ),
            workflow_id=self.workflow_id if workflow_id is None else workflow_id,
            created_at=self.now,
            updated_at=self.now,
        )
        with self.database.transaction() as unit:
            unit.create_task(
                task,
                DomainEvent.now(
                    event_type="task.created",
                    sequence=1,
                    payload={"state": task.state.value},
                    workspace_id=self.workspace_id,
                    task_id=task.contract.task_id,
                ),
            )
            current = unit.get_task(task.contract.task_id)
            planned = current.task.transition(TaskState.PLANNED, at=self.now)
            unit.update_task(
                planned,
                DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task.contract.task_id),
                    payload={"state": planned.state.value},
                    workspace_id=self.workspace_id,
                    task_id=task.contract.task_id,
                ),
                expected_version=current.version,
            )
            current = unit.get_task(task.contract.task_id)
            ready = current.task.transition(TaskState.READY, at=self.now)
            unit.update_task(
                ready,
                DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task.contract.task_id),
                    payload={"state": ready.state.value},
                    workspace_id=self.workspace_id,
                    task_id=task.contract.task_id,
                ),
                expected_version=current.version,
            )
        with self.database.transaction() as unit:
            return unit.get_task(task.contract.task_id)

    def coordinator(self, gate):
        return TaskAdmissionCoordinator(
            self.database,
            self.scheduler,
            self.assignment,
            gate,
            lease_ttl_seconds=60,
        )

    def test_task_without_creator_principal_is_not_sent_to_admission_gate(self):
        self.create_agent("creator-missing", ("browser.read",))
        record = self.create_ready_task(
            "admit-missing-creator", creator_principal_id=None,
        )
        gate = FakeAdmissionGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)

        result = coordinator.admit_next()

        self.assertEqual(result.status, TaskAdmissionStatus.STALE)
        self.assertIn("no trusted creator principal", result.reason)
        self.assertEqual(gate.calls, [])
        with self.database.transaction() as unit:
            stored = unit.get_task(record.task.contract.task_id)
            lease = unit.get_active_task_lease(record.task.contract.task_id)
        self.assertEqual(stored.task.state, TaskState.READY)
        self.assertIsNone(lease)

    def test_ready_task_is_admitted_by_policy_resource_gate_and_assigned_atomically(self):
        self.create_agent("compatible", ("browser.read", "browser.click"))
        record = self.create_ready_task(
            "admit-success",
            capabilities=("browser.read",),
            priority=TaskPriority.HIGH,
        )
        gate = FakeAdmissionGate()
        coordinator = self.coordinator(gate)

        queued = coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        self.assertEqual((queued.ready, queued.enqueued, queued.duplicates), (1, 1, 0))
        result = coordinator.admit_next()

        self.assertEqual(result.status, TaskAdmissionStatus.ASSIGNED)
        self.assertEqual(result.assignment.task.task.state, TaskState.ASSIGNED)
        self.assertEqual(result.assignment.agent.agent.state.value, "active")
        self.assertEqual(result.assignment.lease.lease.status.value, "active")
        self.assertEqual(len(gate.calls), 1)
        self.assertIsInstance(result.admission_evidence, TaskAdmissionEvidence)
        self.assertEqual(gate.released, [])
        self.assertLessEqual(
            result.assignment.lease.lease.expires_at,
            result.admission_evidence.expires_at,
        )
        with self.database.transaction() as unit:
            events = unit.events.list_for_task(unit.connection, record.task.contract.task_id)
        admission_events = [event for event in events if event.event_type == "task.admission_accepted"]
        self.assertEqual(len(admission_events), 1)
        self.assertEqual(admission_events[0].payload["policy_decision_ref"], "policy-decision:test-allow")
        self.assertEqual(admission_events[0].payload["resource_reservation_ref"], "resource-reservation:test-lease")
        coordinator.release_reservation(result.admission_evidence)
        self.assertEqual(gate.released, [result.admission_evidence])

    def test_reservation_renewal_is_durable_and_terminal_release_uses_latest_evidence(self):
        self.create_agent("renew-compatible", ("browser.read",))
        self.create_ready_task("admission-renewal")
        gate = FakeAdmissionGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        admitted = coordinator.admit_next()
        self.assertEqual(admitted.status, TaskAdmissionStatus.ASSIGNED)

        renewed_expiry = admitted.admission_evidence.expires_at + timedelta(minutes=2)
        renewed = coordinator.renew_reservation(
            admitted.admission_evidence,
            expires_at=renewed_expiry,
        )
        self.assertEqual(renewed.resource_reservation_ref, "resource-reservation:test-lease:renewed")
        with self.database.transaction() as unit:
            events = unit.events.list_for_task(unit.connection, admitted.task_id)
        renewal_events = [event for event in events if event.event_type == "task.admission_renewed"]
        self.assertEqual(len(renewal_events), 1)
        self.assertEqual(renewal_events[0].payload["resource_reservation_ref"], renewed.resource_reservation_ref)

        with self.assertRaisesRegex(Exception, "stale"):
            coordinator.renew_reservation(
                admitted.admission_evidence,
                expires_at=renewed_expiry + timedelta(minutes=1),
            )
        self.assertEqual(len(gate.released), 0)

        self.assertTrue(coordinator.release_task_reservation(admitted.task_id))
        self.assertEqual(gate.released, [renewed])

    def test_reservation_renewal_rejects_expiry_consumed_by_writer_lock_wait(self):
        self.create_agent("renew-lock-wait-compatible", ("browser.read",))
        self.create_ready_task("admission-renewal-lock-wait")

        class TrackingGate(FakeAdmissionGate):
            def __init__(self):
                super().__init__()
                self.renew_calls = 0

            def renew(self, evidence, *, expires_at):
                self.renew_calls += 1
                return super().renew(evidence, expires_at=expires_at)

        gate = TrackingGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        admitted = coordinator.admit_next()
        original_evidence = admitted.admission_evidence
        requested_expiry = original_evidence.expires_at + timedelta(seconds=30)
        clock_state = {
            "now": original_evidence.expires_at - timedelta(seconds=5),
        }
        coordinator.clock = lambda: clock_state["now"]

        original_transaction = self.database.transaction

        @contextmanager
        def delayed_transaction():
            with original_transaction() as unit_of_work:
                # Simulate writer-lock contention consuming the entire requested
                # renewal window before the coordinator validates it.
                clock_state["now"] = requested_expiry + timedelta(seconds=1)
                yield unit_of_work

        self.database.transaction = delayed_transaction
        try:
            with self.assertRaisesRegex(ValueError, "current unexpired reservation"):
                coordinator.renew_reservation(
                    original_evidence,
                    expires_at=requested_expiry,
                )
        finally:
            self.database.transaction = original_transaction

        self.assertEqual(gate.renew_calls, 0)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, admitted.task_id,
            )
        self.assertFalse(any(
            event.event_type == "task.admission_renewed"
            for event in events
        ))

    def test_reservation_renewal_rejects_expiry_consumed_by_gate_call(self):
        self.create_agent("renew-gate-delay-compatible", ("browser.read",))
        self.create_ready_task("admission-renewal-gate-delay")

        clock_state = {"now": datetime.now(timezone.utc)}
        renewed_results = []

        class DelayedGate(FakeAdmissionGate):
            def renew(self, evidence, *, expires_at):
                renewed = super().renew(evidence, expires_at=expires_at)
                renewed_results.append(renewed)
                clock_state["now"] = expires_at + timedelta(seconds=1)
                return renewed

        gate = DelayedGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        admitted = coordinator.admit_next()
        original_evidence = admitted.admission_evidence
        requested_expiry = original_evidence.expires_at + timedelta(seconds=30)
        clock_state["now"] = original_evidence.expires_at - timedelta(seconds=5)
        coordinator.clock = lambda: clock_state["now"]

        with self.assertRaisesRegex(
            TaskAdmissionError,
            "expired before durable recording",
        ):
            coordinator.renew_reservation(
                original_evidence,
                expires_at=requested_expiry,
            )

        self.assertEqual(len(renewed_results), 1)
        self.assertEqual(gate.released, renewed_results)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, admitted.task_id,
            )
        self.assertFalse(any(
            event.event_type == "task.admission_renewed"
            for event in events
        ))

    def test_invalid_foreign_scope_evaluation_evidence_is_never_released(self):
        self.create_ready_task("admit-foreign-evaluation")

        class ForeignScopeGate(FakeAdmissionGate):
            def evaluate(self, task_record):
                now = datetime.now(timezone.utc)
                return TaskAdmissionEvidence(
                    task_id=TaskId("foreign-task"),
                    workspace_id=WorkspaceId("foreign-workspace"),
                    task_version=task_record.version,
                    policy_decision_ref="policy:foreign",
                    resource_reservation_ref="resource:foreign",
                    evaluated_at=now,
                    expires_at=now + timedelta(minutes=1),
                )

        gate = ForeignScopeGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)

        with self.assertRaisesRegex(TaskAdmissionError, "different or stale Task"):
            coordinator.admit_next()

        self.assertEqual(gate.released, [])
        with self.database.transaction() as unit:
            stored = unit.get_task(TaskId("admit-foreign-evaluation"))
            lease = unit.get_active_task_lease(TaskId("admit-foreign-evaluation"))
        self.assertEqual(stored.task.state, TaskState.READY)
        self.assertIsNone(lease)

    def test_invalid_foreign_scope_renewal_evidence_is_never_released(self):
        self.create_agent("renew-foreign-compatible", ("browser.read",))
        self.create_ready_task("admit-foreign-renewal")

        class ForeignScopeGate(FakeAdmissionGate):
            def renew(self, evidence, *, expires_at):
                now = datetime.now(timezone.utc)
                return TaskAdmissionEvidence(
                    task_id=TaskId("foreign-task"),
                    workspace_id=WorkspaceId("foreign-workspace"),
                    task_version=evidence.task_version,
                    policy_decision_ref=evidence.policy_decision_ref,
                    resource_reservation_ref="foreign-resource-reservation",
                    evaluated_at=now,
                    expires_at=expires_at,
                )

        gate = ForeignScopeGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        admitted = coordinator.admit_next()

        with self.assertRaisesRegex(TaskAdmissionError, "invalid or non-extending"):
            coordinator.renew_reservation(
                admitted.admission_evidence,
                expires_at=admitted.admission_evidence.expires_at + timedelta(minutes=2),
            )

        self.assertEqual(gate.released, [])

    def test_invalid_in_place_renewal_evidence_does_not_release_current_reservation(self):
        self.create_agent("renew-in-place-invalid-compatible", ("browser.read",))
        self.create_ready_task("admit-in-place-invalid-renewal")

        class InvalidInPlaceGate(FakeAdmissionGate):
            def renew(self, evidence, *, expires_at):
                now = datetime.now(timezone.utc)
                return TaskAdmissionEvidence(
                    task_id=evidence.task_id,
                    workspace_id=evidence.workspace_id,
                    task_version=evidence.task_version,
                    policy_decision_ref=evidence.policy_decision_ref,
                    resource_reservation_ref=evidence.resource_reservation_ref,
                    evaluated_at=now,
                    expires_at=expires_at - timedelta(seconds=30),
                )

        gate = InvalidInPlaceGate()
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        admitted = coordinator.admit_next()

        with self.assertRaisesRegex(TaskAdmissionError, "invalid or non-extending"):
            coordinator.renew_reservation(
                admitted.admission_evidence,
                expires_at=admitted.admission_evidence.expires_at + timedelta(minutes=2),
            )

        self.assertEqual(gate.released, [])

    def test_concurrent_in_place_renewals_use_full_evidence_compare_and_append(self):
        self.create_agent("renew-race-compatible", ("browser.read",))
        self.create_ready_task("admit-renew-race")
        initial_coordinator = self.coordinator(FakeAdmissionGate())
        initial_coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        admitted = initial_coordinator.admit_next()
        original = admitted.admission_evidence
        barrier = Barrier(2)

        class ConcurrentInPlaceRenewalGate(FakeAdmissionGate):
            def renew(self, evidence, *, expires_at):
                barrier.wait(timeout=5)
                return TaskAdmissionEvidence(
                    task_id=evidence.task_id,
                    workspace_id=evidence.workspace_id,
                    task_version=evidence.task_version,
                    policy_decision_ref=evidence.policy_decision_ref,
                    resource_reservation_ref=evidence.resource_reservation_ref,
                    evaluated_at=datetime.now(timezone.utc),
                    expires_at=expires_at,
                )

        gate = ConcurrentInPlaceRenewalGate()
        coordinator = self.coordinator(gate)
        renewed_expiry = original.expires_at + timedelta(minutes=2)

        def renew_once():
            try:
                return coordinator.renew_reservation(original, expires_at=renewed_expiry)
            except TaskAdmissionError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(lambda _: renew_once(), range(2)))

        successes = [item for item in outcomes if isinstance(item, TaskAdmissionEvidence)]
        failures = [item for item in outcomes if isinstance(item, TaskAdmissionError)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIn("changed during renewal", str(failures[0]))
        # The gate retained the same reservation reference; loser cleanup must not
        # release the shared reservation established by the winning renewal.
        self.assertEqual(gate.released, [])

        with self.database.transaction() as unit:
            events = unit.events.list_for_task(unit.connection, admitted.task_id)
        renewal_events = [event for event in events if event.event_type == "task.admission_renewed"]
        self.assertEqual(len(renewal_events), 1)
        self.assertEqual(
            renewal_events[0].payload["expires_at"],
            successes[0].expires_at.isoformat(),
        )

    def test_gate_deferral_leaves_durable_task_ready_and_unassigned(self):
        record = self.create_ready_task("admit-deferred")
        gate = FakeAdmissionGate(deny=True)
        coordinator = self.coordinator(gate)
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)

        result = coordinator.admit_next()

        self.assertEqual(result.status, TaskAdmissionStatus.DEFERRED)
        with self.database.transaction() as unit:
            stored = unit.get_task(record.task.contract.task_id)
            lease = unit.get_active_task_lease(record.task.contract.task_id)
        self.assertEqual(stored.task.state, TaskState.READY)
        self.assertIsNone(stored.task.assigned_agent_id)
        self.assertIsNone(lease)
        self.assertEqual(gate.released, [])

    def test_no_capability_compatible_agent_defers_without_mutating_task(self):
        self.create_agent("insufficient", ("browser.read",))
        record = self.create_ready_task(
            "admit-no-agent", capabilities=("browser.read", "browser.click"),
        )
        coordinator = self.coordinator(FakeAdmissionGate())
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)

        result = coordinator.admit_next()

        self.assertEqual(result.status, TaskAdmissionStatus.DEFERRED)
        with self.database.transaction() as unit:
            stored = unit.get_task(record.task.contract.task_id)
        self.assertEqual(stored.task.state, TaskState.READY)
        self.assertIsNone(stored.task.assigned_agent_id)
        self.assertEqual(len(coordinator.admission_gate.released), 1)

    def test_stale_gate_evidence_cannot_assign_a_changed_task(self):
        self.create_agent("compatible", ("browser.read",))
        record = self.create_ready_task("admit-stale")
        def mutate(task_record):
            with self.database.transaction() as unit:
                current = unit.get_task(task_record.task.contract.task_id)
                updated = current.task.with_verification(
                    CriterionVerification("required", VerificationStatus.PENDING)
                )
                unit.update_task(
                    updated,
                    DomainEvent.now(
                        event_type="task.verification_updated",
                        sequence=unit.next_task_event_sequence(task_record.task.contract.task_id),
                        payload={"verification_status": updated.verification_status.value},
                        workspace_id=self.workspace_id,
                        task_id=task_record.task.contract.task_id,
                    ),
                    expected_version=current.version,
                )
        coordinator = self.coordinator(FakeAdmissionGate(mutate=mutate))
        coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)

        result = coordinator.admit_next()

        self.assertEqual(result.status, TaskAdmissionStatus.STALE)
        with self.database.transaction() as unit:
            stored = unit.get_task(record.task.contract.task_id)
        self.assertEqual(stored.task.state, TaskState.READY)
        self.assertIsNone(stored.task.assigned_agent_id)
        self.assertEqual(len(coordinator.admission_gate.released), 1)

    def test_reservation_release_reads_legacy_admission_event_without_evaluated_at(self):
        record = self.create_ready_task("legacy-admission-event")
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
        with self.database.transaction() as unit:
            event = DomainEvent.now(
                event_type="task.admission_accepted",
                sequence=unit.next_task_event_sequence(record.task.contract.task_id),
                payload={
                    "task_version": record.version,
                    "policy_decision_ref": "policy:legacy",
                    "resource_reservation_ref": "resource:legacy",
                    "expires_at": expires_at.isoformat(),
                },
                workspace_id=self.workspace_id,
                task_id=record.task.contract.task_id,
            )
            unit.append_event(event)
        gate = FakeAdmissionGate()
        coordinator = self.coordinator(gate)

        released = coordinator.release_task_reservation(record.task.contract.task_id)

        self.assertTrue(released)
        self.assertEqual(len(gate.released), 1)
        self.assertEqual(gate.released[0].evaluated_at, event.timestamp)

    def test_workspace_refresh_rebuilds_multiple_workflows_with_bounded_capacity(self):
        self.create_ready_task("multi-workflow-one")
        self.create_ready_task(
            "multi-workflow-two",
            workflow_id=WorkflowId("workflow-admission-other"),
        )
        tiny_scheduler = FairTaskScheduler(
            max_queue_size=1,
            aging_interval_seconds=10,
            clock=self.clock,
        )
        coordinator = TaskAdmissionCoordinator(
            self.database,
            tiny_scheduler,
            self.assignment,
            FakeAdmissionGate(),
        )

        refreshed = coordinator.refresh_workspace_ready_tasks(self.workspace_id)

        self.assertEqual(refreshed.ready, 2)
        self.assertEqual(refreshed.enqueued, 1)
        self.assertTrue(refreshed.capacity_reached)
        self.assertEqual(len(tiny_scheduler), 1)

    def test_refresh_is_idempotent_and_queue_capacity_never_mutates_durable_tasks(self):
        first = self.create_ready_task("queue-one")
        second = self.create_ready_task("queue-two")
        tiny_scheduler = FairTaskScheduler(
            max_queue_size=1,
            aging_interval_seconds=10,
            clock=self.clock,
        )
        coordinator = TaskAdmissionCoordinator(
            self.database,
            tiny_scheduler,
            self.assignment,
            FakeAdmissionGate(),
        )
        refreshed = coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        self.assertEqual(refreshed.ready, 2)
        self.assertEqual(refreshed.enqueued, 1)
        self.assertTrue(refreshed.capacity_reached)
        repeated = coordinator.refresh_ready_tasks(self.workspace_id, self.workflow_id)
        self.assertEqual(repeated.enqueued, 0)
        self.assertEqual(repeated.duplicates, 1)
        self.assertTrue(repeated.capacity_reached)
        with self.database.transaction() as unit:
            states = {
                task_id: unit.get_task(task_id).task.state
                for task_id in (first.task.contract.task_id, second.task.contract.task_id)
            }
        self.assertEqual(set(states.values()), {TaskState.READY})


if __name__ == "__main__":
    unittest.main()
