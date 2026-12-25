# SQLite backup and restore

The persistence package exposes a SQLite-only restore primitive and a deletion-aware restore path.

## Backup contract

- Uses SQLite's online backup API; it does not copy a live database file or its WAL sidecars directly.
- Publishes a snapshot and adjacent `.metadata.json` sidecar without overwriting either destination; both file contents and the containing directory entries are synchronized before success is reported.
- Metadata records snapshot ID, UTC timestamp, schema version, SHA-256, artifact manifest, and deployment-supplied retention class.
- Validates SQLite `PRAGMA integrity_check` and the complete migration ID/checksum catalog before publication.
- The repository now has a local immutable byte adapter, SQLite artifact catalog, and durable backup-set pin tables. This backup implementation remains SQLite-only: its default artifact manifest is empty, it does not copy or verify external artifact bytes, and it does not automatically create or complete backup pins.

## Artifact Store contract

The normative minimum object, reference, deletion, backup-manifest, and restore requirements are specified in [Artifact Store — Minimal Contract](./artifact-store-contract.md). The database now supports durable backup-set pins: `ArtifactBackupPinStore.begin_snapshot` pins the unique objects with active references; `complete_snapshot` retains those pins; `abort_snapshot` or retention-authorized `retire_snapshot` releases purge protection without deleting pin history. A database trigger rejects the transition to `purge_pending` while a pin belongs to a building or complete backup. This lifecycle is not yet integrated into `create_sqlite_backup`; artifact bytes are not yet copied or restored, and the default manifest remains empty.

## Durable memory deletion

- A deployment provisions a `TombstoneJournal` in a persistent directory separate from both the live SQLite database directory and the SQLite backup directory.
- The journal must be explicitly initialized once with `TombstoneJournal.initialize()`. Missing, empty, truncated, malformed, or hash-chain-invalid journals fail closed.
- Each journal record contains the complete immutable tombstone `MemoryRecord`, its stable `memory.tombstoned` event envelope, and the exact Outbox destinations.
- Journal records use monotonically increasing sequence numbers, a previous-record SHA-256 chain, canonical JSON, and `fsync` before the SQLite transaction is allowed to commit. A separately atomically-published head anchor detects clean tail truncation; a crash between journal append and head publication intentionally leaves a fail-closed recovery condition.
- Configure `SQLiteDatabase(..., tombstone_journal=journal)`; perform deletion through `SQLiteUnitOfWork.delete_memory(...)`. The method appends the journal record before writing the tombstone, Event Store event, and Outbox rows in the same SQLite transaction.
- `replay_tombstone_journal(database, journal)` idempotently restores all three database records. The journal is a recovery source, not a replacement for Event Store history or Outbox delivery tracking.
- The journal contains the complete tombstone record, including its evidence references and claim fields. Treat it as sensitive durable data and apply restrictive filesystem permissions and independent backup/replication controls.

## Restore contract

- `restore_sqlite_backup` is deliberately a SQLite-only primitive. It verifies the snapshot hash, SQLite integrity, schema version, and migration checksums, then publishes the database file and synchronizes the destination directory. It does not replay deletions.
- Use `restore_sqlite_backup_with_tombstone_replay` for deletion-aware recovery. It validates the journal before staging, restores into an isolated file, replays tombstones/events/Outbox rows, checkpoints SQLite, and only then atomically publishes the destination.
- If journal verification or replay fails, the deletion-aware restore does not publish the destination.
- Application startup must use the deletion-aware restore path whenever recovering from a SQLite backup. A raw SQLite-only restore is not a ready-to-serve recovery.
- Journal and backup storage must be independently durable. A journal on a different directory of the same disk does not protect against total disk loss.

## Context Graph recovery

A deletion-aware SQLite restore is not yet ready for application traffic. The Context Graph is a derived projection and must be rebuilt from the restored Event Store before serving graph-backed context:

1. Restore with `restore_sqlite_backup_with_tombstone_replay(...)`; do not substitute the SQLite-only restore primitive.
2. Open and initialize the restored database.
3. Supply a deterministic event-to-graph builder to `GraphProjectionRebuilder(restored_database).rebuild(builder, builder_version=...)`. The browser observation mapping is provided by `BrowserObservationProjectionBuilder`; other graph-producing event families must provide their own explicit mappings.
4. Treat rebuild failure, missing event receipts, or projection conflicts as a recovery failure. The active generation changes only after complete event coverage is verified and the new generation is activated transactionally.
5. Only expose the restored database after the required graph builder(s) have completed and deployment-specific checks have passed.

The rebuild API replays the ordered Event Store, verifies live dual-written projection receipts against builder output, records per-event completion receipts and a deterministic digest, and atomically switches the active generation. Previous generations remain available as retired snapshots.

The browser-ingress runtime performs recovery before binding its HTTP server: database initialization first replays the tombstone journal, then `_recover_context_graph_before_serving` checks the active generation's Event Store count, rowid watermark, digest, and event-receipt coverage. A stale or incomplete generation is rebuilt with `BrowserObservationProjectionBuilder`; a failed rebuild prevents ingress startup. The current runtime has one production graph-projection producer (browser observations); if another producer is introduced, its deterministic builder must be included in startup recovery before it can safely write Context Graph records.

The regression suite covers deletion-aware restore followed by graph rebuild and checks that the restored graph node, tombstone, Outbox row, and event receipts are consistent.

## Reproducible recovery validation

The repository-level recovery regression can be run independently of the full suite:

```sh
PYTHONPATH=src python -m unittest discover -s tests -p 'test_tombstone_journal.py' -v
```

In particular, `TombstoneJournalTests.test_restore_rebuilds_graph_from_event_store_after_tombstone_replay` exercises the local recovery sequence: create a SQLite snapshot, commit a deletion after that snapshot, restore with the independently stored tombstone journal, initialize the restored database, rebuild the Context Graph from the Event Store, and verify the resulting graph node, tombstone state, Outbox row, event count, and generation receipts. The test uses isolated temporary directories and does not alter deployment data.

This is a deterministic software regression test, not a production disaster-recovery exercise. Its runtime is not an RTO measurement, and its local temporary storage does not validate cross-device durability, journal replication, backup age, or recovery after loss of a host or storage system. Record production recovery duration and the recoverable event watermark only during a deployment-specific exercise against the actual storage topology and agreed RPO/RTO targets.

## Explicit limitations

This is not a complete deployment recovery controller. General-purpose CLI recovery orchestration for deployments outside the browser-ingress runtime, artifact-store verification and purge, bounded retention enforcement, journal replication policy, and RPO/RTO measurement remain unimplemented. Tombstones immediately deny normal memory reads; this implementation does not claim physical erasure from unexpired immutable backups or from external artifacts. A successful deletion-aware SQLite restore is not proof that projections or artifact cleanup have completed.
