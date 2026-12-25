import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from age_new.local_file_adapter import (
    LocalWorkspaceFileAdapter,
    WorkspaceFileConflict,
    WorkspaceFileIntegrityError,
    WorkspacePathError,
)


class LocalWorkspaceFileAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "workspace"
        self.root.mkdir(mode=0o700)
        (self.root / "docs").mkdir(mode=0o700)

    def tearDown(self):
        self.temp_dir.cleanup()

    def gate(self):
        return lambda: None

    def test_write_is_atomic_no_replace_and_idempotent_for_identical_bytes(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            first = adapter.write_file("docs/result.bin", b"expected", before_publish=self.gate())
            duplicate = adapter.write_file("docs/result.bin", b"expected", before_publish=self.gate())
            restored = adapter.read_verified(
                "docs/result.bin",
                expected_sha256=hashlib.sha256(b"expected").hexdigest(),
                before_read=self.gate(),
            )
        self.assertTrue(first.created)
        self.assertFalse(duplicate.created)
        self.assertEqual(first.sha256, duplicate.sha256)
        self.assertEqual(restored, b"expected")
        self.assertEqual((self.root / "docs" / "result.bin").stat().st_nlink, 1)

    def test_different_content_never_overwrites_existing_file(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            adapter.write_file("docs/result.bin", b"first", before_publish=self.gate())
            with self.assertRaises(WorkspaceFileConflict):
                adapter.write_file("docs/result.bin", b"second", before_publish=self.gate())
        self.assertEqual((self.root / "docs" / "result.bin").read_bytes(), b"first")

    def test_policy_gate_is_required_and_rechecked_before_publish(self):
        calls = []

        def gate():
            calls.append("checked")
            if len(calls) == 2:
                raise PermissionError("policy expired before publication")

        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaisesRegex(PermissionError, "expired"):
                adapter.write_file("docs/denied.bin", b"payload", before_publish=gate)
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.root / "docs" / "denied.bin").exists())
        self.assertEqual(list((self.root / "docs").iterdir()), [])

    def test_first_policy_check_denies_before_any_file_staging(self):
        def deny():
            raise PermissionError("not authorized")

        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaisesRegex(PermissionError, "not authorized"):
                adapter.write_file("docs/denied.bin", b"payload", before_publish=deny)
        self.assertEqual(list((self.root / "docs").iterdir()), [])

    def test_path_traversal_and_ambiguous_paths_are_rejected(self):
        invalid = (
            "../outside",
            "docs/../outside",
            "/absolute/path",
            "docs//result",
            "docs/",
            "docs/./result",
            r"docs\\result",
        )
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            for path in invalid:
                with self.subTest(path=path):
                    with self.assertRaises(WorkspacePathError):
                        adapter.write_file(path, b"x", before_publish=self.gate())

    def test_parent_and_target_symlinks_are_never_followed(self):
        outside = Path(self.temp_dir.name) / "outside"
        outside.mkdir()
        (outside / "target.bin").write_bytes(b"outside")
        (self.root / "linked-dir").symlink_to(outside, target_is_directory=True)
        (self.root / "docs" / "linked-file").symlink_to(outside / "target.bin")

        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaises(WorkspacePathError):
                adapter.write_file("linked-dir/escape.bin", b"payload", before_publish=self.gate())
            with self.assertRaises(WorkspacePathError):
                adapter.write_file("docs/linked-file", b"payload", before_publish=self.gate())
            with self.assertRaises(WorkspacePathError):
                adapter.read_verified(
                    "docs/linked-file",
                    expected_sha256=hashlib.sha256(b"outside").hexdigest(),
                    before_read=self.gate(),
                )
        self.assertFalse((outside / "escape.bin").exists())
        self.assertEqual((outside / "target.bin").read_bytes(), b"outside")

    def test_hardlinked_targets_are_rejected(self):
        target = self.root / "docs" / "linked.bin"
        target.write_bytes(b"shared")
        os.link(target, self.root / "docs" / "second-link")
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaises(WorkspacePathError):
                adapter.write_file("docs/linked.bin", b"shared", before_publish=self.gate())

    def test_size_limit_and_digest_mismatch_fail_closed(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=4) as adapter:
            with self.assertRaises(ValueError):
                adapter.write_file("docs/large.bin", b"12345", before_publish=self.gate())
            result = adapter.write_file("docs/small.bin", b"1234", before_publish=self.gate())
            with self.assertRaises(WorkspaceFileIntegrityError):
                adapter.read_verified(
                    "docs/small.bin",
                    expected_sha256=hashlib.sha256(b"other").hexdigest(),
                    before_read=self.gate(),
                )
            self.assertEqual(
                adapter.read_verified(
                    "docs/small.bin", expected_sha256=result.sha256,
                    before_read=self.gate(),
                ),
                b"1234",
            )

    def test_root_must_be_a_real_owned_directory(self):
        linked_root = Path(self.temp_dir.name) / "root-link"
        linked_root.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directory"):
            LocalWorkspaceFileAdapter(linked_root, max_file_bytes=10)

    def test_closed_adapter_rejects_operations(self):
        adapter = LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024)
        adapter.close()
        with self.assertRaisesRegex(ValueError, "closed"):
            adapter.write_file("docs/result.bin", b"x", before_publish=self.gate())


if __name__ == "__main__":
    unittest.main()
