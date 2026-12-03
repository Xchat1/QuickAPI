"""Opt-in request timing and frame counts. Payloads never enter the records."""

import asyncio
import json
import logging
import time
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from aiohttp import web

_frames: ContextVar[Counter | None] = ContextVar("quick_frames", default=None)
_KNOWN = frozenset(
    [
        "session_established",
        "session_connected",
        "connected",
        "session_created",
        "federate_auth_status",
        "message_start",
        "message_complete",
        "text_delta",
        "thinking_delta",
        "turn_usage",
        "error",
        "guardrail_blocked",
        "session_end",
        "session_title_updated",
        "tool_start",
        "tool_arguments",
        "tool_progress",
        "tool_result",
        "tool_error",
        "keepalive",
    ]
)


def note_frame(kind: str) -> None:
    frames = _frames.get()
    if frames is not None:
        frames[kind if kind in _KNOWN else "other"] += 1


def debug_middleware(state: Path, settings: dict):
    directory = state / "debug"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if settings["retention_days"] > 0:
        cutoff = time.time() - settings["retention_days"] * 86400
        for path in directory.glob("quick-request-*.json"):
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)

    @web.middleware
    async def record(request, handler):
        if not request.path.startswith("/v1/"):
            return await handler(request)
        start = time.monotonic()
        frames = Counter() if settings["log_frames"] else None
        token = _frames.set(frames)
        status = 500
        try:
            response = await handler(request)
            status = response.status
            return response
        except web.HTTPException as exc:
            status = exc.status
            raise
        except asyncio.CancelledError:
            status = 499
            raise
        finally:
            _frames.reset(token)
            # Use the registered route so a query string or an unrecognized path cannot leak a secret.
            route = request.match_info.route.resource
            info = {
                "time": datetime.now(timezone.utc).isoformat(),
                "method": request.method,
                "route": route.canonical if route else None,
                "status": status,
                "elapsed_ms": round((time.monotonic() - start) * 1000),
            }
            if frames is not None:
                info["frame_counts"] = dict(frames)
            dest = directory / f"quick-request-{uuid4().hex}.json"
            try:
                await asyncio.to_thread(dest.write_text, json.dumps(info), encoding="utf-8")
            except OSError:
                logging.getLogger(__name__).warning("could not write request diagnostics")

    return record
