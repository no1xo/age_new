"""OpenAI-native serialization for provider-neutral tool-call history."""
from __future__ import annotations

from age_new.model_registry import ToolCallRound


def chat_completion_history_messages(history: tuple[ToolCallRound, ...]) -> list[dict]:
    messages: list[dict] = []
    for round_item in history:
        messages.append({
            "role": "assistant",
            "content": round_item.assistant_text or None,
            "tool_calls": [
                {
                    "id": proposal.call_id,
                    "type": "function",
                    "function": {
                        "name": proposal.name,
                        "arguments": proposal.arguments_json,
                    },
                }
                for proposal in round_item.tool_calls
            ],
        })
        messages.extend(
            {
                "role": "tool",
                "tool_call_id": result.call_id,
                "content": result.output_json,
            }
            for result in round_item.tool_results
        )
    return messages


def responses_api_followup_items(round_item: ToolCallRound) -> list[dict]:
    """Return correlated outputs for the immediately preceding Responses state.

    The Responses API retains prior assistant output via previous_response_id.
    Reconstructing function_call items would lose provider output-item metadata
    and can duplicate prior conversation state, so only function_call_output
    inputs are emitted here.
    """
    if not round_item.provider_request_ref:
        raise ValueError("Responses API tool history requires the exact previous response ID")
    return [
        {
            "type": "function_call_output",
            "call_id": result.call_id,
            "output": result.output_json,
        }
        for result in round_item.tool_results
    ]
