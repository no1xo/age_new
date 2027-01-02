# Age New — AI Handoff

> Updated: 2027-01-02  
> Repository: https://github.com/no1xo/age_new  
> Normative architecture: ARCHITECTURE.md, ARCHITECTURE_DIAGRAM.md, and docs/PROVIDER_EXECUTION_ROADMAP.md.

## Current verified state

- Latest verified main: PR #333 is merged at `74aa6e81f3584c46c6121c8531527ac83a971a5f`. PR #333 GitHub-hosted CI run #1295 (`52783098345`) passed 18/18 jobs before merge; post-merge main CI run #1296 (`53225423950`) also completed successfully with 18/18 jobs. The post-merge run includes unit/regression, strict Keycloak revocation, production-mode Keycloak + PostgreSQL restart persistence, Windows/macOS Playwright process termination, macOS IOHID, Windows Raw Input, Linux CUA, MCP/provider, Docker Compose, and Age Work bridge validation. The Context Graph stress steps in the unit job were skipped by workflow conditions; do not interpret this as large-scale stress qualification. No self-hosted runner was used. PR #333 implements strict single-host revocation only when all application processes share the same local SQLite database file; production Keycloak credentials, host runtime composition, and deployment remain unconfigured/unqualified.

- Main includes PR #321, merge commit 28fcd5b24226067c2d6b441c74db680a88fcf114, adding the Keycloak OIDC runtime principal resolver. PR #321 GitHub-hosted CI run 52643269592 passed 18/18 jobs, including the dedicated resolver tests, disposable Keycloak OIDC/approval fixture, complete unit/regression suite, and macOS Intel Playwright validation. Post-merge main CI run 52643660450 completed successfully with 18/18 GitHub-hosted jobs, including the dedicated Keycloak OIDC/approval fixture, full unit/regression suite, macOS Intel Playwright, Linux CUA, Windows Raw Input, macOS IOHID, provider/MCP, Docker Compose, and Age Work bridge validation. Broad Context Graph stress steps were skipped by workflow conditions. PR #317 also moved the initial renewal-expiry check after writer-lock wait.
- PR #313 GitHub-hosted CI run 52635675266 passed 18/18 jobs. Broad Context Graph stress steps were skipped by workflow conditions.
- Post-merge main CI run 52636109477 completed successfully: 18/18 jobs, including unit/regression, macOS Intel and Windows Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, provider/MCP, Docker Compose, and Age Work bridge validation. Broad Context Graph stress steps were skipped by workflow conditions.
- PR #313 fixed stale pre-lock time sampling; PR #315 extends the same transaction-boundary discipline to admission-reservation/Task-lease lifetime alignment.
- PR #315 GitHub-hosted PR CI run 52637325547 passed 18/18 jobs; broad Context Graph stress steps were skipped by workflow conditions.
- Post-merge main CI run 52637700936 passed 18/18 jobs, including unit/regression, macOS Intel and Windows Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, provider/MCP, Docker Compose, and Age Work bridge validation. Broad Context Graph stress steps were skipped by workflow conditions.
- Historical CI note: PR #317 GitHub-hosted PR CI run `52638471452` passed 18/18 jobs; its post-merge run `52639182655` was cancelled at 16/18 before either remaining macOS job received a runner. PR #319 CI run `52639489304` passed 18/18 jobs. Main run `52639978511` was pending when this historical note was recorded; later verified main CI evidence is listed above.
- Admission safety work (#297–#306, #315, #317, #319) includes durable reservation renewal, coordinated Task-lease heartbeat, expiry prevalidation, concurrent renewal protection, Task/workspace-scoped cleanup, assignment lease expiry capped by reservation lifetime, and post-gate renewal-expiry validation.

## Architecture and safety invariants

- The approved architecture is frozen. Do not add a second Task Runtime, Supervisor, Policy Runtime, Event Store, resource-ownership system, or alternate side-effect executor.
- All side-effecting native and MCP tool calls pass through the canonical Tool Registry, ToolExecutor, PolicyRuntime, durable operation journal, resource lease/fencing guard, and verification/reconciliation contracts.
- Model output is an inert proposal, never authorization.
- OUTCOME_UNKNOWN is not success and must not be automatically replayed. Task completion remains blocked while durable operations are PREPARED or OUTCOME_UNKNOWN.
- Task admission is explicit and bounded. admit_once, dispatch_once, reservation renewal, and Task heartbeat are host-invoked APIs; no autonomous worker/poller is currently composed.
- Agent capability metadata is suitability information, not authorization. Trusted principal grants and policy decisions remain authoritative.
- Age Work, Playwright, and CUA retain distinct execution/session semantics. A single-controller resource lease prevents concurrent control of the same Chromium resource.
- Physical input wins. Unknown or active user input must cause the agent to yield. Never add automatic foreground/global-input escalation or claim cross-platform input isolation without physical acceptance evidence.
- No production deployment, paid/live provider, production credentials, or external destructive action without separate approval.

## Implemented execution baseline

- Provider Phase 1: OpenAI-compatible HTTP/SDK adapters, capability discovery, streaming, structured output, artifact-backed vision input, and deterministic capability-aware routing.
- Native tool execution and MCP client/provider/server registry use the shared ToolExecutor/PolicyRuntime boundary.
- Playwright and CUA adapters have bounded provider/ToolExecutor E2E coverage, operation journaling, failure containment, and no-replay handling.
- Age Work task-bound handoff has cross-repository loopback E2E coverage.
- CoreRuntime composes the shared durable stores, Agent/Task services, Supervisor/outbox, optional admission gate, and optional TaskExecutionService when the host supplies the required factories.
- TaskExecutionService enforces one active model/tool turn per Task within a service instance; this is process-local coordination, not distributed single-flight or fencing.
- Task admission rehydrates READY Tasks and supports explicit one-step admission; the host still owns execution invocation and lease/reservation renewal scheduling.

## Remaining roadmap gates

1. Trusted production identity and approval sources. The Keycloak OIDC resolver is merged. TaskContract now durably records an immutable creator principal reference and admission fails closed when it is absent; the trusted gate must resolve the reference against the identity source and verify workspace membership. Production Keycloak configuration/qualification, token revocation, principal provisioning, and a separate action-bound approval issuance/revocation source remain unconfigured/unqualified.
2. Production Policy/Resource admission gate. The host must supply a real gate backed by the approved Policy Runtime and Resource Governor contracts; test fakes are not production evidence.
3. Host execution lifecycle. There is no autonomous Task worker, poller, model/task handler construction, or production scheduling of execution and heartbeat calls. Any future worker must reuse the existing TaskExecutionService and canonical ToolExecutor boundary, be cancellation-aware, bounded, lease/fencing-safe, and single-controller.
4. Authoritative remote reconciliation. Local RecoveryPlanner state and deterministic fixtures do not prove remote browser/desktop/MCP state. Remote state must be inspected through trusted adapter-specific evidence before resolving uncertain side effects.
5. Distributed fencing. Current local SQLite guards do not prove cross-process or remote-server fencing.
6. Platform and deployment acceptance. Physical macOS/Windows/Wayland input-isolation tests, supported desktop acceptance, live provider outage qualification, production operations, and deployment remain pending.

These are real acceptance gates, not documentation tasks that can be marked complete by synthetic tests. If a required identity provider, remote endpoint, physical device, production host, credential, or external approval is unavailable, leave that gate open and report the blocker.

## Next execution guidance

- First identify a bounded correctness or contract gap within the frozen architecture; inspect only the affected implementation and tests.
- Prefer deterministic local tests and GitHub-hosted CI. Use macos-15-intel for macOS jobs. Never enable or depend on self-hosted runners.
- For code changes, add focused regressions and run the applicable required CI before merge. Verify post-merge main CI before recording implementation evidence.
- For documentation-only changes, keep roadmap and alignment status synchronized; same-base successful runtime CI may be reused when workflows and dependencies are unchanged.
- Update this handoff in the same documentation change whenever verified project state or next steps materially change.
- Do not claim roadmap completion until each relevant acceptance gate has direct evidence. Large stress/benchmark suites and physical/human acceptance remain final-stage validation.

## Keycloak integration evidence refinement

The disposable CI Keycloak test now runs over HTTPS with a per-run self-signed certificate trusted only by the test process. It uses Authorization Code + PKCE S256, validates OIDC state and ID-token nonce, obtains a real access token from Keycloak, and exercises the production `KeycloakOIDCPrincipalResolver` against live discovery and JWKS endpoints. The former fixture-local duplicate JWT verifier and Resource Owner Password Credentials flow are removed. The separate in-memory SQLite approval fixture remains intentionally synthetic and does not qualify production approval issuance/revocation. This evidence validates the token-verification integration without production credentials or a persistent Keycloak deployment; it does not qualify production realm configuration, key custody, session revocation, HA, backups, TLS termination, or operational monitoring.

## Production-mode Keycloak/PostgreSQL CI qualification

The CI workflow now also runs `scripts/test-keycloak-production-postgres.sh` against disposable PostgreSQL 16 and Keycloak 26.3.3 in production `start` mode (not `start-dev`). It imports the realm through the offline CLI, configures an explicit HTTPS hostname and ephemeral TLS certificate, waits for the management `/health/ready` endpoint, restarts the Keycloak container against the same PostgreSQL instance, and then reruns the live OIDC resolver and Task Runtime vertical-slice tests. PR #326 CI run `52720149320` passed all 18/18 GitHub-hosted jobs; the production-mode PostgreSQL step completed successfully. This validates a disposable single-instance integration and realm/OIDC availability after a process-container restart. It does not establish production HA/failover, backup/restore, real CA/DNS/TLS termination, secrets operations, monitoring, operational key rotation, immediate revocation, approval issuance, or deployment.

## Keycloak access-token revocation evidence

The disposable Keycloak fixture uses the same confidential client for Authorization Code + PKCE, introspection, and revocation. It verifies the token state transition `active -> revoked -> inactive`. The same JWT remains accepted by the offline production resolver after provider revocation; this is an intentional assertion of the current boundary, not a success criterion for immediate revocation. Do not claim runtime revocation until an online check is enforced before side effects and its outage/cache behavior is qualified. Fixture credentials are disposable CI-only values.

## Keycloak revocation evidence and next step

PR #327 is merged at `296e2171f2ace027147d749859eadf8cac6ad25a`. PR CI run `52756334974` and post-merge main CI run `52756949295` both passed all 18/18 GitHub-hosted jobs. The integration proves Keycloak introspection changes a revoked access token to inactive while the offline resolver continues accepting its signed JWT. This remains an explicit runtime security gap; no immediate revocation claim is permitted.

## Keycloak signing-key rotation and JWKS cache refresh — merged

PR #328 is merged at `56a785d9d6d1bb400963669110a153643ee4e536`. PR CI run `52759207985` and post-merge main CI run `52759828320` both completed successfully with 18/18 GitHub-hosted jobs. The main run's previously queued `macos-iohid-input-validation` job completed successfully, including protocol/permission-boundary validation and the non-prompting Input Monitoring smoke check.

The disposable Keycloak 26.3.3 fixture creates a higher-priority RSA signing-key provider through a realm-scoped test service account using OAuth 2.0 client credentials. The test primes the production resolver's JWKS cache, rotates the active key, verifies a newly signed token through the same resolver instance after bounded unknown-`kid` refresh, and confirms the old key remains usable while passive during graceful rotation. The resolver explicitly sets a configurable one-second default `jwks_refresh_cooldown_seconds`; the OIDC extra requires PyJWT 2.15.1 or newer.

This qualifies the resolver's unknown-`kid` refresh path and graceful overlap in the disposable single-instance CI environment. It does not qualify emergency compromised-key removal, HSM/KMS custody, scheduled operational rotation, multi-replica cache propagation, production JWKS availability, cross-region failover, or production deployment.


## Strict Keycloak token revocation — merged (PR #333)

PR #333 is merged into `main` at `74aa6e81f3584c46c6121c8531527ac83a971a5f` from `feat/strict-keycloak-revocation-single-host`. The resolver requires signed Keycloak `jti` and derives SHA-256(issuer + NUL + jti); only this opaque reference is stored in SQLite migration 020. The service resolves the exact bearer token itself, commits a durable `pending` marker, calls the configured HTTPS RFC 7009 endpoint with the same confidential client ID as `azp`, and finalizes only on explicit HTTP 200. Redirects are rejected. Remote failure and local finalization failure leave the credential pending and blocked.

Registered side-effect tools remain resource-lease scoped. ToolExecutor passes the verified credential reference into ResourceLeaseManager.publication_guard and holds the shared SQLite `BEGIN IMMEDIATE` writer lock across provider side-effect dispatch. ResourceLeaseManager also exposes a credential-only guard for explicit callers, but ToolExecutor continues to reject unscoped side-effect registrations. The host must compose the resolver, revoker, and service with the same SQLite database file used by ToolExecutor and pass the resolver-produced principal into the execution context; this is not automatically wired by CoreRuntime.

The strict guarantee is limited to multiple processes sharing the same local SQLite database file: after revocation returns success, no new guarded provider side-effect dispatch can begin with that credential. Already-dispatched external operations cannot be recalled. Multi-host and network-filesystem support are excluded. Restoring an older database snapshot or replacing the SQLite file can roll back revocation rows; after such recovery, strict revocation cannot be claimed until affected credentials are reconciled/revoked or execution is disabled.

**Validation evidence:** PR #333 CI run #1295 (`52783098345`) passed all 18/18 GitHub-hosted jobs before merge. Post-merge main CI run #1296 (`53225423950`) on merge commit `74aa6e81f3584c46c6121c8531527ac83a971a5f` also passed all 18/18 jobs. The dedicated strict-revocation tests and production-mode disposable Keycloak + PostgreSQL restart-persistence checks passed. Broad Context Graph stress steps were skipped by workflow conditions. No self-hosted runner was used. No production Keycloak realm, production client secret, automatic CoreRuntime revocation composition, or deployment is configured or qualified.
