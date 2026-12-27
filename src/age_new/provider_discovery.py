"""Safe, non-invasive inventory discovery for OpenAI-compatible providers."""
from __future__ import annotations

from dataclasses import dataclass
import json

from age_new.model_registry import ModelCapability, ModelModality


class ProviderDiscoveryProtocolError(ValueError):
    """The provider's model inventory or capability extension is malformed."""


@dataclass(frozen=True, slots=True)
class ProviderCapabilityDeclaration:
    """Untrusted, explicitly published Age New capability metadata."""

    schema_version: int
    capabilities: tuple[ModelCapability, ...]
    input_modalities: tuple[ModelModality, ...]
    output_modalities: tuple[ModelModality, ...]
    context_window_tokens: int
    max_output_tokens: int
    tokenizer_id: str

    def __post_init__(self) -> None:
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != 1
        ):
            raise ValueError("unsupported Age New capability metadata schema version")
        capabilities = tuple(self.capabilities)
        inputs = tuple(self.input_modalities)
        outputs = tuple(self.output_modalities)
        if not capabilities or any(not isinstance(item, ModelCapability) for item in capabilities):
            raise TypeError("capabilities must contain ModelCapability values")
        if len(set(capabilities)) != len(capabilities):
            raise ValueError("capabilities must be unique")
        if not inputs or any(not isinstance(item, ModelModality) for item in inputs):
            raise TypeError("input_modalities must contain ModelModality values")
        if len(set(inputs)) != len(inputs):
            raise ValueError("input_modalities must be unique")
        if not outputs or any(not isinstance(item, ModelModality) for item in outputs):
            raise TypeError("output_modalities must contain ModelModality values")
        if len(set(outputs)) != len(outputs):
            raise ValueError("output_modalities must be unique")
        if ModelCapability.VISION in capabilities and ModelModality.IMAGE not in inputs:
            raise ValueError("vision declarations must include image input modality")
        if ModelCapability.TEXT_GENERATION in capabilities and (
            ModelModality.TEXT not in inputs or ModelModality.TEXT not in outputs
        ):
            raise ValueError("text generation declarations must include text input and output")
        if any(item in capabilities for item in (
            ModelCapability.TOOL_CALLING, ModelCapability.STREAMING, ModelCapability.STRUCTURED_OUTPUT,
        )) and ModelCapability.TEXT_GENERATION not in capabilities:
            raise ValueError("tool calling, streaming and structured output require text generation")
        if ModelCapability.AUDIO_INPUT in capabilities and ModelModality.AUDIO not in inputs:
            raise ValueError("audio input declarations must include audio input modality")
        if ModelCapability.AUDIO_OUTPUT in capabilities and ModelModality.AUDIO not in outputs:
            raise ValueError("audio output declarations must include audio output modality")
        if ModelCapability.VIDEO_INPUT in capabilities and ModelModality.VIDEO not in inputs:
            raise ValueError("video input declarations must include video input modality")
        for name, value in (
            ("context_window_tokens", self.context_window_tokens),
            ("max_output_tokens", self.max_output_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_output_tokens > self.context_window_tokens:
            raise ValueError("max_output_tokens cannot exceed context_window_tokens")
        if not isinstance(self.tokenizer_id, str) or not self.tokenizer_id.strip() or len(self.tokenizer_id) > 128:
            raise ValueError("tokenizer_id must be a non-empty string of at most 128 characters")
        object.__setattr__(self, "capabilities", capabilities)
        object.__setattr__(self, "input_modalities", inputs)
        object.__setattr__(self, "output_modalities", outputs)


@dataclass(frozen=True, slots=True)
class ProviderModelInventoryEntry:
    """One model listed by the endpoint; capability metadata is optional and advisory."""

    model_id: str
    owned_by: str | None = None
    created: int | None = None
    capability_declaration: ProviderCapabilityDeclaration | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.model_id, str)
            or not self.model_id.strip()
            or len(self.model_id) > 256
            or any(ord(char) < 32 for char in self.model_id)
        ):
            raise ValueError("model_id must be a non-empty printable string of at most 256 characters")
        if self.owned_by is not None and (
            not isinstance(self.owned_by, str) or not self.owned_by or len(self.owned_by) > 128
        ):
            raise ValueError("owned_by must be a non-empty string of at most 128 characters")
        if self.created is not None and (
            isinstance(self.created, bool) or not isinstance(self.created, int) or self.created < 0
        ):
            raise ValueError("created must be a non-negative integer")
        if self.capability_declaration is not None and not isinstance(
            self.capability_declaration, ProviderCapabilityDeclaration
        ):
            raise TypeError("capability_declaration must be ProviderCapabilityDeclaration or None")

    @property
    def capability_status(self) -> str:
        return "provider_declared_untrusted" if self.capability_declaration is not None else "unknown"


@dataclass(frozen=True, slots=True)
class ProviderModelInventory:
    """Read-only model inventory; discovery never registers models or enables capabilities."""

    provider_ref: str
    models: tuple[ProviderModelInventoryEntry, ...]
    provider_request_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider_ref, str) or not self.provider_ref.strip():
            raise ValueError("provider_ref must be a non-empty string")
        models = tuple(self.models)
        if any(not isinstance(item, ProviderModelInventoryEntry) for item in models):
            raise TypeError("models must contain ProviderModelInventoryEntry values")
        ids = [item.model_id for item in models]
        if len(ids) != len(set(ids)):
            raise ValueError("provider model inventory contains duplicate model ids")
        if self.provider_request_ref is not None and (
            not isinstance(self.provider_request_ref, str) or len(self.provider_request_ref) > 256
        ):
            raise ValueError("provider_request_ref must be a string of at most 256 characters")
        object.__setattr__(self, "models", models)


def _parse_capability_declaration(raw: object) -> ProviderCapabilityDeclaration | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProviderDiscoveryProtocolError("age_new_capabilities must be an object")
    try:
        schema_version = raw.get("schema_version")
        capabilities_raw = raw.get("capabilities")
        inputs_raw = raw.get("input_modalities")
        outputs_raw = raw.get("output_modalities")
        if not isinstance(capabilities_raw, list) or not isinstance(inputs_raw, list) or not isinstance(outputs_raw, list):
            raise ValueError("capabilities and modality declarations must be arrays")
        if any(not isinstance(item, str) for item in capabilities_raw + inputs_raw + outputs_raw):
            raise ValueError("capability and modality values must be strings")
        capabilities = tuple(ModelCapability(item) for item in capabilities_raw)
        inputs = tuple(ModelModality(item) for item in inputs_raw)
        outputs = tuple(ModelModality(item) for item in outputs_raw)
        return ProviderCapabilityDeclaration(
            schema_version=schema_version,
            capabilities=capabilities,
            input_modalities=inputs,
            output_modalities=outputs,
            context_window_tokens=raw.get("context_window_tokens"),
            max_output_tokens=raw.get("max_output_tokens"),
            tokenizer_id=raw.get("tokenizer_id"),
        )
    except (TypeError, ValueError) as exc:
        raise ProviderDiscoveryProtocolError("provider capability declaration is invalid") from None


def parse_provider_model_inventory(
    payload: bytes,
    *,
    provider_ref: str,
    max_models: int,
    max_payload_bytes: int,
    provider_request_ref: str | None = None,
) -> ProviderModelInventory:
    if isinstance(max_models, bool) or not isinstance(max_models, int) or max_models < 1:
        raise ValueError("max_models must be a positive integer")
    if isinstance(max_payload_bytes, bool) or not isinstance(max_payload_bytes, int) or max_payload_bytes < 1:
        raise ValueError("max_payload_bytes must be a positive integer")
    if not isinstance(payload, bytes):
        raise TypeError("payload must be bytes")
    if len(payload) > max_payload_bytes:
        raise ProviderDiscoveryProtocolError("provider model inventory exceeds configured payload limit")
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ProviderDiscoveryProtocolError("provider model inventory is not valid bounded JSON") from None
    if not isinstance(document, dict) or not isinstance(document.get("data"), list):
        raise ProviderDiscoveryProtocolError("provider model inventory must contain a data array")
    raw_models = document["data"]
    if len(raw_models) > max_models:
        raise ProviderDiscoveryProtocolError("provider model inventory exceeds configured model count limit")
    models = []
    try:
        for item in raw_models:
            if not isinstance(item, dict):
                raise ValueError("model inventory entries must be objects")
            models.append(ProviderModelInventoryEntry(
                model_id=item.get("id"),
                owned_by=item.get("owned_by"),
                created=item.get("created"),
                capability_declaration=_parse_capability_declaration(item.get("age_new_capabilities")),
            ))
        return ProviderModelInventory(provider_ref, tuple(models), provider_request_ref)
    except (TypeError, ValueError):
        raise ProviderDiscoveryProtocolError("provider model inventory contains an invalid entry") from None
