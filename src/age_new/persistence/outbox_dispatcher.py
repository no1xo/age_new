"""At-least-once Outbox dispatcher with expiring claims and bounded backoff."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from age_new.domain.events import DomainEvent

from .database import SQLiteDatabase
from .event_store import OutboxLeaseConflict


class EventTransport(Protocol):
    def publish(self, destination: str, event: DomainEvent) -> None:
        """Publish an event; consumers must deduplicate by event_id."""


@dataclass(frozen=True, slots=True)
class DispatchResult:
    claimed: int
    delivered: int
    deferred: int
    outcome_unknown: int


class OutboxDispatcher:
    def __init__(
        self,
        database: SQLiteDatabase,
        transport: EventTransport,
        *,
        worker_id: str,
        lease_duration: timedelta = timedelta(seconds=30),
        base_retry_delay: timedelta = timedelta(seconds=1),
        max_retry_delay: timedelta = timedelta(minutes=5),
        clock: Callable[[], datetime] | None = None,
        destinations: tuple[str, ...] | None = None,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if not isinstance(lease_duration, timedelta) or lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be a positive timedelta")
        if (
            not isinstance(base_retry_delay, timedelta)
            or not isinstance(max_retry_delay, timedelta)
            or base_retry_delay <= timedelta(0)
            or max_retry_delay < base_retry_delay
        ):
            raise ValueError("retry delays must be positive and max >= base")
        if destinations is not None:
            if isinstance(destinations, str):
                raise TypeError("destinations must be a sequence of strings or None")
            destinations = tuple(destinations)
            if any(not isinstance(item, str) or not item.strip() for item in destinations):
                raise ValueError("destinations must contain non-empty strings")
            if len(destinations) != len(set(destinations)):
                raise ValueError("destinations must be unique")
        self.database = database
        self.transport = transport
        self.worker_id = worker_id
        self.destinations = tuple(destinations) if destinations is not None else None
        self.lease_duration = lease_duration
        self.base_retry_delay = base_retry_delay
        self.max_retry_delay = max_retry_delay
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _retry_delay(self, attempts: int) -> timedelta:
        exponent = min(max(attempts - 1, 0), 30)
        seconds = min(
            self.base_retry_delay.total_seconds() * (2**exponent),
            self.max_retry_delay.total_seconds(),
        )
        return timedelta(seconds=seconds)

    def dispatch_once(self, *, limit: int = 100) -> DispatchResult:
        claim_time = self.clock()
        with self.database.transaction() as unit_of_work:
            claims = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id=self.worker_id,
                lease_duration=self.lease_duration,
                limit=limit,
                now=claim_time,
                destinations=self.destinations,
            )

        delivered = 0
        deferred = 0
        outcome_unknown = 0
        for claim in claims:
            try:
                with self.database.transaction() as unit_of_work:
                    event = unit_of_work.events.get(
                        unit_of_work.connection, claim.event_id
                    )
                if event is None:
                    raise RuntimeError("outbox references a missing event")
                self.transport.publish(claim.destination, event)
            except Exception as exc:
                now = self.clock()
                retry_at = now + self._retry_delay(claim.attempts)
                try:
                    with self.database.transaction() as unit_of_work:
                        unit_of_work.outbox.release_for_retry(
                            unit_of_work.connection,
                            claim.event_id,
                            claim.destination,
                            lease_token=claim.lease_token,
                            next_attempt_at=retry_at,
                            error_code=type(exc).__name__,
                            now=now,
                        )
                    deferred += 1
                except OutboxLeaseConflict:
                    outcome_unknown += 1
            else:
                now = self.clock()
                try:
                    with self.database.transaction() as unit_of_work:
                        unit_of_work.outbox.acknowledge(
                            unit_of_work.connection,
                            claim.event_id,
                            claim.destination,
                            lease_token=claim.lease_token,
                            delivered_at=now,
                            now=now,
                        )
                    delivered += 1
                except OutboxLeaseConflict:
                    outcome_unknown += 1

        return DispatchResult(
            claimed=len(claims),
            delivered=delivered,
            deferred=deferred,
            outcome_unknown=outcome_unknown,
        )
