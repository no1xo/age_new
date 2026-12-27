"""Typed, freshness-bound Browser bridge contracts.

These contracts are transport-independent. A browser message is untrusted intent;
it is not permission to execute an action.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
import json
import re
from threading import RLock
from types import MappingProxyType
from urllib.parse import urlsplit

from age_new.domain.ids import (
    AgentId,
    BrowserActionId,
    BrowserSessionId,
    ContextId,
    ConversationId,
    ExecutionSessionId,
    LeaseId,
    ModelId,
    PageId,
    PolicyDecisionId,
    OperationId,
    ResourceId,
    ResourceLeaseId,
    TabId,
    TaskId,
)


_SLOT_REF = re.compile(r"^slot-[1-9][0-9]{0,5}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")
_ADVICE_ID = re.compile(r"^[a-f0-9]{32}$")
_SENSITIVE_LABEL = re.compile(
    r"(password|passcode|otp|one[- ]time|cvv|cvc|card|iban|secret|token|"
    r"api.?key|ssn|social.?security|passport|national.?id|tax.?id|"
    r"email|e-mail|phone|mobile|address|date.?of.?birth|"
    r"şifre|sifre|parola|kart|doğrulama|tckn)",
    re.IGNORECASE,
)
_SECRET_VALUE = re.compile(
    r"(?:bearer\s+[A-Za-z0-9._~+/-]{16,}|"
    r"sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"(?:\d[ -]?){13,19}|"
    r"[A-Z]{2}\d{2}[A-Z0-9]{11,30})",
    re.IGNORECASE,
)


class BrowserObservationReason(StrEnum):
    OUTPUT_CHANGE = "output_change"
    FORM_SUBMIT = "form_submit"
    MANUAL_REFRESH = "manual_refresh"


class BrowserSlotKind(StrEnum):
    INPUT = "input"
    OUTPUT = "output"
    ACTION = "action"


class BrowserActionKind(StrEnum):
    CLICK = "click"
    FILL = "fill"
    SUBMIT = "submit"
    NAVIGATE = "navigate"


class BrowserRiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class BrowserActionStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STALE = "stale"
    CANCELLED = "cancelled"
    OUTCOME_UNKNOWN = "outcome_unknown"
    POLICY_DENIED = "policy_denied"
    NEEDS_CONFIRMATION = "needs_confirmation"


class BrowserBridgeError(ValueError):
    """Base invalid or stale Browser bridge message."""


class StaleBrowserObservation(BrowserBridgeError):
    """Observation sequence or page revision is not newer than current state."""


class StaleBrowserAction(BrowserBridgeError):
    """Action no longer targets the current page observation."""


@dataclass(frozen=True, slots=True)
class BrowserOrigin:
    """Canonical origin only; paths, credentials, query, and fragments are forbidden."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value or len(self.value) > 2048:
            raise ValueError("origin must be a non-empty URL origin")
        try:
            parsed = urlsplit(self.value)
            port = parsed.port
            valid = (
                parsed.scheme in ("http", "https")
                and bool(parsed.hostname)
                and (port is None or 1 <= port <= 65535)
                and parsed.username is None
                and parsed.password is None
                and parsed.path == ""
                and not parsed.query
                and not parsed.fragment
                and self.value == f"{parsed.scheme}://{parsed.netloc}".lower()
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("origin must be a canonical http(s) origin without credentials or URL components")

    @classmethod
    def from_url(cls, url: str) -> BrowserOrigin:
        if not isinstance(url, str) or len(url) > 8192:
            raise ValueError("page URL must be a bounded string")
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.port is not None and not 1 <= parsed.port <= 65535
            ):
                raise ValueError("invalid page URL")
            return cls(f"{parsed.scheme}://{parsed.netloc}".lower())
        except ValueError as error:
            raise ValueError("page URL must contain a valid http(s) origin") from error


@dataclass(frozen=True, slots=True)
class BrowserSlot:
    """Sanitized, bounded accessible/DOM target metadata; never a raw DOM node."""

    slot_ref: str
    kind: BrowserSlotKind
    role: str
    label: str
    text: str
    sensitive: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.slot_ref, str) or not _SLOT_REF.fullmatch(self.slot_ref):
            raise ValueError("slot_ref must use the bounded slot-N format")
        if not isinstance(self.kind, BrowserSlotKind):
            raise TypeError("kind must be BrowserSlotKind")
        if not isinstance(self.role, str) or len(self.role) > 32:
            raise ValueError("role must be a bounded string")
        expected_roles = {
            BrowserSlotKind.INPUT: {"input"},
            BrowserSlotKind.OUTPUT: {"output"},
            BrowserSlotKind.ACTION: {"button", "submit", "link"},
        }
        if self.role not in expected_roles[self.kind]:
            raise ValueError("slot role is incompatible with its kind")
        if not isinstance(self.label, str) or len(self.label) > 100:
            raise ValueError("label must be a string of at most 100 characters")
        if not isinstance(self.text, str) or len(self.text) > 1000:
            raise ValueError("text must be a string of at most 1,000 characters")
        if not isinstance(self.sensitive, bool):
            raise TypeError("sensitive must be bool")
        detected_sensitive = bool(
            _SENSITIVE_LABEL.search(self.label) or _SECRET_VALUE.search(self.text)
        )
        if detected_sensitive and not (
            self.sensitive and self.text == "[REDACTED]"
        ):
            raise ValueError("sensitive slot content must be explicitly redacted")
        if self.sensitive and self.text != "[REDACTED]":
            raise ValueError("sensitive slot must contain only the redaction marker")


@dataclass(frozen=True, slots=True)
class BrowserObservation:
    """One immutable page snapshot with independent lifecycle identities."""

    browser_session_id: BrowserSessionId
    tab_id: TabId
    page_id: PageId
    origin: BrowserOrigin
    page_url: str
    sequence: int
    revision: int
    reason: BrowserObservationReason
    observed_at: datetime
    slots: tuple[BrowserSlot, ...]
    conversation_id: ConversationId | None = None
    context_id: ContextId | None = None
    model_id: ModelId | None = None

    def __post_init__(self) -> None:
        for name, expected in (
            ("browser_session_id", BrowserSessionId),
            ("tab_id", TabId),
            ("page_id", PageId),
            ("origin", BrowserOrigin),
            ("reason", BrowserObservationReason),
        ):
            if not isinstance(getattr(self, name), expected):
                raise TypeError(f"{name} must be {expected.__name__}")
        for name, value in (("sequence", self.sequence), ("revision", self.revision)):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**53 - 1:
                raise ValueError(f"{name} must be a positive safe integer")
        if not isinstance(self.page_url, str) or not self.page_url or len(self.page_url) > 8192:
            raise ValueError("page_url must be a bounded non-empty URL")
        if BrowserOrigin.from_url(self.page_url) != self.origin:
            raise ValueError("page URL origin does not match the bound Browser origin")
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        object.__setattr__(self, "observed_at", self.observed_at.astimezone(timezone.utc))
        slots = tuple(self.slots)
        if not 1 <= len(slots) <= 40 or any(not isinstance(slot, BrowserSlot) for slot in slots):
            raise ValueError("observation requires 1-40 typed BrowserSlot values")
        if len({slot.slot_ref for slot in slots}) != len(slots):
            raise ValueError("slot references must be unique within an observation")
        if sum(len(slot.label) + len(slot.text) for slot in slots) > 20_000:
            raise ValueError("sanitized observation text exceeds the 20,000-character limit")
        object.__setattr__(self, "slots", slots)
        for name, expected in (
            ("conversation_id", ConversationId),
            ("context_id", ContextId),
            ("model_id", ModelId),
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, expected):
                raise TypeError(f"{name} must be {expected.__name__} or None")

    @property
    def snapshot_hash(self) -> str:
        """Hash the sanitized snapshot; revision and timestamps are deliberately excluded."""
        payload = {
            "origin": self.origin.value,
            "page_url": self.page_url,
            "slots": [
                {
                    "slot_ref": slot.slot_ref,
                    "kind": slot.kind.value,
                    "role": slot.role,
                    "label": slot.label,
                    "text": slot.text,
                    "sensitive": slot.sensitive,
                }
                for slot in self.slots
            ],
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class LegacyBrowserActionIntent:
    """Untrusted legacy-daemon action intent; it is not an authorized execution request."""

    browser_session_id: BrowserSessionId
    origin: BrowserOrigin
    sequence: int
    advice_id: str
    action_kind: BrowserActionKind
    target_ref: str
    confirmed: bool
    high_risk_confirmed: bool

    def __post_init__(self) -> None:
        if not isinstance(self.browser_session_id, BrowserSessionId):
            raise TypeError("browser_session_id must be BrowserSessionId")
        if not isinstance(self.origin, BrowserOrigin):
            raise TypeError("origin must be BrowserOrigin")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or not 1 <= self.sequence <= 2**53 - 1:
            raise ValueError("sequence must be a positive safe integer")
        if not isinstance(self.advice_id, str) or not _ADVICE_ID.fullmatch(self.advice_id):
            raise ValueError("advice_id must be a 32-character lowercase hex identifier")
        if not isinstance(self.action_kind, BrowserActionKind):
            raise TypeError("action_kind must be BrowserActionKind")
        if not isinstance(self.target_ref, str) or not _SLOT_REF.fullmatch(self.target_ref):
            raise ValueError("target_ref must identify a current observation slot")
        if type(self.confirmed) is not bool or type(self.high_risk_confirmed) is not bool:
            raise TypeError("confirmation flags must be bool")
        if self.high_risk_confirmed and not self.confirmed:
            raise ValueError("high-risk confirmation requires general action confirmation")


@dataclass(frozen=True, slots=True)
class BrowserActionRequest:
    """Fully scoped Worker request; authorization and both ownership fences are mandatory."""

    operation_id: OperationId
    observation_id: str
    action_id: BrowserActionId
    browser_session_id: BrowserSessionId
    tab_id: TabId
    page_id: PageId
    origin: BrowserOrigin
    expected_revision: int
    expected_snapshot_hash: str
    task_id: TaskId
    agent_id: AgentId
    execution_session_id: ExecutionSessionId
    task_lease_id: LeaseId
    task_fencing_token: int
    resource_id: ResourceId
    resource_lease_id: ResourceLeaseId
    resource_fencing_token: int
    policy_decision_id: PolicyDecisionId
    action_kind: BrowserActionKind
    target_ref: str
    arguments: Mapping[str, object]
    idempotency_key: str
    deadline: datetime
    risk_level: BrowserRiskLevel
    confirmation_ref: str | None = None
    sensitive_argument_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        expected = {
            "operation_id": OperationId,
            "action_id": BrowserActionId,
            "browser_session_id": BrowserSessionId,
            "tab_id": TabId,
            "page_id": PageId,
            "origin": BrowserOrigin,
            "task_id": TaskId,
            "agent_id": AgentId,
            "execution_session_id": ExecutionSessionId,
            "task_lease_id": LeaseId,
            "resource_id": ResourceId,
            "resource_lease_id": ResourceLeaseId,
            "policy_decision_id": PolicyDecisionId,
            "action_kind": BrowserActionKind,
            "risk_level": BrowserRiskLevel,
        }
        for name, kind in expected.items():
            if not isinstance(getattr(self, name), kind):
                raise TypeError(f"{name} must be {kind.__name__}")
        for name, value in (
            ("expected_revision", self.expected_revision),
            ("task_fencing_token", self.task_fencing_token),
            ("resource_fencing_token", self.resource_fencing_token),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**53 - 1:
                raise ValueError(f"{name} must be a positive safe integer")
        if not isinstance(self.observation_id, str) or not self.observation_id.strip() or len(self.observation_id) > 128:
            raise ValueError("observation_id must contain 1-128 characters")
        if not isinstance(self.expected_snapshot_hash, str) or not _HASH.fullmatch(self.expected_snapshot_hash):
            raise ValueError("expected_snapshot_hash must be a lowercase SHA-256 digest")
        if not isinstance(self.target_ref, str) or not _SLOT_REF.fullmatch(self.target_ref):
            raise ValueError("target_ref must identify a current observation slot")
        if (
            not isinstance(self.idempotency_key, str)
            or not self.idempotency_key.strip()
            or len(self.idempotency_key) > 128
        ):
            raise ValueError("idempotency_key must contain 1-128 characters")
        if not isinstance(self.deadline, datetime) or self.deadline.tzinfo is None or self.deadline.utcoffset() is None:
            raise ValueError("deadline must be timezone-aware")
        object.__setattr__(self, "deadline", self.deadline.astimezone(timezone.utc))
        if self.risk_level is BrowserRiskLevel.HIGH and (
            not isinstance(self.confirmation_ref, str) or not self.confirmation_ref.strip()
        ):
            raise ValueError("high-risk Browser actions require an explicit user confirmation reference")
        if self.confirmation_ref is not None and (
            not isinstance(self.confirmation_ref, str) or not self.confirmation_ref.strip()
        ):
            raise ValueError("confirmation_ref must be non-empty when supplied")
        if not isinstance(self.arguments, Mapping):
            raise TypeError("arguments must be a JSON object")
        copied = dict(self.arguments)
        _validate_json(copied)
        encoded = json.dumps(copied, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > 16_384:
            raise ValueError("Browser action arguments exceed 16 KiB")
        if isinstance(self.sensitive_argument_keys, str):
            raise TypeError("sensitive_argument_keys must be a sequence of argument names")
        sensitive_keys = tuple(self.sensitive_argument_keys)
        if len(sensitive_keys) != len(set(sensitive_keys)):
            raise ValueError("sensitive_argument_keys must be unique")
        if any(not isinstance(key, str) or key not in copied for key in sensitive_keys):
            raise ValueError("sensitive_argument_keys must reference supplied argument keys")
        if any(_SENSITIVE_LABEL.search(key) and key not in sensitive_keys for key in copied):
            raise ValueError("sensitive argument names must be explicitly marked for redaction")
        object.__setattr__(self, "sensitive_argument_keys", sensitive_keys)
        object.__setattr__(self, "arguments", _freeze_json(copied))


@dataclass(frozen=True, slots=True)
class BrowserActionResult:
    """A successful result requires a newer, independently verified page observation."""

    operation_id: OperationId
    action_id: BrowserActionId
    status: BrowserActionStatus
    completed_at: datetime
    expected_revision: int
    resulting_revision: int | None = None
    resulting_snapshot_hash: str | None = None
    evidence_ref: str | None = None
    error_code: str | None = None
    verified: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, OperationId):
            raise TypeError("operation_id must be OperationId")
        if not isinstance(self.action_id, BrowserActionId):
            raise TypeError("action_id must be BrowserActionId")
        if not isinstance(self.status, BrowserActionStatus):
            raise TypeError("status must be BrowserActionStatus")
        if not isinstance(self.completed_at, datetime) or self.completed_at.tzinfo is None or self.completed_at.utcoffset() is None:
            raise ValueError("completed_at must be timezone-aware")
        object.__setattr__(self, "completed_at", self.completed_at.astimezone(timezone.utc))
        if isinstance(self.expected_revision, bool) or not isinstance(self.expected_revision, int) or self.expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if self.resulting_revision is not None and (
            isinstance(self.resulting_revision, bool)
            or not isinstance(self.resulting_revision, int)
            or self.resulting_revision < 1
        ):
            raise ValueError("resulting_revision must be a positive integer")
        if self.resulting_snapshot_hash is not None and (
            not isinstance(self.resulting_snapshot_hash, str)
            or not _HASH.fullmatch(self.resulting_snapshot_hash)
        ):
            raise ValueError("resulting_snapshot_hash must be a lowercase SHA-256 digest")
        if not isinstance(self.verified, bool):
            raise TypeError("verified must be bool")
        if (self.resulting_revision is None) != (self.resulting_snapshot_hash is None):
            raise ValueError("resulting_revision and resulting_snapshot_hash must be supplied together")
        if self.evidence_ref is not None and (
            not isinstance(self.evidence_ref, str) or not self.evidence_ref.strip()
        ):
            raise ValueError("evidence_ref must be non-empty when supplied")
        if self.status is BrowserActionStatus.SUCCEEDED:
            if (
                not self.verified
                or self.resulting_revision is None
                or self.resulting_revision <= self.expected_revision
                or self.resulting_snapshot_hash is None
                or not isinstance(self.evidence_ref, str)
                or not self.evidence_ref.strip()
                or self.error_code is not None
            ):
                raise ValueError(
                    "successful Browser action requires a newer verified observation and evidence reference"
                )
        else:
            if self.verified:
                raise ValueError("non-success Browser action cannot be marked verified")
            if not isinstance(self.error_code, str) or not self.error_code.strip():
                raise ValueError("non-success Browser action requires a stable error code")


def _validate_json(value: object, *, depth: int = 0) -> None:
    if depth > 8:
        raise ValueError("Browser action arguments exceed maximum JSON depth")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not (-1e308 < value < 1e308):
            raise ValueError("Browser action arguments contain a non-finite number")
        return
    if isinstance(value, list):
        if len(value) > 256:
            raise ValueError("Browser action argument array is too large")
        for item in value:
            _validate_json(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 128 or any(not isinstance(key, str) for key in value):
            raise ValueError("Browser action argument object is invalid or too large")
        for item in value.values():
            _validate_json(item, depth=depth + 1)
        return
    raise TypeError(f"unsupported Browser action argument type: {type(value).__name__}")


def _freeze_json(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


class BrowserSessionState:
    """Process-local freshness cursor for one browser session bound to one Age New TabId."""

    def __init__(self, browser_session_id: BrowserSessionId, tab_id: TabId) -> None:
        if not isinstance(browser_session_id, BrowserSessionId):
            raise TypeError("browser_session_id must be BrowserSessionId")
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        self.browser_session_id = browser_session_id
        self.tab_id = tab_id
        self._current: BrowserObservation | None = None
        self._last_sequence = 0
        self._closed = False
        self._lock = RLock()

    @property
    def current_observation(self) -> BrowserObservation | None:
        with self._lock:
            return self._current

    def accept_observation(self, observation: BrowserObservation) -> BrowserObservation:
        with self._lock:
            return self._accept_observation_locked(observation)

    def _accept_observation_locked(self, observation: BrowserObservation) -> BrowserObservation:
        if self._closed:
            raise StaleBrowserObservation("Browser session is closed")
        if not isinstance(observation, BrowserObservation):
            raise TypeError("observation must be BrowserObservation")
        if (
            observation.browser_session_id != self.browser_session_id
            or observation.tab_id != self.tab_id
        ):
            raise StaleBrowserObservation("observation belongs to another Browser session or Tab")
        if observation.sequence <= self._last_sequence:
            raise StaleBrowserObservation("Browser session sequence is duplicate or stale")
        current = self._current
        if current is None:
            if observation.revision != 1:
                raise StaleBrowserObservation("first page observation must start at revision 1")
        elif observation.page_id == current.page_id:
            if observation.origin != current.origin:
                raise StaleBrowserObservation("origin cannot change without a new PageId")
            if observation.revision <= current.revision:
                raise StaleBrowserObservation("page revision is duplicate or stale")
        elif observation.revision != 1:
            raise StaleBrowserObservation("new PageId must start at revision 1")
        self._current = observation
        self._last_sequence = observation.sequence
        return observation

    def validate_action_freshness(
        self,
        request: BrowserActionRequest,
        *,
        now: datetime | None = None,
    ) -> BrowserObservation:
        with self._lock:
            return self._validate_action_freshness_locked(request, now=now)

    def _validate_action_freshness_locked(
        self,
        request: BrowserActionRequest,
        *,
        now: datetime | None = None,
    ) -> BrowserObservation:
        if self._closed:
            raise StaleBrowserAction("Browser session is closed")
        if not isinstance(request, BrowserActionRequest):
            raise TypeError("request must be BrowserActionRequest")
        current = self._current
        if current is None:
            raise StaleBrowserAction("no current Browser observation exists")
        if (
            request.browser_session_id != self.browser_session_id
            or request.tab_id != self.tab_id
            or request.page_id != current.page_id
            or request.origin != current.origin
            or request.expected_revision != current.revision
            or request.expected_snapshot_hash != current.snapshot_hash
        ):
            raise StaleBrowserAction("Browser action does not match the latest page observation")
        timestamp = now or datetime.now(timezone.utc)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("action validation time must be timezone-aware")
        if timestamp.astimezone(timezone.utc) >= request.deadline:
            raise StaleBrowserAction("Browser action deadline has expired")
        target = next(
            (slot for slot in current.slots if slot.slot_ref == request.target_ref),
            None,
        )
        if target is None:
            raise StaleBrowserAction("Browser action target is not present in the latest observation")
        if target.sensitive and set(request.arguments) - set(request.sensitive_argument_keys):
            raise BrowserBridgeError(
                "all arguments targeting a sensitive Browser slot must be marked for redaction"
            )
        return current

    def close(self) -> None:
        with self._lock:
            self._closed = True
