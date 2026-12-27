from io import BytesIO
import tempfile
from pathlib import Path
import unittest

from age_new.artifacts import ArtifactTooLargeError, LocalFilesystemArtifactStorage
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ArtifactReferenceId, WorkspaceId
from age_new.model_registry import ImageInput
from age_new.persistence import (
    ArtifactAccessDenied,
    ArtifactCatalog,
    ArtifactImageInputResolver,
    ArtifactReadService,
    SQLiteDatabase,
    UnsupportedImageMediaType,
)


_PNG = b"\x89PNG\r\n\x1a\n" + b"bounded image fixture payload"


class ArtifactImageInputResolverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.database = SQLiteDatabase(root / "catalog.sqlite3")
        self.database.initialize()
        self.storage = LocalFilesystemArtifactStorage(root / "objects", max_bytes=4096)
        self.catalog = ArtifactCatalog()
        self.reader = ArtifactReadService(self.catalog, self.storage)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("vision-workspace"))
        self.artifact = self.storage.put(BytesIO(_PNG))
        with self.database.transaction() as unit:
            self.catalog.register_object(
                unit.connection, self.artifact,
                media_type="image/png", retention_class="test",
            )
            self.reference = self.catalog.create_reference(
                unit.connection, self.artifact,
                owner_type="event", owner_id="vision-event",
                scope=self.scope,
            )

    def tearDown(self):
        self.temporary.cleanup()

    def test_resolver_returns_scope_authorized_digest_verified_image(self):
        resolver = ArtifactImageInputResolver(self.reader, max_image_bytes=4096)
        with self.database.transaction() as unit:
            image = resolver.resolve(
                unit.connection, self.reference.reference_id,
                principal_scope=self.scope, detail="high",
            )
        self.assertIsInstance(image, ImageInput)
        self.assertEqual(image.artifact_reference_id, self.reference.reference_id)
        self.assertEqual(image.artifact_uri, self.artifact.uri)
        self.assertEqual(image.media_type, "image/png")
        self.assertEqual(image.byte_size, len(_PNG))
        self.assertEqual(image.detail, "high")
        self.assertTrue(image.data_url.startswith("data:image/png;base64,"))
        self.assertNotIn("data=", repr(image))
        self.assertNotIn(image.data.hex(), repr(image))

    def test_resolver_preserves_non_enumerable_scope_denial(self):
        wrong_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("other-workspace"))
        resolver = ArtifactImageInputResolver(self.reader, max_image_bytes=4096)
        with self.database.transaction() as unit:
            with self.assertRaises(ArtifactAccessDenied):
                resolver.resolve(
                    unit.connection, self.reference.reference_id,
                    principal_scope=wrong_scope,
                )

    def test_resolver_enforces_explicit_image_size_limit(self):
        resolver = ArtifactImageInputResolver(self.reader, max_image_bytes=8)
        with self.database.transaction() as unit:
            with self.assertRaises(ArtifactTooLargeError):
                resolver.resolve(
                    unit.connection, self.reference.reference_id,
                    principal_scope=self.scope,
                )

    def test_resolver_rejects_non_image_artifact_media_type(self):
        other = self.storage.put(BytesIO(_PNG + b"different artifact identity"))
        with self.database.transaction() as unit:
            self.catalog.register_object(
                unit.connection, other,
                media_type="application/octet-stream", retention_class="test",
            )
            reference = self.catalog.create_reference(
                unit.connection, other,
                owner_type="event", owner_id="not-image-event",
                scope=self.scope,
            )
            with self.assertRaises(UnsupportedImageMediaType):
                ArtifactImageInputResolver(self.reader, max_image_bytes=4096).resolve(
                    unit.connection, reference.reference_id,
                    principal_scope=self.scope,
                )

    def test_image_input_rejects_digest_and_media_type_mismatch(self):
        with self.assertRaises(ValueError):
            ImageInput.from_verified_artifact(
                ArtifactReferenceId.new(), "sha256:" + "0" * 64, "image/png", _PNG,
            )
        with self.assertRaises(ValueError):
            ImageInput.from_verified_artifact(
                ArtifactReferenceId.new(), self.artifact.uri, "image/jpeg", _PNG,
            )


if __name__ == "__main__":
    unittest.main()
