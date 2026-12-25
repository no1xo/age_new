"""Transactional SQLite catalog for immutable artifact objects and references.

Object bytes must already be durably published and verified by ArtifactStorage
before register_object() is called. This catalog does not authorize reads or
perform storage I/O, retention evaluation, backup pinning, or physical purge;
those operations are owned by their separate service components.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import re
import sqlite3

from age_new.artifacts import ArtifactRef
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ArtifactReferenceId


_OWNER_PURPOSES = {
    "checkpoint": "checkpoint_payload",
    "event": "event_payload",
    "evidence": "evidence_source",
    "execution_session": "execution_output",
    "media_asset": "media_asset",
    "memory": "memory_evidence",
    "observation": "observation_payload",
    "operation": "operation_result",
    "task": "task_result",
    "tool_invocation": "tool_result",
}
_SAFE_OWNER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_RETENTION_CLASS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


class ArtifactCatalogError(RuntimeError):
    """Base error for artifact metadata and reference lifecycle failures."""


class ArtifactCatalogConflict(ArtifactCatalogError):
    """An immutable object or owner reference conflicts with existing catalog data."""


class ArtifactObjectState(StrEnum):
    AVAILABLE = "available"
    PURGE_PENDING = "purge_pending"
    PURGED = "purged"


@dataclass(frozen=True, slots=True)
class ArtifactObjectRecord:
    sha256: str
    byte_size: int
    media_type: str
    created_at: datetime
    retention_class: str
    state: ArtifactObjectState

    @property
    def reference(self) -> ArtifactRef:
        return ArtifactRef(self.sha256, self.byte_size)


@dataclass(frozen=True, slots=True)
class ArtifactReferenceRecord:
    reference_id: ArtifactReferenceId
    artifact: ArtifactRef
    owner_type: str
    owner_id: str
    purpose: str
    scope: ScopeRef
    created_at: datetime
    revoked_at: datetime | None


def _aware(value: datetime | None, name: str) -> datetime:
    result = value or datetime.now(timezone.utc)
    if not isinstance(result, datetime) or result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return result.astimezone(timezone.utc)


def _validate_owner(owner_type: str, owner_id: str) -> str:
    if not isinstance(owner_type, str) or owner_type not in _OWNER_PURPOSES:
        raise ValueError("owner_type is not a registered artifact owner")
    if not isinstance(owner_id, str) or not _SAFE_OWNER_ID.fullmatch(owner_id):
        raise ValueError("owner_id must be a safe 1-128 character identifier")
    return _OWNER_PURPOSES[owner_type]


def _scope_values(scope: ScopeRef) -> tuple[str, str | None]:
    if not isinstance(scope, ScopeRef):
        raise TypeError("scope must be ScopeRef")
    return scope.scope_type.value, str(scope.scope_id) if scope.scope_id is not None else None


def _scope_from_row(row: sqlite3.Row) -> ScopeRef:
    from age_new.domain.ids import AgentId, TaskId, WorkspaceId

    scope_type = ScopeType(row["scope_type"])
    identifier = row["scope_id"]
    typed = {
        ScopeType.AGENT_LOCAL: AgentId,
        ScopeType.TASK: TaskId,
        ScopeType.WORKSPACE: WorkspaceId,
        ScopeType.GLOBAL: None,
    }[scope_type]
    if typed is None:
        if identifier is not None:
            raise ArtifactCatalogError("global artifact reference cannot have a scope id")
        return ScopeRef(scope_type)
    if not isinstance(identifier, str) or not identifier:
        raise ArtifactCatalogError("scoped artifact reference has no scope id")
    return ScopeRef(scope_type, typed(identifier))


class ArtifactCatalog:
    """Owns artifact metadata and owner-reference lifecycle inside SQLite UoWs."""

    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("artifact catalog writes require an active unit-of-work transaction")

    def register_object(
        self,
        connection: sqlite3.Connection,
        reference: ArtifactRef,
        *,
        media_type: str,
        retention_class: str,
        created_at: datetime | None = None,
    ) -> ArtifactObjectRecord:
        """Register already-published bytes; reactivation requires a verified re-upload."""
        self._require_transaction(connection)
        if not isinstance(reference, ArtifactRef):
            raise TypeError("reference must be ArtifactRef")
        if (
            not isinstance(media_type, str)
            or not media_type.strip()
            or len(media_type.strip()) > 255
            or any(ord(char) < 0x20 for char in media_type)
        ):
            raise ValueError("media_type must be a bounded, non-empty, single-line value")
        if (
            not isinstance(retention_class, str)
            or not _SAFE_RETENTION_CLASS.fullmatch(retention_class)
        ):
            raise ValueError("retention_class must be a configured safe policy label")
        timestamp = _aware(created_at, "created_at").isoformat()

        connection.execute(
            """
            INSERT INTO artifact_objects (
                sha256, byte_size, media_type, created_at, retention_class, state
            ) VALUES (?, ?, ?, ?, ?, 'available')
            ON CONFLICT(sha256) DO NOTHING
            """,
            (
                reference.sha256, reference.byte_size, media_type.strip(),
                timestamp, retention_class,
            ),
        )
        row = connection.execute(
            "SELECT * FROM artifact_objects WHERE sha256 = ?",
            (reference.sha256,),
        ).fetchone()
        if row is None:
            raise ArtifactCatalogError("artifact object registration did not persist")
        if row["byte_size"] != reference.byte_size:
            raise ArtifactCatalogConflict("artifact digest is registered with a different byte size")
        if row["retention_class"] != retention_class:
            raise ArtifactCatalogConflict("artifact digest is registered with a different retention class")
        if row["media_type"] != media_type.strip():
            raise ArtifactCatalogConflict("artifact digest is registered with a different media type")
        if row["state"] == ArtifactObjectState.PURGE_PENDING.value:
            raise ArtifactCatalogConflict("artifact is pending purge and cannot receive new references")
        if row["state"] == ArtifactObjectState.PURGED.value:
            connection.execute(
                "UPDATE artifact_objects SET state = 'available' WHERE sha256 = ? AND state = 'purged'",
                (reference.sha256,),
            )
            row = connection.execute(
                "SELECT * FROM artifact_objects WHERE sha256 = ?",
                (reference.sha256,),
            ).fetchone()
        return self._object_from_row(row)

    def get_object(
        self, connection: sqlite3.Connection, sha256: str,
    ) -> ArtifactObjectRecord | None:
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        row = connection.execute(
            "SELECT * FROM artifact_objects WHERE sha256 = ?", (sha256,),
        ).fetchone()
        return self._object_from_row(row) if row is not None else None

    def create_reference(
        self,
        connection: sqlite3.Connection,
        reference: ArtifactRef,
        *,
        owner_type: str,
        owner_id: str,
        scope: ScopeRef,
        reference_id: ArtifactReferenceId | None = None,
        created_at: datetime | None = None,
    ) -> ArtifactReferenceRecord:
        """Create an idempotent owner link in the same transaction as its owner write."""
        self._require_transaction(connection)
        if not isinstance(reference, ArtifactRef):
            raise TypeError("reference must be ArtifactRef")
        purpose = _validate_owner(owner_type, owner_id)
        if reference_id is None:
            reference_id = ArtifactReferenceId.new()
        if not isinstance(reference_id, ArtifactReferenceId):
            raise TypeError("reference_id must be ArtifactReferenceId")
        scope_type, scope_id = _scope_values(scope)
        timestamp = _aware(created_at, "created_at").isoformat()

        obj = self.get_object(connection, reference.sha256)
        if obj is None or obj.byte_size != reference.byte_size:
            raise KeyError("artifact object must be registered before creating a reference")
        if obj.state is not ArtifactObjectState.AVAILABLE:
            raise ArtifactCatalogConflict("only available artifact objects can receive references")

        connection.execute(
            """
            INSERT INTO artifact_references (
                reference_id, sha256, owner_type, owner_id, purpose,
                scope_type, scope_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(owner_type, owner_id, purpose, sha256) WHERE revoked_at IS NULL DO NOTHING
            """,
            (
                str(reference_id), reference.sha256, owner_type, owner_id, purpose,
                scope_type, scope_id, timestamp,
            ),
        )
        row = connection.execute(
            """
            SELECT * FROM artifact_references
            WHERE owner_type = ? AND owner_id = ? AND purpose = ? AND sha256 = ?
              AND revoked_at IS NULL
            """,
            (owner_type, owner_id, purpose, reference.sha256),
        ).fetchone()
        if row is None:
            raise ArtifactCatalogConflict("artifact reference identity conflicts with another owner")
        if row["scope_type"] != scope_type or row["scope_id"] != scope_id:
            raise ArtifactCatalogConflict("existing artifact reference has a different scope")
        return self._reference_from_row(row, reference.byte_size)

    def get_reference(
        self, connection: sqlite3.Connection, reference_id: ArtifactReferenceId,
    ) -> ArtifactReferenceRecord | None:
        if not isinstance(reference_id, ArtifactReferenceId):
            raise TypeError("reference_id must be ArtifactReferenceId")
        row = connection.execute(
            """
            SELECT r.*, o.byte_size FROM artifact_references r
            JOIN artifact_objects o ON o.sha256 = r.sha256
            WHERE r.reference_id = ?
            """,
            (str(reference_id),),
        ).fetchone()
        return self._reference_from_row(row, row["byte_size"]) if row is not None else None

    def list_references_for_object(
        self,
        connection: sqlite3.Connection,
        reference: ArtifactRef,
        *,
        include_revoked: bool = False,
    ) -> tuple[ArtifactReferenceRecord, ...]:
        if not isinstance(reference, ArtifactRef):
            raise TypeError("reference must be ArtifactRef")
        obj = self.get_object(connection, reference.sha256)
        if obj is None:
            return ()
        if obj.byte_size != reference.byte_size:
            raise ArtifactCatalogConflict("artifact reference byte size does not match catalog metadata")
        if not isinstance(include_revoked, bool):
            raise TypeError("include_revoked must be bool")
        query = """
            SELECT r.*, o.byte_size FROM artifact_references r
            JOIN artifact_objects o ON o.sha256 = r.sha256
            WHERE r.sha256 = ?
        """
        if not include_revoked:
            query += " AND r.revoked_at IS NULL"
        query += " ORDER BY r.created_at, r.reference_id"
        rows = connection.execute(query, (reference.sha256,)).fetchall()
        return tuple(self._reference_from_row(row, row["byte_size"]) for row in rows)

    def revoke_reference(
        self,
        connection: sqlite3.Connection,
        reference_id: ArtifactReferenceId,
        *,
        revoked_at: datetime | None = None,
    ) -> ArtifactReferenceRecord:
        self._require_transaction(connection)
        if not isinstance(reference_id, ArtifactReferenceId):
            raise TypeError("reference_id must be ArtifactReferenceId")
        timestamp = _aware(revoked_at, "revoked_at").isoformat()
        current = self.get_reference(connection, reference_id)
        if current is None:
            raise KeyError("artifact reference does not exist")
        if current.revoked_at is None:
            connection.execute(
                """
                UPDATE artifact_references SET revoked_at = ?
                WHERE reference_id = ? AND revoked_at IS NULL
                """,
                (timestamp, str(reference_id)),
            )
        updated = self.get_reference(connection, reference_id)
        if updated is None:
            raise ArtifactCatalogError("artifact reference disappeared during revocation")
        return updated

    def revoke_references_for_owner(
        self,
        connection: sqlite3.Connection,
        *,
        owner_type: str,
        owner_id: str,
        revoked_at: datetime | None = None,
    ) -> int:
        self._require_transaction(connection)
        _validate_owner(owner_type, owner_id)
        timestamp = _aware(revoked_at, "revoked_at").isoformat()
        cursor = connection.execute(
            """
            UPDATE artifact_references SET revoked_at = ?
            WHERE owner_type = ? AND owner_id = ? AND revoked_at IS NULL
            """,
            (timestamp, owner_type, owner_id),
        )
        return cursor.rowcount

    @staticmethod
    def _object_from_row(row: sqlite3.Row) -> ArtifactObjectRecord:
        return ArtifactObjectRecord(
            sha256=row["sha256"],
            byte_size=row["byte_size"],
            media_type=row["media_type"],
            created_at=datetime.fromisoformat(row["created_at"]),
            retention_class=row["retention_class"],
            state=ArtifactObjectState(row["state"]),
        )

    @staticmethod
    def _reference_from_row(
        row: sqlite3.Row, byte_size: int,
    ) -> ArtifactReferenceRecord:
        return ArtifactReferenceRecord(
            reference_id=ArtifactReferenceId(row["reference_id"]),
            artifact=ArtifactRef(row["sha256"], byte_size),
            owner_type=row["owner_type"],
            owner_id=row["owner_id"],
            purpose=row["purpose"],
            scope=_scope_from_row(row),
            created_at=datetime.fromisoformat(row["created_at"]),
            revoked_at=(
                datetime.fromisoformat(row["revoked_at"])
                if row["revoked_at"] is not None else None
            ),
        )
