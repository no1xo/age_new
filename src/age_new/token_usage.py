"""Explicit model tokenizer registry and normalized provider usage accounting."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol


from age_new.context_compiler import TokenCount, TokenCounter


class TokenizerUnavailable(RuntimeError):
    """An optional tokenizer dependency is not installed."""


class UnsupportedTokenizerModel(ValueError):
    """The selected tokenizer has no explicit mapping for the requested model."""


class TokenCounterRegistry:
    """Exact model-reference lookup; never guesses or silently falls back."""

    def __init__(self) -> None:
        self._counters: dict[str, TokenCounter] = {}

    def register(self, model_ref: str, counter: TokenCounter) -> None:
        if not isinstance(model_ref, str) or not model_ref.strip():
            raise ValueError("model_ref must be non-empty")
        if not callable(getattr(counter, "count_tokens", None)):
            raise TypeError("counter must implement count_tokens(text)")
        if model_ref in self._counters:
            raise ValueError("a token counter is already registered for this model_ref")
        self._counters[model_ref] = counter

    def resolve(self, model_ref: str) -> TokenCounter:
        if not isinstance(model_ref, str) or not model_ref.strip():
            raise ValueError("model_ref must be non-empty")
        try:
            return self._counters[model_ref]
        except KeyError as exc:
            raise LookupError(f"no tokenizer is registered for model_ref {model_ref!r}") from exc


class TiktokenCounter:
    """Optional tiktoken adapter; model mapping must be explicit and supported."""

    def __init__(self, *, model_ref: str | None = None, encoding_name: str | None = None) -> None:
        if (model_ref is None) == (encoding_name is None):
            raise ValueError("provide exactly one of model_ref or encoding_name")
        try:
            import tiktoken
        except ImportError as exc:
            raise TokenizerUnavailable(
                "install the optional 'tiktoken' extra to use TiktokenCounter"
            ) from exc
        try:
            if model_ref is not None:
                self.encoding = tiktoken.encoding_for_model(model_ref)
                self.model_ref = model_ref
            else:
                self.encoding = tiktoken.get_encoding(encoding_name)
                self.model_ref = None
        except (KeyError, ValueError) as exc:
            raise UnsupportedTokenizerModel(
                f"tiktoken has no explicit encoding mapping for {model_ref or encoding_name!r}"
            ) from exc
        version = getattr(tiktoken, "__version__", "unknown")
        self.tokenizer_id = f"tiktoken:{self.encoding.name}:{version}"

    def count_tokens(self, text: str) -> TokenCount:
        if not isinstance(text, str):
            raise TypeError("text must be str")
        return TokenCount(
            count=len(self.encoding.encode(text, disallowed_special=())),
            tokenizer_id=self.tokenizer_id,
            exact=True,
        )


class TokenUsageSource(StrEnum):
    ESTIMATED = "estimated"
    PROVIDER_REPORTED = "provider_reported"


@dataclass(frozen=True, slots=True)
class TokenUsageRecord:
    provider_ref: str
    model_ref: str
    request_ref: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    source: TokenUsageSource
    observed_at: datetime
    tokenizer_id: str | None = None
    cached_input_tokens: int = 0
    reasoning_output_tokens: int = 0

    def __post_init__(self) -> None:
        for name in ("provider_ref", "model_ref", "request_ref"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        for name in ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "reasoning_output_tokens"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("total_tokens must equal input_tokens plus output_tokens")
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached_input_tokens cannot exceed input_tokens")
        if self.reasoning_output_tokens > self.output_tokens:
            raise ValueError("reasoning_output_tokens cannot exceed output_tokens")
        if not isinstance(self.source, TokenUsageSource):
            raise TypeError("source must be TokenUsageSource")
        if self.source is TokenUsageSource.PROVIDER_REPORTED and not self.provider_ref:
            raise ValueError("provider-reported usage requires provider_ref")
        if self.tokenizer_id is not None and (
            not isinstance(self.tokenizer_id, str) or not self.tokenizer_id.strip()
        ):
            raise ValueError("tokenizer_id must be non-empty when supplied")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        object.__setattr__(self, "observed_at", self.observed_at.astimezone(timezone.utc))


@dataclass(frozen=True, slots=True)
class UsageReconciliation:
    estimated_input_tokens: int
    provider_input_tokens: int
    input_token_delta: int
    provider_output_tokens: int
    provider_total_tokens: int
    tokenizer_id: str
    provider_ref: str
    model_ref: str
    request_ref: str


class TokenUsageReconciler:
    """Compares local estimates with provider-reported usage without rewriting either."""

    @staticmethod
    def reconcile(estimate: TokenCount, actual: TokenUsageRecord) -> UsageReconciliation:
        if not isinstance(estimate, TokenCount):
            raise TypeError("estimate must be TokenCount")
        if not isinstance(actual, TokenUsageRecord):
            raise TypeError("actual must be TokenUsageRecord")
        if actual.source is not TokenUsageSource.PROVIDER_REPORTED:
            raise ValueError("reconciliation requires provider-reported usage")
        return UsageReconciliation(
            estimated_input_tokens=estimate.count,
            provider_input_tokens=actual.input_tokens,
            input_token_delta=actual.input_tokens - estimate.count,
            provider_output_tokens=actual.output_tokens,
            provider_total_tokens=actual.total_tokens,
            tokenizer_id=estimate.tokenizer_id,
            provider_ref=actual.provider_ref,
            model_ref=actual.model_ref,
            request_ref=actual.request_ref,
        )
