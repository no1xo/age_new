# Age New — System Architecture Diagrams

> Visual overview of the approved target architecture. These diagrams describe the design target, not implemented capabilities.

## 1. System overview

```mermaid
flowchart TB
    U[User] --> UI[Browser / Application Chat UI]
    UI --> TL[Tab & Conversation Lifecycle]
    TL -->|No conversation| IDLE[Tab tracked lightly<br/>No Agent]
    TL -->|Conversation started| AL[On-Demand Agent Lifecycle]
    AL -->|No task yet| DORM[Logical Agent<br/>DORMANT]
    AL -->|Explicit task| TR[Durable Task Runtime]

    DORM -->|User gives task| TR
    TR --> WF[Workflow / Task Graph<br/>Checkpoint · Retry · Recovery]
    WF <--> SUP[Supervisor & Fair Scheduler]
    SUP <--> AR[Agent Runtime<br/>Logical Agents + On-demand Workers]

    WF --> XR[Execution Environment Runtime]
    XR --> BR[Browser Adapter]
    XR --> DEV[Remote Development<br/>VS Code / Codespaces]
    XR --> NB[Notebook / Compute<br/>Colab]
    XR --> MAP[Maps / Research]
    XR --> MED[Media / OCR / ASR]
    XR --> LOCAL[Local Runtime]

    AR <--> CTX[Context Engine / Context Graph]
    WF <--> EVT[Event Runtime / Event Store]
    CTX <--> P[(Persistence Layer)]
    EVT <--> P
    CAP[Capability Registry] --> XR
    POL[Policy Runtime<br/>Authorization & Safety] --> XR

    AR <--> HR[Hybrid Intelligence Runtime<br/>Model Registry + Inference Router]
    HR --> LM[Local Models<br/>Classifier · Embedding · Reranker · Small LLM]
    HR --> CM[Cloud / Hosted Models<br/>Advanced Reasoning]
    HR <--> CE[Context & Token Economy]

    RG[Resource Governor<br/>CPU · RAM · VRAM · Tokens · Quotas]
    RG -. resource budgets .-> AR
    RG -. resource budgets .-> XR
    RG -. resource budgets .-> HR
    RG -. backpressure / admission .-> SUP

    classDef user fill:#e8f0fe,stroke:#4b78c2,color:#172b4d
    classDef core fill:#e9f5ec,stroke:#4d9462,color:#173b24
    classDef runtime fill:#fff3df,stroke:#c28a32,color:#4a3210
    classDef store fill:#f1eafe,stroke:#8966b3,color:#302047
    class U,UI user
    class TR,WF,SUP,AR,AL,CTX,EVT,CAP,POL,CE,RG core
    class XR,BR,DEV,NB,MAP,MED,LOCAL,HR,LM,CM runtime
    class P store
```

## 2. Tab, Agent and Task lifecycle

A tab does not automatically create an Agent. A conversation creates a primary logical Agent; the Supervisor may coordinate multiple subordinate Agents under the same tab/conversation. An explicit task activates execution. Task lifetime is independent of tab and Agent lifetime.

```mermaid
stateDiagram-v2
    [*] --> TAB_IDLE
    TAB_IDLE --> CONVERSATION_OPEN: User starts chat
    CONVERSATION_OPEN --> AGENT_DORMANT: Create logical Agent
    AGENT_DORMANT --> AGENT_ACTIVE: User assigns task
    AGENT_ACTIVE --> TASK_RUNNING: Task admitted
    TASK_RUNNING --> AGENT_DORMANT: Task complete / waiting
    TASK_RUNNING --> TASK_WAITING: External or user wait
    TASK_WAITING --> TASK_RUNNING: Event / user response
    TASK_RUNNING --> TASK_RECOVERY: Worker or runtime failure
    TASK_RECOVERY --> TASK_RUNNING: Checkpoint restored
    TASK_RECOVERY --> TASK_FAILED: Recovery impossible
    AGENT_DORMANT --> AGENT_TERMINATED: Conversation closed / retention policy
    AGENT_ACTIVE --> AGENT_DORMANT: Worker released
    TASK_RUNNING --> TASK_CANCELLED: User / policy cancellation
    TASK_RUNNING --> TASK_SUCCEEDED: Acceptance criteria met
```

**Identity boundaries:** `tab_id`, `conversation_id`, `agent_id`, `task_id`, and `execution_session_id` are distinct. Closing a tab does not implicitly cancel an independent remote task. Task lifecycle state and verification outcome are separate: verification has criterion-level statuses (`not_started`, `pending`, `passed`, `failed`, `inconclusive`, `not_run`); `Succeeded` requires every mandatory criterion to be `passed` and all side effects reconciled.

## 3. Long-running task execution

```mermaid
flowchart LR
    REQ[User goal] --> PLAN[Plan + acceptance criteria]
    PLAN --> ADMIT[Policy check + resource admission]
    ADMIT --> QUEUE[Bounded task queue]
    QUEUE --> ASSIGN[Assign worker / capability]
    ASSIGN --> EXEC[Execute in selected environment]
    EXEC --> OBS[Events + evidence + artifacts]
    OBS --> CHECK{Step complete?}
    CHECK -->|No| SAVE[Checkpoint durable state]
    SAVE --> WAIT[Wait for event / bounded retry]
    WAIT --> EXEC
    CHECK -->|Yes| VALIDATE[Validate result against criteria]
    VALIDATE -->|Pass| DONE[Persist result]
    VALIDATE -->|Fail| PLAN
    EXEC -->|Failure / disconnect| REC[Reconcile remote state]
    REC --> RESTORE[Restore checkpoint / reassign]
    RESTORE --> EXEC
```

Side-effecting actions require idempotency keys and remote-state reconciliation. Do not assume exactly-once execution.

## 4. Hybrid intelligence and resource control

```mermaid
flowchart TB
    TASK[Task / Agent request] --> COMP[Context Compiler<br/>Relevant memory + evidence + token budget]
    COMP --> ROUTER[Inference Router]
    REG[Model Registry<br/>Capabilities · Versions · License · Hardware] --> ROUTER
    ROUTER --> RULES[Deterministic rules / policy]
    ROUTER --> CLASS[Local classifier / intent model]
    ROUTER --> EMB[Local embedding / reranker]
    ROUTER --> SMALL[Local small LLM]
    ROUTER --> LARGE[Cloud or capable local LLM]
    CLASS --> RESULT[Typed result + provenance]
    EMB --> RESULT
    SMALL --> RESULT
    LARGE --> RESULT
    RULES --> RESULT

    GOV[Resource Governor<br/>CPU · RAM · VRAM · RPM · TPM · Concurrency]
    GOV -. admission / quotas .-> ROUTER
    GOV -. model load / eviction .-> CLASS
    GOV -. model load / eviction .-> EMB
    GOV -. model load / eviction .-> SMALL
    GOV -. budgets .-> LARGE
    RESULT --> VALID[Validation / confidence / abstention]
    VALID --> OUT[Agent / Task Runtime]
```

Policy authorization is deterministic and separate from model routing. Model confidence is not permission and is not a correctness guarantee.

## 5. Shared reliability and data plane

```mermaid
flowchart LR
    PRODUCERS[Tabs · Agents · Tasks · Adapters] --> INGEST[Event Ingestion]
    INGEST --> ORDER[Sequence + Causality + Deduplication]
    ORDER --> STORE[(Durable Event Store)]
    ORDER --> SNAP[Snapshots / Checkpoints]
    STORE --> GRAPH[Context Graph / Retrieval]
    SNAP --> REC[Recovery / Reconciliation]
    GRAPH --> COMP[Context Compiler]
    REC --> TASK[Durable Task Runtime]
    TASK --> PRODUCERS

    GOV[Resource Governor] -. bounded queues / backpressure .-> INGEST
    ISO[Bulkheads · Circuit Breakers · Fair Scheduling] -. isolation .-> TASK
```

Large DOM, media, notebook and workspace payloads are stored as artifacts; events carry references and provenance rather than embedding large payloads.

## 6. One tab, multiple Agents, shared harness

```mermaid
flowchart TB
    TAB[Single Browser Tab / Conversation] --> SUP[Supervisor]
    SUP --> A1[Research Agent]
    SUP --> A2[Coding Agent]
    SUP --> A3[Test Agent]
    SUP --> A4[Review Agent]

    A1 --> T1[Task A]
    A2 --> T2[Task B]
    A3 --> T3[Task C]
    A4 --> T4[Task D]

    T1 --> TR[Durable Task Runtime<br/>Authoritative task state · attempts · leases]
    T2 --> TR
    T3 --> TR
    T4 --> TR

    TR --> GOV[Resource Governor<br/>Admission · reservations]
    TR --> XR[Execution Runtime]
    XR --> LOCK[Resource arbitration<br/>Workspace · files · terminal · tab · session]
    POL[Policy Runtime<br/>Authorization + freshness recheck] --> XR
    XR --> EVID[Execution evidence + artifacts]
    EVID --> VERIFY[Independent verification]
    VERIFY --> RESULT[Task result + provenance]
    RESULT --> TR

    classDef agent fill:#e9f5ec,stroke:#4d9462,color:#173b24
    classDef runtime fill:#fff3df,stroke:#c28a32,color:#4a3210
    classDef store fill:#f1eafe,stroke:#8966b3,color:#302047
    class A1,A2,A3,A4 agent
    class SUP,GOV,XR,LOCK,POL,VERIFY runtime
    class TR,EVID,RESULT store
```

The tab is a user-interface and observation scope, not an Agent container with a fixed cardinality. Agents have separate identities, task scopes and private working memory. Parallel work is allowed only across independent tasks and safely partitioned resources. Conflicting writes and UI actions are serialized through leases/fencing. Agent assertions are not completion evidence; the harness requires acceptance-criteria verification.

## 7. Data integrity, memory, observability and persistence

```mermaid
flowchart TB
    DOMAIN[Canonical domain owners<br/>Task · Agent · Memory · Artifact] --> TX[Single transaction boundary<br/>Domain state + Event Store append + Outbox row]
    HIST --> PROJ[Idempotent projection consumers]
    HIST --> REPLAY[Registered event-to-projection builder]
    PROJ --> ACTIVE[Active projection generation]
    PROJ --> BUILD[Building generation · dual-write]
    REPLAY --> BUILD
    BUILD --> VALIDATE[Complete event receipts · watermark · digest]
    VALIDATE --> SWITCH[Atomic active-generation pointer]
    SWITCH --> ACTIVE
    ACTIVE --> GRAPH[Context Graph<br/>Typed nodes/edges · provenance · temporal validity]
    PROJ --> SEARCH[Retrieval / summaries / embeddings]
    GRAPH --> CTX[Context Compiler]
    SEARCH --> CTX
    MEM[Versioned memory records<br/>Scope · evidence · conflict state] --> EVT
    MEM --> DEL[Deletion / retention tombstones]
    DEL --> SEARCH
    DEL --> GRAPH

    TX --> DB[(Transactional persistence)]
    MEM --> TX
    DB --> HIST[Append-only Event Store history]
    DB --> OUTBOX[Outbox delivery rows]
    OUTBOX --> DISP[Outbox dispatcher]
    DISP --> BUS[External event transport]
    BUS --> PROJ

    ART[Immutable artifacts + hashes] --> DB
    DB --> MIG[Versioned migrations<br/>Expand · backfill · validate · contract]
    DB --> BACKUP[Verified backup / restore]
    BACKUP --> DEL

    TRACE[Trace context + correlation] -.-> OBS[Logs · metrics · traces]
    TASK -.-> OBS
    PROJ -.-> OBS
    DB -.-> OBS
    EXEC[Execution adapters] -.-> OBS
```

Canonical domain records remain authoritative; graph/search/summary/embedding are rebuildable projections. Context Graph rebuilds use an isolated generation: replay and live projection writes populate the candidate without changing active reads; activation occurs only after every Event Store record has a projection receipt. The source watermark and deterministic receipt digest are recorded with the generation. The active-generation pointer changes in one transaction, and the previous generation remains available for read-only inspection. Projection consumers use explicit event-to-graph builders; infrastructure does not infer event semantics. The domain state update, append-only Event Store record and (when external delivery is needed) outbox row commit in one database transaction. The outbox dispatcher delivers committed events at least once; consumers deduplicate. Event Store is the durable event history, while outbox rows track transport delivery and are not a second event store.

Memory corrections append versions, unresolved conflicts remain explicit, and deletion tombstones immediately deny reads while asynchronous projection/artifact cleanup completes. Backup retention is bounded by deployment policy; restore replays tombstones and completes deletion reconciliation before read/write access is enabled. A tombstone alone does not claim physical erasure from an unexpired immutable backup. Database and artifact storage are not assumed to share an atomic transaction. Observability is separate from security audit and does not become a source of domain truth.

---

**Reading order:** Start with the system overview, then lifecycle, long-running execution, model routing, shared reliability/data plane, and the single-tab multi-agent harness.
