import unittest
from types import SimpleNamespace

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, ModelCapability, ModelDescriptor,
    ModelModality, ModelRegistry, ProviderRegistry,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI, OpenAICompatibleEndpointProfile,
    ProviderHTTPError, ProviderProtocolError, UnsupportedProviderCapability,
)
from age_new.openai_sdk_provider import OpenAISDKProvider


class _ChatCompletions:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response


class _Responses:
    def __init__(self, response=None):
        self.response = response
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


class OpenAISDKProviderTests(unittest.TestCase):
    def setUp(self):
        self.model = ModelDescriptor(
            ModelId("sdk-model"), "sdk-provider", "fixture-model", 4096, 512,
            "fixture-tokenizer", (ModelCapability.TEXT_GENERATION,),
            (ModelModality.TEXT,), (ModelModality.TEXT,),
        )
        self.context = CompiledContext(
            text="bounded test prompt", included_segment_ids=("user",),
            omitted_segment_ids=(), included_evidence_ids=(),
            omitted_evidence_ids=(), included_source_refs=(),
            omitted_source_refs=(), input_tokens=5,
            available_input_tokens=3952, reserved_output_tokens=128,
            safety_margin_tokens=16, tokenizer_id="fixture-tokenizer",
            token_count_exact=True, complete=True, incomplete_reason=None,
        )
        self.request = InferenceRequest(
            "sdk-request", self.model.model_id, self.context, 128,
        )
        self.chat = _ChatCompletions(SimpleNamespace(
            id="chat-sdk-1",
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="SDK answer"),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=9, completion_tokens=4),
        ))
        self.responses = _Responses(SimpleNamespace(
            id="response-sdk-1", status="completed",
            output_text="Responses SDK answer",
            usage=SimpleNamespace(input_tokens=10, output_tokens=3),
        ))
        self.client = SimpleNamespace(
            chat=SimpleNamespace(completions=self.chat),
            responses=self.responses,
        )

    def profile(self, api=OpenAICompatibleAPI.CHAT_COMPLETIONS, **kwargs):
        return OpenAICompatibleEndpointProfile.from_base_url(
            "https://sdk-fixture.invalid/v1", api, **kwargs,
        )

    def test_official_sdk_client_is_used_through_canonical_dispatcher(self):
        provider = OpenAISDKProvider("sdk-provider", self.profile(), client=self.client)
        models = ModelRegistry()
        models.register(self.model)
        providers = ProviderRegistry()
        providers.register(provider)
        result = InferenceDispatcher(models, providers).dispatch(self.request)

        self.assertEqual(result.output_text, "SDK answer")
        self.assertEqual(result.provider_request_ref, "chat-sdk-1")
        self.assertEqual(result.usage.input_tokens, 9)
        self.assertEqual(result.usage.output_tokens, 4)
        self.assertEqual(self.chat.kwargs["model"], "fixture-model")
        self.assertEqual(self.chat.kwargs["messages"][0]["content"], "bounded test prompt")
        self.assertEqual(self.chat.kwargs["max_tokens"], 128)
        self.assertFalse(self.chat.kwargs["stream"])
        self.assertEqual(self.chat.kwargs["timeout"], 30.0)

    def test_responses_sdk_surface_normalizes_usage_and_text(self):
        provider = OpenAISDKProvider(
            "sdk-provider", self.profile(OpenAICompatibleAPI.RESPONSES),
            client=self.client,
        )
        result = provider.generate(self.model, self.request)
        self.assertEqual(result.output_text, "Responses SDK answer")
        self.assertEqual(result.provider_request_ref, "response-sdk-1")
        self.assertEqual(result.usage.total_tokens, 13)
        self.assertEqual(self.responses.kwargs["max_output_tokens"], 128)

    def test_unsupported_capability_fails_before_sdk_call(self):
        provider = OpenAISDKProvider("sdk-provider", self.profile(), client=self.client)
        request = InferenceRequest(
            "sdk-request", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        with self.assertRaises(UnsupportedProviderCapability):
            provider.generate(self.model, request)
        self.assertIsNone(self.chat.kwargs)

    def test_sdk_status_error_is_normalized_without_leaking_body(self):
        # Real SDK uses concrete APIStatusError subclasses such as
        # AuthenticationError rather than raising APIStatusError directly.
        class AuthenticationError(Exception):
            status_code = 401

        self.chat.error = AuthenticationError("secret-bearing provider response")
        provider = OpenAISDKProvider("sdk-provider", self.profile(), client=self.client)
        with self.assertRaises(ProviderHTTPError) as raised:
            provider.generate(self.model, self.request)
        self.assertEqual(raised.exception.status_code, 401)
        self.assertFalse(raised.exception.retryable)
        self.assertNotIn("secret-bearing", str(raised.exception))

    def test_malformed_sdk_response_is_rejected(self):
        self.chat.response = SimpleNamespace(
            id="bad-response", choices=[], usage=None,
        )
        provider = OpenAISDKProvider("sdk-provider", self.profile(), client=self.client)
        with self.assertRaises(ProviderProtocolError):
            provider.generate(self.model, self.request)


if __name__ == "__main__":
    unittest.main()
