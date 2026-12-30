"""Deterministic, fail-closed policy gate for execution-boundary decisions.

The runtime consumes trusted server-side principal and approval-verifier inputs.
It is deliberately provider- and adapter-neutral; adapters must call revalidate
immediately before a side effect and independently validate durable lease state.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import secrets
from typing import Callable
from urllib.parse import urlsplit


class PolicyDenied(PermissionError):
    """An execution request failed a deterministic policy check."""


@dataclass(frozen=True, slots=True)
class PolicyPrincipal:
    principal_id: str
    workspace_id: str
    capabilities: frozenset[str]
    resource_scopes: frozenset[str]
    # SHA-256 reference to the verified OIDC issuer + jti; never a bearer token.
    credential_ref: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyActionRequest:
    principal_id: str
    workspace_id: str
    task_id: str
    agent_id: str
    capability: str
    action: str
    arguments_sha256: str
    resource_scope: str
    tab_id: str | None
    origin: str | None
    observation_id: str | None
    observation_version: int | None
    observed_at: datetime | None
    requires_approval: bool
    approval_reference: str | None
    policy_version: str
    task_lease_id: str
    task_fencing_token: int
    resource_lease_id: str | None = None
    resource_fencing_token: int | None = None


@dataclass(frozen=True, slots=True)
class PolicyRules:
    policy_version: str
    allowed_capabilities: frozenset[str]
    allowed_origins: frozenset[str]
    max_observation_age_seconds: int
    max_decision_age_seconds: int


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    decision_id: str
    request_digest: str
    policy_version: str
    issued_at: datetime
    expires_at: datetime


ApprovalVerifier = Callable[[str, PolicyActionRequest], bool]


def _canonical_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise PolicyDenied("origin must be an exact HTTP(S) origin")
    host = parsed.hostname.lower()
    port = parsed.port
    default_port = (parsed.scheme == "http" and port == 80) or (
        parsed.scheme == "https" and port == 443
    )
    return f"{parsed.scheme}://{host}" + (f":{port}" if port and not default_port else "")


def _request_digest(request: PolicyActionRequest) -> str:
    value = asdict(request)
    for key in ("observed_at",):
        item = value[key]
        value[key] = item.astimezone(timezone.utc).isoformat() if item else None
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sha256(encoded.encode("utf-8")).hexdigest()


class PolicyRuntime:
    """Evaluates exact-scope grants and binds a short-lived decision to one action."""

    def __init__(
        self,
        rules: PolicyRules,
        *,
        approval_verifier: ApprovalVerifier | None = None,
    ) -> None:
        if not rules.policy_version:
            raise ValueError("policy_version is required")
        if rules.max_observation_age_seconds <= 0 or rules.max_decision_age_seconds <= 0:
            raise ValueError("policy freshness limits must be positive")
        self.rules = rules
        self.approval_verifier = approval_verifier
        # Decisions are short-lived and process-local; callers cannot mint one by
        # constructing a PolicyDecision with a chosen expiry or digest.
        self._decision_key = secrets.token_bytes(32)

    def authorize(
        self,
        principal: PolicyPrincipal,
        request: PolicyActionRequest,
        *,
        now: datetime,
    ) -> PolicyDecision:
        now = self._utc(now)
        self._validate(principal, request, now)
        digest = _request_digest(request)
        expires_at = now + timedelta(seconds=self.rules.max_decision_age_seconds)
        if request.observed_at is not None:
            expires_at = min(
                expires_at,
                request.observed_at.astimezone(timezone.utc)
                + timedelta(seconds=self.rules.max_observation_age_seconds),
            )
        if expires_at <= now:
            raise PolicyDenied("policy decision would already be stale")
        decision_id = self._sign_decision(digest, now, expires_at)
        return PolicyDecision(
            decision_id=decision_id,
            request_digest=digest,
            policy_version=self.rules.policy_version,
            issued_at=now,
            expires_at=expires_at,
        )

    def revalidate(
        self,
        decision: PolicyDecision,
        principal: PolicyPrincipal,
        request: PolicyActionRequest,
        *,
        now: datetime,
        active_task_lease_id: str,
        active_task_fencing_token: int,
        active_resource_lease_id: str | None = None,
        active_resource_fencing_token: int | None = None,
    ) -> PolicyDecision:
        """Re-evaluate the exact action and compare it with current durable lease facts."""
        now = self._utc(now)
        if decision.policy_version != self.rules.policy_version:
            raise PolicyDenied("policy version changed after authorization")
        issued_at = self._utc(decision.issued_at)
        expires_at = self._utc(decision.expires_at)
        if issued_at > now:
            raise PolicyDenied("policy decision was issued in the future")
        expected_expiry = issued_at + timedelta(
            seconds=self.rules.max_decision_age_seconds,
        )
        if request.observed_at is not None:
            expected_expiry = min(
                expected_expiry,
                self._utc(request.observed_at)
                + timedelta(seconds=self.rules.max_observation_age_seconds),
            )
        if expires_at != expected_expiry or not hmac.compare_digest(
            decision.decision_id,
            self._sign_decision(decision.request_digest, issued_at, expires_at),
        ):
            raise PolicyDenied("policy decision authenticity or expiry is invalid")
        if now >= expires_at:
            raise PolicyDenied("policy decision expired")
        if _request_digest(request) != decision.request_digest:
            raise PolicyDenied("action arguments or execution scope changed after authorization")
        self._validate(principal, request, now)
        if (
            active_task_lease_id != request.task_lease_id
            or active_task_fencing_token != request.task_fencing_token
        ):
            raise PolicyDenied("task lease or fencing token is no longer current")
        if request.resource_lease_id is not None and (
            active_resource_lease_id != request.resource_lease_id
            or active_resource_fencing_token != request.resource_fencing_token
        ):
            raise PolicyDenied("resource lease or fencing token is no longer current")
        return decision

    def _validate(
        self,
        principal: PolicyPrincipal,
        request: PolicyActionRequest,
        now: datetime,
    ) -> None:
        if request.policy_version != self.rules.policy_version:
            raise PolicyDenied("request policy version is not current")
        if principal.principal_id != request.principal_id:
            raise PolicyDenied("principal identity mismatch")
        if principal.workspace_id != request.workspace_id:
            raise PolicyDenied("workspace scope mismatch")
        if request.resource_scope not in principal.resource_scopes:
            raise PolicyDenied("resource scope is not granted")
        if (
            request.capability not in principal.capabilities
            or request.capability not in self.rules.allowed_capabilities
        ):
            raise PolicyDenied("capability is not authorized")
        if len(request.arguments_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in request.arguments_sha256
        ):
            raise PolicyDenied("arguments must be represented by a canonical SHA-256 digest")
        if not request.task_id or not request.agent_id or not request.action:
            raise PolicyDenied("task, agent and action identity are required")
        if not request.task_lease_id or request.task_fencing_token <= 0:
            raise PolicyDenied("a current task lease and positive fencing token are required")
        if (request.resource_lease_id is None) != (
            request.resource_fencing_token is None
        ):
            raise PolicyDenied("resource lease and fencing token must be supplied together")
        if request.resource_lease_id is not None and (
            not request.resource_lease_id or request.resource_fencing_token <= 0
        ):
            raise PolicyDenied("resource lease and fencing token must be valid")
        if request.tab_id is not None and not request.tab_id:
            raise PolicyDenied("tab identity cannot be empty")
        if request.observation_id is not None and not request.observation_id:
            raise PolicyDenied("observation identity cannot be empty")
        if request.origin is not None:
            origin = _canonical_origin(request.origin)
            allowed = {_canonical_origin(item) for item in self.rules.allowed_origins}
            if origin not in allowed:
                raise PolicyDenied("browser origin is not authorized")
        elif request.tab_id is not None:
            raise PolicyDenied("tab-scoped action requires an observed origin")
        if request.observation_id is not None:
            if (
                request.observation_version is None
                or request.observation_version <= 0
                or request.observed_at is None
            ):
                raise PolicyDenied("observation identity, version and timestamp are required together")
            observed_at = self._utc(request.observed_at)
            age = (now - observed_at).total_seconds()
            if age < 0 or age > self.rules.max_observation_age_seconds:
                raise PolicyDenied("observation is stale or from the future")
        elif request.tab_id is not None or request.origin is not None:
            raise PolicyDenied("browser action requires a versioned observation")
        if request.requires_approval:
            if not request.approval_reference or self.approval_verifier is None:
                raise PolicyDenied("required user approval cannot be verified")
            try:
                approval_valid = self.approval_verifier(
                    request.approval_reference, request,
                )
            except Exception as exc:
                raise PolicyDenied(
                    "user approval verification failed closed",
                ) from exc
            if approval_valid is not True:
                raise PolicyDenied(
                    "user approval is invalid, expired or bound to another action",
                )

    def _sign_decision(
        self,
        request_digest: str,
        issued_at: datetime,
        expires_at: datetime,
    ) -> str:
        message = "|".join((
            self.rules.policy_version,
            request_digest,
            self._utc(issued_at).isoformat(),
            self._utc(expires_at).isoformat(),
        )).encode("utf-8")
        return hmac.new(self._decision_key, message, sha256).hexdigest()

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)
