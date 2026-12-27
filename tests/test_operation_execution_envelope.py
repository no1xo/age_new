"""Integrity checks for the immutable tool-operation execution envelope."""
from datetime import datetime, timezone
import unittest

from age_new.domain.events import DomainEvent
from age_new.domain.ids import AttemptId, OperationId, TaskId, WorkspaceId
from age_new.persistence.operation_journal import (
    OperationEnvelopeIntegrityError,
    OperationExecutionEnvelope,
    OperationRecord,
    OperationStatus,
)


class OperationExecutionEnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.operation_id = OperationId("operation-envelope-test")
        self.task_id = TaskId("task-envelope-test")
        self.attempt_id = AttemptId("attempt-envelope-test")
        self.record = OperationRecord(
            operation_id=self.operation_id,
            task_id=self.task_id,
            attempt_id=self.attempt_id,
            idempotency_key="envelope-idempotency-key",
            operation_type="tool:desktop_click_v1@1.0.0",
            request_hash="a" * 64,
            status=OperationStatus.PREPARED,
            result_ref=None,
            error_code=None,
            created_at=self.now,
            updated_at=self.now,
            last_event_sequence=3,
            policy_decision_ref="policy-decision-1",
        )
        self.payload = {
            "operation_id": str(self.operation_id),
            "attempt_id": str(self.attempt_id),
            "idempotency_key": "envelope-idempotency-key",
            "arguments_sha256": "a" * 64,
            "policy_decision_ref": "policy-decision-1",
            "tool_name": "desktop_click_v1",
            "tool_version": "1.0.0",
            "provider_ref": "cua-driver",
            "provider_version": "0.79.3",
            "provider_config_digest": "b" * 64,
            "resource_id": "cua-desktop-window:1234:7",
            "resource_kind": "desktop",
            "resource_lease_id": "resource-lease-1",
            "resource_fencing_token": 1,
        }

    def event(self, *, payload=None, event_type="tool.operation_prepared", task_id=None):
        return DomainEvent.now(
            event_type=event_type,
            sequence=3,
            payload=self.payload if payload is None else payload,
            workspace_id=WorkspaceId("workspace-envelope-test"),
            task_id=self.task_id if task_id is None else task_id,
        )

    def test_valid_envelope_exposes_only_immutable_prepared_event(self):
        envelope = OperationExecutionEnvelope(self.record, self.event())
        self.assertEqual(envelope.operation, self.record)
        self.assertEqual(envelope.event_sequence, 3)
        self.assertEqual(envelope.payload["provider_ref"], "cua-driver")
        self.assertNotIn("arguments", envelope.payload)
        self.assertNotIn("approval_reference", envelope.payload)

    def test_request_hash_mismatch_is_rejected(self):
        payload = dict(self.payload)
        payload["arguments_sha256"] = "c" * 64
        with self.assertRaisesRegex(OperationEnvelopeIntegrityError, "arguments_sha256"):
            OperationExecutionEnvelope(self.record, self.event(payload=payload))

    def test_tool_identity_mismatch_is_rejected(self):
        payload = dict(self.payload)
        payload["tool_version"] = "2.0.0"
        with self.assertRaisesRegex(OperationEnvelopeIntegrityError, "tool identity"):
            OperationExecutionEnvelope(self.record, self.event(payload=payload))

    def test_wrong_event_type_and_task_binding_are_rejected(self):
        with self.assertRaisesRegex(OperationEnvelopeIntegrityError, "unexpected type"):
            OperationExecutionEnvelope(self.record, self.event(event_type="task.created", payload={"state": "Created"}))
        with self.assertRaisesRegex(OperationEnvelopeIntegrityError, "Task binding"):
            OperationExecutionEnvelope(
                self.record,
                self.event(task_id=TaskId("task-other")),
            )


if __name__ == "__main__":
    unittest.main()
