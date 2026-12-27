import json
from hashlib import sha256
from dataclasses import replace
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceRequest, InferenceStreamEventType, ModelCapability, ModelDescriptor, ModelModality,
    ToolCallProposal, ToolCallResult, ToolCallRound, ToolDefinition, inference_context_sha256,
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

    def provider(self, api=OpenAICompatibleAPI.CHAT_COMPLETIONS, endpoint_url=None, **kwargs):
        profile = OpenAICompatibleEndpointProfile(
            endpoint_url=endpoint_url or self.url,
            api=api,
            **kwargs,
        )
        return OpenAICompatibleProvider("openai-local", profile)

    def _tool_history_request(self):
        tool = ToolDefinition.from_schema(
            "lookup", {
                "type": "object", "properties": {"key": {"type": "string"}},
                "required": ["key"], "additionalProperties": False,
            },
        )
        proposal = ToolCallProposal("call-history-1", "lookup", '{"key":"alpha"}')
        result_ref = "sha256:" + "a" * 64
        result = ToolCallResult(
            proposal.call_id, proposal.name,
            json.dumps({"result": {"value": 7}, "result_ref": result_ref}),
            result_ref,
        )
        history = ToolCallRound(
            "Calling lookup.", (proposal,), (result,), "resp-history-1",
            inference_context_sha256(self.context),
        )
        history_text = history.budget_text()
        history_context = replace(
            self.context,
            input_tokens=self.context.input_tokens + 1,
            supplemental_input_tokens=1,
            supplemental_input_sha256=sha256(history_text.encode("utf-8")).hexdigest(),
        )
        return InferenceRequest(
            "request-history", self.model.model_id, history_context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,), tool_history=(history,),
        )

    def test_chat_completions_serializes_correlated_tool_history(self):
        provider = self.provider(capabilities=(
            ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
        ))
        payload = provider._request_payload(self.model, self._tool_history_request())
        self.assertEqual(payload["messages"][1]["role"], "assistant")
        self.assertEqual(payload["messages"][1]["content"], "Calling lookup.")
        self.assertEqual(
            payload["messages"][1]["tool_calls"][0],
            {
                "id": "call-history-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"key":"alpha"}'},
            },
        )
        self.assertEqual(payload["messages"][2]["role"], "tool")
        self.assertEqual(payload["messages"][2]["tool_call_id"], "call-history-1")
        self.assertIn('"result_ref":"sha256:' + "a" * 64, payload["messages"][2]["content"])

    def test_responses_api_serializes_function_call_and_correlated_output(self):
        provider = self.provider(
            api=OpenAICompatibleAPI.RESPONSES,
            endpoint_url=self.url.replace("/chat/completions", "/responses"),
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            supports_previous_response_id=True,
        )
        payload = provider._request_payload(self.model, self._tool_history_request())
        self.assertEqual(payload["previous_response_id"], "resp-history-1")
        self.assertEqual(payload["input"][0]["type"], "function_call_output")
        self.assertEqual(payload["input"][0]["call_id"], "call-history-1")
        self.assertIn('"result_ref":"sha256:' + "a" * 64, payload["input"][0]["output"])

    def test_responses_tool_history_requires_explicit_previous_response_support(self):
        provider = self.provider(
            api=OpenAICompatibleAPI.RESPONSES,
            endpoint_url=self.url.replace("/chat/completions", "/responses"),
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        with self.assertRaises(UnsupportedProviderCapability):
            provider._request_payload(self.model, self._tool_history_request())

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
                "id": "fc_resp_item_1", "type": "function_call", "call_id": "call_resp_1",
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
        self.assertEqual(result.tool_calls[0].provider_item_ref, "fc_resp_item_1")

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


if __name__ == "__main__":
    unittest.main()
