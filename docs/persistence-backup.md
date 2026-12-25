# SQLite backup and restore

The persistence package exposes an artifact-aware isolated restore primitive and a deletion-aware restore path. Both verify and stage required artifact bytes before publishing the database; the latter also replays the independent tombstone journal.

## Backup contract

- Uses SQLite's online backup API; it does not copy a live database file or its WAL sidecars directly.
- Publishes a snapshot and adjacent `.metadata.json` sidecar without overwriting either destination; both file contents and the containing directory entries are synchronized before success is reported.
- Metadata records snapshot ID, UTC timestamp, schema version, SHA-256, artifact manifest, and deployment-supplied retention class.
- Validates SQLite `PRAGMA integrity_check` and the complete migration ID/checksum catalog before publication.
- Backup metadata uses a strict version-1 artifact manifest derived from the exact SQLite snapshot. Each unique live-referenced object records its SHA-256, byte size, media type, original creation time, and retention class. When live artifact references exist, backup requires both an `artifact_source` and an `artifact_backup` adapter; each source object is fully verified before copying and the destination identity is checked.

## Artifact Store contract

The normative minimum object, reference, deletion, backup-manifest, and restore requirements are specified in [Artifact Store — Minimal Contract](./artifact-store-contract.md). `create_sqlite_backup(...)` now creates durable pins before taking the SQLite snapshot, derives and validates the exact manifest from that snapshot, copies all referenced bytes to the backup adapter, publishes the SQLite file and metadata sidecar, and only then marks the pin set complete. While a set is building, database triggers prevent purge and prevent new references to objects not covered by every building pin set. A failed build is marked aborted when no backup set was published; an ambiguous post-publication failure leaves the building pin in place. `reconcile_sqlite_backup_pin_set(...)` can safely complete that set only after it re-verifies the SQLite hash/schema, exact manifest, live pin coverage, and every stored backup object.

## Artifact-aware backup and restore

- Configure `LocalFilesystemArtifactStorage` (or another `ArtifactStorage` implementation) for the live object store and a separate backup object store. Pass them as `artifact_source` and `artifact_backup` to `create_sqlite_backup`.
- If the SQLite snapshot contains any non-revoked artifact reference, omitting either adapter fails closed. The caller cannot supply or override the manifest; it is derived from the immutable SQLite snapshot and sorted by digest.
- The backup is complete only after all required object bytes pass full SHA-256/size verification, are immutably published to the backup store, and the SQLite snapshot plus metadata sidecar are durably published. The metadata sidecar identifies manifest schema version 1.
- The completed backup set retains its object pins for as long as that backup is retained. When retention policy expires and the backup files/objects are retired, call `ArtifactBackupPinStore.retire_snapshot(...)` transactionally. Do not retire pins while the backup remains a supported restore point.
- Restore a version-1 backup by supplying `artifact_backup` and `artifact_target` to `restore_sqlite_backup(...)` or `restore_sqlite_backup_with_tombstone_replay(...)`. The restore validates that the manifest exactly matches the snapshot's live-reference set and that every required digest is covered by its backup pins. It verifies and publishes all required object bytes to the target store before publishing the restored SQLite database.
- Version-0 metadata without a manifest remains accepted only when the snapshot itself has no live artifact references. A legacy manifest cannot prove artifact completeness and is rejected if non-empty or inconsistent with the snapshot.
- A failed restore may leave already-published immutable but unreferenced target objects; it never publishes a database that requires an object that was not verified. Such orphans are safe to reconcile later.
- `reconcile_sqlite_backup_pin_set(...)` is a non-destructive recovery operation for a crash after the backup files were published but before the live pin set was marked complete. It refuses to complete a set if any file, manifest entry, pin, or stored artifact fails verification.
- Physical artifact deletion is performed only by the explicit, bounded `ArtifactPurgeWorker`; it requires deployment-supplied retention periods and an `ArtifactPurgeStorage` adapter. It is not scheduled automatically.
- Artifact-aware restore requires `maintenance_database`: a stable `ArtifactMaintenanceDatabase` file never replaced by restore, plus `maintenance_catalog_database` pointing at the active object catalog. The restore acquires a durable, owner-bound maintenance lock before copying any artifact bytes and holds it through database publication (including tombstone replay). The purge worker holds a write transaction on the stable control DB while committing deletion intent in the catalog DB. Restore acquisition holds that same control DB write transaction while checking for existing `deleting` jobs in the catalog DB.
- Restore refuses to acquire the lock while any purge job is in its durable `deleting` state. If restore acquires first, purge cannot enter `deleting` or unlink bytes until restore releases the lock. Claimed-but-not-deleting jobs are safe: they remain pending while the lock is held.
- The lock has no lease timeout and is never auto-expired. A process crash leaves it held. To recover, inspect `ArtifactMaintenanceLock.current_owner()`, independently establish that the restore process and any deployment-level restore activity have stopped, then call `release_stale(owner_id, operator_confirmed_quiescent=True)`. Never release a lock based only on its age.
- The maintenance control DB must be the same stable file used by every purge worker and restore process for the object store; it must not be the catalog DB or be replaced during restore. `maintenance_catalog_database` must point to the current active catalog. This is an explicit deployment contract; using a different database does not coordinate the two processes. When restoring to an isolated object store with no purge worker, use a separate deployment procedure and do not point an active purge worker at it until validation and cutover are complete.
- For deployments that switch the active database or object-store pointer after validation, keep the gate held across that cutover: enter `with ArtifactMaintenanceLock(maintenance_control_database).held(catalog_database=active_database) as owner_id:`, call the restore API with both `maintenance_database=maintenance_control_database`, `maintenance_catalog_database=active_database`, and `maintenance_owner_id=owner_id`, validate/switch the deployment, then leave the context. The supplied owner is verified but is not released by the restore function. The simpler API form (database supplied without an owner ID) acquires and releases its own lock around restore publication only; it cannot protect a later external cutover.
## Durable memory deletion

- A deployment provisions a `TombstoneJournal` in a persistent directory separate from both the live SQLite database directory and the SQLite backup directory.
- The journal must be explicitly initialized once with `TombstoneJournal.initialize()`. Missing, empty, truncated, malformed, or hash-chain-invalid journals fail closed.
- Each journal record contains the complete immutable tombstone `MemoryRecord`, its stable `memory.tombstoned` event envelope, and the exact Outbox destinations.
- Journal records use monotonically increasing sequence numbers, a previous-record SHA-256 chain, canonical JSON, and `fsync` before the SQLite transaction is allowed to commit. A separately atomically-published head anchor detects clean tail truncation; a crash between journal append and head publication intentionally leaves a fail-closed recovery condition.
- Configure `SQLiteDatabase(..., tombstone_journal=journal)`; perform deletion through `SQLiteUnitOfWork.delete_memory(...)`. The method appends the journal record before writing the tombstone, Event Store event, and Outbox rows in the same SQLite transaction.
- `replay_tombstone_journal(database, journal)` idempotently restores all three database records. The journal is a recovery source, not a replacement for Event Store history or Outbox delivery tracking.
- The journal contains the complete tombstone record, including its evidence references and claim fields. Treat it as sensitive durable data and apply restrictive filesystem permissions and independent backup/replication controls.

## Restore contract

- `restore_sqlite_backup` verifies the snapshot hash, SQLite integrity, schema version, migration checksums, exact artifact manifest, and backup-pin coverage. For a version-1 manifest it verifies and publishes every required artifact to the target store before publishing the database file. It does not replay deletions.
- Use `restore_sqlite_backup_with_tombstone_replay` for deletion-aware recovery. It passes the artifact stores through the same verified staging path, validates the journal, replays tombstones/events/Outbox rows, checkpoints SQLite, and only then atomically publishes the destination.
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

The repository-level recovery regressions can be run independently of the full suite:

```sh
PYTHONPATH=src python -m unittest discover -s tests -p 'test_tombstone_journal.py' -v
PYTHONPATH=src python -m unittest tests.test_backup_restore_recovery_drill -v
```

The dedicated `BackupRestoreRecoveryDrillTests.test_complete_artifact_tombstone_graph_restore_holds_stable_lock_through_validation` test is also an explicit GitHub-hosted CI step. It combines the SQLite snapshot and metadata sidecar, verified artifact byte copy, external journal replay, memory tombstone and artifact-reference revocation, Context Graph rebuild and complete event receipts. The stable maintenance-control lock remains owned through all validation and the simulated active-database cutover, and is released only afterwards. All data and storage paths are synthetic and isolated in a temporary directory.

In particular, `TombstoneJournalTests.test_restore_rebuilds_graph_from_event_store_after_tombstone_replay` exercises the local recovery sequence: create a SQLite snapshot, commit a deletion after that snapshot, restore with the independently stored tombstone journal, initialize the restored database, rebuild the Context Graph from the Event Store, and verify the resulting graph node, tombstone state, Outbox row, event count, and generation receipts. The test uses isolated temporary directories and does not alter deployment data.

This is a deterministic software regression test, not a production disaster-recovery exercise. The CI drill validates the recovery APIs and lock sequencing but does not replace a Compose volume, restart a physical host, retrieve off-host backup media, or perform a live deployment cutover. Its runtime is not an RTO measurement, and its local temporary storage does not validate cross-device durability, journal replication, backup age, or recovery after loss of a host or storage system. Record production recovery duration and the recoverable event watermark only during a deployment-specific exercise against the actual storage topology and agreed RPO/RTO targets.

## Explicit limitations

This is not a complete deployment recovery controller. General-purpose CLI recovery orchestration for deployments outside the browser-ingress runtime, orphan cleanup, automated purge scheduling, journal replication policy, and RPO/RTO measurement remain unimplemented. The on-demand purge worker does not establish physical erasure from unexpired immutable backups. Tombstones immediately deny normal memory reads; this implementation does not claim physical erasure from unexpired immutable backups or from external artifacts. A successful deletion-aware SQLite restore is not proof that projections or artifact cleanup have completed.
