"""Keycloak OIDC access-token verification for trusted PolicyPrincipal creation.

This adapter verifies bearer access tokens only. It does not issue credentials,
create approvals, or turn identity claims into policy decisions.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import math
from types import MappingProxyType
import threading
from typing import Callable, Mapping
from urllib.parse import urlsplit

from age_new.policy_runtime import PolicyDenied, PolicyPrincipal


@dataclass(frozen=True, slots=True)
class KeycloakOIDCConfig:
    issuer: str
    audience: str
    authorized_party: str
    jwks_uri: str
    role_capabilities: Mapping[str, frozenset[str]]
    revocation_endpoint: str | None = None
    workspace_claim: str = "workspace_id"
    jwks_timeout_seconds: float = 5.0
    jwks_cache_seconds: int = 300
    jwks_refresh_cooldown_seconds: float = 1.0
    clock_leeway_seconds: int = 30
    max_access_token_lifetime_seconds: int = 900

    def __post_init__(self) -> None:
        self._validate_https_url(self.issuer, "issuer")
        self._validate_https_url(self.jwks_uri, "JWKS URI")
        if self.revocation_endpoint is not None:
            self._validate_https_url(self.revocation_endpoint, "revocation endpoint")
        for name, value in (
            ("audience", self.audience),
            ("authorized_party", self.authorized_party),
            ("workspace_claim", self.workspace_claim),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} is required")
        if self.jwks_timeout_seconds <= 0:
            raise ValueError("JWKS timeout must be positive")
        if self.jwks_cache_seconds <= 0 or self.max_access_token_lifetime_seconds <= 0:
            raise ValueError("JWKS cache and maximum token lifetime must be positive")
        if (
            isinstance(self.jwks_refresh_cooldown_seconds, bool)
            or not isinstance(self.jwks_refresh_cooldown_seconds, (int, float))
            or not math.isfinite(self.jwks_refresh_cooldown_seconds)
            or self.jwks_refresh_cooldown_seconds < 0
        ):
            raise ValueError("JWKS refresh cooldown must be finite and non-negative")
        if self.clock_leeway_seconds < 0:
            raise ValueError("clock leeway cannot be negative")
        if not isinstance(self.role_capabilities, Mapping) or not self.role_capabilities:
            raise ValueError("at least one explicit Keycloak role mapping is required")
        normalized: dict[str, frozenset[str]] = {}
        for role, capabilities in self.role_capabilities.items():
            if not isinstance(role, str) or not role.strip():
                raise ValueError("role names must be non-empty strings")
            if isinstance(capabilities, str):
                raise ValueError("role capability mappings must be collections, not strings")
            grants = frozenset(capabilities)
            if not grants or any(not isinstance(item, str) or not item.strip() for item in grants):
                raise ValueError("role capability mappings must contain non-empty strings")
            normalized[role] = grants
        object.__setattr__(self, "role_capabilities", MappingProxyType(normalized))

    @staticmethod
    def _validate_https_url(value: str, name: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} is required")
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"{name} must be an absolute HTTPS URL without credentials, query or fragment")


class KeycloakOIDCPrincipalResolver:
    """Verify Keycloak RS256 access tokens and map explicit realm roles to grants.

    The JWKS endpoint and issuer are trusted deployment configuration. Unknown
    key IDs trigger PyJWT's JWKS refresh path; cached keys are bounded by the
    configured lifespan. A new resolver should be constructed when trust
    configuration changes.
    """

    def __init__(
        self,
        config: KeycloakOIDCConfig,
        *,
        jwks_client_factory: Callable[..., object] | None = None,
    ) -> None:
        self.config = config
        self._jwks_client_factory = jwks_client_factory
        self._jwks_client_instance = None
        self._jwks_client_lock = threading.Lock()

    def resolve(self, access_token: str) -> PolicyPrincipal:
        if not isinstance(access_token, str) or not access_token or len(access_token) > 65_536:
            raise PolicyDenied("OIDC access token is missing or exceeds the size limit")
        try:
            import jwt

            header = jwt.get_unverified_header(access_token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str) or not header["kid"]:
                raise PolicyDenied("OIDC access token signing header is not allowed")
            client = self._jwks_client()
            signing_key = client.get_signing_key_from_jwt(access_token).key
            claims = jwt.decode(
                access_token,
                signing_key,
                algorithms=["RS256"],
                audience=self.config.audience,
                issuer=self.config.issuer,
                leeway=self.config.clock_leeway_seconds,
                options={"require": ["exp", "iat", "sub", "jti"]},
            )
            if claims.get("azp") != self.config.authorized_party:
                raise PolicyDenied("OIDC authorized-party claim is invalid")
            if claims.get("typ") != "Bearer":
                raise PolicyDenied("OIDC token is not an access token")
            subject = claims.get("sub")
            token_id = claims.get("jti")
            workspace_id = claims.get(self.config.workspace_claim)
            realm_access = claims.get("realm_access")
            roles = realm_access.get("roles") if isinstance(realm_access, dict) else None
            if (
                not isinstance(subject, str) or not subject.strip()
                or not isinstance(token_id, str) or not token_id.strip() or len(token_id) > 256
                or not isinstance(workspace_id, str) or not workspace_id.strip()
                or not isinstance(roles, list)
                or any(not isinstance(role, str) or not role for role in roles)
            ):
                raise PolicyDenied("OIDC principal claims are incomplete or malformed")
            credential_ref = sha256(
                f"{self.config.issuer}\0{token_id}".encode("utf-8")
            ).hexdigest()
            issued_at = claims.get("iat")
            expires_at = claims.get("exp")
            if (
                isinstance(issued_at, bool) or not isinstance(issued_at, (int, float))
                or isinstance(expires_at, bool) or not isinstance(expires_at, (int, float))
                or expires_at <= issued_at
                or expires_at - issued_at > self.config.max_access_token_lifetime_seconds
            ):
                raise PolicyDenied("OIDC access-token lifetime is outside the configured bound")
            capabilities: set[str] = set()
            for role in roles:
                capabilities.update(self.config.role_capabilities.get(role, ()))
            if not capabilities:
                raise PolicyDenied("OIDC principal has no explicitly allowlisted capability")
            return PolicyPrincipal(
                principal_id=subject,
                workspace_id=workspace_id,
                capabilities=frozenset(capabilities),
                resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                credential_ref=credential_ref,
            )
        except PolicyDenied:
            raise
        except Exception as exc:
            # Do not expose tokens, provider response bodies, or cryptographic details.
            raise PolicyDenied("OIDC access-token verification failed closed") from exc

    def _jwks_client(self):
        # Reuse one client so its bounded JWKS cache and key-rotation refresh
        # semantics apply across token verifications.
        with self._jwks_client_lock:
            if self._jwks_client_instance is None:
                factory = self._jwks_client_factory
                if factory is None:
                    try:
                        from jwt import PyJWKClient
                    except ImportError as exc:
                        raise PolicyDenied("install the optional age-new[oidc] dependency to verify OIDC tokens") from exc
                    factory = PyJWKClient
                self._jwks_client_instance = factory(
                    self.config.jwks_uri,
                    timeout=self.config.jwks_timeout_seconds,
                    cache_jwk_set=True,
                    lifespan=self.config.jwks_cache_seconds,
                    cooldown_duration=self.config.jwks_refresh_cooldown_seconds,
                )
            return self._jwks_client_instance
