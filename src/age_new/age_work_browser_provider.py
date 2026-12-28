"""Task- and PolicyRuntime-bound provider for the user's explicitly attached Age Work tab."""
from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import re
from typing import Callable, Mapping

from age_new.browser_bridge import (
    BrowserActionId, BrowserActionKind, BrowserActionRequest, BrowserActionResult,
    BrowserActionStatus, BrowserOrigin, BrowserRiskLevel, BrowserSlotKind,
)
from age_new.browser_command_broker import (
    AcceptedBrowserObservation, BrowserCommandBroker,
    BrowserCommandNotDispatched, BrowserCommandOutcomeUnknown,
)
from age_new.domain import (
    AgentId, BrowserSessionId, ExecutionSessionId, PageId, PolicyDecisionId,
    ResourceId, TabId, TaskId,
)
from age_new.domain.resource_leases import CHROMIUM_BROWSER_RESOURCE_ID, ResourceKind
from age_new.model_registry import ToolDefinition
from age_new.tool_executor import ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown
from age_new.tool_registry import ToolRegistration, ToolRegistry


_TOOL_NAME = "age_work_browser_click_v1"
_SESSION_ID = re.compile(r"^[0-9a-f]{32}$")
_TAB_ID = re.compile(r"^chrome-tab-[0-9]{1,12}$")
_SLOT_REF = re.compile(r"^slot-[1-9][0-9]{0,5}$")


class AgeWorkBrowserProvider:
    provider_ref = "age-new.age-work-browser"
    provider_version = "1.0.0"
    resource_kind = ResourceKind.DESKTOP

    def __init__(
        self,
        broker: BrowserCommandBroker,
        *,
        allowed_origins: tuple[str, ...],
        clock: Callable[[], datetime] | None = None,
        max_observation_age_seconds: float = 15.0,
    ) -> None:
        if not isinstance(broker, BrowserCommandBroker):
            raise TypeError("broker must be BrowserCommandBroker")
        if not allowed_origins:
            raise ValueError("at least one allowed origin is required")
        if not math.isfinite(max_observation_age_seconds) or max_observation_age_seconds <= 0:
            raise ValueError("max_observation_age_seconds must be finite and positive")
        self._broker = broker
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_observation_age = max_observation_age_seconds
        self._allowed_origins = frozenset(BrowserOrigin(value).value for value in allowed_origins)
        canonical = json.dumps(
            {"allowed_origins": sorted(self._allowed_origins), "tool": _TOOL_NAME},
            sort_keys=True, separators=(",", ":"),
        )
        self.provider_config_digest = sha256(canonical.encode("utf-8")).hexdigest()

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register_provider(self)
        registry.register_tool(ToolRegistration(
            definition=ToolDefinition.from_schema(
                _TOOL_NAME,
                {
                    "type": "object",
                    "properties": {
                        "tab_id": {"type": "string", "minLength": 12, "maxLength": 24},
                        "browser_session_id": {"type": "string", "minLength": 32, "maxLength": 32},
                        "target_ref": {"type": "string", "minLength": 6, "maxLength": 32},
                    },
                    "required": ["tab_id", "browser_session_id", "target_ref"],
                    "additionalProperties": False,
                },
                "Click one current, non-sensitive action slot in the user's explicitly attached Age Work tab.",
            ),
            version=self.provider_version,
            provider_ref=self.provider_ref,
            provider_version=self.provider_version,
            provider_config_digest=self.provider_config_digest,
            capability="browser.click",
            action="browser.click",
            resource_kind=ResourceKind.DESKTOP,
            requires_approval=True,
            result_retention_class="standard",
            side_effect=True,
            resource_scope_required=True,
            idempotency_required=True,
            max_argument_bytes=512,
            max_result_bytes=4096,
            timeout_seconds=25,
        ))

    def resource_id(self, arguments: Mapping[str, object]) -> ResourceId:
        tab_id = arguments.get("tab_id")
        if not isinstance(tab_id, str) or not _TAB_ID.fullmatch(tab_id):
            raise ValueError("tab_id must be a chrome-tab numeric identifier")
        return CHROMIUM_BROWSER_RESOURCE_ID

    def execute(
        self,
        invocation,
        *,
        before_side_effect: Callable[[], None],
        side_effect_guard: Callable[[], AbstractContextManager[object]],
    ) -> dict[str, object]:
        if invocation.tool_name != _TOOL_NAME:
            raise ToolExecutionNotDispatched("unsupported_age_work_browser_tool")
        arguments = dict(invocation.arguments)
        try:
            session_id = BrowserSessionId(arguments["browser_session_id"])
            tab_id = arguments["tab_id"]
            target_ref = arguments["target_ref"]
            resource_id = self.resource_id(arguments)
        except (KeyError, TypeError, ValueError):
            raise ToolExecutionNotDispatched("invalid_age_work_browser_arguments") from None
        if not isinstance(target_ref, str) or not _SLOT_REF.fullmatch(target_ref):
            raise ToolExecutionNotDispatched("invalid_browser_target_ref")
        if (
            invocation.task_lease_id is None
            or invocation.task_fencing_token is None
            or invocation.resource_lease_id is None
            or invocation.resource_fencing_token is None
            or not invocation.policy_decision_id
            or not invocation.idempotency_key
            or not invocation.approval_reference
            or not invocation.observation_id
            or invocation.observation_version is None
            or invocation.observed_at is None
            or not invocation.tab_id
            or not invocation.origin
            or not invocation.execution_session_id
        ):
            raise ToolExecutionNotDispatched("missing_task_policy_or_lease_provenance")
        if not isinstance(tab_id, str) or tab_id != invocation.tab_id:
            raise ToolExecutionNotDispatched("browser_tab_scope_mismatch")
        if invocation.resource_id != str(resource_id):
            raise ToolExecutionNotDispatched("browser_resource_scope_mismatch")
        if invocation.origin not in self._allowed_origins:
            raise ToolExecutionNotDispatched("browser_origin_not_allowed")

        accepted = self._broker.latest_for_tab(invocation.tab_id, str(session_id))
        if accepted is None:
            raise ToolExecutionNotDispatched("browser_observation_unavailable")
        if self._broker.latest_for_tab_any(invocation.tab_id) is not accepted:
            raise ToolExecutionNotDispatched("browser_observation_not_latest_for_tab")
        observation = accepted.observation
        now = self._clock()
        if (
            accepted.event_id != invocation.observation_id
            or observation.revision != invocation.observation_version
            or str(observation.tab_id) != invocation.tab_id
            or str(observation.browser_session_id) != str(session_id)
            or observation.origin.value != invocation.origin
            or observation.context_id is None
            or accepted.observation_source_id is None
            or not self._broker.is_attached(
                accepted.observation_source_id, str(observation.tab_id),
                str(observation.browser_session_id), str(observation.context_id),
            )
        ):
            raise ToolExecutionNotDispatched("browser_observation_scope_or_context_mismatch")
        age = (now - observation.observed_at).total_seconds()
        if age < -1 or age > self._max_observation_age:
            raise ToolExecutionNotDispatched("browser_observation_stale")
        target = next((slot for slot in observation.slots if slot.slot_ref == target_ref), None)
        if (
            target is None or target.kind is not BrowserSlotKind.ACTION
            or target.role != "button" or target.sensitive
        ):
            raise ToolExecutionNotDispatched("browser_target_not_actionable")

        try:
            request = BrowserActionRequest(
                operation_id=invocation.operation_id,
                observation_id=accepted.event_id,
                action_id=BrowserActionId.new(),
                browser_session_id=session_id,
                tab_id=TabId(invocation.tab_id),
                page_id=PageId(str(observation.page_id)),
                origin=observation.origin,
                expected_revision=observation.revision,
                expected_snapshot_hash=observation.snapshot_hash,
                task_id=TaskId(invocation.task_id),
                agent_id=AgentId(invocation.agent_id),
                execution_session_id=ExecutionSessionId(invocation.execution_session_id),
                task_lease_id=invocation.task_lease_id,
                task_fencing_token=invocation.task_fencing_token,
                resource_id=resource_id,
                resource_lease_id=invocation.resource_lease_id,
                resource_fencing_token=invocation.resource_fencing_token,
                policy_decision_id=PolicyDecisionId(invocation.policy_decision_id),
                action_kind=BrowserActionKind.CLICK,
                target_ref=target_ref,
                arguments={},
                idempotency_key=invocation.idempotency_key,
                deadline=invocation.deadline_at,
                risk_level=BrowserRiskLevel.HIGH,
                confirmation_ref=invocation.approval_reference,
            )
        except (TypeError, ValueError):
            raise ToolExecutionNotDispatched("invalid_browser_action_request") from None

        def authorize_dispatch() -> None:
            with side_effect_guard():
                before_side_effect()

        try:
            self._broker.enqueue(request, accepted, authorize_dispatch)
            command_result = self._broker.wait_for_result(
                str(request.operation_id), cancellation_check=invocation.is_cancelled,
            )
        except BrowserCommandNotDispatched as error:
            raise ToolExecutionNotDispatched(error.error_code) from None
        except BrowserCommandOutcomeUnknown as error:
            raise ToolExecutionOutcomeUnknown(error.error_code) from None

        # Revalidate Task and resource fences before accepting returned evidence.
        with side_effect_guard():
            before_side_effect()

        if command_result.observation_event_id is None:
            raise RuntimeError("browser_action_result_missing_observation")
        resulting = self._broker.observation_for_event(command_result.observation_event_id)
        if resulting is None or not self._verify_effect(accepted, resulting, target_ref):
            raise RuntimeError("browser_action_post_observation_not_verified")

        result = BrowserActionResult(
            operation_id=invocation.operation_id,
            action_id=request.action_id,
            status=BrowserActionStatus.SUCCEEDED,
            completed_at=self._clock(),
            expected_revision=observation.revision,
            resulting_revision=resulting.observation.revision,
            resulting_snapshot_hash=resulting.observation.snapshot_hash,
            evidence_ref=f"event:{resulting.event_id}",
            verified=True,
        )
        return {
            "operation_id": str(result.operation_id),
            "action_id": str(result.action_id),
            "status": result.status.value,
            "expected_revision": result.expected_revision,
            "resulting_revision": result.resulting_revision,
            "resulting_snapshot_hash": result.resulting_snapshot_hash,
            "evidence_ref": result.evidence_ref,
            "verified": result.verified,
        }

    @staticmethod
    def _verify_effect(before: AcceptedBrowserObservation, after: AcceptedBrowserObservation, target_ref: str) -> bool:
        old, new = before.observation, after.observation
        if (
            after.observation_source_id != before.observation_source_id
            or new.context_id != old.context_id
            or new.tab_id != old.tab_id
            or new.browser_session_id != old.browser_session_id
            or new.page_id != old.page_id
            or new.origin != old.origin
            or new.sequence <= old.sequence
            or new.revision <= old.revision
            or new.snapshot_hash == old.snapshot_hash
        ):
            return False
        old_slots = {slot.slot_ref: slot for slot in old.slots}
        new_slots = {slot.slot_ref: slot for slot in new.slots}
        if old_slots.get(target_ref) != new_slots.get(target_ref):
            return True
        output_refs = {
            slot.slot_ref for slot in (*old.slots, *new.slots)
            if slot.kind is BrowserSlotKind.OUTPUT
        }
        return any(old_slots.get(ref) != new_slots.get(ref) for ref in output_refs)
