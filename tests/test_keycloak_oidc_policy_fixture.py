"""Test-only Keycloak OIDC and SQLite approval fixture; never used by runtime."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import base64, hashlib, json, os, secrets, sqlite3, time, unittest
from html.parser import HTMLParser
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, urlopen
from age_new.keycloak_oidc import KeycloakOIDCConfig, KeycloakOIDCPrincipalResolver
from age_new.policy_runtime import PolicyActionRequest, PolicyDenied, PolicyRules, PolicyRuntime

OIDC_BASE_URL = os.environ.get("AGE_NEW_TEST_OIDC_URL", "").rstrip("/")
OIDC_REALM = "age-new-test"
OIDC_CLIENT_ID = "age-new-test-client"
OIDC_USERNAME = "test-operator"
OIDC_PASSWORD = "test-only-password"
OIDC_AUDIENCE = "age-new-test-api"
ALLOWED_TEST_CAPABILITIES = frozenset({"browser.click", "workspace.file.write"})


def _json_request(url: str, *, data: bytes | None = None, headers: dict | None = None) -> dict:
    try:
        with urlopen(Request(url, data=data, headers=headers or {}), timeout=4) as response:
            return json.loads(response.read())
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from test identity provider: {detail}") from exc


class _LoginFormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form" and self.action is None:
            self.action = values.get("action")
        elif tag == "input":
            name = values.get("name")
            if name:
                self.fields[name] = values.get("value", "")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _access_token(*, verifier_override: str | None = None) -> str:
    """Obtain a real Keycloak user token using Authorization Code + PKCE S256."""
    from http.cookiejar import CookieJar
    from urllib.parse import parse_qs, urljoin, urlsplit
    from urllib.request import HTTPCookieProcessor, build_opener
    metadata = _json_request(
        f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/.well-known/openid-configuration"
    )
    issuer = f"{OIDC_BASE_URL}/realms/{OIDC_REALM}"
    if metadata.get("issuer") != issuer:
        raise PolicyDenied("OIDC discovery issuer does not match configured issuer")

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    redirect_uri = "http://127.0.0.1:1/callback"
    query = urlencode({
        "client_id": OIDC_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    cookies = CookieJar()
    opener = build_opener(HTTPCookieProcessor(cookies))
    with opener.open(f"{metadata['authorization_endpoint']}?{query}", timeout=5) as response:
        login_html = response.read().decode("utf-8", errors="replace")
    parser = _LoginFormParser()
    parser.feed(login_html)
    if not parser.action or "username" not in parser.fields:
        raise PolicyDenied("Keycloak did not return the expected login form")
    parser.fields.update({"username": OIDC_USERNAME, "password": OIDC_PASSWORD})
    login_url = urljoin(metadata["authorization_endpoint"], parser.action)
    body = urlencode(parser.fields).encode("utf-8")
    no_redirect = build_opener(HTTPCookieProcessor(cookies), _NoRedirect())
    try:
        with no_redirect.open(Request(
            login_url, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ), timeout=5) as response:
            location = response.headers.get("Location")
    except HTTPError as exc:
        if exc.code not in {302, 303}:
            raise
        location = exc.headers.get("Location")
    if not location:
        raise PolicyDenied("Keycloak login did not return an authorization redirect")
    callback = urlsplit(location)
    callback_params = parse_qs(callback.query)
    if callback_params.get("state", [None])[0] != state:
        raise PolicyDenied("OIDC state validation failed")
    code = callback_params.get("code", [None])[0]
    if not code:
        raise PolicyDenied("Keycloak authorization response did not contain a code")

    token_body = urlencode({
        "grant_type": "authorization_code",
        "client_id": OIDC_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "code": code,
        "code_verifier": verifier if verifier_override is None else verifier_override,
    }).encode("utf-8")
    token_response = _json_request(
        metadata["token_endpoint"],
        data=token_body,
        headers=_oidc_client_auth_headers(),
    )
    access_token = token_response.get("access_token")
    id_token = token_response.get("id_token")
    if not isinstance(access_token, str) or not access_token:
        raise PolicyDenied("Keycloak token response did not contain an access token")
    if not isinstance(id_token, str) or not id_token:
        raise PolicyDenied("Keycloak token response did not contain an ID token")

    # Validate the OIDC nonce in the ID token as part of the real login exchange.
    import jwt
    signing_key = jwt.PyJWKClient(metadata["jwks_uri"], timeout=5).get_signing_key_from_jwt(id_token).key
    id_claims = jwt.decode(
        id_token, signing_key, algorithms=["RS256"],
        audience=OIDC_CLIENT_ID, issuer=issuer,
    )
    if id_claims.get("nonce") != nonce:
        raise PolicyDenied("OIDC nonce validation failed")
    return access_token



OIDC_CLIENT_SECRET = "test-only-client-secret"


def _oidc_client_auth_headers() -> dict[str, str]:
    credentials = base64.b64encode(
        f"{OIDC_CLIENT_ID}:{OIDC_CLIENT_SECRET}".encode("utf-8")
    ).decode("ascii")
    return {
        "Authorization": f"Basic {credentials}",
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _introspect_access_token(access_token: str) -> dict:
    metadata = _json_request(
        f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/.well-known/openid-configuration"
    )
    body = urlencode({
        "token": access_token,
        "token_type_hint": "access_token",
    }).encode("utf-8")
    return _json_request(
        metadata["introspection_endpoint"],
        data=body,
        headers=_oidc_client_auth_headers(),
    )


def _revoke_access_token(access_token: str) -> int:
    metadata = _json_request(
        f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/.well-known/openid-configuration"
    )
    body = urlencode({
        "token": access_token,
        "token_type_hint": "access_token",
    }).encode("utf-8")
    try:
        with urlopen(Request(
            metadata["revocation_endpoint"],
            data=body,
            headers=_oidc_client_auth_headers(),
        ), timeout=5) as response:
            response.read()
            return response.status
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Keycloak token revocation failed ({exc.code}): {detail}") from exc



OIDC_ADMIN_CLIENT_ID = "age-new-test-admin"
OIDC_ADMIN_CLIENT_SECRET = "test-only-admin-secret"


def _admin_access_token() -> str:
    metadata = _json_request(
        f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/.well-known/openid-configuration"
    )
    credentials = base64.b64encode(
        f"{OIDC_ADMIN_CLIENT_ID}:{OIDC_ADMIN_CLIENT_SECRET}".encode("utf-8")
    ).decode("ascii")
    body = urlencode({"grant_type": "client_credentials"}).encode("utf-8")
    response = _json_request(
        metadata["token_endpoint"],
        data=body,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    token = response.get("access_token")
    if not isinstance(token, str) or not token:
        raise PolicyDenied("Keycloak test admin client did not receive an access token")
    return token


def _admin_json_request(path: str, *, access_token: str, body: dict | None = None):
    payload = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {access_token}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = Request(
        f"{OIDC_BASE_URL}{path}",
        data=payload,
        headers=headers,
    )
    with urlopen(request, timeout=5) as response:
        content = response.read()
        return json.loads(content) if content else None


def _create_test_signing_key_provider() -> None:
    admin_token = _admin_access_token()
    realm = _admin_json_request(
        f"/admin/realms/{OIDC_REALM}",
        access_token=admin_token,
    )
    if not isinstance(realm, dict) or not isinstance(realm.get("id"), str):
        raise PolicyDenied("Keycloak test realm metadata is incomplete")
    component = {
        "name": "age-new-ci-rsa-rotation",
        "providerId": "rsa-generated",
        "providerType": "org.keycloak.keys.KeyProvider",
        "parentId": realm["id"],
        "config": {
            "priority": ["1000"],
            "enabled": ["true"],
            "active": ["true"],
            "keySize": ["2048"],
        },
    }
    _admin_json_request(
        f"/admin/realms/{OIDC_REALM}/components",
        access_token=admin_token,
        body=component,
    )


def _approval_action_digest(request: PolicyActionRequest) -> str:
    value = {
        "principal_id":request.principal_id,"workspace_id":request.workspace_id,
        "task_id":request.task_id,"agent_id":request.agent_id,"capability":request.capability,
        "action":request.action,"arguments_sha256":request.arguments_sha256,
        "resource_scope":request.resource_scope,"tab_id":request.tab_id,"origin":request.origin,
        "observation_id":request.observation_id,"observation_version":request.observation_version,
        "observed_at":request.observed_at.astimezone(timezone.utc).isoformat() if request.observed_at else None,
    }
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()


class _SQLiteApprovalFixture:
    """Ephemeral fixture; issuance/revocation are not production workflows."""
    def __init__(self, *, clock):
        self.connection=sqlite3.connect(":memory:")
        self.clock=clock
        self.connection.execute("""CREATE TABLE approvals(
            reference TEXT PRIMARY KEY,principal_id TEXT NOT NULL,workspace_id TEXT NOT NULL,
            capability TEXT NOT NULL,action_digest TEXT NOT NULL,expires_at REAL NOT NULL,revoked_at REAL)""")
        self.connection.commit()

    def issue(self, request: PolicyActionRequest, *, ttl_seconds: int=30) -> str:
        reference=secrets.token_urlsafe(24)
        self.connection.execute(
            "INSERT INTO approvals VALUES(?,?,?,?,?,?,NULL)",
            (reference,request.principal_id,request.workspace_id,request.capability,
             _approval_action_digest(request),self.clock().timestamp()+ttl_seconds),
        )
        self.connection.commit()
        return reference

    def revoke(self, reference: str) -> None:
        self.connection.execute("UPDATE approvals SET revoked_at=? WHERE reference=?",
                                (self.clock().timestamp(),reference))
        self.connection.commit()

    def verify(self, reference: str, request: PolicyActionRequest) -> bool:
        row=self.connection.execute(
            "SELECT principal_id,workspace_id,capability,action_digest,expires_at,revoked_at FROM approvals WHERE reference=?",
            (reference,),
        ).fetchone()
        if row is None:
            return False
        principal,workspace,capability,digest,expiry,revoked=row
        return (revoked is None and expiry>self.clock().timestamp()
                and principal==request.principal_id and workspace==request.workspace_id
                and capability==request.capability
                and secrets.compare_digest(digest,_approval_action_digest(request)))

    def close(self):
        self.connection.close()


class KeycloakOIDCPolicyFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not OIDC_BASE_URL:
            raise unittest.SkipTest("AGE_NEW_TEST_OIDC_URL is required; use scripts/test-keycloak-oidc-policy.sh")
        cls.metadata = _json_request(
            f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/.well-known/openid-configuration"
        )
        cls.issuer = f"{OIDC_BASE_URL}/realms/{OIDC_REALM}"
        if cls.metadata.get("issuer") != cls.issuer:
            raise AssertionError("Keycloak discovery issuer does not match the configured test issuer")
        cls.jwks_uri = cls.metadata["jwks_uri"]
        cls.oidc_config = KeycloakOIDCConfig(
            issuer=cls.issuer,
            audience=OIDC_AUDIENCE,
            authorized_party=OIDC_CLIENT_ID,
            jwks_uri=cls.jwks_uri,
            revocation_endpoint=cls.metadata["revocation_endpoint"],
            role_capabilities={
                "browser.click": frozenset({"browser.click"}),
                "workspace.file.write": frozenset({"workspace.file.write"}),
            },
            workspace_claim="workspace_id",
            jwks_timeout_seconds=5,
            jwks_cache_seconds=30,
            jwks_refresh_cooldown_seconds=1.0,
        )
        cls.resolver = KeycloakOIDCPrincipalResolver(cls.oidc_config)

    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.access_token = _access_token()
        self.principal = self.resolver.resolve(self.access_token)
        self.request=PolicyActionRequest(
            principal_id=self.principal.principal_id,workspace_id=self.principal.workspace_id,
            task_id="task-oidc-fixture",agent_id="agent-oidc-fixture",capability="browser.click",
            action="click",arguments_sha256="a"*64,
            resource_scope=f"workspace:{self.principal.workspace_id}",tab_id="tab-oidc-fixture",
            origin="https://example.test",observation_id="observation-oidc-fixture",
            observation_version=1,observed_at=self.now-timedelta(seconds=1),
            requires_approval=True,approval_reference=None,policy_version="policy-oidc-fixture-v1",
            task_lease_id="task-lease-oidc-fixture",task_fencing_token=1,
            resource_lease_id="resource-lease-oidc-fixture",resource_fencing_token=1)
        self.rules=PolicyRules(
            policy_version="policy-oidc-fixture-v1",allowed_capabilities=ALLOWED_TEST_CAPABILITIES,
            allowed_origins=frozenset({"https://example.test"}),
            max_observation_age_seconds=30,max_decision_age_seconds=10)
        self.clock_value=self.now
        self.approvals=_SQLiteApprovalFixture(clock=lambda:self.clock_value)

    def tearDown(self):
        self.approvals.close()

    def test_verified_oidc_identity_and_approval_authorize_policy(self):
        self.assertEqual(self.principal.workspace_id,"workspace-1")
        self.assertEqual(self.principal.capabilities,ALLOWED_TEST_CAPABILITIES)
        self.assertEqual(self.principal.resource_scopes,frozenset({"workspace:workspace-1"}))
        ref=self.approvals.issue(self.request)
        request=replace(self.request,approval_reference=ref)
        decision=PolicyRuntime(self.rules,approval_verifier=self.approvals.verify).authorize(
            self.principal,request,now=self.now)
        self.assertEqual(decision.policy_version,self.rules.policy_version)

    def test_keycloak_rejects_a_mismatched_pkce_verifier(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
            _access_token(verifier_override="deliberately-wrong-pkce-verifier")

    def test_tampered_signature_is_rejected(self):
        token=_access_token()
        header,payload,signature=token.split(".")
        changed=("A" if payload[0]!="A" else "B")+payload[1:]
        with self.assertRaises(PolicyDenied):
            self.resolver.resolve(f"{header}.{changed}.{signature}")

    def test_wrong_issuer_and_audience_are_rejected(self):
        token=_access_token()
        from dataclasses import replace as dataclass_replace
        for config in (
            dataclass_replace(self.oidc_config, issuer="https://issuer.invalid/realm"),
            dataclass_replace(self.oidc_config, audience="wrong-audience"),
        ):
            with self.subTest(issuer=config.issuer, audience=config.audience):
                with self.assertRaises(PolicyDenied):
                    KeycloakOIDCPrincipalResolver(config).resolve(token)

    def test_keycloak_signing_key_rotation_refreshes_cached_jwks(self):
        import jwt

        old_kid = jwt.get_unverified_header(self.access_token)["kid"]
        self.resolver.resolve(self.access_token)  # Prime the resolver's JWKS cache.
        cache_primed_at = time.monotonic()
        before = _json_request(self.jwks_uri)
        self.assertIn(old_kid, {key.get("kid") for key in before.get("keys", [])})

        _create_test_signing_key_provider()

        new_token = None
        new_kid = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            candidate = _access_token()
            candidate_kid = jwt.get_unverified_header(candidate)["kid"]
            if candidate_kid != old_kid:
                new_token = candidate
                new_kid = candidate_kid
                break
            time.sleep(0.25)
        self.assertIsNotNone(new_token, "Keycloak did not start signing with the rotated key")

        # Keycloak's key provider and public JWKS may become visible on
        # slightly different request boundaries. Wait for the new kid to be
        # published before exercising the resolver's deliberately stale cache.
        observed_kids = set()
        while time.monotonic() < deadline:
            published = _json_request(self.jwks_uri)
            observed_kids = {key.get("kid") for key in published.get("keys", [])}
            if new_kid in observed_kids:
                break
            time.sleep(0.25)
        self.assertIn(
            new_kid,
            observed_kids,
            f"Rotated kid {new_kid!r} was not published by Keycloak JWKS; observed {observed_kids!r}",
        )

        # PyJWT rate-limits forced refreshes after an unknown kid. Wait out the
        # configured one-second cooldown so the same cached client can refresh.
        remaining_cooldown = self.oidc_config.jwks_refresh_cooldown_seconds - (
            time.monotonic() - cache_primed_at
        )
        if remaining_cooldown > 0:
            time.sleep(remaining_cooldown + 0.05)

        # The same resolver instance still has the pre-rotation JWKS cached.
        # PyJWT must refresh on the previously unknown kid and verify the token.
        new_principal = self.resolver.resolve(new_token)
        self.assertEqual(new_principal.principal_id, self.principal.principal_id)

        # Keycloak retains the old key as passive during graceful rotation.
        old_principal = self.resolver.resolve(self.access_token)
        self.assertEqual(old_principal.principal_id, self.principal.principal_id)
        after = _json_request(self.jwks_uri)
        after_kids = {key.get("kid") for key in after.get("keys", [])}
        self.assertIn(old_kid, after_kids)
        self.assertIn(new_kid, after_kids)

    def test_keycloak_revocation_requires_online_introspection(self):
        before = _introspect_access_token(self.access_token)
        self.assertIs(before.get("active"), True)

        self.assertEqual(_revoke_access_token(self.access_token), 200)

        after = _introspect_access_token(self.access_token)
        self.assertIs(after.get("active"), False)

        # The production resolver verifies the signed JWT offline. Revocation
        # at Keycloak does not invalidate an already-issued JWT locally.
        still_valid_offline = self.resolver.resolve(self.access_token)
        self.assertEqual(still_valid_offline.principal_id, self.principal.principal_id)

    def test_jwks_provider_outage_fails_closed(self):
        with self.assertRaisesRegex(PolicyDenied,"verification failed closed"):
            KeycloakOIDCPrincipalResolver(
                __import__("dataclasses").replace(
                    self.oidc_config,
                    jwks_uri="https://127.0.0.1:1/unavailable",
                )
            ).resolve(self.access_token)

    def test_approval_revocation_is_rechecked_before_execution(self):
        ref=self.approvals.issue(self.request)
        request=replace(self.request,approval_reference=ref)
        runtime=PolicyRuntime(self.rules,approval_verifier=self.approvals.verify)
        decision=runtime.authorize(self.principal,request,now=self.now)
        self.approvals.revoke(ref)
        with self.assertRaisesRegex(PolicyDenied,"user approval is invalid"):
            runtime.revalidate(
                decision,self.principal,request,now=self.now+timedelta(seconds=1),
                active_task_lease_id=request.task_lease_id,
                active_task_fencing_token=request.task_fencing_token,
                active_resource_lease_id=request.resource_lease_id,
                active_resource_fencing_token=request.resource_fencing_token)

    def test_approval_expiry_and_action_digest_mismatch_are_denied(self):
        expired=self.approvals.issue(self.request,ttl_seconds=0)
        with self.assertRaisesRegex(PolicyDenied,"user approval is invalid"):
            PolicyRuntime(self.rules,approval_verifier=self.approvals.verify).authorize(
                self.principal,replace(self.request,approval_reference=expired),now=self.now)
        ref=self.approvals.issue(self.request)
        changed=replace(self.request,arguments_sha256="b"*64,approval_reference=ref)
        with self.assertRaisesRegex(PolicyDenied,"user approval is invalid"):
            PolicyRuntime(self.rules,approval_verifier=self.approvals.verify).authorize(
                self.principal,changed,now=self.now)

    def test_approval_cannot_be_replayed_across_principal_workspace_capability_or_task(self):
        reference = self.approvals.issue(self.request)
        altered_requests = (
            replace(self.request, principal_id="different-principal"),
            replace(self.request, workspace_id="different-workspace"),
            replace(self.request, capability="workspace.file.write"),
            replace(self.request, task_id="different-task"),
            replace(self.request, resource_scope="workspace:different-workspace"),
        )
        for altered in altered_requests:
            with self.subTest(
                principal=altered.principal_id,
                workspace=altered.workspace_id,
                capability=altered.capability,
                task=altered.task_id,
                resource_scope=altered.resource_scope,
            ):
                self.assertFalse(self.approvals.verify(reference, altered))

    def test_approval_store_failure_fails_closed(self):
        ref=self.approvals.issue(self.request)
        request=replace(self.request,approval_reference=ref)
        self.approvals.connection.execute("DROP TABLE approvals")
        self.approvals.connection.commit()
        with self.assertRaisesRegex(PolicyDenied,"verification failed closed"):
            PolicyRuntime(self.rules,approval_verifier=self.approvals.verify).authorize(
                self.principal,request,now=self.now)


if __name__=="__main__":
    unittest.main()
