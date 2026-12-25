#!/usr/bin/env bash
set -euo pipefail

container_name="age-new-wiremock-reconciliation"
port="18089"
image="wiremock/wiremock:3.13.1"

cleanup() {
  docker rm -f "$container_name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

cleanup
docker run --detach --rm --name "$container_name" \
  --publish "127.0.0.1:${port}:8080" \
  "$image" --verbose >/dev/null

for attempt in $(seq 1 30); do
  if curl --fail --silent "http://127.0.0.1:${port}/__admin/health" >/dev/null; then
    break
  fi
  if [[ "$attempt" == "30" ]]; then
    docker logs "$container_name" >&2
    echo "WireMock did not become healthy" >&2
    exit 1
  fi
  sleep 1
done

AGE_NEW_WIREMOCK_URL="http://127.0.0.1:${port}" \
  PYTHONPATH=src python -m unittest tests.test_wiremock_remote_reconciliation -v
