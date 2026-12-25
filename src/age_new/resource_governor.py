"""Bounded process-local CPU, memory, VRAM, and inference-slot admission."""
from __future__ import annotations

from dataclasses import dataclass
import math
import threading
from typing import Callable
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class ResourceVector:
    cpu_millis: int = 0
    memory_bytes: int = 0
    vram_bytes: int = 0
    inference_slots: int = 0

    def __post_init__(self) -> None:
        for name in ("cpu_millis", "memory_bytes", "vram_bytes", "inference_slots"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")

    def __add__(self, other: ResourceVector) -> ResourceVector:
        if not isinstance(other, ResourceVector):
            return NotImplemented
        return ResourceVector(
            self.cpu_millis + other.cpu_millis,
            self.memory_bytes + other.memory_bytes,
            self.vram_bytes + other.vram_bytes,
            self.inference_slots + other.inference_slots,
        )

    def __sub__(self, other: ResourceVector) -> ResourceVector:
        if not isinstance(other, ResourceVector):
            return NotImplemented
        return ResourceVector(
            self.cpu_millis - other.cpu_millis,
            self.memory_bytes - other.memory_bytes,
            self.vram_bytes - other.vram_bytes,
            self.inference_slots - other.inference_slots,
        )


@dataclass(frozen=True, slots=True)
class ResourceCapacity:
    cpu_millis: int
    memory_bytes: int
    vram_bytes: int
    inference_slots: int

    def __post_init__(self) -> None:
        for name in ("cpu_millis", "memory_bytes", "vram_bytes", "inference_slots"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.cpu_millis < 1 or self.memory_bytes < 1 or self.inference_slots < 1:
            raise ValueError("CPU, memory, and inference-slot capacities must be positive")


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    sequence: int
    used: ResourceVector

    def __post_init__(self) -> None:
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 0:
            raise ValueError("snapshot sequence must be a non-negative integer")
        if not isinstance(self.used, ResourceVector):
            raise TypeError("used must be ResourceVector")


@dataclass(frozen=True, slots=True)
class ResourceRequest:
    resources: ResourceVector
    lease_seconds: float = 120.0

    def __post_init__(self) -> None:
        if not isinstance(self.resources, ResourceVector):
            raise TypeError("resources must be ResourceVector")
        if self.resources.inference_slots < 1:
            raise ValueError("every admitted inference request must reserve at least one inference slot")
        if not isinstance(self.lease_seconds, (int, float)) or isinstance(self.lease_seconds, bool) or not math.isfinite(self.lease_seconds) or self.lease_seconds <= 0:
            raise ValueError("lease_seconds must be a finite positive number")


@dataclass(frozen=True, slots=True)
class ResourceLease:
    lease_id: str
    request: ResourceRequest
    expires_at: float


class ResourceLimitExceeded(RuntimeError):
    def __init__(self, dimension: str, requested: int, available: int) -> None:
        super().__init__(f"resource budget exceeded: {dimension} (requested={requested}, available={available})")
        self.dimension = dimension
        self.requested = requested
        self.available = available


class ResourceLeaseConflict(RuntimeError):
    """A resource lease is unknown, expired, or already released."""


class StaleResourceSnapshot(ValueError):
    """An older observation cannot replace a newer resource snapshot."""


class ResourceGovernor:
    """Atomic resource admission against capacity, observed usage, and active leases.

    The governor is process-local. A host sampler supplies absolute observed usage
    snapshots; this class does not probe hardware or claim cross-process guarantees.
    """

    def __init__(
        self,
        capacity: ResourceCapacity,
        *,
        clock: Callable[[], float],
    ) -> None:
        if not isinstance(capacity, ResourceCapacity):
            raise TypeError("capacity must be ResourceCapacity")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.capacity = capacity
        self._clock = clock
        self._lock = threading.RLock()
        self._observed = ResourceSnapshot(0, ResourceVector())
        self._leases: dict[str, tuple[float, ResourceRequest]] = {}
        self._completed: dict[str, float] = {}

    def update_observed_usage(self, snapshot: ResourceSnapshot) -> None:
        if not isinstance(snapshot, ResourceSnapshot):
            raise TypeError("snapshot must be ResourceSnapshot")
        with self._lock:
            if snapshot.sequence <= self._observed.sequence:
                raise StaleResourceSnapshot("resource snapshot sequence must increase")
            self._observed = snapshot

    @staticmethod
    def _dimensions() -> tuple[str, ...]:
        return ("cpu_millis", "memory_bytes", "vram_bytes", "inference_slots")

    def _prune(self, now: float) -> None:
        for lease_id, (expiry, _) in tuple(self._leases.items()):
            if expiry <= now:
                self._leases.pop(lease_id, None)
        for lease_id, expiry in tuple(self._completed.items()):
            if expiry <= now:
                self._completed.pop(lease_id, None)

    def _reserved(self) -> ResourceVector:
        total = ResourceVector()
        for _, request in self._leases.values():
            total = total + request.resources
        return total

    def acquire(self, request: ResourceRequest) -> ResourceLease:
        if not isinstance(request, ResourceRequest):
            raise TypeError("request must be ResourceRequest")
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("resource clock must return a finite monotonic timestamp")
        with self._lock:
            self._prune(now)
            used = self._observed.used + self._reserved()
            for name in self._dimensions():
                requested = getattr(request.resources, name)
                available = max(0, getattr(self.capacity, name) - getattr(used, name))
                if requested > available:
                    raise ResourceLimitExceeded(name, requested, available)
            lease_id = str(uuid4())
            expiry = now + request.lease_seconds
            self._leases[lease_id] = (expiry, request)
            return ResourceLease(lease_id, request, expiry)

    def release(self, lease: ResourceLease) -> None:
        if not isinstance(lease, ResourceLease):
            raise TypeError("lease must be ResourceLease")
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("resource clock must return a finite monotonic timestamp")
        with self._lock:
            self._prune(now)
            if lease.lease_id in self._completed:
                raise ResourceLeaseConflict("resource lease has already been released")
            record = self._leases.get(lease.lease_id)
            if record is None or record[1] != lease.request or record[0] != lease.expires_at:
                raise ResourceLeaseConflict("resource lease is unknown, expired, or does not match")
            self._leases.pop(lease.lease_id)
            self._completed[lease.lease_id] = now + 86_400.0
