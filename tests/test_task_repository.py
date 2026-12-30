import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from age_new.domain import (
    AcceptanceCriterion,
    CriterionVerification,
    DomainEvent,
    Task,
    TaskContract,
    TaskId,
    TaskPriority,
    TaskState,
    VerificationStatus,
    WorkspaceId,
)
from age_new.persistence import ConcurrencyConflict, SQLiteDatabase


class DurableTaskRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "tasks.sqlite3")
        self.database.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_task(self):
        contract = TaskContract(
            task_id=TaskId.new(),
            workspace_id=WorkspaceId.new(),
            goal="Persist task state safely",
            scope="Task repository",
            acceptance_criteria=(
                AcceptanceCriterion("required", "Round-trip task state", ("unit_test",)),
            ),
            non_goals=("Workflow scheduler",),
            permissions=("repository:write",),
            deadline=datetime(2027, 1, 1, tzinfo=timezone.utc),
            resource_budget={"runtime_seconds": 60},
            required_capabilities=("browser.read", "browser.click"),
            priority=TaskPriority.CRITICAL,
            created_by_principal_id="repository-test-principal",
        )
        return Task(contract=contract)

    @staticmethod
    def make_event(task, event_type="task.state_changed", sequence=1):
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence,
            payload={"state": task.state.value},
            task_id=task.contract.task_id,
            workspace_id=task.contract.workspace_id,
        )

    def read_task(self, task_id):
        with self.database.transaction() as unit_of_work:
            return unit_of_work.get_task(task_id)

    def test_create_and_round_trip_task_contract_and_identity(self):
        task = self.make_task()
        event = self.make_event(task, "task.created")
        with self.database.transaction() as unit_of_work:
            created = unit_of_work.create_task(
                task, event, outbox_destinations=("audit-transport",)
            )
        stored = self.read_task(task.contract.task_id)
        self.assertEqual(created.version, 1)
        self.assertEqual(stored.version, 1)
        self.assertEqual(stored.task, task)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task.contract.task_id
            )
            pending = unit_of_work.outbox.list_pending(unit_of_work.connection)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(pending), 1)


    def test_legacy_contract_json_defaults_new_admission_fields(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
            row = unit_of_work.connection.execute(
                "SELECT contract_json FROM tasks WHERE task_id = ?",
                (str(task.contract.task_id),),
            ).fetchone()
            import json
            payload = json.loads(row["contract_json"])
            payload.pop("required_capabilities")
            payload.pop("priority")
            payload.pop("created_by_principal_id")
            unit_of_work.connection.execute(
                "UPDATE tasks SET contract_json = ? WHERE task_id = ?",
                (json.dumps(payload), str(task.contract.task_id)),
            )
        restored = self.read_task(task.contract.task_id).task.contract
        self.assertEqual(restored.required_capabilities, ())
        self.assertEqual(restored.priority, TaskPriority.NORMAL)
        self.assertIsNone(restored.created_by_principal_id)


    def test_task_update_event_and_outbox_share_one_transaction(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
        updated = task.transition(TaskState.PLANNED)
        event = self.make_event(updated, "task.planned", sequence=2)
        with self.database.transaction() as unit_of_work:
            result = unit_of_work.update_task(
                updated,
                event,
                expected_version=1,
                outbox_destinations=("task-events",),
            )
        stored = self.read_task(task.contract.task_id)
        self.assertEqual(result.version, 2)
        self.assertEqual(stored.version, 2)
        self.assertEqual(stored.task.state, TaskState.PLANNED)
        with self.database.transaction() as unit_of_work:
            self.assertEqual(
                len(unit_of_work.events.list_for_task(unit_of_work.connection, task.contract.task_id)),
                2,
            )
            self.assertEqual(len(unit_of_work.outbox.list_pending(unit_of_work.connection)), 1)

    def test_duplicate_or_failed_event_rolls_back_task_creation(self):
        task = self.make_task()
        event = self.make_event(task, "task.created")
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(event)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.create_task(task, replace(event, sequence=2))
        self.assertIsNone(self.read_task(task.contract.task_id))

    def test_duplicate_update_event_rolls_back_task_state(self):
        task = self.make_task()
        original_event = self.make_event(task, "task.created")
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, original_event)
        planned = task.transition(TaskState.PLANNED)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_task(
                    planned, replace(original_event, sequence=2), expected_version=1
                )
        stored = self.read_task(task.contract.task_id)
        self.assertEqual(stored.version, 1)
        self.assertEqual(stored.task.state, TaskState.CREATED)

    def test_invalid_outbox_destination_rolls_back_task_and_event(self):
        task = self.make_task()
        event = self.make_event(task, "task.created")
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.create_task(task, event, outbox_destinations=("",))
        self.assertIsNone(self.read_task(task.contract.task_id))
        with self.database.transaction() as unit_of_work:
            self.assertIsNone(unit_of_work.events.get(unit_of_work.connection, event.event_id))

    def test_task_event_scope_must_match_task_contract(self):
        task = self.make_task()
        wrong_event = DomainEvent.now(
            event_type="task.created",
            sequence=1,
            payload={},
            task_id=task.contract.task_id,
            workspace_id=WorkspaceId.new(),
        )
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.create_task(task, wrong_event)
        self.assertIsNone(self.read_task(task.contract.task_id))

    def test_stale_version_is_rejected_without_appending_event(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
        planned = task.transition(TaskState.PLANNED)
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_task(
                planned, self.make_event(planned, "task.planned", 2), expected_version=1
            )
        ready = planned.transition(TaskState.READY)
        with self.assertRaises(ConcurrencyConflict):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_task(
                    ready, self.make_event(ready, "task.ready", 3), expected_version=1
                )
        stored = self.read_task(task.contract.task_id)
        self.assertEqual(stored.version, 2)
        self.assertEqual(stored.task.state, TaskState.PLANNED)
        with self.database.transaction() as unit_of_work:
            self.assertEqual(
                len(unit_of_work.events.list_for_task(unit_of_work.connection, task.contract.task_id)),
                2,
            )

    def test_invalid_state_jump_is_rejected_by_durable_owner(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
        invalid = replace(task, state=TaskState.RUNNING)
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_task(
                    invalid, self.make_event(invalid, "task.running", 2), expected_version=1
                )
        self.assertEqual(self.read_task(task.contract.task_id).task.state, TaskState.CREATED)

    def test_task_creator_principal_round_trips_and_is_immutable(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
        restored = self.read_task(task.contract.task_id).task
        self.assertEqual(
            restored.contract.created_by_principal_id,
            "repository-test-principal",
        )
        changed = replace(
            task,
            contract=replace(task.contract, created_by_principal_id="other-principal"),
        )
        with self.assertRaisesRegex(ValueError, "contract"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_task(
                    changed, self.make_event(changed, "task.changed"), expected_version=1,
                )

    def test_task_contract_cannot_be_rewritten_after_creation(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
        changed_contract = replace(task.contract, scope="rewritten scope")
        changed_task = replace(task, contract=changed_contract)
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_task(
                    changed_task,
                    self.make_event(changed_task, "task.changed"),
                    expected_version=1,
                )

    def test_verification_records_round_trip(self):
        task = self.make_task()
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.make_event(task, "task.created"))
        verified = task.with_verification(
            CriterionVerification(
                "required",
                VerificationStatus.PASSED,
                ("test-run:17",),
                "independent-verifier",
                datetime.now(timezone.utc),
            )
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_task(
                verified,
                self.make_event(verified, "task.verified", 2),
                expected_version=1,
            )
        restored = self.read_task(task.contract.task_id).task
        self.assertEqual(restored.verifications, verified.verifications)
        self.assertEqual(restored.verification_status, VerificationStatus.PASSED)

    def test_new_task_must_start_in_created_state(self):
        task = self.make_task().transition(TaskState.PLANNED)
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.create_task(task, self.make_event(task, "task.created"))


if __name__ == "__main__":
    unittest.main()
