"""
providers/message_adapter.py

Converts Anthropic-format message history to OpenAI/Mistral format.

Anthropic uses content blocks inside each message:
  - assistant: [{"type": "text", ...}, {"type": "tool_use", ...}]
  - user:      [{"type": "tool_result", "tool_use_id": "...", ...}]

OpenAI/Mistral uses:
  - assistant: {"content": "text", "tool_calls": [{...}]}
  - tool:      {"role": "tool", "tool_call_id": "...", "content": "..."}
"""

import json


def anthropic_to_openai_messages(messages: list[dict]) -> list[dict]:
    """
    Convert an Anthropic-format message list to OpenAI/Mistral format.
    Returns a new list — does not mutate the input.
    """
    result = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", "")

        # Plain string content — already valid for both formats
        if isinstance(content, str):
            result.append({"role": role, "content": content})
            continue

        if role == "assistant":
            text_parts = []
            tool_calls = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "tool_use":
                    tool_calls.append(
                        {
                            "id": block["id"],
                            "type": "function",
                            "function": {
                                "name": block["name"],
                                "arguments": json.dumps(block.get("input", {})),
                            },
                        }
                    )
            out = {"role": "assistant", "content": "\n".join(text_parts)}
            if tool_calls:
                out["tool_calls"] = tool_calls
            result.append(out)

        elif role == "user":
            # tool_result blocks → role="tool" messages; text blocks → role="user" message
            text_parts = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_result":
                    tool_content = block.get("content", "")
                    # content may itself be a list of text blocks
                    if isinstance(tool_content, list):
                        tool_content = "\n".join(
                            b.get("text", "") for b in tool_content if isinstance(b, dict)
                        )
                    result.append(
                        {
                            "role": "tool",
                            "tool_call_id": block.get("tool_use_id", "unknown"),
                            "content": str(tool_content),
                        }
                    )
                elif btype == "text":
                    text_parts.append(block.get("text", ""))
            if text_parts:
                result.append({"role": "user", "content": "\n".join(text_parts)})

        else:
            # Passthrough for any unknown role
            result.append({"role": role, "content": str(content)})

    return result
