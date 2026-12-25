"""Stable, non-expiring coordination for artifact restore and physical purge."""
from __future__ import annotations
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import uuid4


class ArtifactMaintenanceError(RuntimeError):
    """Artifact maintenance cannot proceed without violating a safety invariant."""


class ArtifactMaintenanceDatabase:
    """Dedicated SQLite DB whose file is never replaced by catalog restore."""
    def __init__(self, path: str | Path) -> None:
        from .database import SQLiteDatabase
        self.path = Path(path).absolute()
        if str(path) == ":memory:":
            raise ValueError("maintenance control DB must be file-backed")
        self._database = SQLiteDatabase(self.path)
        self._database.initialize()

    def transaction(self):
        return self._database.transaction()


class ArtifactMaintenanceLock:
    """Owner-released lock in a stable control DB, independent of catalog DB."""
    def __init__(self, database: ArtifactMaintenanceDatabase) -> None:
        if not isinstance(database, ArtifactMaintenanceDatabase):
            raise TypeError("database must be ArtifactMaintenanceDatabase")
        self.database = database

    @staticmethod
    def assert_unlocked(connection) -> None:
        row = connection.execute("SELECT owner_id FROM artifact_maintenance_lock WHERE singleton = 1").fetchone()
        if row is None:
            raise ArtifactMaintenanceError("artifact maintenance lock row is missing")
        if row["owner_id"] is not None:
            raise ArtifactMaintenanceError("artifact restore maintenance lock is held")

    @contextmanager
    def unlocked_guard(self):
        """Hold the stable control DB writer lock while purge records deletion intent."""
        with self.database.transaction() as unit:
            self.assert_unlocked(unit.connection)
            yield unit.connection

    def current_owner(self) -> tuple[str, str] | None:
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT owner_id, acquired_at FROM artifact_maintenance_lock WHERE singleton = 1"
            ).fetchone()
        if row is None:
            raise ArtifactMaintenanceError("artifact maintenance lock row is missing")
        return None if row["owner_id"] is None else (row["owner_id"], row["acquired_at"])

    def assert_owner(self, owner_id: str) -> None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("maintenance lock owner_id must be non-empty")
        current = self.current_owner()
        if current is None or current[0] != owner_id:
            raise ArtifactMaintenanceError("maintenance lock is not held by the supplied owner")

    def acquire(self, *, catalog_database, now: datetime | None = None) -> str:
        acquired_at = now or datetime.now(timezone.utc)
        if not isinstance(acquired_at, datetime) or acquired_at.tzinfo is None or acquired_at.utcoffset() is None:
            raise ValueError("maintenance lock time must be timezone-aware")
        if catalog_database.path.resolve() == self.database.path.resolve():
            raise ArtifactMaintenanceError("maintenance control DB must be separate from artifact catalog DB")
        owner_id = str(uuid4())
        # This BEGIN IMMEDIATE serializes with purge's deletion-intent commit.
        with self.database.transaction() as unit:
            with catalog_database.transaction() as catalog:
                active = catalog.connection.execute(
                    "SELECT job_id FROM artifact_purge_jobs WHERE state = 'deleting' LIMIT 1"
                ).fetchone()
            if active is not None:
                raise ArtifactMaintenanceError("restore cannot acquire maintenance lock while physical purge is in progress")
            row = unit.connection.execute(
                "SELECT owner_id FROM artifact_maintenance_lock WHERE singleton = 1"
            ).fetchone()
            if row is None:
                raise ArtifactMaintenanceError("artifact maintenance lock row is missing")
            if row["owner_id"] is not None:
                raise ArtifactMaintenanceError("artifact maintenance lock is already held")
            updated = unit.connection.execute(
                "UPDATE artifact_maintenance_lock SET owner_id = ?, acquired_at = ? "
                "WHERE singleton = 1 AND owner_id IS NULL",
                (owner_id, acquired_at.astimezone(timezone.utc).isoformat()),
            )
            if updated.rowcount != 1:
                raise ArtifactMaintenanceError("maintenance lock acquisition lost serialization")
        return owner_id

    def release(self, owner_id: str) -> None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("maintenance lock owner_id must be non-empty")
        with self.database.transaction() as unit:
            updated = unit.connection.execute(
                "UPDATE artifact_maintenance_lock SET owner_id = NULL, acquired_at = NULL "
                "WHERE singleton = 1 AND owner_id = ?", (owner_id,),
            )
            if updated.rowcount != 1:
                raise ArtifactMaintenanceError("maintenance lock is not held by this owner")

    @contextmanager
    def held(self, *, catalog_database, now: datetime | None = None) -> Iterator[str]:
        owner_id = self.acquire(catalog_database=catalog_database, now=now)
        try:
            yield owner_id
        finally:
            self.release(owner_id)

    def release_stale(self, owner_id: str, *, operator_confirmed_quiescent: bool) -> None:
        if operator_confirmed_quiescent is not True:
            raise ArtifactMaintenanceError("operator confirmation is required to release a stale lock")
        self.release(owner_id)
