#!/usr/bin/env bash
set -euo pipefail

# Isolated CI-only Compose project. Refuse to overwrite a developer's .env.
if [[ -e .env ]]; then
  echo "Refusing to overwrite existing .env; run this smoke test in a clean checkout." >&2
  exit 2
fi

export COMPOSE_PROJECT_NAME=age-new-compose-smoke
compose() {
  docker compose -p "$COMPOSE_PROJECT_NAME" "$@"
}
cleanup() {
  compose down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -f .env
}
trap cleanup EXIT

cp .env.example .env
sed -i \
  -e 's/AGE_NEW_BROWSER_BRIDGE_PORT=8766/AGE_NEW_BROWSER_BRIDGE_PORT=18766/' \
  -e 's/^AGE_NEW_EXTENSION_ID=.*/AGE_NEW_EXTENSION_ID=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/' \
  -e 's/^AGE_NEW_WORKSPACE_ID=.*/AGE_NEW_WORKSPACE_ID=compose-smoke-workspace/' \
  -e 's/^AGE_NEW_BROWSER_BRIDGE_TOKEN=.*/AGE_NEW_BROWSER_BRIDGE_TOKEN=compose-smoke-pairing-token-0123456789abcdef0123456789abcdef/' \
  .env

compose config --quiet
compose build

# Journal creation is a one-time bootstrap operation, never part of service startup.
compose run --rm --no-deps --entrypoint python age-new -c '
from pathlib import Path
from age_new.persistence import TombstoneJournal
path = Path("/var/lib/age-new/journal/tombstones.jsonl")
path.parent.mkdir(parents=True, exist_ok=True)
TombstoneJournal(path).initialize()
'

if ! compose up -d --wait --wait-timeout 90; then
  compose logs age-new
  exit 1
fi

container_id="$(compose ps -q age-new)"
test -n "$container_id"
test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$container_id")" = "host"
test "$(docker inspect -f '{{.Config.User}}' "$container_id")" = "10001:10001"
test "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$container_id")" = "unless-stopped"

assert_runtime() {
  compose exec -T age-new python -c '
import os
import socket
import sqlite3
from pathlib import Path
from age_new.persistence import TombstoneJournal

assert os.getuid() == 10001, os.getuid()
database_path = Path("/var/lib/age-new/data/age-new.sqlite3")
journal_path = Path("/var/lib/age-new/journal/tombstones.jsonl")
assert database_path.is_file()
assert journal_path.is_file()
with sqlite3.connect(f"file:{database_path}?mode=ro", uri=True) as connection:
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] > 0
journal = TombstoneJournal(journal_path)
assert journal.head_path.is_file()
assert journal.read_all() == ()
with socket.create_connection(("127.0.0.1", 18766), timeout=3):
    pass
try:
    Path("/app/.compose-read-only-probe").write_text("must fail")
except OSError:
    pass
else:
    raise AssertionError("application root filesystem is writable")
'
}

assert_runtime

# Exercise the authenticated HTTP ingress through the container's loopback listener.
compose exec -T age-new python -c '
import json
from datetime import datetime, timezone
from urllib.request import Request, urlopen

extension_id = "a" * 32
token = "compose-smoke-pairing-token-0123456789abcdef0123456789abcdef"
payload = {
    "browser_session_id": "c" * 32,
    "tab_id": "compose-smoke-tab",
    "page_id": "compose-smoke-page",
    "origin": "https://example.com",
    "page_url": "https://example.com/chat",
    "sequence": 1,
    "revision": 1,
    "reason": "output_change",
    "observed_at": datetime.now(timezone.utc).isoformat(),
    "slots": [
        {"slot_ref": "slot-1", "kind": "output", "role": "output",
         "label": "Assistant response", "text": "compose smoke test", "sensitive": False}
    ],
}
request = Request(
    "http://127.0.0.1:18766/v1/browser/observations",
    data=json.dumps(payload).encode(),
    headers={
        "Content-Type": "application/json",
        "Origin": "chrome-extension://" + extension_id,
        "Authorization": "Bearer " + token,
    },
    method="POST",
)
with urlopen(request, timeout=5) as response:
    assert response.status == 202
    assert json.loads(response.read())["accepted"] is True
'

assert_event_appended() {
  compose exec -T age-new python -c '
import sqlite3
from pathlib import Path

database_path = Path("/var/lib/age-new/data/age-new.sqlite3")
with sqlite3.connect(f"file:{database_path}?mode=ro", uri=True) as connection:
    event_count = connection.execute(
        "SELECT COUNT(*) FROM events WHERE event_type = ?",
        ("browser.observation_received",),
    ).fetchone()[0]
    assert event_count == 1, event_count
    generation = connection.execute(
        "SELECT generation_id FROM graph_projection_generations WHERE state = ?",
        ("active",),
    ).fetchone()
    assert generation is not None
    event_nodes = connection.execute(
        "SELECT COUNT(*) FROM graph_generation_nodes "
        "WHERE generation_id = ? AND node_type = ?",
        (generation[0], "Event"),
    ).fetchone()[0]
    assert event_nodes == 1, event_nodes
'
}

assert_recovered_graph() {
  compose exec -T age-new python -c '
import sqlite3
from pathlib import Path

database_path = Path("/var/lib/age-new/data/age-new.sqlite3")
with sqlite3.connect(f"file:{database_path}?mode=ro", uri=True) as connection:
    event_count = connection.execute(
        "SELECT COUNT(*) FROM events WHERE event_type = ?",
        ("browser.observation_received",),
    ).fetchone()[0]
    assert event_count == 1, event_count
    generation = connection.execute(
        "SELECT generation_id FROM graph_projection_generations WHERE state = ?",
        ("active",),
    ).fetchone()
    assert generation is not None
    receipt_count = connection.execute(
        "SELECT COUNT(*) FROM graph_generation_event_receipts WHERE generation_id = ?",
        (generation[0],),
    ).fetchone()[0]
    assert receipt_count == 1, receipt_count
    source_count = connection.execute(
        "SELECT source_event_count FROM graph_projection_generations WHERE generation_id = ?",
        (generation[0],),
    ).fetchone()[0]
    assert source_count == 1, source_count
'
}
assert_event_appended

# Restart must reuse the same DB and journal volumes and recover before listening.
compose restart age-new
for attempt in $(seq 1 45); do
  container_id="$(compose ps -q age-new)"
  health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' "$container_id")"
  if [[ "$health" == "healthy" ]]; then
    break
  fi
  if [[ "$attempt" == "45" ]]; then
    compose logs age-new
    echo "service did not become healthy after restart (health=$health)" >&2
    exit 1
  fi
  sleep 2
done

assert_runtime
assert_recovered_graph

# Recreate (rather than merely restart) the service container. Named volumes
# must preserve the canonical Event Store, tombstone journal and projection
# recovery evidence across container replacement.
previous_container_id="$(compose ps -q age-new)"
test -n "$previous_container_id"
compose up -d --force-recreate --wait --wait-timeout 90 age-new
recreated_container_id="$(compose ps -q age-new)"
test -n "$recreated_container_id"
test "$recreated_container_id" != "$previous_container_id"
assert_runtime
assert_recovered_graph

# A missing journal head anchor is a recovery incident, never an invitation
# for ordinary startup to silently create a new empty deletion history.
compose stop age-new
compose run --rm --no-deps --entrypoint python age-new -c '
from age_new.persistence import TombstoneJournal
journal = TombstoneJournal("/var/lib/age-new/journal/tombstones.jsonl")
journal.head_path.unlink()
'
if compose run --rm --no-deps age-new; then
  echo "service unexpectedly started with a missing tombstone head anchor" >&2
  exit 1
fi
compose run --rm --no-deps --entrypoint python age-new -c '
from age_new.persistence import TombstoneJournal
journal = TombstoneJournal("/var/lib/age-new/journal/tombstones.jsonl")
assert not journal.head_path.exists(), "startup recreated the missing head anchor"
'

echo "Docker Compose runtime, authenticated-ingress, restart, and fail-closed smoke tests passed."
