"""Test-only Keycloak OIDC and SQLite approval fixture; never used by runtime."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib, json, os, secrets, sqlite3, unittest
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from age_new.policy_runtime import PolicyActionRequest, PolicyDenied, PolicyPrincipal, PolicyRules, PolicyRuntime

OIDC_BASE_URL = os.environ.get("AGE_NEW_TEST_OIDC_URL", "").rstrip("/")
OIDC_REALM = "age-new-test"
OIDC_CLIENT_ID = "age-new-test-client"
OIDC_CLIENT_SECRET = "test-only-client-secret"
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


def _access_token() -> str:
    body = urlencode({
        "grant_type":"password","client_id":OIDC_CLIENT_ID,"client_secret":OIDC_CLIENT_SECRET,
        "username":OIDC_USERNAME,"password":OIDC_PASSWORD,"scope":"openid",
    }).encode()
    response = _json_request(
        f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/protocol/openid-connect/token",
        data=body, headers={"Content-Type":"application/x-www-form-urlencoded"},
    )
    token = response.get("access_token")
    if not isinstance(token, str) or not token:
        raise PolicyDenied("OIDC token response is invalid")
    return token


def _principal_from_verified_token(token: str, *, issuer: str, audience: str, jwks_uri: str) -> PolicyPrincipal:
    try:
        import jwt
        key = jwt.PyJWKClient(jwks_uri, timeout=4).get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,key,algorithms=["RS256"],audience=audience,issuer=issuer,
            options={"require":["exp","iat","sub"]},
        )
        if claims.get("azp") != OIDC_CLIENT_ID:
            raise PolicyDenied("OIDC authorized-party claim is invalid")
        subject, workspace = claims.get("sub"), claims.get("workspace_id")
        realm_access = claims.get("realm_access")
        roles = realm_access.get("roles") if isinstance(realm_access,dict) else None
        if (not isinstance(subject,str) or not subject or not isinstance(workspace,str)
            or not workspace or not isinstance(roles,list)
            or any(not isinstance(role,str) for role in roles)):
            raise PolicyDenied("OIDC principal claims are incomplete")
        capabilities = frozenset(roles).intersection(ALLOWED_TEST_CAPABILITIES)
        if not capabilities:
            raise PolicyDenied("OIDC principal has no allowlisted capability")
        return PolicyPrincipal(
            principal_id=subject,workspace_id=workspace,capabilities=frozenset(capabilities),
            resource_scopes=frozenset({f"workspace:{workspace}"}),
        )
    except PolicyDenied:
        raise
    except Exception as exc:
        raise PolicyDenied("OIDC token verification failed closed") from exc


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
        cls.metadata=_json_request(f"{OIDC_BASE_URL}/realms/{OIDC_REALM}/.well-known/openid-configuration")
        cls.issuer=f"{OIDC_BASE_URL}/realms/{OIDC_REALM}"
        if cls.metadata.get("issuer")!=cls.issuer:
            raise unittest.SkipTest("Keycloak discovery issuer does not match the test realm")
        cls.jwks_uri=cls.metadata["jwks_uri"]

    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.principal=_principal_from_verified_token(
            _access_token(),issuer=self.issuer,audience=OIDC_AUDIENCE,jwks_uri=self.jwks_uri)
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

    def test_tampered_signature_is_rejected(self):
        token=_access_token()
        header,payload,signature=token.split(".")
        changed=("A" if payload[0]!="A" else "B")+payload[1:]
        with self.assertRaisesRegex(PolicyDenied,"verification failed closed"):
            _principal_from_verified_token(
                f"{header}.{changed}.{signature}",issuer=self.issuer,
                audience=OIDC_AUDIENCE,jwks_uri=self.jwks_uri)

    def test_wrong_issuer_and_audience_are_rejected(self):
        token=_access_token()
        for issuer,audience in (("http://issuer.invalid/realm",OIDC_AUDIENCE),
                                (self.issuer,"wrong-audience")):
            with self.subTest(issuer=issuer,audience=audience):
                with self.assertRaises(PolicyDenied):
                    _principal_from_verified_token(
                        token,issuer=issuer,audience=audience,jwks_uri=self.jwks_uri)

    def test_jwks_provider_outage_fails_closed(self):
        with self.assertRaisesRegex(PolicyDenied,"verification failed closed"):
            _principal_from_verified_token(
                _access_token(),issuer=self.issuer,audience=OIDC_AUDIENCE,
                jwks_uri="http://127.0.0.1:1/unavailable")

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
