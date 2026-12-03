"""HTTP routes for the OpenAI Chat Completions and Anthropic Messages APIs."""

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import aclosing
from uuid import uuid4

from aiohttp import web

from .admin_metrics import current_call
from .api_attachments import materialize
from .api_prompt import compact, parse_tool_calls, render, text_value, tools_disabled
from .api_responses import Anthropic, OpenAI, error_envelope
from .errors import UpstreamError
from .filetools import serve_turn
from .keys import BRIDGE, CONFIG, METRICS
from .model_ids import public_model_id
from .responses_state import RESPONSE_HISTORY, ResponseHistory, prepare_responses

# Unknown Bedrock model identifiers and Claude product IDs should never
# silently run on the default mode as if the requested model had answered.
_PROVIDER_MODEL = re.compile(
    r"^(?:arn:[^:]+:bedrock:|claude-|(?:(?:us|eu|apac|au|jp|global)\.)?"
    r"(?:anthropic|amazon|meta|mistral|cohere|ai21|deepseek|openai|qwen|google)\.)",
    re.IGNORECASE,
)


async def read_body(request):
    try:
        body = json.loads((await request.read()).decode("utf-8"))
        # Python's decoder admits lone surrogate escapes and non-finite numbers.
        # Both would fail later while encoding a prompt, model ID or tool schema.
        compact(body).encode("utf-8")
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("invalid JSON body") from None
    if not isinstance(body, dict):
        raise TypeError("request body must be a JSON object")
    return body


def conversation_id(body, headers, anthropic):
    header_ids = [headers.get("X-Conversation-Id"), headers.get("X-Session-Id")]
    if anthropic:
        metadata = body.get("metadata")
        user_id = metadata.get("user_id") if isinstance(metadata, dict) else None
        candidates = [*header_ids, *(m.get("id") for m in body["messages"]), user_id]
    else:
        candidates = [body.get("conversation_id"), *header_ids, body.get("user")]
    return next(
        (s.strip() for s in candidates if isinstance(s, str) and s.strip()), None
    )


def make_envelope(request, body, quick, anthropic, response_writer=None):
    modes = quick.get("agent_modes", {})
    model = text_value(body.get("model") or min(modes, default="quick"), "model")
    req_id = request.headers.get("X-Request-Id") or uuid4().hex
    effort = quick.get("thinking_effort", "")
    if anthropic:
        response = Anthropic(model, req_id)
        thinking = body.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            effort = "high"
    else:
        options = body.get("stream_options") or {}
        if not isinstance(options, dict):
            raise ValueError("stream_options must be an object")
        if response_writer is not None:
            # Response IDs identify retained conversation state and must be generated locally.
            response = response_writer(model, uuid4().hex)
        else:
            response = OpenAI(model, req_id, options.get("include_usage") is True)
        effort = text_value(body.get("reasoning_effort") or effort, "reasoning_effort")
        n = body.get("n", 1)
        if type(n) is not int or n != 1:
            raise ValueError("only one completion per request is supported")
    return (
        response,
        modes.get(response.base["model"], quick.get("default_agent_mode", "smart")),
        effort,
    )


async def write_events(response, events, named_events):
    for event in events:
        name = f"event: {event['type']}\n" if named_events else ""
        data = event if isinstance(event, str) else compact(event)
        await response.write(f"{name}data: {data}\n\n".encode())


async def respond(request, writer, events, *, anthropic, stream, names):
    response = None
    text, usage, completed = [], {}, False
    call = current_call.get()
    named_events = anthropic or request.path == "/v1/responses"
    if call is not None:
        # A streaming failure can return a prepared HTTP 200 with an in-band error.
        call.failed = True
    try:
        async for kind, payload in events:
            if kind == "usage" and call is not None:
                call.update(payload)
            # Delay HTTP 200 until the bridge has an upstream event. Handshake,
            # auth, and concurrency errors can still use their proper statuses.
            if stream and response is None:
                response = web.StreamResponse(
                    headers={
                        "Content-Type": "text/event-stream",
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                    }
                )
                await response.prepare(request)
                await write_events(response, writer.start(bool(names)), named_events)
            if kind == "text":
                if stream and not names:
                    await write_events(response, writer.text(payload), named_events)
                else:
                    text.append(payload)
            elif kind == "usage":
                usage.update(payload)
            elif kind == "done":
                completed = True
        if not completed:
            raise UpstreamError("upstream ended before completing the message")
        value = "".join(text)
        calls = parse_tool_calls(value, names)
        if response is None:
            response = web.json_response(writer.complete(value, calls, usage))
        else:
            await write_events(
                response, writer.finish(bool(names), value, calls, usage), named_events
            )
    except (UpstreamError, asyncio.TimeoutError) as exc:
        if isinstance(exc, asyncio.TimeoutError):
            exc = UpstreamError("upstream turn timed out", 504, "timeout")
        error = error_envelope(anthropic, exc.status, exc.code, str(exc))
        if response is None:
            return web.json_response(error, status=exc.status)
        await write_events(response, writer.fail(error), named_events)
        return response
    except (ConnectionError, asyncio.CancelledError):
        raise
    except Exception:  # noqa: BLE001 - an open SSE response needs an in-band error
        # Keep infrastructure exception strings out of API payloads and logs.
        logging.getLogger(__name__).error("unexpected exception during Quick turn")
        error = error_envelope(
            anthropic, 502, "upstream_error", "unexpected Quick upstream failure"
        )
        if response is None:
            return web.json_response(error, status=502)
        await write_events(response, writer.fail(error), named_events)
        return response

    if call is not None:
        call.failed = False
    return response


async def chat(request):
    anthropic = request.path.startswith("/v1/messages")
    is_responses = request.path == "/v1/responses"
    try:
        body = await read_body(request)
        call = current_call.get()
        if call is not None:
            call.set_model(body.get("model"), request.app[CONFIG]["quick"])
        response_writer = None
        if is_responses:
            body, response_writer = prepare_responses(request, body)
        prompt = render(body, anthropic)
        if request.path.endswith("/count_tokens"):
            return web.json_response({"input_tokens": len(prompt.text.encode()) // 4})
        stream = body.get("stream", False)
        if not isinstance(stream, bool):
            raise TypeError("stream must be a boolean")
        config = request.app[CONFIG]
        writer, mode, effort = make_envelope(
            request, body, config["quick"], anthropic, response_writer
        )
        model_id = writer.base["model"]
        selected = (await model_catalog(request, model_id)).get(model_id)
        if selected is None and _PROVIDER_MODEL.match(body.get("model") or model_id):
            return web.json_response(
                error_envelope(
                    anthropic,
                    404,
                    "model_not_found",
                    "Unknown model ID. See /v1/models.",
                ),
                status=404,
            )
        expected = None
        if selected and selected.get("exact_model"):
            expected, mode = model_id, selected["agent_mode"]
        if call is not None and not call.model_id:
            call.set_model(writer.base["model"], config["quick"])
        turn_kwargs = {
            "prompt": prompt.text,
            "tail": prompt.tail,
            "final": prompt.final,
            "agent_mode": mode,
            "thinking_effort": effort,
            # Responses represents history with input items or previous_response_id.
            "conversation_id": None
            if is_responses
            else conversation_id(body, request.headers, anthropic),
            "attachments": await materialize(prompt.attachments),
        }
    except UpstreamError as exc:
        return web.json_response(
            error_envelope(anthropic, exc.status, exc.code, str(exc)), status=exc.status
        )
    except (TypeError, ValueError, RecursionError) as exc:
        return web.json_response(
            error_envelope(anthropic, 400, "invalid_request_error", str(exc)),
            status=400,
        )
    except web.HTTPRequestEntityTooLarge:
        return web.json_response(
            error_envelope(
                anthropic, 413, "request_too_large", "request body too large"
            ),
            status=413,
        )
    settings = {} if is_responses or tools_disabled(body) else config.get("tools", {})
    events = serve_turn(
        request.app[BRIDGE],
        settings,
        client_tools=bool(prompt.tool_names),
        expected_model=expected,
        **turn_kwargs,
    )
    async with aclosing(events):
        return await respond(
            request,
            writer,
            events,
            anthropic=anthropic,
            stream=stream,
            names=prompt.tool_names,
        )


async def model_catalog(request, name=None):
    quick = request.app[CONFIG]["quick"]
    modes = quick.get("agent_modes", {})
    default = quick.get("default_agent_mode", "smart")
    ids = set(modes) | set(quick.get("models", [])) or {"quick"}
    try:
        metrics = request.app.get(METRICS)
        routes = await metrics.model_routes(name) if metrics is not None else {}
    except (sqlite3.Error, OSError) as exc:
        raise UpstreamError(
            "Model history is temporarily unavailable", 503, "model_catalog_error"
        ) from exc
    names = (ids | routes.keys()) if name is None else ({name} & (ids | routes.keys()))
    entries = {}
    for model_id in sorted(names):
        candidates = routes.get(model_id, ())
        route = next((alias for alias in candidates if alias in ids), None)
        mode = modes.get(model_id, modes.get(route, default))
        entry = {"id": model_id, "agent_mode": mode}
        if candidates or _PROVIDER_MODEL.match(model_id):
            entry["exact_model"] = True
        entries[model_id] = entry
    return entries


def model_object(entry):
    model = {
        "id": entry["id"],
        "object": "model",
        "owned_by": "quickapi",
        "created": int(time.time()),
    }
    if entry["agent_mode"] != entry["id"]:
        model["agent_mode"] = entry["agent_mode"]
    if entry.get("exact_model"):
        model["exact_model"] = True
    return model


async def models(request):
    catalog = await model_catalog(request)
    return web.json_response(
        {"object": "list", "data": [model_object(entry) for entry in catalog.values()]}
    )


async def model_detail(request):
    name = public_model_id(request.match_info["model_id"])
    entry = (await model_catalog(request, name)).get(name)
    if entry:
        return web.json_response(model_object(entry))
    return web.json_response(
        {
            "error": {
                "message": "Unknown model ID",
                "type": "invalid_request_error",
                "param": "model",
                "code": "model_not_found",
            }
        },
        status=404,
    )


def setup_routes(app):
    app[RESPONSE_HISTORY] = ResponseHistory()
    app.router.add_get("/v1/models", models)
    app.router.add_get("/v1/models/{model_id:.+}", model_detail)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/responses", chat)
    app.router.add_post("/v1/messages", chat)
    app.router.add_post("/v1/messages/count_tokens", chat)
