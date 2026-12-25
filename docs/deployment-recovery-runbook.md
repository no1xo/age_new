# Deployment and disaster-recovery runbook

## Status and scope

The supported first deployment target is a single Linux host using Docker Engine and Docker Compose v2. See the [Docker Compose deployment guide](./docker-compose.md) for image build, loopback networking, named-volume layout, and first startup. This runbook covers the operator-controlled provisioning, backup, restore, and cutover procedures; it does not provide an automated recovery controller.

The current standalone runtime is the browser-observation ingress. It binds to loopback only and accepts sanitized observations; it is not a general remote API or a browser-action executor.

Physical artifact purge is on-demand only. Do not add a scheduler or invoke purge as part of startup or recovery.

## Durable storage layout

Provision existing, writable directories before starting the process. Keep these data classes independently durable:

| Data | Requirement |
| --- | --- |
| Active SQLite database | File-backed; persistent; backed up with the SQLite online-backup API |
| Tombstone journal and head anchor | Persistent; initialized once; directory separate from the active DB and backup directories; independently backed up/replicated |
| SQLite backup and metadata sidecar | Durable backup location; preserve both snapshot and matching `.metadata.json` |
| Artifact object store | Durable live object root; preserve exact immutable bytes |
| Artifact backup object store | Separate from the live object root; preserve every object referenced by retained backup manifests |
| Artifact maintenance control DB | Dedicated stable file; shared by every restore coordinator and purge worker for that object store; never replaced by catalog restore |
| Application secrets | Supplied by the deployment secret mechanism; never committed or logged |

Use restrictive filesystem permissions for the database, journal, head anchor, backup stores, object stores, and secret files. The journal contains complete tombstone records and must be treated as sensitive durable data.

The maintenance control DB is a coordination primitive, not an ordinary application backup. Do not roll it back to an old snapshot while any process may still be using it. If it is lost or corrupt, stop every process that can restore or purge, independently establish quiescence, preserve the failed file for investigation, and provision a new control DB before restarting any such process. Every worker and restore coordinator must then use that exact same new file.

The current SQLite/WAL implementation is intended for a single-host local durable filesystem. Multi-host coordination and arbitrary network-filesystem locking semantics are not validated; do not treat a shared path on an unspecified network filesystem as a distributed lock.

## First-time provisioning

For the Docker Compose target, create the six named volumes by running the documented Compose bootstrap flow in [docs/docker-compose.md](./docker-compose.md). The container image prepares the mount-point ownership for its non-root runtime user. The active DB, journal, backup, live-object, artifact-backup, and maintenance-control paths remain separate volumes.

For a non-containerized operator-managed installation, create the active database, journal, backup, live-object, artifact-backup, and maintenance-control parent directories as follows:
2. Provision the Workspace and record its exact ID.
3. Install the browser extension and record its exact 32-character extension ID.
4. Generate a high-entropy pairing token (at least 32 characters). Keep it in the deployment secret store.
5. Initialize the tombstone journal exactly once in a controlled bootstrap step, after its parent directory exists:

   ```python
   from age_new.persistence import TombstoneJournal

   TombstoneJournal("/durable/age-new-journal/tombstones.jsonl").initialize()
   ```

   Never initialize the journal as a normal service-start action. If either the journal or its head anchor is unexpectedly missing, do not create a replacement empty journal; startup must fail closed.
6. Provision the stable artifact maintenance control database using the persistence API:

   ```python
   from age_new.persistence import ArtifactMaintenanceDatabase

   maintenance_db = ArtifactMaintenanceDatabase(
       "/durable/age-new-control/maintenance.sqlite3"
   )
   ```

   Its parent directory must already exist. Configure every `ArtifactPurgeWorker` and restore coordinator for this object store to use this same file. Keep it outside any directory or volume replaced by a database restore.
7. Initialize the active application database with the journal attached:

   ```python
   from age_new.persistence import SQLiteDatabase, TombstoneJournal

   journal = TombstoneJournal("/durable/age-new-journal/tombstones.jsonl")
   database = SQLiteDatabase(
       "/durable/age-new-data/age-new.sqlite3",
       tombstone_journal=journal,
   )
   database.initialize()
   ```

   Initialization applies and verifies migrations, then replays the journal. Do not proceed if migration validation or journal replay fails.

## Browser ingress configuration

The implemented standalone entry point reads these environment variables:

| Variable | Required | Meaning |
| --- | --- | --- |
| `AGE_NEW_DB_PATH` | Yes | Active file-backed SQLite database |
| `AGE_NEW_TOMBSTONE_JOURNAL_PATH` | Yes | Pre-provisioned tombstone journal |
| `AGE_NEW_EXTENSION_ID` | Yes | Exact 32-character Chrome extension ID |
| `AGE_NEW_BROWSER_BRIDGE_TOKEN` | Yes | Pairing secret, at least 32 characters |
| `AGE_NEW_WORKSPACE_ID` | Yes | Existing, explicitly provisioned Workspace ID |
| `AGE_NEW_BROWSER_BRIDGE_PORT` | No | Integer port; default `8766` |

Start from the repository root with the project installed or with the source path configured:

```sh
PYTHONPATH=src python -m age_new.browser_ingress
```

Startup order is enforced by the runtime:

1. Construct the database with the configured journal.
2. Initialize the database and replay tombstones.
3. Verify the active Context Graph generation; rebuild from the Event Store if stale.
4. Bind the loopback HTTP server only after recovery succeeds.

A missing or invalid required setting, journal-integrity error, migration error, or graph-rebuild failure must prevent startup. The service binds to `127.0.0.1`; it does not provide a remote bind-address setting. Keep credentials out of shell history, process arguments, source control, and logs.

The artifact maintenance control DB is not currently an environment variable consumed by `browser_ingress`. It is passed explicitly to artifact restore and purge components. Do not invent an `AGE_NEW_*` setting and assume the runtime reads it.

## Routine backup

Use `create_sqlite_backup(...)` rather than copying a live SQLite database file or its WAL sidecars. For databases with live artifact references, provide both the live `artifact_source` and separate `artifact_backup` adapters. Preserve the generated snapshot and its adjacent metadata sidecar as a matched pair.

Keep the tombstone journal and its head anchor independently durable and independently backed up. A second directory on the same disk is not protection against loss of that disk. Keep artifact backup objects for at least as long as the corresponding SQLite backup remains a supported restore point; do not retire its backup pins while that restore point is retained.

Record, outside the database being backed up:
- snapshot identifier and timestamp;
- snapshot and metadata-sidecar locations;
- journal backup identity and verification result;
- artifact-backup location and manifest identity;
- application build/commit and schema migration version;
- the actual recovery test date and measured duration.

Do not describe a backup as recoverable until the matching journal and all required artifact bytes have been independently verified.

## Disaster recovery and database cutover

Perform recovery under a maintenance window. The following is an operator-controlled sequence, not an automated controller.

### 1. Quiesce writers and purge

- Stop ingress and every other process that can write to the active database.
- Stop every purge worker for the target object store. Confirm no worker can restart during recovery.
- Preserve the failed database and relevant logs for investigation; do not overwrite the only copy.
- Confirm that the selected SQLite snapshot, metadata sidecar, tombstone journal plus head anchor, artifact backup store, and target object store are available.
- Verify that the stable maintenance control DB is the same file configured for every worker and restore process.

### 2. Acquire the stable maintenance gate

Open the current active catalog database and acquire the gate before restoring or changing the active database/object-store pointer:

```python
from age_new.persistence import (
    ArtifactMaintenanceDatabase,
    ArtifactMaintenanceLock,
    SQLiteDatabase,
)

control_db = ArtifactMaintenanceDatabase(
    "/durable/age-new-control/maintenance.sqlite3"
)
active_database = SQLiteDatabase("/durable/age-new-data/age-new.sqlite3")
active_database.initialize()

lock = ArtifactMaintenanceLock(control_db)
owner_id = lock.acquire(catalog_database=active_database)
```

Acquisition fails if a purge job is already in durable `deleting` state or another owner holds the gate. Do not bypass either condition. If acquisition fails, investigate the existing purge/restore operation and follow its recovery procedure.

### 3. Restore with tombstone replay

Use `restore_sqlite_backup_with_tombstone_replay(...)`, not the SQLite-only restore function. Supply the matching journal, artifact backup and target adapters, the stable control DB, the current active catalog DB, and the acquired owner ID. The owner ID keeps the durable gate held; the restore function does not release a caller-owned lock.

The restore validates the snapshot, migration catalog, artifact manifest and pins; verifies and stages required artifact bytes; replays the independently stored tombstones, events, and Outbox destinations; checkpoints the restored database; and publishes the destination only after those steps succeed.

Example call shape (the artifact adapters must be the configured, verified adapters for this deployment):

```python
from age_new.persistence import restore_sqlite_backup_with_tombstone_replay

restore_sqlite_backup_with_tombstone_replay(
    backup_path,
    "/durable/age-new-restore/age-new-restored.sqlite3",
    tombstone_journal=journal,
    artifact_backup=artifact_backup,
    artifact_target=artifact_target,
    maintenance_database=control_db,
    maintenance_catalog_database=active_database,
    maintenance_owner_id=owner_id,
)
```

For a backup with no live artifact references, the artifact adapters may be omitted; keep the maintenance control/catalog pair and owner ID when the deployment gate must span cutover.

Use a new, empty destination path in an already provisioned directory. Do not point a purge worker at the staged or restored catalog during this operation.

### 4. Rebuild and validate before cutover

Open and initialize the restored database with the same verified tombstone journal. Then rebuild the Context Graph using the deterministic builder currently registered by browser-ingress:

```python
from age_new.browser_ingress import BrowserObservationProjectionBuilder
from age_new.persistence import GraphProjectionRebuilder, SQLiteDatabase

restored_database = SQLiteDatabase(
    "/durable/age-new-restore/age-new-restored.sqlite3",
    tombstone_journal=journal,
)
restored_database.initialize()
GraphProjectionRebuilder(restored_database).rebuild(
    BrowserObservationProjectionBuilder(),
    builder_version=2,
)
```

The builder version above is the current browser-ingress mapping version. If the application build changes that mapping, use the version and builder belonging to the exact deployed build. Do not guess a version or substitute a different builder.

Treat any SQLite integrity, migration, journal, artifact, replay, projection-receipt, digest, or activation error as a failed recovery. Do not switch traffic. The previous active Context Graph generation remains authoritative unless a complete rebuild activates successfully.

Before cutover, verify the restored database and its Event Store/Outbox state, confirm that the journal is valid, confirm all referenced artifacts are present and hash/size verified, and complete deployment-specific application checks.

### 5. Cut over while the gate remains held

Keep the same owner and control DB gate held while changing the deployment's active database and object-store pointers and while validating the new active target. Ensure all future purge workers and restore processes are configured with the same stable control DB file and the new active catalog.

Only after cutover validation succeeds should the owner release the gate:

```python
lock.release(owner_id)
```

If the process crashes or cutover is interrupted, the lock remains held. Do not release it based on age. Independently prove that the restore process, purge workers, and deployment-level cutover activity are stopped before using `release_stale(owner_id, operator_confirmed_quiescent=True)`.

Start ingress only after the restored database has passed the preceding checks. Its own startup path will replay the journal and verify/rebuild the browser Context Graph again before binding the loopback server.

## Failure handling

| Condition | Required response |
| --- | --- |
| Journal or head anchor missing/invalid | Keep service stopped. Recover the exact journal and head anchor from an independently verified copy; never initialize an empty replacement over the failure. |
| Migration/checksum mismatch | Keep service stopped. Use a compatible application build or a verified migration path; do not edit migration history manually. |
| Graph rebuild fails or receipts conflict | Do not cut over. Preserve the candidate and logs; correct the underlying event/builder incompatibility, then rerun deterministic rebuild. |
| Artifact manifest, pin, hash, or size verification fails | Do not publish or serve the restored database. Recover valid backup objects and retry. |
| Maintenance lock is held | Identify the owner and independently establish process/deployment quiescence. Never unlock by timeout or age. |
| Purge job is `deleting` | Restore acquisition must fail. Let the in-progress deletion reach a verified terminal state or complete its explicit crash recovery before retrying restore. |
| Maintenance control DB lost/corrupt | Stop every purge/restore process. Preserve the failed control file. Provision a new stable file only after independently establishing quiescence, then configure every participant to use it before restart. |

Never run `ArtifactPurgeWorker.run_once()` as part of startup, backup, restore, or routine health checks. It performs irreversible physical deletion after durable intent. Purge remains a separately approved, bounded maintenance operation.

## Current limitations and acceptance boundary

- Docker Compose deployment is implemented for a single Linux host. No Kubernetes/systemd manifests, generic recovery CLI/controller, or automated cutover orchestration are implemented.
- The browser-ingress startup recovery is implemented; general deployment recovery outside that runtime remains operator-orchestrated.
- The artifact maintenance gate coordinates participants only when they use the same stable control DB on a filesystem with the required SQLite locking semantics. Multi-host/distributed coordination is not validated.
- No production RPO/RTO is claimed. Measure recovery duration and recovered Event Store watermark during an exercise against the actual deployment storage topology.
- This runbook does not authorize automated purge scheduling, physical erasure from retained immutable backups, or new deployment platforms.
