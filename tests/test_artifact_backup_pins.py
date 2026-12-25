import hashlib
import tempfile
import unittest
from pathlib import Path

from age_new.persistence import (
    ArtifactBackupPinError,
    ArtifactBackupPinStore,
    SQLiteDatabase,
)


class ArtifactBackupPinTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "pins.sqlite3")
        self.database.initialize()
        self.store = ArtifactBackupPinStore()

    def tearDown(self):
        self.temp_dir.cleanup()

    def add_artifact(self, payload: bytes, *, revoked: bool = False) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        timestamp = "2026-12-25T00:00:00+00:00"
        with self.database.transaction() as uow:
            uow.connection.execute(
                """
                INSERT INTO artifact_objects(
                    sha256, byte_size, media_type, created_at, retention_class, state
                ) VALUES (?, ?, 'application/octet-stream', ?, 'test', 'available')
                """,
                (digest, len(payload), timestamp),
            )
            uow.connection.execute(
                """
                INSERT INTO artifact_references(
                    reference_id, sha256, owner_type, owner_id, purpose,
                    scope_type, scope_id, created_at, revoked_at
                ) VALUES (?, ?, 'event', ?, 'event_payload', 'task', ?, ?, ?)
                """,
                (
                    "ref-" + digest[:16], digest, "owner-" + digest[:12],
                    "task-" + digest[:12], timestamp,
                    timestamp if revoked else None,
                ),
            )
        return digest

    def test_snapshot_pins_exact_unique_active_reference_set(self):
        first = self.add_artifact(b"first")
        second = self.add_artifact(b"second")
        revoked = self.add_artifact(b"revoked", revoked=True)
        snapshot_id = "123e4567-e89b-12d3-a456-426614174000"

        with self.database.transaction() as uow:
            snapshot = self.store.begin_snapshot(uow.connection, snapshot_id)

        self.assertEqual(snapshot.state, "building")
        self.assertEqual(snapshot.sha256s, tuple(sorted((first, second))))
        self.assertNotIn(revoked, snapshot.sha256s)

    def test_building_and_complete_backup_pins_block_purge(self):
        digest = self.add_artifact(b"retained")
        snapshot_id = "123e4567-e89b-12d3-a456-426614174001"
        with self.database.transaction() as uow:
            self.store.begin_snapshot(uow.connection, snapshot_id)

        with self.assertRaisesRegex(Exception, "pinned"):
            with self.database.transaction() as uow:
                uow.connection.execute(
                    "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                    (digest,),
                )

        with self.database.transaction() as uow:
            completed = self.store.complete_snapshot(uow.connection, snapshot_id)
        self.assertEqual(completed.state, "complete")

        with self.assertRaisesRegex(Exception, "pinned"):
            with self.database.transaction() as uow:
                uow.connection.execute(
                    "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                    (digest,),
                )

    def test_building_snapshot_rejects_new_unpinned_references(self):
        pinned = self.add_artifact(b"pinned-before-snapshot")
        snapshot_id = "123e4567-e89b-12d3-a456-426614174005"
        with self.database.transaction() as uow:
            self.store.begin_snapshot(uow.connection, snapshot_id)

        payload = b"new-object-during-backup"
        digest = hashlib.sha256(payload).hexdigest()
        timestamp = "2026-12-25T00:00:00+00:00"
        with self.database.transaction() as uow:
            uow.connection.execute(
                """
                INSERT INTO artifact_objects(
                    sha256, byte_size, media_type, created_at, retention_class, state
                ) VALUES (?, ?, 'application/octet-stream', ?, 'test', 'available')
                """,
                (digest, len(payload), timestamp),
            )
            with self.assertRaisesRegex(Exception, "not covered"):
                uow.connection.execute(
                    """
                    INSERT INTO artifact_references(
                        reference_id, sha256, owner_type, owner_id, purpose,
                        scope_type, scope_id, created_at
                    ) VALUES (?, ?, 'event', ?, 'event_payload', 'task', ?, ?)
                    """,
                    ("new-" + digest[:16], digest, "owner-" + digest[:12],
                     "task-" + digest[:12], timestamp),
                )
            # References to already-pinned bytes remain safe during the snapshot.
            uow.connection.execute(
                """
                INSERT INTO artifact_references(
                    reference_id, sha256, owner_type, owner_id, purpose,
                    scope_type, scope_id, created_at
                ) VALUES (?, ?, 'event', ?, 'event_payload', 'task', ?, ?)
                """,
                ("same-" + pinned[:16], pinned, "second-" + pinned[:12],
                 "task-" + pinned[:12], timestamp),
            )

    def test_retirement_releases_purge_protection_without_deleting_pin_history(self):
        digest = self.add_artifact(b"retire")
        snapshot_id = "123e4567-e89b-12d3-a456-426614174002"
        with self.database.transaction() as uow:
            self.store.begin_snapshot(uow.connection, snapshot_id)
            self.store.complete_snapshot(uow.connection, snapshot_id)
            retired = self.store.retire_snapshot(uow.connection, snapshot_id)
        self.assertEqual(retired.state, "retired")
        self.assertEqual(retired.sha256s, (digest,))

        with self.database.transaction() as uow:
            uow.connection.execute(
                "UPDATE artifact_references SET revoked_at = ? WHERE sha256 = ? AND revoked_at IS NULL",
                ("2026-12-25T00:01:00+00:00", digest),
            )
            uow.connection.execute(
                "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                (digest,),
            )

        with self.database.transaction() as uow:
            history = uow.connection.execute(
                "SELECT COUNT(*) AS count FROM artifact_backup_pins WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()["count"]
        self.assertEqual(history, 1)

    def test_aborted_backup_releases_pins_and_transitions_are_one_way(self):
        digest = self.add_artifact(b"abort")
        snapshot_id = "123e4567-e89b-12d3-a456-426614174003"
        with self.database.transaction() as uow:
            self.store.begin_snapshot(uow.connection, snapshot_id)
            aborted = self.store.abort_snapshot(uow.connection, snapshot_id)
            self.assertEqual(aborted.state, "aborted")
            self.assertEqual(self.store.abort_snapshot(uow.connection, snapshot_id), aborted)

        with self.database.transaction() as uow:
            uow.connection.execute(
                "UPDATE artifact_references SET revoked_at = ? WHERE sha256 = ? AND revoked_at IS NULL",
                ("2026-12-25T00:01:00+00:00", digest),
            )
            uow.connection.execute(
                "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                (digest,),
            )
        with self.database.transaction() as uow:
            with self.assertRaises(ArtifactBackupPinError):
                self.store.complete_snapshot(uow.connection, snapshot_id)

    def test_pin_creation_requires_transaction_and_canonical_snapshot_id(self):
        connection = self.database._connect()
        try:
            with self.assertRaises(RuntimeError):
                self.store.begin_snapshot(
                    connection, "123e4567-e89b-12d3-a456-426614174004"
                )
        finally:
            connection.close()

        with self.database.transaction() as uow:
            with self.assertRaisesRegex(ValueError, "canonical UUID"):
                self.store.begin_snapshot(uow.connection, "not-a-uuid")


if __name__ == "__main__":
    unittest.main()
