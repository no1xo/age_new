import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceRequest, InferenceStreamEventType, ModelCapability, ModelDescriptor, ModelModality, StructuredOutputSpec,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI, OpenAICompatibleEndpointProfile,
    OpenAICompatibleProvider, ProviderConfigurationError,
    ProviderHTTPError, ProviderProtocolError, ProviderTransportError,
    UnsupportedProviderCapability,
)


class _FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.request_body = self.rfile.read(length)
        self.server.authorization = self.headers.get("Authorization")
        if self.server.delay:
            time.sleep(self.server.delay)
        body = self.server.response_body
        self.send_response(self.server.status_code)
        self.send_header("Content-Type", self.server.response_content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("x-request-id", "header-request-id")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        return


class OpenAICompatibleProviderTests(unittest.TestCase):
    def setUp(self):
        self.server = _FixtureServer(("127.0.0.1", 0), _Handler)
        self.server.response_body = b"{}"
        self.server.response_content_type = "application/json"
        self.server.status_code = 200
        self.server.delay = 0
        self.server.request_body = b""
        self.server.authorization = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions"
        self.model = ModelDescriptor(
            ModelId("model-a"), "openai-local", "local-model", 4096, 512,
            "test-tokenizer-v1", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="[[RUNTIME:system]]\nAnswer precisely.",
            included_segment_ids=("system",), omitted_segment_ids=(),
            included_evidence_ids=(), omitted_evidence_ids=(),
            included_source_refs=(), omitted_source_refs=(),
            input_tokens=8, available_input_tokens=3500,
            reserved_output_tokens=128, safety_margin_tokens=16,
            tokenizer_id="test-tokenizer-v1", token_count_exact=True,
            complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest("request-1", self.model.model_id, self.context, 128)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def provider(self, api=OpenAICompatibleAPI.CHAT_COMPLETIONS, **kwargs):
        profile = OpenAICompatibleEndpointProfile(
            endpoint_url=self.url,
            api=api,
            **kwargs,
        )
        return OpenAICompatibleProvider("openai-local", profile)

    def test_chat_completions_maps_request_and_normalizes_provider_usage(self):
        self.server.response_body = json.dumps({
            "id": "chatcmpl-123",
            "choices": [{"message": {"role": "assistant", "content": "Verified answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }).encode()
        provider = self.provider(api_key="fixture-secret")
        result = provider.generate(self.model, self.request)

        sent = json.loads(self.server.request_body)
        self.assertEqual(sent["model"], "local-model")
        self.assertEqual(sent["messages"][0]["content"], self.context.text)
        self.assertEqual(sent["max_tokens"], 128)
        self.assertFalse(sent["stream"])
        self.assertEqual(self.server.authorization, "Bearer fixture-secret")
        self.assertEqual(result.output_text, "Verified answer")
        self.assertEqual(result.provider_request_ref, "chatcmpl-123")
        self.assertEqual(result.usage.input_tokens, 11)
        self.assertEqual(result.usage.output_tokens, 7)
        self.assertEqual(result.usage.total_tokens, 18)
        self.assertEqual(result.usage.provider_ref, "openai-local")
        self.assertEqual(result.usage.model_ref, "local-model")
        self.assertEqual(result.usage.request_ref, "request-1")

    def test_responses_api_maps_input_and_reads_output_content(self):
        self.server.response_body = json.dumps({
            "id": "resp-123",
            "status": "completed",
            "output": [{
                "type": "message",
                "content": [{"type": "output_text", "text": "Responses API answer"}],
            }],
            "usage": {"input_tokens": 13, "output_tokens": 5, "total_tokens": 18},
        }).encode()
        provider = self.provider(api=OpenAICompatibleAPI.RESPONSES)
        result = provider.generate(self.model, self.request)

        sent = json.loads(self.server.request_body)
        self.assertEqual(sent["input"], self.context.text)
        self.assertEqual(sent["max_output_tokens"], 128)
        self.assertEqual(result.output_text, "Responses API answer")
        self.assertEqual(result.finish_reason, "completed")
        self.assertEqual(result.usage.total_tokens, 18)

    def test_responses_api_accepts_output_text_shortcut(self):
        self.server.response_body = json.dumps({
            "id": "resp-456", "status": "completed", "output_text": "shortcut",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }).encode()
        result = self.provider(api=OpenAICompatibleAPI.RESPONSES).generate(self.model, self.request)
        self.assertEqual(result.output_text, "shortcut")

    def test_http_error_is_typed_and_does_not_expose_response_body_or_secret(self):
        self.server.status_code = 429
        self.server.response_body = b'{"error":"fixture-secret must not be surfaced"}'
        with self.assertRaises(ProviderHTTPError) as raised:
            self.provider(api_key="fixture-secret").generate(self.model, self.request)
        self.assertEqual(raised.exception.status_code, 429)
        self.assertTrue(raised.exception.retryable)
        self.assertNotIn("fixture-secret", str(raised.exception))

    def test_authentication_failure_is_typed_and_does_not_expose_credentials(self):
        self.server.status_code = 401
        self.server.response_body = b'{"error":"fixture-secret rejected"}'
        with self.assertRaises(ProviderHTTPError) as raised:
            self.provider(api_key="fixture-secret").generate(self.model, self.request)
        self.assertEqual(raised.exception.status_code, 401)
        self.assertFalse(raised.exception.retryable)
        self.assertNotIn("fixture-secret", str(raised.exception))

    def test_malformed_response_is_rejected(self):
        self.server.response_body = b'{"choices":[]}'
        with self.assertRaises(ProviderProtocolError):
            self.provider().generate(self.model, self.request)

    def test_invalid_usage_is_rejected(self):
        self.server.response_body = json.dumps({
            "id": "id", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": -1, "completion_tokens": 2},
        }).encode()
        with self.assertRaises(ProviderProtocolError):
            self.provider().generate(self.model, self.request)

    def test_response_size_limit_is_enforced(self):
        self.server.response_body = b'{"padding":"' + (b"x" * 100) + b'"}'
        provider = self.provider(max_response_bytes=32)
        with self.assertRaises(ProviderProtocolError):
            provider.generate(self.model, self.request)

    def test_timeout_is_typed(self):
        self.server.delay = 0.15
        provider = self.provider(timeout_seconds=0.02)
        with self.assertRaises(ProviderTransportError):
            provider.generate(self.model, self.request)

    def test_pre_cancelled_request_never_contacts_endpoint(self):
        token = CancellationToken()
        token.cancel("test cancellation")
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context, 128,
            cancellation_token=token,
        )
        with self.assertRaises(InferenceCancelled):
            self.provider().generate(self.model, request)
        self.assertEqual(self.server.request_body, b"")

    def test_unsupported_capability_is_rejected_before_network_call(self):
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        with self.assertRaises(UnsupportedProviderCapability):
            self.provider().generate(self.model, request)
        self.assertEqual(self.server.request_body, b"")

    def test_remote_plain_http_and_embedded_credentials_are_rejected(self):
        with self.assertRaises(ProviderConfigurationError):
            OpenAICompatibleEndpointProfile("http://example.com/v1/chat/completions", OpenAICompatibleAPI.CHAT_COMPLETIONS)
        with self.assertRaises(ProviderConfigurationError):
            OpenAICompatibleEndpointProfile("https://user:pass@example.com/v1/chat/completions", OpenAICompatibleAPI.CHAT_COMPLETIONS)


    def test_chat_completions_returns_untrusted_tool_call_proposal(self):
        self.server.response_body = json.dumps({
            "id": "chat-tool-1",
            "choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_weather_1", "type": "function", "function": {
                    "name": "get_weather", "arguments": "{\"city\":\"Paris\"}",
                }}],
            }, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        }).encode()
        tool = __import__("age_new.model_registry", fromlist=["ToolDefinition"]).ToolDefinition.from_schema(
            "get_weather", {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        )
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,),
        )
        profile = OpenAICompatibleEndpointProfile(
            endpoint_url=self.url, api=OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        result = OpenAICompatibleProvider("openai-local", profile).generate(self.model, request)
        sent = json.loads(self.server.request_body)
        self.assertEqual(sent["tools"][0]["function"]["name"], "get_weather")
        self.assertEqual(result.output_text, "")
        self.assertEqual(result.tool_calls[0].call_id, "call_weather_1")
        self.assertEqual(result.tool_calls[0].name, "get_weather")
        self.assertEqual(result.tool_calls[0].arguments_json, '{"city":"Paris"}')

    def test_undeclared_tool_call_is_rejected(self):
        self.server.response_body = json.dumps({
            "id": "chat-tool-2",
            "choices": [{"message": {"content": None, "tool_calls": [{
                "id": "call_1", "function": {"name": "not_declared", "arguments": "{}"},
            }]}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
        }).encode()
        from age_new.model_registry import ToolDefinition
        tool = ToolDefinition.from_schema("allowed", {"type": "object", "properties": {}})
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,),
        )
        profile = OpenAICompatibleEndpointProfile(
            self.url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        with self.assertRaises(ProviderProtocolError):
            OpenAICompatibleProvider("openai-local", profile).generate(self.model, request)


    def test_responses_api_returns_function_call_proposal(self):
        self.server.response_body = json.dumps({
            "id": "resp-tool-1", "status": "completed",
            "output": [{
                "type": "function_call", "call_id": "call_resp_1",
                "name": "lookup", "arguments": "{\"item\":\"book\"}",
            }],
            "usage": {"input_tokens": 10, "output_tokens": 3},
        }).encode()
        from age_new.model_registry import ToolDefinition
        tool = ToolDefinition.from_schema("lookup", {"type": "object", "properties": {"item": {"type": "string"}}})
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,),
        )
        profile = OpenAICompatibleEndpointProfile(
            endpoint_url=self.url, api=OpenAICompatibleAPI.RESPONSES,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        result = OpenAICompatibleProvider("openai-local", profile).generate(self.model, request)
        sent = json.loads(self.server.request_body)
        self.assertEqual(sent["tools"][0]["name"], "lookup")
        self.assertEqual(result.tool_calls[0].call_id, "call_resp_1")
        self.assertEqual(result.tool_calls[0].arguments_json, '{"item":"book"}')

    def _streaming_model(self):
        return ModelDescriptor(
            self.model.model_id, self.model.provider_ref, self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens, self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
            self.model.input_modalities, self.model.output_modalities,
        )

    def _streaming_provider(self, api=OpenAICompatibleAPI.CHAT_COMPLETIONS, **kwargs):
        return OpenAICompatibleProvider(
            "openai-local",
            OpenAICompatibleEndpointProfile(
                endpoint_url=self.url, api=api,
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
                **kwargs,
            ),
        )

    def test_chat_completions_sse_stream_yields_deltas_and_provider_usage(self):
        self.server.response_content_type = "text/event-stream"
        self.server.response_body = (
            b'data: {"id":"chat-stream-1","choices":[{"delta":{"content":"Hel"},"finish_reason":null}]}\n\n'
            b'data: {"id":"chat-stream-1","choices":[{"delta":{"content":"lo"},"finish_reason":null}]}\n\n'
            b'data: {"id":"chat-stream-1","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            b'data: {"id":"chat-stream-1","choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\n'
            b'data: [DONE]\n\n'
        )
        events = list(self._streaming_provider().stream(self._streaming_model(), self.request))
        self.assertEqual(
            [event.text_delta for event in events if event.event_type is InferenceStreamEventType.TEXT_DELTA],
            ["Hel", "lo"],
        )
        terminal = events[-1]
        self.assertIs(terminal.event_type, InferenceStreamEventType.COMPLETED)
        self.assertEqual(terminal.provider_request_ref, "chat-stream-1")
        self.assertEqual(terminal.finish_reason, "stop")
        self.assertEqual(terminal.usage.total_tokens, 6)
        sent = json.loads(self.server.request_body)
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["stream_options"], {"include_usage": True})

    def test_responses_sse_stream_requires_completed_event(self):
        self.server.response_content_type = "text/event-stream"
        self.server.response_body = (
            b'data: {"type":"response.created","response":{"id":"resp-stream-1"}}\n\n'
            b'data: {"type":"response.output_text.delta","delta":"streamed"}\n\n'
            b'data: {"type":"response.completed","response":{"id":"resp-stream-1","status":"completed","usage":{"input_tokens":5,"output_tokens":3}}}\n\n'
        )
        events = list(self._streaming_provider(OpenAICompatibleAPI.RESPONSES).stream(
            self._streaming_model(), self.request,
        ))
        self.assertEqual(events[0].text_delta, "streamed")
        self.assertIs(events[-1].event_type, InferenceStreamEventType.COMPLETED)
        self.assertEqual(events[-1].provider_request_ref, "resp-stream-1")
        self.assertEqual(events[-1].usage.total_tokens, 8)

    def test_chat_stream_without_done_marker_is_rejected(self):
        self.server.response_content_type = "text/event-stream"
        self.server.response_body = (
            b'data: {"id":"chat-stream-2","choices":[{"delta":{"content":"partial"},"finish_reason":"stop"}]}\n\n'
        )
        with self.assertRaises(ProviderProtocolError):
            list(self._streaming_provider().stream(self._streaming_model(), self.request))

    def test_stream_response_size_limit_is_enforced(self):
        self.server.response_content_type = "text/event-stream"
        self.server.response_body = b'data: {"id":"large","choices":[]}\n\n' + (b":" + b"x" * 128 + b"\n")
        with self.assertRaises(ProviderProtocolError):
            list(self._streaming_provider(max_response_bytes=32).stream(
                self._streaming_model(), self.request,
            ))

    def _structured_spec(self):
        return StructuredOutputSpec.from_schema("answer_payload", {
            "type": "object",
            "properties": {
                "answer": {"type": "string"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["answer", "confidence"],
            "additionalProperties": False,
        })

    def _structured_model(self):
        return ModelDescriptor(
            self.model.model_id, self.model.provider_ref, self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens, self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            self.model.input_modalities, self.model.output_modalities,
        )

    def _structured_request(self):
        return InferenceRequest(
            "request-1", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            structured_output=self._structured_spec(),
        )

    def test_chat_completions_sends_strict_json_schema_and_validates_output(self):
        expected = '{"answer":"verified","confidence":0.95}'
        self.server.response_body = json.dumps({
            "id": "chat-structured-1",
            "choices": [{"message": {"role": "assistant", "content": expected}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 6},
        }).encode()
        profile = OpenAICompatibleEndpointProfile(
            self.url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        result = OpenAICompatibleProvider("openai-local", profile).generate(
            self._structured_model(), self._structured_request(),
        )
        sent = json.loads(self.server.request_body)
        self.assertEqual(sent["response_format"]["type"], "json_schema")
        self.assertTrue(sent["response_format"]["json_schema"]["strict"])
        self.assertEqual(result.output_text, expected)

    def test_responses_api_sends_text_json_schema_format(self):
        expected = '{"answer":"responses","confidence":0.8}'
        self.server.response_body = json.dumps({
            "id": "responses-structured-1", "status": "completed",
            "output_text": expected, "output": [],
            "usage": {"input_tokens": 8, "output_tokens": 5},
        }).encode()
        profile = OpenAICompatibleEndpointProfile(
            self.url.replace("/chat/completions", "/responses"), OpenAICompatibleAPI.RESPONSES,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        result = OpenAICompatibleProvider("openai-local", profile).generate(
            self._structured_model(), self._structured_request(),
        )
        sent = json.loads(self.server.request_body)
        self.assertEqual(sent["text"]["format"]["type"], "json_schema")
        self.assertTrue(sent["text"]["format"]["strict"])
        self.assertEqual(result.output_text, expected)

    def test_structured_output_schema_violation_fails_closed(self):
        self.server.response_body = json.dumps({
            "id": "chat-structured-invalid",
            "choices": [{"message": {"content": '{"answer":"missing confidence"}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4},
        }).encode()
        profile = OpenAICompatibleEndpointProfile(
            self.url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        with self.assertRaises(ProviderProtocolError):
            OpenAICompatibleProvider("openai-local", profile).generate(
                self._structured_model(), self._structured_request(),
            )

    def test_structured_output_rejects_non_strict_or_remote_reference_schema(self):
        with self.assertRaises(ValueError):
            StructuredOutputSpec.from_schema("bad", {
                "type": "object", "properties": {"value": {"type": "string"}},
                "required": [], "additionalProperties": True,
            })
        with self.assertRaises(ValueError):
            StructuredOutputSpec.from_schema("bad", {
                "type": "object", "properties": {}, "required": [],
                "additionalProperties": False, "$ref": "https://example.invalid/schema",
            })



if __name__ == "__main__":
    unittest.main()
