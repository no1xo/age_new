import hashlib
import sqlite3
import tempfile
import unittest
from uuid import uuid4
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from age_new.artifacts import ArtifactRef
from age_new.domain import (
    AcceptanceCriterion,
    AttemptId,
    CheckpointId,
    DomainEvent,
    OperationId,
    Task,
    TaskContract,
    TaskId,
    TaskState,
    WorkspaceId,
)
from age_new.persistence import (
    Checkpoint,
    CheckpointIntegrityError,
    CheckpointStore,
    IdempotencyConflict,
    OperationIntent,
    OperationJournal,
    OperationStateConflict,
    OperationStatus,
    SQLiteDatabase,
)


class DurableRecoveryRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "recovery.sqlite3")
        self.database.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_task(self):
        return Task(
            contract=TaskContract(
                task_id=TaskId.new(),
                workspace_id=WorkspaceId.new(),
                goal="Persist recovery evidence",
                scope="Checkpoint and operation journal",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Recovery records round-trip", ("unit_test",)),
                ),
            ),
            attempt_id=AttemptId.new(),
        )

    @staticmethod
    def event_for(task, event_type, sequence):
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence,
            payload={"state": task.state.value},
            task_id=task.contract.task_id,
            workspace_id=task.contract.workspace_id,
        )

    def create_task(self, task):
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.event_for(task, "task.created", 1))
        return task, 1

    def advance_to_checkpointing(self, task):
        task, version = self.create_task(task)
        states = (
            TaskState.PLANNED,
            TaskState.READY,
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.RUNNING,
            TaskState.CHECKPOINTING,
        )
        for state in states:
            task = task.transition(state)
            with self.database.transaction() as unit_of_work:
                record = unit_of_work.update_task(
                    task,
                    self.event_for(task, f"task.{state.value.lower()}", version + 1),
                    expected_version=version,
                )
            version = record.version
        return task, version

    def read_task(self, task_id):
        with self.database.transaction() as unit_of_work:
            return unit_of_work.get_task(task_id)

    def make_checkpoint(self, task, sequence=1, event_sequence=None):
        return Checkpoint(
            checkpoint_id=CheckpointId.new(),
            task_id=task.contract.task_id,
            attempt_id=task.attempt_id,
            sequence=sequence,
            state={"cursor": 12, "nested": {"step": "compile", "done": False}},
            artifact_refs=("artifact:sha256:abc123",),
            event_sequence=event_sequence,
        )

    def make_intent(self, task, *, key="op-key-1", request="request-v1"):
        return OperationIntent(
            operation_id=OperationId.new(),
            task_id=task.contract.task_id,
            attempt_id=task.attempt_id,
            idempotency_key=key,
            operation_type="browser.submit",
            request_hash=hashlib.sha256(request.encode()).hexdigest(),
        )

    def test_checkpoint_and_operation_writes_require_a_transaction(self):
        task = self.make_task()
        checkpoint = self.make_checkpoint(task)
        intent = self.make_intent(task)
        connection = self.database._connect()
        try:
            with self.assertRaises(RuntimeError):
                CheckpointStore().save(connection, checkpoint)
            with self.assertRaises(RuntimeError):
                OperationJournal().prepare(connection, intent)
        finally:
            connection.close()

    def test_checkpoint_round_trip_and_task_reference_are_atomic(self):
        task, version = self.advance_to_checkpointing(self.make_task())
        checkpoint = self.make_checkpoint(task, event_sequence=version + 1)
        task_with_ref = replace(
            task,
            checkpoint_ref=str(checkpoint.checkpoint_id),
            updated_at=datetime.now(timezone.utc),
        )
        with self.database.transaction() as unit_of_work:
            saved = unit_of_work.save_checkpoint(
                checkpoint,
                task_with_ref,
                self.event_for(task_with_ref, "task.checkpointed", version + 1),
                expected_version=version,
            )
        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.get_checkpoint(checkpoint.checkpoint_id)
            latest = unit_of_work.latest_checkpoint(task.contract.task_id)
        self.assertEqual(saved.version, version + 1)
        self.assertEqual(restored, checkpoint)
        self.assertEqual(restored.event_sequence, version + 1)
        self.assertEqual(latest, checkpoint)
        self.assertEqual(
            self.read_task(task.contract.task_id).task.checkpoint_ref,
            str(checkpoint.checkpoint_id),
        )

    def test_checkpoint_duplicate_sequence_rolls_back_task_update(self):
        task, version = self.advance_to_checkpointing(self.make_task())
        first = self.make_checkpoint(task, sequence=1, event_sequence=version + 1)
        first_task = replace(task, checkpoint_ref=str(first.checkpoint_id), updated_at=datetime.now(timezone.utc))
        with self.database.transaction() as unit_of_work:
            first_record = unit_of_work.save_checkpoint(
                first, first_task, self.event_for(first_task, "task.checkpointed", version + 1),
                expected_version=version,
            )
        second = self.make_checkpoint(task, sequence=1, event_sequence=first_record.version + 1)
        second_task = replace(first_task, checkpoint_ref=str(second.checkpoint_id), updated_at=datetime.now(timezone.utc))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.save_checkpoint(
                    second, second_task,
                    self.event_for(second_task, "task.checkpointed", first_record.version + 1),
                    expected_version=first_record.version,
                )
        stored = self.read_task(task.contract.task_id)
        self.assertEqual(stored.version, first_record.version)
        self.assertEqual(stored.task.checkpoint_ref, str(first.checkpoint_id))

    def test_checkpoint_checksum_detects_corruption(self):
        task, version = self.advance_to_checkpointing(self.make_task())
        checkpoint = self.make_checkpoint(task, event_sequence=version + 1)
        task_with_ref = replace(task, checkpoint_ref=str(checkpoint.checkpoint_id), updated_at=datetime.now(timezone.utc))
        with self.database.transaction() as unit_of_work:
            unit_of_work.save_checkpoint(
                checkpoint, task_with_ref,
                self.event_for(task_with_ref, "task.checkpointed", version + 1),
                expected_version=version,
            )
        connection = self.database._connect()
        try:
            connection.execute("DROP TRIGGER checkpoints_append_only_update")
            connection.execute(
                "UPDATE checkpoints SET state_json = '{}' WHERE checkpoint_id = ?",
                (str(checkpoint.checkpoint_id),),
            )
        finally:
            connection.close()
        with self.assertRaises(CheckpointIntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.get_checkpoint(checkpoint.checkpoint_id)

    def test_operation_prepare_is_idempotent_for_same_request(self):
        task, _ = self.create_task(self.make_task())
        first_intent = self.make_intent(task)
        with self.database.transaction() as unit_of_work:
            first, created = unit_of_work.prepare_operation(
                first_intent, self.event_for(task, "operation.prepared", 2)
            )
        duplicate_intent = self.make_intent(task)
        with self.database.transaction() as unit_of_work:
            duplicate, created_again = unit_of_work.prepare_operation(
                duplicate_intent, self.event_for(task, "operation.prepared", 3)
            )
            unresolved = unit_of_work.list_unresolved_operations(task_id=task.contract.task_id)
            events = unit_of_work.events.list_for_task(unit_of_work.connection, task.contract.task_id)
        self.assertTrue(created)
        self.assertEqual(first.last_event_sequence, 2)
        self.assertFalse(created_again)
        self.assertEqual(duplicate.operation_id, first.operation_id)
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(len(events), 2)

    def test_policy_decision_reference_round_trips_and_is_bound_to_operation_intent(self):
        task, _ = self.create_task(self.make_task())
        decision_ref = "d" * 64
        intent = replace(self.make_intent(task), policy_decision_ref=decision_ref)
        with self.database.transaction() as unit_of_work:
            created, was_created = unit_of_work.prepare_operation(
                intent, self.event_for(task, "operation.prepared", 2),
            )
        self.assertTrue(was_created)
        self.assertEqual(created.policy_decision_ref, decision_ref)

        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.get_operation(intent.operation_id)
        self.assertEqual(restored.policy_decision_ref, decision_ref)

        duplicate = replace(intent, operation_id=OperationId.new())
        with self.database.transaction() as unit_of_work:
            existing, was_created_again = unit_of_work.prepare_operation(
                duplicate, self.event_for(task, "operation.prepared", 3),
            )
        self.assertFalse(was_created_again)
        self.assertEqual(existing.operation_id, intent.operation_id)
        self.assertEqual(existing.policy_decision_ref, decision_ref)

        conflicting = replace(
            intent, operation_id=OperationId.new(), policy_decision_ref="e" * 64,
        )
        with self.assertRaises(IdempotencyConflict):
            with self.database.transaction() as unit_of_work:
                unit_of_work.prepare_operation(
                    conflicting, self.event_for(task, "operation.prepared", 4),
                )

    def test_idempotency_key_reuse_with_different_request_is_rejected(self):
        task, _ = self.create_task(self.make_task())
        with self.database.transaction() as unit_of_work:
            unit_of_work.prepare_operation(
                self.make_intent(task), self.event_for(task, "operation.prepared", 2)
            )
        with self.assertRaises(IdempotencyConflict):
            with self.database.transaction() as unit_of_work:
                unit_of_work.prepare_operation(
                    self.make_intent(task, request="different-request"),
                    self.event_for(task, "operation.prepared", 3),
                )

    def test_idempotency_key_reuse_across_attempts_returns_original_operation(self):
        task, _ = self.create_task(self.make_task())
        original_intent = self.make_intent(task)
        with self.database.transaction() as unit_of_work:
            original, created = unit_of_work.prepare_operation(
                original_intent, self.event_for(task, "operation.prepared", 2)
            )
        self.assertTrue(created)
        reassigned = replace(
            task,
            attempt_id=AttemptId.new(),
            updated_at=datetime.now(timezone.utc),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_task(
                reassigned,
                self.event_for(reassigned, "task.attempt_reassigned", 3),
                expected_version=1,
            )
        retry_intent = replace(
            original_intent,
            operation_id=OperationId.new(),
            attempt_id=reassigned.attempt_id,
        )
        with self.database.transaction() as unit_of_work:
            existing, created_again = unit_of_work.prepare_operation(
                retry_intent, self.event_for(reassigned, "operation.prepared", 4)
            )
        self.assertFalse(created_again)
        self.assertEqual(existing.operation_id, original.operation_id)
        self.assertEqual(existing.attempt_id, original_intent.attempt_id)

    def test_new_operation_must_belong_to_active_task_attempt(self):
        task, _ = self.create_task(self.make_task())
        wrong_attempt_intent = replace(self.make_intent(task), attempt_id=AttemptId.new())
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.prepare_operation(
                    wrong_attempt_intent,
                    self.event_for(task, "operation.prepared", 2),
                )
        with self.database.transaction() as unit_of_work:
            self.assertEqual(unit_of_work.list_unresolved_operations(), ())

    def test_unknown_operation_outcome_can_be_reconciled_without_retry(self):
        task, _ = self.create_task(self.make_task())
        intent = self.make_intent(task)
        with self.database.transaction() as unit_of_work:
            operation, created = unit_of_work.prepare_operation(
                intent, self.event_for(task, "operation.prepared", 2)
            )
        self.assertTrue(created)
        with self.database.transaction() as unit_of_work:
            unknown, changed = unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.OUTCOME_UNKNOWN,
                self.event_for(task, "operation.outcome_unknown", 3),
                error_code="remote_session_lost",
            )
        self.assertTrue(changed)
        self.assertEqual(unknown.status, OperationStatus.OUTCOME_UNKNOWN)
        with self.database.transaction() as unit_of_work:
            duplicate, created_again = unit_of_work.prepare_operation(
                self.make_intent(task), self.event_for(task, "operation.prepared", 4)
            )
        self.assertFalse(created_again)
        self.assertEqual(duplicate.status, OperationStatus.OUTCOME_UNKNOWN)
        with self.database.transaction() as unit_of_work:
            resolved, changed = unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                self.event_for(task, "operation.reconciled", 4),
                result_ref="receipt:verified-1",
            )
        self.assertTrue(changed)
        self.assertEqual(resolved.status, OperationStatus.SUCCEEDED)
        with self.database.transaction() as unit_of_work:
            self.assertEqual(unit_of_work.list_unresolved_operations(), ())

    def test_operation_completion_is_idempotent_and_terminal(self):
        task, _ = self.create_task(self.make_task())
        with self.database.transaction() as unit_of_work:
            operation, _ = unit_of_work.prepare_operation(
                self.make_intent(task), self.event_for(task, "operation.prepared", 2)
            )
        with self.database.transaction() as unit_of_work:
            _, changed = unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                self.event_for(task, "operation.succeeded", 3),
                result_ref="receipt:1",
            )
        self.assertTrue(changed)
        with self.database.transaction() as unit_of_work:
            _, changed_again = unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                self.event_for(task, "operation.succeeded", 4),
                result_ref="receipt:1",
            )
        self.assertFalse(changed_again)
        with self.assertRaises(OperationStateConflict):
            with self.database.transaction() as unit_of_work:
                unit_of_work.complete_operation(
                    operation.operation_id,
                    OperationStatus.FAILED,
                    self.event_for(task, "operation.failed", 5),
                    error_code="late_failure",
                )

    def test_operation_state_update_and_event_roll_back_together(self):
        task, _ = self.create_task(self.make_task())
        prepared_event = self.event_for(task, "operation.prepared", 2)
        with self.database.transaction() as unit_of_work:
            operation, _ = unit_of_work.prepare_operation(
                self.make_intent(task), prepared_event
            )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.complete_operation(
                    operation.operation_id,
                    OperationStatus.SUCCEEDED,
                    replace(prepared_event, sequence=3),
                    result_ref="receipt:1",
                )
        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.get_operation(operation.operation_id)
        self.assertEqual(restored.status, OperationStatus.PREPARED)

    def test_checkpoint_sha256_refs_are_cataloged_with_task_scope(self):
        task, version = self.advance_to_checkpointing(self.make_task())
        artifact_bytes = b"checkpoint artifact bytes"
        artifact_ref = ArtifactRef(hashlib.sha256(artifact_bytes).hexdigest(), len(artifact_bytes))
        checkpoint = replace(
            self.make_checkpoint(task, event_sequence=version + 1),
            artifact_refs=(artifact_ref.uri,),
        )
        task_with_ref = replace(
            task, checkpoint_ref=str(checkpoint.checkpoint_id),
            updated_at=datetime.now(timezone.utc),
        )
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection, artifact_ref,
                media_type="application/octet-stream", retention_class="test",
            )
            unit.save_checkpoint(
                checkpoint, task_with_ref,
                self.event_for(task_with_ref, "task.checkpointed", version + 1),
                expected_version=version,
            )
        with self.database.transaction() as unit:
            references = unit.artifacts.list_references_for_object(
                unit.connection, artifact_ref,
            )

        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].owner_type, "checkpoint")
        self.assertEqual(references[0].owner_id, str(checkpoint.checkpoint_id))
        self.assertEqual(references[0].purpose, "checkpoint_payload")
        self.assertEqual(references[0].scope.scope_type.value, "task")
        self.assertEqual(str(references[0].scope.scope_id), str(task.contract.task_id))

    def test_missing_checkpoint_artifact_rolls_back_checkpoint_and_task_update(self):
        task, version = self.advance_to_checkpointing(self.make_task())
        artifact_ref = ArtifactRef(hashlib.sha256(b"missing checkpoint").hexdigest(), 18)
        checkpoint = replace(
            self.make_checkpoint(task, event_sequence=version + 1),
            artifact_refs=(artifact_ref.uri,),
        )
        task_with_ref = replace(
            task, checkpoint_ref=str(checkpoint.checkpoint_id),
            updated_at=datetime.now(timezone.utc),
        )
        with self.database.transaction() as unit:
            with self.assertRaises(KeyError):
                unit.save_checkpoint(
                    checkpoint, task_with_ref,
                    self.event_for(task_with_ref, "task.checkpointed", version + 1),
                    expected_version=version,
                )
            self.assertIsNone(unit.get_checkpoint(checkpoint.checkpoint_id))
            current = unit.get_task(task.contract.task_id)
            self.assertEqual(current.version, version)
            self.assertEqual(current.task.checkpoint_ref, task.checkpoint_ref)

    def test_operation_sha256_result_is_cataloged_with_task_scope(self):
        task, _ = self.create_task(self.make_task())
        intent = self.make_intent(task)
        with self.database.transaction() as unit:
            unit.prepare_operation(
                intent, self.event_for(task, "operation.prepared", 2),
            )
        artifact_bytes = b"operation result artifact"
        artifact_ref = ArtifactRef(hashlib.sha256(artifact_bytes).hexdigest(), len(artifact_bytes))
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection, artifact_ref,
                media_type="application/octet-stream", retention_class="test",
            )
            record, changed = unit.complete_operation(
                intent.operation_id,
                OperationStatus.SUCCEEDED,
                self.event_for(task, "operation.succeeded", 3),
                result_ref=artifact_ref.uri,
            )
            self.assertTrue(changed)
        with self.database.transaction() as unit:
            references = unit.artifacts.list_references_for_object(
                unit.connection, artifact_ref,
            )

        self.assertEqual(record.result_ref, artifact_ref.uri)
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].owner_type, "operation")
        self.assertEqual(references[0].owner_id, str(intent.operation_id))
        self.assertEqual(references[0].purpose, "operation_result")
        self.assertEqual(str(references[0].scope.scope_id), str(task.contract.task_id))

    def test_missing_operation_result_artifact_rolls_back_completion_and_event(self):
        task, _ = self.create_task(self.make_task())
        intent = self.make_intent(task)
        with self.database.transaction() as unit:
            unit.prepare_operation(
                intent, self.event_for(task, "operation.prepared", 2),
            )
        artifact_ref = ArtifactRef(hashlib.sha256(b"missing operation result").hexdigest(), 24)
        with self.database.transaction() as unit:
            with self.assertRaises(KeyError):
                unit.complete_operation(
                    intent.operation_id,
                    OperationStatus.SUCCEEDED,
                    self.event_for(task, "operation.succeeded", 3),
                    result_ref=artifact_ref.uri,
                )
            record = unit.get_operation(intent.operation_id)
            self.assertEqual(record.status, OperationStatus.PREPARED)
            self.assertIsNone(record.result_ref)
            count = unit.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE event_type = 'operation.succeeded'"
            ).fetchone()["count"]
            self.assertEqual(count, 0)

    def test_idempotent_operation_completion_does_not_reactivate_purged_result(self):
        task, _ = self.create_task(self.make_task())
        intent = self.make_intent(task)
        with self.database.transaction() as unit:
            unit.prepare_operation(
                intent, self.event_for(task, "operation.prepared", 2),
            )
        artifact_bytes = b"purgeable operation result"
        artifact_ref = ArtifactRef(hashlib.sha256(artifact_bytes).hexdigest(), len(artifact_bytes))
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection, artifact_ref,
                media_type="application/octet-stream", retention_class="test",
            )
            unit.complete_operation(
                intent.operation_id, OperationStatus.SUCCEEDED,
                self.event_for(task, "operation.succeeded", 3),
                result_ref=artifact_ref.uri,
            )
        with self.database.transaction() as unit:
            unit.artifacts.revoke_references_for_owner(
                unit.connection, owner_type="operation",
                owner_id=str(intent.operation_id),
            )
            unit.connection.execute(
                "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                (artifact_ref.sha256,),
            )
            job_id = str(uuid4())
            unit.connection.execute(
                "INSERT INTO artifact_purge_jobs(job_id, sha256, state, created_at) VALUES (?, ?, 'claimed', ?)",
                (job_id, artifact_ref.sha256, datetime(2026, 12, 25, tzinfo=timezone.utc).isoformat()),
            )
            unit.connection.execute(
                "UPDATE artifact_purge_jobs SET state = 'deleting', deletion_started_at = ? WHERE job_id = ?",
                (datetime(2026, 12, 25, tzinfo=timezone.utc).isoformat(), job_id),
            )
            unit.connection.execute(
                "UPDATE artifact_objects SET state = 'purged' WHERE sha256 = ?",
                (artifact_ref.sha256,),
            )
            unit.connection.execute(
                "UPDATE artifact_purge_jobs SET state = 'completed', completed_at = ? WHERE job_id = ?",
                (datetime(2026, 12, 25, tzinfo=timezone.utc).isoformat(), job_id),
            )
            record, changed = unit.complete_operation(
                intent.operation_id, OperationStatus.SUCCEEDED,
                self.event_for(task, "operation.succeeded", 3),
                result_ref=artifact_ref.uri,
            )
            active = unit.artifacts.list_references_for_object(
                unit.connection, artifact_ref,
            )

        self.assertFalse(changed)
        self.assertEqual(record.result_ref, artifact_ref.uri)
        self.assertEqual(active, ())


if __name__ == "__main__":
    unittest.main()
