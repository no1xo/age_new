"""Exercise the installed official OpenAI SDK against a local HTTP fixture.

No external endpoint, API key, or paid service is used.
"""
import importlib.util
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceRequest, InferenceStreamEventType, ModelCapability, ModelDescriptor, ModelModality, StructuredOutputSpec,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI, OpenAICompatibleEndpointProfile,
)
from age_new.openai_sdk_provider import OpenAISDKProvider


class _FixtureHandler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(size)
        body = json.loads(raw_body)
        type(self).requests.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "body": body,
        })

        if body.get("stream"):
            if self.path.endswith("/chat/completions"):
                events = [
                    {"id": "chatcmpl-stream-fixture", "object": "chat.completion.chunk", "created": 1760000000, "model": "fixture-model",
                     "choices": [{"index": 0, "delta": {"content": "chat "}, "finish_reason": None}]},
                    {"id": "chatcmpl-stream-fixture", "object": "chat.completion.chunk", "created": 1760000000, "model": "fixture-model",
                     "choices": [{"index": 0, "delta": {"content": "stream answer"}, "finish_reason": None}]},
                    {"id": "chatcmpl-stream-fixture", "object": "chat.completion.chunk", "created": 1760000000, "model": "fixture-model",
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                    {"id": "chatcmpl-stream-fixture", "object": "chat.completion.chunk", "created": 1760000000, "model": "fixture-model",
                     "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}},
                ]
                encoded = b"".join(
                    b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
                    for event in events
                ) + b"data: [DONE]\n\n"
            else:
                completed = {
                    "id": "resp-stream-fixture", "object": "response",
                    "created_at": 1760000000, "status": "completed",
                    "error": None, "incomplete_details": None, "model": "fixture-model",
                    "output": [{
                        "id": "msg-stream-fixture", "type": "message",
                        "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "annotations": [], "text": "responses stream answer"}],
                    }],
                    "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                    "top_p": 1.0, "temperature": 1.0, "truncation": "disabled",
                    "usage": {
                        "input_tokens": 8, "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 5, "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 13,
                    },
                    "metadata": {},
                }
                events = [
                    {"type": "response.created", "sequence_number": 0, "response": {
                        "id": "resp-stream-fixture", "object": "response",
                        "created_at": 1760000000, "status": "in_progress",
                        "error": None, "incomplete_details": None, "model": "fixture-model",
                        "output": [], "parallel_tool_calls": False, "tool_choice": "auto",
                        "tools": [], "top_p": 1.0, "temperature": 1.0,
                        "truncation": "disabled", "usage": None, "metadata": {},
                    }},
                    {"type": "response.output_text.delta", "content_index": 0, "item_id": "msg-stream-fixture", "output_index": 0, "sequence_number": 1, "delta": "responses "},
                    {"type": "response.output_text.delta", "content_index": 0, "item_id": "msg-stream-fixture", "output_index": 0, "sequence_number": 2, "delta": "stream answer"},
                    {"type": "response.completed", "sequence_number": 3, "response": completed},
                ]
                encoded = b"".join(
                    b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
                    for event in events
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return

        if body.get("response_format", {}).get("type") == "json_schema":
            output_text = '{"answer":"sdk http fixture","confidence":0.97}'
            if self.path.endswith("/chat/completions"):
                payload = {
                    "id": "chat-structured-http-fixture",
                    "choices": [{"message": {"role": "assistant", "content": output_text}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
                }
            else:
                payload = {
                    "id": "responses-structured-http-fixture", "status": "completed",
                    "output_text": output_text, "output": [],
                    "usage": {"input_tokens": 8, "output_tokens": 5, "total_tokens": 13},
                }
        elif body.get("text", {}).get("format", {}).get("type") == "json_schema":
            output_text = '{"answer":"sdk http fixture","confidence":0.97}'
            payload = {
                "id": "responses-structured-http-fixture", "status": "completed",
                "output_text": output_text, "output": [],
                "usage": {"input_tokens": 8, "output_tokens": 5, "total_tokens": 13},
            }
        elif self.path.endswith("/chat/completions"):
            payload = {
                "id": "chatcmpl-local-fixture",
                "object": "chat.completion",
                "created": 1760000000,
                "model": "fixture-model",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "chat fixture answer"},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": 7,
                    "completion_tokens": 4,
                    "total_tokens": 11,
                },
            }
        elif self.path.endswith("/responses"):
            payload = {
                "id": "resp-local-fixture",
                "object": "response",
                "created_at": 1760000000,
                "status": "completed",
                "error": None,
                "incomplete_details": None,
                "model": "fixture-model",
                "output": [{
                    "id": "msg-local-fixture",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{
                        "type": "output_text",
                        "annotations": [],
                        "text": "responses fixture answer",
                    }],
                }],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "top_p": 1.0,
                "temperature": 1.0,
                "truncation": "disabled",
                "usage": {
                    "input_tokens": 8,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 5,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 13,
                },
                "metadata": {},
            }
        else:
            self.send_error(404)
            return
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        pass


@unittest.skipUnless(
    importlib.util.find_spec("openai"),
    "optional openai extra is not installed",
)
class OpenAISDKHTTPIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _FixtureHandler.requests = []
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.model = ModelDescriptor(
            ModelId("sdk-http-model"), "sdk-http-provider", "fixture-model",
            4096, 512, "fixture-tokenizer",
            (ModelCapability.TEXT_GENERATION,), (ModelModality.TEXT,),
            (ModelModality.TEXT,),
        )
        context = CompiledContext(
            text="local SDK integration prompt", included_segment_ids=("user",),
            omitted_segment_ids=(), included_evidence_ids=(),
            omitted_evidence_ids=(), included_source_refs=(),
            omitted_source_refs=(), input_tokens=6,
            available_input_tokens=3952, reserved_output_tokens=128,
            safety_margin_tokens=16, tokenizer_id="fixture-tokenizer",
            token_count_exact=True, complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest(
            "sdk-http-request", self.model.model_id, context, 128,
        )

    def test_installed_sdk_chat_completions_round_trip(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
        )
        provider = OpenAISDKProvider("sdk-http-provider", profile)
        response = provider.generate(self.model, self.request)

        self.assertEqual(response.output_text, "chat fixture answer")
        self.assertEqual(response.provider_request_ref, "chatcmpl-local-fixture")
        self.assertEqual(response.usage.total_tokens, 11)
        sent = _FixtureHandler.requests[-1]
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertEqual(sent["authorization"], "Bearer age-new-local-provider")
        self.assertEqual(sent["body"]["messages"][0]["content"], "local SDK integration prompt")
        self.assertFalse(sent["body"]["stream"])

    def test_installed_sdk_responses_round_trip(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.RESPONSES,
        )
        provider = OpenAISDKProvider("sdk-http-provider", profile)
        response = provider.generate(self.model, self.request)

        self.assertEqual(response.output_text, "responses fixture answer")
        self.assertEqual(response.provider_request_ref, "resp-local-fixture")
        self.assertEqual(response.usage.total_tokens, 13)
        sent = _FixtureHandler.requests[-1]
        self.assertEqual(sent["path"], "/v1/responses")
        self.assertEqual(sent["body"]["input"], "local SDK integration prompt")
        self.assertFalse(sent["body"]["stream"])

    def _streaming_model(self):
        return ModelDescriptor(
            self.model.model_id, self.model.provider_ref, self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens, self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
            self.model.input_modalities, self.model.output_modalities,
        )

    def test_installed_sdk_chat_completions_streams_against_local_fixture(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
        )
        provider = OpenAISDKProvider("sdk-http-provider", profile)
        events = list(provider.stream(self._streaming_model(), self.request))
        deltas = [event.text_delta for event in events if event.event_type is InferenceStreamEventType.TEXT_DELTA]
        self.assertEqual(deltas, ["chat ", "stream answer"])
        self.assertEqual(events[-1].provider_request_ref, "chatcmpl-stream-fixture")
        self.assertEqual(events[-1].usage.total_tokens, 11)
        self.assertTrue(_FixtureHandler.requests[-1]["body"]["stream"])

    def test_installed_sdk_responses_streams_against_local_fixture(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.RESPONSES,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
        )
        provider = OpenAISDKProvider("sdk-http-provider", profile)
        events = list(provider.stream(self._streaming_model(), self.request))
        deltas = [event.text_delta for event in events if event.event_type is InferenceStreamEventType.TEXT_DELTA]
        self.assertEqual(deltas, ["responses ", "stream answer"])
        self.assertEqual(events[-1].provider_request_ref, "resp-stream-fixture")
        self.assertEqual(events[-1].usage.total_tokens, 13)
        self.assertTrue(_FixtureHandler.requests[-1]["body"]["stream"])

    def _structured_spec(self):
        return StructuredOutputSpec.from_schema("fixture_answer", {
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
            self.request.request_ref, self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            structured_output=self._structured_spec(),
        )

    def test_installed_sdk_chat_structured_output_against_local_http_fixture(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        provider = OpenAISDKProvider("sdk-http-provider", profile)
        result = provider.generate(self._structured_model(), self._structured_request())
        sent = _FixtureHandler.requests[-1]["body"]
        self.assertTrue(sent["response_format"]["json_schema"]["strict"])
        self.assertEqual(json.loads(result.output_text)["answer"], "sdk http fixture")

    def test_installed_sdk_responses_structured_output_against_local_http_fixture(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.RESPONSES,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        provider = OpenAISDKProvider("sdk-http-provider", profile)
        result = provider.generate(self._structured_model(), self._structured_request())
        sent = _FixtureHandler.requests[-1]["body"]
        self.assertTrue(sent["text"]["format"]["strict"])
        self.assertEqual(json.loads(result.output_text)["answer"], "sdk http fixture")



if __name__ == "__main__":
    unittest.main()
