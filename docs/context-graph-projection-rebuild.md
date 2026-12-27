# Context Graph projection generation rebuild

Context Graph is a rebuildable read projection; canonical domain records and the append-only Event Store remain authoritative.

## Rebuild contract

Use `GraphProjectionRebuilder(database).rebuild(builder, ...)` with an explicit projection builder:

- The builder receives one canonical `DomainEvent` and returns zero or more domain-specific `GraphProjectionBatch` values; every returned batch must reference that event. The rebuilder also adds one mandatory canonical Event/causality batch per event. Each batch retains its own projection name/version; `builder_version` separately versions the complete event-to-graph mapping.
- Events that do not change a domain-specific projection return an empty iterable; the canonical Event node is still projected. A separate per-event completion receipt records that the builder considered the event, including when live projection consumers had already dual-written one or more graph batches.
- The persistence layer does not infer event semantics from event names or arbitrary payload fields. The caller owns and versions the event-to-graph mapping.
- Replay traverses the complete Event Store in append order and in bounded pages. The builder is invoked for every event on every resume, including events with existing receipts, so a stateful builder can reconstruct deterministic in-memory state after a crash. Existing receipts are verified against the rebuilt output; graph writes are not repeated when they already match. A failed builder leaves the previous active generation untouched and the candidate in `building` state.
- Canonical Event graph scope is derived deterministically: `workspace_id` takes precedence, then `task_id`, then `agent_id`, otherwise Global. Thus events from different Tasks in one Workspace share Workspace graph scope and may have causal edges across Tasks; without a Workspace identity, Task events remain isolated in Task scope. Causal references must still target a previously projected Event node with exactly the same derived scope.
- Task-local `sequence` defines logical Task timeline order independently of physical Event Store append position. For each Task it starts at 1 and advances contiguously by exactly one; Event Store append enforces `MAX(sequence) + 1` inside the SQLite write transaction and rejects gaps, duplicates, and regressions. Task event queries order by `sequence`, while rebuild replays physical append order. A `parent_event_id` or `causation_id` reference to an event in the same Task must point to a lower sequence. Sequence values from different Tasks are not comparable; cross-Task causal edges rely on explicit references and the existing same-graph-scope check.
- Generic live domain projection writes are applied to the active generation and any compatible building generation in the same SQLite transaction. Event Store's canonical Event projection targets the active generation; a concurrent rebuild replays the appended event and activation refuses an incomplete watermark. A conflicting replay receipt fails closed.
- Activation takes a write transaction, verifies one completion receipt per canonical event, computes a deterministic digest over the receipts, records the current Event Store rowid watermark, and switches the active-generation pointer atomically.
- The previous generation is retained as `retired`; graph records and receipts are append-only. Normal retrieval reads only the active generation. Retired generations are available for explicit read-only inspection.

## Operational example

```python
from age_new.persistence import GraphProjectionRebuilder

result = GraphProjectionRebuilder(database).rebuild(
    projection_builder,
    projection_name="context-graph",
    builder_version=2,
    page_size=100,
)
```

The application must supply `projection_builder` for domain-specific mappings; canonical Event nodes and causal edges are supplied by the persistence layer. The repository provides `BrowserObservationProjectionBuilder` for the browser-specific workspace/tab/page/conversation/observation projection for `browser.observation_received`. The rebuilder independently adds an `Event` node batch for every canonical event through `EventGraphProjectionBuilder`, which maps `parent_event_id` to `DERIVED_FROM` and `causation_id` to `CAUSED_BY`; both edges point from the child Event node to the referenced Event node. Event Store append writes the Event node/causal edges to the active generation in the same SQLite transaction. Rebuild uses the same deterministic mapping; concurrent appends are included by replay or detected by the activation watermark/completeness check. Instantiate a fresh browser builder for each rebuild; it is stateful and reconstructs stable Event and browser-node creation history as the full event stream is replayed.

The builder should be a deterministic mapping from a canonical event to zero or more graph batches; increment `builder_version` whenever its semantics change. It must not read untrusted event payloads as executable instructions or invent provenance. Any external artifact references used by graph records must already satisfy the artifact subsystem's integrity contract.

## Failure and concurrency behavior

- The active pointer is not changed until the final completeness check succeeds.
- A candidate is populated separately; active graph queries do not observe partial replay. Generic live domain projection writes may be dual-written into compatible building generations, but they do not mark an event fully replayed; the builder must still process every event and write its per-event completion receipt.
- Generic domain projections applied while a candidate is building are dual-written to the active and candidate generations. Canonical Event writes target the active generation and are picked up by ordered replay; the activation watermark check prevents an incomplete candidate from becoming active.
- If an event is appended but its projection has not yet been applied, activation detects the missing receipt and fails without switching. Run the rebuild again to catch up.
- If the process exits during replay, the candidate remains `building`; a subsequent invocation with the same builder version resumes the unfinished generation.
- Only one building generation per projection name is allowed.
- The browser observation mapping and generic Event/causality mapping are explicit and registered in browser-ingress startup recovery. Event nodes contain only typed envelope identity, scope, and timestamp; arbitrary event payload content is not copied into the graph. Other future graph-producing event families must add explicit deterministic mappings before they can be rebuilt.

## Scope boundary

This implementation does not add search, embeddings, summary projections, an artifact store, or a new event taxonomy. It does not delete retired generations or implement retention/garbage collection. Those require separate retention and backup policy. The digest is an integrity fingerprint of the built receipts, not a cryptographic signature or an independently trusted attestation.


## Rebuild telemetry

Callers may pass an existing telemetry sink to GraphProjectionRebuilder. A successful rebuild emits a bounded, content-free event with elapsed milliseconds, projection name, canonical event count, and source rowid watermark. A failed rebuild emits elapsed milliseconds and the exception class as a stable machine-readable error code, then re-raises the original exception. Telemetry delivery is best-effort and cannot change rebuild or activation outcomes.

The repository's default InMemoryTelemetrySink is bounded and session-scoped. This instrumentation does not create persistent traces, a durable security audit log, a metrics exporter, or automatic application-wide telemetry wiring. Callers must explicitly inject a sink; no event payloads, generation IDs, task IDs, or user content are recorded.
