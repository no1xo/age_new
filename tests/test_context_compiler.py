import unittest
from datetime import datetime, timezone

from age_new.context_compiler import (
    ContextBudget, ContextBudgetExceeded, ContextCompilationRequest,
    ContextCompiler, ContextLayer, ContextSegment, TokenCount,
)
from age_new.domain.contexts import ContextAssembly
from age_new.domain import (
    ContextAssemblyId, ContextQueryId, EvidenceId, WorkspaceId,
)
from age_new.domain.graph import ScopeRef, ScopeType


class WordCounter:
    def __init__(self, exact=True, tokenizer_id="test-word-v1"):
        self.exact = exact
        self.tokenizer_id = tokenizer_id

    def count_tokens(self, text):
        return TokenCount(len(text.split()), self.tokenizer_id, self.exact)


class ContextCompilerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.assembly = ContextAssembly(
            assembly_id=ContextAssemblyId("assembly-1"),
            query_id=ContextQueryId("query-1"),
            scopes=(self.scope,),
            facts=(),
            snapshot_version="graph:n0:0:e0:0",
            assembled_at=self.now,
            complete=True,
        )

    def request(self, segments, budget=None, assembly=None):
        return ContextCompilationRequest(
            assembly=assembly or self.assembly,
            budget=budget or ContextBudget(100, 20, 5),
            segments=tuple(segments),
        )

    def test_compiler_orders_hierarchical_layers_deterministically(self):
        segments = (
            ContextSegment("working", ContextLayer.WORKING, "working state"),
            ContextSegment("task", ContextLayer.TASK, "task goal", required=True),
            ContextSegment("runtime", ContextLayer.RUNTIME, "runtime rules", required=True),
        )
        result = ContextCompiler().compile(self.request(segments), WordCounter())
        self.assertEqual(result.included_segment_ids, ("runtime", "task", "working"))
        self.assertLess(result.text.index("runtime rules"), result.text.index("task goal"))
        self.assertLess(result.text.index("task goal"), result.text.index("working state"))

    def test_budget_reserves_output_and_safety_margin_before_context(self):
        segments = (ContextSegment("required", ContextLayer.RUNTIME, "one two three four five", required=True),)
        result = ContextCompiler().compile(
            self.request(segments, ContextBudget(context_window_tokens=11, reserved_output_tokens=3, safety_margin_tokens=2)),
            WordCounter(),
        )
        self.assertEqual(result.available_input_tokens, 6)
        self.assertEqual(result.input_tokens, 6)  # header + content are counted by the provider adapter
        self.assertLessEqual(result.input_tokens, result.available_input_tokens)

    def test_required_context_overflow_fails_closed(self):
        segments = (ContextSegment("required", ContextLayer.RUNTIME, "too many mandatory tokens", required=True),)
        with self.assertRaises(ContextBudgetExceeded):
            ContextCompiler().compile(
                self.request(segments, ContextBudget(7, 2, 1)),
                WordCounter(),
            )

    def test_optional_segments_are_omitted_whole_and_provenance_is_reported(self):
        optional = ContextSegment(
            "optional-evidence", ContextLayer.RETRIEVED_EVIDENCE, "evidence content",
            evidence_ids=(EvidenceId("evidence-1"),),
            source_refs=("event:source-1",),
        )
        required = ContextSegment("required", ContextLayer.RUNTIME, "runtime rules", required=True)
        result = ContextCompiler().compile(
            self.request((required, optional), ContextBudget(6, 2, 1)),
            WordCounter(),
        )
        self.assertEqual(result.included_segment_ids, ("required",))
        self.assertEqual(result.omitted_segment_ids, ("optional-evidence",))
        self.assertEqual(result.omitted_evidence_ids, (EvidenceId("evidence-1"),))
        self.assertEqual(result.omitted_source_refs, ("event:source-1",))
        self.assertFalse(result.complete)

    def test_approximate_counter_requires_explicit_safety_margin(self):
        segment = ContextSegment("runtime", ContextLayer.RUNTIME, "rules", required=True)
        with self.assertRaises(ValueError):
            ContextCompiler().compile(
                self.request((segment,), ContextBudget(100, 10, 0)),
                WordCounter(exact=False),
            )
        result = ContextCompiler().compile(
            self.request((segment,), ContextBudget(100, 10, 5)),
            WordCounter(exact=False),
        )
        self.assertFalse(result.token_count_exact)

    def test_supplemental_provider_history_is_budgeted_without_prompt_duplication(self):
        required = ContextSegment(
            "user-request", ContextLayer.TASK, "user request", required=True,
        )
        supplemental = '{"tool_call":"call-1","tool_result":{"ok":true}}'
        request = ContextCompilationRequest(
            self.assembly,
            ContextBudget(context_window_tokens=40, reserved_output_tokens=10, safety_margin_tokens=5),
            (required,),
            (supplemental,),
        )
        result = ContextCompiler().compile(request, WordCounter())
        self.assertNotIn("call-1", result.text)
        self.assertGreater(result.supplemental_input_tokens, 0)
        self.assertEqual(
            result.input_tokens,
            result.supplemental_input_tokens
            + WordCounter().count_tokens(result.text).count,
        )
        self.assertFalse(result.token_count_exact)

    def test_supplemental_provider_history_cannot_overrun_context_budget(self):
        request = ContextCompilationRequest(
            self.assembly,
            ContextBudget(context_window_tokens=12, reserved_output_tokens=4, safety_margin_tokens=1),
            (),
            ("too many supplemental history tokens for this context",),
        )
        with self.assertRaises(ContextBudgetExceeded):
            ContextCompiler().compile(request, WordCounter())

    def test_source_incomplete_assembly_remains_incomplete_after_compilation(self):
        incomplete = ContextAssembly(
            assembly_id=ContextAssemblyId("assembly-incomplete"),
            query_id=ContextQueryId("query-1"),
            scopes=(self.scope,), facts=(), snapshot_version="snapshot-2",
            assembled_at=self.now, complete=False, incomplete_reason="max_depth_reached",
        )
        result = ContextCompiler().compile(self.request((), assembly=incomplete), WordCounter())
        self.assertFalse(result.complete)
        self.assertEqual(result.incomplete_reason, "max_depth_reached")

    def test_duplicate_segment_ids_are_rejected(self):
        segments = (
            ContextSegment("duplicate", ContextLayer.RUNTIME, "one"),
            ContextSegment("duplicate", ContextLayer.TASK, "two"),
        )
        with self.assertRaises(ValueError):
            self.request(segments)

    def test_counter_identity_must_remain_stable_during_compilation(self):
        class ChangingCounter:
            def __init__(self):
                self.calls = 0
            def count_tokens(self, text):
                self.calls += 1
                return TokenCount(len(text.split()), f"tokenizer-{self.calls}", True)
        segments = (
            ContextSegment("required", ContextLayer.RUNTIME, "rules", required=True),
            ContextSegment("optional", ContextLayer.TASK, "task"),
        )
        with self.assertRaises(ValueError):
            ContextCompiler().compile(self.request(segments), ChangingCounter())


if __name__ == "__main__":
    unittest.main()
