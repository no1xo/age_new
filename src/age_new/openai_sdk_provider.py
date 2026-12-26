"""Official OpenAI Python SDK adapter for OpenAI-compatible endpoints.

This adapter is optional and deliberately supports bounded, non-streaming text
generation only. Tool calls, structured output, vision and streaming remain
separate capabilities and are rejected unless implemented explicitly.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from age_new.cancellation import InferenceCancelled
from age_new.model_registry import (
    InferenceRequest,
    InferenceResponse,
    ModelCapability,
    ModelDescriptor,
    ToolCallProposal,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI,
    OpenAICompatibleEndpointProfile,
    ProviderHTTPError,
    ProviderProtocolError,
    ProviderTransportError,
    UnsupportedProviderCapability,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class OpenAISDKUnavailable(RuntimeError):
    """The optional official OpenAI SDK dependency is not installed."""


def _field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _base_url(profile: OpenAICompatibleEndpointProfile) -> str:
    parsed = urlsplit(profile.endpoint_url)
    suffix = "/chat/completions" if profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS else "/responses"
    if not parsed.path.endswith(suffix):
        raise ValueError("endpoint_url does not match the selected OpenAI API")
    path = parsed.path[:-len(suffix)]
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


class OpenAISDKProvider:
    """OpenAI Python SDK-backed provider with the canonical Age New contracts."""

    def __init__(
        self,
        provider_ref: str,
        profile: OpenAICompatibleEndpointProfile,
        *,
        client: Any | None = None,
    ) -> None:
        if not isinstance(provider_ref, str) or not provider_ref.strip():
            raise ValueError("provider_ref must be non-empty")
        if not isinstance(profile, OpenAICompatibleEndpointProfile):
            raise TypeError("profile must be OpenAICompatibleEndpointProfile")
        if client is None:
            try:
                from openai import OpenAI
            except ImportError as exc:
                raise OpenAISDKUnavailable(
                    "install the optional 'openai' extra to use OpenAISDKProvider"
                ) from exc
            # A non-secret placeholder permits local OpenAI-compatible servers
            # that do not require authentication; explicit credentials remain opt-in.
            client = OpenAI(
                base_url=_base_url(profile),
                api_key=profile.api_key or "age-new-local-provider",
                timeout=profile.timeout_seconds,
                max_retries=0,
            )
        self.provider_ref = provider_ref
        self.profile = profile
        self.client = client

    @staticmethod
    def _check_request(descriptor: ModelDescriptor, request: InferenceRequest) -> None:
        if not isinstance(descriptor, ModelDescriptor) or not isinstance(request, InferenceRequest):
            raise TypeError("descriptor and request must use the typed inference contracts")
        if descriptor.provider_ref == "":
            raise ValueError("descriptor provider_ref must be non-empty")

    def _invoke(self, descriptor: ModelDescriptor, request: InferenceRequest, timeout: float) -> Any:
        if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
            kwargs: dict[str, Any] = {
                "model": descriptor.provider_model_ref,
                "messages": [{"role": "user", "content": request.context.text}],
                "max_tokens": request.max_output_tokens,
                "stream": False,
                "timeout": timeout,
            }
            if request.tools:
                kwargs["tools"] = [{
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": tool.schema()},
                } for tool in request.tools]
                kwargs["tool_choice"] = request.tool_choice
            return self.client.chat.completions.create(**kwargs)
        kwargs = {
            "model": descriptor.provider_model_ref,
            "input": request.context.text,
            "max_output_tokens": request.max_output_tokens,
            "stream": False,
            "timeout": timeout,
        }
        if request.tools:
            kwargs["tools"] = [{
                "type": "function", "name": tool.name, "description": tool.description,
                "parameters": tool.schema(), "strict": False,
            } for tool in request.tools]
            kwargs["tool_choice"] = request.tool_choice
        return self.client.responses.create(**kwargs)

    @staticmethod
    def _map_sdk_error(error: Exception) -> Exception | None:
        name = type(error).__name__
        # Concrete SDK exceptions (AuthenticationError, RateLimitError, etc.)
        # subclass APIStatusError; match the stable status_code contract rather
        # than the concrete class name so those subclasses are normalized too.
        status = getattr(error, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return ProviderHTTPError(status)
        if name in ("APITimeoutError", "APIConnectionTimeoutError"):
            return ProviderTransportError("provider request timed out")
        if name in ("APIConnectionError", "ConnectError", "ReadError"):
            return ProviderTransportError("provider endpoint could not be reached")
        return None

    def _normalize(
        self, payload: Any, descriptor: ModelDescriptor, request: InferenceRequest,
    ) -> InferenceResponse:
        tool_calls: list[ToolCallProposal] = []
        if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
            choices = _field(payload, "choices")
            if not isinstance(choices, (list, tuple)) or not choices:
                raise ProviderProtocolError("Chat Completions response has no choice")
            message = _field(choices[0], "message")
            output_text = _field(message, "content") or ""
            finish_reason = _field(choices[0], "finish_reason")
            raw_calls = _field(message, "tool_calls") or ()
            if not isinstance(raw_calls, (list, tuple)):
                raise ProviderProtocolError("Chat Completions tool_calls must be an array")
            for item in raw_calls:
                function = _field(item, "function")
                tool_calls.append(ToolCallProposal(
                    _field(item, "id"), _field(function, "name"), _field(function, "arguments"),
                ))
            usage = _field(payload, "usage")
            input_tokens = _field(usage, "prompt_tokens")
            output_tokens = _field(usage, "completion_tokens")
        else:
            output_text = _field(payload, "output_text")
            output = _field(payload, "output") or ()
            if not isinstance(output, (list, tuple)):
                raise ProviderProtocolError("Responses response output is invalid")
            chunks: list[str] = []
            for item in output:
                if _field(item, "type") == "function_call":
                    tool_calls.append(ToolCallProposal(
                        _field(item, "call_id"), _field(item, "name"), _field(item, "arguments"),
                    ))
                for part in _field(item, "content") or ():
                    if _field(part, "type") == "output_text":
                        value = _field(part, "text")
                        if isinstance(value, str):
                            chunks.append(value)
            if output_text is None:
                output_text = "".join(chunks)
            finish_reason = _field(payload, "status") or "completed"
            usage = _field(payload, "usage")
            input_tokens = _field(usage, "input_tokens")
            output_tokens = _field(usage, "output_tokens")

        if not isinstance(output_text, str):
            raise ProviderProtocolError("provider response has no text output")
        if tool_calls and not request.tools:
            raise ProviderProtocolError("provider returned tool calls when none were declared")
        declared = {tool.name for tool in request.tools}
        if any(call.name not in declared for call in tool_calls):
            raise ProviderProtocolError("provider returned an undeclared tool name")
        if not output_text and not tool_calls:
            raise ProviderProtocolError("provider response has neither text nor tool calls")
        if not isinstance(finish_reason, str) or not finish_reason.strip():
            raise ProviderProtocolError("provider response has no finish reason")
        for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ProviderProtocolError(f"provider response has invalid {name}")
        provider_request_ref = _field(payload, "id")
        if not isinstance(provider_request_ref, str) or not provider_request_ref.strip():
            raise ProviderProtocolError("provider response has no request identifier")

        now = datetime.now(timezone.utc)
        usage_record = TokenUsageRecord(
            provider_ref=self.provider_ref, model_ref=descriptor.provider_model_ref,
            request_ref=request.request_ref, input_tokens=input_tokens, output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens, source=TokenUsageSource.PROVIDER_REPORTED,
            observed_at=now,
        )
        return InferenceResponse(
            request_ref=request.request_ref, model_id=request.model_id,
            provider_request_ref=provider_request_ref, output_text=output_text,
            finish_reason=finish_reason, usage=usage_record, received_at=now,
            tool_calls=tuple(tool_calls),
        )

    def generate(self, descriptor: ModelDescriptor, request: InferenceRequest) -> InferenceResponse:
        self._check_request(descriptor, request)
        if descriptor.provider_ref != self.provider_ref:
            raise ValueError("model descriptor provider_ref does not match this adapter")
        if request.max_output_tokens > descriptor.max_output_tokens:
            raise ValueError("requested output exceeds the model descriptor limit")
        if not set(request.required_capabilities).issubset(self.profile.capabilities):
            raise UnsupportedProviderCapability("endpoint profile does not support the requested capability")
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        timeout = self.profile.timeout_seconds
        if request.deadline_at is not None:
            remaining = (request.deadline_at - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                raise InferenceCancelled("inference deadline has expired")
            timeout = min(timeout, remaining)
        try:
            payload = self._invoke(descriptor, request, timeout)
        except Exception as exc:
            mapped = self._map_sdk_error(exc)
            if mapped is not None:
                raise mapped from None
            raise
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        if request.deadline_at is not None and datetime.now(timezone.utc) >= request.deadline_at:
            raise InferenceCancelled("inference deadline has expired")
        return self._normalize(payload, descriptor, request)
