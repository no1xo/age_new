"""Immutable, checksummed task checkpoints and artifact references."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from types import MappingProxyType
import sqlite3
from typing import Any

from age_new.domain.events import JSONValue
from age_new.domain.ids import AttemptId, CheckpointId, TaskId


class CheckpointIntegrityError(RuntimeError):
    """A persisted checkpoint does not match its content checksum."""


def _normalize_json(value: Any, path: str = "state") -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
        return value
    if isinstance(value, Mapping):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} object keys must be strings")
            normalized[key] = _normalize_json(item, f"{path}.{key}")
        return normalized
    if isinstance(value, (tuple, list)):
        return [_normalize_json(item, f"{path}[{index}]") for index, item in enumerate(value)]
    raise TypeError(f"{path} contains unsupported JSON value: {type(value).__name__}")


def _freeze_json(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


@dataclass(frozen=True, slots=True)
class Checkpoint:
    checkpoint_id: CheckpointId
    task_id: TaskId
    attempt_id: AttemptId
    sequence: int
    state: Mapping[str, JSONValue]
    artifact_refs: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    event_sequence: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.checkpoint_id, CheckpointId):
            raise TypeError("checkpoint_id must be CheckpointId")
        if not isinstance(self.task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(self.attempt_id, AttemptId):
            raise TypeError("attempt_id must be AttemptId")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise ValueError("checkpoint sequence must be a positive integer")
        if self.event_sequence is not None and (
            isinstance(self.event_sequence, bool)
            or not isinstance(self.event_sequence, int)
            or self.event_sequence < 1
        ):
            raise ValueError("event_sequence must be a positive integer when supplied")
        if not isinstance(self.state, Mapping):
            raise TypeError("checkpoint state must be a mapping")
        normalized = _normalize_json(self.state)
        object.__setattr__(self, "state", _freeze_json(normalized))
        refs = tuple(self.artifact_refs)
        if any(not isinstance(ref, str) or not ref.strip() for ref in refs):
            raise ValueError("artifact_refs must contain non-empty strings")
        object.__setattr__(self, "artifact_refs", refs)
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(timezone.utc))

    @property
    def state_json(self) -> str:
        return _canonical_json(_normalize_json(self.state))

    @property
    def artifact_refs_json(self) -> str:
        return _canonical_json(list(self.artifact_refs))

    @property
    def checksum(self) -> str:
        material = "\n".join(
            (
                str(self.checkpoint_id),
                str(self.task_id),
                str(self.attempt_id),
                str(self.sequence),
                self.created_at.isoformat(),
                self.state_json,
                self.artifact_refs_json,
                *([str(self.event_sequence)] if self.event_sequence is not None else []),
            )
        )
        return sha256(material.encode("utf-8")).hexdigest()


class CheckpointStore:
    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("checkpoint writes require an active unit-of-work transaction")

    def save(self, connection: sqlite3.Connection, checkpoint: Checkpoint) -> Checkpoint:
        self._require_transaction(connection)
        if not isinstance(checkpoint, Checkpoint):
            raise TypeError("checkpoint must be Checkpoint")
        connection.execute(
            """
            INSERT INTO checkpoints (
                checkpoint_id, task_id, attempt_id, sequence, created_at,
                state_json, artifact_refs_json, checksum, event_sequence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(checkpoint.checkpoint_id),
                str(checkpoint.task_id),
                str(checkpoint.attempt_id),
                checkpoint.sequence,
                checkpoint.created_at.isoformat(),
                checkpoint.state_json,
                checkpoint.artifact_refs_json,
                checkpoint.checksum,
                checkpoint.event_sequence,
            ),
        )
        return checkpoint

    def get(
        self, connection: sqlite3.Connection, checkpoint_id: CheckpointId
    ) -> Checkpoint | None:
        if not isinstance(checkpoint_id, CheckpointId):
            raise TypeError("checkpoint_id must be CheckpointId")
        row = connection.execute(
            "SELECT * FROM checkpoints WHERE checkpoint_id = ?",
            (str(checkpoint_id),),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def latest_for_task(
        self, connection: sqlite3.Connection, task_id: TaskId
    ) -> Checkpoint | None:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        row = connection.execute(
            """
            SELECT * FROM checkpoints
            WHERE task_id = ?
            ORDER BY sequence DESC
            LIMIT 1
            """,
            (str(task_id),),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Checkpoint:
        try:
            checkpoint = Checkpoint(
                checkpoint_id=CheckpointId(row["checkpoint_id"]),
                task_id=TaskId(row["task_id"]),
                attempt_id=AttemptId(row["attempt_id"]),
                sequence=row["sequence"],
                created_at=datetime.fromisoformat(row["created_at"]),
                state=json.loads(row["state_json"]),
                artifact_refs=tuple(json.loads(row["artifact_refs_json"])),
                event_sequence=row["event_sequence"],
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CheckpointIntegrityError("checkpoint record is malformed") from exc
        if checkpoint.checksum != row["checksum"]:
            raise CheckpointIntegrityError(
                f"checkpoint checksum mismatch: {checkpoint.checkpoint_id}"
            )
        return checkpoint
