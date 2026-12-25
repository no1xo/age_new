import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def write(self, adapter, path, payload, *, before_publish=None):
        request_digest = adapter.write_request_sha256(path, payload)
        return adapter.write_file(
            path,
            payload,
            expected_request_sha256=request_digest,
            before_publish=before_publish or self.gate(),
        )

    def test_write_is_atomic_no_replace_and_idempotent_for_identical_bytes(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            first = self.write(adapter, "docs/result.bin", b"expected")
            duplicate = self.write(adapter, "docs/result.bin", b"expected")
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
            self.write(adapter, "docs/result.bin", b"first")
            with self.assertRaises(WorkspaceFileConflict):
                self.write(adapter, "docs/result.bin", b"second")
        self.assertEqual((self.root / "docs" / "result.bin").read_bytes(), b"first")

    def test_policy_gate_is_required_and_rechecked_before_publish(self):
        calls = []

        def gate():
            calls.append("checked")
            if len(calls) == 2:
                raise PermissionError("policy expired before publication")

        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaisesRegex(PermissionError, "expired"):
                self.write(adapter, "docs/denied.bin", b"payload", before_publish=gate)
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.root / "docs" / "denied.bin").exists())
        self.assertEqual(list((self.root / "docs").iterdir()), [])

    @unittest.expectedFailure
    def test_lease_revocation_between_final_gate_and_link_must_block_publish(self):
        lease = {"active": True}

        def gate():
            if not lease["active"]:
                raise PermissionError("lease was revoked")

        real_link = os.link

        def revoke_after_final_gate(*args, **kwargs):
            # This runs after the adapter's final gate but before the actual
            # filesystem publication syscall.
            lease["active"] = False
            return real_link(*args, **kwargs)

        target = self.root / "docs" / "stale-worker.bin"
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with patch("age_new.local_file_adapter.os.link", side_effect=revoke_after_final_gate):
                self.write(adapter, "docs/stale-worker.bin", b"stale", before_publish=gate)

        # Desired target-side fencing contract: a worker whose lease is no
        # longer current must not publish, even if revocation races the syscall.
        self.assertFalse(target.exists())

    def test_first_policy_check_denies_before_any_file_staging(self):
        def deny():
            raise PermissionError("not authorized")

        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaisesRegex(PermissionError, "not authorized"):
                self.write(adapter, "docs/denied.bin", b"payload", before_publish=deny)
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
                        self.write(adapter, path, b"x")

    def test_parent_and_target_symlinks_are_never_followed(self):
        outside = Path(self.temp_dir.name) / "outside"
        outside.mkdir()
        (outside / "target.bin").write_bytes(b"outside")
        (self.root / "linked-dir").symlink_to(outside, target_is_directory=True)
        (self.root / "docs" / "linked-file").symlink_to(outside / "target.bin")

        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            with self.assertRaises(WorkspacePathError):
                self.write(adapter, "linked-dir/escape.bin", b"payload")
            with self.assertRaises(WorkspacePathError):
                self.write(adapter, "docs/linked-file", b"payload")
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
                self.write(adapter, "docs/linked.bin", b"shared")

    def test_action_digest_binds_path_and_payload(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            left = adapter.write_request_sha256("docs/left.bin", b"same")
            right = adapter.write_request_sha256("docs/right.bin", b"same")
            changed = adapter.write_request_sha256("docs/left.bin", b"changed")
            self.assertNotEqual(left, right)
            self.assertNotEqual(left, changed)
            with self.assertRaises(WorkspaceFileIntegrityError):
                adapter.write_file(
                    "docs/right.bin",
                    b"same",
                    expected_request_sha256=left,
                    before_publish=self.gate(),
                )
        self.assertFalse((self.root / "docs" / "right.bin").exists())

    def test_size_limit_and_digest_mismatch_fail_closed(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=4) as adapter:
            with self.assertRaises(ValueError):
                self.write(adapter, "docs/large.bin", b"12345")
            result = self.write(adapter, "docs/small.bin", b"1234")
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
            self.write(adapter, "docs/result.bin", b"x")


if __name__ == "__main__":
    unittest.main()
