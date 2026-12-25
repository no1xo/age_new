"""Read-only retention eligibility evaluation for immutable artifacts."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Mapping


class ArtifactRetentionError(ValueError):
    """Retention policy or catalog metadata is invalid."""


@dataclass(frozen=True, slots=True)
class ArtifactRetentionDecision:
    sha256: str
    retention_class: str
    state: str
    created_at: datetime
    retention_expires_at: datetime | None
    active_reference_count: int
    active_backup_pin_count: int
    eligible: bool
    reasons: tuple[str, ...]


class ArtifactRetentionEvaluator:
    """Evaluate retention eligibility without mutating catalog or object state.

    Policies are deployment supplied. Missing retention classes fail closed;
    this evaluator never invents a default duration or marks objects for purge.
    """

    def evaluate(
        self,
        connection: sqlite3.Connection,
        *,
        now: datetime,
        retention_periods: Mapping[str, timedelta],
    ) -> tuple[ArtifactRetentionDecision, ...]:
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ArtifactRetentionError("now must be a timezone-aware datetime")
        evaluation_time = now.astimezone(timezone.utc)
        if not isinstance(retention_periods, Mapping):
            raise ArtifactRetentionError("retention_periods must be a mapping")
        policies: dict[str, timedelta] = {}
        for retention_class, period in retention_periods.items():
            if not isinstance(retention_class, str) or not retention_class.strip():
                raise ArtifactRetentionError("retention policy class names must be non-empty strings")
            if not isinstance(period, timedelta) or period < timedelta(0):
                raise ArtifactRetentionError("retention periods must be non-negative timedeltas")
            policies[retention_class] = period

        rows = connection.execute(
            """
            SELECT
                o.sha256,
                o.retention_class,
                o.state,
                o.created_at,
                (
                    SELECT COUNT(*)
                    FROM artifact_references r
                    WHERE r.sha256 = o.sha256 AND r.revoked_at IS NULL
                ) AS active_reference_count,
                (
                    SELECT COUNT(*)
                    FROM artifact_backup_pins p
                    JOIN artifact_backup_sets b ON b.snapshot_id = p.snapshot_id
                    WHERE p.sha256 = o.sha256 AND b.state IN ('building', 'complete')
                ) AS active_backup_pin_count
            FROM artifact_objects o
            ORDER BY o.sha256
            """
        ).fetchall()

        decisions: list[ArtifactRetentionDecision] = []
        for row in rows:
            try:
                created_at = datetime.fromisoformat(row["created_at"])
            except (TypeError, ValueError) as exc:
                raise ArtifactRetentionError("artifact created_at is not a valid ISO-8601 timestamp") from exc
            if created_at.tzinfo is None or created_at.utcoffset() is None:
                raise ArtifactRetentionError("artifact created_at must include a timezone")
            created_at = created_at.astimezone(timezone.utc)

            retention_class = row["retention_class"]
            period = policies.get(retention_class)
            expires_at = created_at + period if period is not None else None
            references = row["active_reference_count"]
            backup_pins = row["active_backup_pin_count"]
            reasons: list[str] = []
            if row["state"] != "available":
                reasons.append("object_not_available")
            if period is None:
                reasons.append("retention_policy_missing")
            elif evaluation_time < expires_at:
                reasons.append("retention_not_elapsed")
            if references:
                reasons.append("active_references")
            if backup_pins:
                reasons.append("retained_backup")

            decisions.append(ArtifactRetentionDecision(
                sha256=row["sha256"],
                retention_class=retention_class,
                state=row["state"],
                created_at=created_at,
                retention_expires_at=expires_at,
                active_reference_count=references,
                active_backup_pin_count=backup_pins,
                eligible=not reasons,
                reasons=tuple(reasons),
            ))
        return tuple(decisions)
