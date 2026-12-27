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


def responses_api_history_items(history: tuple[ToolCallRound, ...]) -> list[dict]:
    items: list[dict] = []
    for round_item in history:
        if round_item.assistant_text:
            items.append({
                "role": "assistant",
                "content": [{"type": "output_text", "text": round_item.assistant_text}],
            })
        items.extend(
            {
                "type": "function_call",
                "call_id": proposal.call_id,
                "name": proposal.name,
                "arguments": proposal.arguments_json,
            }
            for proposal in round_item.tool_calls
        )
        items.extend(
            {
                "type": "function_call_output",
                "call_id": result.call_id,
                "output": result.output_json,
            }
            for result in round_item.tool_results
        )
    return items
