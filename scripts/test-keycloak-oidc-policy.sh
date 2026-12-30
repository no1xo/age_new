#!/usr/bin/env bash
set -euo pipefail
container_name="age-new-keycloak-oidc-policy"
port="18090"
image="quay.io/keycloak/keycloak:26.3.3"
fixture_dir="$PWD/tests/fixtures/keycloak"
temp_root="${RUNNER_TEMP:-$(mktemp -d)}"
tls_dir="$temp_root/age-new-keycloak-tls"
cleanup() {
  docker rm -f "$container_name" >/dev/null 2>&1 || true
  rm -rf "$tls_dir"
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
# The disposable container runs as an unprivileged user. This private key is
# generated for this CI invocation only and is never persisted or reused.
chmod 644 "$tls_dir/tls.key" "$tls_dir/tls.crt"
export SSL_CERT_FILE="$tls_dir/tls.crt"
docker run --detach --rm --name "$container_name" \
  --publish "127.0.0.1:$port:8443" \
  --volume "$fixture_dir:/opt/keycloak/data/import:ro" \
  --volume "$tls_dir:/certs:ro" \
  "$image" start-dev \
    --hostname="https://127.0.0.1:$port" \
    --http-enabled=false \
    --https-certificate-file=/certs/tls.crt \
    --https-certificate-key-file=/certs/tls.key \
    --import-realm >/dev/null
for attempt in $(seq 1 90); do
  if curl --fail --silent --cacert "$tls_dir/tls.crt" \
    "https://127.0.0.1:$port/realms/age-new-test/.well-known/openid-configuration" >/dev/null; then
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
AGE_NEW_TEST_OIDC_URL="https://127.0.0.1:$port" \
  PYTHONPATH=src python -m unittest tests.test_keycloak_oidc_policy_fixture -v
AGE_NEW_TEST_OIDC_URL="https://127.0.0.1:$port" \
  PYTHONPATH=src python -m unittest tests.test_task_runtime_vertical_slice -v
