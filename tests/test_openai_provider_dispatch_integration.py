import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, ModelCapability, ModelDescriptor,
    ModelModality, ModelRegistry, ProviderRegistry,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI, OpenAICompatibleEndpointProfile, OpenAICompatibleProvider,
)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.path_seen = self.path
        length = int(self.headers.get("Content-Length", "0"))
        self.server.body_seen = json.loads(self.rfile.read(length))
        body = json.dumps({
            "id": "dispatch-fixture-1",
            "choices": [{
                "message": {"role": "assistant", "content": "dispatched"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


class OpenAIProviderDispatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.model = ModelDescriptor(
            model_id=ModelId("openai-local-model"),
            provider_ref="openai-local",
            provider_model_ref="fixture-model",
            context_window_tokens=4096,
            max_output_tokens=512,
            tokenizer_id="fixture-tokenizer",
            capabilities=(ModelCapability.TEXT_GENERATION,),
            input_modalities=(ModelModality.TEXT,),
            output_modalities=(ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="system and user context",
            included_segment_ids=("system", "user"),
            omitted_segment_ids=(),
            included_evidence_ids=(),
            omitted_evidence_ids=(),
            included_source_refs=(),
            omitted_source_refs=(),
            input_tokens=12,
            available_input_tokens=4000,
            reserved_output_tokens=128,
            safety_margin_tokens=16,
            tokenizer_id="fixture-tokenizer",
            token_count_exact=True,
            complete=True,
            incomplete_reason=None,
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_provider_is_registered_and_dispatched_through_canonical_runtime(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
        )
        provider = OpenAICompatibleProvider("openai-local", profile)
        models = ModelRegistry()
        models.register(self.model)
        providers = ProviderRegistry()
        providers.register(provider)
        dispatcher = InferenceDispatcher(models, providers)

        response = dispatcher.dispatch(InferenceRequest(
            request_ref="dispatch-request-1",
            model_id=self.model.model_id,
            context=self.context,
            max_output_tokens=128,
        ))

        self.assertEqual(self.server.path_seen, "/v1/chat/completions")
        self.assertEqual(self.server.body_seen["model"], "fixture-model")
        self.assertEqual(response.output_text, "dispatched")
        self.assertEqual(response.provider_request_ref, "dispatch-fixture-1")
        self.assertEqual(response.usage.provider_ref, "openai-local")
        self.assertEqual(response.usage.model_ref, "fixture-model")
        self.assertEqual(response.usage.request_ref, "dispatch-request-1")
        self.assertEqual(response.usage.total_tokens, 6)

    def test_base_url_rejects_query_credentials_and_completed_endpoint_paths(self):
        for value in (
            "https://user:pass@example.test/v1",
            "https://example.test/v1?api_key=secret",
            "https://example.test/v1/chat/completions",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    OpenAICompatibleEndpointProfile.from_base_url(
                        value, OpenAICompatibleAPI.CHAT_COMPLETIONS,
                    )


if __name__ == "__main__":
    unittest.main()
