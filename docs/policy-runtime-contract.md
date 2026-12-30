# Deterministic Policy Runtime — Initial Boundary Contract

## Status

`src/age_new/policy_runtime.py` provides a deterministic, in-process authorization and pre-execution revalidation primitive. Its focused tests run in GitHub-hosted CI. This is an initial enforcement building block, **not** the complete Policy Runtime or a production execution-adapter integration.

## Inputs and trust boundary

- `PolicyPrincipal` must be assembled by trusted server-side authentication/authorization code. Never construct it from browser request fields, model output, task payloads, or retrieved content.
- `PolicyRules` is trusted, versioned server configuration. The runtime rejects a request bound to another policy version.
- `PolicyActionRequest` binds principal/workspace, task/agent, capability/action, SHA-256 of normalized arguments, exact resource scope, optional tab/origin/observation identity and version, approval reference, and task/resource lease fencing values.
- A required approval is denied unless an injected trusted `approval_verifier` validates the approval reference against the exact request. The verifier must return the literal boolean `True`; truthy non-boolean values are rejected, and verifier exceptions are converted to a fail-closed `PolicyDenied`. Merely supplying a string is not approval.
- Origins are exact HTTP(S) origins. Wildcards, credentials, paths, query strings and fragments are not accepted as origin grants.

## Decision and execution contract

1. Normalize and validate the complete action arguments before computing `arguments_sha256`; include the target path/resource identity as well as payload. The same canonical representation must be used by the executor. The LocalWorkspaceFileAdapter exposes `write_request_sha256(...)` and rejects a caller digest that does not bind both the normalized relative path and payload.
2. Call `authorize(...)` using trusted principal/rules and a timezone-aware server timestamp. The returned decision reference is authenticated with a process-local HMAC key; it cannot be caller-forged or extended by changing its expiry.
3. Immediately before a side effect, call `revalidate(...)` with the unchanged request and a fresh snapshot of the active task/resource lease IDs and fencing tokens from their authoritative managers.
4. Reject if the policy version, exact request digest, decision age, observation freshness, scope, origin, approval, or fencing facts no longer match.
5. The adapter must still enforce lease/fencing at the durable operation commit boundary. A separate in-memory policy check cannot eliminate a race between revalidation and a remote side effect; the adapter's operation journal and target-side fencing/idempotency contract remain mandatory.
6. Persist the decision reference on the durable operation intent in the same transaction as `operation.prepared`. The operation journal retains the original authorization reference across idempotent duplicate submissions; supplying a different decision reference under the same idempotency key is rejected rather than silently replacing the original. A future reauthorization-after-unknown flow must append an explicit additional authorization record instead of mutating the initial reference. The opaque reference is correlation metadata, not a durable proof that the process-local decision remains valid; every actual execution/reconciliation attempt must re-authorize and revalidate as appropriate. Event Store is not a substitute for a separately governed security audit log.

## Deliberate limitations

Decision references are intentionally process-local and short-lived. A process restart invalidates outstanding decisions; callers must re-authorize rather than persist/replay them.

This initial primitive does not implement:
- Authentication, principal discovery, role/group inheritance, delegated grants, or policy persistence/distribution.
- An approval UI/workflow or a built-in approval token issuer. Approval verification is injected by trusted server code.
- Browser observation acquisition, tab ownership, origin discovery, or adapter-side action execution.
- Atomic distributed transactions across policy state, local leases, and remote systems.
- A general security audit pipeline or complete data-loss-prevention/secret-redaction engine.
- Production integration into every execution adapter.

Until those integrations exist, no production browser/remote/local action path may claim complete Policy Runtime enforcement. Missing or unverifiable policy evidence must fail closed. The first bounded local file adapter is documented in [Local Workspace File Adapter](./local-workspace-file-adapter.md); it requires the caller to inject a trusted policy/lease revalidation callback and does not replace production authentication or host isolation. The operation journal stores the initial policy decision reference, but does not itself provide an independently governed security audit trail or support durable verification of the process-local HMAC decision.


## Test-only identity and approval contract

The CI script `scripts/test-keycloak-oidc-policy.sh` starts a disposable Keycloak realm in an isolated container, with HTTPS enabled and a per-run self-signed certificate trusted only by that test process. The fixture uses the Authorization Code flow with PKCE S256 (not the Resource Owner Password Credentials grant), validates state and ID-token nonce, exchanges the code over the real token endpoint, and passes the resulting access token to the production `KeycloakOIDCPrincipalResolver`. The resolver fetches the live discovery/JWKS endpoints over TLS, verifies the RS256 signature and issuer/audience/authorized-party/token-type/temporal claims, and maps only allowlisted realm roles plus the workspace claim into `PolicyPrincipal`. A separate in-memory SQLite fixture binds approval references to principal, workspace, capability and a canonical action-scope digest; expiry, revocation, action-argument mismatch, and replay across principal, workspace, capability, task, or resource scope are denied. Provider/storage failures fail closed.

This is real-server integration evidence for the production token-verification adapter and isolated policy/approval trust boundaries, but not evidence of a deployed production identity service. The Keycloak container, generated TLS keypair, realm, and test user are created per CI run and destroyed afterward. The test-only user password never leaves the ephemeral fixture. The SQLite approval issuer remains a simulation of the injected approval-verifier contract, not production approval issuance. The production runtime remains provider-neutral and fails closed when trusted principal or approval evidence is absent.


The isolated OIDC script also reruns the complete durable Task Runtime vertical-slice test while the disposable Keycloak realm is active. In that pass, the verified OIDC principal and the test-only SQLite approval verifier authorize the existing workspace-file write; the same PolicyRuntime revalidation is exercised under the adapter's authoritative Task/resource lease guard through publication and verified read. The ordinary Task slice still runs with its synthetic principal in the standard CI step. This proves composition of the test fixtures with the bounded local Task slice, not a production identity provider or production adapter rollout.
## Runtime Keycloak OIDC principal resolver

The optional `age-new[oidc]` extra provides `KeycloakOIDCPrincipalResolver`. It accepts only RS256 bearer access tokens and verifies the signature against the configured Keycloak JWKS endpoint, exact issuer, audience, required `exp`/`iat`/`sub`/`jti` claims, authorized-party (`azp`) claim, and Keycloak access-token type. The verified `jti` is combined with the configured issuer using a NUL separator and hashed with SHA-256 to produce an opaque credential reference; the bearer token is never persisted. Token lifetime is bounded (900 seconds by default), clock skew is bounded, token input is size-limited, and JWKS retrieval has a bounded timeout and cache lifetime. An unknown key ID follows PyJWT's JWKS refresh path. The trusted discovery document's HTTPS `revocation_endpoint` must be carried into `KeycloakOIDCConfig` when composing `CredentialRevocationService`.

The strict Keycloak revocation service resolves the exact signed bearer token itself, derives its opaque issuer/`jti` reference, and commits a durable local `pending` marker before sending that token to the configured HTTPS RFC 7009 endpoint. The endpoint and confidential client ID must match trusted OIDC configuration. Redirects are rejected and only explicit HTTP 200 finalizes local state to `revoked`; network failure or local finalization failure leaves the credential blocked. ToolExecutor checks this state inside the existing ResourceLeaseManager publication guard, under the shared SQLite `BEGIN IMMEDIATE` writer lock held across every provider side-effect dispatch, including calls without a resource lease. The host must construct the resolver and revocation service with the same SQLite database file used by ToolExecutor/ResourceLeaseManager, and place the resolver-produced `PolicyPrincipal` in the execution context; this adapter/service is not automatically installed by `CoreRuntime`. The guarantee is limited to processes sharing the same local SQLite file; it is not a multi-host or network-filesystem lock. External operations already dispatched cannot be recalled.

### Single-host deployment contract

- Populate `KeycloakOIDCConfig.revocation_endpoint` from the issuer's authenticated OIDC discovery metadata; the resolver configuration and revoker endpoint must match exactly.
- Configure the revocation client ID to the same client identity expected by the verified token's `azp`. Supply its confidential secret only from the host's secret manager/environment injection; never place it in SQLite, source control, logs, or exception text.
- Every application process must open the same local, file-backed SQLite database. Do not place this lock database on a network filesystem and do not run this mode across hosts.
- Invoke `CredentialRevocationService.revoke(access_token)` only from a trusted server-side credential lifecycle handler. The service verifies the exact token before writing any revocation state; callers must not provide a separate credential reference.
- A durable `pending` row is intentionally fail-closed. A retry can finish revocation while the same token remains verifiable. If the token can no longer be verified, do not clear or downgrade the pending row automatically; require an explicit, separately audited recovery procedure.
- The service and ToolExecutor guard are implementation components. This change does not create a public logout/revocation endpoint or configure a production Keycloak realm, client secret, identity composition, or deployment.

Trust configuration requires HTTPS issuer/JWKS URLs and an explicit immutable realm-role-to-capability allowlist. A validated workspace claim is mapped to exactly `workspace:<workspace_id>`; roles not present in the configured mapping grant nothing. No role/group discovery or implicit privilege expansion is performed. Provider, parsing, signature, and claim failures return a generic `PolicyDenied` without exposing token or provider response details.

This resolver authenticates a principal; it does not authorize a Task/action by itself. The canonical `PolicyRuntime` remains responsible for capability, resource, action, observation, approval, and lease checks. The approval verifier remains a separate trusted host dependency: Keycloak role membership is not an action-bound user approval, and the in-memory SQLite approval fixture is never used by this runtime adapter.

JWT verification is offline after JWKS retrieval. It does not provide immediate user/session revocation; access-token lifetime bounds the exposure window. A deployment requiring immediate disable/revocation must add and qualify a trusted revocation/introspection mechanism before claiming that property. The resolver and strict local revocation path are implementation candidates with deterministic regression coverage; production Keycloak realm, issuer, client, secrets, role mapping, trusted runtime composition, and deployment remain unconfigured and unqualified.

## Durable Task creator identity binding

TaskContract now carries optional immutable `created_by_principal_id`, persisted inside the existing versioned contract JSON. Existing databases require no table migration: legacy contract JSON without the field deserializes to `None`. TaskRepository already treats the complete TaskContract as immutable after creation, so the creator reference cannot be rewritten by ordinary Task updates.

TaskAdmissionCoordinator fails closed before invoking the injected gate when a READY Task has no creator principal. The trusted gate contract requires resolving that persisted identifier against the trusted identity source, checking current principal eligibility and exact Task-workspace membership, and evaluating admission as that principal. The identifier is a durable identity reference only; it is not a credential, signature, or proof that the Task creator was authenticated. Legacy/system Tasks must be explicitly re-attributed through a trusted creation workflow before admission. No automatic backfill or inferred ownership is permitted.

This closes the durable Task-to-principal data-contract gap, not production identity provisioning or production admission composition.

## Production-mode Keycloak/PostgreSQL CI qualification

The CI workflow now also runs `scripts/test-keycloak-production-postgres.sh` against disposable PostgreSQL 16 and Keycloak 26.3.3 in production `start` mode (not `start-dev`). It imports the realm through the offline CLI, configures an explicit HTTPS hostname and ephemeral TLS certificate, waits for the management `/health/ready` endpoint, restarts the Keycloak container against the same PostgreSQL instance, and then reruns the live OIDC resolver and Task Runtime vertical-slice tests. PR #326 CI run `52720149320` passed all 18/18 GitHub-hosted jobs; the production-mode PostgreSQL step completed successfully. This validates a disposable single-instance integration and realm/OIDC availability after a process-container restart. It does not establish production HA/failover, backup/restore, real CA/DNS/TLS termination, secrets operations, monitoring, operational key rotation, immediate revocation, approval issuance, or deployment.

## Keycloak access-token revocation boundary

The disposable Keycloak integration uses the same confidential test client for Authorization Code + PKCE, introspection, and token revocation. The test observes an access token as active, revokes it through Keycloak, and then observes it as inactive through introspection. It also confirms that the existing `KeycloakOIDCPrincipalResolver` still accepts the same token because its JWT verification is offline and does not query revocation state.

This is an explicit security boundary, not a runtime revocation feature. The resolver must not be described as providing immediate account/session disablement. Any deployment requiring immediate revocation must add a trusted, fail-closed online introspection or revocation-state check at the authoritative pre-side-effect boundary, with bounded timeouts, outage behavior, caching semantics, and measured latency. The disposable test client secret is fixture-only and is not a production credential. Provider introspection success alone does not establish that Age New's execution path enforces revocation.

## Keycloak signing-key rotation and JWKS refresh

The resolver explicitly configures PyJWT's unknown-`kid` refresh cooldown to one second by default (`jwks_refresh_cooldown_seconds`), rather than inheriting the 30-second library default. This is a bounded refresh rate, not an unbounded refresh-on-every-unknown-kid policy. Deployments may tune the value according to their JWKS availability and rotation requirements. The OIDC extra requires PyJWT 2.15.1 or newer to expose this control.

The live fixture uses a realm-scoped test service account and the client-credentials grant to create a higher-priority `rsa-generated` key provider. With the production resolver's JWKS cache already populated by the original key, a newly issued token signed with the new `kid` is verified by the same resolver instance, demonstrating unknown-`kid` cache refresh. The previous key remains published as passive and continues to verify its earlier token during graceful rotation.

PR #327 is merged as `296e2171f2ace027147d749859eadf8cac6ad25a`; PR CI `52756334974` and post-merge main CI `52756949295` both passed 18/18 GitHub-hosted jobs. The key-rotation test is the next qualification increment.

This test is limited to the disposable Keycloak 26.3.3 single-instance fixture. It does not establish emergency compromised-key invalidation, HSM/KMS custody, scheduled key rotation, multi-instance cache convergence, or production operational readiness. The test service account is realm-scoped and never imported into a production realm.
