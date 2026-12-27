"""Version-pinned tool catalog and strict argument validation.

The registry is frozen into an immutable snapshot before inference. Tool declarations
never grant policy authority; execution authorization remains in PolicyRuntime.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import re
from threading import RLock
from typing import Callable, ContextManager, Mapping, Protocol

from age_new.domain.ids import ResourceId
from age_new.domain.resource_leases import ResourceKind
from age_new.model_registry import ToolCallProposal, ToolDefinition


class ToolRegistryError(RuntimeError):
    pass


class DuplicateToolError(ToolRegistryError):
    pass


class UnknownToolError(ToolRegistryError):
    pass


class ToolSchemaValidatorUnavailable(ToolRegistryError):
    pass


class ToolSchemaError(ToolRegistryError):
    pass


class ToolArgumentValidationError(ToolRegistryError):
    def __init__(self, instance_path: tuple[str | int, ...]) -> None:
        self.instance_path = instance_path
        super().__init__("tool arguments do not match the registered schema")


class ToolProvider(Protocol):
    """Trusted, startup-registered adapter identity and guarded invocation contract."""

    provider_ref: str
    provider_version: str
    provider_config_digest: str
    resource_kind: ResourceKind | None

    def resource_id(self, arguments: Mapping[str, object]) -> ResourceId | None:
        """Return the exact resource identity affected by validated arguments."""
        ...

    def execute(
        self,
        invocation: object,
        *,
        before_side_effect: Callable[[], None],
        side_effect_guard: Callable[[], ContextManager[None]],
    ) -> object:
        """Execute only through the supplied policy and durable-lease boundary."""
        ...


@dataclass(frozen=True, slots=True)
class ToolRegistration:
    definition: ToolDefinition
    version: str
    provider_ref: str
    provider_version: str
    provider_config_digest: str
    capability: str
    action: str
    resource_kind: ResourceKind | None
    requires_approval: bool
    result_retention_class: str
    side_effect: bool
    resource_scope_required: bool
    idempotency_required: bool
    max_argument_bytes: int
    max_result_bytes: int
    timeout_seconds: float

    def __post_init__(self) -> None:
        if not isinstance(self.definition, ToolDefinition):
            raise TypeError("definition must be ToolDefinition")
        if not isinstance(self.version, str) or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", self.version):
            raise ValueError("tool version must use numeric major.minor.patch form")
        for name, value in (
            ("provider_ref", self.provider_ref),
            ("provider_version", self.provider_version),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValueError(f"{name} must be a non-empty string of at most 128 characters")
        if not isinstance(self.provider_config_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", self.provider_config_digest,
        ):
            raise ValueError("provider_config_digest must be a SHA-256 hex digest")
        for name, value in (("capability", self.capability), ("action", self.action)):
            if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", value):
                raise ValueError(f"{name} must use the canonical lowercase identifier form")
        if self.resource_kind is not None and not isinstance(self.resource_kind, ResourceKind):
            raise TypeError("resource_kind must be ResourceKind or None")
        if self.resource_scope_required and self.resource_kind is None:
            raise ValueError("resource-scoped tools must declare an exact ResourceKind")
        if not isinstance(self.result_retention_class, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,63}", self.result_retention_class,
        ):
            raise ValueError("result_retention_class must use a canonical retention identifier")
        for name, value in (
            ("requires_approval", self.requires_approval),
            ("side_effect", self.side_effect),
            ("resource_scope_required", self.resource_scope_required),
            ("idempotency_required", self.idempotency_required),
        ):
            if not isinstance(value, bool):
                raise TypeError(f"{name} must be bool")
        if self.side_effect and not self.resource_scope_required:
            raise ValueError("side-effecting tools must require an exact resource scope")
        if self.side_effect and self.resource_kind is None:
            raise ValueError("side-effecting tools must declare an exact ResourceKind")
        if self.side_effect and not self.idempotency_required:
            raise ValueError("side-effecting tools must require an idempotency key")
        for name, value, maximum in (
            ("max_argument_bytes", self.max_argument_bytes, 1_048_576),
            ("max_result_bytes", self.max_result_bytes, 10_485_760),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError(f"{name} must be between 1 and {maximum} bytes")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or not 0 < self.timeout_seconds <= 300
        ):
            raise ValueError("timeout_seconds must be finite and between 0 and 300")
        if len(self.definition.parameters_json.encode("utf-8")) > 65_536:
            raise ValueError("tool schema exceeds 64 KiB")


@dataclass(frozen=True, slots=True)
class ToolRegistrySnapshot:
    registrations: tuple[ToolRegistration, ...]
    revision_digest: str
    _provider_bindings: tuple[tuple[str, ToolProvider], ...] = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        registrations = tuple(self.registrations)
        bindings = tuple(self._provider_bindings)
        names = [item.definition.name for item in registrations]
        providers = [name for name, _ in bindings]
        if len(names) != len(set(names)):
            raise ValueError("snapshot contains duplicate tool names")
        if len(providers) != len(set(providers)):
            raise ValueError("snapshot contains duplicate provider references")
        for provider_ref, provider in bindings:
            if (
                provider.provider_ref != provider_ref
                or not isinstance(provider.provider_version, str)
                or not provider.provider_version
                or not isinstance(provider.provider_config_digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", provider.provider_config_digest)
            ):
                raise ValueError("snapshot provider identity/version/configuration changed after registration")
        if not re.fullmatch(r"[0-9a-f]{64}", self.revision_digest):
            raise ValueError("revision_digest must be a SHA-256 hex digest")
        object.__setattr__(self, "registrations", registrations)
        object.__setattr__(self, "_provider_bindings", bindings)

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(item.definition for item in self.registrations)

    def resolve_tool(self, name: str) -> ToolRegistration:
        for registration in self.registrations:
            if registration.definition.name == name:
                return registration
        raise UnknownToolError("tool is not present in the pinned registry snapshot")

    def resolve_provider(self, provider_ref: str) -> ToolProvider:
        for registered_ref, provider in self._provider_bindings:
            if registered_ref == provider_ref:
                return provider
        raise ToolRegistryError("tool provider is not present in the pinned registry snapshot")

    def resolve_tool_provider(self, tool_name: str) -> ToolProvider:
        registration = self.resolve_tool(tool_name)
        provider = self.resolve_provider(registration.provider_ref)
        if (
            provider.provider_version != registration.provider_version
            or provider.provider_config_digest != registration.provider_config_digest
        ):
            raise ToolRegistryError("pinned tool provider version/configuration no longer matches its registration")
        return provider

    def validate_arguments(self, proposal: ToolCallProposal) -> dict:
        if not isinstance(proposal, ToolCallProposal):
            raise TypeError("proposal must be ToolCallProposal")
        registration = self.resolve_tool(proposal.name)
        encoded = proposal.arguments_json.encode("utf-8")
        if len(encoded) > registration.max_argument_bytes:
            raise ToolArgumentValidationError(())
        try:
            arguments = json.loads(
                proposal.arguments_json,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite_number,
            )
        except (json.JSONDecodeError, ValueError):
            raise ToolArgumentValidationError(()) from None
        validator_type = _jsonschema_validator()
        validator = validator_type(registration.definition.schema(), format_checker=_format_checker())
        error = next(iter(validator.iter_errors(arguments)), None)
        if error is not None:
            path = tuple(item if isinstance(item, (str, int)) else str(item) for item in error.absolute_path)
            raise ToolArgumentValidationError(path) from None
        return arguments

    def canonical_arguments_json(self, proposal: ToolCallProposal) -> str:
        arguments = self.validate_arguments(proposal)
        return json.dumps(
            arguments, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        )

    def arguments_sha256(self, proposal: ToolCallProposal) -> str:
        canonical = self.canonical_arguments_json(proposal).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def resource_id_for(self, proposal: ToolCallProposal) -> ResourceId | None:
        registration = self.resolve_tool(proposal.name)
        if not registration.resource_scope_required:
            return None
        arguments = self.validate_arguments(proposal)
        provider = self.resolve_tool_provider(proposal.name)
        resource_id = provider.resource_id(arguments)
        if not isinstance(resource_id, ResourceId):
            raise ToolRegistryError("resource-scoped tool provider did not return a ResourceId")
        return resource_id


class ToolRegistry:
    """Startup-configured, version-pinned catalog; freeze() produces an inference snapshot."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._providers: dict[str, ToolProvider] = {}
        self._registrations: dict[str, ToolRegistration] = {}
        self._snapshot: ToolRegistrySnapshot | None = None

    def register_provider(self, provider: ToolProvider) -> None:
        with self._lock:
            self._ensure_mutable()
            provider_ref = getattr(provider, "provider_ref", None)
            provider_version = getattr(provider, "provider_version", None)
            if not isinstance(provider_ref, str) or not provider_ref.strip():
                raise ValueError("tool provider must expose a non-empty provider_ref")
            if not isinstance(provider_version, str) or not provider_version.strip():
                raise ValueError("tool provider must expose a non-empty provider_version")
            provider_config_digest = getattr(provider, "provider_config_digest", None)
            if not isinstance(provider_config_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", provider_config_digest):
                raise ValueError("tool provider must expose a SHA-256 provider_config_digest")
            resource_kind = getattr(provider, "resource_kind", None)
            if resource_kind is not None and not isinstance(resource_kind, ResourceKind):
                raise TypeError("tool provider resource_kind must be ResourceKind or None")
            if not callable(getattr(provider, "resource_id", None)):
                raise TypeError("tool provider must expose resource_id(arguments)")
            if not callable(getattr(provider, "execute", None)):
                raise TypeError("tool provider must expose an execute method")
            if provider_ref in self._providers:
                raise DuplicateToolError("tool provider is already registered")
            self._providers[provider_ref] = provider

    def register_tool(self, registration: ToolRegistration) -> None:
        if not isinstance(registration, ToolRegistration):
            raise TypeError("registration must be ToolRegistration")
        with self._lock:
            self._ensure_mutable()
            if registration.definition.name in self._registrations:
                raise DuplicateToolError("tool name is already registered")
            provider = self._providers.get(registration.provider_ref)
            if provider is None:
                raise ToolRegistryError("tool provider must be registered before its tools")
            if (
                provider.provider_version != registration.provider_version
                or provider.provider_config_digest != registration.provider_config_digest
            ):
                raise ToolRegistryError("tool registration provider version/configuration does not match registered adapter")
            if registration.resource_scope_required and provider.resource_kind is not registration.resource_kind:
                raise ToolRegistryError("tool registration ResourceKind does not match provider adapter")
            _validate_schema(registration.definition)
            self._registrations[registration.definition.name] = registration

    def freeze(self) -> ToolRegistrySnapshot:
        with self._lock:
            if self._snapshot is not None:
                return self._snapshot
            registrations = tuple(
                self._registrations[name] for name in sorted(self._registrations)
            )
            providers = tuple(
                (name, self._providers[name]) for name in sorted(self._providers)
            )
            payload = [
                {
                    "name": item.definition.name,
                    "description": item.definition.description,
                    "parameters_json": item.definition.parameters_json,
                    "version": item.version,
                    "provider_ref": item.provider_ref,
                    "provider_version": item.provider_version,
                    "provider_config_digest": item.provider_config_digest,
                    "capability": item.capability,
                    "action": item.action,
                    "resource_kind": item.resource_kind.value if item.resource_kind is not None else None,
                    "requires_approval": item.requires_approval,
                    "result_retention_class": item.result_retention_class,
                    "side_effect": item.side_effect,
                    "resource_scope_required": item.resource_scope_required,
                    "idempotency_required": item.idempotency_required,
                    "max_argument_bytes": item.max_argument_bytes,
                    "max_result_bytes": item.max_result_bytes,
                    "timeout_seconds": item.timeout_seconds,
                }
                for item in registrations
            ]
            provider_manifest = [
                {
                    "provider_ref": name,
                    "provider_version": self._providers[name].provider_version,
                    "provider_config_digest": self._providers[name].provider_config_digest,
                }
                for name in sorted(self._providers)
            ]
            canonical = json.dumps(
                {"providers": provider_manifest, "tools": payload},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            )
            digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            self._snapshot = ToolRegistrySnapshot(registrations, digest, providers)
            return self._snapshot

    def _ensure_mutable(self) -> None:
        if self._snapshot is not None:
            raise ToolRegistryError("tool registry is frozen; create a new registry to change tool versions")


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_non_finite_number(value: str):
    raise ValueError("non-finite JSON numbers are not supported")


def _jsonschema_validator():
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        raise ToolSchemaValidatorUnavailable(
            "install the optional 'tools' extra to enable strict JSON Schema validation"
        ) from None
    return Draft202012Validator


def _format_checker():
    try:
        from jsonschema import FormatChecker
    except ImportError:
        raise ToolSchemaValidatorUnavailable(
            "install the optional 'tools' extra to enable strict JSON Schema validation"
        ) from None
    return FormatChecker()


def _validate_schema(definition: ToolDefinition) -> None:
    validator_type = _jsonschema_validator()
    schema = definition.schema()
    if schema.get("type") != "object":
        raise ToolSchemaError("tool schema must have an object root")
    def walk(node: object, depth: int = 0) -> None:
        if depth > 64:
            raise ToolSchemaError("tool schema exceeds maximum nesting depth")
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"$ref", "$dynamicRef", "$recursiveRef"}:
                    raise ToolSchemaError("tool schema references are disabled; inline schemas are required")
                if key in {"pattern", "patternProperties"}:
                    raise ToolSchemaError("regular-expression schema constraints are disabled")
                if key == "format" and (
                    not isinstance(value, str) or value not in _format_checker().checkers
                ):
                    raise ToolSchemaError("tool schema uses an unsupported format")
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)
    walk(schema)
    def strict_objects(node: object, depth: int = 0) -> None:
        if depth > 64:
            raise ToolSchemaError("tool schema exceeds maximum nesting depth")
        if isinstance(node, dict):
            properties = node.get("properties")
            node_type = node.get("type")
            if node_type == "object" or (isinstance(node_type, list) and "object" in node_type) or properties is not None:
                if not isinstance(properties, dict):
                    raise ToolSchemaError("object tool schemas must declare properties")
                if node.get("additionalProperties") is not False:
                    raise ToolSchemaError("object tool schemas must set additionalProperties=false")
                required = node.get("required", [])
                if (
                    not isinstance(required, list)
                    or any(not isinstance(item, str) for item in required)
                    or len(required) != len(set(required))
                    or not set(required).issubset(properties)
                ):
                    raise ToolSchemaError("required must contain unique names of declared object properties")
            for value in node.values():
                strict_objects(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                strict_objects(value, depth + 1)
    strict_objects(schema)
    try:
        validator_type.check_schema(schema)
    except Exception:
        raise ToolSchemaError("tool schema is not valid Draft 2020-12 JSON Schema") from None
