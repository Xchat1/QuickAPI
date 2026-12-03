"""Local-only management UI for the running API process."""

import asyncio
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from . import __version__
from .admin_metrics import AdminMetrics
from .admin_settings import AdminSettings, SettingsError
from .api import chat, model_catalog
from .client_keys import ClientKeyError
from .keys import BRIDGE, CLIENT_KEYS, CONFIG

_STATIC = Path(__file__).with_name("static")
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def _loopback(address):
    if not address:
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_loopback or bool(getattr(ip, "ipv4_mapped", None) and ip.ipv4_mapped.is_loopback)


def local_request(request):
    transport = request.transport
    peer = transport.get_extra_info("peername") if transport else None
    if not isinstance(peer, tuple) or not _loopback(peer[0]):
        return False
    try:
        host = urlsplit("//" + request.host)
        _ = host.port
        if host.username is not None or host.path or host.query or host.fragment:
            return False
        local_host = host.hostname == "localhost" or _loopback(host.hostname)
    except ValueError:
        return False
    return local_host and not any(
        name in request.headers
        for name in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP")
    )


def _error(message, status):
    return web.json_response({"error": {"message": message}}, status=status, headers=_HEADERS)


@web.middleware
async def admin_access(request, handler):
    if request.path != "/admin" and not request.path.startswith("/admin/"):
        return await handler(request)
    if not local_request(request):
        return _error("管理后台仅接受本机回环地址访问。", 403)
    if request.path.startswith("/admin/api/"):
        origin = request.headers.get("Origin")
        if (
            (origin is not None and origin != f"{request.scheme}://{request.host}")
            or request.headers.get("Sec-Fetch-Site") == "cross-site"
            or request.headers.get("X-QuickAPI-Admin") != "1"
        ):
            return _error("请从本机管理页面发起请求。", 403)
    try:
        response = await handler(request)
    except (SettingsError, ClientKeyError) as exc:
        return _error(str(exc), exc.status)
    response.headers.update(_HEADERS)
    return response


def setup_admin(app, metrics: AdminMetrics, settings: AdminSettings):
    async def redirect(request):
        raise web.HTTPFound("/admin/", headers=_HEADERS)

    async def page(request):
        return web.FileResponse(_STATIC / "admin.html")

    async def asset(request):
        return web.FileResponse(_STATIC / request.match_info["filename"])

    def status(request):
        return {
            "version": __version__,
            "listen": request.app[CONFIG]["server"]["listen"],
            "bridge": request.app[BRIDGE].health(),
            **metrics.snapshot(),
        }

    async def overview(request):
        return web.json_response(status(request))

    refresh_lock = asyncio.Lock()

    async def refresh(request):
        if refresh_lock.locked():
            return _error("正在刷新账号会话，请稍后再试。", 409)
        async with refresh_lock:
            await request.app[BRIDGE].refresh_sessions()
        return web.json_response(status(request))

    async def read_settings(request):
        return web.json_response(settings.view())

    async def read_json(request):
        if request.content_type != "application/json":
            raise SettingsError("请求需要使用 application/json。", 415)
        try:
            body = json.loads(await request.read())
        except (ValueError, RecursionError):
            raise SettingsError("请求包含无效的 JSON。") from None
        if not isinstance(body, dict):
            raise SettingsError("请求体必须是 JSON 对象。")
        return body

    async def update_settings(request):
        result = await settings.update(await read_json(request))
        return web.json_response(result)

    def report_days(request, default):
        period = request.query.get("days", default)
        if period not in {"1", "7", "30"}:
            raise SettingsError("统计周期支持 1、7 或 30 天。", 400)
        return int(period)

    async def usage(request):
        report = await metrics.usage(
            report_days(request, "7"),
            model_id=request.query.get("model_id"),
            resolved_model_id=request.query.get("resolved_model_id"),
        )
        return web.json_response(report)

    async def observed_models(request):
        return web.json_response(await metrics.observed_models(report_days(request, "30")))

    async def catalog(request):
        return web.json_response({"data": list((await model_catalog(request)).values())})

    async def key_list(request):
        records = await asyncio.to_thread(request.app[CLIENT_KEYS].list)
        return web.json_response({"data": records, "enabled": bool(records)})

    async def key_create(request):
        body = await read_json(request)
        if set(body) != {"name"}:
            return _error("创建客户端密钥只需要名称。", 400)
        item = await asyncio.to_thread(request.app[CLIENT_KEYS].create, body["name"])
        return web.json_response(item, status=201)

    async def key_revoke(request):
        item = await asyncio.to_thread(
            request.app[CLIENT_KEYS].revoke, request.match_info["key_id"]
        )
        return web.json_response(item)

    app.router.add_get("/admin", redirect)
    app.router.add_get("/admin/", page)
    app.router.add_get(r"/admin/{filename:admin\.css|admin\.js|docs\.js|docs\.css}", asset)
    app.router.add_get("/admin/api/status", overview)
    app.router.add_get("/admin/api/usage", usage)
    app.router.add_get("/admin/api/models", catalog)
    app.router.add_get("/admin/api/models/observed", observed_models)
    app.router.add_get("/admin/api/keys", key_list)
    app.router.add_post("/admin/api/keys", key_create)
    app.router.add_delete("/admin/api/keys/{key_id}", key_revoke)
    app.router.add_post("/admin/api/chat", chat)
    app.router.add_post("/admin/api/refresh", refresh)
    app.router.add_get("/admin/api/settings", read_settings)
    app.router.add_put("/admin/api/settings", update_settings)
