"""Durable mutual exclusion for artifact restore and physical purge."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator
from uuid import uuid4


class ArtifactMaintenanceError(RuntimeError):
    """Artifact maintenance cannot proceed without violating a safety invariant."""


class ArtifactMaintenanceLock:
    """A non-expiring, owner-released maintenance lock stored in the active DB.

    A process crash intentionally leaves the lock held. Recovery requires an
    operator to establish that restore activity has stopped before releasing it.
    """

    def __init__(self, database) -> None:
        if database is None or not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide SQLiteDatabase.transaction()")
        self.database = database

    @staticmethod
    def assert_unlocked(connection) -> None:
        row = connection.execute(
            "SELECT owner_id FROM artifact_maintenance_lock WHERE singleton = 1"
        ).fetchone()
        if row is None:
            raise ArtifactMaintenanceError("artifact maintenance lock row is missing")
        if row["owner_id"] is not None:
            raise ArtifactMaintenanceError("artifact restore maintenance lock is held")

    def current_owner(self) -> tuple[str, str] | None:
        """Return the durable lock owner and acquisition timestamp, if held."""
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT owner_id, acquired_at FROM artifact_maintenance_lock WHERE singleton = 1"
            ).fetchone()
        if row is None:
            raise ArtifactMaintenanceError("artifact maintenance lock row is missing")
        if row["owner_id"] is None:
            return None
        return row["owner_id"], row["acquired_at"]

    def assert_owner(self, owner_id: str) -> None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("maintenance lock owner_id must be non-empty")
        current = self.current_owner()
        if current is None or current[0] != owner_id:
            raise ArtifactMaintenanceError("maintenance lock is not held by the supplied owner")

    def acquire(self, *, now: datetime | None = None) -> str:
        acquired_at = now or datetime.now(timezone.utc)
        if not isinstance(acquired_at, datetime) or acquired_at.tzinfo is None or acquired_at.utcoffset() is None:
            raise ValueError("maintenance lock time must be timezone-aware")
        owner_id = str(uuid4())
        with self.database.transaction() as unit:
            connection = unit.connection
            active = connection.execute(
                "SELECT job_id FROM artifact_purge_jobs WHERE state = 'deleting' LIMIT 1"
            ).fetchone()
            if active is not None:
                raise ArtifactMaintenanceError(
                    "restore cannot acquire maintenance lock while physical purge is in progress"
                )
            row = connection.execute(
                "SELECT owner_id FROM artifact_maintenance_lock WHERE singleton = 1"
            ).fetchone()
            if row is None:
                raise ArtifactMaintenanceError("artifact maintenance lock row is missing")
            if row["owner_id"] is not None:
                raise ArtifactMaintenanceError("artifact maintenance lock is already held")
            updated = connection.execute(
                """
                UPDATE artifact_maintenance_lock
                SET owner_id = ?, acquired_at = ?
                WHERE singleton = 1 AND owner_id IS NULL
                """,
                (owner_id, acquired_at.astimezone(timezone.utc).isoformat()),
            )
            if updated.rowcount != 1:
                raise ArtifactMaintenanceError("artifact maintenance lock acquisition lost its serialization")
        return owner_id

    def release(self, owner_id: str) -> None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("maintenance lock owner_id must be non-empty")
        with self.database.transaction() as unit:
            updated = unit.connection.execute(
                """
                UPDATE artifact_maintenance_lock
                SET owner_id = NULL, acquired_at = NULL
                WHERE singleton = 1 AND owner_id = ?
                """,
                (owner_id,),
            )
            if updated.rowcount != 1:
                raise ArtifactMaintenanceError("maintenance lock is not held by this owner")

    @contextmanager
    def held(self, *, now: datetime | None = None) -> Iterator[str]:
        owner_id = self.acquire(now=now)
        try:
            yield owner_id
        finally:
            self.release(owner_id)

    def release_stale(self, owner_id: str, *, operator_confirmed_quiescent: bool) -> None:
        """Explicit recovery hook; caller must independently prove restore is stopped."""
        if operator_confirmed_quiescent is not True:
            raise ArtifactMaintenanceError("operator confirmation is required to release a stale lock")
        self.release(owner_id)
