"""Tests for fail-closed desktop foreground fallback decisions."""
import unittest

from age_new.desktop_input_fallback import (
    DispatchOutcome,
    ForegroundFallbackDecision as Decision,
    evaluate_foreground_fallback,
)


class DesktopInputFallbackPolicyTests(unittest.TestCase):
    def _evaluate(self, **overrides):
        values = {
            "refusal_code": "background_unavailable",
            "prior_dispatch": DispatchOutcome.NOT_DISPATCHED,
            "explicitly_authorized": True,
            "user_input_idle": True,
            "target_identity_verified": True,
            "policy_permits": True,
        }
        values.update(overrides)
        return evaluate_foreground_fallback(**values)

    def test_all_positive_evidence_allows_fallback(self):
        self.assertEqual(self._evaluate(), Decision.ALLOW)

    def test_supported_background_refusals_are_eligible(self):
        for code in ("background_unavailable", "background_occluded"):
            with self.subTest(code=code):
                self.assertEqual(self._evaluate(refusal_code=code), Decision.ALLOW)

    def test_other_refusals_are_not_eligible(self):
        for code in (None, "permission_denied", "timeout", "transport_error", "unknown"):
            with self.subTest(code=code):
                self.assertEqual(self._evaluate(refusal_code=code), Decision.REFUSAL_NOT_ELIGIBLE)

    def test_unknown_or_dispatched_prior_outcome_never_retries(self):
        for outcome in (DispatchOutcome.UNKNOWN, DispatchOutcome.DISPATCHED):
            with self.subTest(outcome=outcome):
                self.assertEqual(self._evaluate(prior_dispatch=outcome), Decision.PRIOR_OUTCOME_UNCERTAIN)

    def test_explicit_authorization_is_required(self):
        self.assertEqual(self._evaluate(explicitly_authorized=False), Decision.NOT_AUTHORIZED)

    def test_user_activity_and_unavailable_activity_probe_fail_closed(self):
        for idle in (False, None):
            with self.subTest(idle=idle):
                self.assertEqual(self._evaluate(user_input_idle=idle), Decision.USER_INPUT_ACTIVE_OR_UNKNOWN)

    def test_target_identity_must_be_verified(self):
        self.assertEqual(self._evaluate(target_identity_verified=False), Decision.TARGET_IDENTITY_UNVERIFIED)

    def test_policy_runtime_must_permit_escalation(self):
        self.assertEqual(self._evaluate(policy_permits=False), Decision.POLICY_DENIED)


if __name__ == "__main__":
    unittest.main()
