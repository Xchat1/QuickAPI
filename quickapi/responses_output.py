"""Encode a Quick turn as an OpenAI Responses object or typed SSE events."""

import time
from io import StringIO
from itertools import count

from .api_prompt import compact
from .errors import UpstreamError
from .model_ids import public_model_id


def _usage(raw):
    if not raw:
        return None
    cached = raw.get("cache_read_input_tokens", 0)
    cache_written = raw.get("cache_write_input_tokens", 0)
    inputs = raw.get("input_tokens", 0) + cache_written + cached
    outputs = raw.get("output_tokens", 0)
    return {
        "input_tokens": inputs,
        "input_tokens_details": {
            "cached_tokens": cached,
            "cache_write_tokens": cache_written,
        },
        "output_tokens": outputs,
        "output_tokens_details": {"reasoning_tokens": raw.get("reasoning_tokens", 0)},
        "total_tokens": inputs + outputs,
    }


def _part(text):
    return {"type": "output_text", "text": text, "annotations": [], "logprobs": []}


class ResponsesWriter:
    """Encode one response. on_completed, when supplied, receives the final JSON synchronously."""

    def __init__(
        self,
        model,
        req_id,
        custom_tools=None,
        *,
        request_options=None,
        on_completed=None,
    ):
        options = request_options or {}
        self.base = {
            "id": "resp_" + req_id,
            "object": "response",
            "created_at": int(time.time()),
            "model": public_model_id(model),
            "completed_at": None,
            "error": None,
            "incomplete_details": None,
            "instructions": options.get("instructions"),
            "metadata": options.get("metadata") or {},
            "parallel_tool_calls": options.get("parallel_tool_calls", True),
            "previous_response_id": options.get("previous_response_id"),
            "reasoning": options.get("reasoning"),
            "store": options.get("store", True),
            "tool_choice": options.get("tool_choice", "auto"),
            "tools": options.get("tools") or [],
            "usage": None,
        }
        self._req_id = req_id
        self._msg_id = "msg_" + req_id
        self._custom_tools = set(custom_tools or ())
        self._on_completed = on_completed
        self._sequence = count()
        self._text = StringIO()
        self._text_open = False

    def _event(self, event_type, **fields):
        return {
            "type": "response." + event_type,
            "sequence_number": next(self._sequence),
            **fields,
        }

    def _message(self, content, status):
        return {
            "type": "message",
            "id": self._msg_id,
            "role": "assistant",
            "content": content,
            "status": status,
        }

    def _open_text(self):
        self._text_open = True
        yield self._event(
            "output_item.added", output_index=0, item=self._message([], "in_progress")
        )
        yield self._event(
            "content_part.added",
            item_id=self._msg_id,
            output_index=0,
            content_index=0,
            part=_part(""),
        )

    def start(self, buffered):
        for event in ("created", "in_progress"):
            yield self._event(
                event, response={**self.base, "status": "in_progress", "output": []}
            )
        if not buffered:
            yield from self._open_text()

    def text(self, delta):
        self._text.write(delta)
        yield self._event(
            "output_text.delta",
            item_id=self._msg_id,
            output_index=0,
            content_index=0,
            delta=delta,
            logprobs=[],
        )

    def _output(self, value, calls):
        items = []
        for index, call in enumerate(calls):
            name = call["name"]
            namespace, _, short_name = name.rpartition(".")
            item = {"call_id": call["id"], "name": short_name}
            if namespace:
                item["namespace"] = namespace
            if name in self._custom_tools:
                raw_input = call["input"].get("input")
                if not isinstance(raw_input, str):
                    # The assistant failed to produce the declared free-form argument.
                    # Keep the original reply available as text.
                    items = []
                    break
                item.update(
                    type="custom_tool_call",
                    id=f"ctc_{self._req_id}_{index}",
                    input=raw_input,
                )
            else:
                item.update(
                    type="function_call",
                    id=f"fc_{self._req_id}_{index}",
                    arguments=compact(call["input"]),
                    status="completed",
                )
            items.append(item)
        choice = self.base["tool_choice"]
        if not self.base["parallel_tool_calls"] and len(items) > 1:
            raise UpstreamError(
                "The model returned multiple tool calls with parallel_tool_calls disabled.",
                502,
                "tool_choice_not_satisfied",
            )
        if choice == "required" and not items:
            raise UpstreamError(
                "The model did not return a required tool call.",
                502,
                "tool_choice_not_satisfied",
            )
        if isinstance(choice, dict) and choice.get("type") in {"function", "custom"}:
            selected_type = (
                "function_call" if choice["type"] == "function" else "custom_tool_call"
            )
            selected_name = choice["name"]
            if choice.get("namespace"):
                selected_name = choice["namespace"] + "." + selected_name
            if not items or any(
                call["name"] != selected_name or item["type"] != selected_type
                for call, item in zip(calls, items)
            ):
                raise UpstreamError(
                    "The model did not return the selected tool call.",
                    502,
                    "tool_choice_not_satisfied",
                )
        return items or [self._message([_part(value)], "completed")]

    def _completed(self, output, usage):
        response = {
            **self.base,
            "status": "completed",
            "completed_at": int(time.time()),
            "model": public_model_id(usage.get("resolved_model_id"))
            or self.base["model"],
            "output": output,
            "usage": _usage(usage),
        }
        if self._on_completed is not None:
            callback, self._on_completed = self._on_completed, None
            callback(response)
        return response

    def complete(self, value, calls, usage):
        return self._completed(self._output(value, calls), usage)

    def _tool_events(self, index, item):
        if item["type"] == "custom_tool_call":
            event, field = "custom_tool_call_input", "input"
            initial = {**item, field: ""}
        else:
            event, field = "function_call_arguments", "arguments"
            initial = {**item, field: "", "status": "in_progress"}
        yield self._event("output_item.added", output_index=index, item=initial)
        position = {"output_index": index, "item_id": item["id"]}
        yield self._event(event + ".delta", **position, delta=item[field])
        yield self._event(event + ".done", **position, **{field: item[field]})
        yield self._event("output_item.done", output_index=index, item=item)

    def finish(self, buffered, value, calls, usage):
        if not buffered:
            value = self._text.getvalue()
        output = self._output(value, calls)
        # Prepare the continuation before a client can act on a completed tool item.
        completed = self._completed(output, usage)
        for index, item in enumerate(output):
            if item["type"] != "message":
                yield from self._tool_events(index, item)
                continue
            if buffered:
                yield from self._open_text()
                if value:
                    yield from self.text(value)
            position = {
                "item_id": self._msg_id,
                "output_index": index,
                "content_index": 0,
            }
            yield self._event("output_text.done", **position, text=value, logprobs=[])
            yield self._event("content_part.done", **position, part=item["content"][0])
            yield self._event("output_item.done", output_index=index, item=item)
        yield self._event("completed", response=completed)

    def fail(self, error):
        details = error["error"]
        upstream_code = details.get("code")
        code = (
            "rate_limit_exceeded"
            if upstream_code in {"rate_limited", "rate_limit_exceeded"}
            or details.get("type") == "rate_limit_error"
            else "server_error"
        )
        output = []
        if self._text_open:
            output.append(self._message([_part(self._text.getvalue())], "incomplete"))
        yield self._event(
            "failed",
            response={
                **self.base,
                "status": "failed",
                "output": output,
                "error": {
                    "code": code,
                    "type": upstream_code,
                    "message": details["message"],
                },
            },
        )
