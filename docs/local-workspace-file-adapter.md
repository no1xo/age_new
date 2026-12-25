# Local Workspace File Adapter

## Scope

`src/age_new/local_file_adapter.py` implements one bounded Local Runtime capability: verified reads and atomic, no-overwrite file publication beneath a pre-provisioned workspace root. It is not a shell/process executor, general-purpose Local Runtime, OS sandbox, or production authentication service.

## Provisioning and trust boundary

- The root must be an absolute, pre-existing real directory (not a symlink), owned by the service UID, and not group/world writable.
- Parent directories traversed beneath the root must also be owned by the service UID and not group/world writable. The adapter does not create directories.
- The caller must supply a trusted `before_publish` or `before_read` callback. Missing callbacks are rejected. The callback must re-read authoritative Task/resource lease state and revalidate the exact PolicyRuntime decision.
- Run the service under a dedicated OS identity and restrict mounted workspace roots at the container/host boundary. This adapter does not isolate processes or defend against a hostile process running as the same UID.

## Write contract

1. Accept only a relative POSIX path with no absolute prefix, empty/dot/parent component, backslash, control character, or overlong component. `write_request_sha256(...)` computes a domain-separated, length-framed SHA-256 over both the normalized relative path and payload; callers must use this exact digest for PolicyRuntime and OperationIntent.
2. Run the policy/lease callback before inspecting the target.
3. Open every parent component relative to a pinned directory descriptor with `O_DIRECTORY|O_NOFOLLOW`; reject symlink/non-directory traversal.
4. Reject existing targets that are symlinks, non-regular files, hard-linked files, or contain bytes different from the requested payload. An existing regular file with identical bytes is an idempotent success and is not overwritten.
5. Stage the payload in a mode-0600, same-directory temporary file, enforce `max_file_bytes`, and `fsync` it.
6. Re-run policy/lease validation immediately before publishing with an atomic same-directory hard link. This provides no-replace semantics; the adapter never overwrites an existing target.
7. Remove the temporary name and `fsync` the parent directory. `FileWriteResult` returns both the content digest and the canonical action/request digest.

## Read contract

`read_verified(...)` requires a trusted policy callback, opens the target without following symlinks, rejects hard links/non-regular files, enforces the configured size limit, and returns bytes only when their SHA-256 matches the caller's expected digest.

## Failure and reconciliation

The filesystem and SQLite operation journal do not share a transaction. If publication succeeds but directory `fsync` or acknowledgement fails, the caller must treat the operation outcome as unknown and reconcile the exact path/content digest through the adapter before any retry. Never blindly repeat a write with a new idempotency key. Temporary files are cleaned on ordinary pre-publication failures; crash recovery may still require bounded cleanup of adapter-owned temporary names, which is not yet implemented.

## Deliberate limitations

- File write and verified read only; no delete, rename, directory creation, process execution, shell, network, or arbitrary device access.
- No cross-process idempotency store; the durable operation journal remains authoritative for logical idempotency.
- No automatic orphan/temp-file cleanup or disk quota management beyond the per-file size bound.
- Linux GitHub-hosted CI validates the current descriptor and hard-link behavior. Other operating systems and filesystems are not claimed as supported.
- The Task vertical slice uses a synthetic trusted principal and isolated temporary workspace. Production principal/approval provisioning and deployment mount policy remain separate gates.
