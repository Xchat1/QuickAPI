"""OpenAI and Anthropic envelopes for complete replies and SSE events."""

import time

from .api_prompt import compact
from .model_ids import public_model_id


def openai_usage(raw):
    cached = raw.get("cache_read_input_tokens", 0) + raw.get(
        "cache_write_input_tokens", 0
    )
    prompt = raw.get("input_tokens", 0) + cached
    output = raw.get("output_tokens", 0)
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
    }
    if isinstance(raw.get("model"), str) and raw["model"]:
        usage["quick_reported_mode"] = raw["model"]
    for key in (
        "cache_read_input_tokens",
        "cache_write_input_tokens",
        "cost_usd",
        "context_window",
    ):
        if key in raw:
            usage[key if key.startswith("cache_") else "quick_" + key] = raw[key]
    if "resolved_model_id" in raw:
        usage["quick_resolved_model_id"] = public_model_id(raw["resolved_model_id"])
    return usage


def anthropic_usage(raw):
    usage = {
        "input_tokens": raw.get("input_tokens", 0),
        "output_tokens": raw.get("output_tokens", 0),
    }
    if "cache_read_input_tokens" in raw:
        usage["cache_read_input_tokens"] = raw["cache_read_input_tokens"]
    if "cache_write_input_tokens" in raw:
        usage["cache_creation_input_tokens"] = raw["cache_write_input_tokens"]
    return usage


def openai_tools(calls, streamed):
    result = []
    for index, call in enumerate(calls):
        function = {"name": call["name"], "arguments": compact(call["input"])}
        tool = {"type": "function", "id": call["id"], "function": function}
        if streamed:
            tool["index"] = index
        result.append(tool)
    return result


class OpenAI:
    def __init__(self, model, req_id, include_usage=False):
        self.base = {
            "id": "chatcmpl-" + req_id,
            "model": public_model_id(model),
            "created": int(time.time()),
        }
        self.include_usage = include_usage

    def chunk(self, delta, finish=None):
        return {
            **self.base,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    def start(self, buffered):
        yield self.chunk({"role": "assistant"})

    def text(self, value):
        yield self.chunk({"content": value})

    def complete(self, value, calls, usage):
        message = {"role": "assistant", "content": value}
        if calls:
            message.update(content=None, tool_calls=openai_tools(calls, False))
        response = {
            **self.base,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if calls else "stop",
                }
            ],
        }
        if usage:
            response.update(
                model=public_model_id(usage.get("resolved_model_id"))
                or self.base["model"],
                usage=openai_usage(usage),
            )
        return response

    def finish(self, buffered, value, calls, usage):
        if calls:
            yield self.chunk({"tool_calls": openai_tools(calls, True)})
        elif buffered:
            yield from self.text(value)
        last = self.chunk({}, "tool_calls" if calls else "stop")
        if usage:
            last["model"] = (
                public_model_id(usage.get("resolved_model_id")) or self.base["model"]
            )
            if not self.include_usage:
                last["usage"] = openai_usage(usage)
        yield last
        if self.include_usage and usage:
            yield {**last, "choices": [], "usage": openai_usage(usage)}
        yield "[DONE]"

    def fail(self, error):
        yield error
        yield "[DONE]"


class Anthropic:
    def __init__(self, model, req_id):
        self.base = {
            "id": "msg_" + req_id,
            "model": public_model_id(model),
            "type": "message",
            "role": "assistant",
            "stop_sequence": None,
        }

    def complete(self, value, calls, usage):
        return {
            **self.base,
            "model": public_model_id(usage.get("resolved_model_id"))
            or self.base["model"],
            "content": calls or [{"type": "text", "text": value}],
            "stop_reason": "tool_use" if calls else "end_turn",
            "usage": anthropic_usage(usage),
        }

    def start_text(self):
        return {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }

    def start(self, buffered):
        yield {
            "type": "message_start",
            "message": {
                **self.base,
                "content": [],
                "stop_reason": None,
                "usage": anthropic_usage({}),
            },
        }
        if not buffered:
            yield self.start_text()

    def text(self, value):
        yield {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": value},
        }

    def finish(self, buffered, value, calls, usage):
        if calls:
            for index, call in enumerate(calls):
                yield {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {**call, "input": {}},
                }
                yield {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": compact(call["input"]),
                    },
                }
                yield {"type": "content_block_stop", "index": index}
        else:
            if buffered:
                yield self.start_text()
                yield from self.text(value)
            yield {"type": "content_block_stop", "index": 0}
        yield {
            "type": "message_delta",
            "delta": {
                "stop_reason": "tool_use" if calls else "end_turn",
                "stop_sequence": None,
            },
            "usage": anthropic_usage(usage),
        }
        yield {"type": "message_stop"}

    def fail(self, error):
        yield error


def error_envelope(anthropic, status, code, message):
    kind = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        409: "conflict_error",
        413: "request_too_large",
        429: "rate_limit_error",
        504: "timeout",
    }.get(status)
    if anthropic:
        error = {"type": kind or "api_error", "message": message}
        if code in {
            "content_filter",
            "dlp_blocked",
            "model_not_found",
            "model_mismatch",
            "model_unverified",
        }:
            error["code"] = code
        return {"type": "error", "error": error}
    return {
        "error": {
            "type": kind or "upstream_error",
            "message": message,
            "code": code,
            "param": None,
        }
    }
