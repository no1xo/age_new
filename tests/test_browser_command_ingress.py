import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.browser_bridge import (
    BrowserActionId, BrowserActionKind, BrowserActionRequest, BrowserOrigin,
    BrowserRiskLevel, BrowserSessionId, BrowserSlot, BrowserSlotKind,
)
from age_new.browser_command_broker import (
    BrowserCommandBroker, BrowserCommandNotDispatched,
)
from age_new.browser_ingress import create_browser_ingress_server
from age_new.domain import (
    AgentId, ExecutionSessionId, LeaseId, PageId, PolicyDecisionId,
    ResourceId, ResourceLeaseId, TabId, TaskId, WorkspaceId,
)
from age_new.domain.ids import OperationId
from age_new.persistence import SQLiteDatabase


class BrowserCommandIngressTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temporary.name) / "age-new.sqlite3")
        self.database.initialize()
        self.broker = BrowserCommandBroker(max_poll_wait_seconds=1)
        self.extension_id = "a" * 32
        self.token = "pairing-token-" + "b" * 48
        self.source_handle = "1" * 32
        self.session_id = BrowserSessionId("c" * 32)
        self.tab_id = TabId("browser-tab-7")
        self.page_id = PageId("document-1")
        self.origin = BrowserOrigin("https://example.com")
        self.now = datetime.now(timezone.utc)
        self.server = create_browser_ingress_server(
            self.database,
            extension_id=self.extension_id,
            pairing_token=self.token,
            workspace_id=WorkspaceId("workspace-test"),
            command_broker=self.broker,
            port=0,
        )
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=3)
        self.temporary.cleanup()

    def post(self, path, payload):
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": f"chrome-extension://{self.extension_id}",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read())

    def lifecycle(self, signal, operation_id):
        return self.post("/v1/browser/contexts/lifecycle", {
            "context_source_id": self.source_handle,
            "signal": signal,
            "operation_id": operation_id,
        })

    def observation(self, *, sequence, revision, output):
        return {
            "browser_session_id": str(self.session_id),
            "tab_id": str(self.tab_id),
            "page_id": str(self.page_id),
            "origin": self.origin.value,
            "page_url": "https://example.com/chat",
            "sequence": sequence,
            "revision": revision,
            "reason": "output_change",
            "observed_at": (self.now + timedelta(seconds=sequence)).isoformat(),
            "context_source_id": self.source_handle,
            "slots": [
                {
                    "slot_ref": "slot-1", "kind": "action", "role": "button",
                    "label": "Continue", "text": "Continue", "sensitive": False,
                },
                {
                    "slot_ref": "slot-2", "kind": "output", "role": "output",
                    "label": "Status", "text": output, "sensitive": False,
                },
            ],
        }

    def request(self, accepted, operation_id, action_id):
        observation = accepted.observation
        return BrowserActionRequest(
            operation_id=OperationId(operation_id),
            observation_id=accepted.event_id,
            action_id=BrowserActionId(action_id),
            browser_session_id=observation.browser_session_id,
            tab_id=observation.tab_id,
            page_id=observation.page_id,
            origin=observation.origin,
            expected_revision=observation.revision,
            expected_snapshot_hash=observation.snapshot_hash,
            task_id=TaskId("task-1"),
            agent_id=AgentId("agent-1"),
            execution_session_id=ExecutionSessionId("execution-1"),
            task_lease_id=LeaseId("task-lease-1"),
            task_fencing_token=1,
            resource_id=ResourceId("age-work-browser:" + str(observation.browser_session_id)),
            resource_lease_id=ResourceLeaseId("resource-lease-1"),
            resource_fencing_token=1,
            policy_decision_id=PolicyDecisionId("policy-decision-1"),
            action_kind=BrowserActionKind.CLICK,
            target_ref="slot-1",
            arguments={},
            idempotency_key="idempotency-" + operation_id,
            deadline=self.now + timedelta(seconds=30),
            risk_level=BrowserRiskLevel.HIGH,
            confirmation_ref="approval-1",
        )

    def poll(self, accepted, wait_seconds=0):
        observation = accepted.observation
        return self.post("/v1/browser/commands/poll", {
            "tab_id": str(observation.tab_id),
            "browser_session_id": str(observation.browser_session_id),
            "page_id": str(observation.page_id),
            "sequence": observation.sequence,
            "revision": observation.revision,
            "snapshot_hash": observation.snapshot_hash,
            "observation_event_id": accepted.event_id,
            "context_source_id": self.source_handle,
            "wait_seconds": wait_seconds,
        })

    def test_http_handoff_binds_exact_observation_and_correlates_result(self):
        status, started = self.lifecycle("started", "2" * 32)
        self.assertEqual(status, 202)
        self.assertEqual(started["signal"], "started")

        status, before_ack = self.post(
            "/v1/browser/observations",
            self.observation(sequence=1, revision=1, output="Ready"),
        )
        self.assertEqual(status, 202)
        self.assertTrue(before_ack["event_id"])
        before = self.broker.latest_for_tab(str(self.tab_id), str(self.session_id))
        self.assertEqual(before.event_id, before_ack["event_id"])

        request = self.request(before, "operation-1", "action-1")
        self.broker.enqueue(request, before, lambda: None)
        status, claimed = self.poll(before)
        self.assertEqual(status, 200)
        command = claimed["command"]
        self.assertEqual(command["operation_id"], "operation-1")
        self.assertEqual(command["task_fencing_token"], 1)
        self.assertEqual(command["resource_fencing_token"], 1)
        self.assertEqual(command["policy_decision_id"], "policy-decision-1")

        status, after_ack = self.post(
            "/v1/browser/observations",
            self.observation(sequence=2, revision=2, output="Completed"),
        )
        self.assertEqual(status, 202)
        status, result = self.post("/v1/browser/commands/results", {
            "operation_id": "operation-1",
            "action_id": command["action_id"],
            "tab_id": str(self.tab_id),
            "browser_session_id": str(self.session_id),
            "page_id": str(self.page_id),
            "dispatch_state": "succeeded",
            "observation_event_id": after_ack["event_id"],
        })
        self.assertEqual(status, 202)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["observation_event_id"], after_ack["event_id"])

    def test_context_reset_revokes_unclaimed_command_through_http(self):
        self.lifecycle("started", "3" * 32)
        self.post("/v1/browser/observations", self.observation(
            sequence=1, revision=1, output="Ready",
        ))
        accepted = self.broker.latest_for_tab(str(self.tab_id), str(self.session_id))
        self.broker.enqueue(
            self.request(accepted, "operation-reset", "action-reset"),
            accepted,
            lambda: None,
        )
        self.lifecycle("reset", "4" * 32)
        with self.assertRaises(BrowserCommandNotDispatched):
            self.broker.wait_for_result("operation-reset")


if __name__ == "__main__":
    unittest.main()
