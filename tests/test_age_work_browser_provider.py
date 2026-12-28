import hashlib
import json
from importlib.util import find_spec
from dataclasses import replace
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from age_new.browser_bridge import (
    BrowserObservation, BrowserObservationReason, BrowserOrigin, BrowserSessionId,
    BrowserSlot, BrowserSlotKind,
)
from age_new.browser_command_broker import (
    AcceptedBrowserObservation, BrowserCommandBroker, BrowserCommandState,
)
from age_new.age_work_browser_provider import AgeWorkBrowserProvider
from age_new.domain import (
    ContextId, ConversationId, ExecutionSessionId, LeaseId, ModelId,
    PageId, ResourceLeaseId, TabId,
)
from age_new.domain.ids import OperationId
from age_new.domain.resource_leases import ResourceKind
from age_new.tool_executor import (
    ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown, ToolInvocation,
)
from age_new.tool_registry import ToolRegistry


class AgeWorkBrowserProviderTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.source_id = "c" * 64
        self.observation = BrowserObservation(
            browser_session_id=BrowserSessionId("d" * 32),
            tab_id=TabId("chrome-tab-21"), page_id=PageId("document-21"),
            origin=BrowserOrigin("https://example.test"), page_url="https://example.test/app",
            sequence=1, revision=1, reason=BrowserObservationReason.OUTPUT_CHANGE,
            observed_at=self.now,
            slots=(
                BrowserSlot("slot-1", BrowserSlotKind.ACTION, "button", "Continue", "Continue"),
                BrowserSlot("slot-2", BrowserSlotKind.OUTPUT, "output", "Result", "Before"),
            ),
            conversation_id=ConversationId("conversation-21"),
            context_id=ContextId("context-21"), model_id=ModelId("model-21"),
        )
        self.accepted = AcceptedBrowserObservation(self.observation, "event-before", self.source_id, self.now)
        self.broker = BrowserCommandBroker(clock=lambda: self.now)
        self.broker.sync_context(self.source_id, "context-21", active=True)
        self.broker.record_observation(self.accepted)
        self.provider = AgeWorkBrowserProvider(
            self.broker, allowed_origins=("https://example.test",), clock=lambda: self.now,
        )

    def _invocation(self):
        arguments = {
            "tab_id": str(self.observation.tab_id),
            "browser_session_id": str(self.observation.browser_session_id),
            "target_ref": "slot-1",
        }
        return ToolInvocation(
            call_id="call-age-work-1", tool_name="age_work_browser_click_v1",
            tool_version="1.0.0", provider_ref=self.provider.provider_ref,
            provider_version=self.provider.provider_version, arguments=arguments,
            arguments_sha256=hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest(),
            operation_id=OperationId("operation-age-work-1"),
            task_id="task-21", agent_id="agent-21",
            resource_id="chromium-browser",
            deadline_at=self.now + timedelta(seconds=20), is_cancelled=lambda: False,
            execution_session_id="execution-21", tab_id=str(self.observation.tab_id),
            origin=self.observation.origin.value, observation_id="event-before",
            observation_version=1, observed_at=self.now,
            task_lease_id=LeaseId("task-lease-21"), task_fencing_token=3,
            resource_lease_id=ResourceLeaseId("resource-lease-21"), resource_fencing_token=4,
            policy_decision_id="policy-decision-21", idempotency_key="idempotency-age-work-21",
            approval_reference="approval-age-work-21",
        )

    @unittest.skipUnless(find_spec("jsonschema"), "install the optional tools extra")
    def test_provider_schema_freezes_under_strict_registry_and_keeps_runtime_tab_validation(self):
        registry = ToolRegistry()
        self.provider.register_tools(registry)
        snapshot = registry.freeze()
        self.assertEqual(
            snapshot.resolve_tool("age_work_browser_click_v1").capability,
            "browser.click",
        )
        self.assertEqual(self.provider.resource_kind, ResourceKind.DESKTOP)
        self.assertEqual(
            snapshot.resolve_tool("age_work_browser_click_v1").resource_kind,
            ResourceKind.DESKTOP,
        )
        self.assertEqual(
            self.provider.resource_id({"tab_id": "chrome-tab-21"}).value,
            "chromium-browser",
        )
        with self.assertRaises(ValueError):
            self.provider.resource_id({"tab_id": "chrome-tab-invalid"})

    def test_provider_dispatches_only_after_authority_guard_and_verifies_new_observation(self):
        calls = []
        @contextmanager
        def guard():
            calls.append("guard_enter")
            yield
            calls.append("guard_exit")

        outcome = {}
        def run_provider():
            try:
                outcome["result"] = self.provider.execute(
                    self._invocation(),
                    before_side_effect=lambda: calls.append("policy_and_lease_revalidated"),
                    side_effect_guard=guard,
                )
            except Exception as error:
                outcome["error"] = error

        worker = threading.Thread(target=run_provider)
        worker.start()
        command = self.broker.poll(
            tab_id=str(self.observation.tab_id),
            browser_session_id=str(self.observation.browser_session_id),
            page_id=str(self.observation.page_id), sequence=1, revision=1,
            snapshot_hash=self.observation.snapshot_hash,
            observation_event_id="event-before", observation_source_id=self.source_id,
            wait_seconds=1,
        )
        self.assertEqual(command["operation_id"], "operation-age-work-1")
        self.assertIn("task_lease_id", command)
        self.assertIn("policy_decision_id", command)

        after = BrowserObservation(
            browser_session_id=self.observation.browser_session_id,
            tab_id=self.observation.tab_id, page_id=self.observation.page_id,
            origin=self.observation.origin, page_url=self.observation.page_url,
            sequence=2, revision=2, reason=BrowserObservationReason.OUTPUT_CHANGE,
            observed_at=self.now + timedelta(milliseconds=10),
            slots=(
                BrowserSlot("slot-1", BrowserSlotKind.ACTION, "button", "Continue", "Continue"),
                BrowserSlot("slot-2", BrowserSlotKind.OUTPUT, "output", "Result", "After"),
            ),
            conversation_id=self.observation.conversation_id,
            context_id=self.observation.context_id, model_id=self.observation.model_id,
        )
        accepted_after = AcceptedBrowserObservation(after, "event-after", self.source_id, after.observed_at)
        self.broker.record_observation(accepted_after)
        self.broker.complete(
            operation_id="operation-age-work-1", action_id=command["action_id"],
            tab_id=str(self.observation.tab_id),
            browser_session_id=str(self.observation.browser_session_id),
            page_id=str(self.observation.page_id), dispatch_state="succeeded",
            observation_event_id="event-after",
        )
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["result"]["verified"])
        self.assertEqual(outcome["result"]["evidence_ref"], "event:event-after")
        self.assertEqual(calls.count("policy_and_lease_revalidated"), 2)

    def test_provider_rejects_link_slots_before_command_enqueue(self):
        link_observation = replace(
            self.observation,
            slots=(
                BrowserSlot("slot-1", BrowserSlotKind.ACTION, "link", "Continue", "Continue"),
                self.observation.slots[1],
            ),
        )
        link_broker = BrowserCommandBroker(clock=lambda: self.now)
        link_broker.sync_context(self.source_id, "context-21", active=True)
        link_accepted = AcceptedBrowserObservation(
            link_observation, "event-link", self.source_id, self.now,
        )
        link_broker.record_observation(link_accepted)
        link_provider = AgeWorkBrowserProvider(
            link_broker, allowed_origins=("https://example.test",), clock=lambda: self.now,
        )
        with self.assertRaises(ToolExecutionNotDispatched) as raised:
            link_provider.execute(
                replace(self._invocation(), observation_id="event-link"),
                before_side_effect=lambda: self.fail("must not authorize"),
                side_effect_guard=lambda: self.fail("must not enter guard"),
            )
        self.assertEqual(raised.exception.error_code, "browser_target_not_actionable")

    def test_claimed_command_timeout_remains_outcome_unknown(self):
        class ClaimThenTimeoutBroker(BrowserCommandBroker):
            def enqueue(self, request, accepted, authorize_dispatch):
                super().enqueue(request, accepted, authorize_dispatch)
                self.claimed = self.poll(
                    tab_id=str(request.tab_id),
                    browser_session_id=str(request.browser_session_id),
                    page_id=str(request.page_id),
                    sequence=accepted.observation.sequence,
                    revision=request.expected_revision,
                    snapshot_hash=request.expected_snapshot_hash,
                    observation_event_id=request.observation_id,
                    observation_source_id=accepted.observation_source_id,
                    wait_seconds=0,
                )
                if self.claimed is None:
                    raise AssertionError("fixture failed to claim command")

        broker = ClaimThenTimeoutBroker()
        broker.sync_context(self.source_id, "context-21", active=True)
        broker.record_observation(self.accepted)
        provider = AgeWorkBrowserProvider(
            broker, allowed_origins=("https://example.test",),
        )
        invocation = replace(
            self._invocation(),
            deadline_at=datetime.now(timezone.utc) + timedelta(milliseconds=80),
        )

        @contextmanager
        def guard():
            yield

        with self.assertRaises(ToolExecutionOutcomeUnknown) as raised:
            provider.execute(
                invocation,
                before_side_effect=lambda: None,
                side_effect_guard=guard,
            )

        self.assertEqual(raised.exception.error_code, "browser_command_result_timeout")
        self.assertEqual(
            broker.state_for(str(invocation.operation_id)),
            BrowserCommandState.OUTCOME_UNKNOWN,
        )
        self.assertIsNotNone(broker.claimed)

    def test_missing_attachment_is_proven_not_dispatched(self):
        self.broker.detach_tab(
            self.source_id, str(self.observation.tab_id), str(self.observation.browser_session_id),
        )
        with self.assertRaises(ToolExecutionNotDispatched):
            self.provider.execute(
                self._invocation(),
                before_side_effect=lambda: self.fail("must not authorize"),
                side_effect_guard=lambda: self.fail("must not enter guard"),
            )


if __name__ == "__main__":
    unittest.main()
