"""Durable, fail-closed credential revocation state for single-host SQLite runtimes."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3


class CredentialRevocationConflict(RuntimeError):
    """A credential state transition cannot be applied safely."""


@dataclass(frozen=True, slots=True)
class CredentialRevocationRecord:
    credential_key: str
    credential_epoch: int
    state: str
    created_at: datetime
    updated_at: datetime
    revoked_at: datetime | None


class CredentialRevocationRepository:
    """Persistence operations; callers supply the active SQLite transaction.

    Raw bearer tokens and raw OIDC identifiers are never persisted. The stable
    key is a SHA-256 digest over issuer, subject, jti and sid.
    """

    @staticmethod
    def credential_key(*, issuer: str, subject: str, jti: str, sid: str) -> str:
        values = {"issuer": issuer, "subject": subject, "jti": jti, "sid": sid}
        if any(not isinstance(value, str) or not value.strip() for value in values.values()):
            raise ValueError("issuer, subject, jti and sid must be non-empty strings")
        canonical = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _timestamp(value: datetime) -> str:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("credential revocation timestamps must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _record(row: sqlite3.Row | None) -> CredentialRevocationRecord | None:
        if row is None:
            return None
        return CredentialRevocationRecord(
            credential_key=row["credential_key"], credential_epoch=row["credential_epoch"],
            state=row["state"], created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            revoked_at=datetime.fromisoformat(row["revoked_at"]) if row["revoked_at"] else None,
        )

    def get(self, connection: sqlite3.Connection, *, credential_key: str) -> CredentialRevocationRecord | None:
        row = connection.execute(
            "SELECT * FROM credential_revocation_state WHERE credential_key = ?", (credential_key,)
        ).fetchone()
        return self._record(row)

    def register(self, connection: sqlite3.Connection, *, issuer: str, subject: str,
                 jti: str, sid: str, at: datetime) -> CredentialRevocationRecord:
        key = self.credential_key(issuer=issuer, subject=subject, jti=jti, sid=sid)
        timestamp = self._timestamp(at)
        connection.execute(
            """INSERT INTO credential_revocation_state
               (credential_key, credential_epoch, state, created_at, updated_at, revoked_at)
               VALUES (?, 1, 'active', ?, ?, NULL)
               ON CONFLICT(credential_key) DO NOTHING""", (key, timestamp, timestamp)
        )
        record = self.get(connection, credential_key=key)
        if record is None:
            raise CredentialRevocationConflict("credential registration did not persist")
        if record.state != "active":
            raise CredentialRevocationConflict("credential is not active")
        return record

    def begin_revocation(self, connection: sqlite3.Connection, *,
                         credential_key: str, at: datetime) -> CredentialRevocationRecord:
        timestamp = self._timestamp(at)
        record = self.get(connection, credential_key=credential_key)
        if record is None:
            raise KeyError("credential is not registered")
        if record.state == "active":
            connection.execute(
                """UPDATE credential_revocation_state
                   SET state = 'revocation_pending', credential_epoch = credential_epoch + 1, updated_at = ?
                   WHERE credential_key = ? AND state = 'active'""", (timestamp, credential_key)
            )
        updated = self.get(connection, credential_key=credential_key)
        if updated is None:
            raise CredentialRevocationConflict("credential revocation state disappeared")
        return updated

    def complete_revocation(self, connection: sqlite3.Connection, *,
                            credential_key: str, at: datetime) -> CredentialRevocationRecord:
        timestamp = self._timestamp(at)
        record = self.get(connection, credential_key=credential_key)
        if record is None:
            raise KeyError("credential is not registered")
        if record.state == "revocation_pending":
            connection.execute(
                """UPDATE credential_revocation_state SET state = 'revoked',
                   updated_at = ?, revoked_at = ?
                   WHERE credential_key = ? AND state = 'revocation_pending'""",
                (timestamp, timestamp, credential_key)
            )
        updated = self.get(connection, credential_key=credential_key)
        if updated is None or updated.state != "revoked":
            raise CredentialRevocationConflict("credential is not pending revocation")
        return updated

    def is_dispatch_allowed(self, connection: sqlite3.Connection, *,
                            credential_key: str, expected_epoch: int) -> bool:
        if isinstance(expected_epoch, bool) or not isinstance(expected_epoch, int) or expected_epoch < 1:
            raise ValueError("expected credential epoch must be a positive integer")
        row = connection.execute(
            """SELECT 1 FROM credential_revocation_state
               WHERE credential_key = ? AND state = 'active' AND credential_epoch = ?""",
            (credential_key, expected_epoch)
        ).fetchone()
        return row is not None
