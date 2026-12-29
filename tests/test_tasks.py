import unittest
from datetime import datetime, timezone

from age_new.domain import (
    AcceptanceCriterion,
    AgentId,
    CriterionVerification,
    Task,
    TaskContract,
    TaskId,
    TaskPriority,
    TaskState,
    VerificationStatus,
    WorkspaceId,
)


def make_task():
    contract = TaskContract(
        TaskId.new(),
        WorkspaceId.new(),
        "Implement bounded domain contract",
        "Domain models and validation only",
        (
            AcceptanceCriterion(
                "criterion-1", "Valid task model", ("unit_test",)
            ),
            AcceptanceCriterion(
                "criterion-2", "Correct state transitions", ("unit_test",)
            ),
        ),
        non_goals=("Persistence", "Runtime orchestration"),
        permissions=("repository:read",),
        resource_budget={"test_runtime_seconds": 30},
    )
    return Task(contract=contract)


class TaskContractTests(unittest.TestCase):
    def test_task_state_transition_must_follow_normative_graph(self):
        task = (
            make_task()
            .transition(TaskState.PLANNED)
            .transition(TaskState.READY)
            .transition(TaskState.QUEUED)
            .transition(TaskState.ASSIGNED)
            .transition(TaskState.RUNNING)
        )
        with self.assertRaises(ValueError):
            task.transition(TaskState.CREATED)

    def test_succeeded_requires_all_mandatory_criteria_and_reconciliation(self):
        task = (
            make_task()
            .transition(TaskState.PLANNED)
            .transition(TaskState.READY)
            .transition(TaskState.QUEUED)
            .transition(TaskState.ASSIGNED)
            .transition(TaskState.RUNNING)
        )
        checked_at = datetime.now(timezone.utc)
        task = task.with_verification(
            CriterionVerification(
                "criterion-1",
                VerificationStatus.PASSED,
                ("artifact:sha256:1",),
                "independent-test-runner",
                checked_at,
            )
        )
        self.assertNotEqual(task.verification_status, VerificationStatus.PASSED)
        with self.assertRaises(ValueError):
            task.transition(TaskState.SUCCEEDED)

        task = task.with_verification(
            CriterionVerification(
                "criterion-2",
                VerificationStatus.PASSED,
                ("test-run:42",),
                "independent-test-runner",
                checked_at,
            )
        )
        self.assertEqual(task.verification_status, VerificationStatus.PASSED)
        with self.assertRaises(ValueError):
            task.transition(TaskState.SUCCEEDED)

        completed = task.reconcile_side_effects().transition(TaskState.SUCCEEDED)
        self.assertEqual(completed.state, TaskState.SUCCEEDED)

    def test_not_run_never_aggregates_to_passed(self):
        task = make_task().with_verification(
            CriterionVerification(
                "criterion-1",
                VerificationStatus.NOT_RUN,
                reason="environment unavailable",
            )
        )
        self.assertEqual(task.verification_status, VerificationStatus.NOT_RUN)
        task = task.with_verification(
            CriterionVerification(
                "criterion-2",
                VerificationStatus.PASSED,
                ("test:2",),
                "verifier",
                datetime.now(timezone.utc),
            )
        )
        self.assertEqual(task.verification_status, VerificationStatus.NOT_RUN)

    def test_assigned_agent_cannot_self_certify(self):
        task = (
            make_task()
            .transition(TaskState.PLANNED)
            .transition(TaskState.READY)
            .transition(TaskState.QUEUED)
            .transition(TaskState.ASSIGNED)
        )
        task = Task(
            contract=task.contract,
            state=task.state,
            assigned_agent_id=AgentId("agent-1"),
        )
        with self.assertRaises(ValueError):
            task.with_verification(
                CriterionVerification(
                    "criterion-1",
                    VerificationStatus.PASSED,
                    ("test:1",),
                    "agent-1",
                    datetime.now(timezone.utc),
                )
            )

    def test_task_cannot_be_constructed_as_succeeded_without_proof(self):
        with self.assertRaises(ValueError):
            Task(contract=make_task().contract, state=TaskState.SUCCEEDED)

    def test_terminal_task_cannot_be_reopened(self):
        task = make_task().transition(TaskState.CANCELLED)
        with self.assertRaises(ValueError):
            task.transition(TaskState.READY)

    def test_failed_and_inconclusive_verification_never_pass(self):
        task = make_task().with_verification(
            CriterionVerification(
                "criterion-1",
                VerificationStatus.INCONCLUSIVE,
                reason="evidence incomplete",
            )
        )
        self.assertEqual(
            task.verification_status, VerificationStatus.INCONCLUSIVE
        )
        task = task.with_verification(
            CriterionVerification(
                "criterion-2",
                VerificationStatus.FAILED,
                reason="assertion failed",
            )
        )
        self.assertEqual(task.verification_status, VerificationStatus.FAILED)

    def test_optional_criterion_does_not_block_aggregate_pass(self):
        contract = TaskContract(
            TaskId.new(),
            WorkspaceId.new(),
            "goal",
            "scope",
            (
                AcceptanceCriterion("required", "Required", ("test",)),
                AcceptanceCriterion(
                    "optional", "Optional", ("inspection",), mandatory=False
                ),
            ),
        )
        task = Task(contract=contract).with_verification(
            CriterionVerification(
                "required",
                VerificationStatus.PASSED,
                ("test:1",),
                "verifier",
                datetime.now(timezone.utc),
            )
        )
        self.assertEqual(task.verification_status, VerificationStatus.PASSED)

    def test_terminal_task_rejects_late_verification_and_mutation(self):
        task = make_task().transition(TaskState.CANCELLED)
        with self.assertRaises(ValueError):
            task.with_verification(
                CriterionVerification(
                    "criterion-1",
                    VerificationStatus.NOT_RUN,
                    reason="cancelled",
                )
            )
        with self.assertRaises(ValueError):
            task.reconcile_side_effects()

    def test_duplicate_criteria_and_negative_budget_are_rejected(self):
        with self.assertRaises(ValueError):
            TaskContract(
                TaskId.new(),
                WorkspaceId.new(),
                "goal",
                "scope",
                (
                    AcceptanceCriterion("x", "one", ("test",)),
                    AcceptanceCriterion("x", "two", ("test",)),
                ),
            )
        with self.assertRaises(ValueError):
            TaskContract(
                TaskId.new(),
                WorkspaceId.new(),
                "goal",
                "scope",
                (AcceptanceCriterion("x", "one", ("test",)),),
                resource_budget={"tokens": -1},
            )


    def test_task_priority_and_required_capabilities_are_typed_and_validated(self):
        contract = TaskContract(
            TaskId.new(), WorkspaceId.new(), "goal", "scope",
            (AcceptanceCriterion("required", "Required", ("test",)),),
            required_capabilities=("browser.read", "browser.click"),
            priority=TaskPriority.HIGH,
        )
        self.assertEqual(contract.priority, TaskPriority.HIGH)
        self.assertEqual(
            contract.required_capabilities, ("browser.read", "browser.click"),
        )
        with self.assertRaises(ValueError):
            TaskContract(
                TaskId.new(), WorkspaceId.new(), "goal", "scope",
                (AcceptanceCriterion("required", "Required", ("test",)),),
                required_capabilities=("browser.read", "browser.read"),
            )
        with self.assertRaises(ValueError):
            TaskContract(
                TaskId.new(), WorkspaceId.new(), "goal", "scope",
                (AcceptanceCriterion("required", "Required", ("test",)),),
                required_capabilities=(" ",),
            )
        with self.assertRaises(TypeError):
            TaskContract(
                TaskId.new(), WorkspaceId.new(), "goal", "scope",
                (AcceptanceCriterion("required", "Required", ("test",)),),
                priority="critical",
            )


if __name__ == "__main__":
    unittest.main()
