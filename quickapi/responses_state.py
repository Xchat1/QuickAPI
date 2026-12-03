"""Bounded, per-credential conversation state for the Responses endpoint."""

import hashlib
import json
from collections import OrderedDict
from functools import partial

from aiohttp import web

from .admin_metrics import USAGE_KEY_ID
from .api_prompt import compact
from .client_keys import supplied_api_key
from .errors import UpstreamError
from .responses_input import to_chat_request
from .responses_output import ResponsesWriter


class ResponseHistory:
    """Store completed input/output items. A continuation may branch from any retained ID."""

    def __init__(self, max_entries=128, max_bytes=32 << 20, max_chain_bytes=8 << 20):
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_chain_bytes = max_chain_bytes
        self._entries = OrderedDict()
        self._size = 0

    def previous(self, owner, response_id):
        entry = self._entries.get(response_id)
        if entry is None or entry[0] != owner:
            raise UpstreamError(
                "Previous response not found", 404, "previous_response_not_found"
            )
        return json.loads(entry[1])

    def save(self, owner, items, result):
        # Serialize once to avoid retaining mutable request objects and to bound memory by bytes.
        data = compact(items + result["output"]).encode("utf-8")
        if len(data) > min(self.max_chain_bytes, self.max_bytes):
            raise UpstreamError(
                "Response history is too large to store. Use store=false and send the input history.",
                413,
                "context_length_exceeded",
            )
        while (
            len(self._entries) >= self.max_entries
            or self._size + len(data) > self.max_bytes
        ):
            _, (_, evicted) = self._entries.popitem(last=False)
            self._size -= len(evicted)
        self._entries[result["id"]] = owner, data
        self._size += len(data)


RESPONSE_HISTORY = web.AppKey("response_history", ResponseHistory)


def prepare_responses(request, body):
    store = body.get("store", True)
    if not isinstance(store, bool):
        raise TypeError("store must be a boolean")
    incoming = body.get("input")
    if isinstance(incoming, str):
        incoming = [{"role": "user", "content": incoming}]
    if not isinstance(incoming, list):
        raise TypeError("input must be text or an array of input items")

    history = request.app[RESPONSE_HISTORY]
    owner = request.get(USAGE_KEY_ID, "anonymous")
    if owner == "legacy":
        owner = "legacy:" + hashlib.sha256(supplied_api_key(request.headers).encode()).hexdigest()
    previous_id = body.get("previous_response_id")
    if previous_id is not None:
        if not isinstance(previous_id, str) or not previous_id:
            raise ValueError("previous_response_id must be a nonempty string")
        incoming = history.previous(owner, previous_id) + incoming
    # Top-level instructions belong only to this turn. Explicit message items are replayable.
    chat_body, custom_tools = to_chat_request({**body, "input": incoming})
    remember = partial(history.save, owner, incoming) if store else None
    writer = partial(
        ResponsesWriter,
        custom_tools=custom_tools,
        request_options=body,
        on_completed=remember,
    )
    return chat_body, writer
