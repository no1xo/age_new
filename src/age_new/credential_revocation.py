"""Strict, single-host Keycloak access-token revocation.

The local pending marker is committed before the remote request. Side-effect
dispatch checks the same marker under SQLite's BEGIN IMMEDIATE writer lock.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import base64
import math
from typing import Callable
from urllib.parse import quote_plus, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from age_new.keycloak_oidc import KeycloakOIDCConfig, KeycloakOIDCPrincipalResolver
from age_new.persistence.database import SQLiteDatabase


class CredentialRevocationError(RuntimeError):
    """Credential revocation could not be confirmed safely."""


@dataclass(frozen=True, slots=True)
class CredentialRevocationResult:
    credential_ref: str
    state: str
    already_revoked: bool = False


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class KeycloakOIDCTokenRevoker:
    """RFC 7009 revocation client using the token's confidential OIDC client."""

    def __init__(
        self,
        revocation_endpoint: str,
        client_id: str,
        client_secret: str,
        *,
        timeout_seconds: float = 5.0,
        opener_factory: Callable[[], object] | None = None,
    ) -> None:
        KeycloakOIDCConfig._validate_https_url(revocation_endpoint, "revocation endpoint")
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValueError("client_id is required")
        if not isinstance(client_secret, str) or not client_secret:
            raise ValueError("client_secret is required")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("revocation timeout must be finite and positive")
        if opener_factory is not None and not callable(opener_factory):
            raise TypeError("opener_factory must be callable")
        self.revocation_endpoint = revocation_endpoint
        self.client_id = client_id
        self._client_secret = client_secret
        self.timeout_seconds = float(timeout_seconds)
        self._opener_factory = opener_factory or (
            lambda: build_opener(_RejectRedirects())
        )

    def revoke(self, access_token: str) -> None:
        if not isinstance(access_token, str) or not access_token or len(access_token) > 65_536:
            raise CredentialRevocationError("Keycloak token revocation failed")
        # RFC 6749 §2.3.1 requires form-encoding each client credential
        # before HTTP Basic construction.
        credentials = base64.b64encode(
            (
                f"{quote_plus(self.client_id, safe='')}:"
                f"{quote_plus(self._client_secret, safe='')}"
            ).encode("utf-8")
        ).decode("ascii")
        request = Request(
            self.revocation_endpoint,
            data=urlencode({
                "token": access_token,
                "token_type_hint": "access_token",
            }).encode("utf-8"),
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            opener = self._opener_factory()
            with opener.open(request, timeout=self.timeout_seconds) as response:
                if getattr(response, "status", None) != 200:
                    raise CredentialRevocationError(
                        "Keycloak did not confirm token revocation"
                    )
        except CredentialRevocationError:
            raise
        except Exception:
            # Never include request bodies, bearer tokens, credentials or provider
            # response bodies in the public exception.
            raise CredentialRevocationError(
                "Keycloak token revocation failed"
            ) from None


class CredentialRevocationService:
    """Coordinates Keycloak revocation with the authoritative local SQLite gate.

    Deployment constraint: every application process must use the same local
    SQLite database file. This implementation does not provide multi-host locks.
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        resolver: KeycloakOIDCPrincipalResolver,
        revoker: KeycloakOIDCTokenRevoker,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be SQLiteDatabase")
        if not isinstance(resolver, KeycloakOIDCPrincipalResolver):
            raise TypeError("resolver must be KeycloakOIDCPrincipalResolver")
        if not callable(getattr(revoker, "revoke", None)):
            raise TypeError("revoker must provide revoke()")
        if getattr(revoker, "client_id", None) != resolver.config.authorized_party:
            raise ValueError("revocation client must match the token authorized party")
        if getattr(revoker, "revocation_endpoint", None) != resolver.config.revocation_endpoint:
            raise ValueError("revocation endpoint must match trusted OIDC configuration")
        if (
            resolver.config.revocation_endpoint is None
            or getattr(revoker, "revocation_endpoint", None) != resolver.config.revocation_endpoint
        ):
            raise ValueError("revocation endpoint must match trusted OIDC discovery configuration")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.database = database
        self.resolver = resolver
        self.revoker = revoker
        self.clock = clock

    def revoke(self, access_token: str) -> CredentialRevocationResult:
        # Resolve the exact token here; callers cannot pair an unrelated token
        # with a separately supplied credential reference.
        principal = self.resolver.resolve(access_token)
        credential_ref = principal.credential_ref
        if (
            not isinstance(credential_ref, str)
            or len(credential_ref) != 64
            or any(char not in "0123456789abcdef" for char in credential_ref)
        ):
            raise CredentialRevocationError(
                "verified principal has no valid credential reference"
            )

        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_credential_revocation_state(credential_ref)
            if current == "revoked":
                return CredentialRevocationResult(
                    credential_ref, "revoked", already_revoked=True,
                )
            unit_of_work.set_credential_revocation_state(
                credential_ref, "pending", at=self._now(),
            )

        # Remote failure intentionally leaves the durable local marker pending,
        # so all future side-effect dispatches remain blocked.
        self.revoker.revoke(access_token)

        # If this transaction fails, the previously committed pending marker
        # remains and the caller does not receive a success result.
        with self.database.transaction() as unit_of_work:
            final_state = unit_of_work.set_credential_revocation_state(
                credential_ref, "revoked", at=self._now(),
            )
            if final_state != "revoked":
                raise CredentialRevocationError(
                    "local credential revocation finalization failed"
                )
        return CredentialRevocationResult(credential_ref, "revoked")

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)
