"""Durable pins protecting artifact bytes required by backup sets.

Pin creation and the artifact catalog snapshot are serialized in one SQLite
write transaction. A future purge worker must rely on the database trigger,
not an in-memory lock or caller-side reference count.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

import sqlite3


class ArtifactBackupPinError(RuntimeError):
    """Backup pin state is missing, inconsistent, or cannot transition safely."""


@dataclass(frozen=True, slots=True)
class ArtifactBackupPinSet:
    snapshot_id: str
    state: str
    created_at: datetime
    completed_at: datetime | None
    sha256s: tuple[str, ...]


def _utc(value: datetime | None, field: str) -> datetime:
    result = value or datetime.now(timezone.utc)
    if not isinstance(result, datetime) or result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return result.astimezone(timezone.utc)


def _snapshot_id(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("snapshot_id must be a canonical UUID string")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError("snapshot_id must be a canonical UUID string") from exc
    if str(parsed) != value:
        raise ValueError("snapshot_id must be a canonical UUID string")
    return value


class ArtifactBackupPinStore:
    """Transactional backup-set lifecycle and immutable per-object pins."""

    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("artifact backup pin writes require an active transaction")

    def begin_snapshot(
        self,
        connection: sqlite3.Connection,
        snapshot_id: str,
        *,
        created_at: datetime | None = None,
    ) -> ArtifactBackupPinSet:
        """Pin every unique object with a live reference in this DB snapshot.

        Call inside SQLiteDatabase.transaction(). SQLite's writer serialization
        makes this pin set atomic with respect to any future purge transition.
        """
        self._require_transaction(connection)
        identifier = _snapshot_id(snapshot_id)
        timestamp = _utc(created_at, "created_at")
        connection.execute(
            "INSERT INTO artifact_backup_sets(snapshot_id, state, created_at) VALUES (?, 'building', ?)",
            (identifier, timestamp.isoformat()),
        )
        rows = connection.execute(
            """
            SELECT DISTINCT o.sha256, o.state
            FROM artifact_references r
            JOIN artifact_objects o ON o.sha256 = r.sha256
            WHERE r.revoked_at IS NULL
            ORDER BY o.sha256
            """
        ).fetchall()
        unavailable = [row["sha256"] for row in rows if row["state"] != "available"]
        if unavailable:
            raise ArtifactBackupPinError(
                "active artifact references include objects that are not available"
            )
        for row in rows:
            connection.execute(
                """
                INSERT INTO artifact_backup_pins(snapshot_id, sha256, pinned_at)
                VALUES (?, ?, ?)
                """,
                (identifier, row["sha256"], timestamp.isoformat()),
            )
        return self.get_snapshot(connection, identifier)

    def complete_snapshot(
        self,
        connection: sqlite3.Connection,
        snapshot_id: str,
        *,
        completed_at: datetime | None = None,
    ) -> ArtifactBackupPinSet:
        self._require_transaction(connection)
        identifier = _snapshot_id(snapshot_id)
        timestamp = _utc(completed_at, "completed_at")
        current = self.get_snapshot(connection, identifier)
        if current.state == "complete":
            return current
        if current.state != "building":
            raise ArtifactBackupPinError("only a building backup set can be completed")
        connection.execute(
            """
            UPDATE artifact_backup_sets
            SET state = 'complete', completed_at = ?
            WHERE snapshot_id = ? AND state = 'building'
            """,
            (timestamp.isoformat(), identifier),
        )
        return self.get_snapshot(connection, identifier)

    def abort_snapshot(
        self, connection: sqlite3.Connection, snapshot_id: str,
    ) -> ArtifactBackupPinSet:
        self._require_transaction(connection)
        identifier = _snapshot_id(snapshot_id)
        current = self.get_snapshot(connection, identifier)
        if current.state == "aborted":
            return current
        if current.state != "building":
            raise ArtifactBackupPinError("only a building backup set can be aborted")
        connection.execute(
            "UPDATE artifact_backup_sets SET state = 'aborted' WHERE snapshot_id = ? AND state = 'building'",
            (identifier,),
        )
        return self.get_snapshot(connection, identifier)

    def retire_snapshot(
        self, connection: sqlite3.Connection, snapshot_id: str,
    ) -> ArtifactBackupPinSet:
        """Release purge protection only after the retained backup is retired."""
        self._require_transaction(connection)
        identifier = _snapshot_id(snapshot_id)
        current = self.get_snapshot(connection, identifier)
        if current.state == "retired":
            return current
        if current.state != "complete":
            raise ArtifactBackupPinError("only a complete backup set can be retired")
        connection.execute(
            "UPDATE artifact_backup_sets SET state = 'retired' WHERE snapshot_id = ? AND state = 'complete'",
            (identifier,),
        )
        return self.get_snapshot(connection, identifier)

    def get_snapshot(
        self, connection: sqlite3.Connection, snapshot_id: str,
    ) -> ArtifactBackupPinSet:
        identifier = _snapshot_id(snapshot_id)
        row = connection.execute(
            "SELECT * FROM artifact_backup_sets WHERE snapshot_id = ?",
            (identifier,),
        ).fetchone()
        if row is None:
            raise ArtifactBackupPinError("backup pin set does not exist")
        pins = connection.execute(
            "SELECT sha256 FROM artifact_backup_pins WHERE snapshot_id = ? ORDER BY sha256",
            (identifier,),
        ).fetchall()
        return ArtifactBackupPinSet(
            snapshot_id=identifier,
            state=row["state"],
            created_at=datetime.fromisoformat(row["created_at"]),
            completed_at=(
                datetime.fromisoformat(row["completed_at"])
                if row["completed_at"] is not None else None
            ),
            sha256s=tuple(pin["sha256"] for pin in pins),
        )
