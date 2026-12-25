"""Crash-safe, retention-gated physical artifact purge worker."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping
from uuid import uuid4

from age_new.artifacts import ArtifactPurgeStorage, ArtifactRef

from .artifact_retention import ArtifactRetentionEvaluator
from .artifact_maintenance import ArtifactMaintenanceLock


class ArtifactPurgeError(RuntimeError):
    """A purge job cannot proceed without violating an integrity invariant."""


@dataclass(frozen=True, slots=True)
class ArtifactPurgeFailure:
    sha256: str
    reason: str


@dataclass(frozen=True, slots=True)
class ArtifactPurgeRun:
    newly_claimed: int
    purged: int
    failed: tuple[ArtifactPurgeFailure, ...]
    pending_without_job: tuple[str, ...]


class ArtifactPurgeWorker:
    """Run bounded purge batches with durable intent and idempotent recovery.

    The storage adapter must implement delete_verified(reference) in addition
    to ArtifactStorage. The database moves an object to purge_pending and
    inserts its durable job before any bytes can be deleted. A second durable
    transition records deletion intent before unlink, making the post-unlink
    crash window distinguishable from an object that was already missing.
    """

    def __init__(
        self,
        database,
        storage: ArtifactPurgeStorage,
        *,
        retention_periods: Mapping[str, timedelta],
        evaluator: ArtifactRetentionEvaluator | None = None,
        maintenance_database,
    ) -> None:
        if not callable(getattr(storage, "delete_verified", None)):
            raise TypeError("storage must implement delete_verified(reference)")
        if maintenance_database is None or maintenance_database.path.resolve() == database.path.resolve():
            raise ValueError('a separate initialized maintenance_database is required')
        self.database = database
        self.maintenance_lock = ArtifactMaintenanceLock(maintenance_database)
        self.storage = storage
        self.retention_periods = dict(retention_periods)
        self.evaluator = evaluator or ArtifactRetentionEvaluator()

    def run_once(
        self,
        *,
        now: datetime | None = None,
        max_objects: int = 100,
    ) -> ArtifactPurgeRun:
        if not isinstance(max_objects, int) or isinstance(max_objects, bool) or not 1 <= max_objects <= 1000:
            raise ValueError("max_objects must be an integer between 1 and 1000")
        evaluation_time = now or datetime.now(timezone.utc)
        if (
            not isinstance(evaluation_time, datetime)
            or evaluation_time.tzinfo is None
            or evaluation_time.utcoffset() is None
        ):
            raise ValueError("now must be a timezone-aware datetime")
        evaluation_time = evaluation_time.astimezone(timezone.utc)

        newly_claimed = 0
        with self.database.transaction() as unit:
            connection = unit.connection
            decisions = self.evaluator.evaluate(
                connection,
                now=evaluation_time,
                retention_periods=self.retention_periods,
            )
            for decision in decisions:
                if newly_claimed >= max_objects:
                    break
                if not decision.eligible or decision.state != "available":
                    continue
                cursor = connection.execute(
                    """
                    UPDATE artifact_objects
                    SET state = 'purge_pending'
                    WHERE sha256 = ? AND state = 'available'
                    """,
                    (decision.sha256,),
                )
                if cursor.rowcount != 1:
                    continue
                connection.execute(
                    """
                    INSERT INTO artifact_purge_jobs(job_id, sha256, state, created_at)
                    VALUES (?, ?, 'claimed', ?)
                    """,
                    (str(uuid4()), decision.sha256, evaluation_time.isoformat()),
                )
                newly_claimed += 1

            jobs = connection.execute(
                """
                SELECT j.job_id, j.sha256, o.byte_size
                FROM artifact_purge_jobs j
                JOIN artifact_objects o ON o.sha256 = j.sha256
                WHERE j.state IN ('claimed', 'deleting')
                ORDER BY j.created_at, j.job_id
                LIMIT ?
                """,
                (max_objects,),
            ).fetchall()
            jobs = tuple((row["job_id"], row["sha256"], row["byte_size"]) for row in jobs)
            pending_without_job = tuple(
                row["sha256"]
                for row in connection.execute(
                    """
                    SELECT o.sha256 FROM artifact_objects o
                    LEFT JOIN artifact_purge_jobs j
                      ON j.sha256 = o.sha256 AND j.state IN ('claimed', 'deleting')
                    WHERE o.state = 'purge_pending' AND j.job_id IS NULL
                    ORDER BY o.sha256 LIMIT ?
                    """,
                    (max_objects,),
                ).fetchall()
            )

        purged = 0
        failures: list[ArtifactPurgeFailure] = []
        for job_id, sha256, byte_size in jobs:
            try:
                self._process_job(job_id, sha256, byte_size, now=evaluation_time)
                with self.database.transaction() as unit:
                    row = unit.connection.execute(
                        "SELECT state FROM artifact_purge_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                if row is not None and row["state"] == "completed":
                    purged += 1
            except Exception as exc:
                failures.append(ArtifactPurgeFailure(
                    sha256=sha256,
                    reason=type(exc).__name__,
                ))

        return ArtifactPurgeRun(
            newly_claimed=newly_claimed,
            purged=purged,
            failed=tuple(failures),
            pending_without_job=pending_without_job,
        )

    def _process_job(self, job_id: str, sha256: str, byte_size: int, *, now: datetime) -> None:
        reference = ArtifactRef(sha256, byte_size)
        with self.database.transaction() as unit:
            connection = unit.connection
            ArtifactMaintenanceLock.assert_unlocked(connection)
            job = connection.execute(
                "SELECT state FROM artifact_purge_jobs WHERE job_id = ? AND sha256 = ?",
                (job_id, sha256),
            ).fetchone()
            obj = connection.execute(
                "SELECT state FROM artifact_objects WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
            if job is None or obj is None:
                raise ArtifactPurgeError("purge job or object catalog row is missing")
            if job["state"] == "completed":
                return
            if obj["state"] != "purge_pending":
                raise ArtifactPurgeError("purge job object is not purge_pending")
            if job["state"] == "claimed":
                active_references = connection.execute(
                    "SELECT 1 FROM artifact_references WHERE sha256 = ? AND revoked_at IS NULL LIMIT 1",
                    (sha256,),
                ).fetchone()
                active_pins = connection.execute(
                    """
                    SELECT 1 FROM artifact_backup_pins p
                    JOIN artifact_backup_sets b ON b.snapshot_id = p.snapshot_id
                    WHERE p.sha256 = ? AND b.state IN ('building', 'complete')
                    LIMIT 1
                    """,
                    (sha256,),
                ).fetchone()
                if active_references or active_pins:
                    raise ArtifactPurgeError("object acquired an active reference or retained backup pin")
            elif job["state"] != "deleting":
                raise ArtifactPurgeError("purge job has an unknown state")

        if job["state"] == "claimed":
            # Missing or corrupt bytes before intent remain a visible failure.
            with self.storage.open_verified(reference):
                pass
            with self.database.transaction() as unit:
                connection = unit.connection
                current = connection.execute(
                    "SELECT state FROM artifact_purge_jobs WHERE job_id = ? AND sha256 = ?",
                    (job_id, sha256),
                ).fetchone()
                if current is None:
                    raise ArtifactPurgeError("purge job disappeared before deletion intent")
                if current["state"] == "claimed":
                    # Serialize deletion intent against restore acquisition in the stable control DB.
                    with self.maintenance_lock.unlocked_guard():
                        with self.database.transaction() as intent_unit:
                            intent = intent_unit.connection.execute(
                                "SELECT state FROM artifact_purge_jobs WHERE job_id = ? AND sha256 = ?",
                                (job_id, sha256),
                            ).fetchone()
                            if intent is None:
                                raise ArtifactPurgeError("purge job disappeared before deletion intent")
                            if intent["state"] == "claimed":
                                intent_unit.connection.execute(
                                    "UPDATE artifact_purge_jobs SET state = 'deleting', deletion_started_at = ? "
                                    "WHERE job_id = ? AND state = 'claimed'",
                                    (now.isoformat(), job_id),
                                )
                            elif intent["state"] != "deleting":
                                raise ArtifactPurgeError("purge job has an invalid state")
                elif current["state"] != "deleting":
                    raise ArtifactPurgeError("purge job has an invalid state")

        # A missing object is success only after durable deletion intent.
        # delete_verified independently verifies bytes before unlinking.
        self.storage.delete_verified(reference)

        with self.database.transaction() as unit:
            connection = unit.connection
            current = connection.execute(
                "SELECT state FROM artifact_purge_jobs WHERE job_id = ? AND sha256 = ?",
                (job_id, sha256),
            ).fetchone()
            if current is None:
                raise ArtifactPurgeError("purge job disappeared after byte deletion")
            if current["state"] == "completed":
                return
            if current["state"] != "deleting":
                raise ArtifactPurgeError("purge job has no durable deletion intent")
            connection.execute(
                "UPDATE artifact_objects SET state = 'purged' WHERE sha256 = ? AND state = 'purge_pending'",
                (sha256,),
            )
            connection.execute(
                """
                UPDATE artifact_purge_jobs
                SET state = 'completed', completed_at = ?
                WHERE job_id = ? AND state = 'deleting'
                """,
                (now.isoformat(), job_id),
            )
