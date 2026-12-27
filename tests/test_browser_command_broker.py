import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from age_new.browser_bridge import (
    BrowserActionId, BrowserActionKind, BrowserActionRequest, BrowserOrigin,
    BrowserRiskLevel, BrowserObservation, BrowserObservationReason,
    BrowserSessionId, BrowserSlot, BrowserSlotKind,
)
from age_new.browser_command_broker import (
    AcceptedBrowserObservation, BrowserCommandBroker, BrowserCommandNotDispatched,
    BrowserCommandOutcomeUnknown, BrowserCommandState,
)
from age_new.domain import (
    AgentId, ContextId, ConversationId, ExecutionSessionId, LeaseId, ModelId,
    PageId, PolicyDecisionId, ResourceId, ResourceLeaseId, TabId, TaskId,
)
from age_new.domain.ids import OperationId


class BrowserCommandBrokerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.source_id = "a" * 64
        self.session_id = BrowserSessionId("b" * 32)
        self.tab_id = TabId("chrome-tab-17")
        self.page_id = PageId("document-17")
        self.origin = BrowserOrigin("https://example.test")
        self.broker = BrowserCommandBroker(clock=lambda: self.now)
        self.broker.sync_context(self.source_id, "context-1", active=True)
        self.before = self._accepted("event-1", sequence=1, revision=1, output="before")
        self.broker.record_observation(self.before)

    def _accepted(self, event_id, *, sequence, revision, output):
        observation = BrowserObservation(
            browser_session_id=self.session_id, tab_id=self.tab_id, page_id=self.page_id,
            origin=self.origin, page_url="https://example.test/app",
            sequence=sequence, revision=revision, reason=BrowserObservationReason.OUTPUT_CHANGE,
            observed_at=self.now,
            slots=(
                BrowserSlot("slot-1", BrowserSlotKind.ACTION, "button", "Continue", "Continue"),
                BrowserSlot("slot-2", BrowserSlotKind.OUTPUT, "output", "Result", output),
            ),
            conversation_id=ConversationId("conversation-1"),
            context_id=ContextId("context-1"), model_id=ModelId("model-1"),
        )
        return AcceptedBrowserObservation(observation, event_id, self.source_id, self.now)

    def _request(self, accepted=None, operation_id="operation-1"):
        item = accepted or self.before
        obs = item.observation
        return BrowserActionRequest(
            operation_id=OperationId(operation_id), observation_id=item.event_id,
            action_id=BrowserActionId("action-" + operation_id),
            browser_session_id=obs.browser_session_id, tab_id=obs.tab_id,
            page_id=obs.page_id, origin=obs.origin,
            expected_revision=obs.revision, expected_snapshot_hash=obs.snapshot_hash,
            task_id=TaskId("task-1"), agent_id=AgentId("agent-1"),
            execution_session_id=ExecutionSessionId("execution-1"),
            task_lease_id=LeaseId("task-lease-1"), task_fencing_token=1,
            resource_id=ResourceId("age-work-browser-tab:" + str(obs.tab_id)),
            resource_lease_id=ResourceLeaseId("resource-lease-1"), resource_fencing_token=1,
            policy_decision_id=PolicyDecisionId("policy-decision-1"),
            action_kind=BrowserActionKind.CLICK, target_ref="slot-1", arguments={},
            idempotency_key="idempotency-" + operation_id,
            deadline=self.now + timedelta(seconds=20),
            risk_level=BrowserRiskLevel.HIGH, confirmation_ref="user-confirmation-1",
        )

    def _poll(self, accepted=None, **overrides):
        item = accepted or self.before
        obs = item.observation
        values = {
            "tab_id": str(obs.tab_id), "browser_session_id": str(obs.browser_session_id),
            "page_id": str(obs.page_id), "sequence": obs.sequence, "revision": obs.revision,
            "snapshot_hash": obs.snapshot_hash, "observation_event_id": item.event_id,
            "observation_source_id": self.source_id, "wait_seconds": 0,
        }
        values.update(overrides)
        return self.broker.poll(**values)

    def test_exact_observation_claim_runs_dispatch_authorization_once(self):
        calls = []
        self.broker.enqueue(self._request(), self.before, lambda: calls.append("authorized"))
        command = self._poll()
        self.assertEqual(command["operation_id"], "operation-1")
        self.assertEqual(command["task_fencing_token"], 1)
        self.assertEqual(command["policy_decision_id"], "policy-decision-1")
        self.assertEqual(command["observed_at"], self.now.isoformat())
        self.assertEqual(calls, ["authorized"])
        self.assertEqual(self.broker.state_for("operation-1"), BrowserCommandState.CLAIMED)

    def test_wrong_or_stale_poll_fails_closed_without_dispatch(self):
        calls = []
        self.broker.enqueue(self._request(), self.before, lambda: calls.append("authorized"))
        with self.assertRaises(BrowserCommandNotDispatched):
            self._poll(sequence=2)
        self.assertEqual(calls, [])
        self.assertEqual(self.broker.state_for("operation-1"), BrowserCommandState.NOT_DISPATCHED)

    def test_new_observation_invalidates_unclaimed_command(self):
        self.broker.enqueue(self._request(), self.before, lambda: self.fail("must not authorize"))
        self.broker.record_observation(self._accepted("event-2", sequence=2, revision=2, output="changed"))
        with self.assertRaises(BrowserCommandNotDispatched):
            self.broker.wait_for_result("operation-1")
        self.assertEqual(self.broker.state_for("operation-1"), BrowserCommandState.NOT_DISPATCHED)

    def test_new_document_session_supersedes_unclaimed_command_for_same_tab(self):
        self.broker.enqueue(self._request(), self.before, lambda: self.fail("must not authorize"))
        new_observation = replace(
            self.before.observation,
            browser_session_id=BrowserSessionId("e" * 32),
            page_id=PageId("document-18"),
            sequence=1,
            revision=1,
        )
        accepted = AcceptedBrowserObservation(
            new_observation, "event-new-document", self.source_id, self.now + timedelta(milliseconds=1),
        )
        self.broker.record_observation(accepted)
        self.assertEqual(
            self.broker.state_for("operation-1"), BrowserCommandState.NOT_DISPATCHED,
        )
        self.broker.enqueue(
            self._request(accepted, "operation-2"), accepted, lambda: None,
        )
        self.assertEqual(
            self.broker.state_for("operation-2"), BrowserCommandState.PENDING,
        )

    def test_new_document_session_after_claim_makes_old_result_unknown_and_keeps_tab_locked(self):
        self.broker.enqueue(self._request(), self.before, lambda: None)
        self._poll()
        new_observation = replace(
            self.before.observation,
            browser_session_id=BrowserSessionId("e" * 32),
            page_id=PageId("document-18"),
            sequence=1,
            revision=1,
        )
        accepted = AcceptedBrowserObservation(
            new_observation, "event-new-document", self.source_id, self.now + timedelta(milliseconds=1),
        )
        self.broker.record_observation(accepted)
        result = self.broker.complete(
            operation_id="operation-1", action_id="action-operation-1",
            tab_id=str(self.tab_id), browser_session_id=str(self.session_id),
            page_id=str(self.page_id), dispatch_state="succeeded",
            observation_event_id="event-new-document",
        )
        self.assertEqual(result.state, BrowserCommandState.OUTCOME_UNKNOWN)
        with self.assertRaises(BrowserCommandOutcomeUnknown):
            self.broker.wait_for_result("operation-1")
        with self.assertRaises(BrowserCommandNotDispatched):
            self.broker.enqueue(
                self._request(accepted, "operation-2"), accepted, lambda: None,
            )

    def test_context_reset_and_detach_revoke_unclaimed_command(self):
        self.broker.enqueue(self._request(), self.before, lambda: self.fail("must not authorize"))
        self.broker.update_context(self.source_id, "reset", "context-2")
        with self.assertRaises(BrowserCommandNotDispatched):
            self.broker.wait_for_result("operation-1")
        self.assertFalse(self.broker.is_attached(
            self.source_id, str(self.tab_id), str(self.session_id), "context-1",
        ))

    def test_claimed_command_without_result_is_outcome_unknown_and_not_replayed(self):
        self.broker.enqueue(self._request(), self.before, lambda: None)
        self._poll()
        with self.assertRaises(BrowserCommandOutcomeUnknown):
            self.broker.wait_for_result("operation-1", wait_timeout_seconds=0.01)
        self.assertEqual(self.broker.state_for("operation-1"), BrowserCommandState.OUTCOME_UNKNOWN)
        self.assertIsNone(self._poll())

    def test_success_requires_newer_same_scope_observation(self):
        self.broker.enqueue(self._request(), self.before, lambda: None)
        self._poll()
        after = self._accepted("event-2", sequence=2, revision=2, output="after")
        self.broker.record_observation(after)
        result = self.broker.complete(
            operation_id="operation-1", action_id="action-operation-1",
            tab_id=str(self.tab_id), browser_session_id=str(self.session_id),
            page_id=str(self.page_id), dispatch_state="succeeded",
            observation_event_id="event-2",
        )
        self.assertEqual(result.state, BrowserCommandState.SUCCEEDED)
        self.assertEqual(result.observation_event_id, "event-2")
        self.assertEqual(self.broker.wait_for_result("operation-1"), result)

    def test_tab_close_and_detach_cancel_unclaimed_commands(self):
        self.broker.enqueue(self._request(), self.before, lambda: self.fail("must not authorize"))
        self.broker.detach_tab(self.source_id, str(self.tab_id), str(self.session_id))
        with self.assertRaises(BrowserCommandNotDispatched):
            self.broker.wait_for_result("operation-1")
        self.broker.sync_context(self.source_id, "context-1", active=True)
        latest = self._accepted("event-3", sequence=3, revision=3, output="third")
        self.broker.record_observation(latest)
        self.broker.enqueue(self._request(latest, "operation-2"), latest, lambda: None)
        self.broker.close_tab(str(self.tab_id), str(self.session_id))
        with self.assertRaises(BrowserCommandNotDispatched):
            self.broker.wait_for_result("operation-2")


if __name__ == "__main__":
    unittest.main()
