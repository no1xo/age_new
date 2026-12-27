"""Fail-closed decision policy for desktop foreground-input fallback.

This module decides whether a new foreground attempt may be considered after
a background action was explicitly refused. It never dispatches input.
"""
from enum import Enum


class DispatchOutcome(str, Enum):
    NOT_DISPATCHED = "not_dispatched"
    UNKNOWN = "unknown"
    DISPATCHED = "dispatched"


class ForegroundFallbackDecision(str, Enum):
    ALLOW = "allow"
    REFUSAL_NOT_ELIGIBLE = "refusal_not_eligible"
    PRIOR_OUTCOME_UNCERTAIN = "prior_outcome_uncertain"
    NOT_AUTHORIZED = "not_authorized"
    USER_INPUT_ACTIVE_OR_UNKNOWN = "user_input_active_or_unknown"
    TARGET_IDENTITY_UNVERIFIED = "target_identity_unverified"
    POLICY_DENIED = "policy_denied"


def evaluate_foreground_fallback(
    *,
    refusal_code: str | None,
    prior_dispatch: DispatchOutcome,
    explicitly_authorized: bool,
    user_input_idle: bool | None,
    target_identity_verified: bool,
    policy_permits: bool,
) -> ForegroundFallbackDecision:
    """Return ALLOW only for a positively refused, authorized, idle, bound action.

    A missing user-activity signal fails closed. Callers must revalidate target
    identity and authorization immediately before dispatch; this decision is
    not a resource lease.
    """
    if refusal_code not in {"background_unavailable", "background_occluded"}:
        return ForegroundFallbackDecision.REFUSAL_NOT_ELIGIBLE
    if prior_dispatch is not DispatchOutcome.NOT_DISPATCHED:
        return ForegroundFallbackDecision.PRIOR_OUTCOME_UNCERTAIN
    if not explicitly_authorized:
        return ForegroundFallbackDecision.NOT_AUTHORIZED
    if user_input_idle is not True:
        return ForegroundFallbackDecision.USER_INPUT_ACTIVE_OR_UNKNOWN
    if not target_identity_verified:
        return ForegroundFallbackDecision.TARGET_IDENTITY_UNVERIFIED
    if not policy_permits:
        return ForegroundFallbackDecision.POLICY_DENIED
    return ForegroundFallbackDecision.ALLOW
