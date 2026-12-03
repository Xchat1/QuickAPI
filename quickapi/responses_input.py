"""Translate Responses inputs and client-run tools into the shared chat representation."""

from .api_attachments import required_string
from .api_prompt import compact, objects, text_value


def _tool_name(name, namespace=None):
    name = required_string(name, "tool name")
    if "." in name:
        raise ValueError("tool name cannot contain a namespace separator")
    if namespace is None:
        return name
    namespace = required_string(namespace, "tool namespace")
    if "." in namespace:
        raise ValueError("tool namespace cannot contain a namespace separator")
    return f"{namespace}.{name}"


def _content(value):
    if isinstance(value, str):
        return value
    result = []
    for part in objects(value, "content"):
        kind = part.get("type")
        if kind in ("input_text", "output_text"):
            result.append({"type": "text", "text": text_value(part.get("text"), "text")})
        elif kind == "refusal":
            result.append(
                {"type": "refusal", "refusal": text_value(part.get("refusal"), "refusal")}
            )
        elif kind in ("input_image", "input_file"):
            if part.get("file_id") is not None:
                raise ValueError(
                    "stored OpenAI file IDs are unavailable; supply image_url, file_url or file_data"
                )
            if kind == "input_image":
                source = {"url": required_string(part.get("image_url"), "input_image.image_url")}
                if part.get("detail") is not None:
                    source["detail"] = part["detail"]
                result.append({"type": "image_url", "image_url": source})
            else:
                file = {}
                if part.get("file_data") is not None:
                    data = required_string(part["file_data"], "input_file.file_data")
                    file["file_data"] = (
                        data
                        if data.startswith("data:")
                        else "data:application/octet-stream;base64," + data
                    )
                else:
                    file["url"] = required_string(part.get("file_url"), "input_file.file_url")
                if part.get("filename") is not None:
                    file["filename"] = required_string(part["filename"], "input_file.filename")
                result.append({"type": "file", "file": file})
        else:
            raise ValueError(f"unsupported Responses content type: {kind}")
    return result


def _message(item):
    kind = item.get("type", "message")
    if kind == "item_reference" or (kind == "message" and "id" in item and "content" not in item):
        raise ValueError(
            "stored item references are unavailable; supply the message or tool call itself"
        )
    if kind == "message":
        role = item.get("role")
        if role not in ("developer", "system", "user", "assistant"):
            raise ValueError("message role must be developer, system, user or assistant")
        return {"role": role, "content": _content(item.get("content"))}
    if kind in ("function_call", "custom_tool_call"):
        name = _tool_name(item.get("name"), item.get("namespace"))
        call_id = required_string(item.get("call_id"), f"{kind}.call_id")
        if kind == "custom_tool_call":
            args = compact({"input": text_value(item.get("input"), "custom_tool_call.input")})
        else:
            args = text_value(item.get("arguments"), "function_call.arguments")
        call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}
        return {"role": "assistant", "tool_calls": [call]}
    if kind in ("function_call_output", "custom_tool_call_output"):
        return {
            "role": "tool",
            "tool_call_id": required_string(item.get("call_id"), f"{kind}.call_id"),
            "content": _content(item.get("output")),
        }
    if kind == "reasoning":
        summaries = []
        for part in objects(item.get("summary", []), "reasoning.summary"):
            if part.get("type") != "summary_text":
                raise ValueError("unsupported reasoning summary type")
            summaries.append(text_value(part.get("text"), "reasoning summary text"))
        if any(summaries):
            return {
                "role": "assistant",
                "content": "Previous reasoning summary:\n" + "\n".join(summaries),
            }
        return None
    raise ValueError(f"unsupported Responses input item type: {kind}")


def _definition(tool, namespace):
    kind = tool.get("type")
    if kind not in ("function", "custom"):
        if isinstance(kind, str) and kind.startswith("web_search"):
            raise ValueError(
                'hosted web search is unavailable; for Codex set web_search = "disabled"'
            )
        raise ValueError(
            f"unsupported Responses tool type: {kind}; use client-declared function or custom tools"
        )
    name = _tool_name(tool.get("name"), namespace)
    description = tool.get("description")
    if description is not None:
        description = text_value(description, "tool description")
    function = {"name": name}
    if description:
        function["description"] = description
    if kind == "custom":
        input_spec = {
            "type": "string",
            "description": "The complete, unmodified input for this tool.",
        }
        format_ = tool.get("format")
        if format_ is not None:
            if not isinstance(format_, dict) or format_.get("type") not in ("text", "grammar"):
                raise ValueError("custom tool format must be text or grammar")
            if format_["type"] == "grammar":
                definition = required_string(
                    format_.get("definition"), "custom tool grammar definition"
                )
                syntax = required_string(format_.get("syntax"), "custom tool grammar syntax")
                input_spec["description"] += f" Use this {syntax} grammar:\n{definition}"
        function["parameters"] = {
            "type": "object",
            "properties": {"input": input_spec},
            "required": ["input"],
            "additionalProperties": False,
        }
    else:
        params = tool.get("parameters")
        if params is not None:
            if not isinstance(params, dict):
                raise ValueError("function parameters must be a JSON Schema object")
            function["parameters"] = params
        if tool.get("strict") is not None:
            if not isinstance(tool["strict"], bool):
                raise ValueError("function strict must be a boolean")
            function["strict"] = tool["strict"]
    return name, {"type": "function", "function": function}


def _tools(body, messages):
    definitions, custom, descriptions = {}, set(), {}
    tools = body.get("tools")
    for tool in objects([] if tools is None else tools, "tools"):
        if tool.get("type") == "namespace":
            namespace = required_string(tool.get("name"), "namespace name")
            children = objects(tool.get("tools"), "namespace.tools")
            if tool.get("description") is not None:
                descriptions[namespace] = text_value(tool["description"], "namespace description")
        else:
            namespace, children = None, [tool]
        for child in children:
            name, definition = _definition(child, namespace)
            if name in definitions:
                raise ValueError(f"duplicate tool name: {name}")
            definitions[name] = definition
            if child["type"] == "custom":
                custom.add(name)

    choice = body.get("tool_choice", "auto")
    if choice == "none":
        return [], set()
    if isinstance(choice, dict) and choice.get("type") in ("function", "custom"):
        selected = _tool_name(choice.get("name"), choice.get("namespace"))
        if selected not in definitions or (choice["type"] == "custom") != (selected in custom):
            raise ValueError("tool_choice must refer to a declared tool of the same type")
        definitions = {selected: definitions[selected]}
        custom.intersection_update(definitions)
        choice = "required"
    if choice == "required":
        if not definitions:
            raise ValueError("tool_choice required needs at least one tool")
        messages.append(
            {"role": "developer", "content": "You must call a declared tool in this turn."}
        )
    elif choice != "auto":
        raise ValueError(
            "unsupported tool_choice; use auto, none, required or a named function/custom tool"
        )
    if descriptions:
        messages.append(
            {"role": "developer", "content": "Tool namespaces:\n" + compact(descriptions)}
        )
    return list(definitions.values()), custom


def to_chat_request(body: dict) -> tuple[dict, set[str]]:
    if not isinstance(body, dict):
        raise TypeError("the Responses request must be an object")
    if body.get("conversation") is not None or body.get("prompt") is not None:
        raise ValueError("stored OpenAI conversation or prompt references are unavailable")
    if body.get("background"):
        raise ValueError("background Responses are unavailable")
    if "parallel_tool_calls" in body and not isinstance(body["parallel_tool_calls"], bool):
        raise ValueError("parallel_tool_calls must be a boolean")
    metadata = body.get("metadata")
    if metadata is not None and (
        not isinstance(metadata, dict)
        or len(metadata) > 16
        or any(
            not isinstance(k, str) or len(k) > 64 or not isinstance(v, str) or len(v) > 512
            for k, v in metadata.items()
        )
    ):
        raise ValueError(
            "metadata must contain at most 16 string pairs (keys up to 64 characters, values up to 512)"
        )
    text = body.get("text")
    if text is not None:
        if not isinstance(text, dict):
            raise ValueError("text options must be an object")
        format_ = text.get("format")
        if format_ is not None and (not isinstance(format_, dict) or format_.get("type") != "text"):
            raise ValueError("only plain-text Responses output is supported")

    messages = []
    if body.get("instructions") is not None:
        messages.append(
            {"role": "developer", "content": text_value(body["instructions"], "instructions")}
        )
    tools, custom = _tools(body, messages)
    inputs = body.get("input")
    if isinstance(inputs, str):
        messages.append({"role": "user", "content": inputs})
    else:
        for item in objects(inputs, "input"):
            message = _message(item)
            if message is not None:
                messages.append(message)
    result = {"messages": messages, "tools": tools}
    for field in ("stream", "model", "user"):
        if field in body:
            result[field] = body[field]
    if body.get("tool_choice") == "none":
        result["tool_choice"] = "none"
    reasoning = body.get("reasoning")
    if reasoning is not None:
        if not isinstance(reasoning, dict):
            raise ValueError("reasoning must be an object")
        allowed = {
            "effort": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
            "summary": ("auto", "concise", "detailed"),
            "generate_summary": ("auto", "concise", "detailed"),
            "context": ("auto", "current_turn", "all_turns"),
        }
        for key, value in reasoning.items():
            if key == "mode" and isinstance(value, str):
                continue
            if key not in allowed or (value is not None and value not in allowed[key]):
                raise ValueError(f"unsupported reasoning.{key}")
        if reasoning.get("effort") is not None:
            result["reasoning_effort"] = reasoning["effort"]
    return result, custom
