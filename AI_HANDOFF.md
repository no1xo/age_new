# Age New — AI Handoff

> Updated: 2026-12-30  
> Repository: https://github.com/no1xo/age_new  
> Normative architecture: ARCHITECTURE.md, ARCHITECTURE_DIAGRAM.md, and docs/PROVIDER_EXECUTION_ROADMAP.md.

## Current verified state

- Main includes PR #306, merge commit 7b6a6407c29e1cd01510c87261583fa43e40c9a5. The admission coordinator no longer passes foreign Task/workspace evidence to the host gate's release callback. Its regression confirms the Task remains READY and receives no lease.
- PR #306 GitHub-hosted CI run 52624716826 passed 18/18 jobs.
- Post-merge main CI run 52626737134 passed 18/18 jobs, including unit/regression, macOS IOHID, Windows Raw Input, macOS Intel and Windows Playwright process termination, Playwright browser, Linux CUA desktop, MCP/provider, Docker Compose, and Age Work bridge validation.
- PR #307 synchronized docs/PROVIDER_EXECUTION_ROADMAP.md and docs/architecture-alignment-status.md with PR #306 evidence. It is documentation-only and merged as 5d45308b7886966c5ed96db392406049cdf48018.
- The latest admission safety work (#297–#306) includes durable reservation renewal, coordinated Task-lease heartbeat, expiry prevalidation, concurrent renewal protection, and Task/workspace-scoped compensating cleanup.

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
- Task admission rehydrates READY Tasks and supports explicit one-step admission; the host still owns execution invocation and lease/reservation renewal scheduling.

## Remaining roadmap gates

1. Trusted production identity and approval sources. No production principal/approval source is currently configured or qualified.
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
