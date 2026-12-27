import unittest

from age_new.domain.ids import ModelId
from age_new.inference_routing import (
    InferenceRouter,
    ModelRoutingRequirements,
    NoCompatibleModelError,
    ProviderCapabilityContractError,
)
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI,
    OpenAICompatibleEndpointProfile,
    OpenAICompatibleProvider,
)
from age_new.openai_sdk_provider import OpenAISDKProvider
from age_new.model_registry import (
    ModelCapability,
    ModelDescriptor,
    ModelModality,
    ModelRegistry,
    ModelStatus,
    ProviderRegistry,
)


class _Provider:
    def __init__(self, provider_ref, capabilities):
        self.provider_ref = provider_ref
        self.capabilities = capabilities
        self.generate_calls = 0

    def generate(self, descriptor, request):
        self.generate_calls += 1
        raise AssertionError("routing must not invoke inference")


class InferenceRouterTests(unittest.TestCase):
    def setUp(self):
        self.models = ModelRegistry()
        self.providers = ProviderRegistry()
        self.provider = _Provider(
            "provider-a",
            (ModelCapability.TEXT_GENERATION, ModelCapability.VISION, ModelCapability.TOOL_CALLING),
        )
        self.providers.register(self.provider)
        self.router = InferenceRouter(self.models, self.providers)

    def _descriptor(
        self, model_id, context_window, max_output,
        *, capabilities=None, inputs=None, outputs=None,
        provider_ref="provider-a", status=ModelStatus.ACTIVE,
    ):
        return ModelDescriptor(
            ModelId(model_id), provider_ref, f"remote-{model_id}",
            context_window, max_output, "fixture-tokenizer",
            capabilities or (ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            inputs or (ModelModality.TEXT, ModelModality.IMAGE),
            outputs or (ModelModality.TEXT,),
            status,
        )

    def _requirements(self, **overrides):
        values = {
            "required_capabilities": (ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            "required_input_modalities": (ModelModality.TEXT, ModelModality.IMAGE),
            "required_output_modalities": (ModelModality.TEXT,),
            "reserved_input_tokens": 3000,
            "max_output_tokens": 512,
            "tokenizer_id": "fixture-tokenizer",
            "safety_margin_tokens": 128,
        }
        values.update(overrides)
        return ModelRoutingRequirements(**values)

    def test_selects_smallest_sufficient_model_deterministically(self):
        self.models.register(self._descriptor("large", 32768, 4096))
        self.models.register(self._descriptor("small", 8192, 1024))
        self.models.register(self._descriptor("insufficient", 2048, 1024))
        decision = self.router.route(self._requirements())
        self.assertEqual(decision.selected_model.model_id, ModelId("small"))
        self.assertEqual(
            decision.eligible_model_ids,
            (ModelId("small"), ModelId("large")),
        )
        self.assertEqual(
            decision.selection_policy,
            "smallest_sufficient_context_then_output_then_model_id",
        )
        self.assertEqual(dict(decision.rejection_counts), {"context_window_too_small": 1})
        self.assertEqual(self.provider.generate_calls, 0)

    def test_model_capability_and_provider_capability_must_both_match(self):
        self.models.register(self._descriptor(
            "vision-model", 8192, 1024,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
        ))
        self.provider.capabilities = (ModelCapability.TEXT_GENERATION,)
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements())
        self.assertEqual(dict(raised.exception.rejection_counts), {"provider_capability_missing": 1})

    def test_input_and_output_modalities_are_hard_constraints(self):
        self.models.register(self._descriptor(
            "text-only", 8192, 1024,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.AUDIO_INPUT),
            inputs=(ModelModality.TEXT,),
        ))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements(
                required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.AUDIO_INPUT),
                required_input_modalities=(ModelModality.TEXT, ModelModality.AUDIO),
            ))
        self.assertEqual(dict(raised.exception.rejection_counts), {"model_input_modality_missing": 1})

    def test_output_modality_is_a_hard_constraint(self):
        self.models.register(self._descriptor(
            "image-output-only", 8192, 1024,
            outputs=(ModelModality.IMAGE,),
        ))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements())
        self.assertEqual(dict(raised.exception.rejection_counts), {"model_output_modality_missing": 1})

    def test_tokenizer_mismatch_is_not_routed(self):
        self.models.register(self._descriptor("other-tokenizer", 8192, 1024))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements(tokenizer_id="different-tokenizer"))
        self.assertEqual(dict(raised.exception.rejection_counts), {"tokenizer_mismatch": 1})

    def test_output_limit_and_context_window_are_both_enforced(self):
        self.models.register(self._descriptor("limited-output", 8192, 256))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements(max_output_tokens=512))
        self.assertEqual(dict(raised.exception.rejection_counts), {"max_output_tokens_too_small": 1})

    def test_inactive_models_are_not_routed(self):
        self.models.register(self._descriptor("disabled", 8192, 1024, status=ModelStatus.DISABLED))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements())
        self.assertEqual(dict(raised.exception.rejection_counts), {"model_inactive": 1})

    def test_missing_provider_adapter_is_not_routed(self):
        self.models.register(self._descriptor("orphan", 8192, 1024, provider_ref="not-registered"))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements())
        self.assertEqual(dict(raised.exception.rejection_counts), {"provider_not_registered": 1})

    def test_provider_without_capability_contract_fails_closed(self):
        provider = _Provider("provider-unknown", None)
        self.providers.register(provider)
        self.models.register(self._descriptor("unknown-provider-model", 8192, 1024, provider_ref="provider-unknown"))
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements())
        self.assertEqual(dict(raised.exception.rejection_counts), {"provider_capabilities_unknown": 1})

    def test_invalid_provider_capability_contract_is_rejected(self):
        provider = _Provider("provider-invalid", ("vision",))
        self.providers.register(provider)
        self.models.register(self._descriptor("invalid-provider-model", 8192, 1024, provider_ref="provider-invalid"))
        with self.assertRaises(ProviderCapabilityContractError):
            self.router.route(self._requirements())

    def test_explicit_model_id_is_a_hard_constraint_without_fallback(self):
        self.models.register(self._descriptor("model-a", 8192, 1024))
        self.models.register(self._descriptor("model-b", 16384, 2048))
        decision = self.router.route(self._requirements(model_id=ModelId("model-b")))
        self.assertEqual(decision.selected_model.model_id, ModelId("model-b"))
        self.assertEqual(decision.selection_policy, "explicit_model_id")
        with self.assertRaises(NoCompatibleModelError) as raised:
            self.router.route(self._requirements(model_id=ModelId("not-registered")))
        self.assertEqual(
            dict(raised.exception.rejection_counts),
            {"explicit_model_not_registered": 1},
        )

    def test_provider_filter_is_a_hard_constraint(self):
        self.models.register(self._descriptor("model-a", 8192, 1024))
        with self.assertRaises(NoCompatibleModelError):
            self.router.route(self._requirements(provider_ref="other-provider"))

    def test_openai_http_and_sdk_adapters_expose_profile_capabilities(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            "http://127.0.0.1:9999/v1",
            OpenAICompatibleAPI.CHAT_COMPLETIONS,
            capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.VISION),
            max_images=2, max_image_bytes=1024, max_total_image_bytes=2048,
        )
        http_provider = OpenAICompatibleProvider("http-provider", profile)
        sdk_provider = OpenAISDKProvider("sdk-provider", profile, client=object())
        expected = (ModelCapability.TEXT_GENERATION, ModelCapability.VISION)
        self.assertEqual(http_provider.capabilities, expected)
        self.assertEqual(sdk_provider.capabilities, expected)

    def test_routing_requirements_reject_inconsistent_vision_contract(self):
        with self.assertRaises(ValueError):
            self._requirements(
                required_capabilities=(ModelCapability.TEXT_GENERATION,),
                required_input_modalities=(ModelModality.TEXT, ModelModality.IMAGE),
            )


if __name__ == "__main__":
    unittest.main()
