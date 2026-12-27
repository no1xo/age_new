import unittest
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceStreamEventType, ModelCapability, ModelDescriptor,
    ModelModality, ModelRegistry, ProviderRegistry,
    ToolCallProposal, ToolCallResult, ToolCallRound, ToolDefinition, inference_context_sha256,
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

    def _tool_history_request(self):
        tool = ToolDefinition.from_schema(
            "lookup", {
                "type": "object", "properties": {"key": {"type": "string"}},
                "required": ["key"], "additionalProperties": False,
            },
        )
        proposal = ToolCallProposal("call-sdk-history", "lookup", '{"key":"beta"}')
        result_ref = "sha256:" + "c" * 64
        result = ToolCallResult(
            proposal.call_id, proposal.name,
            '{"result":{"value":9},"result_ref":"' + result_ref + '"}',
            result_ref,
        )
        history = ToolCallRound(
            "Using lookup.", (proposal,), (result,), "resp-sdk-history",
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
            "sdk-history-request", self.model.model_id, history_context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,), tool_history=(history,),
        )

    def test_sdk_chat_completion_receives_assistant_tool_calls_and_tool_results(self):
        provider = OpenAISDKProvider(
            "sdk-provider",
            self.profile(capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING)),
            client=self.client,
        )
        provider._invoke(self.model, self._tool_history_request(), 30.0)
        messages = self.chat.kwargs["messages"]
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["tool_calls"][0]["id"], "call-sdk-history")
        self.assertEqual(messages[2]["role"], "tool")
        self.assertEqual(messages[2]["tool_call_id"], "call-sdk-history")
        self.assertIn('"result_ref":"sha256:' + "c" * 64, messages[2]["content"])

    def test_sdk_responses_tool_proposal_preserves_output_item_id(self):
        tool = ToolDefinition.from_schema(
            "lookup", {"type": "object", "properties": {"key": {"type": "string"}}},
        )
        self.responses.response = SimpleNamespace(
            id="response-with-function-call",
            status="completed",
            output_text="",
            output=[SimpleNamespace(
                id="fc_item_sdk_1",
                type="function_call",
                call_id="call_sdk_responses_1",
                name="lookup",
                arguments='{"key":"gamma"}',
            )],
            usage=SimpleNamespace(input_tokens=9, output_tokens=2),
        )
        model = replace(
            self.model,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        request = InferenceRequest(
            "sdk-responses-tool", model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,),
        )
        provider = OpenAISDKProvider(
            "sdk-provider",
            self.profile(
                OpenAICompatibleAPI.RESPONSES,
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                supports_previous_response_id=True,
            ),
            client=self.client,
        )
        response = provider.generate(model, request)
        self.assertEqual(response.tool_calls[0].call_id, "call_sdk_responses_1")
        self.assertEqual(response.tool_calls[0].provider_item_ref, "fc_item_sdk_1")

    def test_sdk_responses_receives_function_call_and_output_items(self):
        provider = OpenAISDKProvider(
            "sdk-provider",
            self.profile(
                OpenAICompatibleAPI.RESPONSES,
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                supports_previous_response_id=True,
            ),
            client=self.client,
        )
        provider._invoke(self.model, self._tool_history_request(), 30.0)
        items = self.responses.kwargs["input"]
        self.assertEqual(self.responses.kwargs["previous_response_id"], "resp-sdk-history")
        self.assertEqual(items[0]["type"], "function_call_output")
        self.assertEqual(items[0]["call_id"], "call-sdk-history")
        self.assertIn('"result_ref":"sha256:' + "c" * 64, items[0]["output"])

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


    def test_sdk_chat_tool_call_is_normalized_as_proposal_only(self):
        from age_new.model_registry import ToolDefinition
        self.chat.response = SimpleNamespace(
            id="chat-tool-sdk",
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
                    id="call_sdk_1",
                    function=SimpleNamespace(name="lookup", arguments='{"key":"value"}'),
                )]),
                finish_reason="tool_calls",
            )],
            usage=SimpleNamespace(prompt_tokens=8, completion_tokens=3),
        )
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            "https://sdk-fixture.invalid/v1", OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
        )
        tool = ToolDefinition.from_schema("lookup", {"type": "object", "properties": {"key": {"type": "string"}}})
        request = InferenceRequest(
            "sdk-request", self.model.model_id, self.context, 128,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,),
        )
        provider = OpenAISDKProvider("sdk-provider", profile, client=self.client)
        result = provider.generate(self.model, request)
        self.assertEqual(result.output_text, "")
        self.assertEqual(result.tool_calls[0].call_id, "call_sdk_1")
        self.assertEqual(result.tool_calls[0].arguments_json, '{"key":"value"}')
        self.assertEqual(self.chat.kwargs["tools"][0]["function"]["name"], "lookup")


    def _streaming_model(self):
        return ModelDescriptor(
            self.model.model_id, self.model.provider_ref, self.model.provider_model_ref,
            self.model.context_window_tokens, self.model.max_output_tokens, self.model.tokenizer_id,
            (ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
            self.model.input_modalities, self.model.output_modalities,
        )

    def _streaming_profile(self, api=OpenAICompatibleAPI.CHAT_COMPLETIONS):
        return self.profile(
            api,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.STREAMING),
        )

    def test_sdk_chat_stream_normalizes_deltas_and_usage(self):
        self.chat.response = [
            SimpleNamespace(id="chat-sdk-stream", choices=[
                SimpleNamespace(delta=SimpleNamespace(content="SDK "), finish_reason=None),
            ], usage=None),
            SimpleNamespace(id="chat-sdk-stream", choices=[
                SimpleNamespace(delta=SimpleNamespace(content="stream"), finish_reason=None),
            ], usage=None),
            SimpleNamespace(id="chat-sdk-stream", choices=[
                SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop"),
            ], usage=None),
            SimpleNamespace(id="chat-sdk-stream", choices=[], usage=SimpleNamespace(
                prompt_tokens=6, completion_tokens=2,
            )),
        ]
        provider = OpenAISDKProvider("sdk-provider", self._streaming_profile(), client=self.client)
        events = list(provider.stream(self._streaming_model(), self.request))
        self.assertEqual(
            [event.text_delta for event in events if event.event_type is InferenceStreamEventType.TEXT_DELTA],
            ["SDK ", "stream"],
        )
        self.assertEqual(events[-1].provider_request_ref, "chat-sdk-stream")
        self.assertEqual(events[-1].usage.total_tokens, 8)
        self.assertTrue(self.chat.kwargs["stream"])
        self.assertEqual(self.chat.kwargs["stream_options"], {"include_usage": True})

    def test_sdk_responses_stream_normalizes_completion_event(self):
        self.responses.response = [
            SimpleNamespace(type="response.output_text.delta", delta="Responses "),
            SimpleNamespace(type="response.output_text.delta", delta="stream"),
            SimpleNamespace(type="response.completed", response=SimpleNamespace(
                id="response-sdk-stream", status="completed",
                usage=SimpleNamespace(input_tokens=7, output_tokens=3),
            )),
        ]
        provider = OpenAISDKProvider(
            "sdk-provider", self._streaming_profile(OpenAICompatibleAPI.RESPONSES),
            client=self.client,
        )
        events = list(provider.stream(self._streaming_model(), self.request))
        self.assertEqual([event.text_delta for event in events[:-1]], ["Responses ", "stream"])
        self.assertEqual(events[-1].provider_request_ref, "response-sdk-stream")
        self.assertEqual(events[-1].usage.total_tokens, 10)
        self.assertTrue(self.responses.kwargs["stream"])

    def test_sdk_stream_requires_provider_usage_and_terminal_event(self):
        self.chat.response = [
            SimpleNamespace(id="chat-sdk-partial", choices=[
                SimpleNamespace(delta=SimpleNamespace(content="partial"), finish_reason="stop"),
            ], usage=None),
        ]
        provider = OpenAISDKProvider("sdk-provider", self._streaming_profile(), client=self.client)
        with self.assertRaises(ProviderProtocolError):
            list(provider.stream(self._streaming_model(), self.request))

    def test_dispatcher_validates_stream_completion_and_provider_usage(self):
        self.chat.response = [
            SimpleNamespace(id="chat-dispatch-stream", choices=[
                SimpleNamespace(delta=SimpleNamespace(content="validated"), finish_reason="stop"),
            ], usage=None),
            SimpleNamespace(id="chat-dispatch-stream", choices=[], usage=SimpleNamespace(
                prompt_tokens=5, completion_tokens=1,
            )),
        ]
        model = self._streaming_model()
        provider = OpenAISDKProvider("sdk-provider", self._streaming_profile(), client=self.client)
        models = ModelRegistry()
        models.register(model)
        providers = ProviderRegistry()
        providers.register(provider)
        dispatcher = InferenceDispatcher(models, providers)
        events = list(dispatcher.stream(self.request))
        self.assertEqual(events[0].text_delta, "validated")
        self.assertIs(events[-1].event_type, InferenceStreamEventType.COMPLETED)
        self.assertEqual(events[-1].usage.provider_ref, "sdk-provider")



if __name__ == "__main__":
    unittest.main()
