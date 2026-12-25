"""Immutable SHA-256 filesystem storage for opaque artifacts.

This module implements the byte-storage adapter only. SQLite catalog metadata,
owner references, retention policy, backup manifests, and deletion workflows
remain separate and are not implied by a successful object write. Physical deletion is exposed only by the explicit purge-capable adapter contract.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import BinaryIO, ContextManager, Iterator, Protocol


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_SIZE = 1024 * 1024
_SPOOL_MEMORY_LIMIT = 8 * 1024 * 1024


class ArtifactStorageError(RuntimeError):
    """Base error for immutable artifact byte storage."""


class ArtifactIntegrityError(ArtifactStorageError):
    """An object path, size, or digest violates the storage contract."""


class ArtifactNotFoundError(ArtifactStorageError):
    """The referenced immutable object does not exist."""


class ArtifactTooLargeError(ArtifactStorageError):
    """An input or stored object exceeds the configured byte limit."""


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """Opaque content identity plus the expected exact byte length."""

    sha256: str
    byte_size: int

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        if (
            not isinstance(self.byte_size, int)
            or isinstance(self.byte_size, bool)
            or self.byte_size < 0
        ):
            raise ValueError("byte_size must be a non-negative integer")

    @property
    def uri(self) -> str:
        return f"sha256:{self.sha256}"

    @classmethod
    def from_uri(cls, uri: str, *, byte_size: int) -> "ArtifactRef":
        if not isinstance(uri, str) or not uri.startswith("sha256:"):
            raise ValueError("artifact reference must use the sha256 scheme")
        return cls(uri.removeprefix("sha256:"), byte_size)


class ArtifactStorage(Protocol):
    """Provider-neutral contract for immutable artifact bytes.

    This low-level interface does not authorize callers. The catalog/service
    layer must authorize an owner reference and scope before calling
    open_verified().
    """

    def put(self, source: BinaryIO) -> ArtifactRef:
        """Durably publish bytes and return their canonical content identity."""
        ...

    def open_verified(self, reference: ArtifactRef) -> ContextManager[BinaryIO]:
        """Yield verified bytes; callers must authorize the reference first."""
        ...


class ArtifactPurgeStorage(ArtifactStorage, Protocol):
    """Explicit opt-in contract for integrity-verified physical deletion."""

    def delete_verified(self, reference: ArtifactRef) -> bool:
        """Verify exact bytes, unlink idempotently, and fsync the object directory."""
        ...


class LocalFilesystemArtifactStorage:
    """No-overwrite, content-addressed object storage rooted at one directory.

    The configured root and maximum object size are mandatory. The root is
    created if absent; this adapter never chooses a production location or size
    policy on behalf of the deployment.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        max_bytes: int,
        chunk_size: int = _CHUNK_SIZE,
    ) -> None:
        configured_root = Path(root)
        if not configured_root.is_absolute():
            raise ValueError("artifact storage root must be an absolute path")
        if configured_root.is_symlink():
            raise ValueError("artifact storage root must not be a symlink")
        if (
            not isinstance(max_bytes, int)
            or isinstance(max_bytes, bool)
            or max_bytes < 1
        ):
            raise ValueError("max_bytes must be a positive integer")
        if (
            not isinstance(chunk_size, int)
            or isinstance(chunk_size, bool)
            or chunk_size < 1
        ):
            raise ValueError("chunk_size must be a positive integer")

        configured_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if configured_root.is_symlink() or not configured_root.is_dir():
            raise ValueError("artifact storage root must be a real directory")
        self.root = configured_root.resolve(strict=True)
        self._validate_directory_permissions(self.root)
        self.max_bytes = max_bytes
        self.chunk_size = chunk_size
        self._ensure_directory(self.root / ".tmp", create=True)

    @staticmethod
    def _validate_directory_permissions(path: Path) -> None:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ArtifactIntegrityError("artifact storage path must be a real directory")
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise ArtifactIntegrityError(
                "artifact storage directories must be owned by the service user and not group/world writable"
            )

    def _ensure_directory(self, path: Path, *, create: bool) -> Path:
        if path.is_symlink():
            raise ArtifactIntegrityError("artifact storage directory cannot be a symlink")
        if create:
            try:
                path.mkdir(mode=0o700, exist_ok=True)
            except FileExistsError:
                pass
        if path.is_symlink():
            raise ArtifactIntegrityError("artifact storage directory cannot be a symlink")
        try:
            self._validate_directory_permissions(path)
            resolved = path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise ArtifactNotFoundError("artifact storage directory is missing") from exc
        if not resolved.is_relative_to(self.root):
            raise ArtifactIntegrityError("artifact storage directory escapes its configured root")
        return resolved

    def _object_path(self, digest: str, *, create_directories: bool) -> Path:
        parent = self.root
        for component in ("sha256", digest[:2], digest[2:4]):
            parent = self._ensure_directory(
                parent / component, create=create_directories,
            )
        return parent / digest

    @staticmethod
    def _open_regular_file(path: Path) -> BinaryIO:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError as exc:
            raise ArtifactNotFoundError("artifact object does not exist") from exc
        except OSError as exc:
            raise ArtifactIntegrityError("artifact object cannot be opened safely") from exc
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise ArtifactIntegrityError("artifact object is not a regular file")
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
                raise ArtifactIntegrityError(
                    "artifact object must be owned by the service user and not group/world writable"
                )
            return os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

    def _verify_existing(self, path: Path, expected_digest: str, expected_size: int) -> None:
        digest = hashlib.sha256()
        size = 0
        with self._open_regular_file(path) as stream:
            while True:
                chunk = stream.read(self.chunk_size)
                if not chunk:
                    break
                size += len(chunk)
                if size > self.max_bytes:
                    raise ArtifactTooLargeError("stored artifact exceeds configured max_bytes")
                digest.update(chunk)
        if size != expected_size or digest.hexdigest() != expected_digest:
            raise ArtifactIntegrityError("existing object does not match its content address")

    def put(self, source: BinaryIO) -> ArtifactRef:
        """Stream, hash, fsync, and atomically publish without overwriting."""
        if not callable(getattr(source, "read", None)):
            raise TypeError("source must be a readable binary stream")

        temporary_dir = self._ensure_directory(self.root / ".tmp", create=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".artifact-", dir=temporary_dir,
        )
        temporary_path = Path(temporary_name)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(descriptor, "wb") as target:
                while True:
                    chunk = source.read(self.chunk_size)
                    if not isinstance(chunk, bytes):
                        raise TypeError("artifact source must return bytes")
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ArtifactTooLargeError("artifact exceeds configured max_bytes")
                    digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())

            hexdigest = digest.hexdigest()
            destination = self._object_path(hexdigest, create_directories=True)
            try:
                os.link(temporary_path, destination)
            except FileExistsError:
                self._verify_existing(destination, hexdigest, size)
            else:
                self._fsync_directory(destination.parent)
            return ArtifactRef(hexdigest, size)
        finally:
            temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        descriptor = os.open(directory, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def delete_verified(self, reference: ArtifactRef) -> bool:
        """Verify and unlink one immutable object, then fsync its directory.

        Returns False only when the object is already absent. Callers must have
        durably recorded deletion intent before treating that case as success.
        """
        if not isinstance(reference, ArtifactRef):
            raise TypeError("reference must be ArtifactRef")
        path = self._object_path(reference.sha256, create_directories=False)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            # A prior attempt may have unlinked the object but failed before
            # directory fsync. Re-sync the namespace before accepting absence.
            self._fsync_directory(path.parent)
            return False
        except OSError as exc:
            raise ArtifactIntegrityError("artifact object cannot be opened safely for purge") from exc

        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise ArtifactIntegrityError("artifact object is not a regular file")
            if info.st_nlink != 1:
                raise ArtifactIntegrityError("artifact object has unexpected hard links")
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
                raise ArtifactIntegrityError(
                    "artifact object must be owned by the service user and not group/world writable"
                )
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                while True:
                    chunk = stream.read(self.chunk_size)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ArtifactTooLargeError("stored artifact exceeds configured max_bytes")
                    digest.update(chunk)
            if size != reference.byte_size or digest.hexdigest() != reference.sha256:
                raise ArtifactIntegrityError("artifact bytes do not match the catalog identity")

            current = os.stat(path, follow_symlinks=False)
            if (
                stat.S_ISLNK(current.st_mode)
                or not stat.S_ISREG(current.st_mode)
                or current.st_dev != info.st_dev
                or current.st_ino != info.st_ino
                or current.st_nlink != 1
            ):
                raise ArtifactIntegrityError("artifact path changed during purge verification")
            os.unlink(path)
            self._fsync_directory(path.parent)
            return True
        finally:
            os.close(descriptor)

    @contextmanager
    def open_verified(self, reference: ArtifactRef) -> Iterator[BinaryIO]:
        """Verify the complete object into a spool before exposing any bytes."""
        if not isinstance(reference, ArtifactRef):
            raise TypeError("reference must be ArtifactRef")
        path = self._object_path(reference.sha256, create_directories=False)
        digest = hashlib.sha256()
        size = 0
        with tempfile.SpooledTemporaryFile(
            max_size=min(self.max_bytes, _SPOOL_MEMORY_LIMIT), mode="w+b",
        ) as verified:
            with self._open_regular_file(path) as source:
                while True:
                    chunk = source.read(self.chunk_size)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ArtifactTooLargeError("stored artifact exceeds configured max_bytes")
                    digest.update(chunk)
                    verified.write(chunk)
            if size != reference.byte_size or digest.hexdigest() != reference.sha256:
                raise ArtifactIntegrityError("artifact bytes do not match the requested reference")
            verified.seek(0)
            yield verified
