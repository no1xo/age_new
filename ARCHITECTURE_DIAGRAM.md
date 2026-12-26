# Age New — System Architecture Diagrams

> Visual overview of the approved target architecture. These diagrams describe logical contracts, not a claim that every target capability is implemented.
>
> **Implementation boundary:** See [Architecture alignment and implementation status](./docs/architecture-alignment-status.md). The diagrams are not a deployment or feature-completion checklist.

## 1. System overview and ownership boundaries

\`\`\`mermaid
flowchart TB
    USER[User] --> UI[Browser / Application UI]
    UI --> TAB[Tab and Page Lifecycle]
    TAB --> CONV[Conversation Detection]
    TAB --> MCT[Model Context Tracker<br/>Observed context lineage · model identity]
    CONV --> MCT
    MODEL[Selected model / provider configuration<br/>model_id] --> MCT
    APPCTX[Application-provided internal context ID<br/>only when exposed] -. observed signal .-> MCT
    MCT -->|Observed context lifecycle facts| TX
    MCT -->|context_id + model_id references| CE
    CONV -->|No conversation| OBS[Lightweight observation only]
    CONV -->|Conversation starts| AGENT[Agent Runtime<br/>Logical Agent lifecycle]
    AGENT -->|Explicit task intent| SUP[Supervisor<br/>Planning and coordination]

    SUP -->|Commands / assignment requests| TR[Durable Task Runtime<br/>Canonical task state · DAG · attempts · leases · checkpoints]
    TR -->|State events / task facts| SUP
    TR --> FQ[FairTaskScheduler<br/>Process-local ready admission]
    FQ -->|Admission result| TR
    TR --> XR[Execution Environment Runtime]
    XR --> ADAPTERS[Execution adapters<br/>Browser · Remote Dev · Notebook · Local · Research · Media]

    CAP[Capability Registry] --> XR
    POL[Policy Runtime<br/>Authorization · freshness · scope] -->|Decision and pre-execution recheck| XR
    RG[Resource Governor<br/>CPU · RAM · VRAM · disk · network · sessions] -.->|Physical resource admission| TR
    RG -.-> XR
    RG -.-> AGENT

    AGENT --> CE[Context Engine / Context Compiler]
    TR --> CE
    EVT[(Event Store<br/>Canonical append-only history)] --> PROJ[Projection Builders]
    PROJ --> GRAPH[Context Graph<br/>Rebuildable read projection]
    PROJ --> RET[Retrieval / derived projections]
    GRAPH --> CE
    RET --> CE
    CE --> INF[Context & Token Economy<br/>Token budget · provider quota · inference scheduling]
    INF --> HR[Hybrid Intelligence Runtime<br/>Model Registry · Inference Router]
    HR --> LOCAL[Local models]
    HR --> CLOUD[Cloud / hosted models]
    HR -->|Typed result + provenance| AGENT

    DOMAIN[Canonical domain owners] --> TX[Transactional persistence boundary]
    TX --> DB[(Persistence Layer)]
    TX --> EVT
    TX -. optional external delivery .-> OUTBOX[(Transactional Outbox)]
    OUTBOX --> DISP[Outbox dispatcher]
    DISP --> BUS[External transport / subscribers]

    classDef canonical fill:#e9f5ec,stroke:#4d9462,color:#173b24
    classDef runtime fill:#fff3df,stroke:#c28a32,color:#4a3210
    classDef storage fill:#f1eafe,stroke:#8966b3,color:#302047
    class TR,EVT,DOMAIN,TX canonical
    class SUP,AGENT,FQ,XR,ADAPTERS,CAP,POL,RG,CE,INF,HR,MCT runtime
    class DB,OUTBOX,GRAPH,RET storage
\`\`\`

**Ownership rules**

- Durable Task Runtime is the sole owner of task/workflow state, attempts, leases, checkpoints and task transitions. Supervisor plans and coordinates through Task Runtime commands; it does not write task state directly.
- FairTaskScheduler is bounded, process-local ready-task admission. It is not a durable queue or a second task-state owner. Durable READY/QUEUED records are the recovery source.
- Resource Governor owns physical/remote resource admission and reservations (CPU, RAM, VRAM, disk, network, browser/session and remote compute capacity). It does not authorize actions or schedule provider tokens.
- Context & Token Economy owns inference-request context budgets, provider/model quotas, rate limits and bounded inference concurrency. It does not own workflow/task scheduling or physical resource admission.
- Policy Runtime decides whether an action is authorized. Resource availability, model confidence and scheduler admission are not authorization.
- Event Store is canonical event history. Context Graph, retrieval, summaries and embeddings are derived projections. Projection builders consume canonical events; agents do not mutate graph state directly.
- Domain state, Event Store append and any required Outbox row share one database transaction. Outbox tracks external delivery; it is not a second event store.

### 1.1 User-controlled Context lifecycle

```mermaid
sequenceDiagram
    actor User
    participant Panel as Age Work Side Panel
    participant Extension as Extension Background
    participant Ingress as Age New Browser Ingress
    participant Store as Event Store
    participant Graph as Context Graph

    User->>Panel: Start Context on current tab
    Panel->>Extension: Explicit start command
    Extension->>Extension: Generate random source handle + operation ID
    Extension->>Ingress: POST /v1/browser/contexts/lifecycle (started)
    Ingress->>Store: Append context.started
    Store-->>Ingress: Commit
    Ingress-->>Extension: 202 + observed Context ID
    Extension-->>Panel: Context active for this tab

    User->>Panel: Join this Context from another tab
    Panel->>Extension: Explicit tab attachment
    Extension->>Extension: Add tab to current-session attachment set
    Note over Extension: Only attached tabs carry context_source_id in observations

    Extension->>Ingress: POST /v1/browser/observations
    Ingress->>Store: Append observation with resolved Context ID
    Store->>Graph: Project accepted event
    Ingress-->>Extension: 202 observation accepted

    alt User resets Context
        User->>Panel: Reset
        Panel->>Extension: Explicit reset command
        Extension->>Ingress: POST lifecycle (reset, same source handle)
        Ingress->>Store: Append context.reset with new Context ID
    else User terminates Context
        User->>Panel: Terminate
        Panel->>Extension: Explicit termination command
        Extension->>Ingress: POST lifecycle (terminated)
        Ingress->>Store: Append context.terminated with final Context ID
        Note over Extension,Ingress: Later observations remain unknown until a new explicit start
    end
```

Lifecycle commands and subsequent observations are separate durable transactions. The extension's tab-attachment set is session-scoped: after a browser restart, the Context remains active but tabs must be explicitly reattached. Navigation, model/provider changes, conversation markers, tab closure and browser-session rotation do not generate Context lifecycle events.

## 2. Independent lifecycle models

Tab, Page, Conversation, Agent, Task and Execution Session have distinct identities and lifecycles. The diagrams below deliberately do not combine them into one state machine.

### 2.1 Tab, Page and Conversation boundary

\`\`\`mermaid
flowchart LR
    TAB[Tab identity: tab_id<br/>OPEN / CLOSED] --> PAGE[Page identity: page_id<br/>navigation/document lifecycle]
    PAGE --> DETECT[Conversation detection]
    DETECT -->|No conversation| LIGHT[Lightweight observation<br/>No Agent required]
    DETECT -->|Conversation begins| CONV[Conversation identity: conversation_id]
    CONV --> AGENT[Create or attach logical Agent]

    TAB --> MCT[Model Context Tracker]
    PAGE --> MCT
    CONV --> MCT
    MODEL[Selected model / provider configuration<br/>model_id] --> MCT
    APPCTX[Application internal context ID<br/>only if actually exposed] -. optional observed signal .-> MCT
    MCT --> OBSCTX[Observed context lineage<br/>observed_context_id]
    FIRST[First observation] -->|Target contract: establish observed lineage| MCT
    RESET[Explicit validated reset] -->|Rotate lineage| MCT
    TERM[Explicit validated termination] -->|Record termination; no inference| MCT
    MCT -->|Typed lifecycle facts + provenance| EVENT[Canonical event path]

    TAB -. tab close does not imply task cancellation .-> TASK[Independent task_id]
\`\`\`

The tracker maintains independent `tab_id`, `page_id`, `conversation_id`, `context_id` and `model_id` values. `context_id` identifies an observed context lifecycle/snapshot lineage; it is not a claim about hidden model-internal state. If the application exposes an internal context identifier, preserve it as a separately sourced signal rather than substituting it for the observed identity. A model/provider change updates the model observation but, by itself, creates neither a new conversation nor a new context lineage. A page may contain multiple conversations. A tab is an interface/observation scope, not a task container; closing it does not implicitly cancel an independently running task.

**Target-versus-implementation boundary:** the frozen target contract establishes a system-observed lineage on the first observation when no application context ID exists; only explicit validated reset rotates it, and termination is recorded only when explicitly signalled. The implemented browser path uses the explicitly user-approved lifecycle contract: Age Work generates a random source handle, exposes Start/Reset/Terminate controls, and attaches only tabs the user explicitly joins; Age New records authenticated idempotent lifecycle events and resolves subsequent observations against that lineage. Automatic first-observation lineage establishment remains a distinct target behavior and is not claimed as implemented. This boundary is not permission to infer lifecycle from page, conversation, tab, model or browser-session changes.

### 2.2 Agent lifecycle

\`\`\`mermaid
stateDiagram-v2
    [*] --> DORMANT: Logical Agent created for conversation
    DORMANT --> ACTIVE: Task assigned / work required
    ACTIVE --> DORMANT: Worker released / no active work
    ACTIVE --> BLOCKED: Agent-level dependency or capability block
    BLOCKED --> ACTIVE: Block resolved
    DORMANT --> SUSPENDED: Conversation or retention policy
    ACTIVE --> SUSPENDED: Safe suspension
    BLOCKED --> SUSPENDED: Safe suspension
    SUSPENDED --> DORMANT: Resume
    DORMANT --> TERMINATED: Retention / explicit lifecycle decision
    SUSPENDED --> TERMINATED: Retention / explicit lifecycle decision
\`\`\`

Agent identity, private working memory and lifecycle belong to Agent Runtime. Physical worker process/thread lifetime is separate; a dormant logical Agent does not require a continuously running process. Agent-to-agent coordination uses typed messages/events or Supervisor; one Agent cannot directly mutate another Agent's private state.

**Agent lifecycle is independent of its Task assignment slot.** The slot is owned by Task Runtime and is held for the full lifetime of the non-terminal assignment, even when the Agent becomes DORMANT while the Task is WaitingExternal or WaitingUser. A Blocked Task retains the slot and its Agent remains BLOCKED. The slot is released only when the Task becomes terminal or Task Runtime commits a controlled reassignment. One Agent cannot hold more than one non-terminal Task assignment at a time.

```mermaid
stateDiagram-v2
    [*] --> FREE
    FREE --> HELD: Task Runtime commits non-terminal assignment
    HELD --> HELD: Task WaitingExternal / WaitingUser; Agent may be DORMANT
    HELD --> HELD: Task Blocked; Agent remains BLOCKED
    HELD --> FREE: Task terminal or controlled reassignment
    FREE --> [*]
```

The assignment-slot state is not an additional Agent lifecycle state and must not be inferred from DORMANT/ACTIVE/SUSPENDED. A worker process may be released while the logical assignment remains held.

### 2.3 Durable Task lifecycle — normative transition graph

\`\`\`mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Planned
    Created --> Cancelled
    Planned --> Ready
    Planned --> Blocked
    Planned --> Cancelled
    Ready --> Queued
    Ready --> Blocked
    Ready --> Cancelled
    Ready --> TimedOut
    Queued --> Assigned
    Queued --> Blocked
    Queued --> Cancelled
    Queued --> TimedOut
    Assigned --> Running
    Assigned --> Queued
    Assigned --> Blocked
    Assigned --> Cancelled
    Assigned --> TimedOut
    Running --> WaitingExternal
    Running --> WaitingUser
    Running --> Blocked
    Running --> Checkpointing
    Running --> Recovering
    Running --> Succeeded
    Running --> Failed
    Running --> Cancelled
    Running --> TimedOut
    WaitingExternal --> Ready
    WaitingExternal --> Running
    WaitingExternal --> Blocked
    WaitingExternal --> Cancelled
    WaitingExternal --> TimedOut
    WaitingUser --> Ready
    WaitingUser --> Running
    WaitingUser --> Blocked
    WaitingUser --> Cancelled
    WaitingUser --> TimedOut
    Blocked --> Ready
    Blocked --> Failed
    Blocked --> Cancelled
    Blocked --> TimedOut
    Checkpointing --> Running
    Checkpointing --> Recovering
    Checkpointing --> Failed
    Checkpointing --> Cancelled
    Checkpointing --> TimedOut
    Recovering --> Ready
    Recovering --> Running
    Recovering --> Blocked
    Recovering --> Failed
    Recovering --> Cancelled
    Recovering --> TimedOut
    Succeeded --> [*]
    Failed --> [*]
    Cancelled --> [*]
    TimedOut --> [*]
\`\`\`

The graph reproduces the normative transition table in [ARCHITECTURE.md §7.1.1](./ARCHITECTURE.md). Task Runtime validates current state, attempt/lease/fencing token, deadline, dependencies and policy preconditions before committing each transition. Terminal states are immutable; a new execution after termination is a new related task, not a reopened terminal task.

### 2.4 Verification outcome — independent of Task state

\`\`\`mermaid
flowchart TD
    CRIT[Acceptance criterion] --> NS[not_started]
    NS --> P[pending]
    P -->|Evidence checked and criterion passes| PASS[passed]
    P -->|Executed check fails| FAIL[failed]
    P -->|Evidence ambiguous / insufficient| INC[inconclusive]
    NS --> NR[not_run<br/>Reason required]
    P --> NR
    PASS --> AGG[Task-level aggregate]
    FAIL --> AGG
    INC --> AGG
    NR --> AGG
    AGG -->|All mandatory criteria passed| ELIGIBLE[Verification aggregate passed]
    AGG -->|Any mandatory criterion failed / inconclusive / not_run| NOTPASS[Not verified as successful]
\`\`\`

Verification records are criterion-level and independent of Task state. Only mandatory criteria determine the success aggregate: every mandatory criterion must be passed; optional criteria do not block success unless the task contract marks them mandatory. Blocked is a Task state, never a verification outcome. Succeeded requires every mandatory criterion to be passed, all required evidence to be present, and every side effect to be reconciled. Agent assertions alone are not verification evidence.

## 3. Long-running task execution and side-effect safety

\`\`\`mermaid
flowchart TD
    GOAL[User goal + scope + acceptance criteria] --> PLAN[Supervisor proposes plan]
    PLAN --> DURABLE[Task Runtime validates and persists task graph]
    DURABLE --> ADMIT{Independent admission gates}
    ADMIT --> POLICY[Policy Runtime: task scope / required approval]
    ADMIT --> RESOURCE[Resource Governor: physical capacity]
    ADMIT --> DEP[Task Runtime: dependencies / lease / deadline]
    POLICY --> READY{All required gates pass?}
    RESOURCE --> READY
    DEP --> READY
    READY -->|No| WAIT[Blocked / WaitingUser / WaitingExternal]
    WAIT -->|Relevant event or user response| DURABLE
    READY -->|Yes| QUEUE[FairTaskScheduler<br/>bounded process-local admission]
    QUEUE --> ASSIGN[Task Runtime commits attempt + lease + fencing token]
    ASSIGN --> WORKER[Agent Runtime supplies scoped worker]
    WORKER --> PRECHECK[Per-operation Policy Runtime authorization;<br/>executor rechecks exact action, args, scope,<br/>observation freshness and fencing]
    PRECHECK -->|Stale / denied| REJECT[Reject action; refresh / re-authorize]
    PRECHECK -->|Valid| EXEC[Execution adapter operation]
    EXEC --> JOURNAL[Operation ID + idempotency key<br/>operation journal]
    JOURNAL --> EVIDENCE[Persist events, evidence and artifact refs]
    EVIDENCE --> VERIFY[Independent criterion verification]
    VERIFY -->|All mandatory criteria passed<br/>and effects reconciled| SUCCEED[Task Runtime commits Succeeded]
    VERIFY -->|Failed criterion| REPLAN{Attempt recoverable and Task non-terminal?}
    REPLAN -->|Yes| SAME[Task Runtime records recovery / new attempt]
    REPLAN -->|No; Task is terminal or scope changes| NEWTASK[Create a related new Task]
    SAME --> DURABLE
    NEWTASK --> DURABLE
    EXEC -->|Disconnect / ambiguous result| UNKNOWN[outcome_unknown]
    UNKNOWN --> RECON[Reconcile remote state]
    RECON -->|Known applied| EVIDENCE
    RECON -->|Known not applied and retry safe| RETRY[New safe attempt]
    RECON -->|Still ambiguous / unsafe| BLOCK[Blocked / user escalation]
    RETRY --> ASSIGN
    REPLAN --> DURABLE
\`\`\`

Exactly-once external side effects are not assumed. Side-effecting operations require idempotency metadata and remote-state reconciliation. outcome_unknown is not a success or retry instruction: a non-idempotent operation must not be blindly repeated. A late result from a stale worker cannot overwrite state owned by a newer fencing token.

## 4. Hybrid intelligence, inference scheduling and resource governance

\`\`\`mermaid
flowchart TB
    REQUEST[Agent / Task inference request] --> COMP[Context Compiler<br/>Relevant evidence + scope + token budget]
    COMP --> BUDGET[Context & Token Economy<br/>Token counting · truncation · provider quotas]
    BUDGET --> SCHED[Inference Scheduler<br/>RPM / TPM / concurrency · deadlines · retry]
    REG[Model Registry<br/>Capability · version · modality · license · hardware] --> ROUTER[Model / Inference Router]
    SCHED --> ROUTER
    ROUTER --> RULE[Deterministic rules]
    ROUTER --> LOCAL[Local classifier / embedding / reranker / small LLM]
    ROUTER --> HOSTED[Hosted or capable local model]
    RULE --> VALID[Schema / provenance / confidence validation]
    LOCAL --> VALID
    HOSTED --> VALID
    VALID --> RESULT[Typed result + provenance + uncertainty]
    RESULT --> AGENT[Agent / Task Runtime]

    RG[Resource Governor<br/>CPU · RAM · VRAM · disk · network · runtime sessions]
    RG -. physical capacity and model-load admission .-> ROUTER
    RG -. resource reservations .-> SCHED
    POLICY[Policy Runtime] --> ACTION[Controlled action executor]
    AGENT -->|Proposed action / tool request| ACTION
    RESULT -. model confidence is not permission .-> POLICY
\`\`\`

Resource Governor manages physical/remote resource capacity. Context & Token Economy manages inference budgets, provider limits and inference concurrency. Policy authorization is deterministic and enforced at the execution boundary; model confidence, routing choice or resource admission never grants permission.

## 5. Event, transaction and projection plane

\`\`\`mermaid
flowchart TB
    OWNER[Canonical domain owner<br/>Task · Agent · Memory · Artifact metadata] --> TX[One database transaction]
    TX --> STATE[(Canonical domain state)]
    TX --> EVENT[(Append-only Event Store)]
    TX -->|Same transaction: typed Event node + causal edges| EVENTGRAPH[(Context Graph Event / causality projection)]
    TX -->|Only when external delivery is required| OUTBOX[(Transactional Outbox)]

    EVENT --> REPLAY[Versioned event-to-projection builders]
    EVENT --> LIVE[Idempotent live projection consumers]
    REPLAY --> CANDIDATE[Candidate projection generation]
    LIVE --> CANDIDATE
    CANDIDATE --> RECEIPTS[Per-event receipts<br/>watermark · deterministic digest]
    RECEIPTS --> COMPLETE{Complete source-event coverage?}
    COMPLETE -->|No| KEEP[Keep current active generation]
    COMPLETE -->|Yes| SWITCH[Atomic active-generation pointer switch]
    SWITCH --> GRAPH[Context Graph<br/>Candidate generation becomes active]
    SWITCH --> DERIVED[Retrieval · summaries · embeddings]
    EVENTGRAPH -. same-transaction canonical Event metadata .-> GRAPH
    GRAPH --> CONTEXT[Context Compiler]
    DERIVED --> CONTEXT

    OUTBOX --> DISPATCH[Outbox dispatcher]
    DISPATCH --> TRANSPORT[External transport]
    TRANSPORT --> CONSUMERS[External consumers<br/>deduplicate deliveries]

    TOMBSTONE[Durable tombstone journal] --> REPLAYDEL[Deletion replay / reference revocation]
    STATE --> REPLAYDEL
    REPLAYDEL --> GRAPH
    REPLAYDEL --> DERIVED
    REPLAYDEL --> ARTREF[Artifact reference revocation]
\`\`\`

The Event Store is canonical event history and the projection-rebuild source. For each canonical DomainEvent, its typed Event node and valid `DERIVED_FROM` / `CAUSED_BY` edges are written to the Context Graph in the same database transaction as the Event Store append; the graph node carries event identity, scope and timestamp metadata, not the event payload. Missing or out-of-scope causal references fail closed. This transactional Event/causality lane is distinct from rebuilding the remaining graph and retrieval projections: versioned builders replay Event Store history into a candidate generation while idempotent live consumers cover concurrent events. Candidate activation requires complete per-event receipts, a source watermark and deterministic digest; the active pointer changes atomically only after validation. The same Event/causality mapping is reproduced during rebuild.

Outbox rows exist only for required external delivery and are committed atomically with domain state and the event; dispatch is at-least-once and consumers deduplicate. An Outbox transport acknowledgement proves delivery to that transport, not downstream consumer processing. The Outbox is not replayed as the canonical domain event stream. Context Graph and derived retrieval products are rebuildable projections, never canonical domain owners.

Memory deletion immediately denies normal reads and revokes references. Projection cleanup and physical artifact purge are separate asynchronous/operational steps; a tombstone does not prove physical erasure from retained immutable backups.

## 6. Multi-agent shared harness and ownership

\`\`\`mermaid
flowchart TB
    TAB[Tab / Conversation scope] --> SUP[Supervisor]
    SUP -->|Typed task assignment| TR[Durable Task Runtime]
    SUP <-->|Typed messages / events| AGENTS[Agent Runtime]
    AGENTS --> A1[Research Agent]
    AGENTS --> A2[Build Agent]
    AGENTS --> A3[Test Agent]
    AGENTS --> A4[Review Agent]
    TR --> T1[Task A · attempt / lease]
    TR --> T2[Task B · attempt / lease]
    TR --> T3[Task C · attempt / lease]
    TR --> T4[Task D · attempt / lease]
    A1 -->|At most one non-terminal assignment| T1
    A2 -->|At most one non-terminal assignment| T2
    A3 -->|At most one non-terminal assignment| T3
    A4 -->|At most one non-terminal assignment| T4
    TR --> GOV[Resource Governor]
    TR --> XR[Execution Runtime]
    XR --> LOCK[Workspace / file / terminal / tab / session arbitration]
    POLICY[Policy Runtime] -->|Authorize + freshness + fencing recheck| XR
    XR --> EVID[Evidence + artifact references]
    EVID --> VERIFY[Independent verification]
    VERIFY -->|Criterion results| TR
\`\`\`

Agents have distinct identities, private working memory, capabilities and task scopes. They coordinate through Supervisor or typed messages/events; they do not mutate another Agent's private state. The tab is an observation/UI scope, not an Agent container. Parallel execution is allowed only for independent tasks with safely partitioned resources; conflicting writes and UI actions are serialized by ownership/lease/fencing.

## 7. Backup, restore, deletion and deployment recovery

\`\`\`mermaid
flowchart TD
    subgraph BACKUP[Verified backup publication]
      PIN[Create durable backup pins] --> SNAP[SQLite online snapshot]
      SNAP --> MANIFEST[Derive exact artifact manifest from snapshot]
      MANIFEST --> COPY[Verify and publish immutable artifact bytes]
      COPY --> PUB[Publish snapshot + metadata sidecar]
      PUB --> COMPLETE[Mark backup pin set complete]
      JOURNAL[Tombstone journal + head anchor] --> RETAIN[Independent durable backup]
    end

    subgraph RESTORE[Isolated restore and cutover]
      QUIESCE[Quiesce writers and purge orchestration] --> LOCK[Acquire stable maintenance-control DB lock]
      LOCK --> CHECK[Validate snapshot, metadata, schema and manifest]
      CHECK --> STAGE[Stage and verify required artifact bytes]
      STAGE --> DBRESTORE[Restore DB and replay tombstone journal]
      DBRESTORE --> RECON[Reconcile deletion and artifact references]
      RECON --> GRAPH[Rebuild all required derived projections]
      GRAPH --> VALIDATE[Deployment-specific recovery validation]
      VALIDATE --> CUTOVER[Switch active DB / object-store pointers]
      CUTOVER --> RELEASE[Release same lock owner]
      RELEASE --> TRAFFIC[Enable application traffic]
    end

    subgraph DELETE[Deletion and physical purge]
      DEL[Authorized logical deletion] --> TOMBSTONE[Durable tombstone + immediate read denial]
      TOMBSTONE --> REVOKE[Revoke owned artifact references]
      REVOKE --> CLEAN[Reconcile derived projections]
      CLEAN --> ELIGIBLE{No active refs, retention obligation,<br/>backup pin or restore requirement?}
      ELIGIBLE -->|No| RETAINOBJ[Retain bytes; retry after obligations expire]
      ELIGIBLE -->|Yes| PURGE[Explicit bounded purge worker<br/>stable maintenance lock]
      PURGE --> ERASED[Verified physical deletion + catalog completion]
    end
\`\`\`

The maintenance-control SQLite database is a stable coordination file separate from the artifact catalog and restored application database. It must not be replaced during restore; every purge worker and restore coordinator for the object store must use the same file. The lock is held through validation and external cutover, then released by the same owner. It is non-expiring and fail-closed after a crash. Purge remains explicit and on-demand; no scheduler is implied.

A successful SQLite restore alone is not ready-to-serve recovery. Required artifact bytes must be verified and staged before database publication; tombstones must be replayed; deletion/reference state and all required projections must be reconciled; deployment checks must pass before traffic is enabled. Backup retention is deployment policy. A tombstone does not claim physical erasure from an unexpired immutable backup.

## 8. Observability and security audit boundaries

\`\`\`mermaid
flowchart LR
    RUNTIME[Runtime components] -. traces / metrics / operational logs .-> OBS[Operational observability]
    POLICY[Policy decisions] --> AUDIT[Security audit records]
    AUTH[Authentication / authorization events] --> AUDIT
    EXEC[Privileged execution / approval events] --> AUDIT
    OBS -. correlation IDs only; not source of truth .-> DIAG[Diagnostics]
    AUDIT --> RETAIN[Restricted audit retention / review]
\`\`\`

Operational logs, metrics and traces are not canonical domain state and are not a substitute for security audit records. Neither observability nor audit telemetry may silently become the source of task, memory or event truth.

---

## 9. Model providers, tool protocols and execution adapters

```mermaid
flowchart TB
    AGENT[Agent / Task inference request] --> CTX[Context Compiler + Token Economy]
    CTX --> ROUTER[Inference Router]
    REG[Model Registry<br/>Capability profiles] --> ROUTER
    ROUTER --> OAI[OpenAI SDK-compatible endpoints<br/>Local and remote]
    ROUTER --> NATIVE[Native provider adapters]
    OAI --> RESP[Normalized model response<br/>Native tool-call identity preserved]
    NATIVE --> RESP

    RESP -->|Text / structured result| AGENT
    RESP -->|Untrusted tool-call proposal| VALIDATE[Tool Registry<br/>Schema + identity + scope validation]
    MCP[MCP servers and tools] -->|Discovered tool schemas / invocation| VALIDATE
    VALIDATE --> EXEC[Common Tool Executor]
    POLICY[Policy Runtime<br/>Exact action + args + principal + scope]
    EXEC --> POLICY
    POLICY -->|Authorized and revalidated| TOOLADAPTER[ToolProvider adapter]
    TOOLADAPTER -->|Result / error / artifact refs| EXEC
    EXEC -->|Provenance-bearing tool result| AGENT

    EXEC -->|Browser capability| PLAY[Playwright Browser Adapter]
    EXEC -->|Desktop capability| CUA[CUA-Driver Adapter]
    EXEC -->|Existing Chrome session| AGEWORK[Age Work Extension + Daemon]
    PLAY --> RES[Execution resource lease<br/>Single active controller + fencing]
    CUA --> RES
    AGEWORK --> RES
    RES --> JOURNAL[Operation journal + evidence + reconciliation]
    JOURNAL --> TASK[Durable Task Runtime]
```

**Contract boundaries**

- OpenAI SDK compatibility is a provider integration surface, not the canonical Core API. Each endpoint advertises and is tested for the exact API surface and capabilities it supports; no blanket Responses/tool/vision/streaming compatibility is assumed.
- Native model tool calls and MCP invocations converge on the same Tool Registry, Tool Executor and Policy Runtime. Tool-call proposals are untrusted input. Tool name/version, schema, normalized arguments, principal, Task scope and resource are validated before execution; policy and fencing are rechecked at the side-effect boundary.
- Playwright controls browser contexts through browser-level automation; CUA-Driver controls desktop/computer interfaces; Age Work controls the user's existing Chrome extension/daemon path. These are complementary adapters, not interchangeable implementations.
- A browser/desktop execution resource has one active controller lease. Concurrent Playwright, CUA-Driver and Age Work control of the same resource is rejected; handoff requires release, fresh observation and a new fenced lease.
- Every side effect remains bound to Task Runtime journaling, operation identity/idempotency, evidence/provenance and unknown-outcome reconciliation. The diagram defines target contracts and does not claim these provider integrations are already implemented.

**Reading order:** System ownership → independent lifecycles → execution safety → inference/provider/tool/execution boundaries → event/projection plane → multi-agent harness → backup/recovery/deletion → observability/audit.
