# Local Workspace File Adapter

## Scope

`src/age_new/local_file_adapter.py` implements one bounded Local Runtime capability: verified reads and atomic, no-overwrite file publication beneath a pre-provisioned workspace root. It is not a shell/process executor, general-purpose Local Runtime, OS sandbox, or production authentication service.

## Provisioning and trust boundary

- The root must be an absolute, pre-existing real directory (not a symlink), owned by the service UID, and not group/world writable.
- Parent directories traversed beneath the root must also be owned by the service UID and not group/world writable. The adapter does not create directories.
- The caller must supply a trusted `before_publish` or `before_read` callback. Missing callbacks are rejected. The callback must revalidate the exact PolicyRuntime decision. Every write must supply a trusted `publication_guard` context-manager factory. A caller without a lease may use an explicit no-op guard only when its authorization model does not rely on Task/resource leases; a callback by itself is never a fencing guarantee.
- Run the service under a dedicated OS identity and restrict mounted workspace roots at the container/host boundary. This adapter does not isolate processes or defend against a hostile process running as the same UID.

## Write contract

1. Accept only a relative POSIX path with no absolute prefix, empty/dot/parent component, backslash, control character, or overlong component. `write_request_sha256(...)` computes a domain-separated, length-framed SHA-256 over both the normalized relative path and payload; callers must use this exact digest for PolicyRuntime and OperationIntent.
2. Run the policy/lease callback before inspecting the target.
3. Open every parent component relative to a pinned directory descriptor with `O_DIRECTORY|O_NOFOLLOW`; reject symlink/non-directory traversal.
4. Reject existing targets that are symlinks, non-regular files, hard-linked files, or contain bytes different from the requested payload. An existing regular file with identical bytes is an idempotent success and is not overwritten.
5. Enter `publication_guard` and revalidate policy before checking for an idempotent existing result. The trusted guard for a lease-authorized write must acquire the same authoritative write-serialization boundary used by every lease revoke/expire/release/reassignment path and validate Task/resource lease IDs plus fencing tokens after acquiring that boundary.
6. If no identical target exists, stage the payload in a mode-0600, same-directory temporary file, enforce `max_file_bytes`, and `fsync` it.
7. Re-enter `publication_guard`, revalidate the exact PolicyRuntime decision, publish with an atomic same-directory hard link, remove the temporary name, and `fsync` the parent directory before releasing the guard. For lease-authorized writes, hold the same SQLite writer lock through these steps. The callback-only `before_publish` path does not close the TOCTOU race and is not target-side fencing. The adapter never overwrites an existing target.
8. `FileWriteResult` returns both the content digest and the canonical action/request digest.

## Read contract

`read_verified(...)` requires both a trusted policy callback and a lease-fencing `read_guard`. The guard must hold the authoritative Task/resource lease transaction across policy revalidation and the complete file read; a callback alone does not close the revocation/read TOCTOU window. It opens the target without following symlinks, rejects hard links/non-regular files, enforces the configured size limit, and returns bytes only when their SHA-256 matches the caller's expected digest. Low-level callers without a lease authorization model may use a no-op guard only when no lease-backed authorization is being asserted.

## Failure and reconciliation

The filesystem and SQLite operation journal do not share a transaction. If publication succeeds but directory `fsync` or acknowledgement fails, the caller must treat the operation outcome as unknown and reconcile the exact path/content digest through the adapter before any retry. Never blindly repeat a write with a new idempotency key. Temporary files are cleaned on ordinary pre-publication failures; crash recovery may still require bounded cleanup of adapter-owned temporary names, which is not yet implemented.

## Deliberate limitations

- File write and verified read only; no delete, rename, directory creation, process execution, shell, network, or arbitrary device access.
- No cross-process idempotency store; the durable operation journal remains authoritative for logical idempotency.
- No automatic orphan/temp-file cleanup or disk quota management beyond the per-file size bound.
- The SQLite-backed `ResourceLeaseManager.publication_guard` uses `BEGIN IMMEDIATE` on the same database file as Task/resource lease mutations. This serializes publication against revocation for processes sharing that local SQLite database; it is not a distributed lock and does not establish multi-host or network-filesystem safety. Keep the guarded section bounded to the local filesystem publication and durability steps.
- Linux GitHub-hosted CI validates the descriptor, hard-link behavior, stale-lease rejection, and publication/revocation ordering. Other operating systems, filesystems, and multi-host deployments are not claimed as supported.
- The Task vertical slice uses a synthetic trusted principal and isolated temporary workspace. Production principal/approval provisioning and deployment mount policy remain separate gates.
