import unittest

from age_new.rate_limits import (
    QuotaExceeded, QuotaLeaseConflict, QuotaReservation, QuotaScope,
    RateLimitManager, RateLimitPolicy,
)


class FakeClock:
    def __init__(self, now=1_000.0):
        self.now = now
    def __call__(self):
        return self.now
    def advance(self, seconds):
        self.now += seconds


class RateLimitManagerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.manager = RateLimitManager(clock=self.clock)
        self.scope = QuotaScope("provider-a", "credential-ref-a")

    def reservation(self, policy, scope=None):
        return QuotaReservation(scope or self.scope, policy)

    def test_request_and_token_minute_limits_are_enforced(self):
        policy = RateLimitPolicy(max_concurrent=2, requests_per_minute=2, tokens_per_minute=10)
        first = self.manager.acquire((self.reservation(policy),), estimated_tokens=5)
        self.manager.release(first, actual_tokens=5)
        second = self.manager.acquire((self.reservation(policy),), estimated_tokens=5)
        self.manager.release(second, actual_tokens=5)
        with self.assertRaises(QuotaExceeded) as caught:
            self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        self.assertEqual(caught.exception.dimension, "requests_per_minute")
        self.clock.advance(61)
        lease = self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        self.manager.release(lease)

    def test_token_limit_blocks_before_provider_invocation(self):
        policy = RateLimitPolicy(max_concurrent=1, tokens_per_minute=8)
        lease = self.manager.acquire((self.reservation(policy),), estimated_tokens=7)
        with self.assertRaises(QuotaExceeded) as caught:
            self.manager.acquire((self.reservation(policy),), estimated_tokens=2)
        self.assertEqual(caught.exception.dimension, "max_concurrent")
        self.manager.release(lease)
        with self.assertRaises(QuotaExceeded) as caught:
            self.manager.acquire((self.reservation(policy),), estimated_tokens=2)
        self.assertEqual(caught.exception.dimension, "tokens_per_minute")

    def test_daily_limits_are_enforced_and_expire(self):
        policy = RateLimitPolicy(max_concurrent=2, requests_per_day=1, tokens_per_day=10)
        lease = self.manager.acquire((self.reservation(policy),), estimated_tokens=10)
        self.manager.release(lease)
        with self.assertRaises(QuotaExceeded) as caught:
            self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        self.assertEqual(caught.exception.dimension, "requests_per_day")
        self.clock.advance(86_401)
        next_lease = self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        self.manager.release(next_lease)

    def test_concurrency_lease_expires_and_releases_capacity(self):
        policy = RateLimitPolicy(max_concurrent=1, lease_seconds=5)
        first = self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        with self.assertRaises(QuotaExceeded) as caught:
            self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        self.assertEqual(caught.exception.dimension, "max_concurrent")
        self.clock.advance(6)
        second = self.manager.acquire((self.reservation(policy),), estimated_tokens=1)
        self.manager.release(first)
        self.manager.release(second)

    def test_multi_scope_admission_is_atomic(self):
        shared = self.scope
        model = QuotaScope("provider-a", "credential-ref-a", "model-x")
        global_policy = RateLimitPolicy(max_concurrent=2, requests_per_minute=2)
        model_policy = RateLimitPolicy(max_concurrent=1, requests_per_minute=1)
        existing = self.manager.acquire((self.reservation(model_policy, model),), estimated_tokens=1)
        with self.assertRaises(QuotaExceeded):
            self.manager.acquire(
                (self.reservation(global_policy, shared), self.reservation(model_policy, model)),
                estimated_tokens=1,
            )
        # The failed multi-scope admission must not consume the shared credential quota.
        lease = self.manager.acquire((self.reservation(global_policy, shared),), estimated_tokens=1)
        self.manager.release(lease)
        self.manager.release(existing)

    def test_provider_actual_usage_reconciles_estimate_and_flags_overrun(self):
        policy = RateLimitPolicy(max_concurrent=1, tokens_per_minute=10)
        lease = self.manager.acquire((self.reservation(policy),), estimated_tokens=5)
        result = self.manager.release(lease, actual_tokens=12)
        self.assertEqual(result.token_delta, 7)
        self.assertEqual(result.over_limit_scopes, (self.scope,))
        with self.assertRaises(QuotaExceeded):
            self.manager.acquire((self.reservation(policy),), estimated_tokens=1)

    def test_release_is_single_use(self):
        lease = self.manager.acquire((self.reservation(RateLimitPolicy(max_concurrent=1)),), estimated_tokens=0)
        self.manager.release(lease)
        with self.assertRaises(QuotaLeaseConflict):
            self.manager.release(lease)

    def test_invalid_policy_and_duplicate_scope_are_rejected(self):
        with self.assertRaises(ValueError):
            RateLimitPolicy(max_concurrent=0)
        reservation = self.reservation(RateLimitPolicy(max_concurrent=1))
        with self.assertRaises(ValueError):
            self.manager.acquire((reservation, reservation), estimated_tokens=1)


if __name__ == "__main__":
    unittest.main()
