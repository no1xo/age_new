import unittest

from age_new.resource_governor import (
    ResourceCapacity, ResourceGovernor, ResourceLeaseConflict,
    ResourceLimitExceeded, ResourceRequest, ResourceSnapshot,
    ResourceVector, StaleResourceSnapshot,
)


class FakeClock:
    def __init__(self):
        self.now = 100.0
    def __call__(self):
        return self.now
    def advance(self, seconds):
        self.now += seconds


class ResourceGovernorTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.capacity = ResourceCapacity(
            cpu_millis=4000, memory_bytes=8_000, vram_bytes=4_000, inference_slots=2,
        )
        self.governor = ResourceGovernor(self.capacity, clock=self.clock)

    def request(self, cpu=1000, memory=1000, vram=0, slots=1, lease=30):
        return ResourceRequest(ResourceVector(cpu, memory, vram, slots), lease)

    def test_admission_reserves_all_resource_dimensions_atomically(self):
        first = self.governor.acquire(self.request(cpu=2000, memory=4000, vram=3000))
        with self.assertRaises(ResourceLimitExceeded) as caught:
            self.governor.acquire(self.request(cpu=2500, memory=1000, vram=1000))
        self.assertEqual(caught.exception.dimension, "cpu_millis")
        self.governor.release(first)
        second = self.governor.acquire(self.request(cpu=2500, memory=1000, vram=1000))
        self.governor.release(second)

    def test_inference_concurrency_is_a_hard_resource_dimension(self):
        first = self.governor.acquire(self.request(slots=2))
        with self.assertRaises(ResourceLimitExceeded) as caught:
            self.governor.acquire(self.request(slots=1))
        self.assertEqual(caught.exception.dimension, "inference_slots")
        self.governor.release(first)

    def test_observed_usage_reduces_available_capacity(self):
        self.governor.update_observed_usage(ResourceSnapshot(
            1, ResourceVector(cpu_millis=3000, memory_bytes=7000, vram_bytes=3500, inference_slots=1),
        ))
        with self.assertRaises(ResourceLimitExceeded) as caught:
            self.governor.acquire(self.request(cpu=1001, memory=1, vram=0, slots=1))
        self.assertEqual(caught.exception.dimension, "cpu_millis")
        lease = self.governor.acquire(self.request(cpu=1000, memory=1000, vram=500, slots=1))
        self.governor.release(lease)

    def test_stale_or_duplicate_observation_is_rejected(self):
        snapshot = ResourceSnapshot(4, ResourceVector())
        self.governor.update_observed_usage(snapshot)
        with self.assertRaises(StaleResourceSnapshot):
            self.governor.update_observed_usage(snapshot)
        with self.assertRaises(StaleResourceSnapshot):
            self.governor.update_observed_usage(ResourceSnapshot(3, ResourceVector()))

    def test_observation_cannot_exceed_physical_capacity(self):
        # Over-capacity observations are accepted as real pressure; admission is then closed.
        self.governor.update_observed_usage(ResourceSnapshot(
            1, ResourceVector(memory_bytes=9000),
        ))
        with self.assertRaises(ResourceLimitExceeded) as caught:
            self.governor.acquire(self.request(memory=1))
        self.assertEqual(caught.exception.available, 0)

    def test_expired_lease_releases_capacity(self):
        first = self.governor.acquire(self.request(slots=2, lease=5))
        self.clock.advance(6)
        second = self.governor.acquire(self.request(slots=2))
        with self.assertRaises(ResourceLeaseConflict):
            self.governor.release(first)
        self.governor.release(second)

    def test_release_is_single_use(self):
        lease = self.governor.acquire(self.request())
        self.governor.release(lease)
        with self.assertRaises(ResourceLeaseConflict):
            self.governor.release(lease)

    def test_request_validation_rejects_no_slot_and_invalid_values(self):
        with self.assertRaises(ValueError):
            ResourceRequest(ResourceVector(cpu_millis=1))
        with self.assertRaises(ValueError):
            ResourceVector(cpu_millis=-1)
        with self.assertRaises(ValueError):
            ResourceCapacity(0, 1, 0, 1)


if __name__ == "__main__":
    unittest.main()
