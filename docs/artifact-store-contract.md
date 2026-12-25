# Artifact Store — Minimal Contract

> **Status:** The immutable local-filesystem byte adapter and transactional SQLite object/reference catalog are implemented. The adapter requires an explicit absolute storage root and positive max-bytes limit. Catalog writes are exposed through `SQLiteUnitOfWork.artifacts` and must be paired manually with the owning domain write in the same unit of work. Callers must authorize an owner reference before reading bytes. Event payload references using the canonical `sha256:` scheme are automatically cataloged by the SQLite unit-of-work event append path. Memory deletion and tombstone replay revoke all catalog references owned by that memory identity in the same SQLite transaction. Checkpoint artifact references and operation result references using canonical `sha256:` URIs are automatically cataloged in the same unit-of-work transaction as their owner updates. Legacy/non-SHA256 references remain opaque and are not cataloged. A minimal `ArtifactReadService` now enforces exact non-global `ScopeRef` equality before verified reads and returns the same denial for missing, revoked, and out-of-scope references; global reads remain denied. Full trusted-principal integration, role/ownership policy, scope inheritance, and the broader Policy Runtime remain unimplemented. Durable SQLite backup-set pins and artifact-aware backup/restore are implemented. `create_sqlite_backup` creates pins before the SQLite snapshot, derives a strict version-1 manifest from the snapshot's non-revoked references, verifies and copies every referenced object to the backup adapter, durably publishes the SQLite snapshot and sidecar, then completes the pin set. Restore validates the exact manifest/reference-set match and pin coverage, verifies/publishes artifact bytes to the target store, and only then publishes SQLite. Building/complete pins block purge; a trigger also blocks new references to objects not pinned by every building backup. A read-only `ArtifactRetentionEvaluator` now computes retention eligibility using explicitly supplied retention-class durations, current time, active-reference counts, and active backup-pin counts. Missing policy classes fail closed. A bounded `ArtifactPurgeWorker` now claims expired, unreferenced, unpinned objects in a SQLite write transaction, records durable purge jobs, verifies bytes, and performs integrity-checked deletion through the explicit `ArtifactPurgeStorage` contract. Job states (`claimed` → `deleting` → `completed`) distinguish missing-before-delete from a crash after unlink; retries are idempotent. The worker requires explicit retention periods and a bounded batch size. It is an on-demand primitive, not a scheduler; deployment must quiesce purge during restore into the same object store. Orphan cleanup and automated retention scheduling remain unimplemented. A non-destructive `reconcile_sqlite_backup_pin_set` path verifies a published backup's SQLite snapshot, manifest, pin coverage, and stored artifact bytes before completing a pin set left in `building` after an ambiguous post-publication failure.
>
> **Authority:** This document refines the frozen requirements in [ARCHITECTURE.md](../ARCHITECTURE.md), especially the Persistence Layer, Event Store, Task Runtime, deletion, backup, and recovery contracts. It does not authorize new product scope.

## 1. Purpose and non-goals

The Artifact Store owns immutable binary/object bytes that are too large or unsuitable for embedding in SQLite rows or Event payloads. SQLite remains the owner of domain records, event history, artifact metadata, and artifact-reference lifecycle. The object backend stores bytes; it is not a second domain database.

The implementation must expose a provider-neutral storage contract; a local filesystem adapter is a permissible first implementation. This document does not select a cloud vendor, introduce a network service, or require a new dependency.

Non-goals:
- Mutable object versions, collaborative editing, or general file-management APIs.
- Search, indexing, embeddings, content transformation, or media processing.
- A distributed object-store cluster, replication protocol, or new observability platform.
- Immediate physical erasure from immutable backups. Backup retention and any stricter erasure requirement remain deployment policy.
- Treating a SHA-256 digest as proof of origin, authorization, authenticity, or safety.

## 2. Identity and immutable object contract

The canonical object identity is the SHA-256 digest of the exact raw byte sequence:
- `sha256` is exactly 64 lowercase hexadecimal characters.
- The canonical reference syntax is `sha256:<sha256>`; it contains no path, filename, backend name, or user-controlled component.
- Hashing is over stored bytes, not decoded text, normalized media, or a claimed MIME representation.
- `byte_size` is the exact number of stored bytes and must be checked while streaming.
- `media_type` is descriptive metadata supplied or detected at ingress. It is untrusted and must never be used as an authorization or safe-rendering decision.
- `created_at` is the first successful catalog registration time in UTC.
- `retention_class` is a deployment-configured policy label, not an arbitrary caller-selected duration.

The backend key is deterministically derived from the digest, for example `sha256/ab/cd/<full-digest>`. Callers cannot provide backend paths. The adapter must enforce that resolved paths remain inside its configured root and must reject symlinks or path traversal that escape that root.

Objects are immutable. A write must never replace bytes at an existing digest key. If the key already exists, the adapter must verify its bytes and size before treating the operation as an idempotent success. A mismatch is an integrity failure and must fail closed. If catalog metadata remains in `purged` state but a new authorized upload of the same digest arrives, the adapter may re-publish the exact bytes and transition the object back to `available` only after durable publication and verification. Previously revoked references remain revoked; re-upload never restores an old owner's access.

### Write protocol

1. Stream bytes into a unique temporary object in the target filesystem; enforce configured size limits and compute SHA-256 during the stream.
2. Flush and fsync the temporary file.
3. Publish with a no-overwrite atomic primitive on the same filesystem. If another writer won the same digest race, verify the already-published object instead of replacing it.
4. Synchronize the containing directory where the backend supports durable directory fsync.
5. In a SQLite transaction, register or verify the object metadata and create the requested owner/reference records.
6. Return the canonical `sha256:<digest>` reference only after the catalog transaction commits.

The object is written before its SQLite reference because the filesystem and SQLite do not share an atomic transaction. A crash between steps 3 and 5 can leave an unreferenced object; that is a recoverable orphan. The inverse state—a committed live reference to an object that was not durably published—must not be produced by the write path.

A retry for identical bytes is idempotent. A retry with different bytes cannot overwrite the original object because the digest differs.

## 3. Catalog and reference lifecycle

The SQLite catalog is authoritative for object metadata and references. The minimum logical records are:

### Artifact object
- `sha256` — primary immutable identity.
- `byte_size` — non-negative exact byte count.
- `media_type` — bounded descriptive value.
- `created_at` — UTC timestamp.
- `retention_class` — configured policy identifier.
- `state` — at least `available`, `purge_pending`, or `purged`.

### Artifact reference
- `reference_id` — stable reference identity.
- `sha256` — referenced object identity.
- `owner_type` and `owner_id` — an allowlisted canonical owner type and its existing domain identity.
- `purpose` — bounded, registered semantic role such as event payload, checkpoint, evidence, or task result.
- `scope` — the existing workspace/task/agent scope needed for authorization.
- `created_at` — UTC timestamp.
- `revoked_at` — nullable UTC timestamp; revocation preserves minimal provenance without granting read access.

Reference creation and the owning domain write must commit in the same SQLite transaction. The owner record's `payload_ref` or artifact-reference field must agree with the catalog reference. No reference may be created to an unknown, purged, or purge-pending object.

A content hash is not a permission. Every read must authorize the requesting principal against the reference owner and scope before opening the object. The implementation must not expose cross-scope object-existence oracles through error differences. Knowing or guessing a digest never grants access.

Every read verifies the bytes against the requested digest and catalogued size before returning content to a consumer. Verification may be streamed, but unverified bytes must not be exposed as a successful read. Missing objects, size mismatches, digest mismatches, malformed references, and catalog inconsistencies are explicit integrity errors—not empty content or success-shaped fallbacks.

## 3.1 Implemented minimum read gate

The current `ArtifactReadService` is the required application-facing path for scoped reads. It authorizes exact, non-global scope equality before opening storage, denies missing/revoked/out-of-scope references with the same error, then delegates to the adapter's full-byte size and SHA-256 verification. Global references are denied until a trusted system-principal policy exists.

The `principal_scope` argument must be derived from authenticated server-side context. It must never be accepted directly from a user-controlled request field. Exact scope equality is a least-privilege baseline, not a complete RBAC/ABAC system: workspace-to-task inheritance, role membership, ownership delegation, and Policy Runtime integration are deliberately not inferred here.

## 4. Deletion and garbage collection

Logical revocation precedes physical deletion:
1. The owning domain's authorized deletion/tombstone transaction revokes all references owned by the deleted record/version. For memory deletion, tombstone replay must perform the same reference revocation before the restored database is made available.
2. Normal reads deny revoked references immediately, independent of whether object bytes have been purged.
3. An object is eligible for purge only when it has no active references, its retention requirements have expired, and no backup/restore operation or retained backup set still requires it.
4. Garbage collection atomically changes an eligible object from `available` to `purge_pending` only after a fresh reference/retention check. New references to `purge_pending` objects are rejected.
5. Physical deletion is idempotent. After deletion, the catalog records `purged` state and retains only the minimum non-content metadata required for integrity and lifecycle accounting.

Reference counts, if introduced as a performance aid, are not authoritative. Purge decisions must be based on a transactionally consistent reference check. The transition to `purge_pending` must serialize against reference creation so that a new reference cannot race with deletion.

### Implemented purge worker protocol

- `ArtifactPurgeWorker.run_once(now=..., max_objects=...)` is explicitly invoked by deployment orchestration. The worker requires an explicit retention-class-to-duration mapping; no default retention period or background scheduler is supplied.
- In one `BEGIN IMMEDIATE` transaction, the worker evaluates current catalog metadata, changes eligible objects from `available` to `purge_pending`, and inserts an immutable purge-job history row. SQLite triggers and writer serialization prevent reference creation, backup pin creation, or retained backup pinning from racing past this claim.
- Before deletion intent is recorded, the worker fully verifies the object bytes. Missing or corrupt bytes at this stage leave the job `claimed` and the object `purge_pending`; the worker never converts an unexpected missing object into success.
- The worker then commits `claimed` → `deleting` with a durable timestamp before calling `delete_verified`. The local adapter independently re-hashes and size-checks the bytes, checks the file identity, unlinks without following symlinks, and fsyncs the containing directory.
- Only after deletion succeeds (or the object is already absent after durable deletion intent) does a single SQLite transaction change the catalog to `purged` and the job to `completed`. A crash after unlink but before this commit is safely retried. A crash before deletion intent does not receive the missing-file exception.
- Purge-job history is append-only and supports multiple verified re-upload/purge cycles for the same digest. Jobs left `claimed` or `deleting` are retried; `purge_pending` rows without a durable job are reported and never deleted.
- The worker is not a scheduler and does not perform orphan cleanup. Deployment orchestration must prevent concurrent restore into the same active object store while purge runs; restore should stage to an isolated target store and switch only after validation, or the purge worker must be quiesced for the restore window.

Orphan cleanup is separate from referenced-object purge. It must use a conservative minimum age, verify the absence of catalog references, account for in-flight writes/backups, and re-check immediately before deletion. Unknown or inconsistent catalog state means retain and alert, not delete.

The `ArtifactRetentionEvaluator` remains a read-only decision component. The purge worker supplies explicit retention-class durations and a timezone-aware evaluation time, then performs the state transition and deletion protocol separately. Missing class policies remain ineligible. The worker only deletes objects whose fresh transactional evaluation has no active references, no retained backup pins, and an elapsed retention period. A purge-pending object cannot receive new references or backup pins.

Tombstones and revoked-reference metadata must remain available for at least as long as any backup containing the corresponding live reference can be restored. Physical deletion from immutable backup media is governed by the deployment's finite backup-retention and erasure policy; a tombstone alone is not proof that historical backup bytes were erased.

## 5. Backup manifest contract

`create_sqlite_backup` now derives the version-1 `artifact_manifest` from the exact SQLite snapshot and rejects caller-supplied entries. Active references require both source and backup `ArtifactStorage` adapters. All referenced bytes are fully verified before immutable publication to the backup store. The SQLite snapshot and metadata sidecar are published before the backup pin set transitions to complete. An ambiguous failure after publication leaves a conservative building pin rather than releasing required objects.

The implemented backup path derives the manifest from the exact SQLite snapshot being backed up—not from a later live-database query. It contains every unique object referenced by a non-revoked reference in that snapshot. Each entry includes:
- canonical `sha256` and `byte_size`;
- `media_type`;
- original `created_at`;
- `retention_class`.

The manifest must be deterministically sorted by digest and validated against a versioned, strict schema. It must not contain credentials, arbitrary filesystem paths, or object bytes. A snapshot with a missing or unverifiable referenced object is not a successful complete backup.

Backup creation calls `ArtifactBackupPinStore.begin_snapshot` in a committed SQLite write transaction before capturing the snapshot or copying bytes. The pin transaction serializes with purge transitions; the database trigger blocks `purge_pending` for objects pinned by a `building` or `complete` backup set. While any set is `building`, another trigger rejects new references to objects not pinned by every building set, preventing an unpinned object from entering the snapshot after the pin set was established. The backup transitions to `complete` only after every component is durably published, or to `aborted` when a failed build has not published the backup set. A completed set retains pins until retention policy explicitly retires it. A completed backup set consists of the SQLite snapshot, its validated metadata/manifest, and every manifest object, all durably published. The set is not declared successful until each component is verified.

The manifest's hashes detect accidental or malicious byte changes relative to the manifest; they do not authenticate the manifest itself. If backup authenticity against an attacker able to replace both data and metadata is required, that needs a separately approved signing/key-management design.

## 6. Restore and startup ordering

Restore must stage all components in isolation:
1. Validate backup metadata, SQLite hash, SQLite integrity, schema version, and migration checksums.
2. Validate the manifest schema and ensure its digest set exactly matches the non-revoked artifact references in the restored SQLite snapshot.
3. Stage every referenced object, verify exact size and SHA-256, and publish it immutably to the target artifact backend. A missing, extra, or invalid required object blocks recovery.
4. Replay the independent tombstone journal and propagate tombstones to artifact-reference revocations. Reconcile deletion state before any read/write traffic is enabled.
5. Rebuild derived projections, including Context Graph, from canonical records/events and verified artifact references as required by the existing recovery contract.
6. Run the deployment's recovery checks and only then enable application traffic.

The database must never be exposed to normal traffic while any live reference resolves to a missing or unverified object. Publishing objects before the database is safe: an interrupted restore can leave unreferenced objects for later reconciliation. Publishing a database that refers to objects not yet verified is unsafe.

`restore_sqlite_backup` and `restore_sqlite_backup_with_tombstone_replay` accept the backup and target artifact stores. For version-1 manifests they validate the exact snapshot reference set and backup-pin coverage, then verify and publish every required object before publishing the restored database. The tombstone-aware path preserves this ordering before replaying deletion records and publishing the final staged database.

## 7. Required invariants and failure behavior

- No mutable overwrite at a content-addressed key.
- No committed live reference before durable object publication.
- No read without reference-level authorization and byte-integrity verification.
- No purge while an active reference, retention obligation, backup pin, or restore operation exists.
- No backup success with an incomplete artifact manifest or missing object.
- No application startup with unresolved live artifact references.
- No silent fallback on missing/corrupt content; fail closed and preserve diagnostic metadata without logging content or secrets.
- All multi-step write, backup, restore, and purge operations must be idempotent or have explicit reconciliation state for ambiguous outcomes.
- Object bytes and catalog metadata are not assumed to share a transaction; recovery must tolerate orphan objects and must prevent dangling live references.

## 8. Acceptance criteria for a future implementation

The full Artifact Store acceptance criteria remain open until deterministic tests prove:
1. Identical writes deduplicate without overwriting; concurrent same-digest writes converge safely, including a verified re-upload after purge.
2. Traversal, symlink escape, oversized input, malformed digest, and invalid metadata are rejected.
3. A crash/failure between object publication and SQLite commit leaves only a recoverable orphan.
4. A committed reference always resolves to bytes with matching digest and size; missing/corrupt bytes fail closed.
5. Cross-scope reads are denied even when the caller knows the digest.
6. Reference revocation blocks reads immediately; purge cannot race with reference creation.
7. Restore and physical purge serialize through a durable, non-expiring maintenance lock in a separate stable control SQLite database that is never replaced with the artifact catalog; restore cannot acquire while a purge is deleting, and purge cannot start deletion while restore owns the lock.
8. Orphan cleanup and purge are idempotent and retain objects when state is ambiguous.
9. Backup manifest is derived from its own SQLite snapshot, protects objects against concurrent purge and unpinned reference insertion, and fails if any required object is absent.
10. Restore verifies and stages all required objects before database availability; tombstone replay revokes references before startup.
11. Restart/retry tests cover interrupted write, backup, restore, and purge workflows.

Large-scale endurance, cross-device disaster-recovery drills, and deployment RPO/RTO measurements remain final validation activities; unit tests do not establish those operational guarantees.

## 9. Deliberately unresolved deployment parameters

These are not global architectural constants and must be selected for a concrete deployment before enabling the relevant capability:
- storage root/backend and filesystem durability guarantees;
- maximum object size and streaming limits;
- allowed media types and safe downstream rendering policy;
- encryption-at-rest and key lifecycle requirements;
- retention classes, backup retention horizon, and maximum deletion-propagation delay;
- backup pin/lease duration and interrupted-backup reconciliation policy;
- physical deletion or cryptographic-erasure requirements.

Do not invent defaults for these parameters in Core. The first implementation should require explicit validated configuration where a value affects security, retention, or recoverability.
