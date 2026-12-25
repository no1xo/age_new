"""Append-only, hash-chained journal for durable memory deletion replay."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from age_new.domain.evidence import EvidenceGrade, EvidenceRef
from age_new.domain.events import DomainEvent
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import (
    AgentId, ContextId, ConversationId, EvidenceId, EventId,
    ExecutionSessionId, MemoryId, ModelId, PageId, TabId, TaskId,
    WorkspaceId,
)
from age_new.domain.memory import (
    MemoryRecord, MemoryRecordType, MemoryStatus, MemoryVersionRef,
)

_GENESIS_HASH = "0" * 64
class TombstoneJournalError(RuntimeError):
    """The deletion journal is missing, malformed, or fails integrity checks."""


@dataclass(frozen=True, slots=True)
class TombstoneJournalEntry:
    sequence: int
    previous_hash: str
    record_hash: str
    tombstone: MemoryRecord
    event: DomainEvent
    outbox_destinations: tuple[str, ...]


def _plain_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain_json(item) for item in value]
    return value


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


_HEADER = _canonical({"format": "age-new-tombstone-journal", "version": 1, "genesis_hash": _GENESIS_HASH}) + b"\n"


def _scope_to_json(scope: ScopeRef) -> dict[str, str | None]:
    return {"type": scope.scope_type.value,
            "id": str(scope.scope_id) if scope.scope_id is not None else None}


def _scope_from_json(raw: object) -> ScopeRef:
    if not isinstance(raw, dict) or set(raw) != {"type", "id"}:
        raise TombstoneJournalError("journal scope fields are invalid")
    kind = ScopeType(raw["type"])
    identifier = raw["id"]
    typed = {
        ScopeType.AGENT_LOCAL: AgentId,
        ScopeType.TASK: TaskId,
        ScopeType.WORKSPACE: WorkspaceId,
        ScopeType.GLOBAL: None,
    }[kind]
    if typed is None:
        if identifier is not None:
            raise TombstoneJournalError("global scope cannot have an id")
        return ScopeRef(kind, None)
    if not isinstance(identifier, str) or not identifier:
        raise TombstoneJournalError("non-global scope requires an id")
    return ScopeRef(kind, typed(identifier))


def _memory_to_json(record: MemoryRecord) -> dict[str, Any]:
    def relation(value: MemoryVersionRef | None):
        return ({"memory_id": str(value.memory_id), "version": value.record_version}
                if value is not None else None)
    return {
        "memory_id": str(record.memory_id), "record_version": record.record_version,
        "record_type": record.record_type.value, "scope": _scope_to_json(record.scope),
        "subject": record.subject, "predicate": record.predicate, "claim": record.claim,
        "evidence_refs": [{
            "evidence_id": str(item.evidence_id), "source_ref": item.source_ref,
            "evidence_grade": item.evidence_grade.value,
            "observed_at": item.observed_at.isoformat(),
            "valid_from": item.valid_from.isoformat() if item.valid_from else None,
            "valid_until": item.valid_until.isoformat() if item.valid_until else None,
        } for item in record.evidence_refs],
        "evidence_grade": record.evidence_grade.value,
        "created_at": record.created_at.isoformat(),
        "observed_at": record.observed_at.isoformat(),
        "created_by": record.created_by, "idempotency_key": record.idempotency_key,
        "status": record.status.value,
        "valid_from": record.valid_from.isoformat() if record.valid_from else None,
        "valid_until": record.valid_until.isoformat() if record.valid_until else None,
        "supersedes": relation(record.supersedes), "retracts": relation(record.retracts),
    }


def _memory_from_json(raw: object) -> MemoryRecord:
    if not isinstance(raw, dict) or set(raw) != {
        "memory_id", "record_version", "record_type", "scope", "subject",
        "predicate", "claim", "evidence_refs", "evidence_grade", "created_at",
        "observed_at", "created_by", "idempotency_key", "status", "valid_from",
        "valid_until", "supersedes", "retracts",
    }:
        raise TombstoneJournalError("journal tombstone fields are invalid")
    try:
        def relation(value):
            if value is None:
                return None
            if not isinstance(value, dict) or set(value) != {"memory_id", "version"}:
                raise TombstoneJournalError("journal memory lineage is invalid")
            return MemoryVersionRef(MemoryId(value["memory_id"]), value["version"])
        evidence_raw = raw["evidence_refs"]
        if not isinstance(evidence_raw, list):
            raise TombstoneJournalError("journal evidence_refs must be a list")
        evidence = tuple(EvidenceRef(
            EvidenceId(item["evidence_id"]), item["source_ref"],
            EvidenceGrade(item["evidence_grade"]),
            datetime.fromisoformat(item["observed_at"]),
            datetime.fromisoformat(item["valid_from"]) if item["valid_from"] else None,
            datetime.fromisoformat(item["valid_until"]) if item["valid_until"] else None,
        ) for item in evidence_raw)
        record = MemoryRecord(
            memory_id=MemoryId(raw["memory_id"]), record_version=raw["record_version"],
            record_type=MemoryRecordType(raw["record_type"]),
            scope=_scope_from_json(raw["scope"]), subject=raw["subject"],
            predicate=raw["predicate"], claim=raw["claim"], evidence_refs=evidence,
            evidence_grade=EvidenceGrade(raw["evidence_grade"]),
            created_at=datetime.fromisoformat(raw["created_at"]),
            observed_at=datetime.fromisoformat(raw["observed_at"]),
            created_by=raw["created_by"], idempotency_key=raw["idempotency_key"],
            status=MemoryStatus(raw["status"]),
            valid_from=datetime.fromisoformat(raw["valid_from"]) if raw["valid_from"] else None,
            valid_until=datetime.fromisoformat(raw["valid_until"]) if raw["valid_until"] else None,
            supersedes=relation(raw["supersedes"]), retracts=relation(raw["retracts"]),
        )
    except TombstoneJournalError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise TombstoneJournalError("journal tombstone payload is invalid") from exc
    if record.status is not MemoryStatus.TOMBSTONED:
        raise TombstoneJournalError("journal record is not a tombstone")
    return record


def _event_to_json(event: DomainEvent) -> dict[str, Any]:
    def identity(value):
        return str(value) if value is not None else None
    payload = None
    if event.payload is not None:
        payload = _plain_json(event.payload)
    return {
        "event_id": str(event.event_id), "event_type": event.event_type,
        "schema_version": event.schema_version, "timestamp": event.timestamp.isoformat(),
        "sequence": event.sequence, "payload": payload, "payload_ref": event.payload_ref,
        "workspace_id": identity(event.workspace_id), "task_id": identity(event.task_id),
        "agent_id": identity(event.agent_id), "tab_id": identity(event.tab_id),
        "page_id": identity(event.page_id), "conversation_id": identity(event.conversation_id),
        "context_id": identity(event.context_id), "model_id": identity(event.model_id),
        "execution_session_id": identity(event.execution_session_id),
        "parent_event_id": identity(event.parent_event_id),
        "causation_id": identity(event.causation_id),
    }


def _event_from_json(raw: object) -> DomainEvent:
    if not isinstance(raw, dict) or set(raw) != {
        "event_id", "event_type", "schema_version", "timestamp", "sequence",
        "payload", "payload_ref", "workspace_id", "task_id", "agent_id",
        "tab_id", "page_id", "conversation_id", "context_id", "model_id",
        "execution_session_id", "parent_event_id", "causation_id",
    }:
        raise TombstoneJournalError("journal event fields are invalid")
    id_types = {
        "workspace_id": WorkspaceId, "task_id": TaskId, "agent_id": AgentId,
        "tab_id": TabId, "page_id": PageId, "conversation_id": ConversationId,
        "context_id": ContextId, "model_id": ModelId,
        "execution_session_id": ExecutionSessionId,
        "parent_event_id": EventId, "causation_id": EventId,
    }
    try:
        identities = {key: kind(raw[key]) if raw[key] is not None else None
                      for key, kind in id_types.items()}
        event = DomainEvent(
            event_id=EventId(raw["event_id"]), event_type=raw["event_type"],
            schema_version=raw["schema_version"],
            timestamp=datetime.fromisoformat(raw["timestamp"]),
            sequence=raw["sequence"], payload=raw["payload"],
            payload_ref=raw["payload_ref"], **identities,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise TombstoneJournalError("journal event payload is invalid") from exc
    if event.event_type != "memory.tombstoned":
        raise TombstoneJournalError("journal event type is not memory.tombstoned")
    return event


class TombstoneJournal:
    """Durable POSIX-locked writer; multi-process appends are serialized by flock."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError("tombstone journal path must be absolute")
        if not self.path.parent.is_dir():
            raise FileNotFoundError("tombstone journal parent directory must exist")

    @property
    def head_path(self) -> Path:
        return self.path.with_name(self.path.name + ".head")

    @staticmethod
    def _head_payload(sequence: int, record_hash: str) -> dict[str, Any]:
        core = {"sequence": sequence, "record_hash": record_hash}
        return core | {"checksum": hashlib.sha256(_canonical(core)).hexdigest()}

    def _validate_head(self, entries: tuple[TombstoneJournalEntry, ...]) -> None:
        if not self.head_path.is_file():
            raise TombstoneJournalError("tombstone journal head anchor is missing")
        try:
            raw_bytes = self.head_path.read_bytes()
            raw = json.loads(raw_bytes)
            expected = self._head_payload(
                len(entries), entries[-1].record_hash if entries else _GENESIS_HASH,
            )
            if (
                not isinstance(raw, dict)
                or isinstance(raw.get("sequence"), bool)
                or not isinstance(raw.get("sequence"), int)
                or raw != expected
                or _canonical(raw) + b"\n" != raw_bytes
            ):
                raise ValueError("journal head anchor does not match the journal")
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise TombstoneJournalError("tombstone journal head anchor is invalid") from exc

    def _publish_head(self, sequence: int, record_hash: str) -> None:
        payload = _canonical(self._head_payload(sequence, record_hash)) + b"\n"
        descriptor, name = tempfile.mkstemp(
            prefix=".tombstone-head-", dir=self.path.parent,
        )
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.head_path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)

    def initialize(self) -> None:
        """Create the explicit journal genesis marker and independent head anchor."""
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            self.read_all()
            return
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(_HEADER)
                stream.flush()
                os.fsync(stream.fileno())
            head_descriptor = os.open(
                self.head_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600,
            )
            with os.fdopen(head_descriptor, "wb") as stream:
                stream.write(_canonical(self._head_payload(0, _GENESIS_HASH)) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except BaseException:
            # Leave any partially initialized state in place: subsequent startup
            # must fail closed rather than silently recreate a possibly lost journal.
            raise

    def read_all(self) -> tuple[TombstoneJournalEntry, ...]:
        if not self.path.is_file():
            raise TombstoneJournalError("required tombstone journal is missing")
        with self.path.open("rb") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
            try:
                data = stream.read()
                entries = self._decode(data)
                self._validate_head(entries)
                return entries
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def locked_entries(self):
        """Hold an exclusive journal lock while a recovery snapshot is consumed."""
        if not self.path.is_file():
            raise TombstoneJournalError("required tombstone journal is missing")
        with self.path.open("rb") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                entries = self._decode(stream.read())
                self._validate_head(entries)
                yield entries
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def append(
        self, tombstone: MemoryRecord, event: DomainEvent,
        *, outbox_destinations: tuple[str, ...] = (),
    ) -> TombstoneJournalEntry:
        if not isinstance(tombstone, MemoryRecord) or tombstone.status is not MemoryStatus.TOMBSTONED:
            raise TypeError("tombstone must be a tombstoned MemoryRecord")
        if not isinstance(event, DomainEvent) or event.event_type != "memory.tombstoned":
            raise TypeError("event must be a memory.tombstoned DomainEvent")
        if not isinstance(outbox_destinations, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in outbox_destinations
        ):
            raise TypeError("outbox_destinations must be a tuple of non-empty strings")
        if len(set(outbox_destinations)) != len(outbox_destinations):
            raise ValueError("outbox destinations must be unique")
        if event.payload is None or (
            event.payload.get("memory_id") != str(tombstone.memory_id)
            or event.payload.get("record_version") != tombstone.record_version
        ):
            raise ValueError("event payload must identify the exact tombstone version")
        payload = {
            "tombstone": _memory_to_json(tombstone), "event": _event_to_json(event),
            "outbox_destinations": list(outbox_destinations),
        }
        if not self.path.is_file():
            raise TombstoneJournalError("tombstone journal must be initialized before appending")
        with self.path.open("r+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                data = stream.read()
                entries = self._decode(data)
                self._validate_head(entries)
                if any(item.event.event_id == event.event_id for item in entries):
                    existing = next(item for item in entries if item.event.event_id == event.event_id)
                    if (existing.tombstone != tombstone or existing.event != event
                            or existing.outbox_destinations != outbox_destinations):
                        raise TombstoneJournalError("event id was reused with different tombstone data")
                    return existing
                sequence = len(entries) + 1
                previous_hash = entries[-1].record_hash if entries else _GENESIS_HASH
                core = {"sequence": sequence, "previous_hash": previous_hash, "payload": payload}
                record_hash = hashlib.sha256(_canonical(core)).hexdigest()
                line = _canonical(core | {"record_hash": record_hash}) + b"\n"
                stream.seek(0, os.SEEK_END)
                stream.write(line)
                stream.flush()
                os.fsync(stream.fileno())
                self._publish_head(sequence, record_hash)
                return TombstoneJournalEntry(
                    sequence, previous_hash, record_hash, tombstone, event,
                    outbox_destinations,
                )
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _decode(data: bytes) -> tuple[TombstoneJournalEntry, ...]:
        if not data.startswith(_HEADER):
            raise TombstoneJournalError("tombstone journal genesis header is missing or invalid")
        body = data[len(_HEADER):]
        if not body:
            return ()
        if not body.endswith(b"\n"):
            raise TombstoneJournalError("tombstone journal ends with a truncated record")
        entries = []
        previous_hash = _GENESIS_HASH
        for expected_sequence, line in enumerate(body.splitlines(), start=1):
            try:
                raw = json.loads(line)
                if not isinstance(raw, dict) or set(raw) != {
                    "sequence", "previous_hash", "payload", "record_hash"
                }:
                    raise ValueError("invalid journal envelope")
                core = {key: raw[key] for key in ("sequence", "previous_hash", "payload")}
                digest = hashlib.sha256(_canonical(core)).hexdigest()
                if (
                    isinstance(raw["sequence"], bool)
                    or not isinstance(raw["sequence"], int)
                    or raw["sequence"] != expected_sequence
                    or raw["previous_hash"] != previous_hash
                    or not isinstance(raw["record_hash"], str)
                ):
                    raise ValueError("journal sequence/hash chain is broken")
                if raw["record_hash"] != digest or _canonical(raw) != line:
                    raise ValueError("journal record hash or canonical encoding is invalid")
                payload = raw["payload"]
                if not isinstance(payload, dict) or set(payload) != {
                    "tombstone", "event", "outbox_destinations"
                }:
                    raise ValueError("invalid tombstone journal payload")
                destinations = payload["outbox_destinations"]
                if not isinstance(destinations, list) or any(
                    not isinstance(item, str) or not item.strip() for item in destinations
                ) or len(set(destinations)) != len(destinations):
                    raise ValueError("invalid outbox destinations")
                tombstone = _memory_from_json(payload["tombstone"])
                event = _event_from_json(payload["event"])
                if event.payload is None or (
                    event.payload.get("memory_id") != str(tombstone.memory_id)
                    or event.payload.get("record_version") != tombstone.record_version
                ):
                    raise ValueError("journal event does not identify its exact tombstone version")
                entries.append(TombstoneJournalEntry(
                    expected_sequence, previous_hash, digest, tombstone, event,
                    tuple(destinations),
                ))
                previous_hash = digest
            except TombstoneJournalError:
                raise
            except (UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
                raise TombstoneJournalError(
                    f"tombstone journal record {expected_sequence} is invalid"
                ) from exc
        return tuple(entries)



def _apply_tombstone_entry(unit_of_work, entry: TombstoneJournalEntry) -> None:
    unit_of_work.memories.append(
        unit_of_work.connection, entry.tombstone,
    )
    unit_of_work.artifacts.revoke_references_for_owner(
        unit_of_work.connection,
        owner_type="memory",
        owner_id=str(entry.tombstone.memory_id),
        revoked_at=entry.tombstone.created_at,
    )
    existing_event = unit_of_work.events.get(
        unit_of_work.connection, entry.event.event_id,
    )
    if existing_event is None:
        unit_of_work.events.append(unit_of_work.connection, entry.event)
    elif existing_event != entry.event:
        raise TombstoneJournalError(
            "event id in restored database conflicts with the journal"
        )
    for destination in entry.outbox_destinations:
        unit_of_work.outbox.enqueue(
            unit_of_work.connection, entry.event.event_id, destination,
        )


def _replay_tombstone_entries(database, entries: tuple[TombstoneJournalEntry, ...]) -> int:
    """Replay a fixed journal snapshot in one SQLite transaction."""
    with database.transaction() as unit_of_work:
        for entry in entries:
            _apply_tombstone_entry(unit_of_work, entry)
    return len(entries)


def replay_tombstone_journal(database, journal: TombstoneJournal) -> int:
    """Replay under the same DB-then-journal lock order used by deletion writes."""
    from age_new.persistence.database import SQLiteDatabase

    if not isinstance(database, SQLiteDatabase):
        raise TypeError("database must be SQLiteDatabase")
    if not isinstance(journal, TombstoneJournal):
        raise TypeError("journal must be TombstoneJournal")
    # Deletion acquires SQLite's write transaction before flocking the journal.
    # Preserve that order here to avoid a startup/delete lock inversion.
    with database.transaction() as unit_of_work:
        with journal.locked_entries() as entries:
            for entry in entries:
                _apply_tombstone_entry(unit_of_work, entry)
    return len(entries)
