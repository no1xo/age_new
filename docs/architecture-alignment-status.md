# Architecture diagram alignment and implementation status

**Review baseline:** main at aea6642f85bbe6bb94296583f82e4f26da037483  
**Review date:** 2026-12-26  
**Scope:** Documentation-only alignment of the approved architecture diagrams with the frozen architecture charter and capabilities verified through the baseline above, including PRs #123–#134.  
**Change boundary:** This review does not authorize a new subsystem, product-scope expansion, runtime implementation, or change to frozen architecture contracts.

## 1. Decision

The approved architecture is directionally coherent. The principal issue was not a need to redesign Core; it was that the previous diagrams collapsed distinct ownership boundaries and omitted normative lifecycle states. The diagrams have been redrawn to reflect the existing charter more faithfully.

The architecture remains frozen. These documentation changes clarify the approved design; they do not claim that all target components are implemented.

## 2. Corrections made

| Area | Previous ambiguity | Documentation correction |
|---|---|---|
| Task ownership | Supervisor and Fair Scheduler appeared as a combined owner | Durable Task Runtime owns task state; Supervisor coordinates through commands/events; FairTaskScheduler is process-local admission only |
| Resource governance | Physical resources and inference quotas were mixed | Resource Governor owns physical/remote capacity; Context & Token Economy owns token/provider quotas and inference concurrency |
| Policy | Authorization could be confused with routing/admission | Policy Runtime is a separate deterministic execution boundary with freshness, scope and fencing rechecks |
| Context Graph | Bidirectional links could imply canonical write ownership | Event Store and canonical domain owners feed explicit projection builders; Context Graph is rebuildable derived state |
| Lifecycle | Tab, Agent and Task were drawn as one lifecycle | Separate Tab/Page/Conversation, Agent and Task lifecycle views |
| Task states | Several normative states and transitions were omitted | Task graph now represents the complete §7.1.1 transition table |
| Verification | Verification could be mistaken for Task state | Criterion-level verification outcomes are shown independently |
| External side effects | Disconnect/retry path did not distinguish unknown outcomes | Explicit outcome_unknown → remote reconciliation → safe retry or escalation |
| Event Store / Outbox | Outbox could be mistaken for another event store or replay source | One transaction boundary; Event Store is canonical history; Outbox is only external delivery tracking |
| Projection recovery | Candidate generation/receipt requirements were visually underrepresented | Explicit replay + live projection, receipts, watermark, digest and atomic activation |
| Deletion and recovery | Tombstone, derived cleanup, artifact purge and restore gates were compressed | Separate logical deletion, reference revocation, projection cleanup, retention/pin checks and physical purge |
| Observability | Operational telemetry and security audit could be conflated | Separate operational diagnostics from restricted security audit records |

## 3. Implementation status at the review baseline

The table distinguishes implemented/CI-verified slices from the frozen target architecture. “Implemented” below means the named bounded behavior exists and has regression/CI evidence; it does not mean the entire target subsystem is complete.

### Implemented and verified slices

- **Browser observation ingress:** authenticated, loopback-bound ingress with startup recovery before listener bind.
- **Event persistence and Context Graph:** browser observation is persisted as an Event Store event and projected; restart recovery verifies/rebuilds the projection and event receipts.
- **Projection integrity:** candidate generation, replay/live-write coverage, receipt validation and atomic activation protections are implemented and regression-tested.
- **Artifact persistence:** immutable content-addressed filesystem adapter, SQLite catalog/reference lifecycle, scoped verified reads, tombstone-driven reference revocation, backup manifest/pins and artifact-aware restore APIs.
- **Physical purge safety:** explicit bounded on-demand purge worker, durable deletion intent and retry semantics, stable maintenance-control database and restore/purge serialization.
- **Deletion lifecycle regression:** PR #122 verifies memory tombstoning, artifact-reference revocation, denial of subsequent scoped reads, Event Store/Outbox persistence, backup-pin blocking, live-object purge after backup retirement, and preservation of the separate backup-store copy. The test uses synthetic data and does not claim immutable-backup erasure.
- **Recovery validation:** PR #113 adds a dedicated GitHub-hosted CI drill that combines SQLite snapshot + metadata, artifact byte restore, external tombstone replay, artifact-reference revocation, Context Graph rebuild/receipt coverage, and stable maintenance-lock ownership through validation and simulated cutover. The drill uses isolated synthetic data.
- **Docker Compose target:** single-host Linux Compose configuration and CI smoke test covering image build, container startup, non-root/read-only properties, authenticated synthetic observation, Event Store persistence, graph projection recovery after service restart and forced container recreation with a new container ID, named-volume persistence, and fail-closed missing journal head behavior. This remains an isolated GitHub-hosted Linux container test, not host power-loss, physical-disk, off-host-storage or production deployment acceptance.

### Partial, not yet end-to-end proven

- **Durable Task Runtime:** PR #114 adds an isolated CI integration slice covering Task creation/planning/READY, Supervisor admission decision, process-local fair scheduling, atomic Agent assignment, durable Task lease/fencing, workspace resource lease arbitration, operation intent/result journaling, final lease/resource revalidation, local file adapter execution, independent artifact verification, side-effect reconciliation, Succeeded commit, Supervisor terminal decision and Agent return to DORMANT. PR #117–#119 add PolicyRuntime authorization, durable decision-reference correlation and a root-confined local file adapter with atomic no-replace publication. The principal remains a synthetic fixture; this is not production authentication or general Execution Environment coverage. Checkpoint restore and production principal provisioning remain separate.
- **Unknown-outcome boundary:** PR #115 adds a CI test in which an external side effect is applied but its acknowledgement is lost. The operation remains `outcome_unknown`; after lease expiry the Supervisor requires reconciliation, the stale worker cannot commit success with its old fencing token, and TaskRecoveryCoordinator refuses reassignment. PR #135 adds a separate test-only WireMock contract fixture: a stateful synthetic HTTP endpoint transitions an operation to APPLIED, and the test harness verifies the matching request digest and receipt before completing the existing journal. NOT_APPLIED, UNKNOWN, HTTP 409 conflict, and digest mismatch remain unresolved; no automatic retry is exercised. This does not add a production adapter/reconciler or prove any third-party remote service semantics.
- **Policy Runtime primitive:** PR #116 adds deterministic exact-scope authorization and pre-execution revalidation for principal/workspace, capability, normalized-argument digest, browser origin, observation freshness, approval verification and task/resource fencing snapshots. PR #117 composes this primitive into the Task execution vertical slice, using freshly read Task and resource lease records immediately before its side effect. PR #118 persists the initial policy decision reference atomically with the operation intent. PR #119 replaces the temporary filesystem fixture with a bounded root-confined LocalWorkspaceFileAdapter; the test injects a synthetic trusted principal and revalidates the PolicyRuntime decision/leases immediately before atomic publication. PR #120 binds the policy/operation request digest to both normalized target path and payload, preventing a valid payload hash from being replayed against another path. PR #125 adds same-SQLite-database publication fencing, holding the authoritative writer lock through atomic publication and directory fsync; PR #127 makes an explicit publication guard mandatory for every adapter write, including idempotent existing-file success. PR #128 verifies that an approval valid at initial authorization but revoked before execution-boundary revalidation is denied. PR #130 requires the injected approval verifier to return the literal boolean `True`; truthy non-boolean results are denied and verifier exceptions fail closed without exposing backend details. PR #130's focused Policy Runtime tests and full unit/regression suite passed in GitHub-hosted CI; its Docker Compose validation also passed. PR #132 closes the analogous lease-revocation/read TOCTOU window for verified local file reads: `read_verified` now requires a `read_guard` and holds the same authoritative Task/resource lease transaction across policy revalidation and the complete file read. The Task vertical-slice regression supplies the real `ResourceLeaseManager.publication_guard` for both write and read paths. PR #132 CI #711 and post-merge main CI #712 passed unit/regression and Docker Compose validation; Context Graph stress steps were skipped. These tests strengthen only the bounded local file adapter contract; they do not supply production principal/approval providers, general adapter enforcement, or distributed fencing.
- **Fair scheduling:** bounded process-local ready-task admission exists and is exercised in the PR #114 vertical slice. Cross-process fairness, durable queue ordering and distributed scheduling are not claimed.
- **Artifact deletion:** logical tombstone/read denial and explicit physical purge are implemented. PR #122 verifies the currently implemented memory-to-artifact reference and backup-pin lifecycle. The tombstone event remains canonical Event Store history; the current Context Graph projects canonical Event/causality and browser-observation entities, not materialized memory content, so there is no memory-node projection to erase today. The test verifies that a graph-projection outbox delivery is durably enqueued, not that a graph consumer has processed it. A universal deletion completion barrier across future projections, caches, external adapters and immutable backup media is not claimed.
- **Restore:** artifact-aware restore, tombstone replay, artifact-reference revocation and graph rebuild now have a single isolated end-to-end CI recovery drill (PR #113). The test simulates the deployment cutover boundary while the stable lock is held; it does not perform an actual Compose-volume replacement, host restart, off-host restore, or production cutover.
- **Deployment:** Compose smoke tests run on GitHub-hosted Linux CI. No production host deployment, host reboot/power-loss test, off-host backup recovery, real extension pairing, or measured production RPO/RTO has been performed.

### Target architecture not yet claimed as implemented

- Complete Supervisor-driven multi-agent orchestration and typed agent-to-agent coordination.
- General-purpose Execution Environment Runtime with independently validated Browser action, Remote Development, Notebook/Compute, Local Runtime, Research/Maps and Media adapters. The current browser ingress accepts observations; it is not a general browser-action executor.
- End-to-end Policy Runtime enforcement across every execution adapter. PR #116 supplies an initial deterministic policy primitive, but no production adapter is yet proven to call it with trusted principal/approval inputs and enforce fencing at the side-effect boundary.
- Complete Context & Token Economy and provider-independent Hybrid Intelligence runtime with model registry, inference routing, token-aware scheduling and local/cloud fallback.
- Full operational observability and separately governed security-audit implementation across the target runtime.
- Multi-host/distributed coordination and network-filesystem lock guarantees.

## 4. Remaining acceptance gates

These are validation/integration tasks within the approved architecture, not permission to add new architectural scope.

1. **Backup/restore CI drill — passed in PR #113:** the isolated GitHub-hosted test exercises the actual backup API, matched metadata sidecar, independent tombstone journal/head, artifact manifest/bytes, stable maintenance-control DB, deletion replay, artifact-reference revocation, graph rebuild/receipts, validation and lock-held simulated cutover. Deployment-specific host-loss and off-host restore remain separate acceptance work.
2. **Task harness vertical slice — partial CI proof in PR #114:** one synthetic task now traverses durable planning, Supervisor admission, fair queue admission, Agent assignment, Task/resource leases, operation journaling, test-adapter execution, independent artifact verification and terminal commit. The test uses a synthetic authorization grant and temporary filesystem adapter; it does not prove production authorization or a production Execution Environment. Remaining acceptance work is a trusted authorization source/Policy Runtime and a real adapter integration with final execution-boundary enforcement.
3. **Unknown-outcome recovery — fail-closed boundary verified in PR #115:** an applied side effect with a lost acknowledgement remains unresolved; stale worker completion is rejected after lease expiry and automatic reassignment is blocked. PR #135 adds only a WireMock-backed test contract for APPLIED evidence and fail-closed handling of NOT_APPLIED, UNKNOWN, conflict and request-digest mismatch. The test harness is not wired into runtime recovery. The remaining implementation gate is a trusted adapter reconciliation contract that can query remote state and safely resolve APPLIED / NOT_APPLIED / UNKNOWN without reopening stale worker authority. No retry is allowed until that exists.
4. **Policy boundary coverage — primitive added in PR #116, synthetic Task-slice integration in PR #117, durable decision-reference binding in PR #118, local publication fencing in PR #125:** unit tests cover exact principal/workspace/capability/resource scope, origin restrictions, stale/future observations, approval verification, immutable action binding, decision expiry and task/resource fencing mismatch. The Task vertical slice uses PolicyRuntime and stores the decision reference with `operation.prepared`. For lease-authorized local file writes, `ResourceLeaseManager.publication_guard` now validates both Task and resource lease identities/fencing tokens under the authoritative SQLite `BEGIN IMMEDIATE` writer lock and holds that lock through hard-link publication and parent-directory `fsync`; CI verifies ordering against concurrent resource-lease release and Task-lease revocation, and rejects already-revoked leases. The adapter requires an explicit publication guard for every write and an explicit read guard for every verified read; lease-authorized callers must bind both to the same authoritative database used by all lease mutations. PR #132 verifies that the read guard spans policy revalidation and the complete file read, and that guard denial prevents policy callback/file access. The guarantee applies only when all lease mutations share that local SQLite database file. It is not a distributed/multi-host lock, network-filesystem guarantee, production authentication integration, or universal adapter enforcement. The callback-only `before_publish` check remains insufficient to close the TOCTOU race; every write now requires an explicit `publication_guard`, while a no-op guard is appropriate only for low-level test/mechanics callers with no lease authorization model. Remaining gates: trusted principal/approval sources, adoption of the guard by every applicable production adapter, and deployment-specific host acceptance. PR #128 adds a regression proving approval is re-verified and revoked approval is rejected at `revalidate`; PR #130 additionally rejects truthy non-boolean verifier results and converts verifier exceptions to fail-closed denial. Neither implements approval issuance, revocation storage, or a production approval provider. The action digest must include every semantically relevant argument, including destination path. The persisted decision reference is correlation metadata, not a durable authorization proof or a security-audit substitute.
5. **Deletion reconciliation — partially verified in PR #122:** the implemented memory/artifact path is covered through tombstone, reference revocation, read denial, backup pin, live purge and backup-copy preservation. The graph-projection outbox entry is asserted as pending; there is not yet a consumer-level delivery/rebuild assertion for deletion-specific derived state. The current graph contains canonical Event/causality and browser-observation projections, not memory-content nodes. Future materialized projections, caches, external adapters and immutable backup media still require explicit deletion/revocation semantics before a universal completion barrier can be claimed.
6. **Deployment-specific acceptance:** only on an explicitly provisioned Linux host, validate volume durability, host restart, off-host backup recovery, extension pairing and measured RPO/RTO. CI container smoke tests are not substitutes for this exercise.

Run the focused integration regression with `PYTHONPATH=src python -m unittest tests.test_task_runtime_vertical_slice -v`. Its CI run also executes the full unit/regression suite and Docker Compose validation. The test's policy grant and filesystem adapter are intentionally test-only.

Large-scale stress, endurance and production capacity measurements remain final validation work. Do not run them early merely to make the architecture appear complete.

## 5. Constraints preserved

- No new subsystem or provider integration is introduced by this review.
- No implementation status is inferred from a target diagram.
- Self-hosted runners remain disabled; CI evidence must come from GitHub-hosted runners.
- Physical purge remains explicitly invoked and bounded; no automatic scheduler is introduced.
- An `outcome_unknown` operation remains a recovery blocker; lease expiry never grants the old worker a late-commit exception.
- The stable maintenance-control DB remains separate from the catalog and restored application DB.
- Multi-host/network-filesystem locking guarantees are not claimed.
- Production deployment and external cutover require an explicitly provisioned target and operator authorization.

## 6. Source of truth

- [Architecture & engineering charter](../ARCHITECTURE.md) — frozen normative contracts.
- [System architecture diagrams](../ARCHITECTURE_DIAGRAM.md) — visual rendering of those contracts.
- [Deployment recovery runbook](./deployment-recovery-runbook.md) — operator recovery sequence.
- [SQLite backup and restore](./persistence-backup.md) — persistence-level backup/restore guarantees.
- [Artifact Store contract](./artifact-store-contract.md) — object/reference/deletion/purge contract.
- [Initial Policy Runtime contract](./policy-runtime-contract.md) — deterministic authorization and revalidation boundary plus explicit integration limits.
- [Local Workspace File Adapter](./local-workspace-file-adapter.md) — root confinement, no-follow path handling, atomic no-replace writes and mandatory policy callback.
- [Docker Compose deployment](./docker-compose.md) — supported first deployment target and CI smoke-test boundary.
