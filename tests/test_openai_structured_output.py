import importlib.util
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher,
    InferenceRequest,
    ModelCapability,
    ModelDescriptor,
    ModelModality,
    ModelRegistry,
    ProviderRegistry,
    StructuredOutputSpec,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI,
    OpenAICompatibleEndpointProfile,
    OpenAICompatibleProvider,
    ProviderProtocolError,
)
from age_new.openai_sdk_provider import OpenAISDKProvider
from age_new.structured_output import StructuredOutputValidationError, validate_instance, validate_schema


_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["answer", "confidence"],
    "additionalProperties": False,
}
_VALID_JSON = json.dumps({"answer": "validated", "confidence": 0.95})


class _FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.request_body = json.loads(self.rfile.read(length))
        self.server.request_path = self.path
        body = self.server.response_body
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("x-request-id", "structured-header-id")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "install the structured-output extra")
class StructuredOutputProviderTests(unittest.TestCase):
    def setUp(self):
        self.server = _FixtureServer(("127.0.0.1", 0), _Handler)
        self.server.response_body = b"{}"
        self.server.request_body = None
        self.server.request_path = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.schema = StructuredOutputSpec.from_schema("answer_result", _SCHEMA)
        self.model = ModelDescriptor(
            ModelId("structured-model"), "http-provider", "fixture-model", 4096, 512,
            "structured-tokenizer",
            (ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="Return the requested answer object.",
            included_segment_ids=("user",), omitted_segment_ids=(),
            included_evidence_ids=(), omitted_evidence_ids=(),
            included_source_refs=(), omitted_source_refs=(),
            input_tokens=8, available_input_tokens=3500,
            reserved_output_tokens=128, safety_margin_tokens=16,
            tokenizer_id="structured-tokenizer", token_count_exact=True,
            complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest(
            "structured-request", self.model.model_id, self.context, 128,
            required_capabilities=(
                ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT,
            ),
            structured_output=self.schema,
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _http_provider(self, api=OpenAICompatibleAPI.CHAT_COMPLETIONS):
        endpoint = (
            self.base_url + ("/chat/completions" if api is OpenAICompatibleAPI.CHAT_COMPLETIONS else "/responses")
        )
        return OpenAICompatibleProvider(
            "http-provider",
            OpenAICompatibleEndpointProfile(
                endpoint_url=endpoint,
                api=api,
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            ),
        )

    def _chat_response(self, output_text=_VALID_JSON):
        return {
            "id": "chat-structured-id",
            "choices": [{
                "message": {"role": "assistant", "content": output_text},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 5, "total_tokens": 13},
        }

    def _responses_response(self, output_text=_VALID_JSON):
        return {
            "id": "responses-structured-id",
            "status": "completed",
            "output_text": output_text,
            "output": [],
            "usage": {"input_tokens": 8, "output_tokens": 5, "total_tokens": 13},
        }

    def test_chat_completions_sends_json_schema_and_validates_output(self):
        self.server.response_body = json.dumps(self._chat_response()).encode()
        result = self._http_provider().generate(self.model, self.request)
        self.assertEqual(result.structured_output, {"answer": "validated", "confidence": 0.95})
        self.assertEqual(
            self.server.request_body["response_format"],
            {
                "type": "json_schema",
                "json_schema": {"name": "answer_result", "strict": True, "schema": _SCHEMA},
            },
        )

    def test_responses_api_sends_text_format_and_validates_output(self):
        self.server.response_body = json.dumps(self._responses_response()).encode()
        result = self._http_provider(OpenAICompatibleAPI.RESPONSES).generate(self.model, self.request)
        self.assertEqual(result.structured_output["answer"], "validated")
        self.assertEqual(
            self.server.request_body["text"]["format"],
            {"type": "json_schema", "name": "answer_result", "strict": True, "schema": _SCHEMA},
        )

    def test_invalid_json_and_schema_violations_fail_closed(self):
        provider = self._http_provider()
        self.server.response_body = json.dumps(self._chat_response("not-json")).encode()
        with self.assertRaises(ProviderProtocolError):
            provider.generate(self.model, self.request)
        self.server.response_body = json.dumps(self._chat_response('{"answer":"missing confidence"}')).encode()
        with self.assertRaises(ProviderProtocolError):
            provider.generate(self.model, self.request)

    def test_dispatcher_enforces_structured_output_contract(self):
        self.server.response_body = json.dumps(self._chat_response()).encode()
        models = ModelRegistry()
        models.register(self.model)
        providers = ProviderRegistry()
        providers.register(self._http_provider())
        result = InferenceDispatcher(models, providers).dispatch(self.request)
        self.assertEqual(result.structured_output["answer"], "validated")

    def test_sdk_chat_completions_maps_schema_and_validates_output(self):
        chat = SimpleNamespace(
            kwargs=None,
            create=lambda **kwargs: SimpleNamespace(
                id="sdk-chat-structured",
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content=_VALID_JSON),
                    finish_reason="stop",
                )],
                usage=SimpleNamespace(prompt_tokens=8, completion_tokens=5),
            ),
        )
        def create_chat(**kwargs):
            chat.kwargs = kwargs
            return SimpleNamespace(
                id="sdk-chat-structured",
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content=_VALID_JSON),
                    finish_reason="stop",
                )],
                usage=SimpleNamespace(prompt_tokens=8, completion_tokens=5),
            )
        chat.create = create_chat
        client = SimpleNamespace(chat=SimpleNamespace(completions=chat))
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            "https://sdk-fixture.invalid/v1", OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        sdk_model = ModelDescriptor(
            self.model.model_id, "sdk-provider", self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens,
            self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            self.model.input_modalities, self.model.output_modalities,
        )
        sdk_request = InferenceRequest(
            self.request.request_ref, sdk_model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            structured_output=self.schema,
        )
        result = OpenAISDKProvider("sdk-provider", profile, client=client).generate(sdk_model, sdk_request)
        self.assertEqual(result.structured_output["answer"], "validated")
        self.assertEqual(
            chat.kwargs["response_format"]["json_schema"]["schema"],
            _SCHEMA,
        )

    def test_sdk_structured_output_respects_profile_response_size_limit(self):
        chat = SimpleNamespace()
        def create_chat(**kwargs):
            return SimpleNamespace(
                id="sdk-chat-too-large",
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content=_VALID_JSON),
                    finish_reason="stop",
                )],
                usage=SimpleNamespace(prompt_tokens=8, completion_tokens=5),
            )
        chat.create = create_chat
        client = SimpleNamespace(chat=SimpleNamespace(completions=chat))
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            "https://sdk-fixture.invalid/v1", OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            max_response_bytes=8,
        )
        sdk_model = ModelDescriptor(
            self.model.model_id, "sdk-provider", self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens,
            self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            self.model.input_modalities, self.model.output_modalities,
        )
        sdk_request = InferenceRequest(
            self.request.request_ref, sdk_model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            structured_output=self.schema,
        )
        with self.assertRaises(ProviderProtocolError):
            OpenAISDKProvider("sdk-provider", profile, client=client).generate(sdk_model, sdk_request)

    def test_sdk_responses_maps_schema_and_validates_output(self):
        responses = SimpleNamespace()
        def create_responses(**kwargs):
            responses.kwargs = kwargs
            return SimpleNamespace(
                id="sdk-responses-structured", status="completed",
                output_text=_VALID_JSON,
                usage=SimpleNamespace(input_tokens=8, output_tokens=5),
            )
        responses.create = create_responses
        client = SimpleNamespace(responses=responses)
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            "https://sdk-fixture.invalid/v1", OpenAICompatibleAPI.RESPONSES,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
        )
        sdk_model = ModelDescriptor(
            self.model.model_id, "sdk-provider", self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens,
            self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            self.model.input_modalities, self.model.output_modalities,
        )
        sdk_request = InferenceRequest(
            self.request.request_ref, sdk_model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            structured_output=self.schema,
        )
        result = OpenAISDKProvider("sdk-provider", profile, client=client).generate(sdk_model, sdk_request)
        self.assertEqual(result.structured_output["confidence"], 0.95)
        self.assertEqual(responses.kwargs["text"]["format"]["schema"], _SCHEMA)

    def test_strict_schema_requires_all_fields_and_forbids_extra_properties(self):
        with self.assertRaises(ValueError):
            StructuredOutputSpec.from_schema("bad_strict", {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
            })
        permissive = StructuredOutputSpec.from_schema(
            "permissive", {"type": "object", "properties": {"answer": {"type": "string"}}},
            strict=False,
        )
        self.assertFalse(permissive.strict)

    def test_invalid_schema_is_rejected_before_network_invocation(self):
        invalid = StructuredOutputSpec.from_schema(
            "invalid_schema",
            {"type": "object", "properties": {"answer": {"type": "not-a-json-schema-type"}}},
            strict=False,
        )
        invalid_request = InferenceRequest(
            "invalid-schema-request", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT),
            structured_output=invalid,
        )
        with self.assertRaises(StructuredOutputValidationError):
            self._http_provider().generate(self.model, invalid_request)
        self.assertIsNone(self.server.request_body)

    def test_validator_rejects_invalid_schema_and_instance(self):
        invalid = StructuredOutputSpec.from_schema(
            "bad_schema", {"type": "object", "properties": {"x": {"type": "not-a-type"}}},
            strict=False,
        )
        with self.assertRaises(StructuredOutputValidationError):
            validate_schema(invalid)
        with self.assertRaises(StructuredOutputValidationError):
            validate_instance({"answer": "missing confidence"}, self.schema)


if __name__ == "__main__":
    unittest.main()
