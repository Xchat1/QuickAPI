"""Render structured API histories and interpret client-declared tool calls."""

import json
from dataclasses import dataclass
from uuid import uuid4

from .api_attachments import anthropic_attachment, openai_attachment, required_string


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def objects(value, field):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{field} must be an array of objects")
    return value


def text_value(value, field):
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    return value


def tools_instruction(tools):
    if not tools:
        return ""
    return (
        "The user has declared the following tools available for use. "
        "To use a tool, respond with ONLY a JSON object of the form "
        '{"type":"tool_use","id":"<id>","name":"<tool name>","input":{...}}. '
        "Do not wrap it in markdown.\nTools:\n" + compact(tools) + "\n\n"
    )


def parse_tool_calls(text, names):
    if not names:
        return []
    candidate = text.strip()
    if candidate.startswith("```") and candidate.endswith("```"):
        _, _, candidate = candidate[:-3].partition("\n")
        candidate = candidate.strip()
    if not candidate.startswith(("{", "[")):
        return []
    try:
        value = json.loads(candidate)
        compact(value).encode("utf-8")
    except (ValueError, RecursionError):
        return []
    result = []
    for call in value if isinstance(value, list) else [value]:
        if not isinstance(call, dict) or call.get("type") != "tool_use":
            return []
        name, args = call.get("name"), call.get("input", {})
        if not isinstance(name, str) or name not in names or not isinstance(args, dict):
            return []
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = "toolu_" + uuid4().hex
        result.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
    return result


def tools_disabled(body):
    choice = body.get("tool_choice")
    return choice == "none" or isinstance(choice, dict) and choice.get("type") == "none"


def declared_tools(body, anthropic):
    tools = objects(body.get("tools") or [], "tools")
    if tools_disabled(body):
        return [], set()
    names = set()
    for tool in tools:
        definition = tool if anthropic else tool.get("function")
        if not isinstance(definition, dict):
            raise TypeError("tool is missing its function definition")
        names.add(required_string(definition.get("name"), "tool name"))
    return tools, names


@dataclass
class Prompt:
    text: str
    tail: str
    final: str
    attachments: list
    tool_names: set


def call_ref(value):
    if value is None:
        return ""
    return " [id=" + compact(text_value(value, "tool call ID")) + "]"


def render_openai(message, attachments):
    role = required_string(message.get("role"), "message role")
    lines = []
    for call in objects(message.get("tool_calls") or [], "tool_calls"):
        fn = call.get("function")
        if not isinstance(fn, dict):
            raise TypeError("tool call requires a function")
        name = required_string(fn.get("name"), "function name")
        args = text_value(fn.get("arguments", "{}"), "function arguments")
        lines.append(f"ToolCall {name}({args})" + call_ref(call.get("id")))
    content = message.get("content")
    if content is None:
        return lines
    if not isinstance(content, str):
        parts = []
        for block in objects(content, "content"):
            kind = block.get("type")
            if kind == "text":
                parts.append(text_value(block.get("text"), "text"))
            elif kind == "refusal":
                parts.append("[refusal] " + text_value(block.get("refusal"), "refusal"))
            elif kind in ("image_url", "file"):
                attachments.append(openai_attachment(block))
            else:
                raise ValueError("unsupported OpenAI content part")
        content = "".join(parts)
    if content:
        label = "System" if role in ("system", "developer") else role.title()
        if role == "tool":
            label += call_ref(message.get("tool_call_id"))
        lines.append(f"{label}: {content}")
    return lines


def anthropic_system(value):
    if value is None:
        return []
    if isinstance(value, str):
        return ["System: " + value] if value else []
    return [
        "System: " + text_value(block.get("text"), "system text")
        for block in objects(value, "system")
        if block.get("type") == "text"
    ]


def render_anthropic(message, attachments):
    role = required_string(message.get("role"), "message role")
    if role not in ("assistant", "user"):
        raise ValueError("Anthropic message role must be user or assistant")
    label = role.title()
    content = message.get("content")
    if isinstance(content, str):
        return [f"{label}: {content}"] if content else []
    lines = []
    for block in objects(content, "content"):
        kind = block.get("type")
        if kind == "text":
            lines.append(f"{label}: " + text_value(block.get("text"), "text"))
        elif kind in ("image", "document"):
            attachments.append(anthropic_attachment(block))
        elif kind == "tool_use":
            name = required_string(block.get("name"), "tool name")
            lines.append(
                f"ToolUse {name}({compact(block.get('input', {}))})" + call_ref(block.get("id"))
            )
        elif kind == "tool_result":
            value = block.get("content", "")
            if not isinstance(value, str):
                parts = []
                for part in objects(value, "tool result content"):
                    if part.get("type") == "text":
                        parts.append(text_value(part.get("text"), "tool result text"))
                    elif part.get("type") in ("image", "document"):
                        attachments.append(anthropic_attachment(part))
                value = "".join(parts)
            label_result = "ToolResult (error)" if block.get("is_error") else "ToolResult"
            label_result += call_ref(block.get("tool_use_id"))
            lines.append(f"{label_result}: {value}")
        elif kind not in ("thinking", "redacted_thinking"):
            raise ValueError("unsupported Anthropic content block")
    return lines


def render(body, anthropic):
    messages = objects(body.get("messages"), "messages")
    if not messages:
        raise ValueError("messages is empty")
    tools, names = declared_tools(body, anthropic)
    preamble = anthropic_system(body.get("system")) if anthropic else []
    if instruction := tools_instruction(tools).rstrip():
        preamble.append(instruction)
    render_message = render_anthropic if anthropic else render_openai
    history, attachments = [], []
    final = ""
    for message in messages:
        lines = render_message(message, attachments)
        final = "\n\n".join(lines).strip()
        history.extend(lines)
    if not history and not attachments:
        raise ValueError("messages rendered to empty text")
    text = "\n\n".join(preamble + history).strip()
    tail = "\n\n".join(history).strip() if anthropic else text
    return Prompt(text, tail, final, attachments, names)
