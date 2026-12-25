import sys
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from age_new.context_compiler import TokenCount
from age_new.token_usage import (
    TokenCounterRegistry, TokenUsageRecord, TokenUsageReconciler,
    TokenUsageSource, TiktokenCounter, TokenizerUnavailable,
    UnsupportedTokenizerModel,
)


class TokenUsageTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def test_registry_uses_exact_model_ref_and_rejects_fallback(self):
        class Counter:
            def count_tokens(self, text):
                return TokenCount(1, "test", True)
        counter = Counter()
        registry = TokenCounterRegistry()
        registry.register("provider/model-v1", counter)
        self.assertIs(registry.resolve("provider/model-v1"), counter)
        with self.assertRaises(LookupError):
            registry.resolve("provider/model-v2")
        with self.assertRaises(ValueError):
            registry.register("provider/model-v1", counter)

    def test_tiktoken_adapter_uses_explicit_model_mapping(self):
        class Encoding:
            name = "test-bpe"
            def encode(self, text, disallowed_special=()):
                return text.split()
        fake = types.SimpleNamespace(
            __version__="test",
            encoding_for_model=lambda model: Encoding() if model == "supported-model" else (_ for _ in ()).throw(KeyError(model)),
            get_encoding=lambda name: Encoding() if name == "test-bpe" else (_ for _ in ()).throw(ValueError(name)),
        )
        with patch.dict(sys.modules, {"tiktoken": fake}):
            counter = TiktokenCounter(model_ref="supported-model")
            count = counter.count_tokens("one two three")
            self.assertEqual(count.count, 3)
            self.assertTrue(count.exact)
            self.assertEqual(count.tokenizer_id, "tiktoken:test-bpe:test")
            with self.assertRaises(UnsupportedTokenizerModel):
                TiktokenCounter(model_ref="unknown-model")

    def test_tiktoken_requires_one_explicit_model_or_encoding(self):
        with self.assertRaises(ValueError):
            TiktokenCounter()
        with self.assertRaises(ValueError):
            TiktokenCounter(model_ref="model", encoding_name="encoding")

    def test_tiktoken_missing_optional_dependency_fails_explicitly(self):
        with patch.dict(sys.modules, {"tiktoken": None}):
            with self.assertRaises(TokenizerUnavailable):
                TiktokenCounter(encoding_name="test-bpe")

    def test_provider_usage_requires_consistent_counts_and_breakdowns(self):
        usage = TokenUsageRecord(
            provider_ref="provider-a", model_ref="model-a", request_ref="request-1",
            input_tokens=100, output_tokens=40, total_tokens=140,
            source=TokenUsageSource.PROVIDER_REPORTED, observed_at=self.now,
            cached_input_tokens=20, reasoning_output_tokens=10,
        )
        self.assertEqual(usage.total_tokens, 140)
        with self.assertRaises(ValueError):
            TokenUsageRecord(
                provider_ref="provider-a", model_ref="model-a", request_ref="request-2",
                input_tokens=100, output_tokens=40, total_tokens=139,
                source=TokenUsageSource.PROVIDER_REPORTED, observed_at=self.now,
            )
        with self.assertRaises(ValueError):
            TokenUsageRecord(
                provider_ref="provider-a", model_ref="model-a", request_ref="request-3",
                input_tokens=10, output_tokens=5, total_tokens=15,
                source=TokenUsageSource.PROVIDER_REPORTED, observed_at=self.now,
                cached_input_tokens=11,
            )

    def test_usage_reconciliation_preserves_estimate_and_actual_delta(self):
        estimate = TokenCount(95, "tiktoken:test-bpe:test", True)
        actual = TokenUsageRecord(
            provider_ref="provider-a", model_ref="model-a", request_ref="request-1",
            input_tokens=100, output_tokens=40, total_tokens=140,
            source=TokenUsageSource.PROVIDER_REPORTED, observed_at=self.now,
        )
        result = TokenUsageReconciler.reconcile(estimate, actual)
        self.assertEqual(result.input_token_delta, 5)
        self.assertEqual(result.estimated_input_tokens, 95)
        self.assertEqual(result.provider_input_tokens, 100)
        with self.assertRaises(ValueError):
            TokenUsageReconciler.reconcile(
                estimate,
                TokenUsageRecord(
                    provider_ref="provider-a", model_ref="model-a", request_ref="estimate",
                    input_tokens=95, output_tokens=0, total_tokens=95,
                    source=TokenUsageSource.ESTIMATED, observed_at=self.now,
                ),
            )


if __name__ == "__main__":
    unittest.main()
