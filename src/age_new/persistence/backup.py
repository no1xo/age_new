"""Verified SQLite online backup and isolated restore primitives."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from uuid import UUID, uuid4

from .migrations import MIGRATIONS


class BackupError(RuntimeError):
    """Base error for backup creation or restore validation failures."""


class BackupIntegrityError(BackupError):
    """Backup bytes, metadata, SQLite integrity, or schema identity is invalid."""


class BackupMetadataError(BackupError):
    """Backup metadata is missing, malformed, or inconsistent."""


@dataclass(frozen=True, slots=True)
class SQLiteBackupMetadata:
    snapshot_id: str
    schema_version: int
    created_at: str
    integrity_sha256: str
    artifact_manifest: tuple[dict[str, Any], ...]
    retention_class: str

    @classmethod
    def from_json(cls, raw: object) -> "SQLiteBackupMetadata":
        if not isinstance(raw, dict):
            raise BackupMetadataError("backup metadata must be a JSON object")
        expected = {
            "snapshot_id", "schema_version", "created_at",
            "integrity_sha256", "artifact_manifest", "retention_class",
        }
        if set(raw) != expected:
            raise BackupMetadataError("backup metadata fields do not match the supported contract")
        try:
            manifest = raw["artifact_manifest"]
            if not isinstance(manifest, list) or any(not isinstance(item, dict) for item in manifest):
                raise TypeError("artifact_manifest must be a list of objects")
            metadata = cls(
                snapshot_id=raw["snapshot_id"],
                schema_version=raw["schema_version"],
                created_at=raw["created_at"],
                integrity_sha256=raw["integrity_sha256"],
                artifact_manifest=tuple(manifest),
                retention_class=raw["retention_class"],
            )
        except (KeyError, TypeError) as exc:
            raise BackupMetadataError("backup metadata contains invalid field types") from exc
        if (
            not isinstance(metadata.snapshot_id, str)
            or not metadata.snapshot_id
            or not isinstance(metadata.schema_version, int)
            or isinstance(metadata.schema_version, bool)
            or metadata.schema_version < 0
            or not isinstance(metadata.created_at, str)
            or not isinstance(metadata.integrity_sha256, str)
            or len(metadata.integrity_sha256) != 64
            or any(char not in "0123456789abcdef" for char in metadata.integrity_sha256)
            or not isinstance(metadata.retention_class, str)
            or not metadata.retention_class.strip()
        ):
            raise BackupMetadataError("backup metadata contains invalid values")
        try:
            parsed_snapshot_id = UUID(metadata.snapshot_id)
        except (ValueError, AttributeError) as exc:
            raise BackupMetadataError("backup snapshot_id must be a canonical UUID") from exc
        if str(parsed_snapshot_id) != metadata.snapshot_id:
            raise BackupMetadataError("backup snapshot_id must be a canonical UUID")
        try:
            timestamp = datetime.fromisoformat(metadata.created_at)
        except ValueError as exc:
            raise BackupMetadataError("backup created_at must be an ISO-8601 timestamp") from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise BackupMetadataError("backup created_at must include a timezone")
        if timestamp.utcoffset() != timezone.utc.utcoffset(timestamp):
            raise BackupMetadataError("backup created_at must be expressed in UTC")
        return metadata


def metadata_path_for(backup_path: str | Path) -> Path:
    path = Path(backup_path)
    return path.with_name(path.name + ".metadata.json")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _schema_version(connection: sqlite3.Connection) -> int:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if exists is None:
        raise BackupIntegrityError("database has no schema migration history")
    rows = connection.execute(
        "SELECT version, migration_id, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()
    if len(rows) != len(MIGRATIONS):
        raise BackupIntegrityError("database migration history is incomplete or unsupported")
    for row, migration in zip(rows, MIGRATIONS, strict=True):
        if (
            row["version"] != migration.version
            or row["migration_id"] != migration.migration_id
            or row["checksum"] != migration.checksum
        ):
            raise BackupIntegrityError("database migration identity/checksum does not match this build")
    return rows[-1]["version"] if rows else 0


def _validate_database(path: Path, expected_schema_version: int | None = None) -> int:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if result is None or result[0] != "ok":
            raise BackupIntegrityError("SQLite integrity_check failed")
        foreign_key_violation = connection.execute("PRAGMA foreign_key_check").fetchone()
        if foreign_key_violation is not None:
            raise BackupIntegrityError("SQLite foreign_key_check failed")
        version = _schema_version(connection)
        if expected_schema_version is not None and version != expected_schema_version:
            raise BackupIntegrityError("backup schema version does not match its metadata")
        return version
    except sqlite3.DatabaseError as exc:
        raise BackupIntegrityError("backup is not a valid readable SQLite database") from exc
    finally:
        connection.close()


def _temporary_path(directory: Path, prefix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".sqlite3", dir=directory)
    os.close(fd)
    return Path(name)


def _remove_temporary_database(path: Path) -> None:
    """Remove a closed temporary SQLite database and any journal sidecars."""
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    path.unlink(missing_ok=True)



def _fsync_directory(directory: Path) -> None:
    """Persist directory-entry changes after publishing durable files."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create_sqlite_backup(
    database: Any,
    destination: str | Path,
    *,
    retention_class: str,
    artifact_manifest: tuple[dict[str, Any], ...] = (),
) -> SQLiteBackupMetadata:
    """Create an online, integrity-checked snapshot and an adjacent JSON manifest.

    The caller owns artifact consistency. This repository currently has no artifact
    store, so its normal manifest is empty; this function never copies external files.
    """
    source_path = Path(database.path)
    target = Path(destination)
    manifest_path = metadata_path_for(target)
    if not getattr(database, "_initialized", False):
        raise BackupError("database.initialize() must complete before backup")
    if not source_path.is_file():
        raise BackupError("source database file does not exist")
    if not isinstance(retention_class, str) or not retention_class.strip():
        raise ValueError("retention_class must be a non-empty deployment policy label")
    if not isinstance(artifact_manifest, tuple) or any(not isinstance(item, dict) for item in artifact_manifest):
        raise TypeError("artifact_manifest must be a tuple of metadata objects")
    if not target.parent.is_dir():
        raise BackupError("backup destination directory must already exist")
    if target.exists() or manifest_path.exists():
        raise FileExistsError("backup destination or metadata already exists")

    temporary_backup = _temporary_path(target.parent, ".age-new-backup-")
    fd, temporary_metadata_name = tempfile.mkstemp(
        prefix=".age-new-backup-metadata-", suffix=".json", dir=target.parent
    )
    temporary_metadata = Path(temporary_metadata_name)
    try:
        source = sqlite3.connect(source_path, timeout=database.busy_timeout_ms / 1000)
        try:
            destination_connection = sqlite3.connect(temporary_backup)
            try:
                source.backup(destination_connection)
                destination_connection.commit()
            finally:
                destination_connection.close()
        finally:
            source.close()

        schema_version = _validate_database(temporary_backup)
        digest = _sha256(temporary_backup)
        metadata = SQLiteBackupMetadata(
            snapshot_id=str(uuid4()),
            schema_version=schema_version,
            created_at=datetime.now(timezone.utc).isoformat(),
            integrity_sha256=digest,
            artifact_manifest=artifact_manifest,
            retention_class=retention_class.strip(),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(asdict(metadata) | {"artifact_manifest": list(metadata.artifact_manifest)},
                      stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        with temporary_backup.open("rb") as stream:
            os.fsync(stream.fileno())

        # Hard-link publication is atomic and refuses to overwrite an existing backup.
        os.link(temporary_backup, target)
        metadata_published = False
        try:
            os.link(temporary_metadata, manifest_path)
            metadata_published = True
            _fsync_directory(target.parent)
        except BaseException:
            target.unlink(missing_ok=True)
            if metadata_published:
                manifest_path.unlink(missing_ok=True)
            try:
                _fsync_directory(target.parent)
            except OSError:
                pass
            raise
        return metadata
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    finally:
        _remove_temporary_database(temporary_backup)
        temporary_metadata.unlink(missing_ok=True)


def restore_sqlite_backup(
    backup_path: str | Path,
    destination: str | Path,
    *,
    metadata_path: str | Path | None = None,
) -> SQLiteBackupMetadata:
    """Validate a backup in isolation, then atomically publish a new database file.

    Existing destinations are never overwritten. The returned database is not
    initialized or opened for application traffic by this operation.
    """
    backup = Path(backup_path)
    target = Path(destination)
    manifest_path = Path(metadata_path) if metadata_path is not None else metadata_path_for(backup)
    if not backup.is_file() or not manifest_path.is_file():
        raise BackupMetadataError("backup file and adjacent metadata are both required")
    if not target.parent.is_dir():
        raise BackupError("restore destination directory must already exist")
    if target.exists():
        raise FileExistsError("restore destination already exists")

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BackupMetadataError("backup metadata cannot be read") from exc
    metadata = SQLiteBackupMetadata.from_json(raw)
    if _sha256(backup) != metadata.integrity_sha256:
        raise BackupIntegrityError("backup SHA-256 does not match metadata")
    _validate_database(backup, metadata.schema_version)

    staging = _temporary_path(target.parent, ".age-new-restore-")
    try:
        source = sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)
        restored = sqlite3.connect(staging)
        try:
            source.backup(restored)
            restored.commit()
        finally:
            restored.close()
            source.close()
        _validate_database(staging, metadata.schema_version)
        os.link(staging, target)
        try:
            _fsync_directory(target.parent)
        except BaseException:
            target.unlink(missing_ok=True)
            try:
                _fsync_directory(target.parent)
            except OSError:
                pass
            raise
        return metadata
    finally:
        _remove_temporary_database(staging)



def _restore_sqlite_backup_with_tombstone_entries(
    backup_path: str | Path,
    destination: str | Path,
    *,
    tombstone_entries,
    metadata_path: str | Path | None = None,
) -> SQLiteBackupMetadata:
    """Publish a restored database only after the external deletion journal replays.

    The lower-level restore_sqlite_backup() remains a SQLite-only primitive and
    does not establish deletion consistency. This function stages, replays, and
    checkpoints the database before atomically publishing the destination.
    """
    from .database import SQLiteDatabase
    from .tombstone_journal import _replay_tombstone_entries

    target = Path(destination)
    if not target.parent.is_dir():
        raise BackupError("restore destination directory must already exist")
    if target.exists():
        raise FileExistsError("restore destination already exists")

    staging = _temporary_path(target.parent, ".age-new-restore-replay-")
    staging.unlink()
    published = False
    try:
        metadata = restore_sqlite_backup(
            backup_path, staging, metadata_path=metadata_path,
        )
        restored_database = SQLiteDatabase(staging)
        restored_database.initialize()
        _replay_tombstone_entries(restored_database, tombstone_entries)

        connection = sqlite3.connect(staging, timeout=5.0, isolation_level=None)
        try:
            checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint is None or checkpoint[0] != 0:
                raise BackupIntegrityError("restored database WAL checkpoint was not complete")
            mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()
            if mode is None or mode[0].lower() != "delete":
                raise BackupIntegrityError("restored database could not leave WAL mode")
        finally:
            connection.close()
        for suffix in ("-wal", "-shm", "-journal"):
            Path(f"{staging}{suffix}").unlink(missing_ok=True)
        _validate_database(staging, metadata.schema_version)

        if target.exists():
            raise FileExistsError("restore destination already exists")
        os.link(staging, target)
        published = True
        try:
            _fsync_directory(target.parent)
        except BaseException:
            target.unlink(missing_ok=True)
            published = False
            try:
                _fsync_directory(target.parent)
            except OSError:
                pass
            raise
        return metadata
    except BaseException:
        if published:
            target.unlink(missing_ok=True)
            try:
                _fsync_directory(target.parent)
            except OSError:
                pass
        raise
    finally:
        _remove_temporary_database(staging)



def restore_sqlite_backup_with_tombstone_replay(
    backup_path: str | Path,
    destination: str | Path,
    *,
    tombstone_journal,
    metadata_path: str | Path | None = None,
) -> SQLiteBackupMetadata:
    """Publish only after replay while holding the journal against concurrent deletion."""
    from .tombstone_journal import TombstoneJournal

    if not isinstance(tombstone_journal, TombstoneJournal):
        raise TypeError("tombstone_journal must be TombstoneJournal")
    target = Path(destination)
    backup = Path(backup_path)
    journal_parent = tombstone_journal.path.parent.resolve()
    for storage_parent in (backup.parent.resolve(), target.parent.resolve()):
        if (
            journal_parent == storage_parent
            or journal_parent.is_relative_to(storage_parent)
            or storage_parent.is_relative_to(journal_parent)
        ):
            raise ValueError(
                "tombstone journal directory must be separate from backup and restore directories"
            )
    if tombstone_journal.path.resolve() in {backup.resolve(), target.resolve()}:
        raise ValueError("tombstone journal must not overlap a database file")
    with tombstone_journal.locked_entries() as entries:
        return _restore_sqlite_backup_with_tombstone_entries(
            backup_path, destination, tombstone_entries=entries,
            metadata_path=metadata_path,
        )
