"""Deterministic hierarchical context compilation with explicit token accounting."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from hashlib import sha256
import json
import re
from typing import Protocol
import time

from age_new.domain.contexts import ContextAssembly
from age_new.domain.ids import EvidenceId
from age_new.telemetry import (TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry, utc_now)


class ContextLayer(IntEnum):
    RUNTIME = 0
    TASK = 1
    WORKING = 2
    RETRIEVED_EVIDENCE = 3


@dataclass(frozen=True, slots=True)
class TokenCount:
    count: int
    tokenizer_id: str
    exact: bool

    def __post_init__(self) -> None:
        if isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 0:
            raise ValueError("token count must be a non-negative integer")
        if not isinstance(self.tokenizer_id, str) or not self.tokenizer_id.strip():
            raise ValueError("tokenizer_id must be non-empty")
        if not isinstance(self.exact, bool):
            raise TypeError("exact must be bool")


class TokenCounter(Protocol):
    """Provider/model-compatible token counting adapter."""

    def count_tokens(self, text: str) -> TokenCount:
        ...


@dataclass(frozen=True, slots=True)
class ContextSegment:
    segment_id: str
    layer: ContextLayer
    content: str
    required: bool = False
    priority: int = 0
    evidence_ids: tuple[EvidenceId, ...] = ()
    source_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.segment_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", self.segment_id):
            raise ValueError("segment_id must contain 1-128 safe characters")
        if not isinstance(self.layer, ContextLayer):
            raise TypeError("layer must be ContextLayer")
        if not isinstance(self.content, str) or not self.content.strip():
            raise ValueError("segment content must be non-empty")
        if not isinstance(self.required, bool):
            raise TypeError("required must be bool")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise TypeError("priority must be an integer")
        evidence = tuple(self.evidence_ids)
        sources = tuple(self.source_refs)
        if any(not isinstance(item, EvidenceId) for item in evidence):
            raise TypeError("evidence_ids must contain EvidenceId values")
        if len(evidence) != len(set(evidence)):
            raise ValueError("evidence_ids must be unique")
        if any(not isinstance(item, str) or not item.strip() for item in sources):
            raise ValueError("source_refs must contain non-empty strings")
        if len(sources) != len(set(sources)):
            raise ValueError("source_refs must be unique")
        object.__setattr__(self, "evidence_ids", evidence)
        object.__setattr__(self, "source_refs", sources)


@dataclass(frozen=True, slots=True)
class ContextBudget:
    context_window_tokens: int
    reserved_output_tokens: int
    safety_margin_tokens: int = 0

    def __post_init__(self) -> None:
        for name, value in (
            ("context_window_tokens", self.context_window_tokens),
            ("reserved_output_tokens", self.reserved_output_tokens),
            ("safety_margin_tokens", self.safety_margin_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.context_window_tokens < 1:
            raise ValueError("context_window_tokens must be positive")
        if self.reserved_output_tokens >= self.context_window_tokens:
            raise ValueError("reserved output must be smaller than the context window")
        if self.reserved_output_tokens + self.safety_margin_tokens >= self.context_window_tokens:
            raise ValueError("output reserve and safety margin leave no input capacity")

    @property
    def available_input_tokens(self) -> int:
        return self.context_window_tokens - self.reserved_output_tokens - self.safety_margin_tokens


@dataclass(frozen=True, slots=True)
class ContextCompilationRequest:
    assembly: ContextAssembly
    budget: ContextBudget
    segments: tuple[ContextSegment, ...] = ()
    supplemental_input_texts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.assembly, ContextAssembly):
            raise TypeError("assembly must be ContextAssembly")
        if not isinstance(self.budget, ContextBudget):
            raise TypeError("budget must be ContextBudget")
        segments = tuple(self.segments)
        if any(not isinstance(item, ContextSegment) for item in segments):
            raise TypeError("segments must contain ContextSegment values")
        if len({item.segment_id for item in segments}) != len(segments):
            raise ValueError("context segment IDs must be unique")
        supplemental = tuple(self.supplemental_input_texts)
        if any(
            not isinstance(item, str) or not item.strip() or len(item.encode("utf-8")) > 10_485_760
            for item in supplemental
        ):
            raise ValueError("supplemental input texts must be non-empty strings of at most 10 MiB")
        if sum(len(item.encode("utf-8")) for item in supplemental) > 20_971_520:
            raise ValueError("supplemental input texts exceed the aggregate 20 MiB limit")
        object.__setattr__(self, "segments", segments)
        object.__setattr__(self, "supplemental_input_texts", supplemental)


@dataclass(frozen=True, slots=True)
class CompiledContext:
    text: str
    included_segment_ids: tuple[str, ...]
    omitted_segment_ids: tuple[str, ...]
    included_evidence_ids: tuple[EvidenceId, ...]
    omitted_evidence_ids: tuple[EvidenceId, ...]
    included_source_refs: tuple[str, ...]
    omitted_source_refs: tuple[str, ...]
    input_tokens: int
    available_input_tokens: int
    reserved_output_tokens: int
    safety_margin_tokens: int
    tokenizer_id: str
    token_count_exact: bool
    complete: bool
    incomplete_reason: str | None
    supplemental_input_tokens: int = 0
    supplemental_input_sha256: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.supplemental_input_tokens, bool)
            or not isinstance(self.supplemental_input_tokens, int)
            or not 0 <= self.supplemental_input_tokens <= self.input_tokens
        ):
            raise ValueError("supplemental_input_tokens must be between zero and input_tokens")
        if self.input_tokens > self.available_input_tokens:
            raise ValueError("compiled context exceeds its available input budget")
        if self.supplemental_input_tokens:
            if not isinstance(self.supplemental_input_sha256, str) or not re.fullmatch(
                r"[0-9a-f]{64}", self.supplemental_input_sha256,
            ):
                raise ValueError("supplemental input requires a SHA-256 content binding")
        elif self.supplemental_input_sha256 is not None:
            raise ValueError("supplemental input digest requires a positive supplemental token count")
        if self.complete and (self.omitted_segment_ids or self.incomplete_reason is not None):
            raise ValueError("complete context cannot omit segments or carry an incomplete reason")
        if not self.complete and (not self.incomplete_reason or not self.incomplete_reason.strip()):
            raise ValueError("incomplete context requires an explicit reason")


class ContextBudgetExceeded(RuntimeError):
    """Mandatory context cannot fit without violating the request's token budget."""


class ContextCompiler:
    """Compiles L0-L3 context without silent truncation or evidence loss."""

    @staticmethod
    def _fact_segment(fact, index: int) -> ContextSegment:
        payload = {
            "node_id": fact.node.node_id.value,
            "node_type": fact.node.node_type.value,
            "canonical_ref": fact.node.canonical_ref,
            "path": [
                {
                    "edge_id": edge.edge_id.value,
                    "edge_type": edge.edge_type.value,
                    "from_node": edge.from_node.value,
                    "to_node": edge.to_node.value,
                    "source_ref": edge.source_ref,
                    "evidence_grade": edge.evidence_grade.value,
                }
                for edge in fact.path_edges
            ],
        }
        return ContextSegment(
            segment_id=f"retrieved:{fact.node.node_id.value}",
            layer=ContextLayer.RETRIEVED_EVIDENCE,
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            required=False,
            priority=0,
            evidence_ids=tuple(item.evidence_id for item in fact.evidence_refs),
            source_refs=tuple(sorted({item.source_ref for item in fact.evidence_refs})),
        )

    @staticmethod
    def _render(segments: tuple[ContextSegment, ...]) -> str:
        chunks = []
        for segment in segments:
            chunks.append(f"[[{segment.layer.name}:{segment.segment_id}]]\n{segment.content}")
        return "\n\n".join(chunks)

    def _compile(
        self,
        request: ContextCompilationRequest,
        token_counter: TokenCounter,
    ) -> CompiledContext:
        if not isinstance(request, ContextCompilationRequest):
            raise TypeError("request must be ContextCompilationRequest")
        if not callable(getattr(token_counter, "count_tokens", None)):
            raise TypeError("token_counter must implement count_tokens(text)")

        fact_segments = tuple(
            self._fact_segment(fact, index)
            for index, fact in enumerate(request.assembly.facts)
        )
        segments = (*request.segments, *fact_segments)
        if len({item.segment_id for item in segments}) != len(segments):
            raise ValueError("context segment IDs must be unique across all layers")

        ordered = tuple(sorted(
            enumerate(segments),
            key=lambda pair: (int(pair[1].layer), -pair[1].priority, pair[0]),
        ))
        order_index = {segment.segment_id: index for index, segment in ordered}
        required = tuple(segment for _, segment in ordered if segment.required)
        optional = tuple(segment for _, segment in ordered if not segment.required)

        required_text = self._render(required)
        required_count = token_counter.count_tokens(required_text)
        if not isinstance(required_count, TokenCount):
            raise TypeError("token counter must return TokenCount")
        supplemental_text = "\n\n".join(request.supplemental_input_texts)
        supplemental_count = (
            token_counter.count_tokens(supplemental_text)
            if request.supplemental_input_texts
            else TokenCount(0, required_count.tokenizer_id, required_count.exact)
        )
        if not isinstance(supplemental_count, TokenCount):
            raise TypeError("token counter must return TokenCount")
        if (
            supplemental_count.tokenizer_id != required_count.tokenizer_id
            or supplemental_count.exact != required_count.exact
        ):
            raise ValueError("tokenizer identity or precision changed during supplemental input counting")
        if request.supplemental_input_texts and request.budget.safety_margin_tokens < 1:
            raise ValueError("supplemental provider messages require a positive safety margin")
        token_count_exact = required_count.exact and supplemental_count.exact and not request.supplemental_input_texts
        if not token_count_exact and request.budget.safety_margin_tokens < 1:
            raise ValueError("approximate token counting requires a positive safety margin")
        effective_available = request.budget.available_input_tokens - supplemental_count.count
        if effective_available < 0 or required_count.count > effective_available:
            raise ContextBudgetExceeded(
                f"mandatory context and supplemental provider messages require "
                f"{required_count.count + supplemental_count.count} tokens; "
                f"only {request.budget.available_input_tokens} are available"
            )

        selected = list(required)
        omitted: list[ContextSegment] = []
        current_count = required_count
        for candidate in optional:
            trial = tuple(sorted(
                (*selected, candidate),
                key=lambda item: (int(item.layer), -item.priority, order_index[item.segment_id]),
            ))
            measured = token_counter.count_tokens(self._render(trial))
            if not isinstance(measured, TokenCount):
                raise TypeError("token counter must return TokenCount")
            if measured.tokenizer_id != required_count.tokenizer_id:
                raise ValueError("tokenizer identity changed during one compilation")
            if measured.exact != required_count.exact:
                raise ValueError("token-count precision changed during one compilation")
            if not measured.exact and request.budget.safety_margin_tokens < 1:
                raise ValueError("approximate token counting requires a positive safety margin")
            if measured.count <= effective_available:
                selected = list(trial)
                current_count = measured
            else:
                omitted.append(candidate)

        final_segments = tuple(sorted(
            selected,
            key=lambda item: (int(item.layer), -item.priority, order_index[item.segment_id]),
        ))
        final_text = self._render(final_segments)
        final_count = token_counter.count_tokens(final_text)
        if final_count.tokenizer_id != required_count.tokenizer_id or final_count.exact != required_count.exact:
            raise ValueError("tokenizer identity or precision changed during one compilation")
        if final_count.count + supplemental_count.count > request.budget.available_input_tokens:
            raise RuntimeError("final context and supplemental token count diverged from the accepted budget")
        included_evidence = {
            item for segment in final_segments for item in segment.evidence_ids
        }
        omitted_evidence = {
            item for segment in omitted for item in segment.evidence_ids
        }
        included_sources = {item for segment in final_segments for item in segment.source_refs}
        omitted_sources = {item for segment in omitted for item in segment.source_refs}
        reason = None
        complete = request.assembly.complete and not omitted
        if omitted and not request.assembly.complete:
            reason = f"source_incomplete:{request.assembly.incomplete_reason or 'unknown'};budget_omissions"
        elif omitted:
            reason = "optional_segments_omitted_to_fit_token_budget"
        elif not request.assembly.complete:
            reason = request.assembly.incomplete_reason or "source_context_incomplete"

        return CompiledContext(
            text=final_text,
            included_segment_ids=tuple(item.segment_id for item in final_segments),
            omitted_segment_ids=tuple(item.segment_id for item in omitted),
            included_evidence_ids=tuple(sorted(included_evidence, key=lambda item: item.value)),
            omitted_evidence_ids=tuple(sorted(omitted_evidence, key=lambda item: item.value)),
            included_source_refs=tuple(sorted(included_sources)),
            omitted_source_refs=tuple(sorted(omitted_sources)),
            input_tokens=final_count.count + supplemental_count.count,
            available_input_tokens=request.budget.available_input_tokens,
            reserved_output_tokens=request.budget.reserved_output_tokens,
            safety_margin_tokens=request.budget.safety_margin_tokens,
            tokenizer_id=final_count.tokenizer_id,
            token_count_exact=token_count_exact,
            complete=complete,
            incomplete_reason=reason,
            supplemental_input_tokens=supplemental_count.count,
            supplemental_input_sha256=(
                sha256(supplemental_text.encode("utf-8")).hexdigest()
                if request.supplemental_input_texts else None
            ),
        )


    def compile(
        self,
        request: ContextCompilationRequest,
        token_counter: TokenCounter,
        *,
        telemetry: TelemetrySink | None = None,
        request_ref: str | None = None,
    ) -> CompiledContext:
        if telemetry is not None and not callable(getattr(telemetry, "record", None)):
            raise TypeError("telemetry must implement record(event)")
        if request_ref is not None and (not isinstance(request_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_ref)):
            raise ValueError("request_ref must contain 1-128 safe characters")
        started = time.monotonic()
        try:
            result = self._compile(request, token_counter)
        except Exception as error:
            segment_count = 0
            source_count = 0
            if isinstance(request, ContextCompilationRequest):
                segment_count = len(request.segments) + len(request.assembly.facts)
                source_count = len({source for segment in request.segments for source in segment.source_refs})
            record_telemetry(telemetry, TelemetryEvent(
                kind=TelemetryKind.CONTEXT_COMPILATION_FAILED, observed_at=utc_now(),
                request_ref=request_ref, duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                context_segment_count=segment_count, context_source_count=source_count,
                budget_overrun=isinstance(error, ContextBudgetExceeded), error_code=type(error).__name__,
            ))
            raise
        all_segments = (*request.segments, *(self._fact_segment(fact, index) for index, fact in enumerate(request.assembly.facts)))
        included = set(result.included_segment_ids)
        layer_counts = {}
        for segment in all_segments:
            if segment.segment_id in included:
                key = segment.layer.name.lower()
                layer_counts[key] = layer_counts.get(key, 0) + 1
        record_telemetry(telemetry, TelemetryEvent(
            kind=TelemetryKind.CONTEXT_COMPILED, observed_at=utc_now(), request_ref=request_ref,
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            estimated_input_tokens=result.input_tokens, context_segment_count=len(result.included_segment_ids),
            context_source_count=len(result.included_source_refs), omitted_segment_count=len(result.omitted_segment_ids),
            context_token_count=result.input_tokens, tokenizer_id=result.tokenizer_id,
            token_count_exact=result.token_count_exact, context_complete=result.complete,
            context_layer_segment_counts=tuple(sorted(layer_counts.items())), budget_overrun=False,
        ))
        return result
