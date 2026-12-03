"""One Quick AIDP conversation over a binary WebSocket."""

import asyncio
from contextvars import Context, copy_context
from urllib.parse import urlencode, urlsplit
from urllib.request import getproxies, proxy_bypass
from uuid import uuid4

import aiohttp

from .debug import note_frame
from .errors import UpstreamError
from .eventstream import MAX_MESSAGE_SIZE, Decoder, decode_frame, encode_frame
from .uploads import AttachmentsUnavailable, upload

MAX_INLINE = 55_000
HANDSHAKE_GAP = 0.4
_ACK = {"session_established", "session_connected", "session_created"}
_ERROR = {"error", "session_end", "session_ended", "guardrail_blocked"}
_EVENTS = _ACK | _ERROR | {"text_delta", "thinking_delta", "turn_usage", "message_complete"}


def _proxy_for(url, configured):
    if configured == "direct":
        return None
    if configured:
        return configured
    target = urlsplit(url)
    if proxy_bypass(target.netloc):
        return None
    env = getproxies()
    return env.get(target.scheme) or env.get("https") or env.get("http")


def _frame_error(kind, payload):
    if kind == "guardrail_blocked":
        return UpstreamError("Quick blocked this message", status=403, code="content_filter")
    if kind in {"session_end", "session_ended"}:
        return UpstreamError("Quick ended the session before the reply was complete")
    code = payload.get("code") if isinstance(payload, dict) else None
    status = {
        "unauthenticated": 401,
        "token_expired": 401,
        "forbidden": 403,
        "rate_limited": 429,
        "throttled": 429,
    }.get(str(code))
    if status:
        return UpstreamError(f"Quick returned {code}", status=status, code=code)
    # Error payloads can echo request URLs (including the session token).
    return UpstreamError("Quick returned an error frame")


class _Connection:
    def __init__(self, ws, thread_id):
        self.ws = ws
        self.thread_id = thread_id
        self.inbox = asyncio.Queue(maxsize=64)
        self.request_context = copy_context()
        # A pooled reader can outlive the originating HTTP request.
        self.reader = Context().run(asyncio.create_task, self._read(), name="quickapi-ws-reader")

    async def _read(self):
        decoder = Decoder()
        error = UpstreamError("Quick closed the connection before the reply was complete")
        try:
            async for msg in self.ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    frames = []
                    for item in decoder.feed(msg.data):
                        if item.headers.get(":message-type") in ("error", "exception"):
                            raise UpstreamError("Quick returned an event-stream error")
                        frames.append(decode_frame(item.payload))
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    frames = [decode_frame(msg.data)]
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    break
                else:
                    continue
                for frame in frames:
                    kind = frame["type"]
                    if self.request_context is not None:
                        self.request_context.run(note_frame, kind)
                    if kind in _EVENTS:
                        await self.inbox.put(frame)
        except UpstreamError as exc:
            error = exc
        except (aiohttp.ClientError, OSError, TypeError, ValueError, RecursionError):
            error = UpstreamError("Could not read a Quick WebSocket frame")
        await self.inbox.put(error)

    async def next_frame(self):
        frame = await self.inbox.get()
        if isinstance(frame, UpstreamError):
            raise frame
        kind = frame["type"]
        payload = frame.get("payload")
        if kind in _ERROR:
            raise _frame_error(kind, payload)
        return kind, payload if isinstance(payload, dict) else {}

    async def send(self, kind, payload):
        await self.ws.send_bytes(encode_frame(kind, payload))

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        await self.ws.close()


def connection_alive(connection):
    state = connection.get("_transport") if connection else None
    return state is not None and not state.ws.closed and not state.reader.done()


async def close_connection(connection):
    state = connection.pop("_transport", None)
    if state is not None:
        await state.close()


async def _wait_ack(state, expected, timeout, strict):
    async def wait():
        while True:
            kind, _ = await state.next_frame()
            if kind in expected:
                return

    try:
        await asyncio.wait_for(wait(), timeout)
    except asyncio.TimeoutError:
        if strict:
            raise UpstreamError(
                "Timed out waiting for Quick session acknowledgement", status=504, code="timeout"
            ) from None


async def _connect(
    http,
    session,
    holder,
    thread_id,
    surface_type,
    channel,
    origin,
    handshake_timeout,
    strict_handshake,
    proxy,
):
    if session.get("provider") in {"gateway", "social_gateway"}:
        raise UpstreamError("This Quick session uses the unsupported gateway transport")
    host = session.get("ws_host") or ""
    parsed = urlsplit("//" + host)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise UpstreamError("The session has an invalid WebSocket host")
    if not all(session.get(key) for key in ("id_token", "outpost_id")):
        raise UpstreamError("The Quick session lacks a token or registered outpost ID")
    url = "wss://" + host + "/streaming/quickwork-chat-bidirectional-stream"
    query = urlencode(
        {
            "surfaceType": surface_type,
            "token": session["id_token"],
            "outpostId": session["outpost_id"],
            "workingSessionId": str(uuid4()),
            "channel": channel,
        }
    )
    try:
        # Bound the HTTP upgrade independently from the long-lived reply stream.
        ws = await asyncio.wait_for(
            http.ws_connect(
                url + "?" + query,
                origin=origin,
                proxy=_proxy_for(url, proxy),
                max_msg_size=MAX_MESSAGE_SIZE,
                timeout=aiohttp.ClientWSTimeout(ws_close=2),
            ),
            timeout=15,
        )
    except aiohttp.WSServerHandshakeError as exc:
        code = {401: "unauthenticated", 403: "forbidden", 429: "rate_limited"}.get(exc.status)
        raise UpstreamError(
            f"Quick refused the WebSocket upgrade (HTTP {exc.status})",
            status=exc.status if code else 502,
            code=code or "upstream_error",
        ) from None
    state = _Connection(ws, thread_id)
    holder["_transport"] = state
    await state.send(
        "session_connect",
        {
            "actor_id": session.get("actor_arn") or "",
            "surfaceType": surface_type,
            "outpostId": session["outpost_id"],
            "appVersion": "1.2.4660",
            "clientInstanceId": str(uuid4()),
            "acp_first_text": 1,
            "user_notification": 1,
            "subtask_progress": 1,
            "external_agent_sign_in": 1,
            "recents_promotion": 1,
            "self_registering_connectors": 1,
        },
    )
    await state.send("federate_status", {})
    await _wait_ack(
        state, {"session_established", "session_connected"}, handshake_timeout, strict_handshake
    )
    await asyncio.sleep(HANDSHAKE_GAP)
    # On a fresh socket session_create with an existing ID attaches to that thread.
    await state.send("session_create", {"session_id": thread_id, "title": "quickapi"})
    await _wait_ack(state, {"session_created"}, handshake_timeout, strict_handshake)
    await asyncio.sleep(HANDSHAKE_GAP)
    return state


def _split_utf8(text: str, limit: int) -> list[str]:
    data = text.encode("utf-8")
    parts = []
    offset = 0
    while offset < len(data):
        end = min(offset + limit, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        parts.append(data[offset:end].decode("utf-8"))
        offset = end
    return parts


async def _messages(http, session, thread_id, prompt, attachments, origin, proxy, final):
    data = prompt.encode("utf-8")
    tenant = session.get("tenant_url")
    upload_proxy = None
    if tenant and (attachments or len(data) > MAX_INLINE):
        upload_proxy = _proxy_for(tenant, proxy)

    async def send_file(attachment):
        return await upload(http, session, thread_id, attachment, origin=origin, proxy=upload_proxy)

    refs = [await send_file(attachment) for attachment in attachments]
    if len(data) <= MAX_INLINE:
        return [(prompt, refs)]
    name = "prompt.txt"
    inline = "Read the full prompt in prompt.txt and respond to its last user message."
    if final and prompt.endswith(final):
        history = prompt[: -len(final)].strip()
        candidate = (
            "Earlier conversation context is attached in context.txt. Respond to this message:\n\n"
            + final
        )
        if history and len(candidate.encode("utf-8")) <= MAX_INLINE:
            data, name, inline = history.encode("utf-8"), "context.txt", candidate
    try:
        context = await send_file({"name": name, "mime_type": "text/plain", "data": data})
        return [(inline, [*refs, context])]
    except AttachmentsUnavailable:
        # Only use multiple turns when the upload feature itself is absent.
        # A policy denial, pending policy check or auth failure must propagate.
        pass
    chunks = _split_utf8(prompt, MAX_INLINE - 128)
    messages = []
    for index, chunk in enumerate(chunks, start=1):
        last = index == len(chunks)
        instruction = (
            "final part. Answer using all parts." if last else "store this context and wait."
        )
        messages.append(
            (f"[CONTEXT PART {index}/{len(chunks)} — {instruction}]\n{chunk}", refs if last else [])
        )
    return messages


async def run_turn(
    http,
    session: dict,
    *,
    prompt: str,
    agent_mode: str,
    thinking_effort: str,
    attachments: list,
    thread_id: str | None,
    create_thread: bool,
    proxy: str | None,
    locale: str,
    timezone: str,
    connection: dict | None = None,
    surface_type="QUICK_WORK_DESKTOP_WINDOWS",
    channel="prod",
    origin="https://quick.aws.com",
    handshake_timeout=10,
    strict_handshake=False,
    final="",
):
    """Yield (text/thinking/usage/done, value). Access to a pooled holder must be serial."""
    if not thread_id and not create_thread:
        raise UpstreamError("A continued Quick conversation requires a thread ID")
    thread_id = thread_id or str(uuid4())
    holder = {} if connection is None else connection
    complete = False
    before_turn = True
    try:
        if not connection_alive(holder) or holder["_transport"].thread_id != thread_id:
            await close_connection(holder)
            state = await _connect(
                http,
                session,
                holder,
                thread_id,
                surface_type,
                channel,
                origin,
                handshake_timeout,
                strict_handshake,
                proxy,
            )
        else:
            state = holder["_transport"]
            state.request_context = copy_context()
        before_turn = False
        messages = await _messages(
            http, session, thread_id, prompt, attachments, origin, proxy, final
        )
        options = {
            "agent_mode": agent_mode,
            "thinking_effort": thinking_effort,
            "user_timezone": timezone,
            "user_locale": locale,
        }
        for i, (message, refs) in enumerate(messages):
            payload = {k: v for k, v in options.items() if v}
            payload.update(thread_id=thread_id, text=message, message_id=str(uuid4()))
            if refs:
                payload["attachments"] = refs
            await state.send("user_message", payload)
            while True:
                kind, body = await state.next_frame()
                if kind == "message_complete":
                    break
                if i != len(messages) - 1:
                    continue
                if kind in {"text_delta", "thinking_delta"}:
                    delta = body.get("delta")
                    if isinstance(delta, str) and delta:
                        yield ("text" if kind == "text_delta" else "thinking"), delta
                elif kind == "turn_usage":
                    usage = dict(body)
                    for verb in ("read", "write"):
                        key = f"cache_{verb}_input_tokens"
                        if not usage.get(key) and f"cache_{verb}" in usage:
                            usage[key] = usage[f"cache_{verb}"]
                    yield "usage", usage
        complete = True
    except UpstreamError as exc:
        exc.before_turn = before_turn
        raise
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError) as exc:
        if isinstance(exc, asyncio.TimeoutError):
            error = UpstreamError(
                "The Quick upstream request timed out", status=504, code="timeout"
            )
        else:
            error = UpstreamError("Could not communicate with the Quick upstream")
        error.before_turn = before_turn
        raise error from None
    finally:
        if holder.get("_transport") is not None:
            holder["_transport"].request_context = None
        if connection is None or not complete:
            await close_connection(holder)
    yield "done", None
