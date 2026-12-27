"""Policy-bound adapter from one discovered MCP tool to Age New ToolExecutor."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Callable, ContextManager, Mapping

from age_new.domain.ids import ResourceId
from age_new.domain.resource_leases import ResourceKind
from age_new.mcp_client_runtime import MCPClientProtocolError, MCPClientRuntime, MCPDiscoveredTool
from age_new.model_registry import ToolDefinition
from age_new.tool_executor import ToolInvocation
from age_new.tool_registry import ToolRegistration


class MCPToolPolicyError(ValueError):
    """The local policy for an MCP tool is incomplete or invalid."""


class MCPToolSchemaChanged(RuntimeError):
    """The discovered MCP tool no longer matches its pinned registry binding."""


class MCPToolReportedError(RuntimeError):
    """The MCP server returned isError=true for a tool call."""


@dataclass(frozen=True, slots=True)
class MCPToolPolicy:
    """Locally authored execution policy; remote annotations never populate it."""

    policy_ref: str
    capability: str
    action: str
    side_effect: bool = False
    requires_approval: bool = False
    resource_scope_required: bool = False
    resource_kind: ResourceKind | None = None
    resource_identity_pointers: tuple[str, ...] = ()
    idempotency_required: bool = False
    result_retention_class: str = "standard"
    tool_version: str = "1.0.0"
    max_argument_bytes: int = 262_144
    max_result_bytes: int = 1_048_576
    timeout_seconds: float = 15.0

    def __post_init__(self) -> None:
        for name, value in (
            ("policy_ref", self.policy_ref),
            ("capability", self.capability),
            ("action", self.action),
            ("tool_version", self.tool_version),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise MCPToolPolicyError(f"{name} must be non-empty text of at most 128 characters")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.policy_ref):
            raise MCPToolPolicyError("policy_ref must be a canonical local policy identifier")
        for name, value in (
            ("side_effect", self.side_effect),
            ("requires_approval", self.requires_approval),
            ("resource_scope_required", self.resource_scope_required),
            ("idempotency_required", self.idempotency_required),
        ):
            if not isinstance(value, bool):
                raise MCPToolPolicyError(f"{name} must be bool")
        if self.resource_kind is not None and not isinstance(self.resource_kind, ResourceKind):
            raise MCPToolPolicyError("resource_kind must be ResourceKind or None")
        pointers = tuple(self.resource_identity_pointers)
        if len(pointers) > 8 or any(
            not isinstance(pointer, str)
            or not pointer.startswith("/")
            or len(pointer) > 512
            for pointer in pointers
        ):
            raise MCPToolPolicyError("resource identity pointers must be 1-512 character JSON Pointers")
        if len(pointers) != len(set(pointers)):
            raise MCPToolPolicyError("resource identity pointers must be unique")
        if any(re.search(r"~(?![01])", token) for pointer in pointers for token in pointer.split("/")):
            raise MCPToolPolicyError("resource identity JSON Pointers contain invalid escape sequences")
        object.__setattr__(self, "resource_identity_pointers", pointers)
        if self.resource_scope_required:
            if self.resource_kind is None or not pointers:
                raise MCPToolPolicyError("resource-scoped MCP tools require ResourceKind and identity pointers")
        elif self.resource_kind is not None or pointers:
            raise MCPToolPolicyError("unscoped MCP tools cannot declare resource kind or identity pointers")
        if self.side_effect and not self.resource_scope_required:
            raise MCPToolPolicyError("side-effecting MCP tools require an exact resource scope")
        if self.side_effect and not self.idempotency_required:
            raise MCPToolPolicyError("side-effecting MCP tools require idempotency")
        if not isinstance(self.result_retention_class, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,63}", self.result_retention_class,
        ):
            raise MCPToolPolicyError("result_retention_class must be a canonical identifier")
        if isinstance(self.max_argument_bytes, bool) or not isinstance(self.max_argument_bytes, int) or not 1 <= self.max_argument_bytes <= 1_048_576:
            raise MCPToolPolicyError("max_argument_bytes must be between 1 and 1 MiB")
        if isinstance(self.max_result_bytes, bool) or not isinstance(self.max_result_bytes, int) or not 1 <= self.max_result_bytes <= 1_048_576:
            raise MCPToolPolicyError("max_result_bytes must be between 1 and 1 MiB")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not 0.1 <= float(self.timeout_seconds) <= 30.0
        ):
            raise MCPToolPolicyError("MCP tool timeout must be between 0.1 and 30 seconds")


@dataclass(frozen=True, slots=True)
class MCPToolBinding:
    definition: ToolDefinition
    registration: ToolRegistration
    provider: MCPToolProvider


def _thaw_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _thaw_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw_json(item) for item in value]
    return value


def _canonical_json(value: object) -> str:
    return json.dumps(
        _thaw_json(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _normalize_closed_schema(schema: Mapping[str, object]) -> dict:
    """Close every object while preserving declared optional properties and constraints."""
    def walk(node: object, depth: int = 0) -> object:
        if depth > 64:
            raise MCPToolPolicyError("MCP input schema exceeds maximum nesting depth")
        if isinstance(node, Mapping):
            if "x-mcp-header" in node:
                raise MCPToolPolicyError(
                    "MCP header-parameter annotations require a separate explicit transport policy"
                )
            result = {str(key): walk(value, depth + 1) for key, value in node.items()}
            node_type = node.get("type")
            is_object = (
                node_type == "object"
                or (isinstance(node_type, list) and "object" in node_type)
                or "properties" in node
            )
            if is_object:
                properties = node.get("properties", {})
                if not isinstance(properties, Mapping):
                    raise MCPToolPolicyError("MCP object schema properties must be an object")
                additional = node.get("additionalProperties")
                if additional is not None and additional is not False:
                    raise MCPToolPolicyError(
                        "MCP schemas with explicit additionalProperties are not accepted"
                    )
                required = node.get("required", [])
                if (
                    not isinstance(required, list)
                    or any(not isinstance(item, str) for item in required)
                    or len(required) != len(set(required))
                    or not set(required).issubset(properties)
                ):
                    raise MCPToolPolicyError("MCP schema required fields must be declared properties")
                result["type"] = "object" if node_type is None else node_type
                result["properties"] = {
                    str(key): walk(value, depth + 1)
                    for key, value in properties.items()
                }
                result["required"] = list(required)
                result["additionalProperties"] = False
            return result
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        return node

    normalized = walk(schema)
    if not isinstance(normalized, dict) or normalized.get("type") != "object":
        raise MCPToolPolicyError("MCP tool input schema must have an object root")
    return normalized


def _json_pointer_value(root: Mapping[str, object], pointer: str) -> object:
    current: object = root
    for raw_token in pointer[1:].split("/"):
        if re.search(r"~(?![01])", raw_token):
            raise MCPToolPolicyError("resource identity JSON Pointer has an invalid escape")
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, Mapping):
            if token not in current:
                raise MCPToolPolicyError("resource identity JSON Pointer is absent from tool arguments")
            current = current[token]
        elif isinstance(current, (tuple, list)) and token.isdigit():
            index = int(token)
            if index >= len(current):
                raise MCPToolPolicyError("resource identity JSON Pointer index is out of range")
            current = current[index]
        else:
            raise MCPToolPolicyError("resource identity JSON Pointer does not resolve")
    if current is None or current == "":
        raise MCPToolPolicyError("resource identity values cannot be null or empty")
    return current


class MCPToolProvider:
    """One MCP server tool exposed as one version-pinned Age New provider."""

    def __init__(
        self,
        runtime: MCPClientRuntime,
        discovered_tool: MCPDiscoveredTool,
        policy: MCPToolPolicy,
        *,
        server_id: str,
        auth_context_ref: str,
        definition_name: str,
        provider_ref: str,
        provider_version: str,
        provider_config_digest: str,
        server_config_digest: str | None = None,
    ) -> None:
        self.runtime = runtime
        self.discovered_tool = discovered_tool
        self.policy = policy
        self.server_id = server_id
        self.auth_context_ref = auth_context_ref
        self.definition_name = definition_name
        self.tool_name = discovered_tool.name
        self.provider_ref = provider_ref
        self.provider_version = provider_version
        self.provider_config_digest = provider_config_digest
        self.server_config_digest = server_config_digest
        self.resource_kind = policy.resource_kind

    def _require_pinned_discovery(self) -> None:
        current = self.runtime.get_discovered_tool(self.tool_name)
        if (
            current is None
            or current.name != self.discovered_tool.name
            or current.title != self.discovered_tool.title
            or current.description != self.discovered_tool.description
            or current.input_schema_json != self.discovered_tool.input_schema_json
            or current.output_schema_json != self.discovered_tool.output_schema_json
        ):
            raise MCPToolSchemaChanged("MCP tool discovery changed; rebuild the ToolRegistry snapshot")

    def resource_id(self, arguments: Mapping[str, object]) -> ResourceId | None:
        self._require_pinned_discovery()
        if not self.policy.resource_scope_required:
            return None
        identities = [
            {"pointer": pointer, "value": _thaw_json(_json_pointer_value(arguments, pointer))}
            for pointer in self.policy.resource_identity_pointers
        ]
        material = _canonical_json({
            "server_id": self.server_id,
            "auth_context_ref": self.auth_context_ref,
            "tool_name": self.tool_name,
            "identities": identities,
        })
        return ResourceId("mcp-" + hashlib.sha256(material.encode("utf-8")).hexdigest())

    def execute(
        self,
        invocation: object,
        *,
        before_side_effect: Callable[[], None],
        side_effect_guard: Callable[[], ContextManager[None]],
    ) -> object:
        if not isinstance(invocation, ToolInvocation):
            raise TypeError("invocation must be ToolInvocation")
        if (
            invocation.tool_name != self.definition_name
            or invocation.tool_version != self.policy.tool_version
            or invocation.provider_ref != self.provider_ref
            or invocation.provider_version != self.provider_version
        ):
            raise ValueError("MCP invocation identity does not match the pinned provider")
        arguments = _thaw_json(invocation.arguments)
        if not isinstance(arguments, dict):
            raise TypeError("MCP invocation arguments must be a JSON object")
        arguments_json = _canonical_json(arguments)
        if len(arguments_json.encode("utf-8")) > self.policy.max_argument_bytes:
            raise ValueError("MCP invocation arguments exceed the locally registered byte limit")
        if hashlib.sha256(arguments_json.encode("utf-8")).hexdigest() != invocation.arguments_sha256:
            raise ValueError("MCP invocation arguments digest does not match the validated payload")
        expected_resource = self.resource_id(invocation.arguments)
        expected_resource_ref = str(expected_resource) if expected_resource is not None else None
        if invocation.resource_id != expected_resource_ref:
            raise ValueError("MCP invocation resource identity does not match its validated arguments")
        if invocation.is_cancelled():
            raise InterruptedError("MCP tool execution was cancelled before dispatch")
        remaining = (invocation.deadline_at - datetime.now(timezone.utc)).total_seconds()
        timeout = min(float(self.policy.timeout_seconds), remaining)
        if timeout <= 0:
            raise TimeoutError("MCP tool execution deadline expired before dispatch")

        with side_effect_guard():
            before_side_effect()
            if invocation.is_cancelled():
                raise InterruptedError("MCP tool execution was cancelled before dispatch")
            result = self.runtime.call_tool(
                self.tool_name,
                arguments,
                timeout_seconds=timeout,
                cancellation_check=invocation.is_cancelled,
            )
        if getattr(result, "is_error", None) is True:
            raise MCPToolReportedError("MCP server reported a tool execution error")
        content_blocks = getattr(result, "content", None)
        if not isinstance(content_blocks, (list, tuple)):
            raise MCPClientProtocolError("MCP tool result content must be a list")
        content: list[dict] = []
        for block in content_blocks:
            dump = getattr(block, "model_dump", None)
            if not callable(dump):
                raise MCPClientProtocolError("MCP result content block is not a typed JSON object")
            item = dump(mode="json", exclude_none=True)
            if not isinstance(item, dict):
                raise MCPClientProtocolError("MCP result content block must serialize to an object")
            content.append(item)
        payload: dict[str, object] = {"content": content}
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            if not isinstance(structured, Mapping):
                raise MCPClientProtocolError("MCP structured content must be a JSON object")
            payload["structured_content"] = _thaw_json(structured)
        return payload


def build_mcp_tool_binding(
    runtime: MCPClientRuntime,
    discovered_tool: MCPDiscoveredTool,
    policy: MCPToolPolicy,
    *,
    server_id: str,
    auth_context_ref: str,
    server_config_digest: str | None = None,
) -> MCPToolBinding:
    """Create one provider/definition/registration using only local policy authority."""
    if not isinstance(runtime, MCPClientRuntime):
        raise TypeError("runtime must be MCPClientRuntime")
    if not isinstance(discovered_tool, MCPDiscoveredTool):
        raise TypeError("discovered_tool must be MCPDiscoveredTool")
    if not isinstance(policy, MCPToolPolicy):
        raise TypeError("policy must be MCPToolPolicy")
    for name, value, pattern in (
        ("server_id", server_id, r"[a-z][a-z0-9_-]{0,31}"),
        ("auth_context_ref", auth_context_ref, r"[a-z][a-z0-9_-]{0,63}"),
    ):
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise MCPToolPolicyError(f"{name} must be a canonical non-secret identifier")
    if runtime.get_discovered_tool(discovered_tool.name) != discovered_tool:
        raise MCPToolSchemaChanged("MCP tool must come from the runtime's current discovery snapshot")
    if server_config_digest is not None and not re.fullmatch(r"[0-9a-f]{64}", server_config_digest):
        raise MCPToolPolicyError("server_config_digest must be a SHA-256 digest when supplied")

    normalized_schema = _normalize_closed_schema(discovered_tool.input_schema)
    description = (discovered_tool.description or discovered_tool.title or discovered_tool.name)[:1024]
    server_info = runtime.server_info or {}
    raw_server_version = server_info.get("version") if isinstance(server_info, Mapping) else None
    provider_version = (
        raw_server_version
        if isinstance(raw_server_version, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", raw_server_version)
        else "unreported"
    )
    policy_manifest = {
        "policy_ref": policy.policy_ref,
        "capability": policy.capability,
        "action": policy.action,
        "side_effect": policy.side_effect,
        "requires_approval": policy.requires_approval,
        "resource_scope_required": policy.resource_scope_required,
        "resource_kind": policy.resource_kind.value if policy.resource_kind else None,
        "resource_identity_pointers": list(policy.resource_identity_pointers),
        "idempotency_required": policy.idempotency_required,
        "result_retention_class": policy.result_retention_class,
        "tool_version": policy.tool_version,
        "max_argument_bytes": policy.max_argument_bytes,
        "max_result_bytes": policy.max_result_bytes,
        "timeout_seconds": float(policy.timeout_seconds),
    }
    schema_digest = hashlib.sha256(
        discovered_tool.input_schema_json.encode("utf-8")
    ).hexdigest()
    config = {
        "server_id": server_id,
        "auth_context_ref": auth_context_ref,
        "server_config_digest": server_config_digest,
        "server_info": server_info,
        "server_protocol_version": runtime.protocol_version,
        "tool_name": discovered_tool.name,
        "tool_title": discovered_tool.title,
        "tool_description": discovered_tool.description,
        "input_schema_sha256": schema_digest,
        "output_schema_sha256": (
            hashlib.sha256(discovered_tool.output_schema_json.encode("utf-8")).hexdigest()
            if discovered_tool.output_schema_json is not None else None
        ),
        "policy": policy_manifest,
    }
    config_json = _canonical_json(config)
    provider_config_digest = hashlib.sha256(config_json.encode("utf-8")).hexdigest()
    provider_ref = f"mcp:{server_id}:{auth_context_ref}:{provider_config_digest[:16]}"
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", discovered_tool.name).strip("_-") or "tool"
    suffix = "_" + provider_config_digest[:8]
    prefix = f"mcp_{server_id}_{slug}"[: 64 - len(suffix)].rstrip("_-")
    definition_name = prefix + suffix
    definition = ToolDefinition.from_schema(definition_name, normalized_schema, description)
    provider = MCPToolProvider(
        runtime,
        discovered_tool,
        policy,
        server_id=server_id,
        auth_context_ref=auth_context_ref,
        definition_name=definition_name,
        provider_ref=provider_ref,
        provider_version=provider_version,
        provider_config_digest=provider_config_digest,
        server_config_digest=server_config_digest,
    )
    registration = ToolRegistration(
        definition=definition,
        version=policy.tool_version,
        provider_ref=provider_ref,
        provider_version=provider_version,
        provider_config_digest=provider_config_digest,
        capability=policy.capability,
        action=policy.action,
        resource_kind=policy.resource_kind,
        requires_approval=policy.requires_approval,
        result_retention_class=policy.result_retention_class,
        side_effect=policy.side_effect,
        resource_scope_required=policy.resource_scope_required,
        idempotency_required=policy.idempotency_required,
        max_argument_bytes=policy.max_argument_bytes,
        max_result_bytes=policy.max_result_bytes,
        timeout_seconds=float(policy.timeout_seconds),
    )
    return MCPToolBinding(definition, registration, provider)
