import unittest
from datetime import datetime, timedelta, timezone

from age_new.browser_bridge import (
    BrowserActionId,
    BrowserActionKind,
    BrowserActionRequest,
    BrowserActionResult,
    BrowserActionStatus,
    BrowserBridgeError,
    BrowserObservation,
    BrowserObservationReason,
    BrowserOrigin,
    BrowserRiskLevel,
    BrowserSessionState,
    BrowserSlot,
    BrowserSlotKind,
    LegacyBrowserActionIntent,
    StaleBrowserAction,
    StaleBrowserObservation,
)
from age_new.domain import (
    AgentId,
    BrowserSessionId,
    ContextId,
    ConversationId,
    ExecutionSessionId,
    LeaseId,
    ModelId,
    PageId,
    PolicyDecisionId,
    ResourceId,
    ResourceLeaseId,
    TabId,
    TaskId,
)
from age_new.domain.ids import OperationId


class BrowserBridgeContractTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.session_id = BrowserSessionId("a" * 32)
        self.tab_id = TabId("tab-1")
        self.page_id = PageId("page-1")
        self.origin = BrowserOrigin("https://example.com")
        self.slots = (
            BrowserSlot(
                "slot-1", BrowserSlotKind.INPUT, "input",
                "Search", "hello",
            ),
            BrowserSlot(
                "slot-2", BrowserSlotKind.ACTION, "button",
                "Send", "Send",
            ),
        )

    def observation(
        self, *, sequence=1, revision=1, page_id=None, origin=None,
        page_url=None, slots=None, observed_at=None,
    ):
        return BrowserObservation(
            browser_session_id=self.session_id,
            tab_id=self.tab_id,
            page_id=page_id or self.page_id,
            origin=origin or self.origin,
            page_url=page_url or f"{(origin or self.origin).value}/chat",
            sequence=sequence,
            revision=revision,
            reason=BrowserObservationReason.OUTPUT_CHANGE,
            observed_at=observed_at or self.now,
            slots=slots or self.slots,
            conversation_id=ConversationId("conversation-1"),
            context_id=ContextId("context-1"),
            model_id=ModelId("model-1"),
        )

    def action_request(self, observation, **overrides):
        values = {
            "operation_id": OperationId("operation-1"),
            "observation_id": "event-observation-1",
            "action_id": BrowserActionId("action-1"),
            "browser_session_id": self.session_id,
            "tab_id": self.tab_id,
            "page_id": observation.page_id,
            "origin": observation.origin,
            "expected_revision": observation.revision,
            "expected_snapshot_hash": observation.snapshot_hash,
            "task_id": TaskId("task-1"),
            "agent_id": AgentId("agent-1"),
            "execution_session_id": ExecutionSessionId("execution-1"),
            "task_lease_id": LeaseId("task-lease-1"),
            "task_fencing_token": 1,
            "resource_id": ResourceId("browser-tab:tab-1"),
            "resource_lease_id": ResourceLeaseId("resource-lease-1"),
            "resource_fencing_token": 1,
            "policy_decision_id": PolicyDecisionId("policy-decision-1"),
            "action_kind": BrowserActionKind.CLICK,
            "target_ref": "slot-2",
            "arguments": {},
            "idempotency_key": "browser-action-1",
            "deadline": self.now + timedelta(seconds=30),
            "risk_level": BrowserRiskLevel.LOW,
        }
        values.update(overrides)
        return BrowserActionRequest(**values)

    def test_origin_accepts_only_canonical_http_origins(self):
        self.assertEqual(
            BrowserOrigin.from_url("https://Example.com/chat?q=1"),
            self.origin,
        )
        for value in (
            "https://example.com/",
            "https://example.com/path",
            "https://user:pass@example.com",
            "https://example.com?token=x",
            "https://example.com#fragment",
            "file://example.com",
            "https://example.com:0",
            "https://EXAMPLE.com",
        ):
            with self.subTest(origin=value):
                with self.assertRaises(ValueError):
                    BrowserOrigin(value)

    def test_observation_hash_is_stable_and_scope_bound(self):
        first = self.observation()
        repeated = self.observation(
            sequence=2, revision=2,
            observed_at=self.now + timedelta(seconds=1),
        )
        other_page = self.observation(
            sequence=3, revision=1, page_id=PageId("page-2"),
        )
        self.assertEqual(first.snapshot_hash, repeated.snapshot_hash)
        # PageId is an independent lifecycle identity, not part of content hashing.
        self.assertEqual(first.snapshot_hash, other_page.snapshot_hash)
        changed_url = self.observation(
            sequence=3, revision=3, page_url="https://example.com/other",
        )
        self.assertNotEqual(first.snapshot_hash, changed_url.snapshot_hash)
        self.assertEqual(len(first.snapshot_hash), 64)

    def test_observation_rejects_duplicate_slots_and_origin_mismatch(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            self.observation(slots=(self.slots[0], self.slots[0]))
        with self.assertRaisesRegex(ValueError, "origin"):
            self.observation(page_url="https://other.example/chat")

    def test_sensitive_slot_requires_explicit_redaction(self):
        with self.assertRaisesRegex(ValueError, "redacted"):
            BrowserSlot(
                "slot-9", BrowserSlotKind.INPUT, "input",
                "Password", "not-redacted",
            )
        safe = BrowserSlot(
            "slot-9", BrowserSlotKind.INPUT, "input",
            "Password", "[REDACTED]", sensitive=True,
        )
        self.assertTrue(safe.sensitive)
        with self.assertRaisesRegex(ValueError, "explicitly redacted"):
            BrowserSlot(
                "slot-10", BrowserSlotKind.INPUT, "input",
                "Email", "person@example.com",
            )

    def test_session_cursor_rejects_stale_sequence_and_revision(self):
        state = BrowserSessionState(self.session_id, self.tab_id)
        first = self.observation()
        state.accept_observation(first)
        with self.assertRaises(StaleBrowserObservation):
            state.accept_observation(self.observation(sequence=1, revision=2))
        with self.assertRaises(StaleBrowserObservation):
            state.accept_observation(self.observation(sequence=2, revision=1))
        second = self.observation(sequence=2, revision=2)
        state.accept_observation(second)
        new_page = self.observation(
            sequence=3, revision=1, page_id=PageId("page-2"),
            origin=BrowserOrigin("https://other.example"),
            page_url="https://other.example/new",
        )
        state.accept_observation(new_page)
        with self.assertRaises(StaleBrowserObservation):
            state.accept_observation(self.observation(
                sequence=4, revision=3, page_id=self.page_id,
            ))

    def test_session_cursor_rejects_wrong_session_and_closed_session(self):
        state = BrowserSessionState(self.session_id, self.tab_id)
        wrong_session = BrowserObservation(
            browser_session_id=BrowserSessionId("b" * 32),
            tab_id=self.tab_id,
            page_id=self.page_id,
            origin=self.origin,
            page_url="https://example.com/chat",
            sequence=1,
            revision=1,
            reason=BrowserObservationReason.OUTPUT_CHANGE,
            observed_at=self.now,
            slots=self.slots,
        )
        with self.assertRaises(StaleBrowserObservation):
            state.accept_observation(wrong_session)
        state.close()
        with self.assertRaises(StaleBrowserObservation):
            state.accept_observation(self.observation())

    def test_action_requires_policy_task_resource_fences_and_high_risk_confirmation(self):
        observation = self.observation()
        request = self.action_request(
            observation,
            risk_level=BrowserRiskLevel.HIGH,
            confirmation_ref="user-confirmation-1",
        )
        self.assertEqual(request.policy_decision_id, PolicyDecisionId("policy-decision-1"))
        with self.assertRaisesRegex(ValueError, "confirmation"):
            self.action_request(observation, risk_level=BrowserRiskLevel.HIGH)

    def test_action_arguments_are_bounded_immutable_and_redaction_aware(self):
        observation = self.observation()
        request = self.action_request(
            observation,
            arguments={"value": "typed"},
            sensitive_argument_keys=("value",),
        )
        with self.assertRaises(TypeError):
            request.arguments["value"] = "changed"
        with self.assertRaises(ValueError):
            self.action_request(observation, arguments={"password": "secret"})
        with self.assertRaises(ValueError):
            self.action_request(observation, arguments={"payload": "x" * 17000})

        sensitive_observation = self.observation(
            slots=(
                BrowserSlot(
                    "slot-1", BrowserSlotKind.INPUT, "input",
                    "Password", "[REDACTED]", sensitive=True,
                ),
            ),
        )
        state = BrowserSessionState(self.session_id, self.tab_id)
        state.accept_observation(sensitive_observation)
        unmarked = self.action_request(
            sensitive_observation,
            target_ref="slot-1",
            arguments={"value": "secret"},
        )
        with self.assertRaises(BrowserBridgeError):
            state.validate_action_freshness(unmarked, now=self.now)
        marked = self.action_request(
            sensitive_observation,
            target_ref="slot-1",
            arguments={"value": "secret"},
            sensitive_argument_keys=("value",),
        )
        state.validate_action_freshness(marked, now=self.now)

    def test_action_freshness_binds_page_origin_revision_hash_target_and_deadline(self):
        state = BrowserSessionState(self.session_id, self.tab_id)
        first = self.observation()
        state.accept_observation(first)
        request = self.action_request(first)
        self.assertEqual(
            state.validate_action_freshness(request, now=self.now), first,
        )
        changed = self.observation(sequence=2, revision=2)
        state.accept_observation(changed)
        with self.assertRaises(StaleBrowserAction):
            state.validate_action_freshness(request, now=self.now)
        expired = self.action_request(
            changed, deadline=self.now - timedelta(seconds=1),
        )
        with self.assertRaisesRegex(StaleBrowserAction, "deadline"):
            state.validate_action_freshness(expired, now=self.now)
        missing_target = self.action_request(changed, target_ref="slot-99")
        with self.assertRaisesRegex(StaleBrowserAction, "target"):
            state.validate_action_freshness(missing_target, now=self.now)

    def test_success_result_requires_newer_verified_observation_and_evidence(self):
        with self.assertRaisesRegex(ValueError, "verified"):
            BrowserActionResult(
                operation_id=OperationId("operation-1"),
                action_id=BrowserActionId("action-1"),
                status=BrowserActionStatus.SUCCEEDED,
                completed_at=self.now,
                expected_revision=1,
                resulting_revision=2,
                resulting_snapshot_hash="a" * 64,
                evidence_ref="evidence://action-1",
            )
        result = BrowserActionResult(
            operation_id=OperationId("operation-1"),
            action_id=BrowserActionId("action-1"),
            status=BrowserActionStatus.SUCCEEDED,
            completed_at=self.now,
            expected_revision=1,
            resulting_revision=2,
            resulting_snapshot_hash="a" * 64,
            evidence_ref="evidence://action-1",
            verified=True,
        )
        self.assertEqual(result.status, BrowserActionStatus.SUCCEEDED)
        with self.assertRaisesRegex(ValueError, "error code"):
            BrowserActionResult(
                operation_id=OperationId("operation-2"),
                action_id=BrowserActionId("action-2"),
                status=BrowserActionStatus.OUTCOME_UNKNOWN,
                completed_at=self.now,
                expected_revision=1,
            )

    def test_legacy_action_intent_is_not_an_authorization(self):
        intent = LegacyBrowserActionIntent(
            browser_session_id=self.session_id,
            origin=self.origin,
            sequence=1,
            advice_id="c" * 32,
            action_kind=BrowserActionKind.SUBMIT,
            target_ref="slot-2",
            confirmed=True,
            high_risk_confirmed=True,
        )
        self.assertTrue(intent.high_risk_confirmed)
        with self.assertRaisesRegex(ValueError, "general action confirmation"):
            LegacyBrowserActionIntent(
                browser_session_id=self.session_id,
                origin=self.origin,
                sequence=1,
                advice_id="c" * 32,
                action_kind=BrowserActionKind.SUBMIT,
                target_ref="slot-2",
                confirmed=False,
                high_risk_confirmed=True,
            )


if __name__ == "__main__":
    unittest.main()
