import hashlib
from contextlib import nullcontext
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

    def write(self, adapter, path, payload, *, before_publish=None, publication_guard=None):
        request_digest = adapter.write_request_sha256(path, payload)
        return adapter.write_file(
            path,
            payload,
            expected_request_sha256=request_digest,
            before_publish=before_publish or self.gate(),
            publication_guard=publication_guard or nullcontext,
        )

    def test_write_is_atomic_no_replace_and_idempotent_for_identical_bytes(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            first = self.write(adapter, "docs/result.bin", b"expected")
            duplicate = self.write(adapter, "docs/result.bin", b"expected")
            restored = adapter.read_verified(
                "docs/result.bin",
                expected_sha256=hashlib.sha256(b"expected").hexdigest(),
                before_read=self.gate(),
                read_guard=nullcontext,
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

    def test_idempotent_write_still_requires_a_current_publication_guard(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            self.write(adapter, "docs/result.bin", b"same")
            with self.assertRaisesRegex(PermissionError, "lease revoked"):
                self.write(
                    adapter,
                    "docs/result.bin",
                    b"same",
                    publication_guard=lambda: self._denied_guard(),
                )
        self.assertEqual((self.root / "docs" / "result.bin").read_bytes(), b"same")

    @staticmethod
    def _denied_guard():
        raise PermissionError("lease revoked")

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
                    read_guard=nullcontext,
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
                    publication_guard=nullcontext,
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
                    read_guard=nullcontext,
                )
            self.assertEqual(
                adapter.read_verified(
                    "docs/small.bin", expected_sha256=result.sha256,
                    before_read=self.gate(),
                    read_guard=nullcontext,
                ),
                b"1234",
            )

    def test_read_requires_lease_guard_and_revalidates_inside_it(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            written = self.write(adapter, "docs/read.bin", b"secret")
            entered = []

            class Guard:
                def __enter__(self):
                    entered.append("entered")

                def __exit__(self, exc_type, exc, traceback):
                    entered.append("exited")

            def policy_check():
                self.assertEqual(entered, ["entered"])

            result = adapter.read_verified(
                "docs/read.bin",
                expected_sha256=written.sha256,
                before_read=policy_check,
                read_guard=Guard,
            )
            self.assertEqual(result, b"secret")
            self.assertEqual(entered, ["entered", "exited"])

    def test_read_guard_denial_prevents_policy_callback_and_file_access(self):
        with LocalWorkspaceFileAdapter(self.root, max_file_bytes=1024) as adapter:
            written = self.write(adapter, "docs/read.bin", b"secret")
            callbacks = []

            def denied_guard():
                raise PermissionError("lease revoked")

            with self.assertRaisesRegex(PermissionError, "lease revoked"):
                adapter.read_verified(
                    "docs/read.bin",
                    expected_sha256=written.sha256,
                    before_read=lambda: callbacks.append("policy"),
                    read_guard=denied_guard,
                )
            self.assertEqual(callbacks, [])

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
