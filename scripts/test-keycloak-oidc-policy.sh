#!/usr/bin/env bash
set -euo pipefail
container_name="age-new-keycloak-oidc-policy"
port="18090"
image="quay.io/keycloak/keycloak:26.3.3"
fixture_dir="$PWD/tests/fixtures/keycloak"
cleanup() { docker rm -f "$container_name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
if [[ ! -f "$fixture_dir/age-new-test-realm.json" ]]; then
  echo "Keycloak test realm fixture is missing" >&2
  exit 1
fi
cleanup
docker run --detach --rm --name "$container_name" \
  --publish "127.0.0.1:$port:8080" \
  --volume "$fixture_dir:/opt/keycloak/data/import:ro" \
  "$image" start-dev --import-realm >/dev/null
for attempt in $(seq 1 90); do
  if curl --fail --silent \
    "http://127.0.0.1:$port/realms/age-new-test/.well-known/openid-configuration" >/dev/null; then
    break
  fi
  if [[ "$attempt" == "90" ]]; then
    docker logs "$container_name" >&2
    echo "Keycloak test realm did not become ready" >&2
    exit 1
  fi
  sleep 2
done
python -m pip install --disable-pip-version-check -e ".[oidc]"
PYTHONPATH=src python -m unittest tests.test_keycloak_oidc -v
AGE_NEW_TEST_OIDC_URL="http://127.0.0.1:$port" \
  PYTHONPATH=src python -m unittest tests.test_keycloak_oidc_policy_fixture -v
AGE_NEW_TEST_OIDC_URL="http://127.0.0.1:$port" \
  PYTHONPATH=src python -m unittest tests.test_task_runtime_vertical_slice -v
