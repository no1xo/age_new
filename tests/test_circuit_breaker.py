import unittest

from age_new.circuit_breaker import (
    CircuitBreakerPolicy, CircuitOpen, CircuitState, ProviderCircuitBreaker,
)
from age_new.provider_errors import ProviderFailure


class FakeClock:
    def __init__(self):
        self.now = 100.0
    def __call__(self):
        return self.now
    def advance(self, seconds):
        self.now += seconds


class ProviderCircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.breaker = ProviderCircuitBreaker(
            CircuitBreakerPolicy(failure_threshold=2, reset_timeout_seconds=10),
            clock=self.clock,
        )

    def test_repeated_provider_failures_open_circuit(self):
        self.breaker.before_call("provider-a")
        self.breaker.record_failure("provider-a", ProviderFailure("unavailable"))
        self.assertEqual(self.breaker.snapshot("provider-a").state, CircuitState.CLOSED)
        self.breaker.before_call("provider-a")
        self.breaker.record_failure("provider-a", ProviderFailure("unavailable"))
        self.assertEqual(self.breaker.snapshot("provider-a").state, CircuitState.OPEN)
        with self.assertRaises(CircuitOpen):
            self.breaker.before_call("provider-a")

    def test_open_circuit_allows_exactly_one_half_open_probe(self):
        for _ in range(2):
            self.breaker.before_call("provider-a")
            self.breaker.record_failure("provider-a", ProviderFailure("failed"))
        self.clock.advance(10)
        self.breaker.before_call("provider-a")
        self.assertEqual(self.breaker.snapshot("provider-a").state, CircuitState.HALF_OPEN)
        with self.assertRaises(CircuitOpen):
            self.breaker.before_call("provider-a")
        self.breaker.record_success("provider-a")
        self.assertEqual(self.breaker.snapshot("provider-a").state, CircuitState.CLOSED)
        self.assertEqual(self.breaker.snapshot("provider-a").consecutive_failures, 0)

    def test_failed_half_open_probe_reopens_circuit_and_resets_timeout(self):
        for _ in range(2):
            self.breaker.before_call("provider-a")
            self.breaker.record_failure("provider-a", ProviderFailure("failed"))
        self.clock.advance(10)
        self.breaker.before_call("provider-a")
        self.breaker.record_failure("provider-a", ProviderFailure("still down"))
        snapshot = self.breaker.snapshot("provider-a")
        self.assertEqual(snapshot.state, CircuitState.OPEN)
        self.assertEqual(snapshot.retry_after_seconds, 10)

    def test_non_provider_exception_does_not_trip_closed_circuit(self):
        self.breaker.before_call("provider-a")
        self.breaker.record_failure("provider-a", ValueError("invalid request"))
        self.assertEqual(self.breaker.snapshot("provider-a").state, CircuitState.CLOSED)

    def test_provider_states_are_isolated(self):
        for _ in range(2):
            self.breaker.before_call("provider-a")
            self.breaker.record_failure("provider-a", ProviderFailure("failed"))
        self.assertEqual(self.breaker.snapshot("provider-b").state, CircuitState.CLOSED)


if __name__ == "__main__":
    unittest.main()
