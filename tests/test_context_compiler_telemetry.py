import unittest
from datetime import datetime, timezone
from age_new.context_compiler import ContextBudget, ContextBudgetExceeded, ContextCompilationRequest, ContextCompiler, ContextLayer, ContextSegment, TokenCount
from age_new.domain.contexts import ContextAssembly
from age_new.domain.ids import ContextAssemblyId, ContextQueryId
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind

class ExactCounter:
    def count_tokens(self, text):
        return TokenCount(len(text.split()), "test-v1", True)

def assembly(ref):
    return ContextAssembly(ContextAssemblyId(ref), ContextQueryId("query-"+ref), (ScopeRef(ScopeType.GLOBAL),), (), "snapshot-1", datetime.now(timezone.utc), True, None)

class ContextCompilerTelemetryTests(unittest.TestCase):
    def test_success_records_layer_counts_truncation_and_no_content(self):
        request = ContextCompilationRequest(
            assembly("assembly-1"), ContextBudget(30, 5, 2),
            (ContextSegment("runtime", ContextLayer.RUNTIME, "system runtime", True, source_refs=("policy-ref",)),
             ContextSegment("retrieved", ContextLayer.RETRIEVED_EVIDENCE, "evidence body " * 30, source_refs=("source-ref",))),
        )
        sink = InMemoryTelemetrySink()
        result = ContextCompiler().compile(request, ExactCounter(), telemetry=sink, request_ref="req-1")
        event = sink.snapshot()[-1]
        self.assertEqual(event.kind, TelemetryKind.CONTEXT_COMPILED)
        self.assertEqual(event.context_token_count, result.input_tokens)
        self.assertEqual(event.context_segment_count, 1)
        self.assertEqual(event.omitted_segment_count, 1)
        self.assertEqual(event.context_source_count, 1)
        self.assertEqual(event.context_layer_segment_counts, (("runtime", 1),))
        self.assertTrue(event.token_count_exact)
        self.assertNotIn("system runtime", repr(event))
        self.assertNotIn("evidence body", repr(event))

    def test_budget_failure_is_recorded_and_exception_propagates(self):
        request = ContextCompilationRequest(
            assembly("assembly-2"), ContextBudget(10, 5),
            (ContextSegment("required", ContextLayer.RUNTIME, "too many tokens here now", True),),
        )
        sink = InMemoryTelemetrySink()
        with self.assertRaises(ContextBudgetExceeded):
            ContextCompiler().compile(request, ExactCounter(), telemetry=sink, request_ref="req-2")
        event = sink.snapshot()[-1]
        self.assertEqual(event.kind, TelemetryKind.CONTEXT_COMPILATION_FAILED)
        self.assertTrue(event.budget_overrun)
        self.assertEqual(event.error_code, "ContextBudgetExceeded")

if __name__ == "__main__":
    unittest.main()
