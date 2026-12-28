import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from age_new.browser_ingress import (
    BrowserIngressError,
    BrowserObservationIngress,
    BrowserObservationProjectionBuilder,
    _recover_context_graph_before_serving,
    create_browser_ingress_server,
    main,
)
from age_new.persistence import GraphProjectionRebuilder, SQLiteDatabase
from age_new.domain.ids import AgentId, ContextId, ConversationId, ModelId, PageId, TabId, WorkspaceId
from age_new.domain.agents import AgentState
from age_new.agent_runtime import AgentRuntime, AgentScopeConflict
from age_new.domain.graph import ScopeRef, ScopeType


class BrowserObservationIngressTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "age-new.sqlite3")
        self.database.initialize()
        self.ingress = BrowserObservationIngress(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
        )
        self.payload = {
            "browser_session_id": "c" * 32,
            "tab_id": "browser-tab-7",
            "page_id": "document-1",
            "origin": "https://example.com",
            "page_url": "https://example.com/chat",
            "sequence": 1,
            "revision": 1,
            "reason": "output_change",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "slots": [
                {
                    "slot_ref": "slot-1",
                    "kind": "input",
                    "role": "input",
                    "label": "Password",
                    "text": "[REDACTED]",
                    "sensitive": True,
                },
                {
                    "slot_ref": "slot-2",
                    "kind": "output",
                    "role": "output",
                    "label": "Assistant response",
                    "text": "Ready",
                    "sensitive": False,
                },
            ],
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def accept(self, payload=None, *, origin=None, authorization=None, ingress=None):
        return (ingress or self.ingress).accept(
            self.payload if payload is None else payload,
            origin=origin or "chrome-extension://" + "a" * 32,
            authorization=authorization or "Bearer " + "pairing-token-" + "b" * 48,
        )

    def control_context(self, signal, operation_id, *, source_id="1" * 32, ingress=None):
        return (ingress or self.ingress).control_context(
            {
                "context_source_id": source_id,
                "signal": signal,
                "operation_id": operation_id,
            },
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + "pairing-token-" + "b" * 48,
        )

    def test_injected_agent_runtime_is_shared_and_database_scoped(self):
        agent_runtime = AgentRuntime(self.database)
        ingress = BrowserObservationIngress(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
            agent_runtime=agent_runtime,
        )
        self.assertIs(ingress._agent_runtime, agent_runtime)

        other_database = SQLiteDatabase(Path(self.temp_dir.name) / "other.sqlite3")
        with self.assertRaisesRegex(ValueError, "must use the ingress database"):
            BrowserObservationIngress(
                other_database,
                extension_id="a" * 32,
                pairing_token="pairing-token-" + "b" * 48,
                workspace_id=WorkspaceId("workspace-test"),
                agent_runtime=agent_runtime,
            )

    def test_authenticated_observation_is_durably_appended_with_redaction(self):
        observation = self.accept()
        self.assertEqual(observation.sequence, 1)
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn("password-value", row["payload_json"])
        self.assertIn("[REDACTED]", row["payload_json"])

    def test_freshness_survives_ingress_reconstruction(self):
        self.accept()
        restarted = BrowserObservationIngress(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
        )
        with self.assertRaisesRegex(ValueError, "sequence is duplicate or stale"):
            self.accept(ingress=restarted)

    def test_rejects_legacy_unscoped_history_instead_of_resetting_freshness(self):
        from age_new.domain import DomainEvent, TabId

        legacy = DomainEvent.now(
            event_type="browser.observation_received",
            sequence=1,
            tab_id=TabId("browser-tab-7"),
            page_id=PageId("document-legacy"),
            payload={"browser_session_id": "c" * 32},
        )
        with self.database.transaction() as unit:
            unit.append_event(legacy)
        with self.assertRaisesRegex(BrowserIngressError, "unscoped_browser_history_requires_workspace_reconciliation"):
            self.accept()

    def test_rejects_wrong_extension_origin_and_pairing_credential(self):
        with self.assertRaisesRegex(BrowserIngressError, "untrusted_extension_origin"):
            self.ingress.accept(
                self.payload,
                origin="chrome-extension://" + "d" * 32,
                authorization="Bearer " + "pairing-token-" + "b" * 48,
            )
        with self.assertRaisesRegex(BrowserIngressError, "invalid_pairing_credential"):
            self.ingress.accept(
                self.payload,
                origin="chrome-extension://" + "a" * 32,
                authorization="Bearer wrong",
            )

    def test_rejects_unredacted_sensitive_slot(self):
        payload = dict(self.payload)
        payload["slots"] = [dict(self.payload["slots"][0], text="actual-secret", sensitive=False)]
        with self.assertRaisesRegex(BrowserIngressError, "invalid_observation_payload"):
            self.accept(payload)


    def test_observation_event_and_graph_projection_use_only_configured_workspace(self):
        self.accept()
        with self.database.transaction() as unit:
            event = unit.connection.execute(
                "SELECT workspace_id, tab_id, page_id FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
            self.assertEqual(event["workspace_id"], "workspace-test")
            self.assertEqual(event["tab_id"], "browser-tab-7")
            self.assertEqual(event["page_id"], "document-1")
            nodes = unit.graph.list_nodes(
                unit.connection,
                ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-test")),
            )
            self.assertEqual(
                {node.node_type.value for node in nodes},
                {"Workspace", "BrowserTab", "Page", "Observation", "Event"},
            )
            self.assertEqual(
                unit.connection.execute("SELECT COUNT(*) FROM graph_projection_receipts").fetchone()[0],
                2,
            )

    def test_explicit_conversation_reference_creates_scoped_conversation_and_primary_tab_agent(self):
        payload = dict(self.payload)
        payload["conversation_ref"] = "thread-123"
        observation = self.accept(payload)
        self.assertIsNotNone(observation.conversation_id)
        self.assertTrue(str(observation.conversation_id).startswith("web-"))
        self.assertNotEqual(str(observation.conversation_id), "thread-123")

        agents = AgentRuntime(self.database).list_agents(
            WorkspaceId("workspace-test"),
            observation.tab_id,
            observation.conversation_id,
        )
        self.assertEqual(len(agents), 1)
        self.assertTrue(agents[0].agent.contract.is_primary)
        self.assertEqual(agents[0].agent.contract.conversation_id, observation.conversation_id)

        with self.database.transaction() as unit:
            event = unit.connection.execute(
                "SELECT conversation_id, payload_json FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
            self.assertEqual(event["conversation_id"], str(observation.conversation_id))
            self.assertNotIn("thread-123", event["payload_json"])
            nodes = unit.graph.list_nodes(
                unit.connection,
                ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-test")),
            )
            self.assertEqual(
                sum(node.node_type.value == "Conversation" for node in nodes), 1,
            )

    def test_primary_tab_agent_is_idempotent_and_conversation_scope_conflicts_are_rejected(self):
        payload = dict(self.payload)
        payload["conversation_ref"] = "thread-123"
        first = self.accept(payload)
        second_payload = dict(payload)
        second_payload["sequence"] = 2
        second_payload["revision"] = 2
        second_payload["observed_at"] = datetime.now(timezone.utc).isoformat()
        second = self.accept(second_payload)
        self.assertEqual(first.conversation_id, second.conversation_id)
        self.assertEqual(
            len(AgentRuntime(self.database).list_agents(
                WorkspaceId("workspace-test"), first.tab_id, first.conversation_id,
            )),
            1,
        )

        other_tab = dict(self.payload)
        other_tab["tab_id"] = "browser-tab-8"
        other_tab["page_id"] = "document-2"
        other_tab["conversation_ref"] = "thread-123"
        with self.database.transaction() as unit:
            before = unit.connection.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()[0]
        with self.assertRaises(AgentScopeConflict):
            self.accept(other_tab)
        with self.database.transaction() as unit:
            after = unit.connection.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()[0]
        self.assertEqual(after, before)

    def test_conversation_identity_survives_event_replay_without_persisting_raw_reference(self):
        payload = dict(self.payload)
        payload["conversation_ref"] = "thread-123"
        accepted = self.accept(payload)
        restarted = BrowserObservationIngress(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
        )
        with self.assertRaisesRegex(ValueError, "sequence is duplicate or stale"):
            self.accept(ingress=restarted)
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
        self.assertNotIn("thread-123", row["payload_json"])
        self.assertIn(str(accepted.conversation_id), row["payload_json"])

    def test_user_controlled_context_lifecycle_is_authenticated_idempotent_and_durable(self):
        started = self.control_context("started", "a" * 32)
        self.assertEqual(self.control_context("started", "a" * 32), started)
        reset = self.control_context("reset", "b" * 32)
        self.assertNotEqual(started, reset)
        terminated = self.control_context("terminated", "c" * 32)
        self.assertEqual(terminated, reset)
        with self.assertRaisesRegex(BrowserIngressError, "context_reset_requires_active_lineage"):
            self.control_context("reset", "d" * 32)
        restarted = self.control_context("started", "e" * 32)
        self.assertNotEqual(restarted, terminated)

        # The durable lifecycle event, not extension memory, remains authoritative.
        restarted_database = SQLiteDatabase(self.database.path)
        restarted_database.initialize()
        restarted_ingress = BrowserObservationIngress(
            restarted_database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
        )
        with restarted_database.transaction() as unit:
            rows = unit.connection.execute(
                "SELECT event_type, context_id, payload_json FROM events "
                "WHERE event_type IN ('context.started', 'context.reset', 'context.terminated') "
                "ORDER BY rowid"
            ).fetchall()
        self.assertEqual(
            [row["event_type"] for row in rows],
            ["context.started", "context.reset", "context.terminated", "context.started"],
        )
        self.assertEqual([row["context_id"] for row in rows],
                         [str(started), str(reset), str(terminated), str(restarted)])
        for row in rows:
            payload = json.loads(row["payload_json"])
            self.assertNotIn("1" * 32, row["payload_json"])
            self.assertEqual(payload["provenance"], "user_controlled_extension_signal")
            self.assertEqual(payload["trigger"], "explicit_user_action")
            self.assertEqual(len(payload["observation_source_id"]), 64)
        self.assertEqual(
            restarted_ingress._observation_source_id("1" * 32),
            json.loads(rows[0]["payload_json"])["observation_source_id"],
        )

    def test_user_controlled_context_lifecycle_rejects_bad_auth_schema_and_operation_reuse(self):
        payload = {
            "context_source_id": "1" * 32,
            "signal": "started",
            "operation_id": "a" * 32,
        }
        with self.assertRaisesRegex(BrowserIngressError, "untrusted_extension_origin"):
            self.ingress.control_context(
                payload, origin="chrome-extension://" + "d" * 32,
                authorization="Bearer " + "pairing-token-" + "b" * 48,
            )
        with self.assertRaisesRegex(BrowserIngressError, "invalid_context_lifecycle_schema"):
            self.ingress.control_context(
                {**payload, "unexpected": True},
                origin="chrome-extension://" + "a" * 32,
                authorization="Bearer " + "pairing-token-" + "b" * 48,
            )
        self.control_context("started", "a" * 32)
        with self.assertRaisesRegex(BrowserIngressError, "context_lifecycle_operation_conflict"):
            self.control_context("reset", "a" * 32)

    def test_observed_context_lineage_is_source_scoped_durable_and_explicitly_reset(self):
        first = dict(self.payload)
        first.update({"context_source_id": "1" * 32, "context_signal": "started"})
        accepted_first = self.accept(first)
        self.assertIsNotNone(accepted_first.context_id)

        # A new tab, page, conversation and model remain in the same source lineage.
        second = dict(first)
        second.pop("context_signal")
        second.update({
            "browser_session_id": "d" * 32, "tab_id": "browser-tab-8",
            "page_id": "document-2", "sequence": 1, "revision": 1,
            "conversation_ref": "another-conversation", "model_id": "model-b",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        })
        accepted_second = self.accept(second)
        self.assertEqual(accepted_first.context_id, accepted_second.context_id)

        # A validated reset is a typed event and rotates only this source lineage.
        reset = dict(second)
        reset.update({
            "sequence": 2, "revision": 2, "context_signal": "reset",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        })
        accepted_reset = self.accept(reset)
        self.assertNotEqual(accepted_second.context_id, accepted_reset.context_id)

        continued = dict(reset)
        continued.pop("context_signal")
        continued.update({"sequence": 3, "revision": 3,
                          "observed_at": datetime.now(timezone.utc).isoformat()})
        accepted_continued = self.accept(continued)
        self.assertEqual(accepted_reset.context_id, accepted_continued.context_id)

        terminated = dict(continued)
        terminated.update({"sequence": 4, "revision": 4, "context_signal": "terminated",
                           "observed_at": datetime.now(timezone.utc).isoformat()})
        accepted_terminated = self.accept(terminated)
        self.assertEqual(accepted_reset.context_id, accepted_terminated.context_id)

        after_termination = dict(terminated)
        after_termination.pop("context_signal")
        after_termination.update({"sequence": 5, "revision": 5,
                                  "observed_at": datetime.now(timezone.utc).isoformat()})
        self.assertIsNone(self.accept(after_termination).context_id)

        restarted_lineage = dict(after_termination)
        restarted_lineage.update({"sequence": 6, "revision": 6, "context_signal": "started",
                                  "observed_at": datetime.now(timezone.utc).isoformat()})
        accepted_restarted_lineage = self.accept(restarted_lineage)
        self.assertNotEqual(accepted_terminated.context_id, accepted_restarted_lineage.context_id)

        # The Event Store is the durable lineage source across a fresh SQLite facade.
        restarted_database = SQLiteDatabase(self.database.path)
        restarted_database.initialize()
        restarted = BrowserObservationIngress(
            restarted_database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
        )
        after_restart = dict(self.payload)
        after_restart.update({
            "browser_session_id": "f" * 32, "tab_id": "browser-tab-10",
            "page_id": "document-after-restart",
            "context_source_id": "1" * 32,
        })
        accepted_after_restart = restarted.accept(
            after_restart,
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + "pairing-token-" + "b" * 48,
        )
        self.assertEqual(accepted_restarted_lineage.context_id, accepted_after_restart.context_id)

        # A different pairing cannot claim the first pairing's context lineage.
        rotated_token = "rotated-pairing-" + "c" * 48
        other_ingress = BrowserObservationIngress(
            restarted_database,
            extension_id="a" * 32,
            pairing_token=rotated_token,
            workspace_id=WorkspaceId("workspace-test"),
        )
        other_source = dict(self.payload)
        other_source.update({
            "browser_session_id": "a" * 32, "tab_id": "browser-tab-11",
            "page_id": "document-other-pairing",
            "context_source_id": "1" * 32, "context_signal": "started",
        })
        accepted_other_source = other_ingress.accept(
            other_source,
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + rotated_token,
        )
        self.assertNotEqual(accepted_restarted_lineage.context_id, accepted_other_source.context_id)

        with restarted_database.transaction() as unit:
            lifecycle = unit.connection.execute(
                "SELECT event_type, context_id, payload_json FROM events "
                "WHERE event_type IN ('context.started', 'context.reset', 'context.terminated') ORDER BY rowid",
            ).fetchall()
            first_source_id = json.loads(lifecycle[0]["payload_json"])["observation_source_id"]
            first_source_lifecycle = [
                row for row in lifecycle
                if json.loads(row["payload_json"]).get("observation_source_id") == first_source_id
            ]
            self.assertEqual(
                [row["event_type"] for row in first_source_lifecycle],
                ["context.started", "context.reset", "context.terminated", "context.started"],
            )
            self.assertEqual(first_source_lifecycle[0]["context_id"], str(accepted_first.context_id))
            self.assertEqual(first_source_lifecycle[1]["context_id"], str(accepted_reset.context_id))
            self.assertEqual(first_source_lifecycle[2]["context_id"], str(accepted_terminated.context_id))
            self.assertNotIn("1" * 32, first_source_lifecycle[0]["payload_json"])
            self.assertIn("authenticated_browser_extension_signal", first_source_lifecycle[0]["payload_json"])

        # A new source without an explicit start is deliberately unknown.
        unknown = dict(self.payload)
        unknown.update({"browser_session_id": "e" * 32, "tab_id": "browser-tab-9",
                        "context_source_id": "2" * 32})
        self.assertIsNone(restarted.accept(
            unknown,
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + "pairing-token-" + "b" * 48,
        ).context_id)

    def test_context_and_model_identity_survive_ingress_event_and_graph_rebuild(self):
        payload = dict(self.payload)
        payload["conversation_ref"] = "thread-identity"
        payload["context_id"] = "context-identity-1"
        payload["model_id"] = "model-identity-a"

        accepted = self.accept(payload)
        self.assertEqual(accepted.context_id, ContextId("context-identity-1"))
        self.assertEqual(accepted.model_id, ModelId("model-identity-a"))

        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT * FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
            event = unit.events._from_row(row)
            self.assertEqual(event.context_id, accepted.context_id)
            self.assertEqual(event.model_id, accepted.model_id)
            payload_record = json.loads(row["payload_json"])
            self.assertEqual(payload_record["context_provenance"], "application")
            self.assertNotIn("context_source_id", payload_record)
            self.assertEqual(event.conversation_id, accepted.conversation_id)
            self.assertNotIn("thread-identity", row["payload_json"])
            self.assertIn(str(accepted.context_id), row["payload_json"])
            self.assertIn(str(accepted.model_id), row["payload_json"])

            nodes = unit.graph.list_nodes(
                unit.connection,
                ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-test")),
            )
            node_types = {node.node_type.value for node in nodes}
            self.assertIn("Context", node_types)
            self.assertIn("Model", node_types)

        GraphProjectionRebuilder(self.database).rebuild(
            BrowserObservationProjectionBuilder(), builder_version=1,
        )
        with self.database.transaction() as unit:
            rebuilt_nodes = unit.graph.list_nodes(
                unit.connection,
                ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-test")),
            )
            rebuilt_refs = {node.canonical_ref for node in rebuilt_nodes}
            self.assertIn("context:context-identity-1", rebuilt_refs)
            self.assertIn("model:model-identity-a", rebuilt_refs)

    def test_model_switch_preserves_context_node_across_ingress_events(self):
        first = dict(self.payload)
        first.update({
            "conversation_ref": "thread-model-switch",
            "context_id": "context-stable",
            "model_id": "model-a",
        })
        accepted_first = self.accept(first)

        second = dict(first)
        second.update({
            "sequence": 2,
            "revision": 2,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "model_id": "model-b",
        })
        accepted_second = self.accept(second)

        self.assertEqual(accepted_first.context_id, accepted_second.context_id)
        self.assertNotEqual(accepted_first.model_id, accepted_second.model_id)

        with self.database.transaction() as unit:
            nodes = unit.graph.list_nodes(
                unit.connection,
                ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-test")),
            )
            context_nodes = [node for node in nodes if node.node_type.value == "Context"]
            model_nodes = [node for node in nodes if node.node_type.value == "Model"]
            self.assertEqual(len(context_nodes), 1)
            self.assertEqual(context_nodes[0].canonical_ref, "context:context-stable")
            self.assertEqual(
                {node.canonical_ref for node in model_nodes},
                {"model:model-a", "model:model-b"},
            )
            identities = unit.connection.execute(
                "SELECT context_id, model_id FROM events "
                "WHERE event_type = ? ORDER BY sequence",
                ("browser.observation_received",),
            ).fetchall()
            self.assertEqual(
                [(row["context_id"], row["model_id"]) for row in identities],
                [("context-stable", "model-a"), ("context-stable", "model-b")],
            )

    def test_page_and_conversation_lifecycles_remain_independent_after_restart_and_rebuild(self):
        first = dict(self.payload)
        first.update({
            "conversation_ref": "thread-continuity-a",
            "context_id": "context-continuity",
            "model_id": "model-continuity",
        })
        first_observation = self.accept(first)

        # A new document lifecycle must not imply a new conversation/context.
        second = dict(first)
        second.update({
            "page_id": "document-2",
            "sequence": 2,
            "revision": 1,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        })
        second_observation = self.accept(second)

        # A new conversation on the same page must not create another Page node.
        third = dict(second)
        third.update({
            "conversation_ref": "thread-continuity-b",
            "sequence": 3,
            "revision": 2,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        })
        third_observation = self.accept(third)

        self.assertEqual(first_observation.conversation_id, second_observation.conversation_id)
        self.assertEqual(second_observation.page_id, third_observation.page_id)
        self.assertNotEqual(second_observation.conversation_id, third_observation.conversation_id)
        self.assertEqual(first_observation.context_id, third_observation.context_id)
        self.assertEqual(first_observation.model_id, third_observation.model_id)

        database_path = self.database.path
        restarted = SQLiteDatabase(database_path)
        restarted.initialize()
        self.database = restarted
        rebuilt = _recover_context_graph_before_serving(restarted)
        self.assertIsNotNone(rebuilt)

        with restarted.transaction() as unit:
            rows = unit.connection.execute(
                "SELECT sequence, page_id, conversation_id, context_id, model_id "
                "FROM events WHERE event_type = ? ORDER BY sequence ASC",
                ("browser.observation_received",),
            ).fetchall()
            self.assertEqual(
                [(row["sequence"], row["page_id"], row["conversation_id"]) for row in rows],
                [
                    (1, "document-1", str(first_observation.conversation_id)),
                    (2, "document-2", str(first_observation.conversation_id)),
                    (3, "document-2", str(third_observation.conversation_id)),
                ],
            )
            self.assertEqual(
                {(row["context_id"], row["model_id"]) for row in rows},
                {("context-continuity", "model-continuity")},
            )
            nodes = unit.graph.list_nodes(
                unit.connection,
                ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-test")),
            )
            page_refs = {node.canonical_ref for node in nodes if node.node_type.value == "Page"}
            conversation_refs = {
                node.canonical_ref for node in nodes if node.node_type.value == "Conversation"
            }
            context_refs = {node.canonical_ref for node in nodes if node.node_type.value == "Context"}
            model_refs = {node.canonical_ref for node in nodes if node.node_type.value == "Model"}
            self.assertEqual(len(page_refs), 2)
            self.assertEqual(len(conversation_refs), 2)
            self.assertEqual(page_refs, {
                "browser-page:workspace-test:browser-tab-7:document-1",
                "browser-page:workspace-test:browser-tab-7:document-2",
            })
            self.assertEqual(conversation_refs, {
                f"conversation:{first_observation.conversation_id}",
                f"conversation:{third_observation.conversation_id}",
            })
            self.assertEqual(context_refs, {"context:context-continuity"})
            self.assertEqual(model_refs, {"model:model-continuity"})
        self.assertTrue(GraphProjectionRebuilder(restarted).is_current())

    def test_missing_explicit_conversation_identity_does_not_create_tab_agent(self):
        observation = self.accept()
        self.assertIsNone(observation.conversation_id)
        self.assertEqual(
            AgentRuntime(self.database).list_agents(
                WorkspaceId("workspace-test"), observation.tab_id,
                ConversationId("unavailable"),
            ),
            (),
        )

    def test_subsequent_observations_reuse_lifecycle_nodes_and_append_new_observation_nodes(self):
        self.accept()
        next_payload = dict(self.payload)
        next_payload["sequence"] = 2
        next_payload["revision"] = 2
        next_payload["observed_at"] = datetime.now(timezone.utc).isoformat()
        self.accept(next_payload)
        with self.database.transaction() as unit:
            generation_id = unit.graph.active_generation_id(unit.connection)
            count = unit.connection.execute(
                "SELECT node_type, COUNT(*) AS n FROM graph_generation_nodes "
                "WHERE generation_id = ? GROUP BY node_type",
                (generation_id,),
            ).fetchall()
            counts = {row["node_type"]: row["n"] for row in count}
            # Canonical Event nodes are persisted alongside browser-specific nodes.
            self.assertEqual(counts, {
                "Workspace": 1, "BrowserTab": 1, "Page": 1, "Observation": 2, "Event": 2,
            })
            self.assertEqual(
                unit.connection.execute("SELECT COUNT(*) FROM graph_projection_receipts").fetchone()[0],
                4,
            )

        rebuilt = GraphProjectionRebuilder(self.database).rebuild(
            BrowserObservationProjectionBuilder(), builder_version=2, page_size=1,
        )
        with self.database.transaction() as unit:
            generation_id = unit.graph.active_generation_id(unit.connection)
            rebuilt_counts = {
                row["node_type"]: row["n"]
                for row in unit.connection.execute(
                    "SELECT node_type, COUNT(*) AS n FROM graph_generation_nodes "
                    "WHERE generation_id = ? GROUP BY node_type",
                    (generation_id,),
                ).fetchall()
            }
        self.assertEqual(rebuilt.generation_id, generation_id)
        self.assertEqual(rebuilt_counts, {
            "Workspace": 1, "BrowserTab": 1, "Page": 1, "Observation": 2, "Event": 2,
        })

    def test_startup_does_not_bind_http_server_when_graph_recovery_fails(self):
        environment = {
            "AGE_NEW_DB_PATH": "/tmp/age-new-test.sqlite3",
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": "/tmp/age-new-test/tombstones.jsonl",
            "AGE_NEW_EXTENSION_ID": "a" * 32,
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": "b" * 48,
            "AGE_NEW_WORKSPACE_ID": "workspace-test",
        }
        database = Mock()

        with (
            patch.dict(os.environ, environment, clear=False),
            patch("age_new.core_runtime.TombstoneJournal"),
            patch("age_new.core_runtime.SQLiteDatabase", return_value=database),
            patch("age_new.core_runtime._recover_context_graph", side_effect=RuntimeError("projection replay failed")) as recover,
            patch("age_new.core_runtime._create_browser_ingress_server") as create_server,
        ):
            with self.assertRaisesRegex(RuntimeError, "projection replay failed"):
                main()

        database.initialize.assert_called_once()
        recover.assert_called_once_with(database)
        create_server.assert_not_called()

    def test_loopback_health_endpoint_reports_runtime_readiness_without_credentials(self):
        server = create_browser_ingress_server(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
            port=0,
            health_provider=lambda: {"status": "ready"},
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/health"
            with urllib.request.urlopen(url, timeout=3) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()), {"status": "ready"})
                self.assertEqual(response.headers.get("Cache-Control"), "no-store")

            spoofed = urllib.request.Request(url, headers={"Host": "example.com"})
            with self.assertRaises(urllib.error.HTTPError) as forbidden:
                urllib.request.urlopen(spoofed, timeout=3)
            self.assertEqual(forbidden.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)

        unavailable_server = create_browser_ingress_server(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
            port=0,
            health_provider=lambda: {"status": "failed"},
        )
        unavailable_worker = threading.Thread(
            target=unavailable_server.serve_forever, daemon=True,
        )
        unavailable_worker.start()
        try:
            unavailable_url = (
                f"http://127.0.0.1:{unavailable_server.server_address[1]}/health"
            )
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(unavailable_url, timeout=3)
            self.assertEqual(error.exception.code, 503)
            self.assertEqual(json.loads(error.exception.read()), {"status": "failed"})
        finally:
            unavailable_server.shutdown()
            unavailable_server.server_close()
            unavailable_worker.join(timeout=3)

    def test_loopback_http_ingress_persists_and_rebuilds_context_graph(self):
        server = create_browser_ingress_server(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
            port=0,
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/v1/browser/observations"
            request = urllib.request.Request(
                url,
                data=json.dumps(self.payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": "chrome-extension://" + "a" * 32,
                    "Authorization": "Bearer " + "pairing-token-" + "b" * 48,
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                self.assertEqual(response.status, 202)
                self.assertIs(json.loads(response.read())["accepted"], True)
                self.assertEqual(
                    response.headers.get("Access-Control-Allow-Origin"),
                    "chrome-extension://" + "a" * 32,
                )
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)

        database_path = self.database.path
        node_columns = (
            "node_id, node_type, schema_version, canonical_ref, scope_type, "
            "scope_id, created_at, observed_at, valid_from, valid_until, lifecycle_state"
        )
        edge_columns = (
            "edge_id, edge_type, from_node, to_node, scope_type, scope_id, "
            "schema_version, observed_at, source_ref, evidence_grade, valid_from, "
            "valid_until, supersedes_edge_id, lifecycle_state"
        )
        with self.database.transaction() as unit:
            event = unit.connection.execute(
                "SELECT event_id, event_type FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
            self.assertIsNotNone(event)
            self.assertEqual(event["event_type"], "browser.observation_received")
            original_generation = unit.graph.active_generation_id(unit.connection)
            original_nodes = tuple(
                tuple(row) for row in unit.connection.execute(
                    f"SELECT {node_columns} FROM graph_generation_nodes "
                    "WHERE generation_id = ? ORDER BY node_id",
                    (original_generation,),
                ).fetchall()
            )
            original_edges = tuple(
                tuple(row) for row in unit.connection.execute(
                    f"SELECT {edge_columns} FROM graph_generation_edges "
                    "WHERE generation_id = ? ORDER BY edge_id",
                    (original_generation,),
                ).fetchall()
            )
            self.assertEqual(len(original_nodes), 5)
            self.assertEqual(len(original_edges), 3)
            self.assertTrue(all(
                row[8] == f"event:{event['event_id']}" for row in original_edges
            ))

        restarted_database = SQLiteDatabase(database_path)
        restarted_database.initialize()
        self.database = restarted_database
        rebuilt = _recover_context_graph_before_serving(restarted_database)
        self.assertIsNotNone(rebuilt)
        self.assertIsNone(_recover_context_graph_before_serving(restarted_database))

        with restarted_database.transaction() as unit:
            active_generation = unit.graph.active_generation_id(unit.connection)
            self.assertEqual(active_generation, rebuilt.generation_id)
            self.assertNotEqual(active_generation, original_generation)
            rebuilt_nodes = tuple(
                tuple(row) for row in unit.connection.execute(
                    f"SELECT {node_columns} FROM graph_generation_nodes "
                    "WHERE generation_id = ? ORDER BY node_id",
                    (active_generation,),
                ).fetchall()
            )
            rebuilt_edges = tuple(
                tuple(row) for row in unit.connection.execute(
                    f"SELECT {edge_columns} FROM graph_generation_edges "
                    "WHERE generation_id = ? ORDER BY edge_id",
                    (active_generation,),
                ).fetchall()
            )
            self.assertEqual(rebuilt_nodes, original_nodes)
            self.assertEqual(rebuilt_edges, original_edges)
            receipt_count = unit.connection.execute(
                "SELECT COUNT(*) FROM graph_generation_event_receipts "
                "WHERE generation_id = ?",
                (active_generation,),
            ).fetchone()[0]
            self.assertEqual(receipt_count, 1)
            generation = unit.connection.execute(
                "SELECT state, source_event_count, content_hash "
                "FROM graph_projection_generations WHERE generation_id = ?",
                (active_generation,),
            ).fetchone()
            self.assertEqual(generation["state"], "active")
            self.assertEqual(generation["source_event_count"], 1)
            self.assertTrue(generation["content_hash"])
            self.assertEqual(
                unit.connection.execute(
                    "SELECT COUNT(*) FROM events WHERE event_type = ?",
                    ("browser.observation_received",),
                ).fetchone()[0],
                1,
            )

    def test_rejects_unknown_fields_and_invalid_session_identity(self):
        payload = dict(self.payload, untrusted_extra="value")
        with self.assertRaisesRegex(BrowserIngressError, "invalid_observation_schema"):
            self.accept(payload)
        payload = dict(self.payload, browser_session_id="not-a-session")
        with self.assertRaisesRegex(BrowserIngressError, "invalid_browser_session_id"):
            self.accept(payload)


    def test_tab_close_suspends_all_agents_atomically_and_is_idempotent(self):
        payload = dict(self.payload, conversation_ref="thread-close")
        observation = self.accept(payload)
        runtime = AgentRuntime(self.database)
        primary = runtime.list_agents(
            WorkspaceId("workspace-test"), observation.tab_id,
            observation.conversation_id,
        )[0]
        child = runtime.create_subordinate_agent(
            primary.agent.contract.agent_id,
            agent_id=AgentId("tab-close-child"),
            capability_refs=("context.read",),
        )
        suspended_count = self.ingress.close_tab(
            {"tab_id": str(observation.tab_id), "browser_session_id": str(observation.browser_session_id)},
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + "pairing-token-" + "b" * 48,
        )
        self.assertEqual(suspended_count, 2)
        records = runtime.list_agents(
            WorkspaceId("workspace-test"), observation.tab_id,
            observation.conversation_id,
        )
        self.assertEqual({record.agent.state for record in records}, {AgentState.SUSPENDED})
        self.assertEqual({record.agent.contract.agent_id for record in records},
                         {primary.agent.contract.agent_id, child.agent.contract.agent_id})
        repeated = self.ingress.close_tab(
            {"tab_id": str(observation.tab_id), "browser_session_id": str(observation.browser_session_id)},
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + "pairing-token-" + "b" * 48,
        )
        self.assertEqual(repeated, 0)
        with self.database.transaction() as unit:
            close_events = unit.connection.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'browser.tab_closed'"
            ).fetchone()[0]
        self.assertEqual(close_events, 1)

    def test_tab_close_rejects_stale_browser_session(self):
        payload = dict(self.payload, conversation_ref="thread-stale-close")
        first = self.accept(payload)
        next_payload = dict(payload)
        next_payload["browser_session_id"] = "d" * 32
        next_payload["sequence"] = 1
        next_payload["revision"] = 1
        next_payload["observed_at"] = datetime.now(timezone.utc).isoformat()
        self.accept(next_payload)
        with self.assertRaisesRegex(ValueError, "latest browser session"):
            self.ingress.close_tab(
                {"tab_id": str(first.tab_id), "browser_session_id": str(first.browser_session_id)},
                origin="chrome-extension://" + "a" * 32,
                authorization="Bearer " + "pairing-token-" + "b" * 48,
            )

    def test_tab_close_requires_same_origin_and_pairing_secret(self):
        with self.assertRaisesRegex(BrowserIngressError, "untrusted_extension_origin"):
            self.ingress.close_tab(
                {"tab_id": "browser-tab-7", "browser_session_id": "c" * 32},
                origin="chrome-extension://" + "d" * 32,
                authorization="Bearer " + "pairing-token-" + "b" * 48,
            )
        with self.assertRaisesRegex(BrowserIngressError, "invalid_pairing_credential"):
            self.ingress.close_tab(
                {"tab_id": "browser-tab-7", "browser_session_id": "c" * 32},
                origin="chrome-extension://" + "a" * 32,
                authorization="Bearer wrong",
            )

    def test_http_context_lifecycle_endpoint_persists_explicit_user_action(self):
        server = create_browser_ingress_server(
            self.database, extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"), port=0,
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            headers = {
                "Content-Type": "application/json",
                "Origin": "chrome-extension://" + "a" * 32,
                "Authorization": "Bearer " + "pairing-token-" + "b" * 48,
            }
            payload = {
                "context_source_id": "1" * 32,
                "signal": "started",
                "operation_id": "a" * 32,
            }
            request = urllib.request.Request(
                base_url + "/v1/browser/contexts/lifecycle",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers, method="POST",
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                self.assertEqual(response.status, 202)
                accepted = json.loads(response.read())
            self.assertTrue(accepted["accepted"])
            self.assertEqual(accepted["signal"], "started")
            self.assertTrue(accepted["context_id"])

            # Retrying the same operation is safe even if the first response was lost.
            with urllib.request.urlopen(request, timeout=3) as response:
                duplicate = json.loads(response.read())
            self.assertEqual(duplicate, accepted)

            invalid_transition = urllib.request.Request(
                base_url + "/v1/browser/contexts/lifecycle",
                data=json.dumps({
                    "context_source_id": "2" * 32,
                    "signal": "reset",
                    "operation_id": "c" * 32,
                }).encode("utf-8"),
                headers=headers, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as transition_error:
                urllib.request.urlopen(invalid_transition, timeout=3)
            self.assertEqual(transition_error.exception.code, 409)
            self.assertEqual(
                json.loads(transition_error.exception.read()),
                {"error": "context_reset_requires_active_lineage"},
            )
            with self.database.transaction() as unit:
                count = unit.connection.execute(
                    "SELECT COUNT(*) FROM events WHERE event_type = 'context.started'"
                ).fetchone()[0]
            self.assertEqual(count, 1)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)

    def test_http_tab_close_endpoint_authenticates_and_returns_suspension_count(self):
        payload = dict(self.payload, conversation_ref="thread-http-close")
        observation = self.accept(payload)
        server = create_browser_ingress_server(
            self.database, extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"), port=0,
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/v1/browser/tabs/closed",
                data=json.dumps({
                    "tab_id": str(observation.tab_id),
                    "browser_session_id": str(observation.browser_session_id),
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": "chrome-extension://" + "a" * 32,
                    "Authorization": "Bearer " + "pairing-token-" + "b" * 48,
                }, method="POST",
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                self.assertEqual(response.status, 202)
                body = json.loads(response.read())
                self.assertIs(body["accepted"], True)
                self.assertEqual(body["suspended_agents"], "1")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)



    def test_observation_from_closed_browser_session_cannot_reopen_suspended_agent(self):
        payload = dict(self.payload, conversation_ref="thread-closed-session")
        observation = self.accept(payload)
        self.ingress.close_tab(
            {"tab_id": str(observation.tab_id), "browser_session_id": str(observation.browser_session_id)},
            origin="chrome-extension://" + "a" * 32,
            authorization="Bearer " + "pairing-token-" + "b" * 48,
        )
        late_payload = dict(payload)
        late_payload["sequence"] = 2
        late_payload["revision"] = 2
        late_payload["observed_at"] = datetime.now(timezone.utc).isoformat()
        from age_new.browser_bridge import StaleBrowserObservation
        with self.assertRaisesRegex(StaleBrowserObservation, "already closed"):
            self.accept(late_payload)
        agents = AgentRuntime(self.database).list_agents(
            WorkspaceId("workspace-test"), observation.tab_id,
            observation.conversation_id,
        )
        self.assertEqual(len(agents), 1)
        self.assertEqual(agents[0].agent.state, AgentState.SUSPENDED)



    def test_http_stale_observation_and_stale_tab_close_have_distinct_error_codes(self):
        observation = self.accept()
        server = create_browser_ingress_server(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
            workspace_id=WorkspaceId("workspace-test"),
            port=0,
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            headers = {
                "Content-Type": "application/json",
                "Origin": "chrome-extension://" + "a" * 32,
                "Authorization": "Bearer " + "pairing-token-" + "b" * 48,
            }

            stale_observation_request = urllib.request.Request(
                base_url + "/v1/browser/observations",
                data=json.dumps(self.payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as observation_error:
                urllib.request.urlopen(stale_observation_request, timeout=3)
            self.assertEqual(observation_error.exception.code, 409)
            self.assertEqual(
                json.loads(observation_error.exception.read()),
                {"error": "stale_observation"},
            )

            stale_close_request = urllib.request.Request(
                base_url + "/v1/browser/tabs/closed",
                data=json.dumps({
                    "tab_id": str(observation.tab_id),
                    "browser_session_id": "d" * 32,
                }).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as close_error:
                urllib.request.urlopen(stale_close_request, timeout=3)
            self.assertEqual(close_error.exception.code, 409)
            self.assertEqual(
                json.loads(close_error.exception.read()),
                {"error": "stale_tab_close"},
            )
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
