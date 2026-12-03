"""Convert API attachment blocks to the bytes consumed by Quick's uploader."""

import asyncio
import base64
import binascii
import ipaddress
import mimetypes
import socket
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    DummyCookieJar,
    TCPConnector,
)
from yarl import URL

MAX_ATTACHMENT_BYTES = 20 << 20
GLOBAL_V6_UNICAST = ipaddress.IPv6Network("2000::/3")


def required_string(value, field):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a nonempty string")
    return value


def decode_base64(value):
    if not isinstance(value, str):
        raise TypeError("attachment data must be a base64 string")
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid attachment base64") from None


def public_url(value):
    url = URL(required_string(value, "attachment URL"))
    if url.scheme not in {"http", "https"} or not url.host or url.user is not None:
        raise ValueError("attachment URL must be HTTP(S) without credentials")
    return url


def public_socket(addr_info):
    # Validate the actual address selected by the connector, including literal
    # IPs and every new connection after a redirect. No separate DNS preflight.
    family, kind, proto, _, address = addr_info
    ip = ipaddress.ip_address(address[0].split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip not in GLOBAL_V6_UNICAST or ip.sixtofour or ip.teredo:
            raise ValueError("attachment URL must resolve to a public address")
    if not ip.is_global or ip.is_multicast:
        raise ValueError("attachment URL must resolve to a public address")
    return socket.socket(family, kind, proto)


@dataclass
class Attachment:
    kind: str
    mime: str = "application/octet-stream"
    name: str = ""
    data: bytes | None = None
    url: URL | None = None

    def wire(self, data, mime):
        extension = mimetypes.guess_extension(mime, strict=False) or ".bin"
        name = self.name or self.kind + extension
        return {"name": name, "mime_type": mime, "data": data}


def attachment_from_url(kind, value, name=""):
    url = required_string(value, "attachment URL")
    if not url.startswith("data:"):
        return Attachment(kind, name=name, url=public_url(url))
    header, sep, payload = url[5:].partition(",")
    if not sep:
        raise ValueError("invalid attachment data URL")
    parts = header.split(";")
    data = decode_base64(payload) if parts[-1].lower() == "base64" else unquote_to_bytes(payload)
    return Attachment(kind, parts[0] or "application/octet-stream", name, data)


def openai_attachment(block):
    if block["type"] == "image_url":
        source = block.get("image_url")
        if not isinstance(source, dict):
            raise ValueError("image_url must contain a URL")
        return attachment_from_url("image", source.get("url"))
    source = block.get("file")
    if not isinstance(source, dict):
        raise TypeError("file must contain file_data or url")
    filename = required_string(source.get("filename", "file.bin"), "filename")
    return attachment_from_url("file", source.get("file_data") or source.get("url"), filename)


def anthropic_attachment(block):
    kind = block["type"]
    source = block.get("source")
    if not isinstance(source, dict):
        raise TypeError(f"{kind} must contain a source")
    mime = source.get("media_type") or (
        "image/png" if kind == "image" else "application/octet-stream"
    )
    mime = required_string(mime, "media_type")
    source_type = source.get("type")
    if source_type == "url":
        return Attachment(kind, mime, url=public_url(source.get("url")))
    if source_type == "base64":
        return Attachment(kind, mime, data=decode_base64(source.get("data")))
    if kind == "document" and source_type == "text":
        data = required_string(source.get("data"), "document text").encode()
        return Attachment(kind, "text/plain", data=data)
    raise ValueError("unsupported attachment source type")


async def download(session, spec, remaining):
    url = spec.url
    for _ in range(6):
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status in {301, 302, 303, 307, 308}:
                location = required_string(resp.headers.get("Location"), "redirect location")
                url = public_url(str(url.join(URL(location))))
                continue
            if not 200 <= resp.status < 300:
                raise ValueError(f"attachment download returned HTTP {resp.status}")
            if resp.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("attachment download returned an unsupported content encoding")
            if resp.content_length is not None and resp.content_length > remaining:
                raise ValueError("attachments exceed the 20 MiB limit")
            data = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                if len(data) + len(chunk) > remaining:
                    raise ValueError("attachments exceed the 20 MiB limit")
                data.extend(chunk)
            mime = resp.content_type if "Content-Type" in resp.headers else spec.mime
            return spec.wire(bytes(data), mime)
    raise ValueError("too many attachment redirects")


async def materialize(specs):
    total = sum(len(spec.data) for spec in specs if spec.data is not None)
    if total > MAX_ATTACHMENT_BYTES:
        raise ValueError("attachments exceed the 20 MiB limit")
    if all(spec.data is not None for spec in specs):
        return [spec.wire(spec.data, spec.mime) for spec in specs]
    connector = TCPConnector(socket_factory=public_socket)
    async with ClientSession(
        connector=connector,
        cookie_jar=DummyCookieJar(),
        timeout=ClientTimeout(total=30),
        trust_env=False,
        auto_decompress=False,
        headers={"Accept-Encoding": "identity"},
    ) as session:
        attachments = []
        for spec in specs:
            if spec.data is not None:
                attachments.append(spec.wire(spec.data, spec.mime))
                continue
            try:
                part = await download(session, spec, MAX_ATTACHMENT_BYTES - total)
            except (ClientError, asyncio.TimeoutError, OSError):
                raise ValueError("could not download attachment") from None
            total += len(part["data"])
            attachments.append(part)
    return attachments
