"""Bounded, fail-closed command handoff between Age New and the Age Work extension."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import math
import re
import threading
import time
from typing import Callable, Mapping

from age_new.browser_bridge import BrowserActionRequest, BrowserObservation


_SOURCE_ID = re.compile(r"^[0-9a-f]{64}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class BrowserCommandBrokerError(RuntimeError):
    def __init__(self, error_code: str) -> None:
        if not isinstance(error_code, str) or not error_code.isascii() or not error_code.isidentifier() or error_code != error_code.lower() or len(error_code) > 64:
            raise ValueError("error_code must be a lowercase machine-readable identifier")
        super().__init__(error_code)
        self.error_code = error_code


class BrowserCommandNotDispatched(BrowserCommandBrokerError):
    """The broker can prove the command never crossed the extension dispatch boundary."""


class BrowserCommandOutcomeUnknown(BrowserCommandBrokerError):
    """The command was claimed, but its side-effect outcome cannot be established."""


class BrowserCommandState(StrEnum):
    PENDING = "pending"
    AUTHORIZING = "authorizing"
    CLAIMED = "claimed"
    SUCCEEDED = "succeeded"
    NOT_DISPATCHED = "not_dispatched"
    OUTCOME_UNKNOWN = "outcome_unknown"


@dataclass(frozen=True, slots=True)
class AcceptedBrowserObservation:
    observation: BrowserObservation
    event_id: str
    observation_source_id: str | None
    accepted_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.observation, BrowserObservation):
            raise TypeError("observation must be BrowserObservation")
        if not isinstance(self.event_id, str) or not _SAFE_ID.fullmatch(self.event_id):
            raise ValueError("event_id must be a bounded event identifier")
        if self.observation_source_id is not None and not _SOURCE_ID.fullmatch(self.observation_source_id):
            raise ValueError("observation_source_id must be a SHA-256 digest")
        if not isinstance(self.accepted_at, datetime) or self.accepted_at.tzinfo is None or self.accepted_at.utcoffset() is None:
            raise ValueError("accepted_at must be timezone-aware")
        object.__setattr__(self, "accepted_at", self.accepted_at.astimezone(timezone.utc))


@dataclass(frozen=True, slots=True)
class BrowserCommandResult:
    operation_id: str
    action_id: str
    state: BrowserCommandState
    completed_at: datetime
    observation_event_id: str | None = None
    resulting_sequence: int | None = None
    resulting_revision: int | None = None
    resulting_snapshot_hash: str | None = None
    error_code: str | None = None


@dataclass(slots=True)
class _ContextState:
    context_id: str
    active: bool


@dataclass(slots=True)
class _CommandRecord:
    request: BrowserActionRequest
    expected_observation: AcceptedBrowserObservation
    authorize_dispatch: Callable[[], None]
    state: BrowserCommandState
    created_at: datetime
    claimed_at: datetime | None = None
    cancel_requested: bool = False
    result: BrowserCommandResult | None = None
    error_code: str | None = None


class BrowserCommandBroker:
    """In-memory single-dispatch broker with Task/lease/policy and observation fencing."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        max_pending_commands: int = 32,
        max_recent_observations: int = 512,
        max_pollers: int = 64,
        max_poll_wait_seconds: float = 15.0,
    ) -> None:
        if not 1 <= max_pending_commands <= 256:
            raise ValueError("max_pending_commands must be between 1 and 256")
        if not 8 <= max_recent_observations <= 8192:
            raise ValueError("max_recent_observations must be between 8 and 8192")
        if not 1 <= max_pollers <= 256:
            raise ValueError("max_pollers must be between 1 and 256")
        if not math.isfinite(max_poll_wait_seconds) or not 0.1 <= max_poll_wait_seconds <= 20:
            raise ValueError("max_poll_wait_seconds must be between 0.1 and 20")
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_pending = max_pending_commands
        self._max_recent = max_recent_observations
        self._max_poll_wait = max_poll_wait_seconds
        self._condition = threading.Condition(threading.RLock())
        self._poller_slots = threading.BoundedSemaphore(max_pollers)
        self._contexts: dict[str, _ContextState] = {}
        self._attachments: set[tuple[str, str, str]] = set()
        self._latest: dict[tuple[str, str], AcceptedBrowserObservation] = {}
        self._latest_by_tab: dict[str, AcceptedBrowserObservation] = {}
        self._recent: OrderedDict[str, AcceptedBrowserObservation] = OrderedDict()
        self._commands: dict[str, _CommandRecord] = {}
        self._by_tab: dict[str, str] = {}
        self._closed_tabs: set[tuple[str, str]] = set()

    def sync_context(self, source_id: str, context_id: str | None, *, active: bool) -> None:
        self._validate_source_id(source_id)
        if active and (not isinstance(context_id, str) or not context_id.strip()):
            raise ValueError("active context requires a context_id")
        with self._condition:
            previous = self._contexts.get(source_id)
            changed = previous is not None and (
                previous.context_id != (context_id or "") or previous.active != active
            )
            if not active or changed:
                self._cancel_source_locked(source_id, "context_reset_or_terminated")
                self._attachments = {item for item in self._attachments if item[0] != source_id}
            self._contexts[source_id] = _ContextState(context_id or "", active)
            self._condition.notify_all()

    def update_context(self, source_id: str, signal: str, context_id: str | None) -> None:
        if signal not in {"started", "reset", "terminated"}:
            raise ValueError("unsupported context lifecycle signal")
        if signal in {"reset", "terminated"}:
            self.cancel_context(source_id, "context_reset" if signal == "reset" else "context_terminated")
        self.sync_context(source_id, context_id, active=signal != "terminated")

    def record_observation(self, accepted: AcceptedBrowserObservation) -> None:
        if not isinstance(accepted, AcceptedBrowserObservation):
            raise TypeError("accepted must be AcceptedBrowserObservation")
        observation = accepted.observation
        key = (str(observation.tab_id), str(observation.browser_session_id))
        with self._condition:
            existing = self._recent.get(accepted.event_id)
            if existing is not None:
                if existing != accepted:
                    raise BrowserCommandBrokerError("observation_event_id_conflict")
                return
            previous = self._latest.get(key)
            if previous is not None and observation.sequence <= previous.observation.sequence:
                raise BrowserCommandBrokerError("stale_broker_observation")
            self._latest[key] = accepted
            self._latest_by_tab[key[0]] = accepted
            self._recent[accepted.event_id] = accepted
            self._recent.move_to_end(accepted.event_id)
            while len(self._recent) > self._max_recent:
                self._recent.popitem(last=False)

            source_id = accepted.observation_source_id
            if source_id is not None and observation.context_id is not None:
                context = self._contexts.get(source_id)
                if context is not None and context.active and context.context_id == str(observation.context_id):
                    self._attachments.add((source_id, key[0], key[1]))
                else:
                    self._attachments.discard((source_id, key[0], key[1]))
            else:
                self._attachments = {item for item in self._attachments if item[1:] != key}

            operation_id = self._by_tab.get(key[0])
            record = self._commands.get(operation_id or "")
            if record is not None and accepted.event_id != record.expected_observation.event_id:
                if record.state in {BrowserCommandState.PENDING, BrowserCommandState.AUTHORIZING}:
                    self._finish_locked(record, BrowserCommandState.NOT_DISPATCHED, "observation_superseded")
                elif record.state is BrowserCommandState.CLAIMED:
                    expected = record.expected_observation.observation
                    if (
                        observation.browser_session_id != expected.browser_session_id
                        or observation.page_id != expected.page_id
                        or observation.origin != expected.origin
                        or observation.context_id != expected.context_id
                    ):
                        record.cancel_requested = True
            self._condition.notify_all()

    def latest_for_tab(self, tab_id: str, browser_session_id: str) -> AcceptedBrowserObservation | None:
        with self._condition:
            return self._latest.get((tab_id, browser_session_id))

    def latest_for_tab_any(self, tab_id: str) -> AcceptedBrowserObservation | None:
        with self._condition:
            return self._latest_by_tab.get(tab_id)

    def observation_for_event(self, event_id: str) -> AcceptedBrowserObservation | None:
        with self._condition:
            return self._recent.get(event_id)

    def is_attached(self, source_id: str, tab_id: str, browser_session_id: str, context_id: str) -> bool:
        with self._condition:
            context = self._contexts.get(source_id)
            return bool(
                context is not None and context.active and context.context_id == context_id
                and (source_id, tab_id, browser_session_id) in self._attachments
            )

    def enqueue(
        self,
        request: BrowserActionRequest,
        expected_observation: AcceptedBrowserObservation,
        authorize_dispatch: Callable[[], None],
    ) -> None:
        if not isinstance(request, BrowserActionRequest):
            raise TypeError("request must be BrowserActionRequest")
        if not isinstance(expected_observation, AcceptedBrowserObservation):
            raise TypeError("expected_observation must be AcceptedBrowserObservation")
        if not callable(authorize_dispatch):
            raise TypeError("authorize_dispatch must be callable")
        observation = expected_observation.observation
        key = (str(request.tab_id), str(request.browser_session_id))
        source_id = expected_observation.observation_source_id
        if source_id is None:
            raise BrowserCommandNotDispatched("browser_context_not_attached")
        if (
            request.observation_id != expected_observation.event_id
            or request.tab_id != observation.tab_id
            or request.browser_session_id != observation.browser_session_id
            or request.page_id != observation.page_id
            or request.origin != observation.origin
            or request.expected_revision != observation.revision
            or request.expected_snapshot_hash != observation.snapshot_hash
        ):
            raise BrowserCommandNotDispatched("browser_observation_scope_mismatch")
        with self._condition:
            self._prune_locked()
            latest = self._latest.get(key)
            latest_for_tab = self._latest_by_tab.get(key[0])
            context = self._contexts.get(source_id)
            if key in self._closed_tabs:
                raise BrowserCommandNotDispatched("browser_tab_closed")
            if (
                latest is None or latest.event_id != expected_observation.event_id
                or latest_for_tab is None or latest_for_tab.event_id != expected_observation.event_id
            ):
                raise BrowserCommandNotDispatched("browser_observation_superseded")
            if (
                context is None or not context.active
                or context.context_id != str(observation.context_id)
                or (source_id, key[0], key[1]) not in self._attachments
            ):
                raise BrowserCommandNotDispatched("browser_context_not_attached")
            if request.deadline <= self._clock():
                raise BrowserCommandNotDispatched("browser_command_deadline_expired")
            operation_id = str(request.operation_id)
            if operation_id in self._commands:
                raise BrowserCommandNotDispatched("duplicate_browser_operation")
            existing_id = self._by_tab.get(key[0])
            existing = self._commands.get(existing_id or "")
            if existing is not None and existing.state in {
                BrowserCommandState.PENDING, BrowserCommandState.AUTHORIZING,
                BrowserCommandState.CLAIMED, BrowserCommandState.OUTCOME_UNKNOWN,
            }:
                raise BrowserCommandNotDispatched("browser_tab_command_in_flight")
            active_count = sum(
                item.state in {BrowserCommandState.PENDING, BrowserCommandState.AUTHORIZING, BrowserCommandState.CLAIMED}
                for item in self._commands.values()
            )
            if active_count >= self._max_pending:
                raise BrowserCommandNotDispatched("browser_command_capacity_exceeded")
            self._commands[operation_id] = _CommandRecord(
                request=request,
                expected_observation=expected_observation,
                authorize_dispatch=authorize_dispatch,
                state=BrowserCommandState.PENDING,
                created_at=self._clock(),
            )
            self._by_tab[key[0]] = operation_id
            self._condition.notify_all()

    def poll(
        self, *, tab_id: str, browser_session_id: str, page_id: str,
        sequence: int, revision: int, snapshot_hash: str,
        observation_event_id: str, observation_source_id: str,
        wait_seconds: float = 15.0,
    ) -> dict[str, object] | None:
        self._validate_poll(
            tab_id, browser_session_id, page_id, sequence, revision,
            snapshot_hash, observation_event_id, observation_source_id, wait_seconds,
        )
        if not self._poller_slots.acquire(blocking=False):
            raise BrowserCommandBrokerError("browser_poll_capacity_exceeded")
        try:
            key = (tab_id, browser_session_id)
            end = time.monotonic() + wait_seconds
            record: _CommandRecord | None = None
            with self._condition:
                while record is None:
                    operation_id = self._by_tab.get(tab_id)
                    candidate = self._commands.get(operation_id or "")
                    if candidate is not None and candidate.state is BrowserCommandState.PENDING:
                        if not self._poll_matches(
                            candidate, tab_id, browser_session_id, page_id, sequence,
                            revision, snapshot_hash, observation_event_id, observation_source_id,
                        ):
                            self._finish_locked(candidate, BrowserCommandState.NOT_DISPATCHED, "browser_poll_observation_mismatch")
                            raise BrowserCommandNotDispatched("browser_poll_observation_mismatch")
                        if candidate.request.deadline <= self._clock():
                            self._finish_locked(candidate, BrowserCommandState.NOT_DISPATCHED, "browser_command_deadline_expired")
                            raise BrowserCommandNotDispatched("browser_command_deadline_expired")
                        candidate.state = BrowserCommandState.AUTHORIZING
                        record = candidate
                        break
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._condition.wait(remaining)

            try:
                record.authorize_dispatch()
            except Exception:
                with self._condition:
                    if record.state is BrowserCommandState.AUTHORIZING:
                        self._finish_locked(record, BrowserCommandState.NOT_DISPATCHED, "dispatch_authorization_failed")
                raise BrowserCommandNotDispatched("dispatch_authorization_failed") from None

            with self._condition:
                if record.state is not BrowserCommandState.AUTHORIZING or record.cancel_requested:
                    if record.state is BrowserCommandState.AUTHORIZING:
                        self._finish_locked(record, BrowserCommandState.NOT_DISPATCHED, "cancelled_before_dispatch")
                    raise BrowserCommandNotDispatched(record.error_code or "cancelled_before_dispatch")
                if not self._record_still_current(record):
                    self._finish_locked(record, BrowserCommandState.NOT_DISPATCHED, "browser_observation_superseded")
                    raise BrowserCommandNotDispatched("browser_observation_superseded")
                record.state = BrowserCommandState.CLAIMED
                record.claimed_at = self._clock()
                self._condition.notify_all()
                return self._command_payload(record)
        finally:
            self._poller_slots.release()

    def complete(
        self, *, operation_id: str, action_id: str, tab_id: str,
        browser_session_id: str, page_id: str, dispatch_state: str,
        observation_event_id: str | None = None, error_code: str | None = None,
    ) -> BrowserCommandResult:
        if not _SAFE_ID.fullmatch(operation_id) or not _SAFE_ID.fullmatch(action_id):
            raise BrowserCommandBrokerError("invalid_browser_command_identity")
        if dispatch_state not in {"succeeded", "not_dispatched", "outcome_unknown"}:
            raise BrowserCommandBrokerError("invalid_browser_dispatch_state")
        if error_code is not None and (
            not error_code.isascii() or not error_code.isidentifier()
            or error_code != error_code.lower() or len(error_code) > 64
        ):
            raise BrowserCommandBrokerError("invalid_browser_command_error_code")
        with self._condition:
            record = self._commands.get(operation_id)
            if record is None:
                raise BrowserCommandBrokerError("unknown_browser_operation")
            if (
                str(record.request.action_id) != action_id
                or str(record.request.tab_id) != tab_id
                or str(record.request.browser_session_id) != browser_session_id
                or str(record.request.page_id) != page_id
            ):
                raise BrowserCommandBrokerError("browser_command_result_scope_mismatch")
            accepted = self._recent.get(observation_event_id or "")
            valid_observation = self._valid_result_observation(record, accepted)
            if record.result is not None:
                if (
                    record.state is BrowserCommandState.OUTCOME_UNKNOWN
                    and dispatch_state in {"succeeded", "outcome_unknown"}
                    and valid_observation
                ):
                    record.result = BrowserCommandResult(
                        operation_id=operation_id, action_id=action_id,
                        state=BrowserCommandState.OUTCOME_UNKNOWN,
                        completed_at=record.result.completed_at,
                        observation_event_id=accepted.event_id,
                        resulting_sequence=accepted.observation.sequence,
                        resulting_revision=accepted.observation.revision,
                        resulting_snapshot_hash=accepted.observation.snapshot_hash,
                        error_code=record.error_code or error_code or "late_result_after_unknown",
                    )
                    return record.result
                if (
                    record.result.state.value == dispatch_state
                    and record.result.observation_event_id == observation_event_id
                    and record.result.error_code == error_code
                ):
                    return record.result
                raise BrowserCommandBrokerError("conflicting_browser_command_result")
            if record.state is not BrowserCommandState.CLAIMED:
                raise BrowserCommandBrokerError("browser_command_not_claimed")
            if dispatch_state == "not_dispatched" and observation_event_id is not None:
                raise BrowserCommandBrokerError("not_dispatched_result_must_not_reference_observation")
            if dispatch_state == "succeeded" and not valid_observation:
                dispatch_state = "outcome_unknown"
                error_code = "post_action_observation_mismatch"
            state = {
                "succeeded": BrowserCommandState.SUCCEEDED,
                "not_dispatched": BrowserCommandState.NOT_DISPATCHED,
                "outcome_unknown": BrowserCommandState.OUTCOME_UNKNOWN,
            }[dispatch_state]
            if record.cancel_requested or not self._context_still_active(record):
                if state is BrowserCommandState.SUCCEEDED:
                    state = BrowserCommandState.OUTCOME_UNKNOWN
                    error_code = "cancelled_after_dispatch"
            result = BrowserCommandResult(
                operation_id=operation_id,
                action_id=action_id,
                state=state,
                completed_at=self._clock(),
                observation_event_id=accepted.event_id if valid_observation and dispatch_state != "not_dispatched" else None,
                resulting_sequence=accepted.observation.sequence if valid_observation and dispatch_state != "not_dispatched" else None,
                resulting_revision=accepted.observation.revision if valid_observation and dispatch_state != "not_dispatched" else None,
                resulting_snapshot_hash=accepted.observation.snapshot_hash if valid_observation and dispatch_state != "not_dispatched" else None,
                error_code=error_code,
            )
            record.state = state
            record.error_code = error_code
            record.result = result
            if state is not BrowserCommandState.OUTCOME_UNKNOWN:
                self._release_tab_locked(record)
            self._condition.notify_all()
            return result

    def wait_for_result(
        self, operation_id: str, *, cancellation_check: Callable[[], bool] | None = None,
        wait_timeout_seconds: float | None = None,
    ) -> BrowserCommandResult:
        if wait_timeout_seconds is not None and (
            not isinstance(wait_timeout_seconds, (int, float))
            or not math.isfinite(wait_timeout_seconds)
            or wait_timeout_seconds < 0
        ):
            raise ValueError("wait_timeout_seconds must be a finite non-negative number")
        monotonic_deadline = (
            time.monotonic() + wait_timeout_seconds if wait_timeout_seconds is not None else None
        )
        with self._condition:
            record = self._commands.get(operation_id)
            if record is None:
                raise BrowserCommandNotDispatched("unknown_browser_operation")
            while record.state in {
                BrowserCommandState.PENDING, BrowserCommandState.AUTHORIZING, BrowserCommandState.CLAIMED,
            }:
                cancelled = record.cancel_requested or (
                    cancellation_check is not None and cancellation_check()
                )
                expired = self._clock() >= record.request.deadline or (
                    monotonic_deadline is not None and time.monotonic() >= monotonic_deadline
                )
                if cancelled or expired:
                    if record.state is BrowserCommandState.CLAIMED:
                        self._finish_locked(
                            record, BrowserCommandState.OUTCOME_UNKNOWN,
                            "cancelled_after_dispatch" if cancelled else "browser_command_result_timeout",
                        )
                    else:
                        self._finish_locked(
                            record, BrowserCommandState.NOT_DISPATCHED,
                            "cancelled_before_dispatch" if cancelled else "browser_command_expired_before_dispatch",
                        )
                    break
                remaining = max(0.0, (record.request.deadline - self._clock()).total_seconds())
                if monotonic_deadline is not None:
                    remaining = min(remaining, max(0.0, monotonic_deadline - time.monotonic()))
                self._condition.wait(min(0.1, remaining) if remaining else 0.05)
            if record.state is BrowserCommandState.SUCCEEDED and record.result is not None:
                return record.result
            if record.state is BrowserCommandState.NOT_DISPATCHED:
                raise BrowserCommandNotDispatched(record.error_code or "browser_command_not_dispatched")
            raise BrowserCommandOutcomeUnknown(record.error_code or "browser_command_outcome_unknown")

    def cancel_context(self, source_id: str, reason: str = "context_cancelled") -> None:
        self._validate_source_id(source_id)
        with self._condition:
            self._cancel_source_locked(source_id, reason)
            self._attachments = {item for item in self._attachments if item[0] != source_id}
            self._condition.notify_all()

    def detach_tab(self, source_id: str, tab_id: str, browser_session_id: str) -> None:
        self._validate_source_id(source_id)
        key = (tab_id, browser_session_id)
        with self._condition:
            self._attachments.discard((source_id, tab_id, browser_session_id))
            self._cancel_tab_locked(tab_id, "browser_tab_detached")
            self._condition.notify_all()

    def close_tab(self, tab_id: str, browser_session_id: str) -> None:
        key = (tab_id, browser_session_id)
        with self._condition:
            self._closed_tabs.add(key)
            self._attachments = {item for item in self._attachments if item[1:] != key}
            self._cancel_tab_locked(tab_id, "browser_tab_closed")
            self._condition.notify_all()

    def state_for(self, operation_id: str) -> BrowserCommandState | None:
        with self._condition:
            record = self._commands.get(operation_id)
            return record.state if record is not None else None

    def _poll_matches(
        self, record: _CommandRecord, tab_id: str, browser_session_id: str,
        page_id: str, sequence: int, revision: int, snapshot_hash: str,
        observation_event_id: str, observation_source_id: str,
    ) -> bool:
        expected = record.expected_observation
        observation = expected.observation
        return bool(
            expected.observation_source_id == observation_source_id
            and expected.event_id == observation_event_id
            and observation.sequence == sequence
            and observation.revision == revision
            and observation.snapshot_hash == snapshot_hash
            and str(observation.tab_id) == tab_id
            and str(observation.browser_session_id) == browser_session_id
            and str(observation.page_id) == page_id
            and self._record_still_current(record)
        )

    def _record_still_current(self, record: _CommandRecord) -> bool:
        request = record.request
        key = (str(request.tab_id), str(request.browser_session_id))
        latest = self._latest.get(key)
        latest_for_tab = self._latest_by_tab.get(key[0])
        source_id = record.expected_observation.observation_source_id
        return bool(
            latest is not None
            and latest.event_id == record.expected_observation.event_id
            and latest_for_tab is not None
            and latest_for_tab.event_id == record.expected_observation.event_id
            and source_id is not None
            and self._context_still_active(record)
            and (source_id, key[0], key[1]) in self._attachments
        )

    def _context_still_active(self, record: _CommandRecord) -> bool:
        source_id = record.expected_observation.observation_source_id
        context_id = record.expected_observation.observation.context_id
        state = self._contexts.get(source_id or "")
        return bool(state and state.active and context_id is not None and state.context_id == str(context_id))

    def _valid_result_observation(
        self, record: _CommandRecord, accepted: AcceptedBrowserObservation | None,
    ) -> bool:
        if accepted is None:
            return False
        before = record.expected_observation
        old = before.observation
        new = accepted.observation
        return bool(
            accepted.observation_source_id == before.observation_source_id
            and new.context_id == old.context_id
            and new.tab_id == old.tab_id
            and new.browser_session_id == old.browser_session_id
            and new.page_id == old.page_id
            and new.origin == old.origin
            and new.sequence > old.sequence
            and new.revision > old.revision
            and new.snapshot_hash != old.snapshot_hash
        )

    def _command_payload(self, record: _CommandRecord) -> dict[str, object]:
        request = record.request
        expected = record.expected_observation.observation
        return {
            "operation_id": str(request.operation_id),
            "observation_id": record.expected_observation.event_id,
            "action_id": str(request.action_id),
            "browser_session_id": str(request.browser_session_id),
            "tab_id": str(request.tab_id),
            "page_id": str(request.page_id),
            "origin": request.origin.value,
            "expected_sequence": expected.sequence,
            "observed_at": expected.observed_at.isoformat(),
            "expected_revision": request.expected_revision,
            "expected_snapshot_hash": request.expected_snapshot_hash,
            "task_id": str(request.task_id),
            "agent_id": str(request.agent_id),
            "execution_session_id": str(request.execution_session_id),
            "task_lease_id": str(request.task_lease_id),
            "task_fencing_token": request.task_fencing_token,
            "resource_id": str(request.resource_id),
            "resource_lease_id": str(request.resource_lease_id),
            "resource_fencing_token": request.resource_fencing_token,
            "policy_decision_id": str(request.policy_decision_id),
            "action_kind": request.action_kind.value,
            "target_ref": request.target_ref,
            "arguments": _thaw_json(request.arguments),
            "idempotency_key": request.idempotency_key,
            "deadline": request.deadline.isoformat(),
            "risk_level": request.risk_level.value,
            "confirmation_ref": request.confirmation_ref,
            "sensitive_argument_keys": list(request.sensitive_argument_keys),
        }

    def _finish_locked(self, record: _CommandRecord, state: BrowserCommandState, error_code: str) -> None:
        record.state = state
        record.error_code = error_code
        record.result = BrowserCommandResult(
            operation_id=str(record.request.operation_id),
            action_id=str(record.request.action_id),
            state=state,
            completed_at=self._clock(),
            error_code=error_code,
        )
        if state is not BrowserCommandState.OUTCOME_UNKNOWN:
            self._release_tab_locked(record)
        self._condition.notify_all()

    def _release_tab_locked(self, record: _CommandRecord) -> None:
        tab_id = str(record.request.tab_id)
        if self._by_tab.get(tab_id) == str(record.request.operation_id):
            self._by_tab.pop(tab_id, None)

    def _cancel_source_locked(self, source_id: str, reason: str) -> None:
        for record in self._commands.values():
            if record.expected_observation.observation_source_id != source_id:
                continue
            if record.state in {BrowserCommandState.PENDING, BrowserCommandState.AUTHORIZING}:
                self._finish_locked(record, BrowserCommandState.NOT_DISPATCHED, reason)
            elif record.state is BrowserCommandState.CLAIMED:
                record.cancel_requested = True

    def _cancel_tab_locked(self, tab_id: str, reason: str) -> None:
        operation_id = self._by_tab.get(tab_id)
        record = self._commands.get(operation_id or "")
        if record is None:
            return
        if record.state in {BrowserCommandState.PENDING, BrowserCommandState.AUTHORIZING}:
            self._finish_locked(record, BrowserCommandState.NOT_DISPATCHED, reason)
        elif record.state is BrowserCommandState.CLAIMED:
            record.cancel_requested = True

    def _prune_locked(self) -> None:
        if len(self._commands) <= 1024:
            return
        terminal = [
            key for key, record in self._commands.items()
            if record.state in {BrowserCommandState.SUCCEEDED, BrowserCommandState.NOT_DISPATCHED}
        ]
        for key in terminal[: max(0, len(self._commands) - 768)]:
            self._commands.pop(key, None)

    @staticmethod
    def _validate_source_id(source_id: str) -> None:
        if not isinstance(source_id, str) or not _SOURCE_ID.fullmatch(source_id):
            raise ValueError("observation source id must be a SHA-256 digest")

    def _validate_poll(
        self, tab_id: str, browser_session_id: str, page_id: str, sequence: int,
        revision: int, snapshot_hash: str, observation_event_id: str,
        observation_source_id: str, wait_seconds: float,
    ) -> None:
        for name, value in (("tab_id", tab_id), ("browser_session_id", browser_session_id),
                            ("page_id", page_id), ("observation_event_id", observation_event_id)):
            if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
                raise BrowserCommandBrokerError(f"invalid_{name}")
        self._validate_source_id(observation_source_id)
        for name, value in (("sequence", sequence), ("revision", revision)):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**53 - 1:
                raise BrowserCommandBrokerError(f"invalid_{name}")
        if not isinstance(snapshot_hash, str) or not _HASH.fullmatch(snapshot_hash):
            raise BrowserCommandBrokerError("invalid_snapshot_hash")
        if not isinstance(wait_seconds, (int, float)) or not math.isfinite(wait_seconds):
            raise BrowserCommandBrokerError("invalid_poll_wait")
        if not 0 <= wait_seconds <= self._max_poll_wait:
            raise BrowserCommandBrokerError("poll_wait_out_of_range")


def _thaw_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _thaw_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw_json(item) for item in value]
    return value
