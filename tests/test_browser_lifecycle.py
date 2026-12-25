import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.browser_bridge import (
    BrowserObservation,
    BrowserObservationReason,
    BrowserOrigin,
    BrowserSlot,
    BrowserSlotKind,
    BrowserSessionState,
    StaleBrowserObservation,
)
from age_new.browser_lifecycle import (
    BrowserLifecycleTracker,
    BrowserLifecycleError,
    BrowserSequenceConflict,
    BrowserSessionConflict,
)
from age_new.domain import (
    BrowserSessionId,
    ContextId,
    ConversationId,
    ModelId,
    PageId,
    TabId,
    WorkspaceId,
)
from age_new.persistence import SQLiteDatabase


class BrowserLifecycleTrackerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "browser.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc)
        self.workspace_id = WorkspaceId("workspace-1")
        self.session_id = BrowserSessionId("a" * 32)
        self.tab_id = TabId("tab-1")
        self.page_id = PageId("page-1")
        self.origin = BrowserOrigin("https://example.com")
        self.slots = (
            BrowserSlot(
                "slot-1", BrowserSlotKind.OUTPUT, "output",
                "Assistant", "Current answer",
            ),
        )
        self.tracker = BrowserLifecycleTracker(
            self.database, clock=lambda: self.now,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def observation(
        self, *, sequence=1, revision=1, page_id=None, origin=None,
        page_url=None, conversation_id=None, context_id=None, model_id=None,
        observed_at=None,
    ):
        origin = origin or self.origin
        return BrowserObservation(
            browser_session_id=self.session_id,
            tab_id=self.tab_id,
            page_id=page_id or self.page_id,
            origin=origin,
            page_url=page_url or f"{origin.value}/chat",
            sequence=sequence,
            revision=revision,
            reason=BrowserObservationReason.OUTPUT_CHANGE,
            observed_at=observed_at or self.now,
            slots=self.slots,
            conversation_id=conversation_id or ConversationId("conversation-1"),
            context_id=context_id or ContextId("context-1"),
            model_id=model_id or ModelId("model-1"),
        )

    def test_first_observation_persists_event_and_outbox_atomically(self):
        observation = self.observation()
        result = self.tracker.record_observation(
            observation,
            workspace_id=self.workspace_id,
            outbox_destinations=("context-graph",),
        )
        self.assertFalse(result.duplicate)
        self.assertEqual(result.event.event_type, "browser.observation_received")
        self.assertEqual(result.event.sequence, 1)
        self.assertTrue(result.delta.page_changed)
        self.assertTrue(result.delta.conversation_changed)
        self.assertTrue(result.delta.context_changed)
        self.assertTrue(result.delta.model_changed)

        with self.database.transaction() as unit_of_work:
            events = unit_of_work.list_browser_observations_for_tab(self.tab_id)
            outbox = unit_of_work.connection.execute(
                "SELECT status FROM outbox WHERE event_id = ? AND destination = ?",
                (str(result.event.event_id), "context-graph"),
            ).fetchone()
        self.assertEqual(events, (result.event,))
        self.assertEqual(outbox["status"], "pending")

    def test_duplicate_delivery_is_idempotent_and_conflicting_replay_is_rejected(self):
        observation = self.observation()
        first = self.tracker.record_observation(
            observation, workspace_id=self.workspace_id,
        )
        duplicate = self.tracker.record_observation(
            observation, workspace_id=self.workspace_id,
        )
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(duplicate.event.event_id, first.event.event_id)

        conflicting = self.observation(
            page_url="https://example.com/different",
        )
        with self.assertRaises(BrowserSequenceConflict):
            self.tracker.record_observation(
                conflicting, workspace_id=self.workspace_id,
            )

    def test_source_sequence_and_page_revision_are_independent_monotonic_streams(self):
        first = self.tracker.record_observation(
            self.observation(sequence=10, revision=1),
            workspace_id=self.workspace_id,
        )
        second = self.tracker.record_observation(
            self.observation(
                sequence=12, revision=2,
                observed_at=self.now + timedelta(seconds=1),
            ),
            workspace_id=self.workspace_id,
        )
        self.assertEqual(first.event.sequence, 1)
        self.assertEqual(second.event.sequence, 2)
        with self.assertRaises(StaleBrowserObservation):
            self.tracker.record_observation(
                self.observation(sequence=11, revision=3),
                workspace_id=self.workspace_id,
            )
        with self.assertRaises(StaleBrowserObservation):
            self.tracker.record_observation(
                self.observation(sequence=13, revision=2),
                workspace_id=self.workspace_id,
            )

    def test_model_change_does_not_imply_new_conversation_or_context(self):
        self.tracker.record_observation(
            self.observation(), workspace_id=self.workspace_id,
        )
        changed_model = self.tracker.record_observation(
            self.observation(
                sequence=2, revision=2,
                model_id=ModelId("model-2"),
            ),
            workspace_id=self.workspace_id,
        )
        self.assertTrue(changed_model.delta.model_changed)
        self.assertFalse(changed_model.delta.conversation_changed)
        self.assertFalse(changed_model.delta.context_changed)
        self.assertTrue(changed_model.delta.context_preserved_on_model_change)

    def test_conversation_and_context_identity_changes_are_reported_separately(self):
        self.tracker.record_observation(
            self.observation(), workspace_id=self.workspace_id,
        )
        changed = self.tracker.record_observation(
            self.observation(
                sequence=2, revision=2,
                conversation_id=ConversationId("conversation-2"),
                context_id=ContextId("context-2"),
            ),
            workspace_id=self.workspace_id,
        )
        self.assertTrue(changed.delta.conversation_changed)
        self.assertTrue(changed.delta.context_changed)
        self.assertFalse(changed.delta.model_changed)
        self.assertEqual(
            changed.delta.previous_conversation_id,
            ConversationId("conversation-1"),
        )
        self.assertEqual(
            changed.delta.previous_context_id,
            ContextId("context-1"),
        )

    def test_new_page_requires_revision_one_and_can_change_origin(self):
        self.tracker.record_observation(
            self.observation(), workspace_id=self.workspace_id,
        )
        with self.assertRaises(StaleBrowserObservation):
            self.tracker.record_observation(
                self.observation(
                    sequence=2, revision=2, page_id=PageId("page-2"),
                    origin=BrowserOrigin("https://other.example"),
                    page_url="https://other.example/new",
                ),
                workspace_id=self.workspace_id,
            )
        changed_page = self.tracker.record_observation(
            self.observation(
                sequence=2, revision=1, page_id=PageId("page-2"),
                origin=BrowserOrigin("https://other.example"),
                page_url="https://other.example/new",
            ),
            workspace_id=self.workspace_id,
        )
        self.assertTrue(changed_page.delta.page_changed)
        self.assertEqual(changed_page.delta.previous_page_id, self.page_id)

    def test_tab_workspace_and_browser_session_bindings_are_stable(self):
        self.tracker.record_observation(
            self.observation(), workspace_id=self.workspace_id,
        )
        with self.assertRaises(BrowserLifecycleError):
            self.tracker.record_observation(
                self.observation(sequence=2, revision=2),
                workspace_id=WorkspaceId("workspace-2"),
            )
        other_session = BrowserObservation(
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
        with self.assertRaises(BrowserSessionConflict):
            self.tracker.record_observation(
                other_session, workspace_id=self.workspace_id,
            )

    def test_session_state_rehydrates_from_durable_event_store(self):
        observation = self.observation(sequence=7, revision=1)
        self.tracker.record_observation(
            observation, workspace_id=self.workspace_id,
        )
        restored = BrowserLifecycleTracker(
            self.database, clock=lambda: self.now,
        ).restore_session_state(self.session_id, self.tab_id)
        self.assertEqual(restored.current_observation, observation)

        next_observation = self.observation(sequence=8, revision=2)
        restored.accept_observation(next_observation)
        self.assertEqual(restored.current_observation, next_observation)

    def test_restore_rejects_wrong_browser_session(self):
        self.tracker.record_observation(
            self.observation(), workspace_id=self.workspace_id,
        )
        with self.assertRaises(BrowserSessionConflict):
            self.tracker.restore_session_state(
                BrowserSessionId("b" * 32), self.tab_id,
            )

    def test_browser_event_history_is_bounded_and_ordered(self):
        for sequence in range(1, 4):
            self.tracker.record_observation(
                self.observation(sequence=sequence, revision=sequence),
                workspace_id=self.workspace_id,
            )
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.list_browser_observations_for_tab(
                self.tab_id, after_sequence=1, limit=1,
            )
            latest = unit_of_work.latest_browser_observation_for_tab(self.tab_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].sequence, 2)
        self.assertEqual(latest.sequence, 3)


if __name__ == "__main__":
    unittest.main()
