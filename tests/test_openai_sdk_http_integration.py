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
    InferenceRequest, ModelCapability, ModelDescriptor, ModelModality,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI, OpenAICompatibleEndpointProfile,
)
from age_new.openai_sdk_provider import OpenAISDKProvider


class _FixtureHandler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(size)
        type(self).requests.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "body": json.loads(body),
        })
        if self.path.endswith("/chat/completions"):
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


if __name__ == "__main__":
    unittest.main()
