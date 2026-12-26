"""Test-only remote reconciliation contract against an isolated WireMock server.

This is a contract fixture, not a production adapter or reconciler.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from age_new.domain import AcceptanceCriterion, AttemptId, OperationId, Task, TaskContract, TaskId, WorkspaceId
from age_new.domain.events import DomainEvent
from age_new.persistence import OperationIntent, OperationStatus, SQLiteDatabase
from age_new.persistence.recovery import RecoveryDisposition, RecoveryPlanner


WIREMOCK_URL = os.environ.get("AGE_NEW_WIREMOCK_URL", "").rstrip("/")
REQUEST_BYTES = b"wiremock-reconciliation-request-v1"
REQUEST_HASH = hashlib.sha256(REQUEST_BYTES).hexdigest()


def _request(method: str, path: str, payload: dict | None = None):
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(
        WIREMOCK_URL + path,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=method,
    )
    try:
        with urlopen(request, timeout=5) as response:
            body = response.read()
            return response.status, json.loads(body) if body else {}
    except HTTPError as error:
        body = error.read()
        return error.code, json.loads(body) if body else {}


def _mapping(mapping: dict) -> None:
    status, body = _request("POST", "/__admin/mappings", mapping)
    if status not in (200, 201):
        raise AssertionError(f"WireMock mapping registration failed: {status} {body}")


def _install_mappings() -> None:
    _request("POST", "/__admin/reset")
    _mapping({
        "scenarioName": "applied-operation",
        "requiredScenarioState": "Started",
        "newScenarioState": "APPLIED",
        "request": {
            "method": "POST",
            "url": "/synthetic/operations/applied/apply",
            "bodyPatterns": [{"equalToJson": json.dumps({"request_hash": REQUEST_HASH})}],
        },
        "response": {"status": 202, "jsonBody": {"accepted": True}},
    })
    _mapping({
        "scenarioName": "applied-operation",
        "requiredScenarioState": "APPLIED",
        "request": {"method": "GET", "url": "/synthetic/operations/applied"},
        "response": {
            "status": 200,
            "jsonBody": {
                "state": "APPLIED",
                "request_hash": REQUEST_HASH,
                "receipt": "wiremock-receipt-applied-v1",
            },
        },
    })
    for operation, state in (
        ("not-applied", "NOT_APPLIED"),
        ("unknown", "UNKNOWN"),
        ("mismatched", "APPLIED"),
    ):
        digest = "0" * 64 if operation == "mismatched" else REQUEST_HASH
        _mapping({
            "request": {"method": "GET", "url": f"/synthetic/operations/{operation}"},
            "response": {
                "status": 200,
                "jsonBody": {
                    "state": state,
                    "request_hash": digest,
                    "receipt": "wiremock-receipt-mismatched-v1" if state == "APPLIED" else None,
                },
            },
        })
    for operation, response in (
        ("missing-receipt", {
            "status": 200,
            "jsonBody": {"state": "APPLIED", "request_hash": REQUEST_HASH},
        }),
        ("empty-receipt", {
            "status": 200,
            "jsonBody": {"state": "APPLIED", "request_hash": REQUEST_HASH, "receipt": "  "},
        }),
        ("unavailable", {
            "status": 503,
            "jsonBody": {"state": "APPLIED", "request_hash": REQUEST_HASH, "receipt": "untrusted"},
        }),
    ):
        _mapping({
            "request": {"method": "GET", "url": f"/synthetic/operations/{operation}"},
            "response": response,
        })
    _mapping({
        "request": {"method": "GET", "url": "/synthetic/operations/conflict"},
        "response": {
            "status": 409,
            "jsonBody": {"state": "CONFLICT", "error": "idempotency_key_request_hash_mismatch"},
        },
    })


class _TestOnlyReconciliationHarness:
    """Maps explicit synthetic remote evidence to the existing durable journal."""

    @staticmethod
    def reconcile(database: SQLiteDatabase, operation_id: OperationId, status: int, remote: dict):
        if status != 200 or remote.get("state") != "APPLIED":
            return False
        with database.transaction() as unit:
            current = unit.get_operation(operation_id)
            if current is None or current.status is not OperationStatus.OUTCOME_UNKNOWN:
                return False
            if remote.get("request_hash") != current.request_hash:
                return False
            receipt = remote.get("receipt")
            if not isinstance(receipt, str) or not receipt.strip():
                return False
            event = DomainEvent.now(
                event_type="operation.reconciled",
                sequence=4,
                payload={
                    "operation_id": str(operation_id),
                    "status": OperationStatus.SUCCEEDED.value,
                    "remote_state": "APPLIED",
                },
                task_id=current.task_id,
                workspace_id=WorkspaceId("workspace-wiremock-contract"),
            )
            unit.complete_operation(
                operation_id,
                OperationStatus.SUCCEEDED,
                event,
                result_ref=f"receipt:{receipt}",
            )
        return True


class WireMockRemoteReconciliationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not WIREMOCK_URL:
            raise unittest.SkipTest("AGE_NEW_WIREMOCK_URL is required; use scripts/test-wiremock-reconciliation.sh")
        status, _ = _request("GET", "/__admin/health")
        if status != 200:
            raise unittest.SkipTest("WireMock is not reachable")
        _install_mappings()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temporary.name) / "reconciliation.sqlite3")
        self.database.initialize()
        self.task = Task(
            contract=TaskContract(
                task_id=TaskId("task-wiremock-contract"),
                workspace_id=WorkspaceId("workspace-wiremock-contract"),
                goal="Verify a synthetic remote operation outcome",
                scope="Test-only WireMock HTTP endpoint",
                acceptance_criteria=(
                    AcceptanceCriterion("remote-outcome", "Remote state is reconciled safely", ("operation",)),
                ),
            ),
            attempt_id=AttemptId("attempt-wiremock-contract"),
        )
        with self.database.transaction() as unit:
            created = DomainEvent.now(
                event_type="task.created", sequence=1,
                payload={"state": self.task.state.value},
                task_id=self.task.contract.task_id,
                workspace_id=self.task.contract.workspace_id,
            )
            unit.create_task(self.task, created)
            intent = OperationIntent(
                operation_id=OperationId("operation-wiremock-contract"),
                task_id=self.task.contract.task_id,
                attempt_id=self.task.attempt_id,
                idempotency_key="wiremock-operation-v1",
                operation_type="synthetic.remote.write",
                request_hash=REQUEST_HASH,
            )
            prepared = DomainEvent.now(
                event_type="operation.prepared", sequence=2,
                payload={"operation_id": str(intent.operation_id)},
                task_id=self.task.contract.task_id,
                workspace_id=self.task.contract.workspace_id,
            )
            unit.prepare_operation(intent, prepared)
            unknown = DomainEvent.now(
                event_type="operation.outcome_unknown", sequence=3,
                payload={"operation_id": str(intent.operation_id)},
                task_id=self.task.contract.task_id,
                workspace_id=self.task.contract.workspace_id,
            )
            unit.complete_operation(
                intent.operation_id, OperationStatus.OUTCOME_UNKNOWN, unknown,
                error_code="remote_ack_lost",
            )
        self.operation_id = intent.operation_id

    def tearDown(self):
        self.temporary.cleanup()

    def remote_status(self, operation: str):
        return _request("GET", f"/synthetic/operations/{operation}")

    def assert_still_unresolved(self):
        with self.database.transaction() as unit:
            operation = unit.get_operation(self.operation_id)
            unresolved = unit.list_unresolved_operations(task_id=self.task.contract.task_id)
        self.assertEqual(operation.status, OperationStatus.OUTCOME_UNKNOWN)
        self.assertEqual(tuple(item.operation_id for item in unresolved), (self.operation_id,))
        plan = RecoveryPlanner().inspect(self.database, self.task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.RECONCILIATION_REQUIRED)

    def test_applied_state_after_lost_ack_is_verified_before_journal_completion(self):
        status, accepted = _request(
            "POST", "/synthetic/operations/applied/apply",
            {"request_hash": REQUEST_HASH},
        )
        self.assertEqual((status, accepted), (202, {"accepted": True}))
        # Simulate process restart after the remote side effect but before its
        # acknowledgement is durably observed by this worker.
        recovered_database = SQLiteDatabase(self.database.path)
        recovered_database.initialize()
        recovered_plan = RecoveryPlanner().inspect(
            recovered_database, self.task.contract.task_id,
        )
        self.assertEqual(
            recovered_plan.disposition,
            RecoveryDisposition.RECONCILIATION_REQUIRED,
        )
        self.assertEqual(recovered_plan.unresolved_operation_ids, (self.operation_id,))

        remote_status, remote = self.remote_status("applied")
        self.assertEqual(remote_status, 200)
        self.assertTrue(_TestOnlyReconciliationHarness.reconcile(
            recovered_database, self.operation_id, remote_status, remote,
        ))
        # A fresh database facade sees the committed receipt after another restart.
        verified_database = SQLiteDatabase(self.database.path)
        verified_database.initialize()
        with verified_database.transaction() as unit:
            operation = unit.get_operation(self.operation_id)
            unresolved = unit.list_unresolved_operations()
        self.assertEqual(operation.status, OperationStatus.SUCCEEDED)
        self.assertEqual(operation.result_ref, "receipt:wiremock-receipt-applied-v1")
        self.assertEqual(unresolved, ())

    def test_not_applied_does_not_authorize_an_automatic_retry(self):
        status, remote = self.remote_status("not-applied")
        self.assertEqual((status, remote["state"]), (200, "NOT_APPLIED"))
        self.assertFalse(_TestOnlyReconciliationHarness.reconcile(
            self.database, self.operation_id, status, remote,
        ))
        self.assert_still_unresolved()

    def test_unknown_remote_state_remains_a_reconciliation_blocker(self):
        status, remote = self.remote_status("unknown")
        self.assertEqual((status, remote["state"]), (200, "UNKNOWN"))
        self.assertFalse(_TestOnlyReconciliationHarness.reconcile(
            self.database, self.operation_id, status, remote,
        ))
        self.assert_still_unresolved()

    def test_conflicting_idempotency_state_remains_unresolved(self):
        status, remote = self.remote_status("conflict")
        self.assertEqual((status, remote["state"]), (409, "CONFLICT"))
        self.assertFalse(_TestOnlyReconciliationHarness.reconcile(
            self.database, self.operation_id, status, remote,
        ))
        self.assert_still_unresolved()

    def test_applied_response_requires_success_status_and_nonblank_receipt(self):
        for operation in ("missing-receipt", "empty-receipt", "unavailable"):
            with self.subTest(operation=operation):
                status, remote = self.remote_status(operation)
                self.assertFalse(_TestOnlyReconciliationHarness.reconcile(
                    self.database, self.operation_id, status, remote,
                ))
                self.assert_still_unresolved()


    def test_applied_response_with_different_request_hash_is_rejected(self):
        status, remote = self.remote_status("mismatched")
        self.assertEqual((status, remote["state"]), (200, "APPLIED"))
        self.assertFalse(_TestOnlyReconciliationHarness.reconcile(
            self.database, self.operation_id, status, remote,
        ))
        self.assert_still_unresolved()


if __name__ == "__main__":
    unittest.main()
