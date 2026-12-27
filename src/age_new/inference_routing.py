"""Deterministic capability-aware model routing over explicitly registered models."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from age_new.domain.ids import ModelId
from age_new.model_registry import (
    ModelCapability,
    ModelDescriptor,
    ModelModality,
    ModelRegistry,
    ModelStatus,
    ProviderRegistry,
)


class NoCompatibleModelError(LookupError):
    def __init__(self, rejection_counts: tuple[tuple[str, int], ...]) -> None:
        self.rejection_counts = rejection_counts
        super().__init__("no registered model and provider satisfy the inference routing requirements")


class ProviderCapabilityContractError(TypeError):
    """A registered provider exposes an invalid capability contract."""


@dataclass(frozen=True, slots=True)
class ModelRoutingRequirements:
    required_capabilities: tuple[ModelCapability, ...]
    required_input_modalities: tuple[ModelModality, ...]
    required_output_modalities: tuple[ModelModality, ...]
    reserved_input_tokens: int
    max_output_tokens: int
    tokenizer_id: str
    safety_margin_tokens: int = 0
    provider_ref: str | None = None
    model_id: ModelId | None = None

    def __post_init__(self) -> None:
        capabilities = tuple(self.required_capabilities)
        inputs = tuple(self.required_input_modalities)
        outputs = tuple(self.required_output_modalities)
        if not capabilities or any(not isinstance(item, ModelCapability) for item in capabilities):
            raise TypeError("required_capabilities must contain ModelCapability values")
        if len(capabilities) != len(set(capabilities)):
            raise ValueError("required_capabilities must be unique")
        if not inputs or any(not isinstance(item, ModelModality) for item in inputs):
            raise TypeError("required_input_modalities must contain ModelModality values")
        if len(inputs) != len(set(inputs)):
            raise ValueError("required_input_modalities must be unique")
        if not outputs or any(not isinstance(item, ModelModality) for item in outputs):
            raise TypeError("required_output_modalities must contain ModelModality values")
        if len(outputs) != len(set(outputs)):
            raise ValueError("required_output_modalities must be unique")
        if ModelModality.IMAGE in inputs and ModelCapability.VISION not in capabilities:
            raise ValueError("image input routing requires the vision capability")
        if ModelCapability.VISION in capabilities and ModelModality.IMAGE not in inputs:
            raise ValueError("vision routing requires image input modality")
        for name, value, allow_zero in (
            ("reserved_input_tokens", self.reserved_input_tokens, False),
            ("max_output_tokens", self.max_output_tokens, False),
            ("safety_margin_tokens", self.safety_margin_tokens, True),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < (0 if allow_zero else 1)
            ):
                raise ValueError(f"{name} must be a {'non-negative' if allow_zero else 'positive'} integer")
        if not isinstance(self.tokenizer_id, str) or not self.tokenizer_id.strip():
            raise ValueError("tokenizer_id must be a non-empty string")
        if self.provider_ref is not None and (
            not isinstance(self.provider_ref, str) or not self.provider_ref.strip()
        ):
            raise ValueError("provider_ref must be non-empty when supplied")
        if self.model_id is not None and not isinstance(self.model_id, ModelId):
            raise TypeError("model_id must be ModelId when supplied")
        object.__setattr__(self, "required_capabilities", capabilities)
        object.__setattr__(self, "required_input_modalities", inputs)
        object.__setattr__(self, "required_output_modalities", outputs)

    @property
    def required_context_tokens(self) -> int:
        return self.reserved_input_tokens + self.max_output_tokens + self.safety_margin_tokens


@dataclass(frozen=True, slots=True)
class ModelRoutingDecision:
    selected_model: ModelDescriptor
    eligible_model_ids: tuple[ModelId, ...]
    selection_policy: str
    rejection_counts: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        eligible = tuple(self.eligible_model_ids)
        if not isinstance(self.selected_model, ModelDescriptor):
            raise TypeError("selected_model must be ModelDescriptor")
        if not eligible or any(not isinstance(item, ModelId) for item in eligible):
            raise ValueError("eligible_model_ids must contain ModelId values")
        if self.selected_model.model_id not in eligible or len(eligible) != len(set(eligible)):
            raise ValueError("routing decision must include its selected model exactly once")
        if not isinstance(self.selection_policy, str) or not self.selection_policy:
            raise ValueError("selection_policy must be non-empty")
        object.__setattr__(self, "eligible_model_ids", eligible)


class InferenceRouter:
    """Select an active model only when both model and provider explicitly satisfy requirements.

    This router performs feasibility filtering, not cost/latency/privacy optimization.
    It has no inference side effects and never trusts discovery metadata as registration.
    """

    def __init__(self, models: ModelRegistry, providers: ProviderRegistry) -> None:
        if not isinstance(models, ModelRegistry):
            raise TypeError("models must be ModelRegistry")
        if not isinstance(providers, ProviderRegistry):
            raise TypeError("providers must be ProviderRegistry")
        self.models = models
        self.providers = providers

    def route(self, requirements: ModelRoutingRequirements) -> ModelRoutingDecision:
        if not isinstance(requirements, ModelRoutingRequirements):
            raise TypeError("requirements must be ModelRoutingRequirements")
        descriptors = self.models.list(
            provider_ref=requirements.provider_ref,
            include_inactive=True,
        )
        rejection_counts: Counter[str] = Counter()
        candidates: list[ModelDescriptor] = []
        if requirements.model_id is not None and not any(
            item.model_id == requirements.model_id for item in descriptors
        ):
            rejection_counts["explicit_model_not_registered"] += 1

        for descriptor in descriptors:
            if requirements.model_id is not None and descriptor.model_id != requirements.model_id:
                continue
            if descriptor.status is not ModelStatus.ACTIVE:
                rejection_counts["model_inactive"] += 1
                continue
            if not set(requirements.required_capabilities).issubset(descriptor.capabilities):
                rejection_counts["model_capability_missing"] += 1
                continue
            if not set(requirements.required_input_modalities).issubset(descriptor.input_modalities):
                rejection_counts["model_input_modality_missing"] += 1
                continue
            if not set(requirements.required_output_modalities).issubset(descriptor.output_modalities):
                rejection_counts["model_output_modality_missing"] += 1
                continue
            if descriptor.tokenizer_id != requirements.tokenizer_id:
                rejection_counts["tokenizer_mismatch"] += 1
                continue
            if descriptor.context_window_tokens < requirements.required_context_tokens:
                rejection_counts["context_window_too_small"] += 1
                continue
            if descriptor.max_output_tokens < requirements.max_output_tokens:
                rejection_counts["max_output_tokens_too_small"] += 1
                continue
            try:
                provider = self.providers.resolve(descriptor.provider_ref)
            except LookupError:
                rejection_counts["provider_not_registered"] += 1
                continue
            provider_capabilities = getattr(provider, "capabilities", None)
            if provider_capabilities is None:
                rejection_counts["provider_capabilities_unknown"] += 1
                continue
            if not isinstance(provider_capabilities, (tuple, list)):
                raise ProviderCapabilityContractError("provider capabilities must be a sequence")
            provider_capabilities = tuple(provider_capabilities)
            if any(not isinstance(item, ModelCapability) for item in provider_capabilities):
                raise ProviderCapabilityContractError("provider capabilities must contain ModelCapability values")
            if len(provider_capabilities) != len(set(provider_capabilities)):
                raise ProviderCapabilityContractError("provider capabilities must be unique")
            if not set(requirements.required_capabilities).issubset(provider_capabilities):
                rejection_counts["provider_capability_missing"] += 1
                continue
            candidates.append(descriptor)

        if not candidates:
            if not descriptors:
                rejection_counts["no_registered_models"] += 1
            raise NoCompatibleModelError(tuple(sorted(rejection_counts.items())))

        candidates.sort(key=lambda item: (
            item.context_window_tokens,
            item.max_output_tokens,
            item.model_id.value,
        ))
        eligible_ids = tuple(item.model_id for item in candidates)
        selected = candidates[0]
        policy = "smallest_sufficient_context_then_output_then_model_id"
        if requirements.model_id is not None:
            selected = candidates[0]
            policy = "explicit_model_id"
        return ModelRoutingDecision(
            selected_model=selected,
            eligible_model_ids=eligible_ids,
            selection_policy=policy,
            rejection_counts=tuple(sorted(rejection_counts.items())),
        )
