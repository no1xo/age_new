# Provider and Execution Integration Roadmap

> Status: approved target plan; not an implementation claim. This roadmap decomposes the provider/execution direction recorded in `ARCHITECTURE.md`. Phases are bounded and independently verifiable. No phase may introduce a second Task Runtime, Supervisor, Policy Runtime, Event Store, or resource-ownership system.

## Current implementation baseline

The following repository facts constrain the plan:

- `TaskSupervisor` consumes durable Task events and records deterministic coordination decisions; it explicitly does not execute work or assign Agents.
- `browser_bridge.py` defines typed, freshness-bound browser observation/action contracts. The contract is not itself a production browser executor.
- `browser_ingress.py` accepts authenticated observations and Context lifecycle events, and can expose broker-backed Task-bound command poll/result routes when composed with an injected `BrowserCommandBroker`. PR #266 adds a minimal `CoreRuntime` composition root for validated environment configuration, durable-store wiring, Context Graph recovery, ingress-server construction and listener lifecycle. The cross-repository loopback E2E proves the Task/ToolExecutor/PolicyRuntime/provider path; neither it nor CoreRuntime establishes production deployment or full composition of every approved provider/adapter.
- `LocalWorkspaceFileAdapter` is a bounded local file adapter with a policy callback. The existing task vertical-slice test composes it with Task, Policy, lease, operation and verification primitives; this is not evidence of a production Playwright/Cua Driver provider.
- Age Work retains its existing Chrome extension/daemon, authenticated observation ingress and user-controlled Context lifecycle/tab attachment. PR #48 adds Task-bound command validation and dispatch through the Age New broker path; the pre-existing advice-bound action flow remains separate.

These are the baseline boundaries. Implementation must reuse existing Task, Policy, operation journal, evidence, artifact, lease and reconciliation contracts rather than creating parallel abstractions.

## Delivery phases

### Phase 0 — Architecture contract (current PR #163)

**Scope**
- Record OpenAI SDK-compatible local/remote providers, native tool calling, MCP, Playwright, Cua Driver and the existing Age Work route as approved target capabilities.
- Define the shared authorization/execution boundary and single-controller resource rule.

**Acceptance**
- Normative architecture, diagram and alignment status agree.
- Documentation distinguishes target capability from implemented behavior.
- No runtime code or dependency changes.

**Status:** merged in PR #163. Documentation-only architecture contract; no runtime integration was implied.

### Phase 1 — Model provider contract and OpenAI-compatible adapter

**Scope**
- Define the canonical internal inference request/response and provider capability descriptor within the existing Hybrid Intelligence Runtime.
- Implement OpenAI SDK-compatible local/remote `base_url` endpoints.
- Discover/declare capabilities per endpoint and model: supported API surface, streaming, structured output, tool calling, vision, context limits and usage metadata.
- Preserve provider/model identity, native response metadata, tool-call IDs/names/arguments, finish reasons and normalized errors.

**Acceptance**
- Contract tests for valid responses, streaming where supported, timeout, cancellation, malformed response, authentication failure, rate limiting and unsupported capability.
- A local deterministic fake OpenAI-compatible HTTP endpoint is used in CI; no live API key or paid service is required.
- A provider that does not support a requested capability is rejected or routed around; no silent emulation.
- Model output can only propose a tool call; it cannot execute one.

**Exit gate:** model invocation and capability-based routing work without coupling Agent/Task code to a provider SDK.

**Implementation status (2026-12-27):** PRs #164 and #165 provide the bounded HTTP adapter for Chat Completions and Responses, explicit API selection, OpenAI-style `base_url` construction, provider-reported usage, typed failures and canonical dispatcher integration. The optional official OpenAI Python SDK adapter (`openai` extra) supports the same APIs; PR #167 added GitHub-hosted CI coverage against loopback HTTP fixtures for non-streaming requests. Native tool-call proposal contracts are implemented: declared schemas are sent to providers and returned call IDs, names and canonical JSON arguments are normalized as inert proposals. No provider executes a tool; proposal execution remains Phase 2. The current streaming implementation adds a separate `InferenceDispatcher.stream()` contract without changing `generate()`, typed text-delta/completion events, explicit model/endpoint streaming capability declarations, bounded SSE parsing for the HTTP adapter, and SDK streaming for Chat Completions and Responses. Completion requires provider-reported usage and a terminal event; cancellation, deadlines, malformed/incomplete streams and unsupported streaming tool calls fail closed. PR #170 merged this implementation into `main` at `cd26b9d`; post-merge GitHub-hosted CI run #810 passed all required jobs, including the installed-SDK loopback streaming fixtures. The two broad Context Graph stress jobs were skipped as planned. PR #172 merged the structured-output implementation into `main` at `b7fb22e`; PR #174 corrected the roadmap status. Post-merge GitHub-hosted CI #820 passed all required jobs, including the dedicated JSON Schema validation and installed-SDK loopback tests. The provider-neutral contract maps Chat Completions to `response_format.json_schema` and Responses API to `text.format`. Local Draft 2020-12 validation is provided through the optional `structured-output` extra; strict object schemas require all declared properties and forbid additional properties. Invalid schemas fail before network invocation, and malformed or schema-invalid provider output fails closed. Structured-output streaming remains unsupported. PR #176 merged the vision-input implementation into `main` at `abbb4a8`; post-merge GitHub-hosted CI #826 passed all required jobs, including the dedicated vision-input validation and installed-SDK loopback tests for Chat Completions and Responses. `ArtifactImageInputResolver` obtains image bytes only through exact-scope `ArtifactReadService.open_verified()`; its explicit byte ceiling is checked after authorization and before storage I/O. `ImageInput` retains the artifact reference and SHA-256 URI, validates raster media-type signatures, and excludes image bytes from its representation. Provider profiles require explicit maximum image count, per-image bytes and aggregate bytes. Each request supplies a model-specific image-token reservation included in context-window accounting; provider-reported usage is checked against that budget. Only generated inline data URLs are sent to providers; caller-supplied remote URLs are not accepted. Streaming vision remains unsupported. PR #178 merged bounded read-only `GET /models` discovery for both HTTP and SDK adapters; post-merge GitHub-hosted CI #830 passed all required jobs, including dedicated discovery validation. Discovery enforces timeout, response-size/model-count bounds, bearer authentication, redirect rejection and typed failures. Standard OpenAI model inventory does not declare feature capabilities, so missing metadata remains `unknown`; model names are never used to infer capabilities. An optional `age_new_capabilities` schema-version-1 extension may declare `capabilities`, `input_modalities`, `output_modalities`, `context_window_tokens`, `max_output_tokens` and `tokenizer_id`; it is parsed as untrusted provider-declared metadata only. Discovery does not issue inference probes, register models or enable capabilities; explicit operator-approved `ModelDescriptor` registration remains authoritative. PR #179 merged capability-aware `InferenceRouter` into `main` at `baf53fa`; post-merge GitHub-hosted CI #831 passed all required jobs, including dedicated routing validation. The router intersects registered model capabilities/modalities with registered provider-adapter capabilities, enforces tokenizer identity plus context and output-token budgets, rejects inactive/missing/unknown providers, and selects deterministically by smallest sufficient context window, output ceiling and model ID. Explicit model/provider constraints are hard constraints; the decision exposes eligible model IDs and rejection counts. Routing is feasibility selection only; cost, latency and privacy optimization remain outside this slice. **Phase 1 implementation and its required GitHub-hosted validation are complete.** Live external-provider qualification and broad stress/benchmark validation remain final-stage work; no paid/live endpoint was invoked.

### Phase 2 — Shared Tool Registry and native tool-call execution

Phase 2 now has three bounded implementation slices merged into `main` by PRs #181, #182 and #184 (latest merge: `8931e031`). Post-merge GitHub-hosted CI run #869 passed all required jobs; the two broad Context Graph stress jobs were skipped as planned.

- The startup-configured `ToolRegistry` freezes immutable SHA-256 snapshots of tool definitions, tool versions, provider identity/version/configuration digest, capability/action bindings, resource kind, approval and retention metadata, and execution limits. Closed Draft 2020-12 schemas are validated through the optional open-source `tools` extra; declared optional properties remain optional while undeclared properties are rejected. Tool argument parsing rejects duplicate JSON keys and non-finite numbers; canonical arguments have a deterministic SHA-256 digest. Side-effecting tools require an exact `ResourceKind`, resource lease scope, and idempotency key.
- `ToolExecutor` binds a model proposal to a trusted server-supplied principal and live Task/Agent/attempt/session leases. It checks the Task is running, the Task contract grants the capability, and the resource lease exactly matches the provider-derived resource ID, kind, owner, and access mode. It builds the exact `PolicyActionRequest`, authorizes through `PolicyRuntime`, and revalidates the signed decision at the provider boundary.
- Before provider invocation, the executor durably prepares an `OperationJournal` record. Providers must enter the supplied SQLite-backed resource guard around every side effect; the guard holds the shared writer lock, validates Task/resource lease fencing and revalidates policy before yielding. A successful bounded JSON result is stored as a content-addressed artifact and linked to the completed operation in the same catalog/journal transaction.
- Duplicate idempotency delivery never invokes the provider again: a completed operation replays its verified result artifact, while prepared/unknown/failed operations are blocked for reconciliation. Side-effect provider exceptions are recorded as `OUTCOME_UNKNOWN`, not retried automatically.
- Cancellation and deadlines are cooperative: the executor exposes a cancellation check and deadline to the trusted provider and checks both before the boundary and after return. A synchronous provider that ignores these signals cannot be forcibly interrupted by this slice; adapter-level bounded I/O and cancellation remain mandatory. MCP transport and external provider adapters are not implemented by this slice.

This is a local synthetic-provider vertical slice, not evidence of a production browser, CUA, MCP, or remote tool provider. The executor's dedicated GitHub-hosted tests and the full required post-merge CI are successful.

PR #184 completed the provider-neutral `ToolCallResult`/`ToolCallRound` round-trip: call IDs, exact output/error metadata, artifact references and provider response IDs are preserved. `NativeToolCallCoordinator` connects canonical `InferenceDispatcher` responses to the durable executor, runs a bounded sequential loop (8 rounds, 32 total calls by default), and builds follow-up requests with supplemental history token accounting bound to a SHA-256 digest and a separate digest binding each round to its original text/image context. Chat Completions reconstructs assistant/tool messages; Responses API continuation uses the exact prior response ID and correlated function outputs, and is rejected unless the endpoint profile explicitly enables `supports_previous_response_id`. Unknown side-effect outcomes stop the loop; known failures may be returned as correlated tool results. Phase 2 is complete; MCP transport and provider binding are Phase 3.

**Scope**
- Implement the minimum canonical Tool Registry and Tool Executor. There is no implemented standalone Capability Registry today: Agent capability references are persisted as identifiers, while principal grants and policy allowlists are enforced by `PolicyRuntime`. The Tool Registry becomes the authoritative catalog for tool identity, version, schema and required capability; do not add a second generic capability subsystem.
- Normalize model-native tool-call proposals into a typed, schema-versioned invocation.
- Bind each invocation to trusted principal, Task, Agent, provider/tool identity and version, normalized arguments, canonical argument digest, exact resource scope, durable lease/fencing facts, operation/idempotency identity and policy decision.
- Preserve native tool-call correlation IDs and the exact result/error/artifact references when returning the tool result to the model.

**Acceptance**
- Invalid/unknown tool, schema mismatch, argument tampering, wrong Task scope, stale observation, expired lease, cancellation and policy denial all fail closed.
- Exact capability/action/argument authorization is evaluated through `PolicyRuntime` and revalidated at the side-effect boundary against current durable Task/resource lease and fencing facts.
- Duplicate delivery does not duplicate a side effect; unknown outcomes are reconciled before retry.
- Evidence and provenance link the proposal, policy decision, operation and result.
- Tests prove the model cannot bypass the executor or call an adapter directly.

**Exit gate:** one safe native tool call completes end-to-end through the existing durable Task path.

### Phase 3 — MCP client/provider integration

**Status: complete.** PRs #185, #186 and #187 are merged. The bounded MCP client runtime, local-policy-bound MCP tool provider, immutable server allowlist and just-in-time secret resolution are integrated with the existing Tool Registry/Executor/Policy Runtime path. Dedicated GitHub-hosted PR validation and post-merge `main` CI passed for all three slices. Validation used local/in-process fixtures; no production MCP server, external credentials or remote side effects were used. Distributed server-side fencing is not claimed.

**Scope**
- Add MCP server configuration/identity, transport lifecycle, tool discovery and invocation as a protocol adapter into the Phase 2 Tool Registry/Executor.
- Treat discovered server descriptions, schemas and returned content as untrusted external data.
- Keep MCP protocol concerns outside the canonical Tool/Policy contract.

**Merged implementation — PR #185**
- Adds the optional, exact-pinned official MCP Python SDK `mcp==2.4.1`; it is not a default runtime dependency.
- Adds a persistent synchronous lifecycle bridge over the SDK's async `Client`, supporting Streamable HTTP URLs, validated stdio subprocess parameters and in-process test servers.
- Discovery follows all pagination pages under fixed page/tool/schema limits, rejects duplicate names and malformed schemas, and preserves tool annotations as untrusted metadata only.
- Calls require prior discovery, bound argument size and timeout, poll cancellation, close the client session explicitly, and never retry after timeout/cancellation. A timeout is documented as potentially unknown remote outcome.
- HTTP policy rejects non-loopback plaintext HTTP, userinfo, query strings and fragments; stdio requires an absolute existing executable and validates arguments/environment entries.
- This slice is client lifecycle/discovery only; it does not yet register MCP tools or invoke them through ToolExecutor. Server allowlisting/auth-secret binding, tool identity/schema provenance and policy-bound execution remain open.

**Merged provider-binding slice — PR #186**
- Adds one `MCPToolProvider` per discovered tool and a binding factory that creates a namespaced `ToolDefinition`, version/config-pinned provider identity and `ToolRegistration`.
- Binding requires a local `MCPToolPolicy`; server annotations such as read-only/destructive/idempotency hints are retained as metadata but never grant permissions or determine side-effect classification.
- Provider identity includes a non-secret `auth_context_ref`, server identity/version, exact input/output schema digests and local policy manifest; credentials themselves are excluded.
- MCP input schemas are locally closed at every object boundary, preserve optional declared fields, reject explicit open-ended additional-properties contracts, and reject schema-driven `x-mcp-header` parameter injection. The registry continues to reject remote references and regex constraints.
- Resource-scoped tools require explicit local `ResourceKind` and JSON Pointer identity selectors. The provider derives a stable opaque `ResourceId` from the selected values and tenant/server identity.
- Tool calls revalidate policy through the supplied `before_side_effect` callback and run inside the supplied resource guard; MCP timeout/cancellation is never retried and remains an unknown outcome for side-effecting tools.
- The adapter is not a remote fencing protocol. Side-effecting calls are bounded to 30 seconds and still use the existing local publication guard; distributed server-side fencing/reconciliation remains a separate requirement.

**Merged server-registry slice — PR #187**
- Adds a mutable startup registry that freezes to an immutable SHA-256 snapshot. Only explicitly registered server IDs can be opened through the production registry path.
- Supports Streamable HTTP (HTTPS required except loopback) and stdio subprocess configurations. URLs with userinfo/query/fragment and non-absolute or non-executable stdio commands are rejected.
- HTTP authentication is resolved just-in-time from a non-secret `auth_context_ref`; stdio environment secrets are resolved from named secret references only when launching the process. Secret values are not stored in registry config, manifests, digests or representations. Stdio arguments are hidden from representations/manifests and represented in the digest only by their SHA-256; secrets must be supplied through environment secret references, not command-line arguments.
- The live client is bound to the exact frozen registry/server/auth-context identity. The snapshot's `bind_tool` refuses clients opened outside that registry.
- Each MCP provider config digest includes the exact non-secret server configuration digest, auth-context identity, server metadata and tool schema/policy digests.

**Acceptance**
- Explicit server allowlist and authentication/secret isolation.
- Schema validation, bounded payloads, timeouts, cancellation and connection/session cleanup.
- Tool identity includes server identity plus tool name/version/schema provenance.
- MCP invocation uses the same principal/Task scope, policy revalidation, journaling, idempotency and reconciliation path as native tool calls.
- A malicious or malformed MCP result cannot become an instruction or authorization decision.

**Exit gate:** one test MCP server can be discovered and invoked through the same safe Tool Executor, with no MCP-specific policy bypass.

### Phase 4 — Playwright Browser Adapter

**Core execution gate: implemented and GitHub-hosted CI verified (2026-12-27).**

- PR #189 adds isolated Chromium BrowserContexts, explicit HTTP(S) origin allowlisting, bounded navigation and freshness-bound inspection. It has no CDP attach path and cannot take over an Age Work user-owned Chrome session.
- PR #190 adds `browser_click_v1`, `browser_fill_v1` and approval-required `browser_submit_v1`. Actions use only observed slot references and accessible names; arbitrary CSS/XPath and raw JavaScript are not accepted. Exact observation revision/hash and trusted Task binding are required; targets must resolve uniquely and be visible/enabled. Sensitive targets are rejected.
- PR #191 verifies the Task → ToolExecutor → PolicyRuntime → resource lease/fencing → Playwright action → post-action observation path against a deterministic loopback fixture.
- PR #194 adds approval-required screenshot artifacts with immutable workspace-scoped storage and verified readback.
- PR #195 proves that loss of the post-click observation records `OUTCOME_UNKNOWN` and that duplicate delivery is blocked rather than replaying the side effect.
- PR #196 makes closed/crashed pages and disconnected Chromium sessions terminal; later calls fail closed. It does not silently recreate a page or replay an operation.
- PR #197 adds approval-required, origin-checked, size-bounded download artifacts with verified readback.
- The current provider registers navigation, inspection, click, fill, submit, screenshot and download tools through the shared ToolRegistry/ToolExecutor path. The integrated browser E2E covers all seven tool types, policy decisions, leases, operation journaling, artifact provenance and an unknown-click no-replay case.

**Remaining Phase 4 acceptance gaps**
- Browser session state remains process-local. Durable session reconstruction is not implemented; after process loss, a new isolated session is required.
- PR #263 now combines an actual Linux Chromium OS-process kill after a fixture click has changed page state but before independent post-action observation with the durable ToolExecutor assertions: `OUTCOME_UNKNOWN`, same-key replay rejection, and `RECONCILIATION_REQUIRED`. PR #264 makes the terminal Playwright callback assertion race-tolerant (`browser_disconnected` or `page_closed`) without weakening those checks.
- PR #279 extends real Playwright Chromium process-tree termination to GitHub-hosted Windows and `macos-15-intel`. Windows validates provider-level termination/session invalidation only; macOS and Linux validate the durable ToolExecutor/SQLite unknown-outcome path. Post-merge main CI run `52521099189` on `92bbc3262d43a025327e209b50d48ad7fa79bb47` passed 18/18 jobs. This does not restore browser state, recover remote browser state, or authorize automatic replay. Physical browser acceptance remains separate validation work.

**Exit-gate status:** the bounded browser operation through Policy Runtime and the operation journal is demonstrated by the GitHub-hosted Playwright E2E. This does not imply durable session recovery or completion of the full Phase 7 model-to-adapter vertical slice.

### Phase 5 — Cua Driver desktop/computer-use adapter

**Target project:** [trycua/cua](https://github.com/trycua/cua), official [Cua Driver documentation](https://cua.ai/docs/cua-driver).

**Scope**
- Integrate the standalone Cua Driver capability through its supported CLI/MCP/typed interface after verifying the selected release, API surface, license, platform support and process/session model.
- Keep desktop observation and OS-level input distinct from Playwright DOM/browser semantics.
- Treat screen capture, accessibility tree, keyboard/pointer input and app/window scope as explicit capabilities and risk boundaries.

**Acceptance**
- Dependency/release is pinned; license and transitive dependency review is recorded before runtime adoption.
- Driver process/socket lifecycle, authentication/trust boundary, crash recovery and resource cleanup are bounded.
- Platform capability is reported honestly; unsupported OS/desktop modes fail closed.
- Desktop actions pass Age New Policy Runtime with exact action/arguments and execution-boundary revalidation.
- Single-controller lease/fencing prevents concurrent control of the same desktop/browser resource.
- CI uses GitHub-hosted runners only. A deterministic adapter contract suite is mandatory; real-driver E2E runs only on a supported GitHub-hosted desktop environment. If the hosted platform cannot provide a required capability, record it as blocked rather than switching to self-hosted runners or claiming success.

**Exit gate:** one bounded desktop action is observed, authorized, executed, independently inspected and recorded with evidence.

### Phase 6 — Age Work task-bound execution handoff

**Status: cross-repository E2E acceptance complete (2026-12-27).** Age Work PR #48 is merged at `83967516fc108ed0721b0f2ab7550327dc5b1a17`. The loopback E2E composes the real Age New ingress and BrowserCommandBroker with a real Task, ToolRegistry, ToolExecutor, PolicyRuntime, AgeWorkBrowserProvider, Task/resource leases and fencing. It verifies one successful Chrome click followed by a fresh correlated observation/result, plus trusted physical input causing `not_dispatched` before dispatch. Age Work PR CI #52186078976 passed 3/3; post-merge main CI #52186500244 passed 3/3 and installer CI #52186500252 passed. The provider schema compatibility fix merged in Age New PR #244 at `ff2fff86a7cd19a758c3170222a6e68a994427d4`; PR CI #52184816289 and post-merge main CI #52185059244 both passed 16/16, including the required `macos-15-intel` validation.

**Boundary:** PR #266 now supplies a minimal browser-ingress application composition root and lifecycle entrypoint. The loopback E2E still proves a test-harness path only; it does not establish production deployment or full composition of every approved provider/adapter.

**Scope**
- Preserve the current Chrome extension/daemon and user-controlled Context lifecycle.
- Add only the missing Age New Task-bound handoff so Age New can issue a typed, policy-authorized operation to the user's explicitly attached tab.
- Keep the existing advice-bound action path distinct; it cannot stand in for an Age New Policy Runtime decision.

**Acceptance**
- Command is bound to Task/Agent, exact tab/session, operation ID, lease/fencing, policy decision and fresh observation.
- Extension validates command origin, scope and freshness before action; result/observation is correlated back to the same operation.
- Reset/terminate/detach revokes or invalidates pending execution authority.
- Duplicate, stale, cross-tab and unauthorized commands fail closed.
- Cross-repository E2E covers the actual Age New Task → Age Work extension → observation/result path.

**Exit gate:** Age New can safely execute and verify one bounded operation in the user's explicitly attached Chrome tab without inferring Context lifecycle.


### Phase 7 — Integrated vertical slice and release gate

**Implementation progress (2026-12-27): Age Work adapter vertical slice demonstrated.** Age Work PR #49 adds a deterministic local model proposal through `InferenceDispatcher` and `NativeToolCallCoordinator`, then executes through the shared `ToolExecutor`, `PolicyRuntime`, Task/resource leases and fencing, `AgeWorkBrowserProvider`, the real `BrowserCommandBroker` and authenticated ingress, and the Chrome extension. PR #51 extends this same path: trusted physical input causes `not_dispatched` with no browser click; the Task remains RUNNING; retry is accepted only against a newer durable observation; the successful operation returns verified evidence; a passed `CriterionVerification` and reconciled-side-effects marker are persisted before Task SUCCEEDED; `TaskSupervisor` consumes the terminal event; Agent becomes DORMANT and Task/resource leases are revoked. The browser click is asserted exactly once. Age Work PR #49 CI #52187375212 and PR #51 CI #52188000766 passed 3/3; post-merge main CI #52187752865 and #52188336582 passed 3/3, and installer CI #52187752900 and #52188336553 passed. The exact Age New runtime used by the E2E is pinned in Age Work CI to `ff2fff86a7cd19a758c3170222a6e68a994427d4`.

**Cross-adapter Chromium arbitration (2026-12-27):** Age New PR #247 gives Age Work and CUA one workspace-scoped exclusive `chromium-browser` resource with `DESKTOP` kind. Age Work's browser tool and CUA's Chromium-family process mapping now resolve to the same resource; a ResourceLeaseManager test rejects a second exclusive owner. Because a trustworthy native-window ↔ extension-tab identity mapping is not available, this is intentionally application-wide across Chromium windows, trading parallelism for safe single-controller behavior. Age New PR CI #52189450854 and post-merge main CI #52189657398 passed 16/16. Age Work PR #52 pins the merged Age New runtime and asserts the real Task E2E acquired `chromium-browser` / `desktop`; PR CI #52189950141 and post-merge main CI #52190310434 passed 3/3, with installer CI #52190310513 successful.

**CoreRuntime composition E2E (PR #282 merged, 2026-12-29):** the deterministic native-model → Playwright → ToolExecutor/PolicyRuntime/OperationJournal → independent verification scenario obtains `TaskExecutionService`, the shared `TaskLeaseManager`, `TaskSupervisor` and supervisor transport from a started `CoreRuntime` with an explicitly injected test `ToolExecutor` factory. This closes the test-coverage gap between the existing Playwright TaskExecutionService E2E and the CoreRuntime composition root. PR #282 (`a1ae123625a227c5c54e665e4c72688deb29729f`) merged as `c59e1b31df3c0ec30ff1e5b0639c8888697cda77`; PR CI run `52526446567` and post-merge main CI run `52526940864` both passed 18/18 required jobs, including macos-15-intel real Chromium process termination and durable unknown-outcome validation. The factory, model, browser, policy and server remain test fixtures; this is not default production provider construction, automatic Task admission/assignment, a background worker, live-provider qualification, authoritative remote reconciliation or deployment evidence.



**Task admission and assignment coordination (current implementation slice):** PR #291 adds typed durable Task priority and required-capability declarations, backward-compatible SQLite defaults, priority-aware `FairTaskScheduler.enqueue_task`, and capability suitability checks in `TaskAssignmentService`; PR #291 CI passed 18/18 and merged as `f1c7b0fa229a9bfcb83333041f0fb7c8a9887fa0`. The current admission coordinator rebuilds a bounded process-local queue from durable READY Tasks, consumes durable Supervisor readiness decisions, requires an injected gate to return version-bound Policy/Resource admission references, and records `task.admission_accepted` atomically with Task assignment. Agent capability declarations are matching metadata only, never authorization. The coordinator does not start workers and is not yet composed into CoreRuntime or an automatic outbox/worker loop. A production Policy Runtime + Resource Governor gate, trusted principal/approval source, and CoreRuntime event-driven composition remain open. Known pre-assignment deferrals release the injected reservation; successful reservations are returned to the host for lifecycle-bound renewal/release and are not yet wired to terminal Task events.


**Evidence boundary:** the Age Work model/tool path is a deterministic in-process model fixture and loopback test-harness composition of existing components; the cross-adapter lease test proves shared resource identity and exclusive conflict, not a production application composition root, deployment, live external model/provider qualification, or a native per-window/tab mapping. PR #282 proves the existing Playwright native-model execution scenario is composed through CoreRuntime test services; Phase 7 remains in progress because adapter-family failure/timeout/cancellation/unknown-outcome reconciliation coverage, authoritative remote reconciliation, production provider composition and deployment acceptance remain incomplete.

**Scope**
- Compose the approved path: model inference → native/MCP tool request → Tool Executor/Policy → selected execution adapter → evidence/result → Task verification.
- Validate routing between local and remote providers without changing the canonical Task contract.

**Acceptance**
- At least one deterministic end-to-end scenario per adapter family.
- Cross-adapter tests prove session/resource ownership and fencing.
- Provider outage, tool failure, adapter disconnect, timeout, cancellation, unknown outcome and recovery are tested.
- No unverified completion claims; independent verification, provenance and abstention remain mandatory.
- Full-scale benchmarks/stress tests remain in final validation, not routine phase CI.

**Exit gate:** one complete model → tool → policy → adapter → evidence → independent verification path passes on GitHub-hosted CI, with failure/recovery and authorization boundaries demonstrated.

## Execution order and change discipline

1. Complete and merge Phase 0 only after the PR's GitHub-hosted checks and documentation review pass.
2. Implement one bounded phase at a time, starting with Phase 1. Do not begin the next phase until its exit gate is evidenced.
3. Each implementation PR contains focused tests, a short evidence summary and only the files required for that phase.
4. No paid API, external account, production deployment, destructive action or irreversible operation without separate explicit approval.
5. No self-hosted runner. No local manual test requirement for the user.
6. Large benchmarks, stress tests and physical desktop/human acceptance are deferred to final validation.
7. The plan is intentionally not a provider/framework shopping list: select concrete releases only when the phase's contract and compatibility tests require it.

## Known open acceptance gates

- Phase 1 is complete. The bounded HTTP and optional official SDK adapters support non-streaming text generation, native tool-call proposal normalization, streaming, structured output and artifact-backed vision input. Streaming was merged in PR #170 and verified by post-merge CI #810; structured output in PR #172 and post-merge CI #820; vision in PR #176 and post-merge CI #826. Read-only model inventory and optional untrusted capability metadata discovery were merged in PR #178 and verified by post-merge CI #830. Deterministic capability-aware routing was merged in PR #179 and verified by post-merge CI #831. All required validation used GitHub-hosted runners and local/loopback fixtures; no paid/live provider was invoked. Native tool-call proposals are now executed only through Phase 2's shared Tool Registry/Executor and Policy Runtime boundary; MCP transport/provider binding remains Phase 3.
- The shared Tool Registry/Executor is implemented for native model tool calls and the bounded MCP provider path; remote MCP server qualification and distributed server-side fencing/reconciliation remain outside the proven local-fixture boundary.
- Playwright Phase 4 has isolated Chromium sessions, explicit origin allowlisting, freshness-bound inspection, click/fill/submit actions, approval-required screenshot and download tools, and a real ToolExecutor → PolicyRuntime → resource lease → OperationJournal E2E path. Screenshot and download bytes are immutable workspace-scoped artifacts with verified readback (PRs #189–#197; GitHub-hosted CI passed). PR #195 verifies the no-replay boundary for an uncertain click; PR #196 invalidates closed/crashed sessions and disconnected browsers before any later tool call. PR #259 adds a disconnect-triggered unknown-outcome reconciliation E2E through the durable RecoveryPlanner. PR #260 separately proves actual Linux/procfs Chromium process termination and fail-closed session invalidation. PR #263 extends this to a real Linux Chromium kill after the click changed page state but before independent post-action observation; the durable ToolExecutor test requires `OUTCOME_UNKNOWN`, rejects same-key replay and requires `RECONCILIATION_REQUIRED`. PR #279 adds cross-platform process-tree termination: Windows provider-level only, macOS provider plus durable ToolExecutor E2E, and Linux durable ToolExecutor E2E. PR #279 CI passed 18/18; post-merge main CI run `52521099189` also passed 18/18. Durable browser-session reconstruction, remote browser-state recovery and physical cross-platform browser acceptance remain open.
- Phase 6 Age Work Task-bound handoff is complete at the cross-repository E2E acceptance boundary (PR #48; evidence and scope limitation are recorded in the Phase 6 section above). Production application composition/deployment remains unproven; do not infer it from the loopback fixture.
- Phase 7 remains in progress. The Age Work native-model → tool → policy → extension → verified evidence → Task terminal lifecycle path is demonstrated by PRs #49 and #51. A test-only CoreRuntime composition regression now drives the existing deterministic native-model → Playwright E2E through the CoreRuntime-created TaskExecutionService and shared TaskLeaseManager/Supervisor services; it does not establish default production provider composition or automatic orchestration. Cross-adapter Chromium arbitration is implemented: Age Work and CUA resolve to the same workspace-scoped exclusive `chromium-browser` / `DESKTOP` resource (Age New PR #247, post-merge CI #52189657398); Age Work's real Task E2E consumes and asserts that contract (PR #52, post-merge main CI #52190310434). The lock is intentionally application-wide because native-window ↔ extension-tab identity is not yet correlated. The CUA native model-coordinator E2E is complete in PR #249, with post-merge CI #1062 passing. PR #261 adds real MCP stdio child-process termination during an approved CUA click and verifies durable `OUTCOME_UNKNOWN`, idempotency replay rejection, and `RECONCILIATION_REQUIRED`; PR CI #52364737399 and post-merge main CI #52369933550 both passed 16/16. PR #266 adds the minimal CoreRuntime composition root for browser-ingress configuration, persistence wiring, Context Graph recovery and listener lifecycle; its PR CI #52379860010 and post-merge main CI #52382887498 passed 16/16 required jobs. PRs #271–#275 add the explicit TaskExecutionService lifecycle, optional CoreRuntime composition through an injected ToolExecutor factory, native model-turn execution through an immutable TaskExecutionBinding, and regression coverage that blocks Task success while any operation remains PREPARED or OUTCOME_UNKNOWN. PR #276 isolates Playwright resource identity across provider restarts; PR #277 proves new resource-lease reacquisition and stale-observation rejection through ToolExecutor; PR #279 proves real process termination on Windows/macOS within the exact platform-specific test scope described above. Post-merge main CI for PR #279 (`52521099189`) passed 18/18. CoreRuntime composes a destination-scoped durable OutboxDispatcher (only `task-supervisor` claims; unrelated destinations remain pending for their own transports) and TaskSupervisor transport. When a host injects a trusted admission gate, startup rehydrates the bounded fair queue from durable READY Tasks, Supervisor readiness decisions feed that queue, and callers can invoke explicit one-step `dispatch_once` and `admit_once` operations. TaskExecutionService publishes RUNNING and terminal Task events; non-ACTIVE Supervisor decisions release the latest persisted admission reservation, with idempotent gate release required for at-least-once delivery. Resource reservation renewal during long-running work remains a host responsibility. This is not a background worker/poller: no automatic loop or Task worker is composed, and no production Policy/Resource gate or production provider construction is supplied by default. Remaining gates include trusted production principal/approval sources, live provider-outage qualification, durable Playwright session reconstruction, trusted remote-state reconciliation, CUA remote process/session recovery, finer-grained browser-window arbitration, and physical macOS/Windows desktop acceptance. The Age Work loopback fixture and CoreRuntime composition root do not establish production deployment or live external-provider qualification.
- Cua Driver's bounded stdio MCP adapter is implemented in PR #207. PRs #208, #212 and #215 subsequently corrected shared desktop resource identity, secret/bundle-ID validation, and added the full ToolExecutor/PolicyRuntime/OperationJournal vertical-slice E2E plus real signed-binary Linux/X11/AT-SPI validation. PR #249 adds the missing native model-coordinator → CUA tool execution E2E, with independent post-action readback and Task/Agent/resource-lease terminal assertions; PR CI #1061 and post-merge main CI #1062 passed. The adapter also exposes approval-bound, exact-window `desktop_set_value_v1` and `desktop_press_key_v1` operations with redaction/readback or bounded key dispatch; current provider tests cover these contracts, while signed-driver Linux/X11 and physical macOS/Windows acceptance must be assessed separately. PR #261 closes the local MCP child-process crash → durable unknown-outcome/no-replay reconciliation gate. Remote CUA desktop-state recovery, process restart and automatic replay remain intentionally unimplemented. Provider-outage qualification and physical macOS/Windows desktop acceptance remain open; the integration remains experimental and opt-in.


#### Playwright action slice (PRs #190–#191 merged, 2026-12-27)

The first isolated Playwright provider slice is merged in PR #189 at `ac23fc3`; its GitHub-hosted CI run #52093382287 passed. It provides isolated Chromium contexts, explicit origin allowlisting, initial navigation and freshness-bound inspection.

`browser_click_v1`, `browser_fill_v1` and `browser_submit_v1` are implemented in PR #190. PR #191 verifies the full ToolExecutor, PolicyRuntime, resource-lease and OperationJournal path with a real isolated Chromium fixture. Actions address only current observation slot references and accessible names; arbitrary CSS/XPath and raw JavaScript are not accepted. Each action requires the exact current revision and snapshot hash plus trusted Task observation binding, resolves to exactly one visible/enabled target, enters ToolExecutor's policy/resource guard, and returns a newer observation with an evidence reference. Sensitive slots and password/email/telephone-like targets are rejected for fill. Form submission is registered as approval-required. Main-frame navigation is restricted to the current origin, including navigation caused by clicking links. Action results that cannot be verified remain subject to ToolExecutor's existing OUTCOME_UNKNOWN handling; they are never automatically replayed. The full ToolExecutor-to-OperationJournal E2E acceptance gate is covered by PR #191; its GitHub-hosted Playwright job passed.


#### Playwright screenshot artifact slice (PR #194 merged, 2026-12-27)

Adds an approval-required `browser_screenshot_v1` tool. Screenshot bytes are returned as a typed provider artifact, not inline base64. The shared ToolExecutor stores the immutable bytes, registers the object and an exact workspace-scoped `tool_invocation` reference in the SQLite artifact catalog, and includes only the reference ID, SHA-256 URI, media type and byte size in the model-visible result. The E2E test reads the PNG back through `ArtifactReadService.open_verified()` with an exact workspace scope. Downloads, durable session recovery and end-to-end unknown-outcome reconciliation remain separate acceptance gates. PR #194 has merged and its GitHub-hosted CI passed.


#### Playwright unknown-outcome boundary (PR #195 merged, 2026-12-27)

The ToolExecutor E2E now injects a deterministic loss of the post-click browser observation after the page has changed. The durable operation is marked `OUTCOME_UNKNOWN`; a repeated delivery with the same idempotency key is blocked by `ToolOperationNotReplayable` rather than replaying the click. This verifies the no-automatic-retry boundary for an uncertain browser side effect. Browser-process crash recovery and durable browser-session reconstruction remain open; they are not implied by this test.


#### Playwright disconnect reconciliation E2E (PR #259)

The durable Playwright ToolExecutor E2E now simulates a Chromium transport disconnect after a real fixture click has changed page state but before independent post-action readback. The provider's browser-disconnected callback invalidates the process-local session; the ToolExecutor journals the side effect as `OUTCOME_UNKNOWN`; replay with the same idempotency key is rejected; and the persisted RecoveryPlanner result is `RECONCILIATION_REQUIRED` with the exact unresolved operation ID. This verifies the synthetic transport-disconnect-to-durable-reconciliation boundary. PR #260 separately verifies actual Linux OS-process termination and fail-closed session invalidation; it does not combine process termination with an in-flight side effect. Session restoration and durable reconciliation after an actual process kill remain open.

#### Playwright OS-process termination acceptance (2026-12-28)

A Linux/procfs-gated provider test identifies the top-level Playwright-launched Chromium process using its Chrome executable name and Playwright-specific remote-debugging-pipe/user-data-dir arguments, terminates that operating-system process with SIGKILL, and waits for Playwright to report the dead browser process as disconnected. Depending on event ordering, the page-close callback may mark the session unavailable before the browser-disconnected callback; both are terminal invalidation paths. It verifies that the existing browser session becomes terminal, later operations are rejected before the side-effect guard, and only a separately created isolated session can launch a fresh browser and navigate. PR #263 extends this acceptance path: after a real fixture click changes page state, it kills the actual Chromium process before independent post-action observation and verifies durable `OUTCOME_UNKNOWN`, rejection of same-key replay, and `RECONCILIATION_REQUIRED`. PR #264 accepts either valid terminal callback reason (`browser_disconnected` or `page_closed`) to account for Playwright event ordering. This proves Linux process-kill containment and durable no-replay reconciliation; it does not claim Windows/macOS process-kill acceptance, persistent session restoration, remote browser-state recovery, or automatic replay.

#### Playwright crash fail-closed slice (PR #196 merged, 2026-12-27)

A page close, renderer crash or Chromium disconnect invalidates the affected process-local browser session. The provider rejects subsequent tool calls before entering the side-effect guard and explicitly requires a new isolated session; it does not silently relaunch a tab or replay the last action. A new browser process may be started for a newly created session, while existing sessions remain terminal. This is fail-closed containment, not durable recovery: if a crash occurs after a side effect begins, ToolExecutor's existing conservative `OUTCOME_UNKNOWN` handling remains authoritative and no automatic retry is permitted. Persistent session restoration and a full reconciliation E2E remain open.


#### Playwright download artifact slice (PR #197 merged, 2026-12-27)

Adds approval-required `browser_download_v1`, which can only target a non-sensitive link present in the exact current BrowserObservation revision and snapshot hash. Downloads are accepted only from explicitly allowlisted HTTP(S) origins, capped at 5 MiB, read from Playwright's completed temporary download file, and emitted as typed binary artifacts. Filenames are reduced to a bounded basename and sanitized; MIME is conservatively recorded as `application/octet-stream`. The shared ToolExecutor persists the bytes and exposes only the workspace-scoped artifact reference metadata. The E2E fixture verifies the downloaded bytes by reading the registered artifact through `ArtifactReadService.open_verified()`; download execution requires a per-action approval. Redirects or links to non-allowlisted origins are rejected by the browser request route and post-download origin check. Timeout or failure after the click remains an `OUTCOME_UNKNOWN` side effect and is never automatically replayed.


#### CUA Driver release and integration readiness review (2026-12-27)

**Pinned implementation candidate:** `cua-driver-rs-v0.79.3` (tag commit `eef1c31fdd28bd0d842539c8e2a903ccd8b0619c`). The integration uses the signed upstream Linux x86_64 binary archive, not the PyPI wheel. GitHub-hosted CI verifies the archive SHA-256, Sigstore bundle SHA-256, and GitHub Actions certificate identity before extraction. The newer `cua-driver-rs-v0.87.0` release published 2026-12-27 is still marked prerelease and its generated contract manifest explicitly sets `experimental: true` (`contract_version=0.12.0`). Do not upgrade the pinned production candidate to this prerelease until the release channel stabilizes and its binary, manifest and live schemas are independently requalified.

**License boundary:** default Cua Driver is MIT. The optional `cua-perception` extension includes an AGPL-3.0-only OmniParser component and is explicitly excluded from Age New integration; visual observation must use the base driver's supported accessibility/screenshot outputs unless separately reviewed and approved.

**Transport/process model:** Cua Driver exposes MCP over stdio (`cua-driver mcp`). Windows/Linux MCP process owns its runtime and ends on stdin EOF; macOS MCP proxies to the installed `CuaDriver.app` so Accessibility and Screen Recording permissions retain app identity. Age New's existing `MCPClientRuntime` already supports stdio parameters, but requires an absolute, existing executable path. CUA's `standard` permission mode permits input to every app; Age New must launch it in `bounded` mode with an approved capability manifest and exact app/window scope. Foreground delivery must never be selected automatically.

**Adapter boundary required:** do not expose CUA's remote schemas directly as trusted Age New tools. Use a CUA-specific provider over the existing MCP transport with a locally authored allowlist of exact tool names/schemas and local action/risk policies. It must normalize the same exact desktop/window target into one shared resource ID across observation and action tools; the generic `MCPToolProvider` currently includes the tool name in its resource identity, so using it unchanged would not prove cross-tool single-controller exclusion. CUA screenshots/images must be converted to bounded typed artifacts, not embedded as unbounded model-visible content. CUA's tool result `verified/effect` metadata is evidence input, not a substitute for Age New's independent post-action observation.

**CI evidence:** the signed Linux x86_64 Cua Driver 0.79.3 binary now runs on GitHub-hosted Linux/X11 with Xvfb, D-Bus/AT-SPI and a deterministic fixture application. PR #215's real-driver validation exercises an actual background click/readback and rejects an unapproved X11 window. This proves that bounded Linux fixture path only; it is not physical desktop acceptance or cross-platform proof. No self-hosted runner is permitted.

**Implementation status (PRs #207–#215 merged):** use the signed GitHub Linux binary archive rather than the unsigned PyPI wheel. CI pins and verifies the archive and its Sigstore bundle, then launches `cua-driver mcp --direct --legacy-mcp --text-only` over the existing `MCPClientRuntime`. The private stdio process receives a generated bounded capability manifest with an exact executable/bundle allowlist, `launch: false`, `terminate: deny`, and `desktop.display: false`. Age New adds a distinct DESKTOP resource lease keyed to the host-selected process/window identity, bounded fresh accessibility observations, and approval-required background clicks using current element tokens. The provider does not expose remote schemas, desktop-wide app enumeration, arbitrary coordinates, keyboard or clipboard tools. The 0.79.3 API contract remains experimental and the optional integration is not production-ready; physical macOS/Windows acceptance and durable crash recovery/reconciliation remain open.


#### Cua Driver bounded MCP adapter implementation (PR #207 merged, 2026-12-27)

The integration no longer installs the PyPI wheel. It requires an explicit absolute Cua Driver binary path and checks that `--version` reports `0.79.3`. The GitHub-hosted validation downloads the upstream Linux x86_64 binary archive and Sigstore bundle, checks both pinned SHA-256 digests, and verifies the archive against the upstream release workflow identity before extraction. The optional `cua` extra adds only `mcp==2.4.1`; Cua Driver itself remains an externally supplied signed binary. The manifest allowlist contains exactly `start_session`, `end_session`, `list_windows`, `get_window_state`, and `click`; `list_apps` and desktop-wide display observation are excluded. No direct SDK standard-mode constructor or generic MCP forwarding is used.


#### CUA desktop resource identity correction (PR in progress, 2026-12-27)

The first adapter revision keyed the durable resource lease by logical CUA session ID. That allowed two independent Age New sessions to acquire different leases for the same physical PID/window pair. The correction changes the resource identity to a stable host-local `(pid, window_id)` target so all logical sessions for one native window contend for the same `DESKTOP` resource lease. A focused regression opens two independent CUA sessions against the same window and asserts identical resource identity. PR #215 also verifies the shared resource lease through the ToolExecutor E2E; this multi-session same-window exclusion gate is now covered.


#### CUA ToolExecutor vertical-slice E2E (PR in progress, 2026-12-27)

Adds an end-to-end local-fixture test that registers the bounded CUA provider in ToolRegistry and executes an accessibility inspection plus approval-bound click through ToolExecutor, PolicyRuntime, shared/exclusive DESKTOP resource leases, fencing and OperationJournal. The initial inspection now enters the fenced resource guard as well; resource-scoped read operations must satisfy the same lease-publication contract as actions. The click continues to require a fresh observation, exact target reference and approval, then performs independent post-action accessibility readback. The real signed-binary Linux/X11/Xvfb test is now part of the required GitHub-hosted CI acceptance path and passed on PR #215 and post-merge main.


#### CUA runtime hardening (PR #211, 2026-12-27)

The provider now requires the SHA-256 digest of the extracted Cua Driver executable and checks it before launching the MCP child, in addition to the pinned 0.79.3 version. The CI job exports this digest only after verifying the signed upstream archive. The child environment is allowlisted; CUA telemetry is disabled; CUA_HOME and XDG state use a temporary isolated directory. Resource-scoped inspection enters the fenced guard and is bounded by the Task deadline. Clickable target references are emitted only for enabled, non-sensitive elements with a recognized interactive role and a valid CUA token. The post-click independent observation remains inside the same exclusive guard. The ToolExecutor E2E proves the successful inspection/click/readback path and conservatively reports an unknown outcome if either driver confirmation or independent state change is missing. Durable unknown-outcome reconciliation and physical macOS/Windows desktop validation remain separate acceptance gates.


#### CUA input isolation and platform acceptance (verified 2026-12-27)

The Age New provider always sends `delivery_mode: "background"` for its desktop click and does not automatically escalate to foreground input. It binds the action to the exact PID/window, requires a fresh accessibility token, and accepts success only when Cua Driver reports `effect="confirmed"` and an independent post-action observation shows a state change. Otherwise the result is unknown; no blind retry is issued.

The pinned upstream source is Cua Driver `0.79.3`, tag commit `eef1c31fdd28bd0d842539c8e2a903ccd8b0619c`. On Linux/X11, the background path can use a separate XI2 master keyboard/pointer and `uinput` slave devices, keeping the agent's input focus separate from the core physical keyboard focus. Cua Driver also includes owner-incarnation tracking and startup orphan recovery for these MPX pairs. The default lifecycle pools master pairs rather than removing them, because upstream documents desktop/toolkit crashes on hierarchy removal; this is not equivalent to immediate device deletion after every session.

Wayland does not provide general arbitrary non-focused-window input. Its `libei` path targets compositor input focus, so the provider must treat unsupported background targeting as a refusal rather than claiming physical-input isolation. Windows and macOS have PID/window-targeted background routes as well as global HID/foreground routes; Age New must not automatically select global HID or foreground delivery for background work.

**Acceptance still required:** physical user keyboard/mouse activity must be exercised concurrently with an agent task on each supported OS; focus, foreground-window and physical-cursor preservation must be independently observed; agent-process termination must verify cleanup/reclamation without stealing or dropping the user's input. Linux/X11 fixture CI is evidence for that fixture path only, not a substitute for physical macOS/Windows or Wayland acceptance.


#### Durable tool-operation envelope (implemented; reconciliation remains open)

The canonical `tool.operation_prepared` event carries a non-secret execution envelope alongside the durable operation record. `OperationExecutionEnvelope` verifies the event type, Task and operation identity, idempotency key, argument digest, policy decision reference, attempt binding and tool identity against the journal row. The CUA ToolExecutor E2E reads the envelope and asserts provider/configuration identity, capability/action, exact resource and fencing lease, observation revision, and a hash of the approval reference; raw arguments, approval tokens, target references, session IDs, field values and key values are excluded. This supplies durable provenance for adapter-specific reconciliation; it does not itself reconcile, retry, or reopen an `OUTCOME_UNKNOWN` operation.

#### Bounded desktop keyboard input (implemented; CI contract coverage present)

The CUA adapter adds two approval-bound, exact-window tools:
- \`desktop_set_value_v1\` targets only enabled, non-sensitive editable accessibility elements. It requires a current element token and CUA's confirmed effect plus exact independent value readback. The field value is then redacted from subsequent observations and operation evidence; only the length and verification status are returned.
- \`desktop_press_key_v1\` targets an observed interactive element and sends a bounded key vocabulary with only \`primary\` and \`shift\` modifiers. \`primary\` maps to Ctrl on Linux/Windows and Command on macOS. It always requests \`scope=window\` and \`delivery_mode=background\`; application/OS exit shortcuts and global/foreground input are not exposed. The result reports confirmed key dispatch, not application-level success. An unconfirmed outcome is not retried.

Both tools pass through ToolRegistry, ToolExecutor, PolicyRuntime approval and revalidation, the exclusive DESKTOP resource lease/fencing guard, and the durable non-secret OperationJournal envelope. The provider does not expose CUA's unrestricted raw \`type_text\` tool. Browser text entry remains the Playwright adapter's responsibility; native desktop fields use the semantic \`set_value\` API and discrete key events use \`press_key\`.

**Input modality distinction:** these are software-generated, window-scoped input operations, not a promise that every OS enumerates a separate virtual HID device. Cua Driver's Linux/X11 path can use XI2 MPX plus \`uinput\`; Wayland background input is compositor-dependent and may be unavailable. Windows uses its documented window-targeted/synthetic input paths; macOS uses Accessibility/CoreGraphics paths. This provider does not install a Windows VHF kernel driver or create a macOS CoreHID virtual device. True OS-enumerated HID devices remain a separate optional platform integration requiring driver/entitlement/signing and physical-device validation.

**Acceptance:** deterministic provider tests and ToolExecutor/PolicyRuntime/OperationJournal E2E cover text-value redaction, key scope and approval. The signed CUA Linux/X11 fixture test verifies text entry and attempts a window-scoped Enter dispatch, explicitly accepting only a confirmed dispatch or a classified unknown/refused outcome without retry. Physical macOS/Windows and compositor-specific Wayland acceptance remain pending; no cross-platform success claim is made.

#### CUA transport failure and typed outcome follow-up (PRs #255–#257)

PR #255 adds a durable ToolExecutor/OperationJournal E2E for an ambiguous MCP acknowledgement timeout: the operation is persisted as `OUTCOME_UNKNOWN`, the CUA provider invalidates its shared sessions, duplicate delivery is blocked, and RecoveryPlanner requires reconciliation. PR #256 maps definite pre-dispatch refusals to `ToolExecutionNotDispatched` and ambiguous dispatch/readback failures to `ToolExecutionOutcomeUnknown` with bounded machine-readable codes; it never retries an uncertain action. PR #257 adds a provider-level regression for an MCP connection disconnect, complementing the timeout case and asserting that every logical session sharing the failed runtime is invalidated. These tests do not establish recovery of the remote desktop process or physical-device acceptance; those remain release gates.


#### Core Runtime application lifecycle composition (PR #266 merged, 2026-12-28)

PR #266 adds `CoreRuntime` as the minimal application composition root for the current browser-ingress service: validated environment configuration, journal/database construction, database initialization and journal replay, Context Graph recovery before listener construction, HTTP ingress server lifecycle, and idempotent listener shutdown. The existing `python -m age_new.browser_ingress` entrypoint remains compatible; the `age-new` console script is now the Docker entrypoint. Configuration and startup failure ordering have focused tests. PR CI #52379860010 and post-merge main CI #52382887498 both passed 16/16 required jobs, including the `macos-15-intel` IOHID validation. This establishes the current ingress composition root, not a full composition of all approved adapters or a production deployment. The follow-up Core Runtime health contract reports lifecycle readiness (`starting`, `ready`, `stopping`, `stopped`, or `failed`) through a loopback-only `/health` route; it intentionally does not claim database/provider dependency health or production deployment readiness.

#### CUA MCP child-process crash reconciliation E2E (PR #261 merged, 2026-12-28)

The MCP client now normalizes SDK/AnyIO exceptions raised when a tool call loses its transport into a typed `MCPClientTransportError`; cancellation and bounded timeouts retain their existing distinct outcomes. The CUA provider treats this transport failure as a shared-runtime failure and invalidates every logical desktop session bound to that MCP process. The dedicated CUA ToolExecutor E2E routes its ambiguous click through a real MCP stdio child process whose fixture exits at the OS process level after receiving the click and before returning a result. The test then requires durable `OUTCOME_UNKNOWN`, rejects replay with the same idempotency key, and verifies `RecoveryPlanner` returns `RECONCILIATION_REQUIRED`. This proves local child-process termination containment and durable no-replay reconciliation; it does not prove remote desktop-state recovery, process restart, or automatic action replay.


#### Core Runtime Agent/Task service composition (PR #269 merged, 2026-12-28)

PR #269 composes the existing `AgentRuntime`, `TaskAssignmentService`, `TaskSupervisor` and `TaskSupervisorTransport` over the same initialized SQLite database and exposes the immutable service bundle only while Core Runtime is `ready`. Composition occurs after durable-store initialization/journal replay and Context Graph recovery, and before ingress listener construction; a composition failure marks the runtime failed and prevents listener startup. Browser ingress now receives the shared application-level `AgentRuntime` instead of constructing separate instances, and rejects an AgentRuntime bound to a different database. The runtime clears service access during shutdown. PR #269 required CI run #52390768733 passed 16/16 jobs; merge commit is `18be05198d7b4107bf5879dcfbd825f53042979c`. Post-merge main CI run #52394019790 passed all 16/16 required jobs, including macOS IOHID and Windows Raw Input validation.

This is dependency composition only. It does **not** add a background worker or polling loop, assign Tasks automatically, execute Tasks, change TaskSupervisor authority, compose all approved provider adapters into Core Runtime, or establish production deployment/readiness. The next execution-integration slice must use the existing Task Runtime, ToolExecutor, PolicyRuntime, lease/fencing, operation journal and reconciliation contracts; it must not introduce parallel execution or authorization paths. Existing Playwright, CUA and Age Work execution paths remain distinct and retain their established session/resource ownership constraints.

#### Core Runtime explicit Task execution composition (PR #272)

PR #271 adds the explicit synchronous `TaskExecutionService` over the durable Task lease, ToolExecutor, OperationJournal and Supervisor outbox contracts. PR #272 composes that service into the Core Runtime service bundle only when an application explicitly supplies a `ToolExecutor` factory. The factory receives the Core Runtime's exact initialized SQLite database and shared `TaskLeaseManager`; composition rejects an executor bound to another database or lease manager and fails startup before listener construction. Without the factory, the runtime exposes no Task execution service. This preserves the default ingress-only startup and does not instantiate model/provider adapters, register tools, start a worker/poller, assign Tasks automatically, or enable production deployment. Execution remains explicit and all tool side effects remain behind the existing ToolExecutor/PolicyRuntime boundary.

#### Native model-call execution through TaskExecutionService (PR #273)

PR #273 adds an explicit execution callback to `NativeToolCallCoordinator` while preserving its default direct-`ToolExecutor` behavior. `TaskExecutionService.run_model_turn()` verifies the active Task lease/state, requires the coordinator to share the exact same ToolExecutor, and routes every model-proposed tool invocation back through `TaskExecutionService.execute_tool()`. The callback rejects a context bound to any other Task lease before delegation; ToolExecutor remains the only policy, resource-fencing, journal and provider side-effect boundary. The Playwright native-model E2E now uses the TaskExecutionService for model/tool rounds and terminal verification, with Supervisor delivery through the durable outbox. This remains an explicitly invoked synchronous path: no worker, automatic Task admission/assignment, model construction, or automatic retry is introduced.

#### TaskExecutionService model-call boundary hardening (PR #274)

PR #273's first implementation accepted a generic callable for model-proposed tool execution. PR #274 removes that extension point: `NativeToolCallCoordinator` now accepts only a `TaskExecutionBinding` created by `TaskExecutionService`, verifies it is bound to the exact same `ToolExecutor`, and delegates each call through that binding. The binding is scoped to one RUNNING Task, lease ID and fencing token, and rejects a context from any other lease before delegation. Without a binding, the coordinator retains its original direct-`ToolExecutor` path. This closes the generic callback bypass surface without adding another authorization or side-effect executor.

#### Task completion unresolved-operation guard regression (PR #275)

PR #275 adds a focused TaskExecutionService regression proving that even a complete set of independent passed verifications cannot transition a Task to SUCCEEDED while any durable operation remains PREPARED or OUTCOME_UNKNOWN. The test advances one operation from PREPARED to OUTCOME_UNKNOWN and confirms both states block completion while the Task remains RUNNING. Terminal FAILED/CANCELLED/SUCCEEDED operation outcomes remain distinct from unresolved side effects; reconciliation is still required before Task success.


#### Playwright provider restart resource isolation (bounded regression coverage)

The Playwright adapter now scopes each browser resource identity to both the logical `BrowserSessionId` and a fresh provider-runtime incarnation ID. A restarted provider therefore cannot accidentally reuse a durable resource lease from the previous process, even if a caller explicitly supplies the previous session ID. Browser contexts and observations remain process-local and are never reconstructed from persisted state. The focused provider regression opens a session, captures an observation, creates a second provider with the same logical session ID, verifies that the resource identity changes, and proves the old observation is rejected before the side-effect guard. This does not restore cookies, storage, page state or pending operations, and it does not replay navigation or any prior operation. The new session still requires its own resource lease under the current Task lease/fencing context and a fresh navigation/observation. The provider-level test covers provider identity and stale-observation rejection; the subsequent bounded E2E section below adds ToolExecutor restart and durable resource-lease reacquisition coverage.


#### Playwright provider restart with durable resource reacquisition (PR #277 merged, 2026-12-29)

The provider-restart regression is extended through the real `ToolExecutor` path. The test retains the original Task lease and old durable resource lease, closes the first provider, then opens a new provider using the same logical `BrowserSessionId`. It proves that the new runtime derives a different `ResourceId`, acquires a distinct exclusive `BROWSER_TAB` resource lease against the same current Task lease/fencing token, and leaves the old resource record intact without rebinding it. The same proposal paired with the old resource lease is rejected by ToolExecutor before provider invocation. A subsequent model-style fill proposal carries the previous provider's observation and the new resource lease. The new provider rejects it while its observation state is empty; an instrumented provider guard confirms that the side-effect guard was never entered. The ToolExecutor conservatively journals this post-invocation rejection as `OUTCOME_UNKNOWN`; the test does not reinterpret it as a confirmed no-dispatch result or retry it. The new session must navigate and produce its own observation before any browser action can proceed.

PR #277 is merged at `7e7f2afc23471d309397bdcc4679261119a9f0b4`. Its PR CI passed 16/16 required jobs, and post-merge main CI run `52517519148` passed 16/16 required jobs, including macOS IOHID. This is a local deterministic Playwright/SQLite E2E, not a production process supervisor test. It validates provider incarnation identity, durable resource reacquisition and stale-observation containment through the canonical executor. It does not restore browser state, cookies, storage or pending operations, and it does not prove remote browser-process recovery.


#### Playwright cross-platform process-termination acceptance (PR #279 merged, 2026-12-29)

The provider-level E2E locates exactly one top-level Playwright Chromium process by executable name, private remote-debugging pipe and Playwright profile arguments, then terminates its process tree using the cross-platform psutil API. Dedicated GitHub-hosted Windows and macos-15-intel jobs execute real process termination; the macOS job also runs the durable ToolExecutor E2E. The full durable ToolExecutor/SQLite test remains on Linux and macOS. The Windows job intentionally stops at provider-level containment because the current persistence package imports the POSIX-only fcntl module, so the durable E2E cannot currently import on Windows; this PR does not broaden into a persistence-locking portability change. Across the applicable durable E2E runs, acceptance requires the browser connection and session to become terminal, the already-applied click to remain an observed external effect, the durable operation to be OUTCOME_UNKNOWN, same-key replay to be rejected, and RecoveryPlanner to require reconciliation. The provider-level Windows test verifies process death, terminal session invalidation, refusal of further action, and fresh-session isolation. No browser-state restoration or automatic replay is claimed. Tests fail closed if they cannot identify exactly one matching Playwright browser process; they never kill an arbitrary Chrome instance. PR #279 merged at `92bbc3262d43a025327e209b50d48ad7fa79bb47`; PR CI and post-merge main CI run `52521099189` both passed 18/18 jobs. Windows acceptance is provider-level only because the current persistence package imports POSIX-only `fcntl`; macOS and Linux cover the durable ToolExecutor/SQLite path.

#### Playwright navigation timeout and executor unknown-outcome boundary (PR #284 merged, 2026-12-29)

A deterministic loopback browser-provider test delays the navigation response after the HTTP request has reached the fixture, then verifies that the configured Playwright navigation deadline expires, the policy side-effect guard was entered, and no synthetic post-navigation observation is produced. A complementary ToolExecutor regression raises a raw adapter TimeoutError after a simulated side effect has crossed the guard; it requires a durable OUTCOME_UNKNOWN record, RecoveryPlanner disposition RECONCILIATION_REQUIRED, and same-key redelivery to return the existing unresolved operation without a second provider invocation. PR #284 (`f16ba09e187e8c0b23a433efa0504201ddf95403`) merged as `fbdd592dcc5986d196fe464ac8fd573027d03d8f`; PR CI run `52528900624` and post-merge main CI run `52529231913` both passed 18/18 required jobs. These are provider-level and executor-boundary tests, not a combined live Playwright/ToolExecutor timeout E2E. They do not add a remote reconciler or authorize retry. The existing CUA MCP timeout/process-disconnect tests remain separate adapter-specific evidence.


#### CoreRuntime-composed native model → Playwright execution E2E (PR #286 merged, 2026-12-29)

The existing native model-tool-call Playwright E2E now obtains its `TaskExecutionService` from a started `CoreRuntime`, rather than manually constructing the service. The test injects the same initialized SQLite database and tombstone journal, supplies an explicit test `ToolExecutor` factory and inert ingress server, and asserts that CoreRuntime exposes the exact shared database, `TaskLeaseManager` and `ToolExecutor` instances. The Task transitions from ASSIGNED to RUNNING through `TaskExecutionService.start()`; the native coordinator uses the exact executor instance composed by CoreRuntime. The remainder of the deterministic model-proposal → Policy/ToolExecutor → Playwright → independent-verification → Task completion path remains covered by the existing E2E.

PR #286 merged at `03b1f8984ffcf4122c3daa6c177f25a32a3e37a5`. PR CI run `52535079065` and post-merge main CI run `52536379165` both passed 18/18 required jobs, including Windows and macos-15-intel process-termination validation. The unit/regression job passed 828 tests; two Context Graph stress steps were skipped according to the workflow's existing policy. This proves deterministic test composition and the exercised local Playwright/SQLite execution path. It does not prove production CoreRuntime provider construction, production principals or approval configuration, external live-provider qualification, distributed fencing, remote reconciliation/recovery, physical desktop acceptance or deployment readiness. No runtime code, dependency, API or normative architecture contract changed in PR #286.


#### CoreRuntime Supervisor-driven Task admission composition (main 6f070724a6c7)

The current main implementation composes the optional `TaskAdmissionCoordinator` with the shared durable Task repository, fair scheduler, `TaskAssignmentService`, `TaskSupervisorTransport`, and destination-scoped `OutboxDispatcher`. When the host supplies a trusted `TaskAdmissionGate`, startup rehydrates READY Tasks across the configured workspace; Supervisor `READY_FOR_ADMISSION` decisions enqueue only their durable ready IDs; explicit `admit_once` evaluates the gate and assigns at most one compatible Agent. Admission evidence and assignment are journaled through the existing Task assignment transaction. Non-ACTIVE Supervisor decisions release the latest persisted admission reservation, and the CoreRuntime E2E verifies terminal Task completion releases the gate reservation after Outbox delivery. Scheduler queue capacity, task priority, Agent capability suitability, lease TTL bounds, destination isolation, and legacy admission-event compatibility have focused regressions. Main CI run `52554443602` completed **18/18 jobs successfully**, including the unit/regression suite, Windows Raw Input, macOS IOHID, Linux CUA desktop, Playwright process termination on Windows/macOS, and the cross-repository Age Work bridge.

This remains explicit one-step orchestration: `dispatch_once` and `admit_once` do not start a background worker, construct production Policy/Resource gates, create trusted production principals/approvals, or supply a model/task handler. Long-running admission reservations can now be renewed through an explicit host-invoked API coordinated with the durable Task lease heartbeat (PRs #297–#299; details below); the host remains responsible for scheduling those calls and invoking execution. No production deployment or live external-provider qualification is implied.


#### Admission reservation renewal and coordinated Task lease heartbeat (PRs #297–#299 merged, 2026-12-30)

PR #297 adds optional admission-gate reservation renewal and a durable `TaskAdmissionCoordinator.renew_reservation(...)` path. Renewal is restricted to ASSIGNED/RUNNING Tasks, requires timezone-aware extending expiry and current durable admission evidence, calls the injected gate outside the database transaction, then journals `task.admission_renewed`. The latest accepted/renewed evidence is used for terminal release. If persistence fails after the external gate renews, the coordinator attempts compensating release and surfaces cleanup failure rather than claiming success. PR #297 PR CI passed 18/18 jobs.

PR #298 adds `CoreRuntime.heartbeat_task_and_renew_admission(...)` to coordinate Task lease/fencing validation, Task lease heartbeat, Task/evidence identity matching, and admission renewal bounded by the renewed lease expiry. The call is explicitly host-invoked; it does not introduce a background heartbeat worker. If admission renewal fails after the Task lease heartbeat succeeds, the lease can remain extended, as documented and tested. PR #298 (`d84d138fc340c913d56c81d34528fc9c89dd7d8d`) PR CI run `52608125929` passed 18/18 jobs.

PR #299 closes a concurrent renewal race: the durable evidence snapshot is compared in the append transaction so two renewals based on the same stale evidence cannot both commit merely because the gate retains a stable reservation reference. A losing same-reference renewal does not release the reservation now owned by the winner. The deterministic concurrent regression is included in the unit/regression suite. PR #299 (`4e2e73d43212ea49e0bf25874a9c1476989f9300`) passed 18/18 PR CI jobs, including 847 unit/regression tests (run `52611645859`); post-merge main CI run `52612086706` also passed 18/18 jobs.

These changes add explicit renewal primitives and race protection, not autonomous renewal scheduling or production gate construction. Trusted production principal/approval sources, production Policy/Resource gate composition, host scheduling/worker invocation, live external-provider qualification, remote reconciliation, distributed fencing, physical desktop acceptance and deployment remain open. No normative architecture contract or dependency changed.

#### Coordinated heartbeat expiry prevalidation (PR #301 merged, 2026-12-29)

PR #301 closes a side-effect ordering gap in `CoreRuntime.heartbeat_task_and_renew_admission(...)`. Previously, the Task lease heartbeat could be persisted before the coordinator rejected an admission expiry later than the renewed lease expiry. `TaskLeaseManager.heartbeat(...)` now accepts an optional timezone-aware `required_until` bound and validates the computed lease expiry against it before persistence. CoreRuntime passes the requested admission expiry into that prevalidation path, so an impossible coordinated renewal is rejected without changing the durable Task lease version or expiry. Focused TaskLeaseManager and CoreRuntime regressions prove the no-mutation guarantee.

PR #301 GitHub-hosted CI run `52613912539` passed all 18 jobs, including the unit/regression suite and platform/provider validation. The squash merge commit is `7abfd4c18c6058f78f1bd7a07deea95d3daa0e95`. Post-merge `main` CI run `52615813642` completed successfully with 18/18 jobs, including unit/regression, macOS Intel Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, Docker Compose, provider, MCP, and Age Work bridge validation. This is a bounded correctness fix only: no background worker, autonomous scheduler, new dependency, provider, or architecture contract was added.

#### Admission renewal cleanup scope hardening (PR #303 merged, 2026-12-30)

PR #303 hardens the invalid-renewal cleanup path in TaskAdmissionCoordinator.renew_reservation(...). Cleanup is now restricted to a distinct reservation reference returned for the original Task/workspace scope. Evidence that identifies a foreign Task/workspace is never passed to the release callback, and invalid in-place evidence does not release the reservation represented by the current durable evidence. Focused regressions cover both foreign-scope and invalid in-place renewal evidence.

PR #303 (b38f47af845af96f648078214542705c185bab7c) passed all 18 GitHub-hosted PR CI jobs, including macOS Intel Playwright process termination and macOS IOHID validation. Squash merge commit: 659380649860e898fbf45abab4b7d437ef16a478. Post-merge main CI run `52620730928` for documentation-updated `main` commit `1ae23b46040605c42ea977aa1716a065b3864aa8` completed successfully with 18/18 jobs, including unit/regression, macOS IOHID, Windows Raw Input, macOS Intel and Windows Playwright process termination, Playwright browser validation, Linux CUA desktop, MCP/provider, Docker Compose, and Age Work bridge checks. This is a bounded error-path safety fix only; no architecture, API, dependency, provider, worker, or workflow changes were introduced.

#### Admission evaluation cleanup scope hardening (PR #306 merged, 2026-12-30)

PR #306 closes the analogous invalid-evidence cleanup boundary in `TaskAdmissionCoordinator.admit_next()`. If the injected admission gate returns evidence for a different Task or workspace, the coordinator now rejects it without passing that foreign evidence to the host gate's release callback. Compensating release remains available only when the returned evidence is demonstrably scoped to the Task and workspace currently being admitted. The regression verifies that foreign evidence is not released, the durable Task remains READY, and no Task lease is created.

PR #306 PR CI run `52624716826` completed 18/18 jobs successfully. Squash merge commit: `7b6a6407c29e1cd01510c87261583fa43e40c9a5`. Post-merge main CI run `52626737134` completed 18/18 jobs successfully, including unit/regression, macOS IOHID, Windows Raw Input, macOS Intel and Windows Playwright process termination, Playwright browser, Linux CUA desktop, MCP/provider, Docker Compose, and Age Work bridge validation. This is a bounded admission error-path safety correction; no architecture, API, dependency, worker, or workflow change was introduced. Production gate construction, trusted principal/approval sources, host worker scheduling/execution, authoritative remote reconciliation, distributed fencing, physical desktop acceptance, and deployment remain open.


#### Task model-turn single-flight protection (PR #309 merged, 2026-12-30)

PR #309 closes an in-process cancellation-lifecycle race in `TaskExecutionService.run_model_turn(...)`. Concurrent model/tool loops for the same Task through one service instance could share the same registered cancellation token; when the first caller returned, it could unregister the token while the overlapping call was still active. The service now claims a per-Task single-flight slot before token registration and releases that slot in `finally`; a second active model turn for the same Task is rejected. The cancellation registry's existing idempotent registration semantics are unchanged. A focused regression verifies duplicate claim rejection and claim release after completion.

PR #309 GitHub-hosted CI run `52628540461` passed 18/18 jobs. Squash merge commit: `00f598b9f01d72e99ab89105f190f67654bf1367`. Post-merge main CI run `52629001026` passed 18/18 jobs, including the unit/regression suite and macOS Intel Playwright process-termination validation. The broad Context Graph stress steps were skipped by the workflow conditions. This guard is in-process and scoped to one TaskExecutionService instance; it does not claim distributed or cross-process single-flight coordination. No worker, provider, dependency, policy, or normative architecture change was introduced.


#### Task lease expiry bounded by the Task contract deadline (PR #311 merged, 2026-12-30)

PR #311 caps leases issued by `TaskAssignmentService` and `TaskLeaseManager.acquire(...)` at the authoritative Task contract deadline. `TaskLeaseManager.heartbeat(...)` applies the same cap to renewals, rejects a deadline that leaves no renewal window, and checks `required_until` against the capped expiry before persistence. The latter preserves the no-mutation guarantee for coordinated admission-renewal heartbeats when the requested reservation expiry cannot fit within the Task deadline.

Focused regressions cover assignment and direct acquisition expiry caps, heartbeat expiry capping, and rejection without changing the durable lease version or expiry. The test fixtures create immutable Task contracts with deadlines at construction time; they do not mutate persisted Task contracts. PR #311 GitHub-hosted CI run `52631178125` passed 18/18 jobs, including the unit/regression suite. The broad Context Graph stress steps were skipped by workflow conditions. Squash merge commit: `101f60444a73fb0521d39033bf22c5c93aea6ba4`. Post-merge main CI run `52633867392` completed successfully with 18/18 jobs, including the unit/regression suite, macOS Intel Playwright process termination, Windows Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, Docker Compose, provider, MCP, and Age Work bridge validation. The broad Context Graph stress steps were skipped by workflow conditions.

This is a bounded lease-lifetime correctness fix. It introduces no architecture, schema, dependency, provider, policy, worker, or scheduling change. Production identity/approval sources, production admission-gate composition, host-owned execution lifecycle, authoritative remote reconciliation, distributed fencing, physical desktop acceptance, and deployment remain open.


#### Lease and execution clocks sampled after SQLite writer-lock acquisition (PR #313 merged, 2026-12-30)

PR #313 removes a time-of-check/time-of-use gap caused by sampling the injected clock before opening a SQLite write transaction. Because `SQLiteDatabase.transaction()` acquires `BEGIN IMMEDIATE`, writer-lock contention can delay entry into the transaction; a pre-lock timestamp could therefore authorize assignment, lease acquisition/renewal, lease validation, or execution after the Task deadline or lease expiry had already elapsed.

TaskAssignmentService now samples time after entering its transaction. TaskLeaseManager does the same for acquire, heartbeat, validate, release, and bounded expiry processing. ResourceLeaseManager does the same for acquire, validate, renew, release, and bounded expiry processing; its publication guard already sampled time after acquiring the writer lock. TaskExecutionService start and complete now sample time inside their write transactions as well. This keeps deadline, lease-expiry, and release-status decisions anchored to the serialized transaction boundary.

Deterministic regressions advance injected clocks after transaction entry to model lock wait and verify that Task assignment, Task lease acquisition/validation/heartbeat, resource lease acquisition, and Task start reject stale-time authorization. The heartbeat regression also verifies no durable lease mutation on rejection. PR #313 GitHub-hosted CI run `52635675266` passed 18/18 jobs; the broad Context Graph stress steps were skipped by workflow conditions. Squash merge commit: `51d9431a9a2ccac62126bca3cef1cbc876bb499f`. Post-merge main CI run `52636109477` completed successfully with 18/18 jobs, including unit/regression, macOS Intel and Windows Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, provider/MCP, Docker Compose, and Age Work bridge validation. Broad Context Graph stress steps were skipped by workflow conditions.

This is a local transaction-time correctness correction, not distributed fencing. It adds no schema, dependency, provider, policy, worker, scheduler, or architecture change. Production identity/approval sources, production admission-gate composition, host-owned execution lifecycle, authoritative remote reconciliation, distributed fencing, physical desktop acceptance, and deployment remain open.


#### Admission reservation expiry caps Task assignment lease (PR #315 merged, 2026-12-30)

PR #315 closes a lease/reservation lifetime mismatch in TaskAssignmentService.assign(...). TaskAdmissionCoordinator.admit_next() computes an effective lease TTL before entering the assignment transaction. SQLite writer-lock contention can consume that precomputed reservation window; assignment previously revalidated that admission evidence was still unexpired after acquiring the lock, but then capped the lease only by the requested TTL and Task deadline. A lease could therefore outlive the Policy/Resource admission reservation.

Task assignment now computes the final lease expiry after acquiring the SQLite writer lock and caps it at the admission evidence expiry minus the existing one-second safety margin. If no positive bounded lease window remains, assignment fails inside the transaction; Task/Agent changes and the admission-accepted event roll back atomically. Two deterministic regressions advance the injected clock after transaction entry to verify both post-lock expiry capping and no-mutation rejection.

PR #315 GitHub-hosted CI run 52637325547 passed 18/18 jobs, including unit/regression, macOS Intel and Windows Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, provider/MCP, Docker Compose, and Age Work bridge validation. The broad Context Graph stress steps were skipped by workflow conditions. Squash merge commit: 7d7349f13c91f71cc00e7f85518bf7649a45025d. Post-merge main CI run 52637700936 completed successfully with 18/18 jobs, including unit/regression, macOS Intel and Windows Playwright process termination, Linux CUA desktop, Windows Raw Input, macOS IOHID, provider/MCP, Docker Compose, and Age Work bridge validation. Broad Context Graph stress steps were skipped by workflow conditions.

This is a bounded lease/reservation lifetime correction. It adds no schema, dependency, provider, policy, worker, scheduler, or normative architecture change. Production identity/approval sources, production admission-gate composition, host-owned execution lifecycle, authoritative remote reconciliation, distributed fencing, physical desktop acceptance, and deployment remain open.


## 19. Admission renewal expiry across lock wait and gate call — 2026-12-30

PR #317 moves the requested-renewal-expiry precondition until after the durable evidence read transaction has acquired and released the SQLite writer lock. It also injects a coordinator clock and uses that clock for admission TTL calculation. This prevents writer-lock contention from consuming the requested renewal window before the external gate is called. A deterministic regression verifies that an already-expired renewal request is rejected without invoking the gate or appending a renewal event.

PR #317 GitHub-hosted PR CI run 52638471452 passed 18/18 jobs. Its post-merge main run 52639182655 was cancelled with 16/18 jobs successful; both remaining macOS jobs were cancelled before runner assignment and had no steps. The subsequent PR #319 CI validates the combined tree.

PR #319 closes the remaining interval in which the external gate's `renew()` call itself could consume the requested expiry. After the gate returns, the coordinator now rechecks the returned evidence expiry inside the SQLite write transaction, after acquiring the writer lock and immediately before appending `task.admission_renewed`. If the reservation has expired, persistence is rejected; existing cleanup rules release only a distinct reservation in the same Task/workspace scope. A deterministic regression verifies cleanup and absence of a durable renewal event.

PR #319 GitHub-hosted PR CI run 52639489304 passed 18/18 jobs. Squash merge commit: cfc683a773e259cd64ccb7709c074bdb20714d7c. The subsequent documentation-only main push CI run 52640521839 completed successfully with 18/18 GitHub-hosted jobs, including macOS Intel Playwright and macOS IOHID validation. Broad Context Graph stress steps were skipped by workflow conditions.

These changes are bounded admission-reservation expiry checks. They add no schema, dependency, provider, policy, worker, scheduler, or normative architecture change. Production identity/approval sources, production admission-gate composition, host-owned execution lifecycle, authoritative remote reconciliation, distributed fencing, physical desktop acceptance, and deployment remain open.
## Keycloak OIDC runtime adapter — implementation slice

The optional `age-new[oidc]` dependency and `KeycloakOIDCPrincipalResolver` now provide a concrete, provider-specific authentication adapter for the existing `PolicyPrincipal` contract. It verifies RS256 bearer access tokens against configured HTTPS JWKS, pins issuer/audience/authorized party, requires subject and temporal claims, bounds token lifetime and JWKS retrieval, and maps only explicitly configured Keycloak realm roles to capabilities and a single workspace resource scope. Configuration is immutable; malformed, untrusted, unmapped, expired, or unverifiable tokens fail closed.

The resolver is deliberately not a new policy engine or approval workflow. Every action still passes through the existing `PolicyRuntime` and canonical execution boundary. Action-bound approval issuance, persistence, expiry, and revocation remain a separate trusted host contract; the test-only SQLite approval fixture is not promoted. Offline JWT validation also does not establish immediate user/session revocation; a deployment needing immediate revocation must qualify an additional trusted mechanism.

This implementation closes the **code adapter** portion of the identity gate only. Production Keycloak configuration, claim/role mapping approval, TLS/JWKS operational qualification, revocation behavior, trusted approval source, production principal provisioning, and deployment remain open. No production credentials or external identity endpoint were used.

## Durable Task creator identity binding

TaskContract now carries optional immutable `created_by_principal_id`, persisted inside the existing versioned contract JSON. Existing databases require no table migration: legacy contract JSON without the field deserializes to `None`. TaskRepository already treats the complete TaskContract as immutable after creation, so the creator reference cannot be rewritten by ordinary Task updates.

TaskAdmissionCoordinator fails closed before invoking the injected gate when a READY Task has no creator principal. The trusted gate contract requires resolving that persisted identifier against the trusted identity source, checking current principal eligibility and exact Task-workspace membership, and evaluating admission as that principal. The identifier is a durable identity reference only; it is not a credential, signature, or proof that the Task creator was authenticated. Legacy/system Tasks must be explicitly re-attributed through a trusted creation workflow before admission. No automatic backfill or inferred ownership is permitted.

This closes the durable Task-to-principal data-contract gap, not production identity provisioning or production admission composition.

## Live Keycloak resolver integration qualification

The disposable CI harness now runs Keycloak with HTTPS using a per-run ephemeral certificate, obtains a user access token through Authorization Code + PKCE S256, validates state and ID-token nonce, and sends the access token through the production `KeycloakOIDCPrincipalResolver` against live discovery and JWKS endpoints. The test realm disables Direct Access Grants. A negative exchange verifies Keycloak rejects a mismatched PKCE verifier. The test-only SQLite approval verifier remains an isolated simulation of the injected action-bound approval contract.

The successful CI run proved real Keycloak protocol/server interoperability and the production token resolver's live JWKS path. It will not prove production realm configuration, production key custody/rotation operations, session revocation guarantees, HA/failover, backup/restore, production TLS termination, monitoring, or actual deployment. Those require separately defined acceptance evidence; no production credentials or external identity host are needed for the CI proof.

## Production-mode Keycloak/PostgreSQL CI qualification

The CI workflow now also runs `scripts/test-keycloak-production-postgres.sh` against disposable PostgreSQL 16 and Keycloak 26.3.3 in production `start` mode (not `start-dev`). It imports the realm through the offline CLI, configures an explicit HTTPS hostname and ephemeral TLS certificate, waits for the management `/health/ready` endpoint, restarts the Keycloak container against the same PostgreSQL instance, and then reruns the live OIDC resolver and Task Runtime vertical-slice tests. PR #326 CI run `52720149320` passed all 18/18 GitHub-hosted jobs; the production-mode PostgreSQL step completed successfully. This validates a disposable single-instance integration and realm/OIDC availability after a process-container restart. It does not establish production HA/failover, backup/restore, real CA/DNS/TLS termination, secrets operations, monitoring, operational key rotation, immediate revocation, approval issuance, or deployment.

## Keycloak access-token revocation boundary

The live Keycloak fixture now verifies the provider-side lifecycle with the same confidential client that issued the token: introspection reports a freshly issued access token active; the revocation endpoint revokes it; subsequent introspection reports it inactive. The same signed token remains accepted by the existing offline `KeycloakOIDCPrincipalResolver`, which is expected because it validates signature and claims using JWKS without consulting token state.

This closes the provider-endpoint evidence gap, not the runtime revocation acceptance gate. Immediate principal/session revocation remains unsupported until a trusted online check is enforced at the authoritative pre-side-effect boundary. That future boundary must define fail-closed behavior, timeout/availability budgets, caching/staleness limits, and concurrency semantics. No production client secret or external identity service is used.

## Keycloak signing-key rotation and JWKS cache refresh

The resolver now sets an explicit one-second `jwks_refresh_cooldown_seconds` (configurable per deployment) instead of inheriting PyJWT 2.15.1's 30-second default. This preserves a bounded unknown-`kid` refresh rate while reducing the key-rotation verification delay. The optional OIDC dependency minimum is raised to PyJWT 2.15.1 because this cooldown control is part of the adapter's required behavior.

The disposable Keycloak integration now creates a higher-priority RSA signing-key provider through the Admin REST API using a realm-scoped service account authenticated with the OAuth 2.0 client-credentials grant. The test primes the production resolver's JWKS cache with the original key, rotates the active Keycloak signing key, obtains a token carrying the new `kid`, and verifies it with the same resolver instance. It then verifies that a token signed by the old key remains valid while Keycloak publishes that key as passive during graceful rotation.

PR #327, which verifies the provider-side token revocation boundary, is merged as `296e2171f2ace027147d749859eadf8cac6ad25a`; PR CI run `52756334974` and post-merge main CI run `52756949295` both passed 18/18 GitHub-hosted jobs. PR #328 subsequently completed the key-rotation qualification increment and is merged as `56a785d9d6d1bb400963669110a153643ee4e536`; its PR CI run `52759207985` and post-merge main CI run `52759828320` both passed 18/18 GitHub-hosted jobs, including the successful macOS IOHID rerun.

This qualifies Keycloak 26.3.3 provider rotation and PyJWT's unknown-`kid` JWKS refresh path in the disposable single-instance CI environment. It does not qualify emergency compromised-key removal, HSM/KMS custody, scheduled operational rotation, multi-replica cache propagation, production JWKS availability, or cross-region failover. The realm-admin service account and secret exist only in the isolated imported test realm. PR #328's successful CI is integration evidence, not production operational qualification.


## Strict Keycloak access-token revocation — single-host implementation candidate

The implementation candidate adds a required Keycloak access-token `jti` claim and derives an opaque credential reference as SHA-256 of the configured issuer, a NUL separator, and the verified `jti`. The bearer token itself is never persisted. SQLite migration 020 stores only the credential reference and a monotonic `pending` / `revoked` state.

The revocation service verifies the exact supplied bearer token through the production OIDC resolver, commits `pending` before contacting Keycloak, and accepts only an explicit HTTP 200 from the HTTPS RFC 7009 revocation endpoint. Redirects are rejected. Remote failure, timeout, or local finalization failure leaves the durable local state `pending`, which blocks dispatch. A later retry can complete the transition to `revoked`; a revoked row cannot be downgraded.

ToolExecutor passes the verified credential reference to the existing ResourceLeaseManager publication guard. The guard reads revocation state under the same SQLite `BEGIN IMMEDIATE` writer lock held across the provider side-effect dispatch. A pending/revoked credential is denied before the provider side effect and recorded as not dispatched. After the revocation API returns success, no new guarded provider side-effect dispatch can begin with that credential. An external operation already dispatched before the revocation lock is acquired cannot be recalled.

**Deployment boundary:** every application process must share the same local SQLite database file. Multi-host coordination, network-filesystem locking, production Keycloak secret provisioning, and operational deployment are explicitly out of scope. Writer-lock contention can cause revocation to fail before the remote request; that is fail-closed and is not a successful revocation. **Validation evidence:** PR #333 CI run #1288 (`52780477401`) on commit `eb114c487d390d853cc90d620c3aae875ccf14ff` passed all 18/18 GitHub-hosted jobs; the dedicated strict-revocation tests passed and the full regression suite passed 889 tests with 77 skipped. The PR remains draft/unmerged; no production Keycloak client secret or host runtime composition is configured. The guarantee assumes continuity of the same SQLite database file: restoring a snapshot from before revocation can roll back revocation rows, so execution must remain disabled or credentials must be reconciled before strict guarantees are reasserted.


## Strict Keycloak access-token revocation — merged single-host implementation (PR #333)

PR #333 is merged into `main` at `74aa6e81f3584c46c6121c8531527ac83a971a5f`. The implementation uses the existing OIDC principal resolver, revocation service, SQLite persistence, ToolExecutor, and ResourceLeaseManager side-effect guard; it adds no parallel authorization or execution subsystem.

The verified token identity is derived from the signed Keycloak access-token `iss` and required `jti` as an opaque SHA-256 reference. The bearer token is not persisted. SQLite migration 020 records monotonic `pending` / `revoked` state. The revocation service verifies the exact bearer token, persists `pending` before the HTTPS RFC 7009 call, rejects redirects, and finalizes only after explicit HTTP 200. Remote errors, timeout, or local finalization failure leave the credential blocked in `pending`.

ToolExecutor passes the verified credential reference into the existing ResourceLeaseManager publication guard. The guard checks revocation state under the same SQLite `BEGIN IMMEDIATE` writer lock held across provider side-effect dispatch. The strict guarantee is limited to all application processes sharing the same local SQLite database file: after revocation returns success, no new guarded provider side-effect dispatch can begin with that credential. An external operation already dispatched cannot be recalled. Multi-host and network-filesystem guarantees are not claimed. Restoring an older SQLite snapshot can roll back revocation rows; after such recovery, execution must remain disabled or affected credentials must be reconciled before strict guarantees are reasserted.

**Integration boundary:** this is not automatically composed by CoreRuntime. The host must construct the resolver/revocation service using the same SQLite database file used by ToolExecutor/ResourceLeaseManager and pass the resolver-produced PolicyPrincipal into the execution context. Production Keycloak realm configuration, client-secret provisioning, host runtime composition, and deployment remain open; CI fixtures do not qualify them.

**Validation:** PR #333 CI run #1295 (`52783098345`) passed 18/18 GitHub-hosted jobs. Post-merge main CI run #1296 (`53225423950`) on the merge commit passed 18/18 jobs, including strict revocation tests and production-mode disposable Keycloak + PostgreSQL restart-persistence checks. Broad Context Graph stress steps were skipped by workflow conditions. No self-hosted runner was used.
