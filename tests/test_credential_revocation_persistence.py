from __future__ import annotations
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from age_new.persistence import CredentialRevocationConflict, SQLiteDatabase


class CredentialRevocationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "age_new.sqlite3"
        self.database = SQLiteDatabase(self.path)
        self.database.initialize()
        self.identity = {"issuer": "https://identity.example.test/realms/age",
                         "subject": "subject-42", "jti": "token-id-123", "sid": "session-id-456"}
        self.now = datetime(2026, 12, 30, tzinfo=timezone.utc)

    def tearDown(self):
        self.temp_dir.cleanup()

    def register(self):
        with self.database.transaction() as unit:
            return unit.credentials.register(**self.identity, at=self.now)

    def test_registration_is_idempotent_and_raw_identifiers_are_not_persisted(self):
        first = self.register()
        with self.database.transaction() as unit:
            second = unit.credentials.register(**self.identity, at=self.now + timedelta(seconds=1))
            row = unit.connection.execute(
                "SELECT * FROM credential_revocation_state WHERE credential_key = ?", (first.credential_key,)
            ).fetchone()
        self.assertEqual(first, second)
        self.assertEqual((first.state, first.credential_epoch), ("active", 1))
        self.assertNotIn(self.identity["jti"], str(dict(row)))
        self.assertNotIn(self.identity["sid"], str(dict(row)))

    def test_pending_revocation_advances_epoch_once_then_becomes_terminal(self):
        registered = self.register()
        with self.database.transaction() as unit:
            pending = unit.credentials.begin_revocation(
                credential_key=registered.credential_key, at=self.now + timedelta(seconds=1))
        self.assertEqual((pending.state, pending.credential_epoch), ("revocation_pending", 2))
        with self.database.transaction() as unit:
            repeated = unit.credentials.begin_revocation(
                credential_key=registered.credential_key, at=self.now + timedelta(seconds=2))
        self.assertEqual(repeated.credential_epoch, 2)
        with self.database.transaction() as unit:
            revoked = unit.credentials.complete_revocation(
                credential_key=registered.credential_key, at=self.now + timedelta(seconds=3))
        self.assertEqual(revoked.state, "revoked")
        self.assertIsNotNone(revoked.revoked_at)
        with self.database.transaction() as unit:
            self.assertFalse(unit.credentials.is_dispatch_allowed(
                credential_key=registered.credential_key, expected_epoch=1))
            self.assertFalse(unit.credentials.is_dispatch_allowed(
                credential_key=registered.credential_key, expected_epoch=2))

    def test_unknown_credentials_and_invalid_epochs_fail_closed(self):
        from age_new.persistence.credential_revocation import CredentialRevocationRepository
        key = CredentialRevocationRepository.credential_key(**self.identity)
        with self.database.transaction() as unit:
            self.assertFalse(unit.credentials.is_dispatch_allowed(credential_key=key, expected_epoch=1))
            with self.assertRaises(KeyError):
                unit.credentials.begin_revocation(credential_key=key, at=self.now)
            with self.assertRaises(ValueError):
                unit.credentials.is_dispatch_allowed(credential_key=key, expected_epoch=0)

    def test_revoked_credential_cannot_be_reactivated(self):
        registered = self.register()
        with self.database.transaction() as unit:
            unit.credentials.begin_revocation(credential_key=registered.credential_key, at=self.now + timedelta(seconds=1))
            unit.credentials.complete_revocation(credential_key=registered.credential_key, at=self.now + timedelta(seconds=2))
        with self.database.transaction() as unit:
            with self.assertRaises(CredentialRevocationConflict):
                unit.credentials.register(**self.identity, at=self.now + timedelta(seconds=3))

    def test_state_survives_database_reopen(self):
        registered = self.register()
        with self.database.transaction() as unit:
            unit.credentials.begin_revocation(credential_key=registered.credential_key, at=self.now + timedelta(seconds=1))
        reopened = SQLiteDatabase(self.path)
        reopened.initialize()
        with reopened.transaction() as unit:
            record = unit.credentials.get(unit.connection, credential_key=registered.credential_key)
        self.assertEqual((record.state, record.credential_epoch), ("revocation_pending", 2))

    def test_migration_upgrades_v19_database(self):
        import sqlite3
        from age_new.persistence.migrations import MIGRATIONS
        legacy = Path(self.temp_dir.name) / "legacy-v19.sqlite3"
        connection = sqlite3.connect(legacy, isolation_level=None)
        try:
            connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, migration_id TEXT NOT NULL UNIQUE, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)")
            connection.execute("BEGIN IMMEDIATE")
            for migration in MIGRATIONS[:19]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute("INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                                   (migration.version, migration.migration_id, migration.checksum, self.now.isoformat()))
            connection.commit()
        finally:
            connection.close()
        upgraded = SQLiteDatabase(legacy)
        upgraded.initialize()
        with upgraded.transaction() as unit:
            version = unit.connection.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()["version"]
            columns = {row["name"] for row in unit.connection.execute("PRAGMA table_info(credential_revocation_state)")}
        self.assertEqual(version, 20)
        self.assertTrue({"credential_key", "credential_epoch", "state", "created_at", "updated_at", "revoked_at"}.issubset(columns))


if __name__ == "__main__":
    unittest.main()
