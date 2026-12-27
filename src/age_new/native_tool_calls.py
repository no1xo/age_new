"""Bounded orchestration between model tool proposals and the durable ToolExecutor."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
import re
from typing import Callable

from age_new.context_compiler import (
    ContextCompilationRequest,
    ContextCompiler,
    TokenCounter,
)
from age_new.model_registry import (
    InferenceDispatcher,
    InferenceRequest,
    InferenceResponse,
    ToolCallResult,
    ToolCallResultStatus,
    ToolCallRound,
)
from age_new.persistence.operation_journal import OperationStatus
from age_new.tool_executor import (
    ToolExecutionContext, ToolExecutionError, ToolExecutionResult, ToolExecutor,
)


class NativeToolCallCoordinator:
    """Executes one model-returned tool-call batch and prepares a budgeted follow-up."""

    def __init__(
        self,
        executor: ToolExecutor,
        context_compiler: ContextCompiler,
        *,
        max_calls_per_response: int = 8,
    ) -> None:
        if not isinstance(executor, ToolExecutor):
            raise TypeError("executor must be ToolExecutor")
        if not isinstance(context_compiler, ContextCompiler):
            raise TypeError("context_compiler must be ContextCompiler")
        if (
            isinstance(max_calls_per_response, bool)
            or not isinstance(max_calls_per_response, int)
            or not 1 <= max_calls_per_response <= 32
        ):
            raise ValueError("max_calls_per_response must be between 1 and 32")
        self.executor = executor
        self.context_compiler = context_compiler
        self.max_calls_per_response = max_calls_per_response

    def dispatch_and_execute(
        self,
        dispatcher: InferenceDispatcher,
        request: InferenceRequest,
        context_resolver: Callable[[object], ToolExecutionContext],
    ) -> tuple[InferenceResponse, ToolCallRound | None]:
        """Dispatch through the canonical model/provider path, then execute its proposals."""
        if not isinstance(dispatcher, InferenceDispatcher):
            raise TypeError("dispatcher must be InferenceDispatcher")
        response = dispatcher.dispatch(request)
        return response, self.execute_response(request, response, context_resolver)

    def execute_response(
        self,
        request: InferenceRequest,
        response: InferenceResponse,
        context_resolver: Callable[[object], ToolExecutionContext],
    ) -> ToolCallRound | None:
        """Execute only proposals from the exact inference request and registry snapshot."""
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        if not isinstance(response, InferenceResponse):
            raise TypeError("response must be InferenceResponse")
        if not callable(context_resolver):
            raise TypeError("context_resolver must be callable")
        if response.request_ref != request.request_ref or response.model_id != request.model_id:
            raise ValueError("tool-call response does not match its inference request")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", response.provider_request_ref):
            raise ValueError("tool-call response provider reference is not safe for durable history")
        if tuple(request.tools) != self.executor.snapshot.definitions:
            raise ValueError("inference tool declarations do not match the pinned ToolRegistry snapshot")
        if not response.tool_calls:
            return None
        if len(response.tool_calls) > self.max_calls_per_response:
            raise ValueError("provider returned more tool calls than the coordinator limit")
        prior_call_ids = {
            proposal.call_id
            for prior_round in request.tool_history
            for proposal in prior_round.tool_calls
        }
        if any(proposal.call_id in prior_call_ids for proposal in response.tool_calls):
            raise ValueError("provider reused a tool call ID from an earlier round")

        resolved = []
        for proposal in response.tool_calls:
            registration = self.executor.snapshot.resolve_tool(proposal.name)
            context = context_resolver(proposal)
            if not isinstance(context, ToolExecutionContext):
                raise TypeError("context_resolver must return trusted ToolExecutionContext values")
            resolved.append((proposal, registration, context))

        results = []
        for proposal, registration, context in resolved:
            key_material = f"{request.request_ref}:{proposal.call_id}".encode("utf-8")
            idempotency_key = "native-tool:" + sha256(key_material).hexdigest()
            try:
                result: ToolExecutionResult = self.executor.execute(
                    proposal,
                    context,
                    idempotency_key=idempotency_key,
                )
            except ToolExecutionError as error:
                if error.status is not OperationStatus.FAILED:
                    raise
                error_code = error.error_code or "ToolOperationNotReplayable"
                if error_code in {"InterruptedError", "TimeoutError"}:
                    raise
                output_json = json.dumps(
                    {
                        "status": "failed",
                        "error_code": error_code,
                        "operation_id": str(error.operation_id),
                    },
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                )
                results.append(ToolCallResult(
                    proposal.call_id,
                    registration.definition.name,
                    output_json,
                    None,
                    ToolCallResultStatus.FAILED,
                    error_code,
                ))
            else:
                results.append(result.as_model_result(registration.definition.name))

        return ToolCallRound(
            assistant_text=response.output_text,
            tool_calls=response.tool_calls,
            tool_results=tuple(results),
            provider_request_ref=response.provider_request_ref,
        )

    def prepare_followup_request(
        self,
        request: InferenceRequest,
        completed_round: ToolCallRound,
        compilation_request: ContextCompilationRequest,
        token_counter: TokenCounter,
        *,
        request_ref: str,
        tool_choice: str = "auto",
    ) -> InferenceRequest:
        """Recompile context with supplemental protocol-history budget, without duplicating it in prompt text."""
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        if not isinstance(completed_round, ToolCallRound):
            raise TypeError("completed_round must be ToolCallRound")
        if not isinstance(compilation_request, ContextCompilationRequest):
            raise TypeError("compilation_request must be ContextCompilationRequest")
        if not callable(getattr(token_counter, "count_tokens", None)):
            raise TypeError("token_counter must implement count_tokens(text)")
        if not isinstance(request_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_ref):
            raise ValueError("request_ref must contain 1-128 safe characters")
        if request_ref == request.request_ref:
            raise ValueError("follow-up inference request_ref must be new")
        if tool_choice not in {"auto", "none", "required"}:
            raise ValueError("tool_choice must be auto, none or required")

        if compilation_request.budget.reserved_output_tokens != request.max_output_tokens:
            raise ValueError("follow-up context must preserve the request output-token reserve")
        if compilation_request.budget.available_input_tokens != request.context.available_input_tokens:
            raise ValueError("follow-up context must preserve the request input-token capacity")
        history = (*request.tool_history, completed_round)
        supplemental = tuple(item.budget_text() for item in history)
        next_compilation = replace(
            compilation_request,
            supplemental_input_texts=supplemental,
        )
        compiled = self.context_compiler.compile(next_compilation, token_counter)
        if compiled.tokenizer_id != request.context.tokenizer_id:
            raise ValueError("follow-up context tokenizer must match the active inference request")
        return replace(
            request,
            request_ref=request_ref,
            context=compiled,
            tool_history=history,
            tool_choice=tool_choice,
        )
