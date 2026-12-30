from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from dataclasses import replace
import unittest

from age_new.keycloak_oidc import KeycloakOIDCConfig, KeycloakOIDCPrincipalResolver
from age_new.policy_runtime import PolicyDenied


@unittest.skipUnless(importlib.util.find_spec("jwt"), "PyJWT is installed by the OIDC validation extra")
class KeycloakOIDCPrincipalResolverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        cls.jwt = jwt
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.now = int(datetime.now(timezone.utc).timestamp())

    def setUp(self):
        self.config = KeycloakOIDCConfig(
            issuer="https://identity.example.test/realms/age",
            audience="age-new-api",
            authorized_party="age-new-client",
            jwks_uri="https://identity.example.test/realms/age/protocol/openid-connect/certs",
            revocation_endpoint="https://identity.example.test/realms/age/protocol/openid-connect/revoke",
            role_capabilities={
                "age-browser-operator": frozenset({"browser.click", "browser.inspect"}),
                "age-file-writer": frozenset({"workspace.file.write"}),
            },
        )
        self.jwks_calls = []

        class FakeSigningKey:
            def __init__(inner_self, key):
                inner_self.key = key

        def factory(uri, **kwargs):
            self.jwks_calls.append((uri, kwargs))

            class Client:
                def get_signing_key_from_jwt(inner_self, token):
                    return FakeSigningKey(self.private_key.public_key())

            return Client()

        self.resolver = KeycloakOIDCPrincipalResolver(
            self.config, jwks_client_factory=factory,
        )

    def token(self, **overrides):
        claims = {
            "iss": self.config.issuer,
            "aud": self.config.audience,
            "azp": self.config.authorized_party,
            "typ": "Bearer",
            "sub": "user-42",
            "jti": "token-123",
            "workspace_id": "workspace-7",
            "realm_access": {"roles": ["age-browser-operator", "unrelated-role"]},
            "iat": self.now,
            "exp": self.now + 300,
        }
        claims.update(overrides)
        return self.jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": "key-1"})

    def test_valid_token_maps_only_explicit_roles_to_workspace_scoped_principal(self):
        principal = self.resolver.resolve(self.token())
        self.assertEqual(principal.principal_id, "user-42")
        self.assertEqual(principal.workspace_id, "workspace-7")
        self.assertEqual(principal.capabilities, frozenset({"browser.click", "browser.inspect"}))
        self.assertEqual(principal.resource_scopes, frozenset({"workspace:workspace-7"}))
        from hashlib import sha256
        expected_ref = sha256(
            f"{self.config.issuer}\0token-123".encode("utf-8")
        ).hexdigest()
        self.assertEqual(principal.credential_ref, expected_ref)
        self.assertEqual(len(principal.credential_ref), 64)
        self.assertEqual(len(self.jwks_calls), 1)
        self.assertEqual(self.jwks_calls[0][0], self.config.jwks_uri)
        self.assertTrue(self.jwks_calls[0][1]["cache_jwk_set"])
        self.assertEqual(self.jwks_calls[0][1]["cooldown_duration"], 1.0)
        self.resolver.resolve(self.token())
        self.assertEqual(len(self.jwks_calls), 1)

    def test_wrong_issuer_audience_authorized_party_and_token_type_fail_closed(self):
        for claim, value in (
            ("iss", "https://attacker.example.test/realms/age"),
            ("aud", "another-api"),
            ("azp", "another-client"),
            ("typ", "ID"),
        ):
            with self.subTest(claim=claim):
                with self.assertRaises(PolicyDenied):
                    self.resolver.resolve(self.token(**{claim: value}))

    def test_expired_future_and_overlong_tokens_fail_closed(self):
        cases = (
            {"exp": self.now - 60},
            {"iat": self.now + 120, "exp": self.now + 300},
            {"iat": self.now - 1200, "exp": self.now + 300},
        )
        for claims in cases:
            with self.subTest(claims=claims):
                with self.assertRaises(PolicyDenied):
                    self.resolver.resolve(self.token(**claims))

    def test_bad_signature_and_disallowed_algorithm_fail_closed(self):
        forged = self.jwt.encode(
            {
                "iss": self.config.issuer, "aud": self.config.audience,
                "azp": self.config.authorized_party, "typ": "Bearer",
                "sub": "user-42", "jti": "token-123", "workspace_id": "workspace-7",
                "realm_access": {"roles": ["age-browser-operator"]},
                "iat": self.now, "exp": self.now + 300,
            },
            self.other_key, algorithm="RS256", headers={"kid": "key-1"},
        )
        with self.assertRaisesRegex(PolicyDenied, "failed closed"):
            self.resolver.resolve(forged)
        hs_token = self.jwt.encode({"sub": "user-42"}, "not-a-real-key", algorithm="HS256")
        with self.assertRaisesRegex(PolicyDenied, "signing header"):
            self.resolver.resolve(hs_token)

    def test_missing_or_malformed_jti_is_denied(self):
        for value in (None, "", "x" * 257):
            with self.subTest(jti=value):
                with self.assertRaises(PolicyDenied):
                    self.resolver.resolve(self.token(jti=value))

    def test_missing_workspace_or_unmapped_roles_are_denied(self):
        with self.assertRaises(PolicyDenied):
            self.resolver.resolve(self.token(workspace_id=None))
        with self.assertRaisesRegex(PolicyDenied, "allowlisted capability"):
            self.resolver.resolve(self.token(realm_access={"roles": ["unrelated-role"]}))

    def test_jwks_failure_and_malformed_tokens_fail_closed_without_leaking_details(self):
        def unavailable(*args, **kwargs):
            raise RuntimeError("sensitive provider response")

        resolver = KeycloakOIDCPrincipalResolver(self.config, jwks_client_factory=unavailable)
        with self.assertRaisesRegex(PolicyDenied, "failed closed") as caught:
            resolver.resolve(self.token())
        self.assertNotIn("sensitive provider response", str(caught.exception))
        with self.assertRaises(PolicyDenied):
            self.resolver.resolve("not-a-jwt")
        with self.assertRaises(PolicyDenied):
            self.resolver.resolve("x" * 65_537)

    def test_configuration_rejects_invalid_jwks_refresh_cooldown(self):
        for value in (-1, float("inf"), float("nan"), True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    replace(self.config, jwks_refresh_cooldown_seconds=value)

    def test_configuration_requires_https_and_explicit_role_mapping(self):
        with self.assertRaises(ValueError):
            KeycloakOIDCConfig(
                issuer="http://identity.example.test/realms/age",
                audience="api", authorized_party="client",
                jwks_uri=self.config.jwks_uri,
                role_capabilities={"operator": frozenset({"browser.click"})},
            )
        with self.assertRaises(ValueError):
            KeycloakOIDCConfig(
                issuer=self.config.issuer, audience="api", authorized_party="client",
                jwks_uri=self.config.jwks_uri, role_capabilities={},
            )


if __name__ == "__main__":
    unittest.main()
