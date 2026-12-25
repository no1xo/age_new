# SQLite backup and restore

The persistence package exposes `create_sqlite_backup` and `restore_sqlite_backup`.

## Backup contract

- Uses SQLite's online backup API; it does not copy a live database file or its WAL sidecars directly.
- Publishes a snapshot and adjacent `.metadata.json` sidecar without overwriting either destination.
- Metadata records snapshot ID, UTC timestamp, schema version, SHA-256, artifact manifest, and deployment-supplied retention class.
- Validates SQLite `PRAGMA integrity_check` and the complete migration ID/checksum catalog before publication.
- The current repository has no external artifact store; consequently the default artifact manifest is empty. This implementation does not back up external artifacts.

## Restore contract

- Requires both snapshot and metadata; verifies the snapshot hash, SQLite integrity, schema version, and migration checksums.
- Restores through SQLite's backup API into an isolated staging file, validates it again, then atomically publishes a new destination.
- Refuses to overwrite an existing destination. It does not initialize the restored database or enable application traffic.

## Explicit limitations

This is a database-level backup/restore primitive and a deterministic restore drill, not a complete deployment recovery controller. The repository does not yet implement artifact-store verification, memory deletion tombstone replay, projection rebuild/watermark checks, deployment retention enforcement, or RPO/RTO measurement. Do not treat a successful SQLite restore as proof of those controls or as authorization to expose restored data to application traffic. Those remain deployment/lifecycle validation requirements.
