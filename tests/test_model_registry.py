import unittest
import hashlib
from datetime import datetime, timedelta, timezone

from age_new.context_compiler import CompiledContext
from age_new.domain.ids import ModelId
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse,
    ModelCapability, ModelDescriptor, ModelModality, ModelRegistry,
    ModelStatus, ProviderRegistry, ToolCallProposal, ToolCallResult, ToolCallResultStatus, ToolCallRound, ToolDefinition, inference_context_sha256,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource


class FakeProvider:
    provider_ref = "provider-a"
    def __init__(self, response=None):
        self.response = response
        self.calls = 0
    def generate(self, descriptor, request):
        self.calls += 1
        return self.response


class ModelRegistryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.model = ModelDescriptor(
            model_id=ModelId("model-a"), provider_ref="provider-a",
            provider_model_ref="provider-model-a", context_window_tokens=100,
            max_output_tokens=30, tokenizer_id="test-tokenizer-v1",
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            input_modalities=(ModelModality.TEXT,), output_modalities=(ModelModality.TEXT,),
        )
        self.response = InferenceResponse(
            request_ref="request-1", model_id=self.model.model_id,
            provider_request_ref="provider-request-1", output_text="answer",
            finish_reason="stop", usage=self.usage(), received_at=self.now,
        )

    def context(self, **overrides):
        values = {
            "text": "compiled context", "included_segment_ids": ("runtime",),
            "omitted_segment_ids": (), "included_evidence_ids": (), "omitted_evidence_ids": (),
            "included_source_refs": (), "omitted_source_refs": (),
            "input_tokens": 10, "available_input_tokens": 70,
            "reserved_output_tokens": 20, "safety_margin_tokens": 10,
            "tokenizer_id": "test-tokenizer-v1", "token_count_exact": True,
            "complete": True, "incomplete_reason": None,
        }
        values.update(overrides)
        return CompiledContext(**values)

    def usage(self, **overrides):
        values = {
            "provider_ref": "provider-a", "model_ref": "provider-model-a",
            "request_ref": "request-1", "input_tokens": 10, "output_tokens": 5,
            "total_tokens": 15, "source": TokenUsageSource.PROVIDER_REPORTED,
            "observed_at": self.now,
        }
        values.update(overrides)
        return TokenUsageRecord(**values)

    def test_model_registry_uses_typed_ids_and_deterministic_filters(self):
        registry = ModelRegistry()
        registry.register(self.model)
        inactive = ModelDescriptor(
            model_id=ModelId("model-disabled"), provider_ref="provider-a",
            provider_model_ref="disabled", context_window_tokens=100,
            max_output_tokens=20, tokenizer_id="test-tokenizer-v1",
            capabilities=(ModelCapability.TEXT_GENERATION,),
            input_modalities=(ModelModality.TEXT,), output_modalities=(ModelModality.TEXT,),
            status=ModelStatus.DISABLED,
        )
        registry.register(inactive)
        self.assertEqual(registry.get(ModelId("model-a")), self.model)
        self.assertEqual(registry.list(required_capabilities=(ModelCapability.TOOL_CALLING,)), (self.model,))
        self.assertEqual(len(registry.list()), 1)
        self.assertEqual(len(registry.list(include_inactive=True)), 2)
        with self.assertRaises(LookupError):
            registry.get(ModelId("unknown"))
        with self.assertRaises(ValueError):
            registry.register(self.model)

    def test_model_descriptor_requires_explicit_context_and_tokenizer_metadata(self):
        with self.assertRaises(ValueError):
            ModelDescriptor(
                model_id=ModelId("bad"), provider_ref="p", provider_model_ref="m",
                context_window_tokens=100, max_output_tokens=100, tokenizer_id="tok",
                capabilities=(ModelCapability.TEXT_GENERATION,),
                input_modalities=(ModelModality.TEXT,), output_modalities=(ModelModality.TEXT,),
            )

    def test_dispatcher_validates_capability_budget_tokenizer_and_provider(self):
        registry = ModelRegistry()
        registry.register(self.model)
        providers = ProviderRegistry()
        provider = FakeProvider()
        providers.register(provider)
        dispatcher = InferenceDispatcher(registry, providers)
        request = InferenceRequest("request-1", self.model.model_id, self.context(), 20)
        with self.assertRaises(TypeError):
            dispatcher.dispatch(request)
        self.assertEqual(provider.calls, 1)

    def test_dispatcher_rejects_bad_configuration_before_provider_call(self):
        registry = ModelRegistry()
        registry.register(self.model)
        provider = FakeProvider()
        providers = ProviderRegistry()
        providers.register(provider)
        dispatcher = InferenceDispatcher(registry, providers)
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context(tokenizer_id="wrong-tokenizer"), 20
        )
        with self.assertRaises(ValueError):
            dispatcher.dispatch(request)
        self.assertEqual(provider.calls, 0)

    def test_dispatcher_checks_response_identity_and_provider_usage(self):
        registry = ModelRegistry()
        registry.register(self.model)
        bad_response = InferenceResponse(
            request_ref="other-request", model_id=self.model.model_id,
            provider_request_ref="provider-request-1", output_text="ok",
            finish_reason="stop", usage=self.usage(), received_at=self.now,
        )
        provider = FakeProvider(bad_response)
        providers = ProviderRegistry()
        providers.register(provider)
        dispatcher = InferenceDispatcher(registry, providers)
        request = InferenceRequest("request-1", self.model.model_id, self.context(), 20)
        with self.assertRaises(ValueError):
            dispatcher.dispatch(request)

    def test_cancelled_request_is_rejected_before_provider_call(self):
        from age_new.cancellation import CancellationToken, InferenceCancelled
        registry = ModelRegistry()
        registry.register(self.model)
        provider = FakeProvider(self.response)
        providers = ProviderRegistry()
        providers.register(provider)
        dispatcher = InferenceDispatcher(registry, providers)
        token = CancellationToken()
        token.cancel("caller cancelled")
        request = InferenceRequest("request-1", self.model.model_id, self.context(), 20, cancellation_token=token)
        with self.assertRaises(InferenceCancelled):
            dispatcher.dispatch(request)
        self.assertEqual(provider.calls, 0)

    def test_expired_deadline_is_rejected_before_provider_call(self):
        from age_new.cancellation import InferenceCancelled
        registry = ModelRegistry()
        registry.register(self.model)
        provider = FakeProvider(self.response)
        providers = ProviderRegistry()
        providers.register(provider)
        fixed_now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        dispatcher = InferenceDispatcher(registry, providers, clock=lambda: fixed_now)
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context(), 20,
            deadline_at=fixed_now - timedelta(seconds=1),
        )
        with self.assertRaises(InferenceCancelled):
            dispatcher.dispatch(request)
        self.assertEqual(provider.calls, 0)

    def test_cancellation_during_provider_call_discards_late_response(self):
        from age_new.cancellation import CancellationToken, InferenceCancelled
        registry = ModelRegistry()
        registry.register(self.model)
        token = CancellationToken()
        class CancellingProvider(FakeProvider):
            def generate(self, descriptor, request):
                self.calls += 1
                request.cancellation_token.cancel("provider call cancelled")
                return self.response
        provider = CancellingProvider(self.response)
        providers = ProviderRegistry()
        providers.register(provider)
        dispatcher = InferenceDispatcher(registry, providers)
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context(), 20,
            cancellation_token=token,
        )
        with self.assertRaises(InferenceCancelled):
            dispatcher.dispatch(request)
        self.assertEqual(provider.calls, 1)

    def test_dispatcher_returns_valid_provider_response(self):
        registry = ModelRegistry()
        registry.register(self.model)
        response = InferenceResponse(
            request_ref="request-1", model_id=self.model.model_id,
            provider_request_ref="provider-request-1", output_text="answer",
            finish_reason="stop", usage=self.usage(), received_at=self.now,
        )
        providers = ProviderRegistry()
        providers.register(FakeProvider(response))
        result = InferenceDispatcher(registry, providers).dispatch(
            InferenceRequest("request-1", self.model.model_id, self.context(), 20)
        )
        self.assertEqual(result.output_text, "answer")

    def test_provider_usage_output_cannot_exceed_reserved_output(self):
        registry = ModelRegistry()
        registry.register(self.model)
        response = InferenceResponse(
            request_ref="request-1", model_id=self.model.model_id,
            provider_request_ref="provider-request-1", output_text="too long",
            finish_reason="stop", usage=self.usage(output_tokens=21, total_tokens=31),
            received_at=self.now,
        )
        providers = ProviderRegistry()
        providers.register(FakeProvider(response))
        with self.assertRaises(ValueError):
            InferenceDispatcher(registry, providers).dispatch(
                InferenceRequest("request-1", self.model.model_id, self.context(), 20)
            )


    def test_tool_call_round_requires_exact_call_result_correlation(self):
        proposal = ToolCallProposal("call-round-1", "lookup", '{"key":"value"}')
        result = ToolCallResult(
            "call-round-1", "lookup",
            '{"result":{"value":1},"result_ref":"sha256:' + "a" * 64 + '"}',
            "sha256:" + "a" * 64,
        )
        round_item = ToolCallRound("Looking up the value.", (proposal,), (result,))
        self.assertIn("call-round-1", round_item.budget_text())
        self.assertIn("sha256:", round_item.budget_text())
        with self.assertRaises(ValueError):
            ToolCallRound(
                "", (proposal,),
                (ToolCallResult(
                    "different-call", "lookup",
                    '{"result":{},"result_ref":"sha256:' + "a" * 64 + '"}',
                    "sha256:" + "a" * 64,
                ),),
            )

    def test_tool_call_round_preserves_safe_failure_code_without_artifact_reference(self):
        proposal = ToolCallProposal("call-failed-1", "lookup", "{}")
        result = ToolCallResult(
            proposal.call_id,
            proposal.name,
            '{"status":"failed","error_code":"PermissionError","operation_id":"operation-1"}',
            None,
            ToolCallResultStatus.FAILED,
            "PermissionError",
        )
        round_item = ToolCallRound("", (proposal,), (result,))
        self.assertEqual(round_item.tool_results[0].status, ToolCallResultStatus.FAILED)
        self.assertEqual(round_item.tool_results[0].error_code, "PermissionError")
        self.assertIsNone(round_item.tool_results[0].result_ref)
        with self.assertRaises(ValueError):
            ToolCallResult(
                proposal.call_id, proposal.name, '{"status":"failed"}',
                "sha256:" + "d" * 64,
                ToolCallResultStatus.FAILED, "PermissionError",
            )

    def test_inference_request_validates_tool_history_against_registered_declarations(self):
        tool = ToolDefinition.from_schema(
            "lookup", {"type": "object", "properties": {}, "additionalProperties": False},
        )
        proposal = ToolCallProposal("call-history-1", "lookup", "{}")
        result = ToolCallResult(
            "call-history-1", "lookup",
            '{"result":{"ok":true},"result_ref":"sha256:' + "b" * 64 + '"}',
            "sha256:" + "b" * 64,
        )
        history = ToolCallRound(
            "", (proposal,), (result,),
            base_context_sha256=inference_context_sha256(self.context()),
        )
        history_text = history.budget_text()
        compiled_history_context = self.context(
            input_tokens=11,
            supplemental_input_tokens=1,
            supplemental_input_sha256=hashlib.sha256(history_text.encode("utf-8")).hexdigest(),
        )
        request = InferenceRequest(
            "request-history", self.model.model_id, compiled_history_context, 20,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,), tool_history=(history,),
        )
        self.assertEqual(request.tool_history, (history,))
        with self.assertRaises(ValueError):
            InferenceRequest(
                "request-history-2", self.model.model_id, compiled_history_context, 20,
                required_capabilities=(ModelCapability.TEXT_GENERATION,),
                tools=(tool,), tool_history=(history,),
            )
        changed_base_context = self.context(
            text="a different prompt",
            input_tokens=11,
            supplemental_input_tokens=1,
            supplemental_input_sha256=hashlib.sha256(history_text.encode("utf-8")).hexdigest(),
        )
        with self.assertRaisesRegex(ValueError, "different base context"):
            InferenceRequest(
                "request-history-3", self.model.model_id, changed_base_context, 20,
                required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                tools=(tool,), tool_history=(history,),
            )

    def test_dispatcher_rejects_undeclared_tool_proposals_from_any_provider(self):
        registry = ModelRegistry()
        registry.register(self.model)
        response = InferenceResponse(
            request_ref="request-1", model_id=self.model.model_id,
            provider_request_ref="provider-request-1", output_text="",
            finish_reason="tool_calls", usage=self.usage(), received_at=self.now,
            tool_calls=(ToolCallProposal("call-1", "unregistered", "{}"),),
        )
        providers = ProviderRegistry()
        providers.register(FakeProvider(response))
        dispatcher = InferenceDispatcher(registry, providers)
        request = InferenceRequest("request-1", self.model.model_id, self.context(), 20)
        with self.assertRaisesRegex(ValueError, "none were declared"):
            dispatcher.dispatch(request)

    def test_dispatcher_enforces_required_tool_choice(self):
        from age_new.model_registry import ToolDefinition
        registry = ModelRegistry()
        registry.register(self.model)
        providers = ProviderRegistry()
        providers.register(FakeProvider(self.response))
        dispatcher = InferenceDispatcher(registry, providers)
        tool = ToolDefinition.from_schema("lookup", {"type": "object", "properties": {}})
        request = InferenceRequest(
            "request-1", self.model.model_id, self.context(), 20,
            required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
            tools=(tool,), tool_choice="required",
        )
        with self.assertRaisesRegex(ValueError, "tool_choice=required"):
            dispatcher.dispatch(request)

if __name__ == "__main__":
    unittest.main()
