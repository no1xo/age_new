"""Typed model/provider registry and validated inference dispatch contracts."""
from __future__ import annotations

from dataclasses import dataclass
import json
from datetime import datetime, timezone
from enum import StrEnum
from typing import Iterator, Protocol

from jsonschema import Draft202012Validator, FormatChecker
import re

from .cancellation import CancellationToken, InferenceCancelled
from .circuit_breaker import ProviderCircuitBreaker

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class ModelCapability(StrEnum):
    TEXT_GENERATION = "text_generation"
    TOOL_CALLING = "tool_calling"
    STREAMING = "streaming"
    STRUCTURED_OUTPUT = "structured_output"
    VISION = "vision"
    AUDIO_INPUT = "audio_input"
    AUDIO_OUTPUT = "audio_output"
    VIDEO_INPUT = "video_input"
    EMBEDDINGS = "embeddings"
    RERANKING = "reranking"


class ModelModality(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"


class ModelStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ModelDescriptor:
    model_id: ModelId
    provider_ref: str
    provider_model_ref: str
    context_window_tokens: int
    max_output_tokens: int
    tokenizer_id: str
    capabilities: tuple[ModelCapability, ...]
    input_modalities: tuple[ModelModality, ...]
    output_modalities: tuple[ModelModality, ...]
    status: ModelStatus = ModelStatus.ACTIVE

    def __post_init__(self) -> None:
        if not isinstance(self.model_id, ModelId):
            raise TypeError("model_id must be ModelId")
        for name in ("provider_ref", "provider_model_ref", "tokenizer_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if isinstance(self.context_window_tokens, bool) or not isinstance(self.context_window_tokens, int) or self.context_window_tokens < 1:
            raise ValueError("context_window_tokens must be positive")
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int) or not 1 <= self.max_output_tokens < self.context_window_tokens:
            raise ValueError("max_output_tokens must be positive and smaller than the context window")
        capabilities = tuple(self.capabilities)
        inputs = tuple(self.input_modalities)
        outputs = tuple(self.output_modalities)
        if not capabilities or any(not isinstance(item, ModelCapability) for item in capabilities):
            raise ValueError("capabilities must contain typed values")
        if not inputs or any(not isinstance(item, ModelModality) for item in inputs):
            raise ValueError("input_modalities must contain typed values")
        if not outputs or any(not isinstance(item, ModelModality) for item in outputs):
            raise ValueError("output_modalities must contain typed values")
        if len(capabilities) != len(set(capabilities)) or len(inputs) != len(set(inputs)) or len(outputs) != len(set(outputs)):
            raise ValueError("model capabilities and modalities must be unique")
        if not isinstance(self.status, ModelStatus):
            raise TypeError("status must be ModelStatus")
        object.__setattr__(self, "capabilities", capabilities)
        object.__setattr__(self, "input_modalities", inputs)
        object.__setattr__(self, "output_modalities", outputs)


class ModelRegistry:
    """Exact typed model identity registry; provider model names are not global IDs."""

    def __init__(self) -> None:
        self._models: dict[ModelId, ModelDescriptor] = {}

    def register(self, descriptor: ModelDescriptor) -> None:
        if not isinstance(descriptor, ModelDescriptor):
            raise TypeError("descriptor must be ModelDescriptor")
        if descriptor.model_id in self._models:
            raise ValueError("model_id is already registered")
        self._models[descriptor.model_id] = descriptor

    def get(self, model_id: ModelId) -> ModelDescriptor:
        if not isinstance(model_id, ModelId):
            raise TypeError("model_id must be ModelId")
        try:
            return self._models[model_id]
        except KeyError as exc:
            raise LookupError(f"model {model_id} is not registered") from exc

    def list(
        self, *, provider_ref: str | None = None,
        required_capabilities: tuple[ModelCapability, ...] = (),
        include_inactive: bool = False,
    ) -> tuple[ModelDescriptor, ...]:
        if provider_ref is not None and (not isinstance(provider_ref, str) or not provider_ref.strip()):
            raise ValueError("provider_ref must be non-empty when supplied")
        required = tuple(required_capabilities)
        if any(not isinstance(item, ModelCapability) for item in required):
            raise TypeError("required_capabilities must contain ModelCapability values")
        if len(required) != len(set(required)):
            raise ValueError("required_capabilities must be unique")
        if not isinstance(include_inactive, bool):
            raise TypeError("include_inactive must be bool")
        matches = []
        for descriptor in self._models.values():
            if provider_ref is not None and descriptor.provider_ref != provider_ref:
                continue
            if not include_inactive and descriptor.status is not ModelStatus.ACTIVE:
                continue
            if not set(required).issubset(descriptor.capabilities):
                continue
            matches.append(descriptor)
        return tuple(sorted(matches, key=lambda item: item.model_id.value))


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Provider-neutral function schema; declarations never grant execution authority."""

    name: str
    parameters_json: str
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.name):
            raise ValueError("tool name must contain 1-64 safe characters")
        if not isinstance(self.description, str) or len(self.description) > 1024:
            raise ValueError("tool description must be a string of at most 1024 characters")
        if not isinstance(self.parameters_json, str):
            raise TypeError("parameters_json must be a JSON string")
        try:
            schema = json.loads(self.parameters_json)
        except json.JSONDecodeError:
            raise ValueError("tool parameters must be valid JSON") from None
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("tool parameters schema must be a JSON object schema")
        canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        object.__setattr__(self, "parameters_json", canonical)

    @classmethod
    def from_schema(cls, name: str, parameters: dict, description: str = "") -> "ToolDefinition":
        return cls(name, json.dumps(parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False), description)

    def schema(self) -> dict:
        return json.loads(self.parameters_json)



@dataclass(frozen=True, slots=True)
class StructuredOutputSpec:
    """Strict JSON Schema contract for a single structured model response."""

    name: str
    schema_json: str
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.name):
            raise ValueError("structured output name must contain 1-64 safe characters")
        if not isinstance(self.description, str) or len(self.description) > 1024:
            raise ValueError("structured output description must be at most 1024 characters")
        if not isinstance(self.schema_json, str) or len(self.schema_json.encode("utf-8")) > 65536:
            raise ValueError("structured output schema must be a JSON string of at most 65536 bytes")
        try:
            schema = json.loads(self.schema_json)
        except json.JSONDecodeError:
            raise ValueError("structured output schema must be valid JSON") from None
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("structured output schema root must be an object")
        self._validate_strict_schema_shape(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except Exception:
            raise ValueError("structured output schema is not a valid JSON Schema") from None
        canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        object.__setattr__(self, "schema_json", canonical)

    @classmethod
    def from_schema(cls, name: str, schema: dict, description: str = "") -> "StructuredOutputSpec":
        return cls(name, json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False), description)

    @staticmethod
    def _validate_strict_schema_shape(schema: dict) -> None:
        # Remote and dynamic references are deliberately excluded: validation
        # must never resolve schemas over the network.
        if any(key in schema for key in ("$ref", "$dynamicRef", "$recursiveRef")):
            raise ValueError("structured output schema references are not supported")
        allowed_keywords = {
            "type", "properties", "required", "additionalProperties", "items", "enum",
            "anyOf", "description", "format", "title", "minimum", "maximum",
            "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength",
            "maxLength", "pattern", "minItems", "maxItems", "uniqueItems",
            "minProperties", "maxProperties", "const",
        }
        if set(schema) - allowed_keywords:
            raise ValueError("structured output schema uses unsupported JSON Schema keywords")
        if schema.get("type") == "object":
            properties = schema.get("properties", {})
            required = schema.get("required", [])
            if (
                not isinstance(properties, dict)
                or not isinstance(required, list)
                or any(not isinstance(item, str) for item in required)
            ):
                raise ValueError("structured object properties and required must be valid")
            if schema.get("additionalProperties") is not False:
                raise ValueError("strict structured objects must set additionalProperties=false")
            if set(required) != set(properties) or len(required) != len(set(required)):
                raise ValueError("strict structured objects must require every declared property")
        mapping_keys = {"properties"}
        schema_keys = mapping_keys | {"items", "anyOf"}
        for key in schema_keys:
            child = schema.get(key)
            if key in mapping_keys and isinstance(child, dict):
                for value in child.values():
                    if isinstance(value, dict):
                        StructuredOutputSpec._validate_strict_schema_shape(value)
            elif isinstance(child, dict):
                StructuredOutputSpec._validate_strict_schema_shape(child)
            elif isinstance(child, list):
                for value in child:
                    if isinstance(value, dict):
                        StructuredOutputSpec._validate_strict_schema_shape(value)

    def schema(self) -> dict:
        return json.loads(self.schema_json)

    def validate_text(self, output_text: str) -> None:
        if not isinstance(output_text, str):
            raise ValueError("structured output must be text")
        try:
            value = json.loads(output_text)
        except json.JSONDecodeError:
            raise ValueError("provider did not return valid JSON structured output") from None
        validator = Draft202012Validator(self.schema(), format_checker=FormatChecker())
        if not validator.is_valid(value):
            raise ValueError("provider structured output does not satisfy the declared JSON Schema")


@dataclass(frozen=True, slots=True)
class ToolCallProposal:
    """Untrusted model proposal. It is data only and must never execute in a provider."""

    call_id: str
    name: str
    arguments_json: str

    def __post_init__(self) -> None:
        if not isinstance(self.call_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", self.call_id):
            raise ValueError("tool call id must contain 1-128 safe characters")
        if not isinstance(self.name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.name):
            raise ValueError("tool call name must contain 1-64 safe characters")
        if not isinstance(self.arguments_json, str):
            raise TypeError("tool call arguments must be a JSON string")
        try:
            arguments = json.loads(self.arguments_json)
        except json.JSONDecodeError:
            raise ValueError("tool call arguments must be valid JSON") from None
        if not isinstance(arguments, dict):
            raise ValueError("tool call arguments must decode to a JSON object")
        canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        object.__setattr__(self, "arguments_json", canonical)


@dataclass(frozen=True, slots=True)
class InferenceRequest:
    request_ref: str
    model_id: ModelId
    context: CompiledContext
    max_output_tokens: int
    required_capabilities: tuple[ModelCapability, ...] = (ModelCapability.TEXT_GENERATION,)
    deadline_at: datetime | None = None
    cancellation_token: CancellationToken | None = None
    tools: tuple[ToolDefinition, ...] = ()
    tool_choice: str = "auto"
    structured_output: StructuredOutputSpec | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", self.request_ref):
            raise ValueError("request_ref must contain 1-128 safe characters")
        if not isinstance(self.model_id, ModelId):
            raise TypeError("model_id must be ModelId")
        if not isinstance(self.context, CompiledContext):
            raise TypeError("context must be CompiledContext")
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int) or self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be positive")
        if self.context.reserved_output_tokens != self.max_output_tokens:
            raise ValueError("request output limit must match the context's reserved output tokens")
        required = tuple(self.required_capabilities)
        if not required or any(not isinstance(item, ModelCapability) for item in required):
            raise ValueError("required_capabilities must contain typed values")
        if len(required) != len(set(required)):
            raise ValueError("required_capabilities must be unique")
        object.__setattr__(self, "required_capabilities", required)
        tools = tuple(self.tools)
        if any(not isinstance(item, ToolDefinition) for item in tools):
            raise TypeError("tools must contain ToolDefinition values")
        if len({item.name for item in tools}) != len(tools):
            raise ValueError("tool names must be unique within an inference request")
        if tools and ModelCapability.TOOL_CALLING not in required:
            raise ValueError("tool declarations require the tool_calling capability")
        if self.tool_choice not in {"auto", "none", "required"}:
            raise ValueError("tool_choice must be auto, none or required")
        if self.tool_choice == "required" and not tools:
            raise ValueError("required tool choice needs at least one tool")
        object.__setattr__(self, "tools", tools)
        structured = self.structured_output
        if structured is not None and not isinstance(structured, StructuredOutputSpec):
            raise TypeError("structured_output must be StructuredOutputSpec or None")
        if structured is not None:
            if ModelCapability.STRUCTURED_OUTPUT not in required:
                raise ValueError("structured output requires the structured_output capability")
            if tools:
                raise ValueError("structured output and tool calling cannot be requested together")
            if ModelCapability.STREAMING in required:
                raise ValueError("structured output streaming is not supported by this contract")
        elif ModelCapability.STRUCTURED_OUTPUT in required:
            raise ValueError("structured_output capability requires a schema")
        if self.deadline_at is not None:
            if self.deadline_at.tzinfo is None or self.deadline_at.utcoffset() is None:
                raise ValueError("deadline_at must be timezone-aware")
            object.__setattr__(self, "deadline_at", self.deadline_at.astimezone(timezone.utc))
        if self.cancellation_token is not None and not isinstance(self.cancellation_token, CancellationToken):
            raise TypeError("cancellation_token must be CancellationToken or None")


@dataclass(frozen=True, slots=True)
class InferenceResponse:
    request_ref: str
    model_id: ModelId
    provider_request_ref: str
    output_text: str
    finish_reason: str
    usage: TokenUsageRecord
    received_at: datetime
    tool_calls: tuple[ToolCallProposal, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.request_ref, str) or not self.request_ref.strip():
            raise ValueError("request_ref must be non-empty")
        if not isinstance(self.model_id, ModelId):
            raise TypeError("model_id must be ModelId")
        for name in ("provider_request_ref", "finish_reason"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if not isinstance(self.output_text, str):
            raise TypeError("output_text must be str")
        tool_calls = tuple(self.tool_calls)
        if any(not isinstance(item, ToolCallProposal) for item in tool_calls):
            raise TypeError("tool_calls must contain ToolCallProposal values")
        if len({item.call_id for item in tool_calls}) != len(tool_calls):
            raise ValueError("provider tool call identifiers must be unique")
        if not self.output_text and not tool_calls:
            raise ValueError("inference response must contain text or at least one tool-call proposal")
        object.__setattr__(self, "tool_calls", tool_calls)
        if not isinstance(self.usage, TokenUsageRecord):
            raise TypeError("usage must be TokenUsageRecord")
        if self.usage.source is not TokenUsageSource.PROVIDER_REPORTED:
            raise ValueError("inference response must carry provider-reported usage")
        if self.received_at.tzinfo is None or self.received_at.utcoffset() is None:
            raise ValueError("received_at must be timezone-aware")
        object.__setattr__(self, "received_at", self.received_at.astimezone(timezone.utc))


class InferenceStreamEventType(StrEnum):
    TEXT_DELTA = "text_delta"
    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class InferenceStreamEvent:
    """One bounded text delta or the terminal provider-usage event."""

    request_ref: str
    model_id: ModelId
    event_type: InferenceStreamEventType
    received_at: datetime
    provider_request_ref: str | None = None
    text_delta: str = ""
    finish_reason: str | None = None
    usage: TokenUsageRecord | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request_ref, str) or not self.request_ref.strip():
            raise ValueError("request_ref must be non-empty")
        if not isinstance(self.model_id, ModelId):
            raise TypeError("model_id must be ModelId")
        if not isinstance(self.event_type, InferenceStreamEventType):
            raise TypeError("event_type must be InferenceStreamEventType")
        if not isinstance(self.text_delta, str):
            raise TypeError("text_delta must be str")
        if self.provider_request_ref is not None and (
            not isinstance(self.provider_request_ref, str) or not self.provider_request_ref.strip()
        ):
            raise ValueError("provider_request_ref must be non-empty when supplied")
        if self.event_type is InferenceStreamEventType.TEXT_DELTA:
            if not self.text_delta or self.finish_reason is not None or self.usage is not None:
                raise ValueError("text delta events require text and cannot carry terminal metadata")
        else:
            if self.text_delta or not isinstance(self.finish_reason, str) or not self.finish_reason.strip():
                raise ValueError("completion events require a finish reason and no text delta")
            if not isinstance(self.provider_request_ref, str) or not self.provider_request_ref.strip():
                raise ValueError("completion events require a provider request identifier")
            if not isinstance(self.usage, TokenUsageRecord):
                raise TypeError("completion events require provider-reported usage")
            if self.usage.source is not TokenUsageSource.PROVIDER_REPORTED:
                raise ValueError("stream completion must carry provider-reported usage")
        if self.received_at.tzinfo is None or self.received_at.utcoffset() is None:
            raise ValueError("received_at must be timezone-aware")
        object.__setattr__(self, "received_at", self.received_at.astimezone(timezone.utc))


class ModelProvider(Protocol):
    provider_ref: str

    def generate(self, descriptor: ModelDescriptor, request: InferenceRequest) -> InferenceResponse:
        """Submit one inference request and return normalized provider usage."""


class ProviderRegistry:
    """Explicit provider adapter registry; no provider is dynamically inferred."""

    def __init__(self) -> None:
        self._providers: dict[str, ModelProvider] = {}

    def register(self, provider: ModelProvider) -> None:
        provider_ref = getattr(provider, "provider_ref", None)
        if not isinstance(provider_ref, str) or not provider_ref.strip():
            raise ValueError("provider adapter must expose a non-empty provider_ref")
        if not callable(getattr(provider, "generate", None)):
            raise TypeError("provider adapter must implement generate")
        if provider_ref in self._providers:
            raise ValueError("provider_ref is already registered")
        self._providers[provider_ref] = provider

    def resolve(self, provider_ref: str) -> ModelProvider:
        try:
            return self._providers[provider_ref]
        except KeyError as exc:
            raise LookupError(f"provider {provider_ref!r} is not registered") from exc


class InferenceDispatcher:
    """Validates model, tokenizer, capability, and budget before provider invocation."""

    def __init__(
        self, models: ModelRegistry, providers: ProviderRegistry, *, clock=None,
        circuit_breaker: ProviderCircuitBreaker | None = None,
    ) -> None:
        self.models = models
        self.providers = providers
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        if circuit_breaker is not None and not isinstance(circuit_breaker, ProviderCircuitBreaker):
            raise TypeError("circuit_breaker must be ProviderCircuitBreaker or None")
        self.circuit_breaker = circuit_breaker

    @staticmethod
    def _check_request_liveness(request: InferenceRequest, now: datetime) -> None:
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        if request.deadline_at is not None and now >= request.deadline_at:
            raise InferenceCancelled("inference deadline has expired")

    def dispatch(self, request: InferenceRequest) -> InferenceResponse:
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        self._check_request_liveness(request, self.clock())
        descriptor = self.models.get(request.model_id)
        if descriptor.status is not ModelStatus.ACTIVE:
            raise RuntimeError("selected model is not active")
        if not set(request.required_capabilities).issubset(descriptor.capabilities):
            raise ValueError("selected model does not satisfy required capabilities")
        if request.max_output_tokens > descriptor.max_output_tokens:
            raise ValueError("requested output exceeds the model's configured output limit")
        budgeted_window = (
            request.context.available_input_tokens
            + request.context.reserved_output_tokens
            + request.context.safety_margin_tokens
        )
        if budgeted_window > descriptor.context_window_tokens:
            raise ValueError("compiled context budget exceeds the selected model context window")
        if request.context.tokenizer_id != descriptor.tokenizer_id:
            raise ValueError("compiled context tokenizer does not match the selected model configuration")
        provider = self.providers.resolve(descriptor.provider_ref)
        if self.circuit_breaker is not None:
            self.circuit_breaker.before_call(descriptor.provider_ref)
        try:
            response = provider.generate(descriptor, request)
        except BaseException as error:
            if self.circuit_breaker is not None:
                self.circuit_breaker.record_failure(descriptor.provider_ref, error)
            raise
        if self.circuit_breaker is not None:
            self.circuit_breaker.record_success(descriptor.provider_ref)
        self._check_request_liveness(request, self.clock())
        if not isinstance(response, InferenceResponse):
            raise TypeError("provider adapter must return InferenceResponse")
        if response.request_ref != request.request_ref or response.model_id != request.model_id:
            raise ValueError("provider response does not match the submitted request")
        if (
            response.usage.provider_ref != descriptor.provider_ref
            or response.usage.model_ref != descriptor.provider_model_ref
            or response.usage.request_ref != request.request_ref
        ):
            raise ValueError("provider usage identity does not match the submitted request")
        if response.usage.output_tokens > request.max_output_tokens:
            raise ValueError("provider-reported output usage exceeds the requested output limit")
        if request.structured_output is not None:
            request.structured_output.validate_text(response.output_text)
        declared_tool_names = {tool.name for tool in request.tools}
        if response.tool_calls and not request.tools:
            raise ValueError("provider returned tool calls when none were declared")
        if any(call.name not in declared_tool_names for call in response.tool_calls):
            raise ValueError("provider returned a tool call that was not declared in the request")
        if request.tool_choice == "none" and response.tool_calls:
            raise ValueError("provider returned tool calls despite tool_choice=none")
        if request.tool_choice == "required" and not response.tool_calls:
            raise ValueError("provider did not satisfy tool_choice=required")
        return response

    def stream(self, request: InferenceRequest) -> Iterator[InferenceStreamEvent]:
        """Yield text deltas followed by exactly one provider-usage completion event."""
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        self._check_request_liveness(request, self.clock())
        descriptor = self.models.get(request.model_id)
        if descriptor.status is not ModelStatus.ACTIVE:
            raise RuntimeError("selected model is not active")
        if not set(request.required_capabilities).issubset(descriptor.capabilities):
            raise ValueError("selected model does not satisfy required capabilities")
        if ModelCapability.STREAMING not in descriptor.capabilities:
            raise ValueError("selected model does not advertise streaming")
        if request.max_output_tokens > descriptor.max_output_tokens:
            raise ValueError("requested output exceeds the model's configured output limit")
        budgeted_window = (
            request.context.available_input_tokens
            + request.context.reserved_output_tokens
            + request.context.safety_margin_tokens
        )
        if budgeted_window > descriptor.context_window_tokens:
            raise ValueError("compiled context budget exceeds the selected model context window")
        if request.context.tokenizer_id != descriptor.tokenizer_id:
            raise ValueError("compiled context tokenizer does not match the selected model configuration")
        provider = self.providers.resolve(descriptor.provider_ref)
        stream_method = getattr(provider, "stream", None)
        if not callable(stream_method):
            raise ValueError("selected provider does not implement streaming")
        if self.circuit_breaker is not None:
            self.circuit_breaker.before_call(descriptor.provider_ref)
        completed = False
        try:
            for event in stream_method(descriptor, request):
                self._check_request_liveness(request, self.clock())
                if completed:
                    raise ValueError("provider emitted an event after stream completion")
                if not isinstance(event, InferenceStreamEvent):
                    raise TypeError("provider stream must yield InferenceStreamEvent values")
                if event.request_ref != request.request_ref or event.model_id != request.model_id:
                    raise ValueError("provider stream event does not match the submitted request")
                if event.event_type is InferenceStreamEventType.COMPLETED:
                    if (
                        event.usage.provider_ref != descriptor.provider_ref
                        or event.usage.model_ref != descriptor.provider_model_ref
                        or event.usage.request_ref != request.request_ref
                    ):
                        raise ValueError("provider stream usage identity does not match the submitted request")
                    if event.usage.output_tokens > request.max_output_tokens:
                        raise ValueError("provider-reported output usage exceeds the requested output limit")
                    completed = True
                yield event
            if not completed:
                raise ValueError("provider stream ended without a completion event")
        except Exception as error:
            if self.circuit_breaker is not None:
                self.circuit_breaker.record_failure(descriptor.provider_ref, error)
            raise
        else:
            if self.circuit_breaker is not None:
                self.circuit_breaker.record_success(descriptor.provider_ref)
