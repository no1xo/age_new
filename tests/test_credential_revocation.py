from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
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
from age_new.persistence.database import SQLiteDatabase
from age_new.policy_runtime import PolicyPrincipal


def _cross_process_pending_writer(path: str, credential_ref: str, ready, start, done):
    database = SQLiteDatabase(path)
    database.initialize()
    ready.set()
    if not start.wait(10):
        raise RuntimeError("parent did not release cross-process test gate")
    with database.transaction() as unit_of_work:
        unit_of_work.set_credential_revocation_state(
            credential_ref, "pending", at=datetime.now(timezone.utc),
        )
    done.set()


class _FakeRevoker:
    def __init__(self, client_id: str, *, fail: bool = False):
        self.client_id = client_id
        self.revocation_endpoint = "https://identity.example.test/realms/age/protocol/openid-connect/revoke"
        self.fail = fail
        self.calls = []

    def revoke(self, access_token: str):
        self.calls.append(access_token)
        if self.fail:
            raise CredentialRevocationError("remote revoke unavailable")


class _FakeResponse:
    def __init__(self, status: int):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class CredentialRevocationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temporary.name) / "revocation.sqlite3")
        self.database.initialize()
        self.config = KeycloakOIDCConfig(
            issuer="https://identity.example.test/realms/age",
            audience="age-new-api",
            authorized_party="age-new-client",
            jwks_uri="https://identity.example.test/realms/age/protocol/openid-connect/certs",
            role_capabilities={"operator": frozenset({"browser.click"})},
            revocation_endpoint="https://identity.example.test/realms/age/protocol/openid-connect/revoke",
        )
        self.resolver = KeycloakOIDCPrincipalResolver(
            self.config, jwks_client_factory=lambda *args, **kwargs: None,
        )
        self.credential_ref = "a" * 64
        self.access_token = "opaque-test-bearer-token"
        principal = PolicyPrincipal(
            principal_id="user-1",
            workspace_id="workspace-1",
            capabilities=frozenset({"browser.click"}),
            resource_scopes=frozenset({"workspace:workspace-1"}),
            credential_ref=self.credential_ref,
        )
        self.resolver.resolve = lambda token: principal if token == self.access_token else None
        self.revoker = _FakeRevoker(self.config.authorized_party)
        self.service = CredentialRevocationService(
            self.database, self.resolver, self.revoker,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def state(self):
        with self.database.transaction() as unit_of_work:
            return unit_of_work.get_credential_revocation_state(self.credential_ref)

    def test_remote_failure_keeps_credential_pending_and_retry_finalizes(self):
        self.revoker.fail = True
        with self.assertRaises(CredentialRevocationError):
            self.service.revoke(self.access_token)
        self.assertEqual(self.state(), "pending")

        self.revoker.fail = False
        result = self.service.revoke(self.access_token)
        self.assertEqual(result.state, "revoked")
        self.assertEqual(self.state(), "revoked")
        self.assertEqual(self.revoker.calls, [self.access_token, self.access_token])

    def test_success_is_idempotent_and_raw_bearer_is_not_persisted(self):
        result = self.service.revoke(self.access_token)
        self.assertEqual(result.state, "revoked")
        second = self.service.revoke(self.access_token)
        self.assertTrue(second.already_revoked)
        self.assertEqual(len(self.revoker.calls), 1)
        with self.database.transaction() as unit_of_work:
            row = unit_of_work.connection.execute(
                "SELECT credential_ref, state, created_at, updated_at FROM credential_revocations"
            ).fetchone()
        self.assertEqual(row["credential_ref"], self.credential_ref)
        self.assertNotIn(self.access_token, tuple(row))
        self.assertEqual(row["state"], "revoked")

    def test_local_finalization_failure_leaves_committed_pending_marker(self):
        original_transaction = self.database.transaction
        calls = 0

        @contextmanager
        def fail_second_transaction():
            nonlocal calls
            calls += 1
            with original_transaction() as unit_of_work:
                yield unit_of_work
                if calls == 2:
                    raise RuntimeError("simulated local commit failure")

        with patch.object(self.database, "transaction", side_effect=fail_second_transaction):
            with self.assertRaisesRegex(RuntimeError, "simulated local commit failure"):
                self.service.revoke(self.access_token)
        self.assertEqual(self.state(), "pending")

    def test_revoked_state_cannot_be_downgraded_to_pending(self):
        with self.database.transaction() as unit_of_work:
            unit_of_work.set_credential_revocation_state(
                self.credential_ref, "revoked", at=datetime.now(timezone.utc),
            )
            state = unit_of_work.set_credential_revocation_state(
                self.credential_ref, "pending", at=datetime.now(timezone.utc),
            )
        self.assertEqual(state, "revoked")

    def test_revocation_requires_trusted_discovery_endpoint(self):
        wrong_endpoint = KeycloakOIDCTokenRevoker(
            "https://attacker.example.test/revoke",
            self.config.authorized_party,
            "test-client-secret",
        )
        with self.assertRaisesRegex(ValueError, "trusted OIDC discovery"):
            CredentialRevocationService(
                self.database, self.resolver, wrong_endpoint,
            )

    def test_revocation_requires_matching_confidential_client(self):
        with self.assertRaisesRegex(ValueError, "authorized party"):
            CredentialRevocationService(
                self.database,
                self.resolver,
                _FakeRevoker("different-client"),
            )

    def test_http_revoker_requires_explicit_http_200(self):
        captured = {}

        class FakeOpener:
            def __init__(self, status):
                self.status = status

            def open(self, request, timeout):
                captured["request"] = request
                captured["timeout"] = timeout
                return _FakeResponse(self.status)

        revoker = KeycloakOIDCTokenRevoker(
            "https://identity.example.test/realms/age/protocol/openid-connect/revoke",
            self.config.authorized_party,
            "test-client-secret",
            opener_factory=lambda: FakeOpener(200),
        )
        revoker.revoke(self.access_token)
        request = captured["request"]
        self.assertEqual(request.get_method(), "POST")
        self.assertIn(self.access_token.encode(), request.data)
        self.assertTrue(request.headers["Authorization"].startswith("Basic "))
        self.assertEqual(captured["timeout"], 5.0)

        rejected = KeycloakOIDCTokenRevoker(
            "https://identity.example.test/realms/age/protocol/openid-connect/revoke",
            self.config.authorized_party,
            "test-client-secret",
            opener_factory=lambda: FakeOpener(202),
        )
        with self.assertRaises(CredentialRevocationError):
            rejected.revoke(self.access_token)

    def test_http_revoker_rejects_non_https_endpoint(self):
        with self.assertRaises(ValueError):
            KeycloakOIDCTokenRevoker(
                "http://identity.example.test/revoke",
                self.config.authorized_party,
                "test-client-secret",
            )

    def test_sqlite_writer_lock_serializes_separate_processes(self):
        ready = multiprocessing.get_context("spawn").Event()
        start = multiprocessing.get_context("spawn").Event()
        done = multiprocessing.get_context("spawn").Event()
        process = multiprocessing.get_context("spawn").Process(
            target=_cross_process_pending_writer,
            args=(str(self.database.path), self.credential_ref, ready, start, done),
        )
        process.start()
        try:
            self.assertTrue(ready.wait(10), "child process did not initialize SQLite")
            with self.database.transaction():
                start.set()
                self.assertFalse(done.wait(0.25), "second process bypassed SQLite writer lock")
            self.assertTrue(done.wait(10), "child process did not commit after lock release")
        finally:
            process.join(10)
            if process.is_alive():
                process.terminate()
                process.join(5)
        self.assertEqual(process.exitcode, 0)


if __name__ == "__main__":
    unittest.main()
