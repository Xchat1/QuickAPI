"""Recent API requests and aggregated chat usage for the local admin panel."""

import asyncio
import logging
import re
import sqlite3
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from .model_ids import public_model_id
from .usage_store import UsageStore


@dataclass
class CallUsage:
    model_id: str = ""
    configured_model: bool = False
    resolved_model_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    failed: bool = False

    def set_model(self, value, quick: dict) -> None:
        self.model_id = value if isinstance(value, str) else ""
        self.configured_model = any(
            name in quick.get("agent_modes", {}) or name in quick.get("models", ())
            for name in (self.model_id, public_model_id(self.model_id))
        )

    def update(self, payload: dict) -> None:
        # Each turn_usage is a cumulative snapshot. Missing fields retain their
        # latest values, and repeated frames must not count tokens twice.
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_write_input_tokens",
        ):
            value = payload.get(key)
            if type(value) is int and 0 <= value <= 2**32:
                setattr(self, key, value)
        if "resolved_model_id" in payload:
            self.resolved_model_id = payload["resolved_model_id"]


current_call: ContextVar[CallUsage | None] = ContextVar("quickapi_call_usage", default=None)
USAGE_KEY_ID = web.RequestKey("usage_key_id", str) if hasattr(web, "RequestKey") else "usage_key_id"
_CHAT_ROUTES = {"/v1/chat/completions", "/v1/messages", "/v1/responses", "/admin/api/chat"}
_MODEL_ID = re.compile(r"[\w.:/@+\-]{1,192}")


def _model_id(value, credentials, *, configured=False):
    if not isinstance(value, str) or not value.isprintable():
        return ""
    public_id = public_model_id(value)
    if not configured and (not _MODEL_ID.fullmatch(public_id) or "//" in public_id):
        return ""
    if any(
        secret and (secret in (value, public_id) or (len(secret) >= 8 and secret in value))
        for secret in credentials
    ):
        return ""
    return value


class AdminMetrics:
    def __init__(self, state: Path | None = None):
        self._started = time.monotonic()
        self._requests = deque(maxlen=60)
        self._total = 0
        self._active: dict[int, int | None] = {}
        self._store = UsageStore(state)

    async def response_prepared(self, request: web.Request, response: web.StreamResponse):
        # Streaming handlers can send headers long before returning to the middleware.
        key = id(request)
        if key in self._active:
            self._active[key] = response.status

    @web.middleware
    async def middleware(self, request: web.Request, handler):
        resource = request.match_info.route.resource
        if resource is None:
            return await handler(request)
        path = resource.canonical
        chat = request.method == "POST" and path in _CHAT_ROUTES
        if not chat and not path.startswith("/v1/"):
            return await handler(request)

        call = CallUsage() if chat else None
        token = current_call.set(call) if chat else None
        start = time.monotonic()
        self._total += 1
        key = id(request)
        self._active[key] = None
        status = 500
        try:
            response = await handler(request)
            status = response.status
            return response
        except web.HTTPException as exc:
            status = exc.status
            raise
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            status = 499
            raise
        finally:
            if token is not None:
                current_call.reset(token)
            now = datetime.now(timezone.utc)
            elapsed = (time.monotonic() - start) * 1000
            self._requests.appendleft(
                {
                    "method": request.method,
                    "path": path,
                    "status": self._active.pop(key) or status,
                    "ms": round(elapsed, 1),
                    "time": now.isoformat(timespec="milliseconds"),
                }
            )
            if call is not None:
                # Persist only model identifiers and the non-secret identifier
                # assigned by authenticate. Never save headers or submitted keys.
                bearer = request.headers.get("Authorization", "").partition(" ")[2]
                credentials = (bearer, request.headers.get("x-api-key", ""))
                fallback_key = "unauthenticated" if status == 401 else "anonymous"
                try:
                    await self._store.record(
                        day=now.astimezone().date().isoformat(),
                        model_id=_model_id(
                            call.model_id, credentials, configured=call.configured_model
                        ),
                        resolved_model_id=_model_id(call.resolved_model_id, credentials),
                        key_id=request.get(USAGE_KEY_ID, fallback_key),
                        success=int(200 <= status < 300 and not call.failed),
                        input_tokens=call.input_tokens
                        + call.cache_read_input_tokens
                        + call.cache_write_input_tokens,
                        cache_read_input_tokens=call.cache_read_input_tokens,
                        cache_write_input_tokens=call.cache_write_input_tokens,
                        output_tokens=call.output_tokens,
                        elapsed_ms=elapsed,
                    )
                except (sqlite3.Error, OSError):
                    logging.getLogger(__name__).error("Unable to save local chat usage")

    async def usage(
        self, days: int, *, model_id: str | None = None, resolved_model_id: str | None = None
    ) -> dict:
        return await self._store.report(
            days, model_id=model_id, resolved_model_id=resolved_model_id
        )

    async def observed_models(self, days: int) -> dict:
        return await self._store.observed_models(days)

    async def model_routes(self, resolved_model_id: str | None = None) -> dict[str, list[str]]:
        return await self._store.model_routes(resolved_model_id)

    async def close(self):
        await self._store.close()

    def snapshot(self) -> dict:
        return {
            "uptime_seconds": int(time.monotonic() - self._started),
            "requests": [row.copy() for row in self._requests],
            "requests_total": self._total,
            "active_requests": len(self._active),
        }
