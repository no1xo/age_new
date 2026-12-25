"""Regression tests for immutable content-addressed filesystem storage."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import os
import tempfile
import unittest

from age_new.artifacts import (
    ArtifactIntegrityError,
    ArtifactNotFoundError,
    ArtifactRef,
    ArtifactTooLargeError,
    LocalFilesystemArtifactStorage,
)


class LocalFilesystemArtifactStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "objects"
        self.store = LocalFilesystemArtifactStorage(
            self.root, max_bytes=128, chunk_size=7,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def object_path(self, reference):
        return (
            self.root / "sha256" / reference.sha256[:2]
            / reference.sha256[2:4] / reference.sha256
        )

    def test_put_returns_canonical_reference_and_verified_read(self):
        payload = b"immutable artifact bytes"
        reference = self.store.put(BytesIO(payload))

        self.assertEqual(reference.sha256, sha256(payload).hexdigest())
        self.assertEqual(reference.byte_size, len(payload))
        self.assertEqual(reference.uri, f"sha256:{reference.sha256}")
        with self.store.open_verified(reference) as stream:
            self.assertEqual(stream.read(), payload)

    def test_identical_writes_deduplicate_without_replacing_object(self):
        payload = b"same content"
        first = self.store.put(BytesIO(payload))
        path = self.object_path(first)
        inode = path.stat().st_ino

        second = self.store.put(BytesIO(payload))

        self.assertEqual(first, second)
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(path.read_bytes(), payload)

    def test_concurrent_same_digest_writes_converge(self):
        payload = b"concurrent immutable bytes"

        def write_one(_):
            return self.store.put(BytesIO(payload))

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = tuple(executor.map(write_one, range(16)))

        self.assertTrue(all(item == results[0] for item in results))
        self.assertEqual(self.object_path(results[0]).read_bytes(), payload)

    def test_existing_corrupt_object_is_never_overwritten(self):
        payload = b"expected bytes"
        reference = self.store.put(BytesIO(payload))
        path = self.object_path(reference)
        path.write_bytes(b"corrupted bytes")

        with self.assertRaises(ArtifactIntegrityError):
            self.store.put(BytesIO(payload))
        self.assertEqual(path.read_bytes(), b"corrupted bytes")

    def test_corrupt_read_fails_before_any_content_is_exposed(self):
        payload = b"0123456789"
        reference = self.store.put(BytesIO(payload))
        self.object_path(reference).write_bytes(b"abcdefghij")

        yielded = False
        with self.assertRaises(ArtifactIntegrityError):
            with self.store.open_verified(reference):
                yielded = True
        self.assertFalse(yielded)

    def test_oversized_write_is_rejected_and_temporary_file_is_removed(self):
        with self.assertRaises(ArtifactTooLargeError):
            self.store.put(BytesIO(b"x" * 129))
        self.assertEqual(tuple((self.root / ".tmp").iterdir()), ())

    def test_missing_object_is_not_reported_as_empty_content(self):
        reference = ArtifactRef(sha256(b"missing").hexdigest(), 7)
        with self.assertRaises(ArtifactNotFoundError):
            with self.store.open_verified(reference):
                self.fail("missing object must not yield a stream")

    def test_symlinked_digest_directory_is_rejected(self):
        reference = ArtifactRef(sha256(b"outside").hexdigest(), 7)
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / reference.sha256[2:4]).mkdir()
        shard_root = self.root / "sha256"
        shard_root.mkdir()
        (shard_root / reference.sha256[:2]).symlink_to(outside, target_is_directory=True)

        with self.assertRaises(ArtifactIntegrityError):
            with self.store.open_verified(reference):
                self.fail("symlinked shard must not be followed")

    def test_reference_validation_rejects_paths_and_invalid_sizes(self):
        with self.assertRaises(ValueError):
            ArtifactRef.from_uri("../sha256:bad", byte_size=1)
        with self.assertRaises(ValueError):
            ArtifactRef("A" * 64, 1)
        with self.assertRaises(ValueError):
            ArtifactRef("0" * 64, True)

    def test_configuration_requires_absolute_root_and_explicit_positive_limit(self):
        with self.assertRaises(ValueError):
            LocalFilesystemArtifactStorage("relative", max_bytes=10)
        with self.assertRaises(ValueError):
            LocalFilesystemArtifactStorage(self.root, max_bytes=0)

    def test_put_rejects_symlinked_shard_without_writing_outside_root(self):
        payload = b"symlink write guard"
        reference = ArtifactRef(sha256(payload).hexdigest(), len(payload))
        outside = Path(self.temporary.name) / "outside-write"
        outside.mkdir()
        shard_root = self.root / "sha256"
        shard_root.mkdir()
        (shard_root / reference.sha256[:2]).symlink_to(outside, target_is_directory=True)

        with self.assertRaises(ArtifactIntegrityError):
            self.store.put(BytesIO(payload))
        self.assertEqual(tuple(outside.iterdir()), ())

    def test_group_or_world_writable_storage_root_is_rejected(self):
        unsafe_root = Path(self.temporary.name) / "unsafe"
        unsafe_root.mkdir()
        unsafe_root.chmod(0o777)

        with self.assertRaises(ArtifactIntegrityError):
            LocalFilesystemArtifactStorage(unsafe_root, max_bytes=10)

    def test_group_or_world_writable_object_is_rejected_on_read(self):
        reference = self.store.put(BytesIO(b"private object"))
        self.object_path(reference).chmod(0o666)

        with self.assertRaises(ArtifactIntegrityError):
            with self.store.open_verified(reference):
                self.fail("writable object must not be exposed")


if __name__ == "__main__":
    unittest.main()
