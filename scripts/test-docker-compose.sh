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
echo "Docker Compose runtime smoke test passed."
