#!/usr/bin/env bash
set -euo pipefail

suffix="${GITHUB_RUN_ID:-local}"
network_name="age-new-keycloak-prod-${suffix}"
postgres_name="age-new-keycloak-postgres-${suffix}"
keycloak_name="age-new-keycloak-prod-${suffix}"
image="quay.io/keycloak/keycloak:26.3.3"
postgres_image="postgres:16-alpine"
port="18091"
management_port="19091"
fixture_dir="$PWD/tests/fixtures/keycloak"
if [[ -n "${RUNNER_TEMP:-}" ]]; then
  temp_root="$RUNNER_TEMP/age-new-keycloak-production-${suffix}"
else
  temp_root="$(mktemp -d)"
fi
tls_dir="$temp_root/tls"
postgres_password="age-new-ci-only-db-password"

cleanup() {
  docker rm -f "$keycloak_name" "$postgres_name" >/dev/null 2>&1 || true
  docker network rm "$network_name" >/dev/null 2>&1 || true
  rm -rf "$temp_root"
}
trap cleanup EXIT

if [[ ! -f "$fixture_dir/age-new-test-realm.json" ]]; then
  echo "Keycloak test realm fixture is missing" >&2
  exit 1
fi

cleanup
mkdir -p "$tls_dir"
openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout "$tls_dir/tls.key" -out "$tls_dir/tls.crt" -days 1 \
  -subj "/CN=127.0.0.1" \
  -addext "subjectAltName=IP:127.0.0.1,DNS:localhost"
chmod 644 "$tls_dir/tls.key" "$tls_dir/tls.crt"
export SSL_CERT_FILE="$tls_dir/tls.crt"

docker network create "$network_name" >/dev/null
docker run --detach --rm --name "$postgres_name" --network "$network_name" \
  --env POSTGRES_DB=keycloak \
  --env POSTGRES_USER=keycloak \
  --env "POSTGRES_PASSWORD=$postgres_password" \
  --health-cmd="pg_isready -U keycloak -d keycloak" \
  --health-interval=2s --health-timeout=3s --health-retries=45 \
  "$postgres_image" >/dev/null

for attempt in $(seq 1 60); do
  health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' "$postgres_name" 2>/dev/null || true)"
  if [[ "$health" == "healthy" ]]; then
    break
  fi
  if [[ "$attempt" == "60" ]]; then
    docker logs "$postgres_name" >&2
    echo "PostgreSQL did not become healthy" >&2
    exit 1
  fi
  sleep 2
done

# Import the disposable realm into PostgreSQL before starting the server.
# This exercises the production-mode database configuration without relying
# on the development-only startup import path.
docker run --rm --network "$network_name" \
  --env KC_DB=postgres \
  --env KC_DB_URL_HOST="$postgres_name" \
  --env KC_DB_USERNAME=keycloak \
  --env "KC_DB_PASSWORD=$postgres_password" \
  --volume "$fixture_dir:/opt/keycloak/import:ro" \
  "$image" import \
    --file=/opt/keycloak/import/age-new-test-realm.json \
    --override=true

start_keycloak() {
  docker run --detach --rm --name "$keycloak_name" --network "$network_name" \
    --publish "127.0.0.1:$port:8443" \
    --publish "127.0.0.1:$management_port:9000" \
    --volume "$tls_dir:/certs:ro" \
    --env KC_DB=postgres \
    --env KC_DB_URL_HOST="$postgres_name" \
    --env KC_DB_USERNAME=keycloak \
    --env "KC_DB_PASSWORD=$postgres_password" \
    --env "KC_HOSTNAME=https://127.0.0.1:$port" \
    --env KC_HTTP_ENABLED=false \
    --env KC_HEALTH_ENABLED=true \
    --env KC_HTTPS_CERTIFICATE_FILE=/certs/tls.crt \
    --env KC_HTTPS_CERTIFICATE_KEY_FILE=/certs/tls.key \
    "$image" start >/dev/null
}

wait_keycloak_ready() {
  for attempt in $(seq 1 120); do
    if curl --fail --silent --cacert "$tls_dir/tls.crt" \
      "https://127.0.0.1:$management_port/health/ready" >/dev/null; then
      break
    fi
    if [[ "$attempt" == "120" ]]; then
      docker logs "$keycloak_name" >&2
      echo "Production-mode Keycloak did not become ready" >&2
      exit 1
    fi
    sleep 2
  done
  curl --fail --silent --cacert "$tls_dir/tls.crt" \
    "https://127.0.0.1:$port/realms/age-new-test/.well-known/openid-configuration" \
    | python -c 'import json,sys; d=json.load(sys.stdin); assert d["issuer"] == "https://127.0.0.1:18091/realms/age-new-test", d.get("issuer")'
}

start_keycloak
wait_keycloak_ready

# Restart only Keycloak while retaining PostgreSQL. The imported realm and
# persisted signing keys must remain available after the application restart.
docker rm -f "$keycloak_name" >/dev/null
start_keycloak
wait_keycloak_ready

python -m pip install --disable-pip-version-check -e ".[oidc]"
AGE_NEW_TEST_OIDC_URL="https://127.0.0.1:$port" \
  PYTHONPATH=src python -m unittest tests.test_keycloak_oidc_policy_fixture -v
AGE_NEW_TEST_OIDC_URL="https://127.0.0.1:$port" \
  PYTHONPATH=src python -m unittest tests.test_task_runtime_vertical_slice -v
