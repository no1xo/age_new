# Browser observation ingress

The ingress is an observation-only boundary. It does not execute browser actions,
grant capabilities, or authorize a Task/Agent.

## Run locally

Configure these environment variables without committing credentials:

- `AGE_NEW_DB_PATH`: file-backed Age New SQLite database path.
- `AGE_NEW_EXTENSION_ID`: exact 32-character Chrome extension ID from the installed extension.
- `AGE_NEW_BROWSER_BRIDGE_TOKEN`: random pairing secret with at least 32 characters.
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
