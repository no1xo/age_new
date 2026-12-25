"""Durable Browser page/conversation/context lifecycle event ingestion."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Callable

from age_new.browser_bridge import (
    BrowserObservation,
    BrowserObservationReason,
    BrowserOrigin,
    BrowserSessionState,
    BrowserSlot,
    BrowserSlotKind,
)
from age_new.domain.events import DomainEvent
from age_new.domain.ids import (
    BrowserSessionId,
    ContextId,
    ConversationId,
    EventId,
    ModelId,
    PageId,
    TabId,
    WorkspaceId,
)
from age_new.persistence.database import SQLiteDatabase


class BrowserLifecycleError(ValueError):
    """Base durable Browser lifecycle ingestion error."""


class BrowserSequenceConflict(BrowserLifecycleError):
    """A Browser session reused or regressed a source sequence."""


class BrowserSessionConflict(BrowserLifecycleError):
    """A Browser session identity changed without a new Tab binding."""


@dataclass(frozen=True, slots=True)
class BrowserLifecycleDelta:
    page_changed: bool
    conversation_changed: bool
    context_changed: bool
    model_changed: bool
    context_preserved_on_model_change: bool
    previous_page_id: PageId | None = None
    previous_conversation_id: ConversationId | None = None
    previous_context_id: ContextId | None = None
    previous_model_id: ModelId | None = None


@dataclass(frozen=True, slots=True)
class BrowserLifecycleResult:
    event: DomainEvent
    delta: BrowserLifecycleDelta
    duplicate: bool = False


class BrowserLifecycleTracker:
    """Persist one immutable observation per accepted Browser source sequence.

    The Event Store sequence is per Age New Tab stream. The extension's source
    sequence is stored separately, so reconnect/session sequence semantics do
    not overwrite the durable event ordering.
    """

    _EVENT_TYPE = "browser.observation_received"

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self.database = database
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Browser lifecycle clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _event_id(session_id: BrowserSessionId, source_sequence: int) -> EventId:
        digest = sha256(str(session_id).encode("utf-8")).hexdigest()[:24]
        return EventId(f"browser:{digest}:{source_sequence}")

    @staticmethod
    def _slot_payload(observation: BrowserObservation) -> list[dict[str, object]]:
        return [
            {
                "slot_ref": slot.slot_ref,
                "kind": slot.kind.value,
                "role": slot.role,
                "label": slot.label,
                "text": slot.text,
                "sensitive": slot.sensitive,
            }
            for slot in observation.slots
        ]

    @classmethod
    def _base_payload(cls, observation: BrowserObservation) -> dict[str, object]:
        return {
            "browser_session_id": str(observation.browser_session_id),
            "source_sequence": observation.sequence,
            "revision": observation.revision,
            "origin": observation.origin.value,
            "page_url": observation.page_url,
            "reason": observation.reason.value,
            "observed_at": observation.observed_at.isoformat(),
            "snapshot_hash": observation.snapshot_hash,
            "slots": cls._slot_payload(observation),
        }

    @staticmethod
    def _delta(
        observation: BrowserObservation,
        previous: DomainEvent | None,
    ) -> BrowserLifecycleDelta:
        if previous is None:
            return BrowserLifecycleDelta(
                page_changed=True,
                conversation_changed=observation.conversation_id is not None,
                context_changed=observation.context_id is not None,
                model_changed=observation.model_id is not None,
                context_preserved_on_model_change=False,
            )
        page_changed = observation.page_id != previous.page_id
        conversation_changed = observation.conversation_id != previous.conversation_id
        context_changed = observation.context_id != previous.context_id
        model_changed = observation.model_id != previous.model_id
        return BrowserLifecycleDelta(
            page_changed=page_changed,
            conversation_changed=conversation_changed,
            context_changed=context_changed,
            model_changed=model_changed,
            context_preserved_on_model_change=model_changed and not context_changed,
            previous_page_id=previous.page_id,
            previous_conversation_id=previous.conversation_id,
            previous_context_id=previous.context_id,
            previous_model_id=previous.model_id,
        )

    @staticmethod
    def _delta_payload(delta: BrowserLifecycleDelta) -> dict[str, object]:
        return {
            "page_changed": delta.page_changed,
            "conversation_changed": delta.conversation_changed,
            "context_changed": delta.context_changed,
            "model_changed": delta.model_changed,
            "context_preserved_on_model_change": delta.context_preserved_on_model_change,
            "previous_page_id": str(delta.previous_page_id) if delta.previous_page_id else None,
            "previous_conversation_id": (
                str(delta.previous_conversation_id)
                if delta.previous_conversation_id else None
            ),
            "previous_context_id": (
                str(delta.previous_context_id) if delta.previous_context_id else None
            ),
            "previous_model_id": str(delta.previous_model_id) if delta.previous_model_id else None,
        }

    @staticmethod
    def _delta_from_event(event: DomainEvent) -> BrowserLifecycleDelta:
        payload = event.payload or {}
        value = payload.get("lifecycle_delta")
        if not isinstance(value, dict):
            raise BrowserLifecycleError("stored Browser event has no lifecycle delta")
        return BrowserLifecycleDelta(
            page_changed=value["page_changed"],
            conversation_changed=value["conversation_changed"],
            context_changed=value["context_changed"],
            model_changed=value["model_changed"],
            context_preserved_on_model_change=value["context_preserved_on_model_change"],
            previous_page_id=PageId(value["previous_page_id"]) if value["previous_page_id"] else None,
            previous_conversation_id=(
                ConversationId(value["previous_conversation_id"])
                if value["previous_conversation_id"] else None
            ),
            previous_context_id=(
                ContextId(value["previous_context_id"])
                if value["previous_context_id"] else None
            ),
            previous_model_id=(
                ModelId(value["previous_model_id"])
                if value["previous_model_id"] else None
            ),
        )

    @staticmethod
    def _same_observation(event: DomainEvent, observation: BrowserObservation) -> bool:
        payload = event.payload or {}
        expected = BrowserLifecycleTracker._base_payload(observation)
        return (
            event.event_type == BrowserLifecycleTracker._EVENT_TYPE
            and event.workspace_id is not None
            and event.tab_id == observation.tab_id
            and event.page_id == observation.page_id
            and event.conversation_id == observation.conversation_id
            and event.context_id == observation.context_id
            and event.model_id == observation.model_id
            and all(payload.get(key) == value for key, value in expected.items())
        )

    def record_observation(
        self,
        observation: BrowserObservation,
        *,
        workspace_id: WorkspaceId,
        outbox_destinations: tuple[str, ...] = (),
    ) -> BrowserLifecycleResult:
        if not isinstance(observation, BrowserObservation):
            raise TypeError("observation must be BrowserObservation")
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        if isinstance(outbox_destinations, str) or any(
            not isinstance(item, str) or not item.strip()
            for item in outbox_destinations
        ):
            raise ValueError("outbox_destinations must contain non-empty strings")

        event_id = self._event_id(
            observation.browser_session_id, observation.sequence,
        )
        base_payload = self._base_payload(observation)
        now = self._now()

        with self.database.transaction() as unit_of_work:
            existing = unit_of_work.get_event(event_id)
            if existing is not None:
                if (
                    existing.workspace_id != workspace_id
                    or not self._same_observation(existing, observation)
                ):
                    raise BrowserSequenceConflict(
                        "Browser source sequence was reused with different content or scope"
                    )
                return BrowserLifecycleResult(
                    event=existing,
                    delta=self._delta_from_event(existing),
                    duplicate=True,
                )

            previous = unit_of_work.latest_browser_observation_for_tab(
                observation.tab_id,
            )
            if previous is None:
                if observation.revision != 1:
                    raise StaleBrowserObservation(
                        "first durable Page observation must start at revision 1"
                    )
                event_sequence = 1
            else:
                previous_payload = previous.payload or {}
                if previous.workspace_id != workspace_id:
                    raise BrowserLifecycleError("Tab is already bound to another Workspace")
                if previous_payload.get("browser_session_id") != str(observation.browser_session_id):
                    raise BrowserSessionConflict(
                        "a new BrowserSessionId requires an explicit new Tab binding"
                    )
                previous_source_sequence = previous_payload.get("source_sequence")
                if (
                    isinstance(previous_source_sequence, bool)
                    or not isinstance(previous_source_sequence, int)
                    or observation.sequence <= previous_source_sequence
                ):
                    raise StaleBrowserObservation(
                        "Browser source sequence must increase monotonically"
                    )
                if observation.page_id == previous.page_id:
                    if previous_payload.get("origin") != observation.origin.value:
                        raise StaleBrowserObservation(
                            "origin cannot change while the PageId remains unchanged"
                        )
                    previous_revision = previous_payload.get("revision")
                    if (
                        isinstance(previous_revision, bool)
                        or not isinstance(previous_revision, int)
                        or observation.revision <= previous_revision
                    ):
                        raise StaleBrowserObservation(
                            "Page revision must increase monotonically"
                        )
                elif observation.revision != 1:
                    raise StaleBrowserObservation(
                        "a new PageId must begin at revision 1"
                    )
                event_sequence = previous.sequence + 1

            delta = self._delta(observation, previous)
            payload = {
                **base_payload,
                "lifecycle_delta": self._delta_payload(delta),
            }
            event = DomainEvent(
                event_id=event_id,
                event_type=self._EVENT_TYPE,
                schema_version=1,
                timestamp=now,
                sequence=event_sequence,
                payload=payload,
                workspace_id=workspace_id,
                tab_id=observation.tab_id,
                page_id=observation.page_id,
                conversation_id=observation.conversation_id,
                context_id=observation.context_id,
                model_id=observation.model_id,
            )
            unit_of_work.append_event(event)
            for destination in outbox_destinations:
                unit_of_work.enqueue_outbox(event.event_id, destination)
            return BrowserLifecycleResult(event=event, delta=delta)

    def restore_session_state(
        self,
        browser_session_id: BrowserSessionId,
        tab_id: TabId,
    ) -> BrowserSessionState:
        if not isinstance(browser_session_id, BrowserSessionId):
            raise TypeError("browser_session_id must be BrowserSessionId")
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        state = BrowserSessionState(browser_session_id, tab_id)
        with self.database.transaction() as unit_of_work:
            event = unit_of_work.latest_browser_observation_for_tab(tab_id)
        if event is None:
            return state
        payload = event.payload or {}
        if payload.get("browser_session_id") != str(browser_session_id):
            raise BrowserSessionConflict(
                "stored Tab observation belongs to a different BrowserSessionId"
            )
        slots = tuple(
            BrowserSlot(
                slot_ref=item["slot_ref"],
                kind=BrowserSlotKind(item["kind"]),
                role=item["role"],
                label=item["label"],
                text=item["text"],
                sensitive=item["sensitive"],
            )
            for item in payload["slots"]
        )
        observation = BrowserObservation(
            browser_session_id=browser_session_id,
            tab_id=tab_id,
            page_id=event.page_id,
            origin=BrowserOrigin(payload["origin"]),
            page_url=payload["page_url"],
            sequence=payload["source_sequence"],
            revision=payload["revision"],
            reason=BrowserObservationReason(payload["reason"]),
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            slots=slots,
            conversation_id=event.conversation_id,
            context_id=event.context_id,
            model_id=event.model_id,
        )
        state.accept_observation(observation)
        return state
