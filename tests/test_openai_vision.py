import hashlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ArtifactReferenceId, ModelId
from age_new.model_registry import (
    ImageInput,
    InferenceDispatcher,
    InferenceRequest,
    ModelCapability,
    ModelDescriptor,
    ModelModality,
    ModelRegistry,
    ProviderRegistry,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI,
    OpenAICompatibleEndpointProfile,
    OpenAICompatibleProvider,
    UnsupportedProviderCapability,
)
from age_new.openai_sdk_provider import OpenAISDKProvider


_PNG = b"\x89PNG\r\n\x1a\n" + b"vision fixture image bytes"


class _FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.request_body = json.loads(self.rfile.read(length))
        if self.server.response_body is not None:
            encoded = self.server.response_body
        else:
            if self.path.endswith("/chat/completions"):
                payload = {
                    "id": "chat-vision-fixture",
                    "choices": [{
                        "message": {"role": "assistant", "content": "image inspected"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
                }
            else:
                payload = {
                    "id": "responses-vision-fixture",
                    "status": "completed",
                    "output_text": "image inspected",
                    "output": [],
                    "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
                }
            encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format, *args):
        return


class VisionProviderTests(unittest.TestCase):
    def setUp(self):
        self.server = _FixtureServer(("127.0.0.1", 0), _Handler)
        self.server.request_body = None
        self.server.response_body = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.image = ImageInput.from_verified_artifact(
            ArtifactReferenceId.new(),
            "sha256:" + hashlib.sha256(_PNG).hexdigest(),
            "image/png",
            _PNG,
            detail="high",
        )
        self.model = ModelDescriptor(
            ModelId("vision-model"), "vision-provider", "fixture-vision-model",
            4096, 512, "vision-tokenizer",
            (ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            (ModelModality.TEXT, ModelModality.IMAGE), (ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="Describe the image.",
            included_segment_ids=("user",), omitted_segment_ids=(),
            included_evidence_ids=(), omitted_evidence_ids=(),
            included_source_refs=(), omitted_source_refs=(),
            input_tokens=8, available_input_tokens=3500,
            reserved_output_tokens=128, safety_margin_tokens=16,
            tokenizer_id="vision-tokenizer", token_count_exact=True,
            complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest(
            "vision-request", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            images=(self.image,),
            image_token_budget=256,
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _profile(self, api, **overrides):
        options = {
            "capabilities": (ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            "max_images": 4,
            "max_image_bytes": 1024,
            "max_total_image_bytes": 4096,
        }
        options.update(overrides)
        return OpenAICompatibleEndpointProfile.from_base_url(self.base_url, api, **options)

    def test_chat_completions_sends_only_validated_inline_image_data(self):
        provider = OpenAICompatibleProvider(
            "vision-provider", self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS),
        )
        result = provider.generate(self.model, self.request)
        content = self.server.request_body["messages"][0]["content"]
        self.assertEqual(result.output_text, "image inspected")
        self.assertEqual(content[0], {"type": "text", "text": "Describe the image."})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[1]["image_url"]["detail"], "high")
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertNotIn("https://", content[1]["image_url"]["url"])

    def test_responses_api_sends_input_image_content(self):
        provider = OpenAICompatibleProvider(
            "vision-provider", self._profile(OpenAICompatibleAPI.RESPONSES),
        )
        result = provider.generate(self.model, self.request)
        content = self.server.request_body["input"][0]["content"]
        self.assertEqual(result.output_text, "image inspected")
        self.assertEqual(content[0], {"type": "input_text", "text": "Describe the image."})
        self.assertEqual(content[1]["type"], "input_image")
        self.assertEqual(content[1]["detail"], "high")
        self.assertTrue(content[1]["image_url"].startswith("data:image/png;base64,"))

    def test_image_count_and_byte_limits_fail_before_network_call(self):
        provider = OpenAICompatibleProvider(
            "vision-provider",
            self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS, max_image_bytes=4),
        )
        with self.assertRaises(UnsupportedProviderCapability):
            provider.generate(self.model, self.request)
        self.assertIsNone(self.server.request_body)

    def test_image_count_limit_fails_before_network_call(self):
        two_images = InferenceRequest(
            self.request.request_ref, self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            images=(self.image, self.image),
            image_token_budget=256,
        )
        provider = OpenAICompatibleProvider(
            "vision-provider",
            self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS, max_images=1),
        )
        with self.assertRaises(UnsupportedProviderCapability):
            provider.generate(self.model, two_images)
        self.assertIsNone(self.server.request_body)

    def test_aggregate_image_byte_limit_fails_before_network_call(self):
        image_size = self.image.byte_size
        provider = OpenAICompatibleProvider(
            "vision-provider",
            self._profile(
                OpenAICompatibleAPI.CHAT_COMPLETIONS,
                max_image_bytes=image_size,
                max_total_image_bytes=image_size + 1,
            ),
        )
        two_images = InferenceRequest(
            self.request.request_ref, self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            images=(self.image, self.image),
            image_token_budget=256,
        )
        with self.assertRaises(UnsupportedProviderCapability):
            provider.generate(self.model, two_images)
        self.assertIsNone(self.server.request_body)

    def test_image_token_budget_is_enforced_before_provider_invocation(self):
        over_budget = InferenceRequest(
            self.request.request_ref, self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            images=(self.image,),
            image_token_budget=1024,
        )
        provider = OpenAICompatibleProvider(
            "vision-provider", self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS),
        )
        with self.assertRaises(ValueError):
            provider.generate(self.model, over_budget)
        self.assertIsNone(self.server.request_body)

    def test_dispatcher_rejects_provider_usage_above_reserved_image_budget(self):
        self.server.request_body = None
        self.server.response_body = json.dumps({
            "id": "chat-over-budget",
            "choices": [{
                "message": {"role": "assistant", "content": "image inspected"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 4000, "completion_tokens": 3, "total_tokens": 4003},
        }).encode()
        provider = OpenAICompatibleProvider(
            "vision-provider", self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS),
        )
        models = ModelRegistry()
        models.register(self.model)
        providers = ProviderRegistry()
        providers.register(provider)
        with self.assertRaises(ValueError):
            InferenceDispatcher(models, providers).dispatch(self.request)

    def test_model_and_request_vision_contracts_require_image_modality_and_inputs(self):
        with self.assertRaises(ValueError):
            ModelDescriptor(
                ModelId("invalid-vision-model"), "vision-provider", "invalid-model",
                4096, 512, "vision-tokenizer",
                (ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
                (ModelModality.TEXT,), (ModelModality.TEXT,),
            )
        with self.assertRaises(ValueError):
            InferenceRequest(
                "vision-without-image", self.model.model_id, self.context, 128,
                required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            )
        with self.assertRaises(ValueError):
            InferenceRequest(
                "image-without-vision", self.model.model_id, self.context, 128,
                required_capabilities=(ModelCapability.TEXT_GENERATION,),
                images=(self.image,), image_token_budget=256,
            )

    def test_vision_profile_requires_explicit_resource_limits(self):
        with self.assertRaises(ValueError):
            OpenAICompatibleEndpointProfile.from_base_url(
                self.base_url, OpenAICompatibleAPI.CHAT_COMPLETIONS,
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            )

    def test_streaming_vision_is_rejected_explicitly(self):
        profile = self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS)
        provider = OpenAICompatibleProvider("vision-provider", profile)
        with self.assertRaises(UnsupportedProviderCapability):
            list(provider.stream(self.model, self.request))
        self.assertIsNone(self.server.request_body)

    def test_sdk_chat_completions_builds_multimodal_content(self):
        chat = SimpleNamespace()
        def create(**kwargs):
            chat.kwargs = kwargs
            return SimpleNamespace(
                id="sdk-chat-vision",
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content="image inspected"),
                    finish_reason="stop",
                )],
                usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
            )
        chat.create = create
        client = SimpleNamespace(chat=SimpleNamespace(completions=chat))
        profile = self._profile(OpenAICompatibleAPI.CHAT_COMPLETIONS)
        response = OpenAISDKProvider("vision-provider", profile, client=client).generate(
            self.model, self.request,
        )
        content = chat.kwargs["messages"][0]["content"]
        self.assertEqual(response.output_text, "image inspected")
        self.assertEqual(content[1]["type"], "image_url")
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_sdk_responses_builds_multimodal_input(self):
        responses = SimpleNamespace()
        def create(**kwargs):
            responses.kwargs = kwargs
            return SimpleNamespace(
                id="sdk-responses-vision", status="completed",
                output_text="image inspected",
                usage=SimpleNamespace(input_tokens=12, output_tokens=3),
            )
        responses.create = create
        client = SimpleNamespace(responses=responses)
        profile = self._profile(OpenAICompatibleAPI.RESPONSES)
        response = OpenAISDKProvider("vision-provider", profile, client=client).generate(
            self.model, self.request,
        )
        content = responses.kwargs["input"][0]["content"]
        self.assertEqual(response.output_text, "image inspected")
        self.assertEqual(content[1]["type"], "input_image")
        self.assertTrue(content[1]["image_url"].startswith("data:image/png;base64,"))


if __name__ == "__main__":
    unittest.main()
