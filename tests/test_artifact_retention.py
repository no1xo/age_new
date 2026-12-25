import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.artifacts import ArtifactRef
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import WorkspaceId
from age_new.persistence import ArtifactBackupPinStore, ArtifactRetentionEvaluator, SQLiteDatabase


class ArtifactRetentionEvaluatorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temporary.name) / "retention.sqlite3")
        self.database.initialize()
        self.now = datetime(2027, 1, 10, tzinfo=timezone.utc)
        self.created_at = datetime(2026, 12, 25, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.evaluator = ArtifactRetentionEvaluator()

    def tearDown(self):
        self.temporary.cleanup()

    def register(self, payload: bytes, *, retention_class="standard", reference=False):
        artifact = ArtifactRef(hashlib.sha256(payload).hexdigest(), len(payload))
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection,
                artifact,
                media_type="application/octet-stream",
                retention_class=retention_class,
                created_at=self.created_at,
            )
            if reference:
                unit.artifacts.create_reference(
                    unit.connection,
                    artifact,
                    owner_type="event",
                    owner_id="event-" + artifact.sha256[:12],
                    scope=self.scope,
                    created_at=self.created_at,
                )
        return artifact

    def evaluate_one(self, retention_periods):
        with self.database.transaction() as unit:
            decisions = self.evaluator.evaluate(
                unit.connection,
                now=self.now,
                retention_periods=retention_periods,
            )
        self.assertEqual(len(decisions), 1)
        return decisions[0]

    def test_expired_unreferenced_unpinned_object_is_eligible_without_mutation(self):
        artifact = self.register(b"expired")
        decision = self.evaluate_one({"standard": timedelta(days=10)})
        self.assertTrue(decision.eligible)
        self.assertEqual(decision.reasons, ())
        self.assertEqual(decision.sha256, artifact.sha256)
        self.assertEqual(decision.retention_expires_at, datetime(2027, 1, 4, tzinfo=timezone.utc))
        self.assertEqual(decision.state, "available")

        with self.database.transaction() as unit:
            state = unit.artifacts.get_object(unit.connection, artifact.sha256).state
        self.assertEqual(state.value, "available")

    def test_active_reference_blocks_retention_even_after_period_elapsed(self):
        self.register(b"referenced", reference=True)
        decision = self.evaluate_one({"standard": timedelta(days=1)})
        self.assertFalse(decision.eligible)
        self.assertIn("active_references", decision.reasons)

    def test_building_and_retained_backup_pins_block_eligibility_until_retirement(self):
        artifact = self.register(b"backup-pinned", reference=True)
        snapshot_id = "123e4567-e89b-12d3-a456-426614174100"
        with self.database.transaction() as unit:
            pins = ArtifactBackupPinStore()
            pins.begin_snapshot(unit.connection, snapshot_id)
            unit.artifacts.revoke_references_for_owner(
                unit.connection,
                owner_type="event",
                owner_id="event-" + artifact.sha256[:12],
                revoked_at=self.now,
            )

        building = self.evaluate_one({"standard": timedelta(days=1)})
        self.assertFalse(building.eligible)
        self.assertIn("retained_backup", building.reasons)
        self.assertEqual(building.active_reference_count, 0)
        self.assertEqual(building.active_backup_pin_count, 1)

        with self.database.transaction() as unit:
            pins = ArtifactBackupPinStore()
            pins.complete_snapshot(unit.connection, snapshot_id)
        retained = self.evaluate_one({"standard": timedelta(days=1)})
        self.assertFalse(retained.eligible)
        self.assertIn("retained_backup", retained.reasons)

        with self.database.transaction() as unit:
            ArtifactBackupPinStore().retire_snapshot(unit.connection, snapshot_id)
        eligible = self.evaluate_one({"standard": timedelta(days=1)})
        self.assertTrue(eligible.eligible)

    def test_missing_policy_and_unelapsed_period_fail_closed(self):
        self.register(b"policy")
        missing = self.evaluate_one({})
        self.assertFalse(missing.eligible)
        self.assertIn("retention_policy_missing", missing.reasons)

        unelapsed = self.evaluate_one({"standard": timedelta(days=30)})
        self.assertFalse(unelapsed.eligible)
        self.assertIn("retention_not_elapsed", unelapsed.reasons)

    def test_policy_and_clock_validation_reject_ambiguous_values(self):
        self.register(b"validation")
        with self.database.transaction() as unit:
            with self.assertRaisesRegex(ValueError, "timezone-aware"):
                self.evaluator.evaluate(
                    unit.connection,
                    now=datetime(2027, 1, 10),
                    retention_periods={"standard": timedelta(days=1)},
                )
            with self.assertRaisesRegex(ValueError, "non-negative"):
                self.evaluator.evaluate(
                    unit.connection,
                    now=self.now,
                    retention_periods={"standard": timedelta(days=-1)},
                )


if __name__ == "__main__":
    unittest.main()
