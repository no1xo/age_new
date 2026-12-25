"""Fail-closed, root-confined local workspace file adapter."""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from hashlib import sha256
import errno
import hmac
import os
from pathlib import Path
import re
import stat
import struct
from typing import Callable
from uuid import uuid4


class WorkspaceFileError(RuntimeError):
    """Base error for a workspace file operation."""


class WorkspacePathError(WorkspaceFileError):
    """A path escapes the configured root or crosses an unsafe filesystem object."""


class WorkspaceFileConflict(WorkspaceFileError):
    """The target already exists with content different from the requested write."""


class WorkspaceFileIntegrityError(WorkspaceFileError):
    """A stored workspace file does not match its expected digest."""


@dataclass(frozen=True, slots=True)
class FileWriteResult:
    relative_path: str
    sha256: str
    size: int
    request_sha256: str
    created: bool


class LocalWorkspaceFileAdapter:
    """Read/write files beneath one pre-provisioned directory without following symlinks.

    Every operation requires a trusted policy callback. Writes are published with
    a same-directory hard link, which provides atomic no-replace semantics.
    """

    def __init__(self, root: str | Path, *, max_file_bytes: int) -> None:
        self.root = Path(root)
        if not self.root.is_absolute():
            raise ValueError("workspace root must be absolute")
        if isinstance(max_file_bytes, bool) or not isinstance(max_file_bytes, int) or max_file_bytes < 1:
            raise ValueError("max_file_bytes must be a positive integer")
        try:
            root_stat = self.root.lstat()
        except FileNotFoundError as exc:
            raise ValueError("workspace root must be provisioned before adapter startup") from exc
        if not stat.S_ISDIR(root_stat.st_mode) or stat.S_ISLNK(root_stat.st_mode):
            raise ValueError("workspace root must be a real directory, not a symlink")
        if root_stat.st_uid != os.geteuid() or root_stat.st_mode & 0o022:
            raise ValueError("workspace root must be owned by the service user and not group/world writable")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        self._root_fd = os.open(self.root, flags)
        try:
            self._validate_directory_fd(self._root_fd)
        except BaseException:
            os.close(self._root_fd)
            raise
        self.max_file_bytes = max_file_bytes
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            os.close(self._root_fd)
            self._closed = True

    def __enter__(self) -> "LocalWorkspaceFileAdapter":
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    @classmethod
    def write_request_sha256(cls, relative_path: str, payload: bytes) -> str:
        """Hash the canonical path and payload as one domain-separated action."""
        parts = cls._parts(relative_path)
        if not isinstance(payload, bytes):
            raise TypeError("payload must be bytes")
        path_bytes = "/".join(parts).encode("utf-8")
        material = (
            b"age-new:local-workspace-file-write:v1\\x00"
            + struct.pack(">I", len(path_bytes))
            + path_bytes
            + struct.pack(">Q", len(payload))
            + payload
        )
        return sha256(material).hexdigest()

    def write_file(
        self,
        relative_path: str,
        payload: bytes,
        *,
        expected_request_sha256: str,
        before_publish: Callable[[], None],
        publication_guard: Callable[[], AbstractContextManager[object]],
    ) -> FileWriteResult:
        parts = self._parts(relative_path)
        if not isinstance(payload, bytes):
            raise TypeError("payload must be bytes")
        if len(payload) > self.max_file_bytes:
            raise ValueError("payload exceeds max_file_bytes")
        if not isinstance(expected_request_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_request_sha256
        ):
            raise ValueError("expected_request_sha256 must be a lowercase SHA-256 digest")
        request_digest = self.write_request_sha256(relative_path, payload)
        if not hmac.compare_digest(request_digest, expected_request_sha256):
            raise WorkspaceFileIntegrityError("policy/operation request digest does not match path and payload")
        if not callable(before_publish):
            raise TypeError("before_publish must be a trusted policy/lease revalidation callback")
        if not callable(publication_guard):
            raise TypeError("publication_guard must be a trusted context-manager factory")
        self._ensure_open()
        digest = sha256(payload).hexdigest()
        before_publish()
        parent_fd, name = self._open_parent(parts)
        temporary_name = ".age-new-" + uuid4().hex + ".tmp"
        temporary_created = False
        try:
            # Even an idempotent success is authorized under the current lease;
            # do not disclose/accept an existing target from a stale execution.
            with publication_guard():
                before_publish()
                existing = self._existing_result(
                    parent_fd, name, relative_path, digest, len(payload), request_digest,
                )
            if existing is not None:
                return existing

            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            file_fd = os.open(temporary_name, flags, 0o600, dir_fd=parent_fd)
            temporary_created = True
            try:
                view = memoryview(payload)
                offset = 0
                while offset < len(view):
                    written = os.write(file_fd, view[offset:])
                    if written <= 0:
                        raise WorkspaceFileError("short write while staging workspace file")
                    offset += written
                os.fsync(file_fd)
            finally:
                os.close(file_fd)

            # A lease-backed caller holds the authoritative fencing transaction
            # through link publication and directory durability. A callback alone
            # cannot close the check-to-syscall race.
            with publication_guard():
                before_publish()
                try:
                    os.link(
                        temporary_name,
                        name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    existing = self._existing_result(
                        parent_fd, name, relative_path, digest, len(payload), request_digest,
                    )
                    if existing is None:
                        raise WorkspaceFileConflict("workspace target appeared during publication")
                    return existing

                os.unlink(temporary_name, dir_fd=parent_fd)
                temporary_created = False
                os.fsync(parent_fd)
            return FileWriteResult(relative_path, digest, len(payload), request_digest, True)
        finally:
            if temporary_created:
                try:
                    os.unlink(temporary_name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
                except FileNotFoundError:
                    pass
            os.close(parent_fd)

    def read_verified(
        self,
        relative_path: str,
        *,
        expected_sha256: str,
        before_read: Callable[[], None],
        read_guard: Callable[[], AbstractContextManager[object]],
    ) -> bytes:
        parts = self._parts(relative_path)
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise ValueError("expected_sha256 must be a lowercase SHA-256 digest")
        if not callable(before_read):
            raise TypeError("before_read must be a trusted policy callback")
        if not callable(read_guard):
            raise TypeError("read_guard must be a trusted lease-fencing context-manager factory")
        self._ensure_open()

        # Hold the authoritative lease transaction across authorization and the
        # complete read. A callback alone leaves a revocation/read TOCTOU window.
        with read_guard():
            before_read()
            parent_fd, name = self._open_parent(parts)
            try:
                file_fd = self._open_regular_file(parent_fd, name)
                try:
                    chunks = []
                    total = 0
                    while True:
                        chunk = os.read(file_fd, min(65536, self.max_file_bytes + 1 - total))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > self.max_file_bytes:
                            raise WorkspaceFileIntegrityError("workspace file exceeds configured size limit")
                finally:
                    os.close(file_fd)
                payload = b"".join(chunks)
                actual = sha256(payload).hexdigest()
                if not hmac.compare_digest(actual, expected_sha256):
                    raise WorkspaceFileIntegrityError("workspace file digest does not match expected value")
                return payload
            finally:
                os.close(parent_fd)

    @staticmethod
    def _parts(relative_path: str) -> tuple[str, ...]:
        if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
            raise WorkspacePathError("relative path must be a non-empty string")
        if relative_path.startswith("/") or "\\" in relative_path:
            raise WorkspacePathError("absolute paths and backslashes are not accepted")
        parts = tuple(relative_path.split("/"))
        if any(part in {"", ".", ".."} or len(part) > 255 for part in parts):
            raise WorkspacePathError("path contains an empty, dot, parent, or overlong component")
        if any(any(ord(char) < 32 or ord(char) == 127 for char in part) for part in parts):
            raise WorkspacePathError("path contains a control character")
        return parts

    def _open_parent(self, parts: tuple[str, ...]) -> tuple[int, str]:
        self._ensure_open()
        current_fd = os.dup(self._root_fd)
        try:
            for component in parts[:-1]:
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                try:
                    next_fd = os.open(component, flags, dir_fd=current_fd)
                except OSError as exc:
                    if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                        raise WorkspacePathError("parent path contains a symlink or non-directory") from exc
                    raise
                try:
                    self._validate_directory_fd(next_fd)
                except BaseException:
                    os.close(next_fd)
                    raise
                os.close(current_fd)
                current_fd = next_fd
            return current_fd, parts[-1]
        except BaseException:
            os.close(current_fd)
            raise

    def _existing_result(
        self,
        parent_fd: int,
        name: str,
        relative_path: str,
        digest: str,
        size: int,
        request_digest: str,
    ) -> FileWriteResult | None:
        try:
            file_fd = self._open_regular_file(parent_fd, name)
        except FileNotFoundError:
            return None
        try:
            chunks = []
            total = 0
            while True:
                chunk = os.read(file_fd, min(65536, self.max_file_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > self.max_file_bytes:
                    raise WorkspaceFileConflict("existing workspace file exceeds configured size limit")
        finally:
            os.close(file_fd)
        actual = sha256(b"".join(chunks)).hexdigest()
        if total != size or not hmac.compare_digest(actual, digest):
            raise WorkspaceFileConflict("workspace target exists with different content")
        return FileWriteResult(relative_path, digest, size, request_digest, False)

    @staticmethod
    def _open_regular_file(parent_fd: int, name: str) -> int:
        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise WorkspacePathError("workspace target must be a regular single-link file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise WorkspacePathError("workspace target is a symlink or non-regular file") from exc
            raise
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            os.close(descriptor)
            raise WorkspacePathError("workspace target changed to an unsafe filesystem object")
        return descriptor

    @staticmethod
    def _validate_directory_fd(descriptor: int) -> None:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o022
        ):
            raise WorkspacePathError(
                "workspace directories must be owned by the service user and not group/world writable"
            )

    def _ensure_open(self) -> None:
        if self._closed:
            raise ValueError("workspace file adapter is closed")
