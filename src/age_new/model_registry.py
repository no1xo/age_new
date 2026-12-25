"""Typed model/provider registry and validated inference dispatch contracts."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol
import re

from .cancellation import CancellationToken, InferenceCancelled
from .circuit_breaker import ProviderCircuitBreaker

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class ModelCapability(StrEnum):
    TEXT_GENERATION = "text_generation"
    TOOL_CALLING = "tool_calling"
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
class InferenceRequest:
    request_ref: str
    model_id: ModelId
    context: CompiledContext
    max_output_tokens: int
    required_capabilities: tuple[ModelCapability, ...] = (ModelCapability.TEXT_GENERATION,)
    deadline_at: datetime | None = None
    cancellation_token: CancellationToken | None = None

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
        if not isinstance(self.usage, TokenUsageRecord):
            raise TypeError("usage must be TokenUsageRecord")
        if self.usage.source is not TokenUsageSource.PROVIDER_REPORTED:
            raise ValueError("inference response must carry provider-reported usage")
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
        return response
