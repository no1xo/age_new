import unittest
from datetime import datetime, timezone

from age_new.context_compiler import (
    ContextBudget, ContextCompilationRequest, ContextCompiler, ContextLayer, ContextSegment, TokenCount,
)
from age_new.domain.contexts import ContextAssembly
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ContextAssemblyId, ContextQueryId
from age_new.context_cache import (
    CachedContextCompiler, ContextCacheKey, ContextCompilationCache,
)
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind


class FakeClock:
    def __init__(self):
        self.now = 100.0
    def __call__(self):
        return self.now
    def advance(self, seconds):
        self.now += seconds


class CountingCompiler(ContextCompiler):
    def __init__(self):
        self.calls = 0
    def compile(self, request, token_counter, **kwargs):
        self.calls += 1
        return super().compile(request, token_counter, **kwargs)


class ExactCounter:
    def count_tokens(self, text):
        return TokenCount(len(text.split()), "tokenizer-v1", True)


def make_request(snapshot="snapshot-1", content="runtime instructions"):
    assembly = ContextAssembly(
        ContextAssemblyId("assembly-1"), ContextQueryId("query-1"),
        (ScopeRef(ScopeType.GLOBAL),), (), snapshot,
        datetime(2026, 12, 25, tzinfo=timezone.utc), True, None,
    )
    return ContextCompilationRequest(
        assembly, ContextBudget(100, 10, 5),
        (ContextSegment("runtime", ContextLayer.RUNTIME, content, required=True),),
    )


class ContextCompilationCacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cache = ContextCompilationCache(ttl_seconds=10, max_entries=2, clock=self.clock)
        self.compiler = CountingCompiler()
        self.wrapper = CachedContextCompiler(self.compiler, self.cache)
        self.request = make_request()
        self.args = dict(
            provider_ref="provider-a", model_ref="model-a", model_version_ref="v1",
            task_scope_ref="task-1", policy_ref="policy-v1", tokenizer_ref="tokenizer-v1",
        )

    def test_identical_scoped_inputs_reuse_only_complete_compilation(self):
        sink = InMemoryTelemetrySink()
        first = self.wrapper.compile(self.request, ExactCounter(), **self.args, telemetry=sink)
        second = self.wrapper.compile(self.request, ExactCounter(), **self.args, telemetry=sink)
        self.assertIs(first, second)
        self.assertEqual(self.compiler.calls, 1)
        self.assertEqual([e.kind for e in sink.snapshot()], [
            TelemetryKind.CACHE_MISS, TelemetryKind.CONTEXT_COMPILED, TelemetryKind.CACHE_HIT,
        ])

    def test_cache_key_separates_provider_model_version_task_scope_and_policy(self):
        key = ContextCacheKey.build(self.request, **self.args)
        variants = (
            {**self.args, "provider_ref": "provider-b"},
            {**self.args, "model_ref": "model-b"},
            {**self.args, "model_version_ref": "v2"},
            {**self.args, "task_scope_ref": "task-2"},
            {**self.args, "policy_ref": "policy-v2"},
            {**self.args, "tokenizer_ref": "tokenizer-v2"},
        )
        for variant in variants:
            self.assertNotEqual(key, ContextCacheKey.build(self.request, **variant))

    def test_changed_snapshot_or_input_content_changes_digest(self):
        original = ContextCacheKey.build(self.request, **self.args)
        changed_snapshot = ContextCacheKey.build(make_request(snapshot="snapshot-2"), **self.args)
        changed_input = ContextCacheKey.build(make_request(content="different runtime"), **self.args)
        self.assertNotEqual(original, changed_snapshot)
        self.assertNotEqual(original, changed_input)

    def test_expiry_and_explicit_scope_invalidation(self):
        self.wrapper.compile(self.request, ExactCounter(), **self.args)
        self.assertEqual(len(self.cache), 1)
        self.assertEqual(self.cache.invalidate_scope("task-1"), 1)
        self.wrapper.compile(self.request, ExactCounter(), **self.args)
        self.clock.advance(11)
        self.assertIsNone(self.cache.get(ContextCacheKey.build(self.request, **self.args)))

    def test_cache_rejects_mismatched_tokenizer_identity(self):
        req = make_request()
        result = ContextCompiler().compile(req, ExactCounter())
        key = ContextCacheKey.build(req, **{**self.args, "tokenizer_ref": "other-tokenizer"})
        with self.assertRaises(ValueError):
            self.cache.put(key, result)

    def test_lru_capacity_is_bounded(self):
        for index in range(3):
            req = make_request(content=f"runtime {index}")
            key = ContextCacheKey.build(req, **self.args)
            compiled = ContextCompiler().compile(req, ExactCounter())
            self.cache.put(key, compiled)
        self.assertEqual(len(self.cache), 2)

    def test_incomplete_compilation_is_not_cached(self):
        req = make_request()
        # A required-only context remains complete; force source-incomplete assembly via a new request.
        incomplete = ContextAssembly(
            ContextAssemblyId("assembly-incomplete"), ContextQueryId("query-incomplete"),
            (ScopeRef(ScopeType.GLOBAL),), (), "snapshot-incomplete",
            datetime(2026, 12, 25, tzinfo=timezone.utc), False, "source_unavailable",
        )
        from age_new.context_compiler import ContextCompilationRequest
        request = ContextCompilationRequest(incomplete, req.budget, req.segments)
        result = self.wrapper.compile(request, ExactCounter(), **self.args)
        self.assertFalse(result.complete)
        self.assertEqual(len(self.cache), 0)


if __name__ == "__main__":
    unittest.main()
