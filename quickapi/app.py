"""Downstream HTTP listener, authentication and upstream lifecycle."""

import asyncio
import hmac
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from . import __version__
from .admin import admin_access, local_request, setup_admin
from .admin_metrics import USAGE_KEY_ID, AdminMetrics
from .admin_settings import AdminSettings
from .api import setup_routes
from .bridge import Bridge
from .client_keys import ClientKeyError, ClientKeys, supplied_api_key
from .config import config_path, state_path
from .debug import debug_middleware
from .errors import UpstreamError
from .keys import BRIDGE, CLIENT_KEYS, CONFIG, METRICS
from .openapi import openapi


def _error(request: web.Request, status: int, kind: str, message: str):
    body = {"error": {"type": kind, "message": message}}
    if request.path.startswith("/v1/messages"):
        body["type"] = "error"
    return web.json_response(body, status=status)


@web.middleware
async def api_errors(request, handler):
    try:
        return await handler(request)
    except UpstreamError as exc:
        return _error(request, exc.status, exc.code, str(exc))
    except web.HTTPException as exc:
        if request.path.startswith("/v1/"):
            return _error(request, exc.status, "invalid_request_error", exc.reason)
        raise


@web.middleware
async def authenticate(request, handler):
    is_admin = request.path.startswith("/admin/api/")
    if not is_admin and not request.path.startswith("/v1/"):
        return await handler(request)
    legacy = request.app[CONFIG]["api"]["api_key"]
    supplied = supplied_api_key(request.headers)
    legacy_match = bool(legacy and hmac.compare_digest(legacy.encode(), supplied.encode()))
    if is_admin:
        if (legacy or supplied) and not legacy_match:
            return _error(request, 401, "authentication_error", "管理后台需要当前管理密钥")
        request[USAGE_KEY_ID] = "admin"
    elif legacy_match:
        request[USAGE_KEY_ID] = "legacy"
    else:
        request[USAGE_KEY_ID] = "unauthenticated"
        try:
            enabled, key_id = await asyncio.to_thread(request.app[CLIENT_KEYS].authorize, supplied)
        except ClientKeyError as exc:
            return _error(request, exc.status, "api_error", str(exc))
        if not key_id and (legacy or enabled):
            return _error(request, 401, "authentication_error", "invalid api key")
        request[USAGE_KEY_ID] = key_id or "anonymous"
    return await handler(request)


async def health(request):
    info = request.app[BRIDGE].health()
    return web.json_response(
        {
            "ok": info["upstream_state"] == "ok",
            "version": __version__,
            "bridge": info,
            "time": datetime.now(timezone.utc).isoformat(),
        }
    )


async def index(request):
    if "text/html" in request.headers.get("Accept", "") and local_request(request):
        raise web.HTTPFound("/admin/", headers={"Vary": "Accept"})
    routes = request.app.router.routes()
    endpoints = [
        f"{r.method} {r.resource.canonical}" for r in routes if r.method in ("GET", "POST")
    ]
    return web.json_response(
        {"service": "quickapi", "version": __version__, "endpoints": endpoints},
        headers={"Vary": "Accept"},
    )


def create_app(
    config: dict, state: Path | None = None, *, bridge=None, settings_path: Path | None = None
) -> web.Application:
    state = state or state_path()
    metrics = AdminMetrics(state)
    middlewares = [metrics.middleware, api_errors, admin_access, authenticate]
    if config["debug"]["enabled"]:
        middlewares.insert(0, debug_middleware(state, config["debug"]))
    app = web.Application(middlewares=middlewares, client_max_size=4 << 20)
    app[CONFIG] = config
    app[METRICS] = metrics
    app[CLIENT_KEYS] = ClientKeys(state)
    app[BRIDGE] = bridge if bridge is not None else Bridge(config)

    async def lifecycle(application):
        upstream = application[BRIDGE]
        try:
            await upstream.start()
            yield
        finally:
            try:
                await upstream.close()
            finally:
                await metrics.close()

    app.on_response_prepare.append(metrics.response_prepared)
    app.cleanup_ctx.append(lifecycle)
    setup_routes(app)
    setup_admin(app, metrics, AdminSettings(config, settings_path or config_path()))
    app.router.add_get("/openapi.json", openapi)
    app.router.add_get("/healthz", health)
    app.router.add_get("/", index)
    return app
