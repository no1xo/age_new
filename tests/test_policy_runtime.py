from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest

from age_new.policy_runtime import (
    PolicyActionRequest,
    PolicyDenied,
    PolicyPrincipal,
    PolicyRules,
    PolicyRuntime,
)


class PolicyRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)
        self.rules = PolicyRules(
            policy_version="policy-v1",
            allowed_capabilities=frozenset({"browser.click", "workspace.file.write"}),
            allowed_origins=frozenset({"https://example.test"}),
            max_observation_age_seconds=30,
            max_decision_age_seconds=10,
        )
        self.principal = PolicyPrincipal(
            principal_id="user-1",
            workspace_id="workspace-1",
            capabilities=frozenset({"browser.click", "workspace.file.write"}),
            resource_scopes=frozenset({"workspace:workspace-1"}),
        )
        self.request = PolicyActionRequest(
            principal_id="user-1",
            workspace_id="workspace-1",
            task_id="task-1",
            agent_id="agent-1",
            capability="browser.click",
            action="click",
            arguments_sha256="a" * 64,
            resource_scope="workspace:workspace-1",
            tab_id="tab-1",
            origin="https://EXAMPLE.test:443/",
            observation_id="observation-1",
            observation_version=7,
            observed_at=self.now - timedelta(seconds=5),
            requires_approval=False,
            approval_reference=None,
            policy_version="policy-v1",
            task_lease_id="task-lease-1",
            task_fencing_token=4,
            resource_lease_id="tab-lease-1",
            resource_fencing_token=9,
        )
        self.runtime = PolicyRuntime(self.rules)

    def test_authorizes_exact_scope_and_revalidates_bound_action_and_leases(self):
        decision = self.runtime.authorize(self.principal, self.request, now=self.now)
        result = self.runtime.revalidate(
            decision,
            self.principal,
            self.request,
            now=self.now + timedelta(seconds=1),
            active_task_lease_id="task-lease-1",
            active_task_fencing_token=4,
            active_resource_lease_id="tab-lease-1",
            active_resource_fencing_token=9,
        )
        self.assertEqual(result, decision)

    def test_rejects_cross_workspace_and_ungranted_resource_scope(self):
        with self.assertRaisesRegex(PolicyDenied, "workspace scope"):
            self.runtime.authorize(
                self.principal, replace(self.request, workspace_id="workspace-2"),
                now=self.now,
            )
        with self.assertRaisesRegex(PolicyDenied, "resource scope"):
            self.runtime.authorize(
                self.principal, replace(self.request, resource_scope="global"),
                now=self.now,
            )

    def test_rejects_ungranted_capability_and_origin(self):
        with self.assertRaisesRegex(PolicyDenied, "capability"):
            self.runtime.authorize(
                self.principal, replace(self.request, capability="browser.execute_arbitrary"),
                now=self.now,
            )
        with self.assertRaisesRegex(PolicyDenied, "origin"):
            self.runtime.authorize(
                self.principal, replace(self.request, origin="https://evil.test"),
                now=self.now,
            )

    def test_rejects_incomplete_resource_lease_pair(self):
        request = replace(self.request, resource_lease_id=None)
        with self.assertRaisesRegex(PolicyDenied, "supplied together"):
            self.runtime.authorize(self.principal, request, now=self.now)

    def test_rejects_stale_or_future_observation(self):
        stale = replace(self.request, observed_at=self.now - timedelta(seconds=31))
        future = replace(self.request, observed_at=self.now + timedelta(seconds=1))
        with self.assertRaisesRegex(PolicyDenied, "stale or from the future"):
            self.runtime.authorize(self.principal, stale, now=self.now)
        with self.assertRaisesRegex(PolicyDenied, "stale or from the future"):
            self.runtime.authorize(self.principal, future, now=self.now)

    def test_rejects_changed_arguments_policy_or_expired_decision(self):
        decision = self.runtime.authorize(self.principal, self.request, now=self.now)
        changed = replace(self.request, arguments_sha256="b" * 64)
        with self.assertRaisesRegex(PolicyDenied, "changed after authorization"):
            self.runtime.revalidate(
                decision, self.principal, changed, now=self.now + timedelta(seconds=1),
                active_task_lease_id="task-lease-1", active_task_fencing_token=4,
                active_resource_lease_id="tab-lease-1", active_resource_fencing_token=9,
            )
        with self.assertRaisesRegex(PolicyDenied, "expired"):
            self.runtime.revalidate(
                decision, self.principal, self.request, now=self.now + timedelta(seconds=10),
                active_task_lease_id="task-lease-1", active_task_fencing_token=4,
                active_resource_lease_id="tab-lease-1", active_resource_fencing_token=9,
            )

    def test_rejects_forged_decision_with_extended_expiry(self):
        decision = self.runtime.authorize(self.principal, self.request, now=self.now)
        forged = replace(decision, expires_at=decision.expires_at + timedelta(hours=1))
        with self.assertRaisesRegex(PolicyDenied, "authenticity or expiry"):
            self.runtime.revalidate(
                forged, self.principal, self.request, now=self.now + timedelta(seconds=1),
                active_task_lease_id="task-lease-1", active_task_fencing_token=4,
                active_resource_lease_id="tab-lease-1", active_resource_fencing_token=9,
            )

    def test_rejects_stale_task_or_resource_fencing_tokens(self):
        decision = self.runtime.authorize(self.principal, self.request, now=self.now)
        with self.assertRaisesRegex(PolicyDenied, "task lease"):
            self.runtime.revalidate(
                decision, self.principal, self.request, now=self.now + timedelta(seconds=1),
                active_task_lease_id="task-lease-1", active_task_fencing_token=3,
                active_resource_lease_id="tab-lease-1", active_resource_fencing_token=9,
            )
        with self.assertRaisesRegex(PolicyDenied, "resource lease"):
            self.runtime.revalidate(
                decision, self.principal, self.request, now=self.now + timedelta(seconds=1),
                active_task_lease_id="task-lease-1", active_task_fencing_token=4,
                active_resource_lease_id="tab-lease-1", active_resource_fencing_token=8,
            )

    def test_required_approval_needs_trusted_verifier_and_action_binding(self):
        request = replace(
            self.request, requires_approval=True, approval_reference="approval-1",
        )
        with self.assertRaisesRegex(PolicyDenied, "cannot be verified"):
            self.runtime.authorize(self.principal, request, now=self.now)
        verified = PolicyRuntime(
            self.rules,
            approval_verifier=lambda reference, action: (
                reference == "approval-1" and action.arguments_sha256 == "a" * 64
            ),
        )
        decision = verified.authorize(self.principal, request, now=self.now)
        self.assertEqual(decision.policy_version, "policy-v1")
        denied = PolicyRuntime(
            self.rules,
            approval_verifier=lambda reference, action: False,
        )
        with self.assertRaisesRegex(PolicyDenied, "invalid"):
            denied.authorize(self.principal, request, now=self.now)

    def test_revalidate_rejects_approval_revoked_after_authorization(self):
        approval_active = True
        verifier_calls = []

        def verify_approval(reference, action):
            verifier_calls.append((reference, action.action))
            return approval_active and reference == "approval-1"

        request = replace(
            self.request, requires_approval=True, approval_reference="approval-1",
        )
        runtime = PolicyRuntime(self.rules, approval_verifier=verify_approval)
        decision = runtime.authorize(self.principal, request, now=self.now)
        self.assertEqual(verifier_calls, [("approval-1", "click")])

        # A previously valid approval can be revoked before the side effect.
        approval_active = False
        with self.assertRaisesRegex(PolicyDenied, "user approval is invalid"):
            runtime.revalidate(
                decision,
                self.principal,
                request,
                now=self.now + timedelta(seconds=1),
                active_task_lease_id="task-lease-1",
                active_task_fencing_token=4,
                active_resource_lease_id="tab-lease-1",
                active_resource_fencing_token=9,
            )
        self.assertEqual(
            verifier_calls,
            [("approval-1", "click"), ("approval-1", "click")],
        )

    def test_approval_verifier_requires_literal_true(self):
        request = replace(
            self.request, requires_approval=True, approval_reference="approval-1",
        )
        for verifier_result in (1, "true", object(), None):
            with self.subTest(verifier_result=type(verifier_result).__name__):
                runtime = PolicyRuntime(
                    self.rules,
                    approval_verifier=lambda reference, action, result=verifier_result: result,
                )
                with self.assertRaisesRegex(PolicyDenied, "user approval is invalid"):
                    runtime.authorize(self.principal, request, now=self.now)

    def test_approval_verifier_exception_fails_closed(self):
        request = replace(
            self.request, requires_approval=True, approval_reference="approval-1",
        )

        def unavailable_verifier(reference, action):
            raise RuntimeError("approval backend unavailable")

        runtime = PolicyRuntime(self.rules, approval_verifier=unavailable_verifier)
        with self.assertRaisesRegex(PolicyDenied, "verification failed closed") as raised:
            runtime.authorize(self.principal, request, now=self.now)
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)
        self.assertNotIn("approval backend unavailable", str(raised.exception))

    def test_non_browser_action_does_not_require_observation_or_origin(self):
        request = replace(
            self.request,
            capability="workspace.file.write",
            action="write_file",
            tab_id=None,
            origin=None,
            observation_id=None,
            observation_version=None,
            observed_at=None,
            resource_lease_id=None,
            resource_fencing_token=None,
        )
        decision = self.runtime.authorize(self.principal, request, now=self.now)
        self.assertGreater(decision.expires_at, self.now)


if __name__ == "__main__":
    unittest.main()
