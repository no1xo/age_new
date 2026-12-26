# Browser observation ingress

For durable storage provisioning, journal recovery, and restore/cutover sequencing, see the [Deployment and disaster-recovery runbook](./deployment-recovery-runbook.md).

The ingress is an observation-only boundary. It does not execute browser actions,
grant capabilities, or authorize a Task/Agent.

## Run locally

Configure these environment variables without committing credentials:

- `AGE_NEW_DB_PATH`: file-backed Age New SQLite database path.
- `AGE_NEW_TOMBSTONE_JOURNAL_PATH`: pre-provisioned append-only tombstone journal path. It must be in a persistent directory separate from the live database and backup directories. The service deliberately does not create a missing journal at startup.
- `AGE_NEW_EXTENSION_ID`: exact 32-character Chrome extension ID from the installed extension.
- `AGE_NEW_BROWSER_BRIDGE_TOKEN`: random pairing secret with at least 32 characters. Use a distinct secret for each paired extension installation; rotating it changes the authenticated source namespace.
- `AGE_NEW_WORKSPACE_ID`: existing, explicitly provisioned Workspace ID; required. The service never creates a Workspace automatically and never falls back to global scope.
- `AGE_NEW_BROWSER_BRIDGE_PORT`: optional port (default `8766`).

Generate a pairing secret with Python's standard library:

```sh
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Start the service from the repository root:

```sh
PYTHONPATH=src python -m age_new.browser_ingress
```

Each accepted observation is appended with this `workspace_id` and projected atomically into the Context Graph as Workspace, BrowserTab, Page, and Observation nodes; when a stable explicit conversation reference is present, a Conversation node is also projected. All nodes and provenance edges use the same workspace scope. Missing or invalid workspace configuration prevents startup; no global fallback is permitted.

The service binds only to `127.0.0.1`. It rejects unexpected Host and Origin
headers, requires the exact configured extension Origin and a Bearer pairing
secret, limits request bodies to 64 KiB, and does not log request contents.

## Endpoint

`POST http://127.0.0.1:8766/v1/browser/observations`

Headers:

- `Origin: chrome-extension://<configured-extension-id>`
- `Authorization: Bearer <pairing-secret>`
- `Content-Type: application/json`

The JSON object is strict and versioned by the typed Python contract. Required
fields are `browser_session_id` (32 lowercase hex characters), `tab_id`,
`page_id`, canonical `origin`, `page_url`, positive `sequence`,
positive `revision`, `reason`, timezone-aware `observed_at`, and 1–40
sanitized `slots`. An optional `conversation_ref` may carry a single stable identifier explicitly exposed by the page application; it is normalized into an origin-scoped opaque `ConversationId` before persistence. Each slot contains `slot_ref`, `kind`, `role`,
`label`, `text`, and boolean `sensitive`.

For Context lineage, an optional `context_id` remains the application-provided identity and takes precedence. When that is absent, the extension may provide `context_source_id` (32 lowercase hex characters), a stable random handle for one independently observed Context lineage, shared across tabs/pages that genuinely belong to that lineage. It must not be derived from tab, page, conversation, model, browser-session, URL, or origin identifiers. The handle is bound to the authenticated pairing using a keyed digest before persistence; the raw handle and pairing secret are never stored in the event payload. The first observation for a new handle must include `context_signal: "started"`; an explicit reset must include `context_signal: "reset"`; explicit termination uses `context_signal: "terminated"`. These produce typed `context.started`, `context.reset`, and `context.terminated` events in the same SQLite transaction as the observation. A termination observation retains the final Context ID; subsequent observations without a new explicit `started` signal have no Context ID. A new `started` signal may begin a new lineage on the same source handle after termination. Subsequent observations within an active lineage omit `context_signal` and reuse the durable observed Context ID. A new handle without an explicit start signal, or an observation without either application `context_id` or `context_source_id`, remains without a Context ID (`unknown`); the server does not infer continuity or termination.

The browser extension is maintained separately in [`no1xo/age_work`](https://github.com/no1xo/age_work). Its current Age New bridge sends browser-session, tab, page, sanitized slot, and optional application-exposed `conversation_ref` data; it does not send `context_source_id` or Context lifecycle signals. The extension's per-document random browser session identifier and DOM-exposed conversation reference are not valid substitutes for a Context lineage handle. The current content observer has no verified application-level start, reset, or termination signal. Therefore the extension-to-ingress Context lifecycle remains intentionally unknown; do not infer it from navigation, SPA changes, conversation markers, tab closure, or browser-session changes.

Sequence is strictly increasing within a Browser session. Revision starts at 1
for each Page and increases for subsequent observations of that Page. A new
PageId starts at revision 1. Freshness is reconstructed from the immutable event
history inside the same SQLite write transaction before an observation is
appended; duplicate or stale observations receive HTTP 409.

Sensitive slots must carry only the literal `[REDACTED]` marker and set
`sensitive: true`. Raw DOM nodes, executable scripts, action requests, and
unredacted credential or personal-data values are not accepted by this contract.

Successful intake returns HTTP 202 with the accepted sequence, revision, and
sanitized snapshot hash. This acknowledges durable observation intake only; it
does not mean an Agent processed the observation or that any browser action ran. Graph projection is an idempotent, same-transaction projection of the accepted event.


## Tab close lifecycle

When the opt-in extension bridge is enabled, a closed Chrome tab sends
`POST /v1/browser/tabs/closed` with the exact extension Origin, the same Bearer
pairing secret, and `{"tab_id":"chrome-tab-<id>","browser_session_id":"<32 lowercase hex>" }`.
The ingress accepts the close only when that browser session matches the latest
durably accepted observation for the tab in the configured Workspace. A stale or
replayed close for an older session is rejected with HTTP 409. The close event and
suspension of all non-terminal Agents bound to that immutable TabId are committed
in one SQLite transaction. Repeated close notifications for the same session are
idempotent. Tasks are not cancelled, reassigned, or modified.

A different Chrome tab that exposes the same application conversation remains a
different immutable TabId scope. It cannot inherit or rebind the previous tab's
Agent; the existing conversation scope conflict remains HTTP 409.


## Tombstone journal provisioning

Provision the journal once, before starting the service, by calling
`TombstoneJournal(path).initialize()` from a controlled deployment/bootstrap
step after creating its parent directory. Do not run initialization as a normal
startup action: if an existing journal or its head anchor is missing, startup
must fail closed rather than silently create a new empty history.

The journal and SQLite database must be backed up/replicated independently.
A different directory on the same disk is not protection against total disk loss.
