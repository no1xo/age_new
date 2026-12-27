"""OpenAI API-compatible text inference adapter (Chat Completions and Responses)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import json
import socket
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
import ipaddress

from age_new.provider_discovery import (
    ProviderDiscoveryProtocolError,
    ProviderModelInventory,
    parse_provider_model_inventory,
)
from age_new.model_registry import (
    InferenceRequest,
    InferenceResponse,
    InferenceStreamEvent,
    InferenceStreamEventType,
    ModelCapability,
    ModelDescriptor,
    ModelModality,
    ToolCallProposal,
)
from age_new.cancellation import InferenceCancelled
from age_new.provider_errors import ProviderFailure
from age_new.openai_tool_history import (
    chat_completion_history_messages, responses_api_followup_items,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class OpenAICompatibleAPI(StrEnum):
    CHAT_COMPLETIONS = "chat_completions"
    RESPONSES = "responses"


class ProviderConfigurationError(ValueError):
    """The endpoint profile is invalid or unsafe."""


class UnsupportedProviderCapability(ProviderFailure):
    """The selected endpoint does not advertise a requested capability."""


class ProviderTransportError(ProviderFailure):
    """The provider endpoint could not be reached within configured bounds."""


class ProviderHTTPError(ProviderFailure):
    """The endpoint returned a non-success HTTP status."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.retryable = status_code in (408, 409, 425, 429) or status_code >= 500
        super().__init__(f"provider endpoint returned HTTP {status_code}")


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ProviderProtocolError(ProviderFailure):
    """The endpoint response did not match the selected API contract."""


@dataclass(frozen=True, slots=True)
class OpenAICompatibleEndpointProfile:
    """Explicit endpoint/API/capability profile; no API dialect is guessed."""

    endpoint_url: str
    api: OpenAICompatibleAPI
    capabilities: tuple[ModelCapability, ...] = (ModelCapability.TEXT_GENERATION,)
    api_key: str | None = field(default=None, repr=False, compare=False)
    timeout_seconds: float = 30.0
    max_response_bytes: int = 4 * 1024 * 1024
    max_images: int | None = None
    max_image_bytes: int | None = None
    max_total_image_bytes: int | None = None
    supports_previous_response_id: bool = False

    @property
    def models_url(self) -> str:
        suffix = (
            "/chat/completions"
            if self.api is OpenAICompatibleAPI.CHAT_COMPLETIONS
            else "/responses"
        )
        if not self.endpoint_url.endswith(suffix):
            raise ValueError("endpoint URL does not have a derivable OpenAI-compatible API suffix")
        return self.endpoint_url[:-len(suffix)] + "/models"

    @classmethod
    def from_base_url(
        cls,
        base_url: str,
        api: OpenAICompatibleAPI,
        **options: Any,
    ) -> "OpenAICompatibleEndpointProfile":
        """Build an endpoint profile from an OpenAI-style /v1 base URL."""
        if not isinstance(base_url, str) or not base_url.strip():
            raise ProviderConfigurationError("base_url must be non-empty")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ProviderConfigurationError(
                "base_url must be an absolute HTTP(S) URL without credentials, query or fragment"
            )
        suffix = (
            "/chat/completions"
            if api is OpenAICompatibleAPI.CHAT_COMPLETIONS
            else "/responses"
            if api is OpenAICompatibleAPI.RESPONSES
            else None
        )
        if suffix is None:
            raise TypeError("api must be OpenAICompatibleAPI")
        path = parsed.path.rstrip("/")
        if path.endswith(("/chat/completions", "/responses")):
            raise ProviderConfigurationError("base_url must identify an API base, not a completed endpoint")
        endpoint_url = f"{base_url.rstrip('/')}{suffix}"
        return cls(endpoint_url=endpoint_url, api=api, **options)

    def __post_init__(self) -> None:
        if not isinstance(self.endpoint_url, str) or not self.endpoint_url.strip():
            raise ProviderConfigurationError("endpoint_url must be non-empty")
        parsed = urlsplit(self.endpoint_url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ProviderConfigurationError("endpoint_url must be an absolute HTTP(S) URL")
        if parsed.username is not None or parsed.password is not None or parsed.fragment:
            raise ProviderConfigurationError("endpoint_url must not embed credentials or a fragment")
        if parsed.scheme == "http":
            host = parsed.hostname.lower()
            is_loopback = host == "localhost"
            try:
                is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
            if not is_loopback:
                raise ProviderConfigurationError("non-loopback endpoints must use HTTPS")
        if not isinstance(self.api, OpenAICompatibleAPI):
            raise TypeError("api must be OpenAICompatibleAPI")
        if not isinstance(self.supports_previous_response_id, bool):
            raise TypeError("supports_previous_response_id must be bool")
        if self.supports_previous_response_id and self.api is not OpenAICompatibleAPI.RESPONSES:
            raise ValueError("previous_response_id support applies only to the Responses API")
        capabilities = tuple(self.capabilities)
        if not capabilities or any(not isinstance(item, ModelCapability) for item in capabilities):
            raise ValueError("capabilities must contain typed ModelCapability values")
        if len(capabilities) != len(set(capabilities)):
            raise ValueError("capabilities must be unique")
        if any(item not in {ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING, ModelCapability.STREAMING, ModelCapability.STRUCTURED_OUTPUT, ModelCapability.VISION} for item in capabilities):
            raise ValueError("this adapter version supports text_generation, tool_calling, streaming, structured_output and vision only")
        if ModelCapability.TEXT_GENERATION not in capabilities:
            raise ValueError("text_generation capability is required")
        if self.supports_previous_response_id and ModelCapability.TOOL_CALLING not in capabilities:
            raise ValueError("previous_response_id support requires the tool_calling capability")
        object.__setattr__(self, "capabilities", capabilities)
        if self.api_key is not None and (not isinstance(self.api_key, str) or not self.api_key.strip()):
            raise ValueError("api_key must be non-empty when supplied")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if isinstance(self.max_response_bytes, bool) or not isinstance(self.max_response_bytes, int) or self.max_response_bytes < 1:
            raise ValueError("max_response_bytes must be a positive integer")
        image_limits = (self.max_images, self.max_image_bytes, self.max_total_image_bytes)
        if ModelCapability.VISION in capabilities:
            if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in image_limits):
                raise ValueError("vision profiles require explicit positive max_images, max_image_bytes and max_total_image_bytes")
            if self.max_total_image_bytes < self.max_image_bytes:
                raise ValueError("max_total_image_bytes must be at least max_image_bytes")
        elif any(value is not None for value in image_limits):
            raise ValueError("image limits may only be configured when vision capability is enabled")


def validate_vision_request(
    profile: OpenAICompatibleEndpointProfile,
    descriptor: ModelDescriptor,
    request: InferenceRequest,
) -> None:
    """Enforce explicit model, endpoint and deployment image limits."""
    if not request.images:
        return
    budgeted_window = (
        request.context.available_input_tokens
        + request.image_token_budget
        + request.context.reserved_output_tokens
        + request.context.safety_margin_tokens
    )
    if budgeted_window > descriptor.context_window_tokens:
        raise ValueError("text, image, output and safety budgets exceed the model context window")
    if ModelCapability.VISION not in descriptor.capabilities or ModelModality.IMAGE not in descriptor.input_modalities:
        raise UnsupportedProviderCapability("model descriptor does not support image input")
    if ModelCapability.VISION not in profile.capabilities:
        raise UnsupportedProviderCapability("endpoint profile does not support vision")
    if len(request.images) > profile.max_images:
        raise UnsupportedProviderCapability("request exceeds configured maximum image count")
    total_bytes = 0
    for image in request.images:
        if image.byte_size > profile.max_image_bytes:
            raise UnsupportedProviderCapability("an image exceeds configured per-image byte limit")
        total_bytes += image.byte_size
    if total_bytes > profile.max_total_image_bytes:
        raise UnsupportedProviderCapability("request exceeds configured total image byte limit")


class OpenAICompatibleProvider:
    """Bounded OpenAI-compatible provider for text, JSON Schema and verified image inputs.

    Native tool calls remain inert proposals; streaming tool calls and vision
    streaming are deliberately unsupported in this adapter version.
    """

    def __init__(self, provider_ref: str, profile: OpenAICompatibleEndpointProfile) -> None:
        if not isinstance(provider_ref, str) or not provider_ref.strip():
            raise ValueError("provider_ref must be non-empty")
        if not isinstance(profile, OpenAICompatibleEndpointProfile):
            raise TypeError("profile must be OpenAICompatibleEndpointProfile")
        self.provider_ref = provider_ref
        self.profile = profile

    @property
    def capabilities(self) -> tuple[ModelCapability, ...]:
        return self.profile.capabilities

    @staticmethod
    def _required_int(value: Any, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ProviderProtocolError(f"provider response has invalid {name}")
        return value

    def _request_payload(self, descriptor: ModelDescriptor, request: InferenceRequest) -> dict[str, Any]:
        if not set(request.required_capabilities).issubset(self.profile.capabilities):
            raise UnsupportedProviderCapability("endpoint profile does not support the requested capability")
        if request.tools and ModelCapability.TOOL_CALLING not in self.profile.capabilities:
            raise UnsupportedProviderCapability("endpoint profile does not support tool calling")
        validate_vision_request(self.profile, descriptor, request)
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
            body: dict[str, Any] = {
                "model": descriptor.provider_model_ref,
                "messages": messages,
                "max_tokens": request.max_output_tokens,
                "stream": False,
            }
            if request.structured_output is not None:
                spec = request.structured_output
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": spec.name, "strict": spec.strict, "schema": spec.schema()},
                }
            if request.tools:
                body["tools"] = [{
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": tool.schema()},
                } for tool in request.tools]
                body["tool_choice"] = request.tool_choice
            return body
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
        body = {
            "model": descriptor.provider_model_ref,
            "input": input_items,
            "max_output_tokens": request.max_output_tokens,
            "stream": False,
        }
        if previous_response_id is not None:
            body["previous_response_id"] = previous_response_id
        if request.structured_output is not None:
            spec = request.structured_output
            body["text"] = {
                "format": {"type": "json_schema", "name": spec.name, "strict": spec.strict, "schema": spec.schema()},
            }
        if request.tools:
            body["tools"] = [{
                "type": "function", "name": tool.name, "description": tool.description,
                "parameters": tool.schema(), "strict": False,
            } for tool in request.tools]
            body["tool_choice"] = request.tool_choice
        return body

    def _parse_response(
        self, payload: Any, headers: Any, descriptor: ModelDescriptor, request: InferenceRequest,
    ) -> InferenceResponse:
        if not isinstance(payload, dict):
            raise ProviderProtocolError("provider response must be a JSON object")
        tool_calls: list[ToolCallProposal] = []
        try:
            if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
                choices = payload["choices"]
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    raise ProviderProtocolError("Chat Completions response has no choice")
                message = choices[0]["message"]
                if not isinstance(message, dict):
                    raise ProviderProtocolError("Chat Completions response message is invalid")
                output_text = message.get("content") or ""
                if not isinstance(output_text, str):
                    raise ProviderProtocolError("Chat Completions message content is invalid")
                raw_calls = message.get("tool_calls") or []
                if not isinstance(raw_calls, list):
                    raise ProviderProtocolError("Chat Completions tool_calls must be an array")
                for item in raw_calls:
                    if not isinstance(item, dict) or not isinstance(item.get("function"), dict):
                        raise ProviderProtocolError("Chat Completions tool call is malformed")
                    function = item["function"]
                    tool_calls.append(ToolCallProposal(item.get("id"), function.get("name"), function.get("arguments")))
                finish_reason = choices[0].get("finish_reason")
                usage = payload["usage"]
                input_tokens = self._required_int(usage["prompt_tokens"], "prompt_tokens")
                output_tokens = self._required_int(usage["completion_tokens"], "completion_tokens")
            else:
                output_text = payload.get("output_text")
                raw_output = payload.get("output")
                if not isinstance(raw_output, list) and output_text is None:
                    raise ProviderProtocolError("Responses response has no output")
                chunks = []
                for item in raw_output or []:
                    if not isinstance(item, dict):
                        raise ProviderProtocolError("Responses output item must be an object")
                    if item.get("type") == "function_call":
                        tool_calls.append(ToolCallProposal(item.get("call_id"), item.get("name"), item.get("arguments"), item.get("id")))
                    for part in item.get("content", []):
                        if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                            chunks.append(part["text"])
                if output_text is None:
                    output_text = "".join(chunks)
                if not isinstance(output_text, str):
                    raise ProviderProtocolError("Responses response has invalid text output")
                finish_reason = payload.get("status") or "completed"
                usage = payload["usage"]
                input_tokens = self._required_int(usage["input_tokens"], "input_tokens")
                output_tokens = self._required_int(usage["output_tokens"], "output_tokens")
        except ProviderProtocolError:
            raise
        except (KeyError, TypeError, ValueError):
            raise ProviderProtocolError("provider response is missing required fields or contains invalid tool calls") from None
        structured_output = None
        if request.structured_output is not None:
            try:
                if len(output_text.encode("utf-8")) > self.profile.max_response_bytes:
                    raise ProviderProtocolError("provider structured output exceeds configured size limit")
                structured_output = json.loads(output_text)
            except (TypeError, json.JSONDecodeError, RecursionError):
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
        if not isinstance(finish_reason, str) or not finish_reason.strip():
            raise ProviderProtocolError("provider response has no finish reason")
        provider_request_ref = payload.get("id") or headers.get("x-request-id")
        if not isinstance(provider_request_ref, str) or not provider_request_ref.strip():
            raise ProviderProtocolError("provider response has no request identifier")
        now = datetime.now(timezone.utc)
        record = TokenUsageRecord(
            provider_ref=self.provider_ref, model_ref=descriptor.provider_model_ref,
            request_ref=request.request_ref, input_tokens=input_tokens, output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens, source=TokenUsageSource.PROVIDER_REPORTED,
            observed_at=now,
        )
        return InferenceResponse(
            request_ref=request.request_ref, model_id=request.model_id,
            provider_request_ref=provider_request_ref, output_text=output_text,
            finish_reason=finish_reason, usage=record, received_at=now,
            tool_calls=tuple(tool_calls), structured_output=structured_output,
        )


    @staticmethod
    def _check_stream_liveness(request: InferenceRequest) -> None:
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        if request.deadline_at is not None and datetime.now(timezone.utc) >= request.deadline_at:
            raise InferenceCancelled("inference deadline has expired")

    def _iter_sse_data(self, response: Any, request: InferenceRequest):
        """Parse bounded SSE data fields without buffering the complete response."""
        total_bytes = 0
        data_lines: list[str] = []
        while True:
            self._check_stream_liveness(request)
            remaining = self.profile.max_response_bytes - total_bytes
            line = response.readline(remaining + 1)
            if not line:
                if data_lines:
                    yield "\n".join(data_lines)
                return
            if len(line) > remaining:
                raise ProviderProtocolError("provider stream exceeds configured size limit")
            total_bytes += len(line)
            try:
                decoded = line.decode("utf-8")
            except UnicodeDecodeError:
                raise ProviderProtocolError("provider stream contains invalid UTF-8") from None
            if decoded in ("\n", "\r\n", "\r"):
                if data_lines:
                    yield "\n".join(data_lines)
                    data_lines.clear()
            elif decoded.startswith(":"):
                continue
            elif decoded.startswith("data:"):
                data_lines.append(decoded[5:].lstrip(" ").rstrip("\r\n"))

    def stream(self, descriptor: ModelDescriptor, request: InferenceRequest):
        """Yield text deltas and one terminal usage event from an SSE endpoint."""
        if not isinstance(descriptor, ModelDescriptor) or not isinstance(request, InferenceRequest):
            raise TypeError("descriptor and request must use the typed inference contracts")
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

        payload = self._request_payload(descriptor, request)
        payload["stream"] = True
        if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
            payload["stream_options"] = {"include_usage": True}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.profile.api_key is not None:
            headers["Authorization"] = f"Bearer {self.profile.api_key}"
        http_request = Request(self.profile.endpoint_url, data=body, headers=headers, method="POST")

        try:
            with urlopen(http_request, timeout=timeout) as response:
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type != "text/event-stream":
                    raise ProviderProtocolError("provider did not return an event stream")
                provider_request_ref = response.headers.get("x-request-id")
                finish_reason = None
                usage_payload = None
                terminal_seen = False

                if self.profile.api is OpenAICompatibleAPI.CHAT_COMPLETIONS:
                    done_seen = False
                    for data in self._iter_sse_data(response, request):
                        if data == "[DONE]":
                            done_seen = True
                            break
                        try:
                            item = json.loads(data)
                        except json.JSONDecodeError:
                            raise ProviderProtocolError("provider stream event is not valid JSON") from None
                        if not isinstance(item, dict):
                            raise ProviderProtocolError("provider stream event must be an object")
                        item_id = item.get("id")
                        if item_id is not None:
                            provider_request_ref = item_id
                        if "usage" in item and item["usage"] is not None:
                            usage_payload = item["usage"]
                        choices = item.get("choices", [])
                        if not isinstance(choices, list):
                            raise ProviderProtocolError("Chat Completions stream choices must be an array")
                        if choices:
                            choice = choices[0]
                            if not isinstance(choice, dict):
                                raise ProviderProtocolError("Chat Completions stream choice is invalid")
                            delta = choice.get("delta") or {}
                            if not isinstance(delta, dict):
                                raise ProviderProtocolError("Chat Completions stream delta is invalid")
                            if delta.get("tool_calls"):
                                raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
                            text_delta = delta.get("content")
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
                            if choice.get("finish_reason") is not None:
                                finish_reason = choice["finish_reason"]
                    if not done_seen:
                        raise ProviderProtocolError("Chat Completions stream ended without [DONE]")
                    if not isinstance(usage_payload, dict):
                        raise ProviderProtocolError("Chat Completions stream omitted provider usage")
                    if not isinstance(finish_reason, str) or not finish_reason.strip():
                        raise ProviderProtocolError("Chat Completions stream omitted finish reason")
                    input_tokens = self._required_int(usage_payload.get("prompt_tokens"), "prompt_tokens")
                    output_tokens = self._required_int(usage_payload.get("completion_tokens"), "completion_tokens")
                else:
                    for data in self._iter_sse_data(response, request):
                        if data == "[DONE]":
                            break
                        try:
                            item = json.loads(data)
                        except json.JSONDecodeError:
                            raise ProviderProtocolError("Responses stream event is not valid JSON") from None
                        if not isinstance(item, dict):
                            raise ProviderProtocolError("Responses stream event must be an object")
                        event_type = item.get("type")
                        if event_type == "response.output_text.delta":
                            delta = item.get("delta")
                            if not isinstance(delta, str):
                                raise ProviderProtocolError("Responses text delta is invalid")
                            if delta:
                                yield InferenceStreamEvent(
                                    request_ref=request.request_ref, model_id=request.model_id,
                                    event_type=InferenceStreamEventType.TEXT_DELTA,
                                    received_at=datetime.now(timezone.utc),
                                    provider_request_ref=provider_request_ref, text_delta=delta,
                                )
                        elif event_type == "response.output_item.added":
                            output_item = item.get("item") or {}
                            if isinstance(output_item, dict) and output_item.get("type") == "function_call":
                                raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
                        elif event_type in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
                            raise UnsupportedProviderCapability("streaming tool-call proposals are not supported")
                        elif event_type in ("response.failed", "response.incomplete", "error"):
                            raise ProviderProtocolError("Responses stream terminated without a completed response")
                        elif event_type == "response.completed":
                            completed_response = item.get("response")
                            if not isinstance(completed_response, dict):
                                raise ProviderProtocolError("Responses completion event has no response object")
                            provider_request_ref = completed_response.get("id") or provider_request_ref
                            finish_reason = completed_response.get("status") or "completed"
                            usage_payload = completed_response.get("usage")
                            terminal_seen = True
                            break
                    if not terminal_seen:
                        raise ProviderProtocolError("Responses stream ended without response.completed")
                    if not isinstance(usage_payload, dict):
                        raise ProviderProtocolError("Responses stream omitted provider usage")
                    input_tokens = self._required_int(usage_payload.get("input_tokens"), "input_tokens")
                    output_tokens = self._required_int(usage_payload.get("output_tokens"), "output_tokens")

                if not isinstance(provider_request_ref, str) or not provider_request_ref.strip():
                    raise ProviderProtocolError("provider stream has no request identifier")
                if not isinstance(finish_reason, str) or not finish_reason.strip():
                    raise ProviderProtocolError("provider stream has no finish reason")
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
        except HTTPError as exc:
            raise ProviderHTTPError(exc.code) from None
        except (TimeoutError, socket.timeout):
            raise ProviderTransportError("provider stream timed out") from None
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise ProviderTransportError("provider stream timed out") from None
            raise ProviderTransportError("provider endpoint could not be reached") from None
        except OSError:
            raise ProviderTransportError("provider endpoint could not be reached") from None

    def discover_models(self, *, max_models: int) -> ProviderModelInventory:
        """Read the endpoint's model inventory; never probes inference capabilities or registers models."""
        if isinstance(max_models, bool) or not isinstance(max_models, int) or max_models < 1:
            raise ValueError("max_models must be a positive integer")
        headers = {"Accept": "application/json"}
        if self.profile.api_key is not None:
            headers["Authorization"] = f"Bearer {self.profile.api_key}"
        http_request = Request(self.profile.models_url, headers=headers, method="GET")
        try:
            with build_opener(_NoRedirectHandler).open(
                http_request, timeout=self.profile.timeout_seconds,
            ) as response:
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type != "application/json" and not content_type.endswith("+json"):
                    raise ProviderProtocolError("provider model inventory is not JSON")
                content_length = response.headers.get("Content-Length")
                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                        if declared_length < 0 or declared_length > self.profile.max_response_bytes:
                            raise ProviderProtocolError("provider model inventory has invalid or excessive Content-Length")
                    except ValueError:
                        raise ProviderProtocolError("provider model inventory has invalid Content-Length") from None
                raw = response.read(self.profile.max_response_bytes + 1)
                if len(raw) > self.profile.max_response_bytes:
                    raise ProviderProtocolError("provider model inventory exceeds configured size limit")
                provider_request_ref = response.headers.get("x-request-id")
        except HTTPError as exc:
            raise ProviderHTTPError(exc.code) from None
        except (TimeoutError, socket.timeout):
            raise ProviderTransportError("provider model discovery timed out") from None
        except URLError:
            raise ProviderTransportError("provider model discovery transport failed") from None
        except OSError:
            raise ProviderTransportError("provider model discovery transport failed") from None

        try:
            return parse_provider_model_inventory(
                raw,
                provider_ref=self.provider_ref,
                max_models=max_models,
                max_payload_bytes=self.profile.max_response_bytes,
                provider_request_ref=provider_request_ref,
            )
        except ProviderDiscoveryProtocolError as exc:
            raise ProviderProtocolError(str(exc)) from None

    def generate(self, descriptor: ModelDescriptor, request: InferenceRequest) -> InferenceResponse:
        if not isinstance(descriptor, ModelDescriptor) or not isinstance(request, InferenceRequest):
            raise TypeError("descriptor and request must use the typed inference contracts")
        if descriptor.provider_ref != self.provider_ref:
            raise ValueError("model descriptor provider_ref does not match this adapter")
        if request.max_output_tokens > descriptor.max_output_tokens:
            raise ValueError("requested output exceeds the model descriptor limit")
        if request.structured_output is not None:
            if ModelCapability.STRUCTURED_OUTPUT not in descriptor.capabilities:
                raise UnsupportedProviderCapability("model descriptor does not advertise structured output")
            from age_new.structured_output import validate_schema
            validate_schema(request.structured_output)
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        now = datetime.now(timezone.utc)
        timeout = self.profile.timeout_seconds
        if request.deadline_at is not None:
            remaining = (request.deadline_at - now).total_seconds()
            if remaining <= 0:
                from age_new.cancellation import InferenceCancelled
                raise InferenceCancelled("inference deadline has expired")
            timeout = min(timeout, remaining)

        body = json.dumps(self._request_payload(descriptor, request), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.profile.api_key is not None:
            headers["Authorization"] = f"Bearer {self.profile.api_key}"
        http_request = Request(self.profile.endpoint_url, data=body, headers=headers, method="POST")
        try:
            with urlopen(http_request, timeout=timeout) as response:
                content_length = response.headers.get("Content-Length")
                if content_length is not None:
                    try:
                        if int(content_length) > self.profile.max_response_bytes:
                            raise ProviderProtocolError("provider response exceeds configured size limit")
                    except ValueError:
                        raise ProviderProtocolError("provider response has invalid Content-Length") from None
                raw = response.read(self.profile.max_response_bytes + 1)
                if len(raw) > self.profile.max_response_bytes:
                    raise ProviderProtocolError("provider response exceeds configured size limit")
                response_headers = response.headers
        except HTTPError as exc:
            raise ProviderHTTPError(exc.code) from None
        except (TimeoutError, socket.timeout):
            raise ProviderTransportError("provider request timed out") from None
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise ProviderTransportError("provider request timed out") from None
            raise ProviderTransportError("provider endpoint could not be reached") from None
        except OSError:
            raise ProviderTransportError("provider endpoint could not be reached") from None

        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        if request.deadline_at is not None and datetime.now(timezone.utc) >= request.deadline_at:
            from age_new.cancellation import InferenceCancelled
            raise InferenceCancelled("inference deadline has expired")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ProviderProtocolError("provider response is not valid UTF-8 JSON") from None
        return self._parse_response(payload, response_headers, descriptor, request)
