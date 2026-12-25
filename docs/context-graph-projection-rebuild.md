# Context Graph projection generation rebuild

Context Graph is a rebuildable read projection; canonical domain records and the append-only Event Store remain authoritative.

## Rebuild contract

Use `GraphProjectionRebuilder(database).rebuild(builder, ...)` with an explicit projection builder:

- The builder receives one canonical `DomainEvent` and returns zero or more `GraphProjectionBatch` values; every returned batch must reference that event. Each batch retains its own projection name/version; `builder_version` separately versions the complete event-to-graph mapping.
- Events that do not change the graph return an empty iterable. A separate per-event completion receipt records that the builder considered the event, including when live projection consumers had already dual-written one or more graph batches.
- The persistence layer does not infer event semantics from event names or arbitrary payload fields. The caller owns and versions the event-to-graph mapping.
- Replay traverses the complete Event Store in append order and in bounded pages. The builder is invoked for every event on every resume, including events with existing receipts, so a stateful builder can reconstruct deterministic in-memory state after a crash. Existing receipts are verified against the rebuilt output; graph writes are not repeated when they already match. A failed builder leaves the previous active generation untouched and the candidate in `building` state.
- Live projection writes are applied to the active generation and any compatible building generation in the same SQLite transaction. A conflicting replay receipt fails closed.
- Activation takes a write transaction, verifies one completion receipt per canonical event, computes a deterministic digest over the receipts, records the current Event Store rowid watermark, and switches the active-generation pointer atomically.
- The previous generation is retained as `retired`; graph records and receipts are append-only. Normal retrieval reads only the active generation. Retired generations are available for explicit read-only inspection.

## Operational example

```python
from age_new.persistence import GraphProjectionRebuilder

result = GraphProjectionRebuilder(database).rebuild(
    projection_builder,
    projection_name="context-graph",
    builder_version=1,
    page_size=100,
)
```

The application must supply `projection_builder`. The repository now provides `BrowserObservationProjectionBuilder` for the existing `browser.observation_received` projection; it rebuilds the same workspace/tab/page/conversation/observation nodes and provenance edges from the stored observation event payload. Other event types currently produce no graph batches. Instantiate a fresh builder for each rebuild; it is stateful and reconstructs stable-node creation history as the full event stream is replayed.

The builder should be a deterministic mapping from a canonical event to zero or more graph batches; increment `builder_version` whenever its semantics change. It must not read untrusted event payloads as executable instructions or invent provenance. Any external artifact references used by graph records must already satisfy the artifact subsystem's integrity contract.

## Failure and concurrency behavior

- The active pointer is not changed until the final completeness check succeeds.
- A candidate is populated separately; active graph queries do not observe partial replay. Live projection writes are dual-written into compatible building generations, but they do not mark an event fully replayed; the builder must still process every event and write its per-event completion receipt.
- Events projected while a candidate is building are dual-written to the active and candidate generations.
- If an event is appended but its projection has not yet been applied, activation detects the missing receipt and fails without switching. Run the rebuild again to catch up.
- If the process exits during replay, the candidate remains `building`; a subsequent invocation with the same builder version resumes the unfinished generation.
- Only one building generation per projection name is allowed.
- The browser observation mapping is now available as an explicit builder, but no default application-wide rebuild command is registered. Other future graph-producing event families must add explicit deterministic builder mappings before they can be rebuilt.

## Scope boundary

This implementation does not add search, embeddings, summary projections, an artifact store, or a new event taxonomy. It does not delete retired generations or implement retention/garbage collection. Those require separate retention and backup policy. The digest is an integrity fingerprint of the built receipts, not a cryptographic signature or an independently trusted attestation.
