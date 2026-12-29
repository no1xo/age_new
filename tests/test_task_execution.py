"""Focused tests for the explicit Task execution lifecycle service."""
import tempfile
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain.ids import LeaseId
from age_new.domain import (
    AcceptanceCriterion, ConversationId, CriterionVerification, DomainEvent,
    ExecutionSessionId, AttemptId, OperationId, Task, TaskContract, TaskId,
    TaskState, TabId, VerificationStatus, WorkflowId, WorkspaceId,
)
from age_new.persistence import OperationIntent, OperationStatus, OutboxDispatcher, SQLiteDatabase
from age_new.task_assignment import TaskAssignmentService
from age_new.task_execution import (
    TaskExecutionNotAdmissible, TaskExecutionService,
    TaskExecutionUnreconciledOperations,
)
from age_new.task_leases import TaskLeaseManager
from age_new.task_cancellation import TaskCancelled, TaskCancellationRegistry
from age_new.policy_runtime import PolicyPrincipal
from age_new.tool_executor import ToolExecutionContext
from age_new.model_registry import ToolCallProposal
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport


class _ToolExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, proposal, context, *, idempotency_key):
        self.calls.append((proposal, context, idempotency_key))
        return "executed"


class TaskExecutionServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "execution.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc)
        self.workspace_id = WorkspaceId("workspace-execution")
        self.agent_runtime = AgentRuntime(self.database)
        self.agent = self.agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId("tab-execution"),
            ConversationId("conversation-execution"),
        )
        self.task_id = TaskId("task-execution")
        task = Task(
            TaskContract(
                task_id=self.task_id,
                workspace_id=self.workspace_id,
                goal="Complete one bounded execution",
                scope="Task execution lifecycle test",
                acceptance_criteria=(
                    AcceptanceCriterion("verified", "Independent verification passes", ("evidence-ref",)),
                ),
                permissions=("workspace.file.write",),
                deadline=(self.now + timedelta(seconds=2) if self._testMethodName == "test_start_rechecks_deadline_after_writer_lock_wait" else None),
            ),
            workflow_id=WorkflowId("workflow-execution"),
        )
        with self.database.transaction() as unit:
            unit.create_task(
                task,
                DomainEvent.now(
                    event_type="task.created", sequence=1,
                    payload={"state": task.state.value},
                    workspace_id=self.workspace_id, task_id=self.task_id,
                ),
            )
            current = unit.get_task(self.task_id)
            # Anchor the injected clock to the persisted creation timestamp so
            # test setup cannot move Task.updated_at backwards by microseconds.
            self.now = current.task.updated_at
            planned = current.task.transition(TaskState.PLANNED, at=self.now)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit.next_task_event_sequence(self.task_id),
                payload={"state": planned.state.value},
                workspace_id=self.workspace_id, task_id=self.task_id,
            )
            unit.update_task(planned, event, expected_version=current.version)
            current = unit.get_task(self.task_id)
            ready = current.task.transition(TaskState.READY, at=self.now)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit.next_task_event_sequence(self.task_id),
                payload={"state": ready.state.value},
                workspace_id=self.workspace_id, task_id=self.task_id,
            )
            unit.update_task(ready, event, expected_version=current.version)

        assignment = TaskAssignmentService(self.database).assign(
            self.task_id,
            self.agent.agent.contract.agent_id,
            AttemptId("attempt-execution"),
            ExecutionSessionId("session-execution"),
            lease_ttl_seconds=300,
        )
        self.lease_id = assignment.lease.lease.lease_id
        self.fencing_token = assignment.lease.lease.fencing_token
        # TaskAssignmentService owns lease issuance time; the injected execution
        # clock must not precede that validity boundary.
        self.now = assignment.lease.lease.issued_at
        self.tool_executor = _ToolExecutor()
        self.cancellation_registry = TaskCancellationRegistry()
        self.service = TaskExecutionService(
            self.database,
            TaskLeaseManager(self.database),
            self.tool_executor,
            cancellation_registry=self.cancellation_registry,
            clock=lambda: self.now,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @contextmanager
    def advance_clock_after_transaction_lock(self, seconds):
        original = self.database.transaction

        @contextmanager
        def delayed_transaction():
            with original() as unit_of_work:
                self.now += timedelta(seconds=seconds)
                yield unit_of_work

        self.database.transaction = delayed_transaction
        try:
            yield
        finally:
            self.database.transaction = original

    def test_only_one_model_turn_can_be_active_per_task(self):
        self.service._claim_model_turn(self.task_id)
        try:
            with self.assertRaisesRegex(
                TaskExecutionNotAdmissible, "active model turn",
            ):
                self.service._claim_model_turn(self.task_id)
        finally:
            self.service._release_model_turn(self.task_id)

        # A completed turn releases its claim so a later turn can proceed.
        self.service._claim_model_turn(self.task_id)
        self.service._release_model_turn(self.task_id)

    def test_start_rechecks_deadline_after_writer_lock_wait(self):
        with self.advance_clock_after_transaction_lock(3):
            with self.assertRaisesRegex(ValueError, "Task deadline has expired"):
                self.service.start(self.task_id, self.lease_id, self.fencing_token)
        with self.database.transaction() as unit:
            current = unit.get_task(self.task_id)
        self.assertEqual(current.task.state, TaskState.ASSIGNED)

    def test_start_is_fenced_and_idempotent(self):
        first = self.service.start(self.task_id, self.lease_id, self.fencing_token)
        second = self.service.start(self.task_id, self.lease_id, self.fencing_token)
        self.assertEqual(first.task.state, TaskState.RUNNING)
        self.assertEqual(second.task.state, TaskState.RUNNING)
        self.assertEqual(first.version, second.version)

    def test_stale_fencing_token_cannot_start_task(self):
        with self.assertRaises(ValueError):
            self.service.start(self.task_id, self.lease_id, self.fencing_token + 1)

    def test_task_execution_binding_rejects_context_from_another_lease(self):
        self.service.start(self.task_id, self.lease_id, self.fencing_token)
        binding = self.service.bind(self.task_id, self.lease_id, self.fencing_token)
        wrong_context = ToolExecutionContext(
            principal=PolicyPrincipal(
                principal_id="wrong-lease-principal",
                workspace_id=str(self.workspace_id),
                capabilities=frozenset({"workspace.file.write"}),
                resource_scopes=frozenset(),
            ),
            task_lease_id=LeaseId.new(),
            task_fencing_token=self.fencing_token,
        )
        proposal = ToolCallProposal(
            "wrong-lease-call", "workspace_file_write_v1", '{"path":"x","content":"y"}',
        )
        with self.assertRaisesRegex(TaskExecutionNotAdmissible, "bound Task lease"):
            binding.execute_tool(proposal, wrong_context, "wrong-lease-idempotency")
        with self.assertRaises(FrozenInstanceError):
            binding.lease_id = LeaseId.new()
        self.assertEqual(self.tool_executor.calls, [])

    def test_task_cancellation_binding_stops_tool_before_executor_invocation(self):
        self.service.start(self.task_id, self.lease_id, self.fencing_token)
        token = self.cancellation_registry.register(self.task_id)
        binding = self.service.bind(
            self.task_id, self.lease_id, self.fencing_token,
            cancellation_token=token,
        )
        context = ToolExecutionContext(
            principal=PolicyPrincipal(
                principal_id="cancelled-task-principal",
                workspace_id=str(self.workspace_id),
                capabilities=frozenset({"workspace.file.write"}),
                resource_scopes=frozenset(),
            ),
            task_lease_id=self.lease_id,
            task_fencing_token=self.fencing_token,
        )
        proposal = ToolCallProposal(
            "cancelled-task-call", "workspace_file_write_v1",
            '{"path":"x","content":"y"}',
        )
        self.assertTrue(self.cancellation_registry.cancel(
            self.task_id, reason="task_state_cancelled",
        ))
        with self.assertRaisesRegex(TaskCancelled, "task_state_cancelled"):
            binding.execute_tool(proposal, context, "cancelled-task-idempotency")
        self.assertEqual(self.tool_executor.calls, [])
        self.assertTrue(self.cancellation_registry.unregister(self.task_id, token))

    def test_completion_requires_independent_mandatory_verification(self):
        self.service.start(self.task_id, self.lease_id, self.fencing_token)
        with self.assertRaises(TaskExecutionNotAdmissible):
            self.service.complete(self.task_id, self.lease_id, self.fencing_token, ())
        with self.database.transaction() as unit:
            current = unit.get_task(self.task_id)
        self.assertEqual(current.task.state, TaskState.RUNNING)

    def test_completion_blocks_prepared_and_unknown_side_effects(self):
        self.service.start(self.task_id, self.lease_id, self.fencing_token)
        intent = OperationIntent(
            operation_id=OperationId("operation-unresolved-task-completion"),
            task_id=self.task_id,
            attempt_id=AttemptId("attempt-execution"),
            idempotency_key="unresolved-task-completion-v1",
            operation_type="workspace.write",
            request_hash="a" * 64,
            created_at=self.now,
        )
        with self.database.transaction() as unit:
            prepared_event = DomainEvent.now(
                event_type="operation.prepared",
                sequence=unit.next_task_event_sequence(self.task_id),
                payload={"operation_id": str(intent.operation_id)},
                workspace_id=self.workspace_id,
                task_id=self.task_id,
                agent_id=self.agent.agent.contract.agent_id,
                execution_session_id=ExecutionSessionId("session-execution"),
            )
            unit.prepare_operation(
                intent, prepared_event,
                lease_id=self.lease_id,
                fencing_token=self.fencing_token,
                lease_now=self.now,
            )
        verification = CriterionVerification(
            "verified",
            VerificationStatus.PASSED,
            ("artifact:sha256:abc",),
            "independent-verifier",
            self.now,
        )
        with self.assertRaisesRegex(TaskExecutionUnreconciledOperations, "require reconciliation"):
            self.service.complete(
                self.task_id, self.lease_id, self.fencing_token, (verification,),
            )

        with self.database.transaction() as unit:
            unknown_event = DomainEvent.now(
                event_type="operation.outcome_unknown",
                sequence=unit.next_task_event_sequence(self.task_id),
                payload={"operation_id": str(intent.operation_id)},
                workspace_id=self.workspace_id,
                task_id=self.task_id,
                agent_id=self.agent.agent.contract.agent_id,
                execution_session_id=ExecutionSessionId("session-execution"),
            )
            unit.complete_operation(
                intent.operation_id,
                OperationStatus.OUTCOME_UNKNOWN,
                unknown_event,
                error_code="acknowledgement_lost",
                lease_id=self.lease_id,
                fencing_token=self.fencing_token,
                lease_now=self.now,
            )
        with self.assertRaisesRegex(TaskExecutionUnreconciledOperations, "require reconciliation"):
            self.service.complete(
                self.task_id, self.lease_id, self.fencing_token, (verification,),
            )
        with self.database.transaction() as unit:
            current = unit.get_task(self.task_id)
            operation = unit.get_operation(intent.operation_id)
        self.assertEqual(current.task.state, TaskState.RUNNING)
        self.assertEqual(operation.status, OperationStatus.OUTCOME_UNKNOWN)

    def test_completion_commits_terminal_state_and_supervisor_outbox(self):
        self.service.start(self.task_id, self.lease_id, self.fencing_token)
        verification = CriterionVerification(
            "verified",
            VerificationStatus.PASSED,
            ("artifact:sha256:abc",),
            "independent-verifier",
            self.now,
        )
        completed = self.service.complete(
            self.task_id, self.lease_id, self.fencing_token, (verification,),
        )
        self.assertEqual(completed.task.state, TaskState.SUCCEEDED)
        self.assertTrue(completed.task.side_effects_reconciled)

        supervisor = TaskSupervisor(self.database)
        transport = TaskSupervisorTransport(supervisor)
        dispatcher = OutboxDispatcher(
            self.database, transport, worker_id="task-execution-test",
        )
        delivery = dispatcher.dispatch_once()
        self.assertGreaterEqual(delivery.delivered, 1)
        with self.database.transaction() as unit:
            lease = unit.get_task_lease(self.lease_id)
            final_agent = unit.get_agent(self.agent.agent.contract.agent_id)
            terminal = next(
                event for event in unit.events.list_for_task(unit.connection, self.task_id)
                if event.event_type == "task.state_changed"
                and event.payload.get("state") == TaskState.SUCCEEDED.value
            )
            decision = unit.get_supervisor_decision(terminal.event_id)
        self.assertEqual(lease.lease.status.value, "revoked")
        self.assertEqual(final_agent.agent.state.value, "dormant")
        self.assertEqual(decision.decision.action.value, "terminal")


if __name__ == "__main__":
    unittest.main()
