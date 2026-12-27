"""Official OpenAI Python SDK adapter for OpenAI-compatible endpoints.

This optional adapter supports bounded text generation, JSON Schema structured
output, SSE streaming and inert native tool-call proposals. It never executes
tools; streaming image input remains unsupported.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from age_new.cancellation import InferenceCancelled
from age_new.model_registry import (
    InferenceRequest,
    InferenceResponse,
    InferenceStreamEvent,
    InferenceStreamEventType,
    ModelCapability,
    ModelDescriptor,
    ToolCallProposal,
)
from age_new.provider_discovery import ProviderModelInventory
from age_new.openai_tool_history import (
    chat_completion_history_messages, responses_api_followup_items,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI,
    OpenAICompatibleEndpointProfile,
    OpenAICompatibleProvider,
    ProviderHTTPError,
    validate_vision_request,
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

    @property
    def capabilities(self) -> tuple[ModelCapability, ...]:
        return self.profile.capabilities

    @staticmethod
    def _check_request(descriptor: ModelDescriptor, request: InferenceRequest) -> None:
        if not isinstance(descriptor, ModelDescriptor) or not isinstance(request, InferenceRequest):
            raise TypeError("descriptor and request must use the typed inference contracts")
        if descriptor.provider_ref == "":
            raise ValueError("descriptor provider_ref must be non-empty")

    def _invoke(self, descriptor: ModelDescriptor, request: InferenceRequest, timeout: float) -> Any:
        if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
            messages = [{
                "role": "user",
                "content": (
                    [{"type": "text", "text": request.context.text}]
                    + [{
                        "type": "image_url",
                        "image_url": {"url": image.data_url, "detail": image.detail},
                    } for image in request.images]
                    if request.images else request.context.text
                ),
            }]
            messages.extend(chat_completion_history_messages(request.tool_history))
            kwargs: dict[str, Any] = {
                "model": descriptor.provider_model_ref,
                "messages": messages,
                "max_tokens": request.max_output_tokens,
                "stream": False,
                "timeout": timeout,
            }
            if request.structured_output is not None:
                spec = request.structured_output
                kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": spec.name, "strict": spec.strict, "schema": spec.schema()},
                }
            if request.tools:
                kwargs["tools"] = [{
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": tool.schema()},
                } for tool in request.tools]
                kwargs["tool_choice"] = request.tool_choice
            return self.client.chat.completions.create(**kwargs)
        previous_response_id = None
        if request.tool_history:
            if not self.profile.supports_previous_response_id:
                raise UnsupportedProviderCapability(
                    "Responses API tool history requires explicitly enabled previous_response_id support"
                )
            latest_round = request.tool_history[-1]
            if not latest_round.provider_request_ref:
                raise ProviderProtocolError("Responses API tool history is missing the exact prior response ID")
            previous_response_id = latest_round.provider_request_ref
            input_items = responses_api_followup_items(latest_round)
        elif request.images:
            input_items = [{
                "role": "user",
                "content": (
                    [{"type": "input_text", "text": request.context.text}]
                    + [{
                        "type": "input_image", "image_url": image.data_url, "detail": image.detail,
                    } for image in request.images]
                ),
            }]
        else:
            input_items = request.context.text
        kwargs = {
            "model": descriptor.provider_model_ref,
            "input": input_items,
            "max_output_tokens": request.max_output_tokens,
            "stream": False,
            "timeout": timeout,
        }
        if previous_response_id is not None:
            kwargs["previous_response_id"] = previous_response_id
        if request.structured_output is not None:
            spec = request.structured_output
            kwargs["text"] = {
                "format": {"type": "json_schema", "name": spec.name, "strict": spec.strict, "schema": spec.schema()},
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
                        _field(item, "id"),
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
        structured_output = None
        if request.structured_output is not None:
            try:
                import json
                if len(output_text.encode("utf-8")) > self.profile.max_response_bytes:
                    raise ProviderProtocolError("provider structured output exceeds configured size limit")
                structured_output = json.loads(output_text)
            except (TypeError, ValueError, RecursionError):
                raise ProviderProtocolError("provider structured output is not valid JSON") from None
            if not isinstance(structured_output, dict):
                raise ProviderProtocolError("provider structured output must be a JSON object")
            from age_new.structured_output import StructuredOutputValidationError, validate_instance
            try:
                validate_instance(structured_output, request.structured_output)
            except StructuredOutputValidationError:
                raise ProviderProtocolError("provider structured output violates the declared JSON Schema") from None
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
            tool_calls=tuple(tool_calls), structured_output=structured_output,
        )


    @staticmethod
    def _check_stream_liveness(request: InferenceRequest) -> None:
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        if request.deadline_at is not None and datetime.now(timezone.utc) >= request.deadline_at:
            raise InferenceCancelled("inference deadline has expired")

    def stream(self, descriptor: ModelDescriptor, request: InferenceRequest):
        """Stream text deltas through the official SDK and finish with provider usage."""
        self._check_request(descriptor, request)
        if descriptor.provider_ref != self.provider_ref:
            raise ValueError("model descriptor provider_ref does not match this adapter")
        if ModelCapability.STREAMING not in descriptor.capabilities:
            raise UnsupportedProviderCapability("model descriptor does not advertise streaming")
        if ModelCapability.STREAMING not in self.profile.capabilities:
            raise UnsupportedProviderCapability("endpoint profile does not support streaming")
        if not set(request.required_capabilities).issubset(self.profile.capabilities):
            raise UnsupportedProviderCapability("endpoint profile does not support the requested capability")
        if request.tools:
            raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
        if request.structured_output is not None:
            raise UnsupportedProviderCapability("structured output streaming is not supported")
        if request.images:
            raise UnsupportedProviderCapability("vision streaming is not supported")
        if request.max_output_tokens > descriptor.max_output_tokens:
            raise ValueError("requested output exceeds the model descriptor limit")
        self._check_stream_liveness(request)
        timeout = self.profile.timeout_seconds
        if request.deadline_at is not None:
            timeout = min(timeout, (request.deadline_at - datetime.now(timezone.utc)).total_seconds())
            if timeout <= 0:
                raise InferenceCancelled("inference deadline has expired")

        stream = None
        try:
            if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
                kwargs: dict[str, Any] = {
                    "model": descriptor.provider_model_ref,
                    "messages": [{
                        "role": "user",
                        "content": (
                            [{"type": "text", "text": request.context.text}]
                            + [{
                                "type": "image_url",
                                "image_url": {"url": image.data_url, "detail": image.detail},
                            } for image in request.images]
                            if request.images else request.context.text
                        ),
                    }],
                    "max_tokens": request.max_output_tokens,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "timeout": timeout,
                }
                stream = self.client.chat.completions.create(**kwargs)
                provider_request_ref = None
                finish_reason = None
                usage_payload = None
                for chunk in stream:
                    self._check_stream_liveness(request)
                    chunk_id = _field(chunk, "id")
                    if chunk_id:
                        provider_request_ref = chunk_id
                    usage_value = _field(chunk, "usage")
                    if usage_value is not None:
                        usage_payload = usage_value
                    choices = _field(chunk, "choices") or ()
                    if choices:
                        choice = choices[0]
                        delta = _field(choice, "delta") or {}
                        if _field(delta, "tool_calls"):
                            raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
                        text_delta = _field(delta, "content")
                        if text_delta is not None:
                            if not isinstance(text_delta, str):
                                raise ProviderProtocolError("Chat Completions text delta is invalid")
                            if text_delta:
                                yield InferenceStreamEvent(
                                    request_ref=request.request_ref, model_id=request.model_id,
                                    event_type=InferenceStreamEventType.TEXT_DELTA,
                                    received_at=datetime.now(timezone.utc),
                                    provider_request_ref=provider_request_ref, text_delta=text_delta,
                                )
                        if _field(choice, "finish_reason") is not None:
                            finish_reason = _field(choice, "finish_reason")
                input_tokens = _field(usage_payload, "prompt_tokens")
                output_tokens = _field(usage_payload, "completion_tokens")
            else:
                stream = self.client.responses.create(
                    model=descriptor.provider_model_ref,
                    input=request.context.text,
                    max_output_tokens=request.max_output_tokens,
                    stream=True,
                    timeout=timeout,
                )
                provider_request_ref = None
                finish_reason = None
                usage_payload = None
                completed = False
                for item in stream:
                    self._check_stream_liveness(request)
                    event_type = _field(item, "type")
                    if event_type == "response.output_text.delta":
                        text_delta = _field(item, "delta")
                        if not isinstance(text_delta, str):
                            raise ProviderProtocolError("Responses text delta is invalid")
                        if text_delta:
                            yield InferenceStreamEvent(
                                request_ref=request.request_ref, model_id=request.model_id,
                                event_type=InferenceStreamEventType.TEXT_DELTA,
                                received_at=datetime.now(timezone.utc),
                                provider_request_ref=provider_request_ref, text_delta=text_delta,
                            )
                    elif event_type == "response.output_item.added":
                        output_item = _field(item, "item") or {}
                        if _field(output_item, "type") == "function_call":
                            raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
                    elif event_type in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
                        raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
                    elif event_type in ("response.failed", "response.incomplete", "error"):
                        raise ProviderProtocolError("Responses stream terminated without a completed response")
                    elif event_type == "response.completed":
                        completed_response = _field(item, "response")
                        provider_request_ref = _field(completed_response, "id")
                        finish_reason = _field(completed_response, "status") or "completed"
                        usage_payload = _field(completed_response, "usage")
                        completed = True
                        break
                if not completed:
                    raise ProviderProtocolError("Responses stream ended without response.completed")
                input_tokens = _field(usage_payload, "input_tokens")
                output_tokens = _field(usage_payload, "output_tokens")

            if not isinstance(provider_request_ref, str) or not provider_request_ref.strip():
                raise ProviderProtocolError("provider stream has no request identifier")
            if not isinstance(finish_reason, str) or not finish_reason.strip():
                raise ProviderProtocolError("provider stream has no finish reason")
            for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ProviderProtocolError(f"provider stream has invalid {name}")
            self._check_stream_liveness(request)
            now = datetime.now(timezone.utc)
            usage = TokenUsageRecord(
                provider_ref=self.provider_ref, model_ref=descriptor.provider_model_ref,
                request_ref=request.request_ref, input_tokens=input_tokens, output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens, source=TokenUsageSource.PROVIDER_REPORTED,
                observed_at=now,
            )
            yield InferenceStreamEvent(
                request_ref=request.request_ref, model_id=request.model_id,
                event_type=InferenceStreamEventType.COMPLETED, received_at=now,
                provider_request_ref=provider_request_ref, finish_reason=finish_reason, usage=usage,
            )
        except Exception as exc:
            mapped = self._map_sdk_error(exc)
            if mapped is not None:
                raise mapped from None
            raise
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    def discover_models(self, *, max_models: int) -> ProviderModelInventory:
        """Use the shared bounded read-only inventory contract; no inference probe is issued."""
        return OpenAICompatibleProvider(
            self.provider_ref, self.profile,
        ).discover_models(max_models=max_models)

    def generate(self, descriptor: ModelDescriptor, request: InferenceRequest) -> InferenceResponse:
        self._check_request(descriptor, request)
        if descriptor.provider_ref != self.provider_ref:
            raise ValueError("model descriptor provider_ref does not match this adapter")
        if request.max_output_tokens > descriptor.max_output_tokens:
            raise ValueError("requested output exceeds the model descriptor limit")
        if not set(request.required_capabilities).issubset(self.profile.capabilities):
            raise UnsupportedProviderCapability("endpoint profile does not support the requested capability")
        if request.structured_output is not None:
            if ModelCapability.STRUCTURED_OUTPUT not in descriptor.capabilities:
                raise UnsupportedProviderCapability("model descriptor does not advertise structured output")
            from age_new.structured_output import validate_schema
            validate_schema(request.structured_output)
        validate_vision_request(self.profile, descriptor, request)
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
