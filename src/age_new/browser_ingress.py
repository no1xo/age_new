"""Authenticated loopback ingress for sanitized browser observations.

The browser is untrusted. Task-bound command handoff is exposed only when an
in-process BrowserCommandBroker is explicitly injected.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import os
import json
import re
from pathlib import Path
from typing import Any

from age_new.browser_command_broker import (
    AcceptedBrowserObservation, BrowserCommandBroker, BrowserCommandBrokerError,
)
from age_new.browser_bridge import (
    BrowserObservation,
    BrowserObservationReason,
    BrowserOrigin,
    BrowserSessionId,
    BrowserSlot,
    BrowserSlotKind,
    BrowserSessionState,
    StaleBrowserObservation,
)
from age_new.domain.events import DomainEvent
from age_new.domain.evidence import EvidenceGrade
from age_new.domain.graph import GraphEdge, GraphEdgeType, GraphNode, GraphNodeType, ScopeRef, ScopeType
from age_new.domain.ids import ContextId, ConversationId, GraphEdgeId, GraphNodeId, ModelId, PageId, TabId, WorkspaceId
from age_new.persistence import (
    GraphProjectionBatch, GraphProjectionRebuilder,
)
from age_new.agent_runtime import AgentRuntime, AgentScopeConflict
from age_new.persistence import SQLiteDatabase, TombstoneJournal

_EXTENSION_ID = re.compile(r"^[a-p]{32}$")
_SESSION_ID = re.compile(r"^[a-f0-9]{32}$")
_CONTEXT_SOURCE_ID = re.compile(r"^[a-f0-9]{32}$")
_SOURCE_ID = re.compile(r"^[a-f0-9]{64}$")
_MAX_BODY_BYTES = 64 * 1024
_EVENT_TYPE = "browser.observation_received"


class BrowserIngressError(ValueError):
    """A browser ingress request failed authentication or schema validation."""


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


class BrowserObservationIngress:
    """Authenticate, validate, freshness-check, and durably append observations."""

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        extension_id: str,
        pairing_token: str,
        workspace_id: WorkspaceId,
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be SQLiteDatabase")
        if not isinstance(extension_id, str) or not _EXTENSION_ID.fullmatch(extension_id):
            raise ValueError("extension_id must be a 32-character Chrome extension ID")
        if not isinstance(pairing_token, str) or len(pairing_token) < 32:
            raise ValueError("pairing_token must contain at least 32 characters")
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be an explicitly configured WorkspaceId")
        self._database = database
        self._workspace_id = workspace_id
        self._origin = f"chrome-extension://{extension_id}"
        self._token = pairing_token.encode("utf-8")

    def accept(
        self,
        payload: object,
        *,
        origin: str | None,
        authorization: str | None,
    ) -> BrowserObservation:
        return self.accept_with_receipt(
            payload, origin=origin, authorization=authorization,
        ).observation

    def accept_with_receipt(
        self,
        payload: object,
        *,
        origin: str | None,
        authorization: str | None,
    ) -> AcceptedBrowserObservation:
        if not isinstance(origin, str) or origin != self._origin:
            raise BrowserIngressError("untrusted_extension_origin")
        expected = "Bearer " + self._token.decode("utf-8")
        if not isinstance(authorization, str) or not hmac.compare_digest(
            authorization, expected
        ):
            raise BrowserIngressError("invalid_pairing_credential")
        observation = self._parse_observation(payload)
        context_source_id = payload.get("context_source_id")
        context_signal = payload.get("context_signal")
        source_id = (
            self._observation_source_id(context_source_id)
            if context_source_id is not None else None
        )

        # Rebuild the freshness cursor from the append-only event log inside the
        # same write transaction. This survives process restarts and prevents a
        # second ingress process from trusting a stale in-memory cursor.
        with self._database.transaction() as unit:
            unscoped_history = unit.connection.execute(
                """
                SELECT 1 FROM events
                WHERE event_type = ? AND tab_id = ? AND workspace_id IS NULL
                LIMIT 1
                """,
                (_EVENT_TYPE, str(observation.tab_id)),
            ).fetchone()
            if unscoped_history is not None:
                raise BrowserIngressError("unscoped_browser_history_requires_workspace_reconciliation")
            rows = unit.connection.execute(
                """
                SELECT * FROM events
                WHERE event_type = ? AND tab_id = ? AND workspace_id = ?
                ORDER BY sequence ASC, event_id ASC
                """,
                (_EVENT_TYPE, str(observation.tab_id), str(self._workspace_id)),
            ).fetchall()
            state = BrowserSessionState(
                observation.browser_session_id, observation.tab_id
            )
            for row in rows:
                event = unit.events._from_row(row)
                prior = event.payload
                if not prior or prior.get("browser_session_id") != str(
                    observation.browser_session_id
                ):
                    continue
                state.accept_observation(self._observation_from_event(event))
            closed_session = unit.connection.execute(
                """
                SELECT 1 FROM events
                WHERE event_type = 'browser.tab_closed' AND tab_id = ?
                  AND workspace_id = ?
                  AND json_extract(payload_json, '$.browser_session_id') = ?
                LIMIT 1
                """,
                (
                    str(observation.tab_id), str(self._workspace_id),
                    str(observation.browser_session_id),
                ),
            ).fetchone()
            if closed_session is not None:
                raise StaleBrowserObservation("browser session is already closed")
            state.accept_observation(observation)
            context_provenance = (
                "application" if observation.context_id is not None else "unknown"
            )
            lifecycle_event = None
            if observation.context_id is None and source_id is not None:
                previous_lineage = unit.connection.execute(
                    """
                    SELECT event_type, context_id FROM events
                    WHERE workspace_id = ?
                      AND event_type IN ('context.started', 'context.reset', 'context.terminated')
                      AND json_extract(payload_json, '$.observation_source_id') = ?
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (str(self._workspace_id), source_id),
                ).fetchone()
                if context_signal == "started":
                    if previous_lineage is not None and previous_lineage["event_type"] != "context.terminated":
                        raise BrowserIngressError("context_start_requires_new_or_terminated_lineage")
                    observed_context_id = ContextId.new()
                elif context_signal == "reset":
                    if previous_lineage is None or previous_lineage["event_type"] == "context.terminated":
                        raise BrowserIngressError("context_reset_requires_active_lineage")
                    observed_context_id = ContextId.new()
                elif context_signal == "terminated":
                    if previous_lineage is None or previous_lineage["event_type"] == "context.terminated":
                        raise BrowserIngressError("context_termination_requires_active_lineage")
                    observed_context_id = ContextId(previous_lineage["context_id"])
                elif previous_lineage is not None and previous_lineage["event_type"] != "context.terminated":
                    observed_context_id = ContextId(previous_lineage["context_id"])
                else:
                    observed_context_id = None
                if context_signal is not None:
                    lifecycle_event = DomainEvent.now(
                        event_type=f"context.{context_signal}",
                        sequence=observation.sequence,
                        tab_id=observation.tab_id,
                        page_id=observation.page_id,
                        workspace_id=self._workspace_id,
                        context_id=observed_context_id,
                        payload={
                            "observation_source_id": source_id,
                            "provenance": "authenticated_browser_extension_signal",
                            "trigger": "explicit_extension_context_signal",
                        },
                    )
                    unit.append_event(lifecycle_event)
                if observed_context_id is not None:
                    observation = replace(observation, context_id=observed_context_id)
                    context_provenance = "system_observed"
            if observation.conversation_id is not None:
                AgentRuntime(self._database).ensure_primary_agent_in_unit(
                    unit, self._workspace_id, observation.tab_id, observation.conversation_id,
                )
            event = DomainEvent.now(
                event_type=_EVENT_TYPE,
                sequence=observation.sequence,
                tab_id=observation.tab_id,
                page_id=observation.page_id,
                workspace_id=self._workspace_id,
                conversation_id=observation.conversation_id,
                context_id=observation.context_id,
                model_id=observation.model_id,
                parent_event_id=(lifecycle_event.event_id if lifecycle_event is not None else None),
                causation_id=(lifecycle_event.event_id if lifecycle_event is not None else None),
                payload=self._event_payload(
                    observation, context_provenance=context_provenance,
                    observation_source_id=source_id,
                ),
            )
            unit.append_event(event)
            self._project_observation(unit, event, observation)
        return AcceptedBrowserObservation(
            observation=observation,
            event_id=str(event.event_id),
            observation_source_id=source_id,
            accepted_at=datetime.now(timezone.utc),
        )


    def control_context(
        self,
        payload: object,
        *,
        origin: str | None,
        authorization: str | None,
    ) -> ContextId:
        """Persist an explicit user-controlled Context lifecycle transition."""
        if not isinstance(origin, str) or origin != self._origin:
            raise BrowserIngressError("untrusted_extension_origin")
        expected = "Bearer " + self._token.decode("utf-8")
        if not isinstance(authorization, str) or not hmac.compare_digest(
            authorization, expected
        ):
            raise BrowserIngressError("invalid_pairing_credential")
        if not isinstance(payload, dict) or set(payload) != {
            "context_source_id", "signal", "operation_id",
        }:
            raise BrowserIngressError("invalid_context_lifecycle_schema")
        source_id = self._observation_source_id(payload.get("context_source_id"))
        signal = payload.get("signal")
        operation_id = payload.get("operation_id")
        if signal not in {"started", "reset", "terminated"}:
            raise BrowserIngressError("invalid_context_lifecycle_signal")
        if not isinstance(operation_id, str) or not _SESSION_ID.fullmatch(operation_id):
            raise BrowserIngressError("invalid_context_lifecycle_operation_id")

        with self._database.transaction() as unit:
            duplicate = unit.connection.execute(
                """
                SELECT event_type, context_id, payload_json FROM events
                WHERE workspace_id = ?
                  AND json_extract(payload_json, '$.operation_id') = ?
                LIMIT 1
                """,
                (str(self._workspace_id), operation_id),
            ).fetchone()
            if duplicate is not None:
                duplicate_payload = json.loads(duplicate["payload_json"])
                if (
                    duplicate["event_type"] != f"context.{signal}"
                    or duplicate_payload.get("observation_source_id") != source_id
                ):
                    raise BrowserIngressError("context_lifecycle_operation_conflict")
                if not duplicate["context_id"]:
                    raise BrowserIngressError("stored_context_lifecycle_identity_missing")
                return ContextId(duplicate["context_id"])

            previous = unit.connection.execute(
                """
                SELECT event_type, context_id FROM events
                WHERE workspace_id = ?
                  AND event_type IN ('context.started', 'context.reset', 'context.terminated')
                  AND json_extract(payload_json, '$.observation_source_id') = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (str(self._workspace_id), source_id),
            ).fetchone()
            active = previous is not None and previous["event_type"] != "context.terminated"
            if signal == "started":
                if active:
                    raise BrowserIngressError("context_start_requires_new_or_terminated_lineage")
                context_id = ContextId.new()
            elif signal == "reset":
                if not active:
                    raise BrowserIngressError("context_reset_requires_active_lineage")
                context_id = ContextId.new()
            else:
                if not active:
                    raise BrowserIngressError("context_termination_requires_active_lineage")
                context_id = ContextId(previous["context_id"])

            event = DomainEvent.now(
                event_type=f"context.{signal}",
                sequence=1,
                workspace_id=self._workspace_id,
                context_id=context_id,
                payload={
                    "observation_source_id": source_id,
                    "provenance": "user_controlled_extension_signal",
                    "trigger": "explicit_user_action",
                    "operation_id": operation_id,
                },
            )
            unit.append_event(event)
            return context_id

    def close_tab(
        self,
        payload: object,
        *,
        origin: str | None,
        authorization: str | None,
    ) -> int:
        """Atomically persist a tab-close event and suspend Agents for its session."""
        if not isinstance(origin, str) or origin != self._origin:
            raise BrowserIngressError("untrusted_extension_origin")
        expected = "Bearer " + self._token.decode("utf-8")
        if not isinstance(authorization, str) or not hmac.compare_digest(
            authorization, expected
        ):
            raise BrowserIngressError("invalid_pairing_credential")
        if not isinstance(payload, dict) or set(payload) != {
            "tab_id", "browser_session_id",
        }:
            raise BrowserIngressError("invalid_tab_close_schema")
        raw_tab_id = payload.get("tab_id")
        session_id = payload.get("browser_session_id")
        if not isinstance(raw_tab_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", raw_tab_id
        ):
            raise BrowserIngressError("invalid_tab_id")
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise BrowserIngressError("invalid_browser_session_id")
        tab_id = TabId(raw_tab_id)

        with self._database.transaction() as unit:
            duplicate = unit.connection.execute(
                """
                SELECT 1 FROM events
                WHERE event_type = 'browser.tab_closed' AND tab_id = ?
                  AND workspace_id = ?
                  AND json_extract(payload_json, '$.browser_session_id') = ?
                LIMIT 1
                """,
                (str(tab_id), str(self._workspace_id), session_id),
            ).fetchone()
            if duplicate is not None:
                return 0
            latest = unit.connection.execute(
                """
                SELECT payload_json FROM events
                WHERE event_type = ? AND tab_id = ? AND workspace_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (_EVENT_TYPE, str(tab_id), str(self._workspace_id)),
            ).fetchone()
            if latest is None:
                raise StaleBrowserObservation("tab close has no matching accepted observation")
            latest_payload = json.loads(latest["payload_json"])
            if latest_payload.get("browser_session_id") != session_id:
                raise StaleBrowserObservation("tab close does not match the latest browser session")
            suspended = AgentRuntime(self._database).suspend_tab_agents_in_unit(
                unit, self._workspace_id, tab_id,
            )
            close_event = DomainEvent.now(
                event_type="browser.tab_closed",
                sequence=1,
                tab_id=tab_id,
                workspace_id=self._workspace_id,
                payload={"browser_session_id": session_id, "suspended_agents": len(suspended)},
            )
            unit.append_event(close_event)
            return len(suspended)

    @staticmethod
    def _graph_identifier(prefix: str, material: str, identifier_type):
        digest = sha256(material.encode("utf-8")).hexdigest()[:40]
        return identifier_type(f"{prefix}-{digest}")

    def _project_observation(self, unit, event: DomainEvent, observation: BrowserObservation) -> None:
        """Project one accepted observation using the replayable projection builder."""
        builder = BrowserObservationProjectionBuilder()
        batch = builder.build(
            event, observation,
            existing_node_lookup=lambda node_id: unit.graph.get_node(unit.connection, node_id),
        )
        unit.apply_graph_projection(batch)

    def _observation_source_id(self, context_source_id: str) -> str:
        """Bind a context-scoped opaque source handle to this authenticated pairing."""
        if not isinstance(context_source_id, str) or not _CONTEXT_SOURCE_ID.fullmatch(context_source_id):
            raise BrowserIngressError("invalid_context_source_id")
        material = (
            f"age-new-context-source:v1:{self._workspace_id}:"
            f"{self._origin}:{context_source_id}"
        ).encode("utf-8")
        return hmac.new(self._token, material, sha256).hexdigest()

    @staticmethod
    def _parse_observation(payload: object) -> BrowserObservation:
        expected_keys = {
            "browser_session_id", "tab_id", "page_id", "origin", "page_url",
            "sequence", "revision", "reason", "observed_at", "slots",
        }
        optional_keys = {
            "conversation_ref", "conversation_id", "context_id", "model_id",
            "context_source_id", "context_signal",
        }
        if (
            not isinstance(payload, dict)
            or not expected_keys.issubset(payload)
            or set(payload) - expected_keys - optional_keys
            or {"conversation_ref", "conversation_id"}.issubset(payload)
        ):
            raise BrowserIngressError("invalid_observation_schema")
        context_source_id = payload.get("context_source_id")
        context_signal = payload.get("context_signal")
        if context_source_id is not None and (
            not isinstance(context_source_id, str)
            or not _CONTEXT_SOURCE_ID.fullmatch(context_source_id)
        ):
            raise BrowserIngressError("invalid_context_source_id")
        if context_signal is not None and (
            not isinstance(context_signal, str) or context_signal not in {"started", "reset", "terminated"}
        ):
            raise BrowserIngressError("invalid_context_signal")
        if context_signal is not None and context_source_id is None:
            raise BrowserIngressError("context_signal_requires_source_identity")
        if context_signal is not None and "context_id" in payload:
            raise BrowserIngressError("application_context_id_conflicts_with_observed_signal")
        if not isinstance(payload["browser_session_id"], str) or not _SESSION_ID.fullmatch(
            payload["browser_session_id"]
        ):
            raise BrowserIngressError("invalid_browser_session_id")
        if not isinstance(payload["sequence"], int) or isinstance(payload["sequence"], bool):
            raise BrowserIngressError("invalid_sequence")
        if not isinstance(payload["revision"], int) or isinstance(payload["revision"], bool):
            raise BrowserIngressError("invalid_revision")
        try:
            observed_at = datetime.fromisoformat(payload["observed_at"])
            if observed_at.tzinfo is None or observed_at.utcoffset() is None:
                raise ValueError("observed_at must be timezone-aware")
            raw_slots = payload["slots"]
            if not isinstance(raw_slots, (list, tuple)):
                raise ValueError("slots must be a list")
            slots = []
            for raw in raw_slots:
                if not isinstance(raw, Mapping) or set(raw) != {
                    "slot_ref", "kind", "role", "label", "text", "sensitive"
                }:
                    raise ValueError("invalid_slot_schema")
                slots.append(BrowserSlot(
                    slot_ref=raw["slot_ref"],
                    kind=BrowserSlotKind(raw["kind"]),
                    role=raw["role"],
                    label=raw["label"],
                    text=raw["text"],
                    sensitive=raw["sensitive"],
                ))
            conversation_id = None
            if "conversation_ref" in payload:
                raw_ref = payload["conversation_ref"]
                if not isinstance(raw_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", raw_ref):
                    raise ValueError("invalid conversation reference")
                conversation_digest = sha256((payload["origin"] + ":" + raw_ref).encode("utf-8")).hexdigest()[:40]
                conversation_id = ConversationId("web-" + conversation_digest)
            elif "conversation_id" in payload:
                conversation_id = ConversationId(payload["conversation_id"])
            return BrowserObservation(
                browser_session_id=BrowserSessionId(payload["browser_session_id"]),
                tab_id=TabId(payload["tab_id"]),
                page_id=PageId(payload["page_id"]),
                origin=BrowserOrigin(payload["origin"]),
                page_url=payload["page_url"],
                sequence=payload["sequence"],
                revision=payload["revision"],
                reason=BrowserObservationReason(payload["reason"]),
                observed_at=observed_at,
                slots=tuple(slots),
                conversation_id=conversation_id,
                context_id=ContextId(payload["context_id"]) if "context_id" in payload else None,
                model_id=ModelId(payload["model_id"]) if "model_id" in payload else None,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise BrowserIngressError("invalid_observation_payload") from error

    @staticmethod
    def _event_payload(
        observation: BrowserObservation, *, context_provenance: str,
        observation_source_id: str | None,
    ) -> dict[str, Any]:
        return {
            "browser_session_id": str(observation.browser_session_id),
            "tab_id": str(observation.tab_id),
            "page_id": str(observation.page_id),
            "origin": observation.origin.value,
            "page_url": observation.page_url,
            "sequence": observation.sequence,
            "revision": observation.revision,
            "reason": observation.reason.value,
            "observed_at": observation.observed_at.isoformat(),
            "snapshot_hash": observation.snapshot_hash,
            "context_provenance": context_provenance,
            **({"observation_source_id": observation_source_id} if observation_source_id is not None else {}),
            **({"conversation_id": str(observation.conversation_id)} if observation.conversation_id is not None else {}),
            **({"context_id": str(observation.context_id)} if observation.context_id is not None else {}),
            **({"model_id": str(observation.model_id)} if observation.model_id is not None else {}),
            "slots": [
                {
                    "slot_ref": slot.slot_ref,
                    "kind": slot.kind.value,
                    "role": slot.role,
                    "label": slot.label,
                    "text": slot.text,
                    "sensitive": slot.sensitive,
                }
                for slot in observation.slots
            ],
        }

    @classmethod
    def _observation_from_event(cls, event: DomainEvent) -> BrowserObservation:
        if event.payload is None:
            raise BrowserIngressError("stored_observation_payload_missing")
        payload = dict(event.payload)
        stored_hash = payload.pop("snapshot_hash", None)
        context_provenance = payload.pop("context_provenance", None)
        observation_source_id = payload.pop("observation_source_id", None)
        observation = cls._parse_observation(payload)
        if context_provenance is not None and context_provenance not in {
            "application", "system_observed", "unknown",
        }:
            raise BrowserIngressError("stored_observation_context_provenance_invalid")
        if observation_source_id is not None and (
            not isinstance(observation_source_id, str)
            or not _SOURCE_ID.fullmatch(observation_source_id)
        ):
            raise BrowserIngressError("stored_observation_source_identity_invalid")
        if context_provenance == "system_observed" and (
            observation.context_id is None or observation_source_id is None
        ):
            raise BrowserIngressError("stored_observed_context_identity_incomplete")
        if context_provenance == "application" and observation.context_id is None:
            raise BrowserIngressError("stored_application_context_identity_missing")
        if context_provenance == "unknown" and observation.context_id is not None:
            raise BrowserIngressError("stored_unknown_context_identity_conflict")
        if (
            event.tab_id != observation.tab_id
            or event.page_id != observation.page_id
            or event.conversation_id != observation.conversation_id
            or event.context_id != observation.context_id
            or event.model_id != observation.model_id
        ):
            raise BrowserIngressError("stored_observation_identity_mismatch")
        if stored_hash != observation.snapshot_hash:
            raise BrowserIngressError("stored_observation_integrity_failure")
        return observation


class BrowserObservationProjectionBuilder:
    """Deterministically rebuild browser-observation graph batches from Event Store events.

    The builder is stateful by design. GraphProjectionRebuilder invokes it for the
    complete ordered event history on every run, including events with prior receipts.
    """

    def __init__(self) -> None:
        self._stable_nodes: dict[GraphNodeId, GraphNode] = {}

    def __call__(self, event: DomainEvent):
        if event.event_type != _EVENT_TYPE:
            return ()
        observation = BrowserObservationIngress._observation_from_event(event)
        return (self.build(event, observation),)

    def build(
        self, event: DomainEvent, observation: BrowserObservation, *,
        existing_node_lookup=None,
    ) -> GraphProjectionBatch:
        if event.event_type != _EVENT_TYPE:
            raise ValueError("event must be a browser observation event")
        if (
            event.workspace_id is None
            or event.tab_id != observation.tab_id
            or event.page_id != observation.page_id
            or event.conversation_id != observation.conversation_id
            or event.context_id != observation.context_id
            or event.model_id != observation.model_id
        ):
            raise BrowserIngressError("stored_observation_identity_mismatch")

        workspace_id = event.workspace_id
        scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
        observed_at = observation.observed_at
        identifier = BrowserObservationIngress._graph_identifier
        workspace_node_id = identifier("browser-workspace", str(workspace_id), GraphNodeId)
        tab_node_id = identifier("browser-tab", f"{workspace_id}:{observation.tab_id}", GraphNodeId)
        page_node_id = identifier(
            "browser-page", f"{workspace_id}:{observation.tab_id}:{observation.page_id}", GraphNodeId,
        )
        observation_node_id = identifier("browser-observation", str(event.event_id), GraphNodeId)
        conversation_node_id = (
            identifier("browser-conversation", f"{workspace_id}:{observation.conversation_id}", GraphNodeId)
            if observation.conversation_id is not None else None
        )
        context_node_id = (
            identifier("browser-context", f"{workspace_id}:{observation.context_id}", GraphNodeId)
            if observation.context_id is not None else None
        )
        model_node_id = (
            identifier("browser-model", f"{workspace_id}:{observation.model_id}", GraphNodeId)
            if observation.model_id is not None else None
        )

        def stable_node(node_id: GraphNodeId, node_type: GraphNodeType, canonical_ref: str) -> GraphNode:
            existing = self._stable_nodes.get(node_id)
            if existing is None and existing_node_lookup is not None:
                existing = existing_node_lookup(node_id)
            if existing is not None:
                if (
                    existing.scope != scope or existing.node_type is not node_type
                    or existing.canonical_ref != canonical_ref
                ):
                    raise BrowserIngressError("browser_graph_identity_conflict")
                self._stable_nodes[node_id] = existing
                return existing
            node = GraphNode(
                node_id=node_id, node_type=node_type, schema_version=1,
                canonical_ref=canonical_ref, scope=scope,
                created_at=observed_at, observed_at=observed_at,
            )
            self._stable_nodes[node_id] = node
            return node

        workspace_node = stable_node(
            workspace_node_id, GraphNodeType.WORKSPACE, f"workspace:{workspace_id}",
        )
        tab_node = stable_node(
            tab_node_id, GraphNodeType.BROWSER_TAB,
            f"browser-tab:{workspace_id}:{observation.tab_id}",
        )
        page_node = stable_node(
            page_node_id, GraphNodeType.PAGE,
            f"browser-page:{workspace_id}:{observation.tab_id}:{observation.page_id}",
        )
        conversation_node = (
            stable_node(
                conversation_node_id, GraphNodeType.CONVERSATION,
                f"conversation:{observation.conversation_id}",
            )
            if conversation_node_id is not None else None
        )
        observation_node = GraphNode(
            node_id=observation_node_id, node_type=GraphNodeType.OBSERVATION,
            schema_version=1, canonical_ref=f"browser-observation:{event.event_id}",
            scope=scope, created_at=observed_at, observed_at=observed_at,
        )
        context_node = (
            stable_node(
                context_node_id, GraphNodeType.CONTEXT,
                f"context:{observation.context_id}",
            )
            if context_node_id is not None else None
        )
        model_node = (
            stable_node(
                model_node_id, GraphNodeType.MODEL,
                f"model:{observation.model_id}",
            )
            if model_node_id is not None else None
        )
        source_ref = f"event:{event.event_id}"
        edges = [
            GraphEdge(
                edge_id=identifier(f"browser-workspace-edge-{event.event_id}", str(tab_node_id), GraphEdgeId),
                edge_type=GraphEdgeType.BELONGS_TO, from_node=tab_node_id, to_node=workspace_node_id,
                scope=scope, schema_version=1, observed_at=observed_at,
                source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
            ),
            GraphEdge(
                edge_id=identifier(f"browser-tab-edge-{event.event_id}", str(page_node_id), GraphEdgeId),
                edge_type=GraphEdgeType.BELONGS_TO, from_node=page_node_id, to_node=tab_node_id,
                scope=scope, schema_version=1, observed_at=observed_at,
                source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
            ),
            GraphEdge(
                edge_id=identifier(f"browser-observation-edge-{event.event_id}", str(observation_node_id), GraphEdgeId),
                edge_type=GraphEdgeType.OBSERVED_IN, from_node=observation_node_id, to_node=page_node_id,
                scope=scope, schema_version=1, observed_at=observed_at,
                source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
            ),
        ]
        nodes = [workspace_node, tab_node, page_node, observation_node]
        if conversation_node is not None and conversation_node_id is not None:
            nodes.append(conversation_node)
            edges.extend((
                GraphEdge(
                    edge_id=identifier(f"browser-conversation-edge-{event.event_id}", str(conversation_node_id), GraphEdgeId),
                    edge_type=GraphEdgeType.BELONGS_TO, from_node=conversation_node_id, to_node=tab_node_id,
                    scope=scope, schema_version=1, observed_at=observed_at,
                    source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
                ),
                GraphEdge(
                    edge_id=identifier(f"browser-observation-conversation-edge-{event.event_id}", str(observation_node_id), GraphEdgeId),
                    edge_type=GraphEdgeType.OBSERVED_IN, from_node=observation_node_id, to_node=conversation_node_id,
                    scope=scope, schema_version=1, observed_at=observed_at,
                    source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
                ),
            ))
        if context_node is not None and context_node_id is not None:
            nodes.append(context_node)
            edges.extend((
                GraphEdge(
                    edge_id=identifier(f"browser-context-page-edge-{event.event_id}", str(page_node_id), GraphEdgeId),
                    edge_type=GraphEdgeType.OBSERVED_IN, from_node=context_node_id, to_node=page_node_id,
                    scope=scope, schema_version=1, observed_at=observed_at,
                    source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
                ),
                GraphEdge(
                    edge_id=identifier(f"browser-observation-context-edge-{event.event_id}", str(context_node_id), GraphEdgeId),
                    edge_type=GraphEdgeType.REFERENCES, from_node=observation_node_id, to_node=context_node_id,
                    scope=scope, schema_version=1, observed_at=observed_at,
                    source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
                ),
            ))
            if conversation_node_id is not None:
                edges.append(GraphEdge(
                    edge_id=identifier(f"browser-context-conversation-edge-{event.event_id}", str(conversation_node_id), GraphEdgeId),
                    edge_type=GraphEdgeType.BELONGS_TO, from_node=context_node_id, to_node=conversation_node_id,
                    scope=scope, schema_version=1, observed_at=observed_at,
                    source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
                ))
            if model_node_id is not None:
                edges.append(GraphEdge(
                    edge_id=identifier(f"browser-context-model-edge-{event.event_id}", str(model_node_id), GraphEdgeId),
                    edge_type=GraphEdgeType.REFERENCES, from_node=context_node_id, to_node=model_node_id,
                    scope=scope, schema_version=1, observed_at=observed_at,
                    source_ref=source_ref, evidence_grade=EvidenceGrade("direct"),
                ))
        if model_node is not None:
            nodes.append(model_node)
        return GraphProjectionBatch(
            event_id=event.event_id,
            projection_name="browser-observation-context-graph",
            projection_version=1, nodes=tuple(nodes), edges=tuple(edges),
        )


def create_browser_ingress_server(
    database: SQLiteDatabase,
    *,
    extension_id: str,
    pairing_token: str,
    workspace_id: WorkspaceId,
    command_broker: BrowserCommandBroker | None = None,
    port: int = 8766,
) -> ThreadingHTTPServer:
    """Create a loopback-only ingress; command routes require an injected broker."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    ingress = BrowserObservationIngress(
        database, extension_id=extension_id, pairing_token=pairing_token,
        workspace_id=workspace_id,
    )
    allowed_host = ""

    class Handler(BaseHTTPRequestHandler):
        server_version = "AgeNewBrowserIngress/1"

        def log_message(self, format: str, *args: object) -> None:
            # Request bodies, query strings, and credentials must never enter logs.
            return

        def _headers(self, status: int, *, cors: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if cors:
                self.send_header("Access-Control-Allow-Origin", ingress._origin)
                self.send_header("Vary", "Origin")
            self.end_headers()

        def _json(self, status: int, body: dict[str, Any], *, cors: bool = False) -> None:
            encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
            self._headers(status, cors=cors)
            self.wfile.write(encoded)

        def _trusted_transport(self) -> bool:
            return (
                self.client_address[0] in {"127.0.0.1", "::1"}
                and self.headers.get("Host") == allowed_host
            )

        def do_OPTIONS(self) -> None:
            if not self._trusted_transport() or self.headers.get("Origin") != ingress._origin:
                self._json(403, {"error": "forbidden"})
                return
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", ingress._origin)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "300")
            self.send_header("Vary", "Origin")
            self.end_headers()

        def do_POST(self) -> None:
            if not self._trusted_transport():
                self._json(403, {"error": "forbidden"})
                return
            if self.path not in {
                "/v1/browser/observations", "/v1/browser/tabs/closed",
                "/v1/browser/contexts/lifecycle", "/v1/browser/commands/poll",
                "/v1/browser/commands/results",
            }:
                self._json(404, {"error": "not_found"})
                return
            origin = self.headers.get("Origin")
            if origin != ingress._origin:
                self._json(403, {"error": "untrusted_extension_origin"})
                return
            if self.path in {
                "/v1/browser/commands/poll", "/v1/browser/commands/results",
            } and command_broker is None:
                self._json(503, {"error": "browser_command_handoff_unavailable"}, cors=True)
                return
            if self.headers.get_content_type() != "application/json":
                self._json(415, {"error": "application_json_required"}, cors=True)
                return
            length = self.headers.get("Content-Length")
            if not length or not length.isdigit() or int(length) > _MAX_BODY_BYTES:
                self._json(413, {"error": "invalid_content_length"}, cors=True)
                return
            try:
                raw = self.rfile.read(int(length))
                if len(raw) != int(length):
                    raise ValueError("truncated request body")
                payload = json.loads(
                    raw.decode("utf-8"),
                    object_pairs_hook=_unique_object,
                    parse_constant=_reject_constant,
                )
                if self.path == "/v1/browser/tabs/closed":
                    suspended_count = ingress.close_tab(
                        payload,
                        origin=origin,
                        authorization=self.headers.get("Authorization"),
                    )
                    if command_broker is not None:
                        command_broker.close_tab(
                            payload["tab_id"], payload["browser_session_id"],
                        )
                    self._json(202, {
                        "accepted": True,
                        "suspended_agents": str(suspended_count),
                    }, cors=True)
                    return
                if self.path == "/v1/browser/contexts/lifecycle":
                    context_id = ingress.control_context(
                        payload,
                        origin=origin,
                        authorization=self.headers.get("Authorization"),
                    )
                    if command_broker is not None:
                        source_id = ingress._observation_source_id(payload["context_source_id"])
                        command_broker.update_context(
                            source_id, payload["signal"], str(context_id),
                        )
                    self._json(202, {
                        "accepted": True,
                        "context_id": str(context_id),
                        "signal": payload["signal"],
                    }, cors=True)
                    return
                if self.path == "/v1/browser/commands/poll":
                    required = {
                        "tab_id", "browser_session_id", "page_id", "sequence",
                        "revision", "snapshot_hash", "observation_event_id",
                        "context_source_id",
                    }
                    optional = {"wait_seconds"}
                    if (
                        not isinstance(payload, dict)
                        or not required.issubset(payload)
                        or set(payload) - required - optional
                    ):
                        raise BrowserIngressError("invalid_browser_command_poll_schema")
                    source_id = ingress._observation_source_id(payload["context_source_id"])
                    command = command_broker.poll(
                        tab_id=payload["tab_id"],
                        browser_session_id=payload["browser_session_id"],
                        page_id=payload["page_id"],
                        sequence=payload["sequence"],
                        revision=payload["revision"],
                        snapshot_hash=payload["snapshot_hash"],
                        observation_event_id=payload["observation_event_id"],
                        observation_source_id=source_id,
                        wait_seconds=payload.get("wait_seconds", 10.0),
                    )
                    self._json(200, {"command": command}, cors=True)
                    return
                if self.path == "/v1/browser/commands/results":
                    required = {
                        "operation_id", "action_id", "tab_id",
                        "browser_session_id", "page_id", "dispatch_state",
                    }
                    optional = {"observation_event_id", "error_code"}
                    if (
                        not isinstance(payload, dict)
                        or not required.issubset(payload)
                        or set(payload) - required - optional
                    ):
                        raise BrowserIngressError("invalid_browser_command_result_schema")
                    result = command_broker.complete(**payload)
                    self._json(202, {
                        "accepted": True,
                        "operation_id": result.operation_id,
                        "action_id": result.action_id,
                        "state": result.state.value,
                        "observation_event_id": result.observation_event_id,
                        "resulting_sequence": result.resulting_sequence,
                        "resulting_revision": result.resulting_revision,
                        "resulting_snapshot_hash": result.resulting_snapshot_hash,
                        "error_code": result.error_code,
                    }, cors=True)
                    return
                receipt = ingress.accept_with_receipt(
                    payload,
                    origin=origin,
                    authorization=self.headers.get("Authorization"),
                )
                if command_broker is not None:
                    command_broker.record_observation(receipt)
                observation = receipt.observation
            except BrowserIngressError as error:
                code = str(error)
                status = 400 if code.startswith("invalid_") else (
                    409 if code.startswith(("context_", "browser_command_")) else 403
                )
                self._json(status, {"error": code}, cors=True)
                return
            except BrowserCommandBrokerError as error:
                self._json(409, {"error": str(error)}, cors=True)
                return
            except AgentScopeConflict:
                self._json(409, {"error": "conversation_agent_scope_conflict"}, cors=True)
                return
            except StaleBrowserObservation:
                error_code = (
                    "stale_tab_close"
                    if self.path == "/v1/browser/tabs/closed"
                    else "stale_observation"
                )
                self._json(409, {"error": error_code}, cors=True)
                return
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._json(400, {"error": "invalid_json_or_payload"}, cors=True)
                return
            self._json(202, {
                "accepted": True,
                "event_id": receipt.event_id,
                "sequence": str(observation.sequence),
                "revision": str(observation.revision),
                "snapshot_hash": observation.snapshot_hash,
            }, cors=True)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    allowed_host = f"127.0.0.1:{server.server_address[1]}"
    return server


def _recover_context_graph_before_serving(database):
    """Rebuild the Event Store-derived Context Graph before exposing ingress."""
    rebuilder = GraphProjectionRebuilder(database)
    if rebuilder.is_current(builder_version=2):
        return None
    return rebuilder.rebuild(
        BrowserObservationProjectionBuilder(), builder_version=2,
    )


def main() -> None:
    """Run the standalone loopback ingress using explicit environment configuration."""
    database_path = os.environ.get("AGE_NEW_DB_PATH")
    tombstone_journal_path = os.environ.get("AGE_NEW_TOMBSTONE_JOURNAL_PATH")
    extension_id = os.environ.get("AGE_NEW_EXTENSION_ID")
    pairing_token = os.environ.get("AGE_NEW_BROWSER_BRIDGE_TOKEN")
    workspace_id = os.environ.get("AGE_NEW_WORKSPACE_ID")
    if (
        not database_path or not tombstone_journal_path
        or not extension_id or not pairing_token or not workspace_id
    ):
        raise SystemExit(
            "AGE_NEW_DB_PATH, AGE_NEW_TOMBSTONE_JOURNAL_PATH, AGE_NEW_EXTENSION_ID, "
            "AGE_NEW_BROWSER_BRIDGE_TOKEN, and AGE_NEW_WORKSPACE_ID must be configured"
        )
    try:
        port = int(os.environ.get("AGE_NEW_BROWSER_BRIDGE_PORT", "8766"))
    except ValueError as error:
        raise SystemExit("AGE_NEW_BROWSER_BRIDGE_PORT must be an integer") from error
    journal = TombstoneJournal(Path(tombstone_journal_path))
    database = SQLiteDatabase(
        Path(database_path), tombstone_journal=journal,
    )
    # Do not auto-create a missing journal here: a lost journal must fail closed.
    database.initialize()
    # Journal replay completes inside initialize(); graph recovery must follow it.
    # A failed/incomplete rebuild prevents the service from accepting observations.
    _recover_context_graph_before_serving(database)
    server = create_browser_ingress_server(
        database,
        extension_id=extension_id,
        pairing_token=pairing_token,
        workspace_id=WorkspaceId(workspace_id),
        port=port,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
