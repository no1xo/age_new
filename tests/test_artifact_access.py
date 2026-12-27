"""Scope authorization and verified-read boundary tests for ArtifactReadService."""
from io import BytesIO
import tempfile
from hashlib import sha256
from pathlib import Path
import unittest

from age_new.artifacts import ArtifactIntegrityError, ArtifactTooLargeError, LocalFilesystemArtifactStorage
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ArtifactReferenceId, WorkspaceId
from age_new.persistence import (
    ArtifactAccessDenied,
    ArtifactCatalog,
    ArtifactReadService,
    SQLiteDatabase,
)


class ArtifactReadServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.database = SQLiteDatabase(root / "catalog.sqlite3")
        self.database.initialize()
        self.storage = LocalFilesystemArtifactStorage(
            root / "objects", max_bytes=1024,
        )
        self.catalog = ArtifactCatalog()
        self.reader = ArtifactReadService(self.catalog, self.storage)
        self.payload = b"workspace-scoped artifact bytes"
        self.artifact = self.storage.put(BytesIO(self.payload))
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        with self.database.transaction() as unit:
            self.catalog.register_object(
                unit.connection, self.artifact,
                media_type="application/octet-stream", retention_class="test",
            )
            self.reference = self.catalog.create_reference(
                unit.connection, self.artifact,
                owner_type="event", owner_id="event-1",
                scope=self.scope,
            )

    def tearDown(self):
        self.temporary.cleanup()

    def test_exact_scope_authorization_precedes_verified_read(self):
        with self.database.transaction() as unit:
            with self.reader.open_verified(
                unit.connection, self.reference.reference_id,
                principal_scope=self.scope,
            ) as stream:
                self.assertEqual(stream.read(), self.payload)

    def test_optional_read_byte_limit_is_checked_after_scope_authorization(self):
        wrong_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-2"))
        with self.database.transaction() as unit:
            with self.assertRaises(ArtifactAccessDenied):
                with self.reader.open_verified(
                    unit.connection, self.reference.reference_id,
                    principal_scope=wrong_scope, max_bytes=1,
                ):
                    self.fail("out-of-scope reference must be denied before size disclosure")
            with self.assertRaises(ArtifactTooLargeError):
                with self.reader.open_verified(
                    unit.connection, self.reference.reference_id,
                    principal_scope=self.scope, max_bytes=1,
                ):
                    self.fail("authorized oversized reference must fail before storage read")

    def test_missing_revoked_and_out_of_scope_refs_have_same_denial(self):
        wrong_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-2"))
        missing_id = ArtifactReferenceId.new()
        with self.database.transaction() as unit:
            with self.assertRaises(ArtifactAccessDenied) as missing:
                with self.reader.open_verified(
                    unit.connection, missing_id, principal_scope=self.scope,
                ):
                    self.fail("missing reference must not yield bytes")
            with self.assertRaises(ArtifactAccessDenied) as out_of_scope:
                with self.reader.open_verified(
                    unit.connection, self.reference.reference_id,
                    principal_scope=wrong_scope,
                ):
                    self.fail("out-of-scope reference must not yield bytes")
            self.catalog.revoke_reference(
                unit.connection, self.reference.reference_id,
            )
            with self.assertRaises(ArtifactAccessDenied) as revoked:
                with self.reader.open_verified(
                    unit.connection, self.reference.reference_id,
                    principal_scope=self.scope,
                ):
                    self.fail("revoked reference must not yield bytes")

        self.assertEqual(str(missing.exception), str(out_of_scope.exception))
        self.assertEqual(str(missing.exception), str(revoked.exception))

    def test_unauthorized_scope_is_rejected_before_corrupt_bytes_are_opened(self):
        path = (
            self.storage.root / "sha256" / self.artifact.sha256[:2]
            / self.artifact.sha256[2:4] / self.artifact.sha256
        )
        path.write_bytes(b"tampered artifact bytes")
        wrong_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-2"))

        with self.database.transaction() as unit:
            with self.assertRaises(ArtifactAccessDenied):
                with self.reader.open_verified(
                    unit.connection, self.reference.reference_id,
                    principal_scope=wrong_scope,
                ):
                    self.fail("unauthorized caller must not reach storage")
            with self.assertRaises(ArtifactIntegrityError):
                with self.reader.open_verified(
                    unit.connection, self.reference.reference_id,
                    principal_scope=self.scope,
                ):
                    self.fail("corrupt bytes must not be exposed")

    def test_global_scope_is_denied_without_a_trusted_system_principal(self):
        global_ref = self.storage.put(BytesIO(b"global artifact"))
        with self.database.transaction() as unit:
            self.catalog.register_object(
                unit.connection, global_ref,
                media_type="application/octet-stream", retention_class="test",
            )
            global_reference = self.catalog.create_reference(
                unit.connection, global_ref,
                owner_type="media_asset", owner_id="global-asset",
                scope=ScopeRef(ScopeType.GLOBAL),
            )
            with self.assertRaises(ArtifactAccessDenied):
                with self.reader.open_verified(
                    unit.connection, global_reference.reference_id,
                    principal_scope=ScopeRef(ScopeType.GLOBAL),
                ):
                    self.fail("global scope is denied until a trusted system policy exists")


if __name__ == "__main__":
    unittest.main()
