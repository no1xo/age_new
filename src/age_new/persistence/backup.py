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

from age_new.artifacts import ArtifactRef, ArtifactStorage

from .artifact_backup_pins import ArtifactBackupPinStore
from .artifact_maintenance import ArtifactMaintenanceLock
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
    artifact_manifest_version: int
    retention_class: str

    @classmethod
    def from_json(cls, raw: object) -> "SQLiteBackupMetadata":
        if not isinstance(raw, dict):
            raise BackupMetadataError("backup metadata must be a JSON object")
        legacy_fields = {
            "snapshot_id", "schema_version", "created_at",
            "integrity_sha256", "artifact_manifest", "retention_class",
        }
        current_fields = legacy_fields | {"artifact_manifest_version"}
        if set(raw) not in (legacy_fields, current_fields):
            raise BackupMetadataError("backup metadata fields do not match the supported contract")
        manifest_version = raw.get("artifact_manifest_version", 0)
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
                artifact_manifest_version=manifest_version,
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
            or not isinstance(metadata.artifact_manifest_version, int)
            or isinstance(metadata.artifact_manifest_version, bool)
            or metadata.artifact_manifest_version not in (0, 1)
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



def _artifact_manifest_from_snapshot(path: Path) -> tuple[dict[str, Any], ...]:
    """Derive the exact active-object set from the immutable SQLite snapshot."""
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """
            SELECT DISTINCT o.sha256, o.byte_size, o.media_type,
                            o.created_at, o.retention_class, o.state
            FROM artifact_references r
            JOIN artifact_objects o ON o.sha256 = r.sha256
            WHERE r.revoked_at IS NULL
            ORDER BY o.sha256
            """
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise BackupIntegrityError("snapshot artifact catalog cannot be read") from exc
    finally:
        connection.close()

    manifest: list[dict[str, Any]] = []
    for row in rows:
        if row["state"] != "available":
            raise BackupIntegrityError("snapshot contains a live reference to an unavailable artifact")
        manifest.append({
            "sha256": row["sha256"],
            "byte_size": row["byte_size"],
            "media_type": row["media_type"],
            "created_at": row["created_at"],
            "retention_class": row["retention_class"],
        })
    return tuple(manifest)


def _validate_artifact_manifest(
    manifest: tuple[dict[str, Any], ...],
) -> None:
    previous_digest = ""
    required = {"sha256", "byte_size", "media_type", "created_at", "retention_class"}
    for item in manifest:
        if set(item) != required:
            raise BackupMetadataError("artifact manifest entry fields do not match version 1")
        digest = item["sha256"]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or digest <= previous_digest
        ):
            raise BackupMetadataError("artifact manifest digests must be unique, sorted lowercase SHA-256")
        previous_digest = digest
        size = item["byte_size"]
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise BackupMetadataError("artifact manifest byte_size must be a non-negative integer")
        media_type = item["media_type"]
        if (
            not isinstance(media_type, str) or not media_type.strip()
            or len(media_type) > 255 or any(ord(char) < 0x20 for char in media_type)
        ):
            raise BackupMetadataError("artifact manifest media_type is invalid")
        retention = item["retention_class"]
        if not isinstance(retention, str) or not retention.strip() or len(retention) > 64:
            raise BackupMetadataError("artifact manifest retention_class is invalid")
        created_at = item["created_at"]
        if not isinstance(created_at, str):
            raise BackupMetadataError("artifact manifest created_at must be an ISO-8601 timestamp")
        try:
            timestamp = datetime.fromisoformat(created_at)
        except ValueError as exc:
            raise BackupMetadataError("artifact manifest created_at is invalid") from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() != timezone.utc.utcoffset(timestamp):
            raise BackupMetadataError("artifact manifest created_at must be UTC-aware")


def _copy_artifact_manifest(
    manifest: tuple[dict[str, Any], ...],
    source: ArtifactStorage,
    destination: ArtifactStorage,
) -> None:
    """Copy only fully verified source bytes and verify immutable destination identity."""
    for item in manifest:
        reference = ArtifactRef(item["sha256"], item["byte_size"])
        try:
            with source.open_verified(reference) as stream:
                copied = destination.put(stream)
        except Exception as exc:
            raise BackupIntegrityError(
                f"required artifact {reference.sha256} could not be verified or copied"
            ) from exc
        if copied != reference:
            raise BackupIntegrityError("artifact backup destination returned a different content identity")


def _validate_backup_pin_coverage(
    path: Path,
    snapshot_id: str,
    manifest: tuple[dict[str, Any], ...],
) -> None:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        backup_set = connection.execute(
            "SELECT state FROM artifact_backup_sets WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if backup_set is None or backup_set["state"] not in ("building", "complete"):
            raise BackupIntegrityError("snapshot has no active artifact backup pin set")
        pinned = {
            row["sha256"] for row in connection.execute(
                "SELECT sha256 FROM artifact_backup_pins WHERE snapshot_id = ?",
                (snapshot_id,),
            )
        }
        required = {item["sha256"] for item in manifest}
        if not required.issubset(pinned):
            raise BackupIntegrityError("snapshot artifact manifest is not covered by its backup pins")
    except sqlite3.DatabaseError as exc:
        raise BackupIntegrityError("snapshot backup pin catalog cannot be validated") from exc
    finally:
        connection.close()


def create_sqlite_backup(
    database: Any,
    destination: str | Path,
    *,
    retention_class: str,
    artifact_manifest: tuple[dict[str, Any], ...] = (),
    artifact_source: ArtifactStorage | None = None,
    artifact_backup: ArtifactStorage | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
) -> SQLiteBackupMetadata:
    """Create a complete SQLite + artifact backup set protected by durable pins.

    The manifest is derived from the copied SQLite snapshot. If that snapshot
    contains live artifact references, both verified source and backup stores
    are mandatory. Legacy caller-supplied manifest dictionaries are rejected.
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
    if not isinstance(artifact_manifest, tuple) or artifact_manifest:
        raise BackupMetadataError("artifact_manifest is derived from the SQLite snapshot and cannot be caller-supplied")
    if (artifact_source is None) != (artifact_backup is None):
        raise ValueError("artifact_source and artifact_backup must be supplied together")
    if not target.parent.is_dir():
        raise BackupError("backup destination directory must already exist")
    if target.exists() or manifest_path.exists():
        raise FileExistsError("backup destination or metadata already exists")

    pin_store = artifact_pin_store or ArtifactBackupPinStore()
    snapshot_id = str(uuid4())
    with database.transaction() as unit_of_work:
        pin_store.begin_snapshot(unit_of_work.connection, snapshot_id)

    temporary_backup: Path | None = None
    temporary_metadata: Path | None = None
    metadata_fd: int | None = None
    published = False
    try:
        temporary_backup = _temporary_path(target.parent, ".age-new-backup-")
        metadata_fd, temporary_metadata_name = tempfile.mkstemp(
            prefix=".age-new-backup-metadata-", suffix=".json", dir=target.parent
        )
        temporary_metadata = Path(temporary_metadata_name)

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
        manifest = _artifact_manifest_from_snapshot(temporary_backup)
        _validate_artifact_manifest(manifest)
        _validate_backup_pin_coverage(temporary_backup, snapshot_id, manifest)
        if manifest and artifact_source is None:
            raise BackupError("live artifact references require artifact_source and artifact_backup stores")
        if manifest:
            _copy_artifact_manifest(manifest, artifact_source, artifact_backup)

        digest = _sha256(temporary_backup)
        metadata = SQLiteBackupMetadata(
            snapshot_id=snapshot_id,
            schema_version=schema_version,
            created_at=datetime.now(timezone.utc).isoformat(),
            integrity_sha256=digest,
            artifact_manifest=manifest,
            artifact_manifest_version=1,
            retention_class=retention_class.strip(),
        )
        with os.fdopen(metadata_fd, "w", encoding="utf-8") as stream:
            metadata_fd = None
            json.dump(asdict(metadata) | {"artifact_manifest": list(metadata.artifact_manifest)},
                      stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        with temporary_backup.open("rb") as stream:
            os.fsync(stream.fileno())

        os.link(temporary_backup, target)
        metadata_published = False
        try:
            os.link(temporary_metadata, manifest_path)
            metadata_published = True
            _fsync_directory(target.parent)
            published = True
        except BaseException:
            target.unlink(missing_ok=True)
            if metadata_published:
                manifest_path.unlink(missing_ok=True)
            try:
                _fsync_directory(target.parent)
            except OSError:
                pass
            raise

        with database.transaction() as unit_of_work:
            pin_store.complete_snapshot(unit_of_work.connection, snapshot_id)
        return metadata
    except BaseException:
        if not published:
            try:
                with database.transaction() as unit_of_work:
                    pin_store.abort_snapshot(unit_of_work.connection, snapshot_id)
            except BaseException:
                # A stale building pin is conservative: it blocks unsafe purge
                # and reference creation until explicit reconciliation.
                pass
        raise
    finally:
        if metadata_fd is not None:
            try:
                os.close(metadata_fd)
            except OSError:
                pass
        if temporary_backup is not None:
            _remove_temporary_database(temporary_backup)
        if temporary_metadata is not None:
            temporary_metadata.unlink(missing_ok=True)


def reconcile_sqlite_backup_pin_set(
    database: Any,
    backup_path: str | Path,
    *,
    artifact_backup: ArtifactStorage | None = None,
    metadata_path: str | Path | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
) -> SQLiteBackupMetadata:
    """Complete a published backup pin set after a crash in the final commit.

    Reconciliation is intentionally non-destructive: it verifies the SQLite
    snapshot, strict manifest, pin coverage, and every backup object before
    changing a still-building pin set to complete.
    """
    if not getattr(database, "_initialized", False):
        raise BackupError("database.initialize() must complete before backup reconciliation")
    backup = Path(backup_path)
    manifest_path = Path(metadata_path) if metadata_path is not None else metadata_path_for(backup)
    if not backup.is_file() or not manifest_path.is_file():
        raise BackupMetadataError("backup file and adjacent metadata are both required")

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BackupMetadataError("backup metadata cannot be read") from exc
    metadata = SQLiteBackupMetadata.from_json(raw)
    if metadata.artifact_manifest_version != 1:
        raise BackupMetadataError("only version-1 artifact-aware backups can be reconciled")
    if _sha256(backup) != metadata.integrity_sha256:
        raise BackupIntegrityError("backup SHA-256 does not match metadata")
    _validate_database(backup, metadata.schema_version)
    actual_manifest = _artifact_manifest_from_snapshot(backup)
    _validate_artifact_manifest(metadata.artifact_manifest)
    if metadata.artifact_manifest != actual_manifest:
        raise BackupIntegrityError("artifact manifest does not match the SQLite snapshot reference set")
    _validate_backup_pin_coverage(backup, metadata.snapshot_id, actual_manifest)
    if actual_manifest and artifact_backup is None:
        raise BackupError("backup reconciliation requires the artifact_backup store")
    if artifact_backup is not None:
        for item in actual_manifest:
            reference = ArtifactRef(item["sha256"], item["byte_size"])
            try:
                with artifact_backup.open_verified(reference):
                    pass
            except Exception as exc:
                raise BackupIntegrityError(
                    f"required backup artifact {reference.sha256} is missing or corrupt"
                ) from exc

    pin_store = artifact_pin_store or ArtifactBackupPinStore()
    with database.transaction() as unit_of_work:
        current = pin_store.get_snapshot(unit_of_work.connection, metadata.snapshot_id)
        if not set(item["sha256"] for item in actual_manifest).issubset(current.sha256s):
            raise BackupIntegrityError("live backup pin set does not cover the verified manifest")
        if current.state == "building":
            pin_store.complete_snapshot(unit_of_work.connection, metadata.snapshot_id)
        elif current.state != "complete":
            raise BackupIntegrityError("only a building or complete backup pin set can be reconciled")
    return metadata


def restore_sqlite_backup(
    backup_path: str | Path,
    destination: str | Path,
    *,
    metadata_path: str | Path | None = None,
    artifact_backup: ArtifactStorage | None = None,
    artifact_target: ArtifactStorage | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
    maintenance_database=None,
    maintenance_catalog_database=None,
    maintenance_owner_id: str | None = None,
) -> SQLiteBackupMetadata:
    """Restore a snapshot under the active DB lock; caller may hold it through cutover."""
    if maintenance_database is not None and maintenance_catalog_database is None:
        raise BackupError("maintenance_catalog_database is required with maintenance_database")
    if maintenance_database is not None and maintenance_catalog_database is not None:
        if maintenance_database.path.resolve() == maintenance_catalog_database.path.resolve():
            raise BackupError("maintenance control DB must be separate from artifact catalog DB")
    if artifact_target is not None and (maintenance_database is None or maintenance_catalog_database is None):
        raise BackupError(
            "artifact restore requires separate maintenance_database and maintenance_catalog_database"
        )
    if maintenance_owner_id is not None:
        if maintenance_database is None:
            raise BackupError("maintenance_owner_id requires maintenance_database")
        ArtifactMaintenanceLock(maintenance_database).assert_owner(maintenance_owner_id)
        return _restore_sqlite_backup_unlocked(
            backup_path, destination, metadata_path=metadata_path,
            artifact_backup=artifact_backup, artifact_target=artifact_target,
            artifact_pin_store=artifact_pin_store,
        )
    if maintenance_database is None:
        return _restore_sqlite_backup_unlocked(
            backup_path, destination, metadata_path=metadata_path,
            artifact_backup=artifact_backup, artifact_target=artifact_target,
            artifact_pin_store=artifact_pin_store,
        )
    with ArtifactMaintenanceLock(maintenance_database).held(catalog_database=maintenance_catalog_database):
        return _restore_sqlite_backup_unlocked(
            backup_path, destination, metadata_path=metadata_path,
            artifact_backup=artifact_backup, artifact_target=artifact_target,
            artifact_pin_store=artifact_pin_store,
        )


def _restore_sqlite_backup_unlocked(
    backup_path: str | Path,
    destination: str | Path,
    *,
    metadata_path: str | Path | None = None,
    artifact_backup: ArtifactStorage | None = None,
    artifact_target: ArtifactStorage | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
) -> SQLiteBackupMetadata:
    """Verify all backup components, stage artifact bytes, then publish SQLite.

    A version-1 manifest must match the exact live-reference set in the SQLite
    snapshot and be covered by that snapshot's durable backup pins. Artifact
    bytes are fully verified and published before the restored database file.
    """
    from .database import SQLiteDatabase

    backup = Path(backup_path)
    target = Path(destination)
    manifest_path = Path(metadata_path) if metadata_path is not None else metadata_path_for(backup)
    if not backup.is_file() or not manifest_path.is_file():
        raise BackupMetadataError("backup file and adjacent metadata are both required")
    if not target.parent.is_dir():
        raise BackupError("restore destination directory must already exist")
    if target.exists():
        raise FileExistsError("restore destination already exists")
    if (artifact_backup is None) != (artifact_target is None):
        raise ValueError("artifact_backup and artifact_target must be supplied together")

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BackupMetadataError("backup metadata cannot be read") from exc
    metadata = SQLiteBackupMetadata.from_json(raw)
    if _sha256(backup) != metadata.integrity_sha256:
        raise BackupIntegrityError("backup SHA-256 does not match metadata")
    _validate_database(backup, metadata.schema_version)

    actual_manifest = _artifact_manifest_from_snapshot(backup)
    if metadata.artifact_manifest_version == 0:
        if metadata.artifact_manifest or actual_manifest:
            raise BackupIntegrityError("legacy backup metadata cannot prove artifact completeness")
    else:
        _validate_artifact_manifest(metadata.artifact_manifest)
        if metadata.artifact_manifest != actual_manifest:
            raise BackupIntegrityError("artifact manifest does not match the SQLite snapshot reference set")
        _validate_backup_pin_coverage(backup, metadata.snapshot_id, actual_manifest)
        if actual_manifest and artifact_backup is None:
            raise BackupError("artifact-aware restore requires artifact_backup and artifact_target stores")
        if actual_manifest:
            _copy_artifact_manifest(actual_manifest, artifact_backup, artifact_target)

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

        if metadata.artifact_manifest_version == 1:
            restored_database = SQLiteDatabase(staging)
            restored_database.initialize()
            pin_store = artifact_pin_store or ArtifactBackupPinStore()
            with restored_database.transaction() as unit_of_work:
                pin_store.complete_snapshot(unit_of_work.connection, metadata.snapshot_id)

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
    artifact_backup: ArtifactStorage | None = None,
    artifact_target: ArtifactStorage | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
    maintenance_database=None,
    maintenance_catalog_database=None,
    maintenance_owner_id: str | None = None,
) -> SQLiteBackupMetadata:
    """Hold the active-store gate through replay and publication, or reuse caller lock."""
    if artifact_target is not None and (maintenance_database is None or maintenance_catalog_database is None):
        raise BackupError(
            "artifact restore requires separate maintenance_database and maintenance_catalog_database"
        )
    if maintenance_owner_id is not None:
        if maintenance_database is None:
            raise BackupError("maintenance_owner_id requires maintenance_database")
        ArtifactMaintenanceLock(maintenance_database).assert_owner(maintenance_owner_id)
        return _restore_sqlite_backup_with_tombstone_entries_unlocked(
            backup_path, destination, tombstone_entries=tombstone_entries,
            metadata_path=metadata_path, artifact_backup=artifact_backup,
            artifact_target=artifact_target, artifact_pin_store=artifact_pin_store,
        )
    if maintenance_database is None:
        return _restore_sqlite_backup_with_tombstone_entries_unlocked(
            backup_path, destination, tombstone_entries=tombstone_entries,
            metadata_path=metadata_path, artifact_backup=artifact_backup,
            artifact_target=artifact_target, artifact_pin_store=artifact_pin_store,
        )
    with ArtifactMaintenanceLock(maintenance_database).held(catalog_database=maintenance_catalog_database):
        return _restore_sqlite_backup_with_tombstone_entries_unlocked(
            backup_path, destination, tombstone_entries=tombstone_entries,
            metadata_path=metadata_path, artifact_backup=artifact_backup,
            artifact_target=artifact_target, artifact_pin_store=artifact_pin_store,
        )


def _restore_sqlite_backup_with_tombstone_entries_unlocked(
    backup_path: str | Path,
    destination: str | Path,
    *,
    tombstone_entries,
    metadata_path: str | Path | None = None,
    artifact_backup: ArtifactStorage | None = None,
    artifact_target: ArtifactStorage | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
) -> SQLiteBackupMetadata:
    """Publish a restored database only after the external deletion journal replays.

    Artifact bytes are verified and staged by restore_sqlite_backup() before
    this function replays deletions and atomically publishes the destination.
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
        metadata = _restore_sqlite_backup_unlocked(
            backup_path, staging, metadata_path=metadata_path,
            artifact_backup=artifact_backup, artifact_target=artifact_target,
            artifact_pin_store=artifact_pin_store,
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
    artifact_backup: ArtifactStorage | None = None,
    artifact_target: ArtifactStorage | None = None,
    artifact_pin_store: ArtifactBackupPinStore | None = None,
    maintenance_database=None,
    maintenance_catalog_database=None,
    maintenance_owner_id: str | None = None,
) -> SQLiteBackupMetadata:
    """Publish after replay while holding journal and artifact maintenance gates."""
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
            artifact_backup=artifact_backup, artifact_target=artifact_target,
            artifact_pin_store=artifact_pin_store,
            maintenance_database=maintenance_database,
            maintenance_catalog_database=maintenance_catalog_database,
            maintenance_owner_id=maintenance_owner_id,
        )
