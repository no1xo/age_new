from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import base64
import importlib.util
import multiprocessing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from age_new.credential_revocation import (
    CredentialRevocationError,
    CredentialRevocationService,
    KeycloakOIDCTokenRevoker,
)
from age_new.keycloak_oidc import KeycloakOIDCConfig, KeycloakOIDCPrincipalResolver
from age_new.policy_runtime import PolicyDenied
from age_new.persistence import SQLiteDatabase


def _cross_process_pending_writer(path: str, credential_ref: str, ready, start, done):
    database = SQLiteDatabase(path)
    database.initialize()
    ready.set()
    if not start.wait(10):
        raise RuntimeError("parent did not release cross-process test gate")
    with database.transaction() as unit:
        unit.set_credential_revocation_state(
            credential_ref, "pending", at=datetime.now(timezone.utc),
        )
    done.set()


def _cross_process_dispatch_guard(path: str, credential_ref: str, ready, start, entered, release, done):
    from age_new.resource_lease_manager import ResourceLeaseManager

    database = SQLiteDatabase(path)
    database.initialize()
    manager = ResourceLeaseManager(database)
    ready.set()
    if not start.wait(10):
        raise RuntimeError("parent did not release dispatch guard gate")
    with manager.credential_publication_guard(credential_ref):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("parent did not release dispatch guard")
    done.set()


@unittest.skipUnless(
    importlib.util.find_spec("jwt") and importlib.util.find_spec("cryptography"),
    "OIDC validation dependencies are installed by the OIDC validation extra",
)
class CredentialRevocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        cls.jwt = jwt
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.now = int(datetime.now(timezone.utc).timestamp())

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary.name) / "revocation.sqlite3"
        self.database = SQLiteDatabase(self.database_path)
        self.database.initialize()
        self.config = KeycloakOIDCConfig(
            issuer="https://identity.example.test/realms/age",
            audience="age-new-api",
            authorized_party="age-new-client",
            jwks_uri="https://identity.example.test/realms/age/protocol/openid-connect/certs",
            role_capabilities={"operator": frozenset({"browser.click"})},
            revocation_endpoint=(
                "https://identity.example.test/realms/age/protocol/openid-connect/revoke"
            ),
        )

        private_key = self.private_key

        class SigningKey:
            key = private_key.public_key()

        class JWKSClient:
            def get_signing_key_from_jwt(inner_self, token):
                return SigningKey()

        self.resolver = KeycloakOIDCPrincipalResolver(
            self.config, jwks_client_factory=lambda *args, **kwargs: JWKSClient(),
        )
        self.access_token = self.jwt.encode(
            {
                "iss": self.config.issuer,
                "aud": self.config.audience,
                "azp": self.config.authorized_party,
                "typ": "Bearer",
                "sub": "revocation-user",
                "jti": "revocation-token-id",
                "workspace_id": "workspace-1",
                "realm_access": {"roles": ["operator"]},
                "iat": self.now,
                "exp": self.now + 300,
            },
            self.private_key,
            algorithm="RS256",
            headers={"kid": "test-key"},
        )
        self.principal = self.resolver.resolve(self.access_token)

    def tearDown(self):
        self.temporary.cleanup()

    def service(self, opener, *, client_secret="test-client-secret"):
        revoker = KeycloakOIDCTokenRevoker(
            self.config.revocation_endpoint,
            self.config.authorized_party,
            client_secret,
            opener_factory=lambda: opener,
        )
        return CredentialRevocationService(self.database, self.resolver, revoker)

    def state(self):
        with self.database.transaction() as unit:
            return unit.get_credential_revocation_state(self.principal.credential_ref)

    def test_remote_failure_keeps_credential_pending(self):
        class FailingOpener:
            def open(self, request, timeout):
                raise OSError("sensitive provider response")

        service = self.service(FailingOpener())
        with self.assertRaisesRegex(CredentialRevocationError, "revocation failed") as caught:
            service.revoke(self.access_token)
        self.assertNotIn("sensitive provider response", str(caught.exception))
        self.assertEqual(self.state(), "pending")

    def test_confirmed_remote_success_finalizes_without_persisting_bearer(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class SuccessfulOpener:
            def __init__(self):
                self.request = None
                self.timeout = None
            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return Response()

        opener = SuccessfulOpener()
        result = self.service(opener, client_secret="secret:with spaces").revoke(self.access_token)
        self.assertEqual(result.credential_ref, self.principal.credential_ref)
        self.assertEqual(result.state, "revoked")
        self.assertEqual(self.state(), "revoked")
        self.assertEqual(opener.request.get_method(), "POST")
        self.assertEqual(opener.timeout, 5.0)
        self.assertIn(self.access_token.encode(), opener.request.data)
        encoded = opener.request.headers["Authorization"].split(" ", 1)[1]
        self.assertEqual(
            base64.b64decode(encoded).decode("utf-8"),
            "age-new-client:secret%3Awith+spaces",
        )
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT credential_ref, state, created_at, updated_at FROM credential_revocations"
            ).fetchone()
        self.assertNotIn(self.access_token, repr(dict(row)))

    def test_local_finalization_failure_leaves_pending_marker(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class Opener:
            def open(self, request, timeout):
                return Response()

        original_transaction = self.database.transaction
        calls = 0

        @contextmanager
        def fail_second_transaction():
            nonlocal calls
            calls += 1
            with original_transaction() as unit:
                yield unit
                if calls == 2:
                    raise RuntimeError("simulated local finalization failure")

        with patch.object(self.database, "transaction", side_effect=fail_second_transaction):
            with self.assertRaisesRegex(RuntimeError, "local finalization failure"):
                self.service(Opener()).revoke(self.access_token)
        self.assertEqual(self.state(), "pending")

    def test_revoked_state_cannot_be_downgraded_to_pending(self):
        with self.database.transaction() as unit:
            unit.set_credential_revocation_state(
                self.principal.credential_ref, "revoked", at=datetime.now(timezone.utc),
            )
            state = unit.set_credential_revocation_state(
                self.principal.credential_ref, "pending", at=datetime.now(timezone.utc),
            )
        self.assertEqual(state, "revoked")

    def test_revocation_is_idempotent_after_confirmed_success(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class Opener:
            def __init__(self):
                self.calls = 0
            def open(self, request, timeout):
                self.calls += 1
                return Response()

        opener = Opener()
        service = self.service(opener)
        first = service.revoke(self.access_token)
        second = service.revoke(self.access_token)
        self.assertEqual(first.state, "revoked")
        self.assertTrue(second.already_revoked)
        self.assertEqual(opener.calls, 1)

    def test_non_200_response_is_not_treated_as_success(self):
        class Response:
            status = 204
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class Opener:
            def open(self, request, timeout):
                return Response()

        with self.assertRaisesRegex(CredentialRevocationError, "did not confirm"):
            self.service(Opener()).revoke(self.access_token)
        self.assertEqual(self.state(), "pending")

    def test_revocation_endpoint_must_match_trusted_oidc_configuration(self):
        other = KeycloakOIDCTokenRevoker(
            "https://other.example.test/revoke",
            self.config.authorized_party,
            "test-client-secret",
            opener_factory=lambda: object(),
        )
        with self.assertRaisesRegex(ValueError, "endpoint must match"):
            CredentialRevocationService(self.database, self.resolver, other)

    def test_client_id_must_match_verified_authorized_party(self):
        other = KeycloakOIDCTokenRevoker(
            self.config.revocation_endpoint,
            "another-client",
            "test-client-secret",
            opener_factory=lambda: object(),
        )
        with self.assertRaisesRegex(ValueError, "client must match"):
            CredentialRevocationService(self.database, self.resolver, other)

    def test_invalid_token_does_not_create_pending_marker(self):
        service = self.service(object())
        with self.assertRaises(PolicyDenied):
            service.revoke("not-a-valid-token")
        self.assertIsNone(self.state())

    def test_cross_process_dispatch_and_revocation_are_strictly_serialized(self):
        from age_new.resource_lease_manager import CredentialRevoked, ResourceLeaseManager

        context = multiprocessing.get_context("spawn")
        dispatch_ready, dispatch_start, dispatch_entered = (
            context.Event(), context.Event(), context.Event(),
        )
        dispatch_release, dispatch_done = context.Event(), context.Event()
        dispatch = context.Process(
            target=_cross_process_dispatch_guard,
            args=(
                str(self.database_path), self.principal.credential_ref,
                dispatch_ready, dispatch_start, dispatch_entered,
                dispatch_release, dispatch_done,
            ),
        )
        writer_ready, writer_start, writer_done = (
            context.Event(), context.Event(), context.Event(),
        )
        writer = context.Process(
            target=_cross_process_pending_writer,
            args=(
                str(self.database_path), self.principal.credential_ref,
                writer_ready, writer_start, writer_done,
            ),
        )
        dispatch.start()
        writer_started = False
        try:
            self.assertTrue(dispatch_ready.wait(10), "dispatch process did not initialize SQLite")
            dispatch_start.set()
            self.assertTrue(dispatch_entered.wait(10), "dispatch guard did not acquire SQLite writer lock")

            writer.start()
            writer_started = True
            self.assertTrue(writer_ready.wait(10), "revocation process did not initialize SQLite")
            writer_start.set()
            self.assertFalse(
                writer_done.wait(0.25),
                "revocation committed while a provider dispatch held the shared writer lock",
            )

            dispatch_release.set()
            self.assertTrue(dispatch_done.wait(10), "provider dispatch did not release its guard")
            self.assertTrue(writer_done.wait(10), "revocation did not commit after dispatch completed")
        finally:
            dispatch_release.set()
            dispatch.join(10)
            if dispatch.is_alive():
                dispatch.terminate()
                dispatch.join(5)
            if writer_started:
                writer.join(10)
                if writer.is_alive():
                    writer.terminate()
                    writer.join(5)

        self.assertEqual(dispatch.exitcode, 0)
        self.assertEqual(writer.exitcode, 0)
        self.assertEqual(self.state(), "pending")
        with self.assertRaises(CredentialRevoked):
            with ResourceLeaseManager(self.database).credential_publication_guard(
                self.principal.credential_ref,
            ):
                self.fail("a new dispatch entered after revocation committed")


if __name__ == "__main__":
    unittest.main()
