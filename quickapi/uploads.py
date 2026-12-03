"""Send bytes to the session tenant and bind an approved attachment to a thread."""

import asyncio
import json
from urllib.parse import quote, urlsplit

import aiohttp

from .errors import UpstreamError


class AttachmentsUnavailable(UpstreamError):
    """The upload service is absent on this tenant."""


def _http_error(stage: str, status: int) -> UpstreamError:
    if stage == "upload-attachment" and status in (404, 405, 501):
        return AttachmentsUnavailable("Quick attachment uploads are unavailable on this tenant")
    code = {
        401: "unauthenticated",
        403: "forbidden",
        413: "payload_too_large",
        429: "rate_limited",
    }.get(status, "upstream_error")
    return UpstreamError(
        f"Quick {stage} returned HTTP {status}",
        status=status if status in (401, 403, 413, 429) else 502,
        code=code,
    )


async def _request(http, base, token, origin, proxy, stage, method, **kwargs):
    headers = {"Authorization": "Bearer " + token, "Origin": origin}
    if "data" in kwargs:
        headers["Content-Type"] = "application/octet-stream"
    async with http.request(
        method,
        base + stage,
        headers=headers,
        proxy=proxy,
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=30),
        **kwargs,
    ) as response:
        if not 200 <= response.status < 300:
            raise _http_error(stage, response.status)
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            body.extend(chunk)
            if len(body) > 2 << 20:
                raise UpstreamError(f"Quick {stage} response exceeds the size limit")
    try:
        value = json.loads(body)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    raise UpstreamError(f"Quick {stage} returned invalid JSON")


def _delivered_path(result: dict) -> str:
    contents = result.get("eventResponse")
    try:
        if isinstance(contents, dict) and "invokeAgentResponse" in contents:
            reply = contents["invokeAgentResponse"]
            if isinstance(reply, str):
                reply = json.loads(reply)
            contents = reply["body"]
            if isinstance(contents, str):
                contents = json.loads(contents)
        if isinstance(contents, dict):
            path = contents.get("path")
            if not path and contents.get("files"):
                path = contents["files"][0]["path"]
            if isinstance(path, str) and path:
                return path
    except (ValueError, TypeError, KeyError, IndexError):
        pass
    raise UpstreamError("Quick did not return a delivered attachment path")


async def upload(http, session, thread_id, attachment, *, origin, proxy):
    tenant = session.get("tenant_url")
    if not tenant:
        raise AttachmentsUnavailable("The Quick session has no attachment service")
    url = urlsplit(tenant)
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
        raise UpstreamError("The session has an invalid HTTPS tenant URL")
    base = tenant.rstrip("/") + "/integration/quick-work/"
    token = session["id_token"]
    name = attachment["name"]
    data = attachment["data"]
    mime = attachment.get("mime_type") or "application/octet-stream"

    async def request(stage, method, **kwargs):
        return await _request(http, base, token, origin, proxy, stage, method, **kwargs)

    response = await request(
        "upload-attachment",
        "POST",
        data=data,
        params={"name": name, "contentType": mime, "contentLength": str(len(data))},
    )
    attachment_id = response.get("attachmentId")
    if not isinstance(attachment_id, str) or not attachment_id:
        raise UpstreamError("Quick did not return an attachment ID for policy checking")
    for attempt in range(20):
        if attempt:
            await asyncio.sleep(0.4)
        result = await request(
            "attachment-dlp-status", "GET", params={"attachmentId": attachment_id}
        )
        action = str(result.get("policyAction") or "").upper()
        status = str(result.get("dlpJobStatus") or "").upper()
        if action in {"BLOCK", "DENY", "REJECT"}:
            raise UpstreamError(
                "Quick's attachment policy blocked this file", status=403, code="content_filter"
            )
        if action == "ALLOW" or (
            not action and status in {"SKIPPED", "NOT_APPLICABLE", "DISABLED"}
        ):
            break
    else:
        raise UpstreamError(
            "Timed out waiting for the Quick attachment policy decision", status=504, code="timeout"
        )

    invoke = {
        "path": "files/upload/" + quote(thread_id, safe=""),
        "queryParams": {"_method": "POST"},
        "body": json.dumps({"attachmentId": attachment_id}),
    }
    response = await request(
        "qbs-event", "POST", json={"eventType": "invokeAgent", "eventBody": {"invokeAgent": invoke}}
    )
    return {
        "type": "image" if mime.startswith("image/") else "file",
        "name": name,
        "mimeType": mime,
        "size": len(data),
        "path": _delivered_path(response),
        "attachmentId": attachment_id,
    }
