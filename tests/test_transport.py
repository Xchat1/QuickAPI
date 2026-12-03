"""Wire-format and lifecycle tests with local fixtures; no Quick account required."""

import asyncio
import base64
import json
import struct
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from quickapi.errors import UpstreamError
from quickapi.eventstream import Decoder, decode_frame, encode_frame
from quickapi.transport import (
    MAX_INLINE,
    _messages,
    _split_utf8,
    close_connection,
    connection_alive,
    run_turn,
)
from quickapi.uploads import _delivered_path, upload


def event_message(data, headers=b""):
    return (
        struct.pack(">III", 16 + len(headers) + len(data), len(headers), 0)
        + headers
        + data
        + bytes(4)
    )


class FrameTests(unittest.TestCase):
    def test_eventstream_survives_partial_and_coalesced_ws_messages(self):
        headers = b"\x0d:message-type\x07\x00\x05event"
        one = event_message(b"first", headers)
        two = event_message(b"next")
        decoder = Decoder()
        self.assertEqual(decoder.feed(b"\xde\xad\xbe" + one[:5]), [])
        values = decoder.feed(one[5:] + two[:-3])
        self.assertEqual(values[0].payload, b"first")
        self.assertEqual(values[0].headers, {":message-type": "event"})
        self.assertEqual(decoder.feed(two[-3:])[0].payload, b"next")

    def test_frame_envelopes(self):
        frame = {"type": "text_delta", "payload": {"delta": "中文"}}
        binary = encode_frame(frame["type"], frame["payload"])
        encoded = json.loads(binary)["payload"]["payload"]
        self.assertEqual(json.loads(base64.b64decode(encoded)), frame)
        for shape in (binary, json.dumps({"payload": encoded}), json.dumps(frame)):
            self.assertEqual(decode_frame(shape), frame)
        with self.assertRaises(ValueError):
            decode_frame(b'{"payload":"!"}')

    def test_splits_on_utf8_boundaries(self):
        text = "a好🙂" * 50000
        chunks = _split_utf8(text, MAX_INLINE)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk.encode()) <= MAX_INLINE for chunk in chunks))

    def test_deliver_response_shapes(self):
        direct = {"eventResponse": {"path": "/a"}}
        nested = {
            "eventResponse": {
                "invokeAgentResponse": json.dumps(
                    {"type": "api_response", "body": json.dumps({"files": [{"path": "/b"}]})}
                )
            }
        }
        self.assertEqual(_delivered_path(direct), "/a")
        self.assertEqual(_delivered_path(nested), "/b")


class AttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsupported_attachments_chunk_long_prompt_within_frame_limit(self):
        prompt = "长" * 40000
        messages = await _messages(
            None, {}, "id", prompt, [], "https://quick.aws.com", "direct", ""
        )
        self.assertGreater(len(messages), 1)
        self.assertEqual("".join(text.split("\n", 1)[1] for text, refs in messages), prompt)
        self.assertTrue(all(len(text.encode()) <= MAX_INLINE for text, refs in messages))

    async def test_long_prompt_policy_rejection_cannot_fall_back_to_chunks(self):
        results = [{"attachmentId": "abc"}, {"policyAction": "BLOCK", "dlpJobStatus": "SKIPPED"}]
        session = {"tenant_url": "https://test.invalid", "id_token": "test-token"}
        with (
            patch("quickapi.uploads._request", new=AsyncMock(side_effect=results)) as requests,
            self.assertRaises(UpstreamError) as caught,
        ):
            await _messages(None, session, "id", "p" * (MAX_INLINE + 1), [], "", "direct", "")
        self.assertEqual(caught.exception.code, "content_filter")
        self.assertEqual(requests.await_count, 2)

    async def test_image_delivery_waits_for_approval(self):
        results = [
            {"attachmentId": "abc"},
            {"policyAction": "ALLOW"},
            {"eventResponse": {"path": "/p"}},
        ]
        session = {"tenant_url": "https://test.invalid", "id_token": "test-token"}
        with patch("quickapi.uploads._request", new=AsyncMock(side_effect=results)) as requests:
            ref = await upload(
                None,
                session,
                "thread",
                {"name": "x.png", "mime_type": "image/png", "data": b"x"},
                origin="https://quick.aws.com",
                proxy=None,
            )
        self.assertEqual(
            ref,
            {
                "type": "image",
                "mimeType": "image/png",
                "name": "x.png",
                "size": 1,
                "path": "/p",
                "attachmentId": "abc",
            },
        )
        upload_request, check, deliver = requests.await_args_list
        self.assertEqual(upload_request.kwargs["params"]["contentType"], "image/png")
        self.assertEqual(check.args[-2], "attachment-dlp-status")
        self.assertEqual(
            deliver.kwargs["json"]["eventBody"]["invokeAgent"]["path"], "files/upload/thread"
        )


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_upgrade_is_redacted_and_retryable_before_send(self):
        async def reject(request):
            return web.Response(status=401, text="Echoed secret: " + request.query["token"])

        app = web.Application()
        app.router.add_get("/", reject)
        async with TestServer(app) as server, aiohttp.ClientSession() as client:

            class LocalDialer:
                def ws_connect(self, url, **kwargs):
                    return client.ws_connect(
                        server.make_url("/").with_query(URL(url).query), **kwargs
                    )

            secret = "fixture-token"
            session = {
                "ws_host": "fixture.invalid",
                "id_token": secret,
                "actor_arn": "arn",
                "outpost_id": "outpost",
            }
            events = run_turn(
                LocalDialer(),
                session,
                prompt="one",
                agent_mode="smart",
                thinking_effort="",
                attachments=[],
                thread_id=None,
                create_thread=True,
                proxy="direct",
                locale="",
                timezone="",
            )
            with self.assertRaises(UpstreamError) as caught:
                await anext(events)
        self.assertEqual(caught.exception.status, 401)
        self.assertTrue(caught.exception.before_turn)
        self.assertNotIn(secret, str(caught.exception))

    async def test_reused_binary_websocket_and_interrupted_turn(self):
        received = []
        connected = []

        async def local_ws(request):
            connected.append(dict(request.query))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                self.assertEqual(msg.type, aiohttp.WSMsgType.BINARY)
                frame = decode_frame(msg.data)
                received.append(frame)
                kind = frame["type"]
                if kind == "session_connect":
                    await ws.send_bytes(event_message(encode_frame("session_established", {})))
                elif kind == "session_create":
                    await ws.send_bytes(event_message(encode_frame("session_created", {})))
                elif kind == "user_message":
                    first = event_message(encode_frame("text_delta", {"delta": "ok"}))
                    await ws.send_bytes(first[:8])
                    await ws.send_bytes(first[8:])
                    if frame["payload"]["text"] != "interrupt":
                        await ws.send_bytes(
                            event_message(encode_frame("turn_usage", {"cache_read": 3}))
                            + event_message(encode_frame("message_complete", {}))
                        )
            return ws

        app = web.Application()
        app.router.add_get("/", local_ws)
        async with TestServer(app) as server, aiohttp.ClientSession() as client:

            class LocalDialer:
                def ws_connect(self, url, **kwargs):
                    return client.ws_connect(
                        server.make_url("/").with_query(URL(url).query), **kwargs
                    )

            holder = {}
            token_with_reserved_chars = "fixture:+/&"
            session = {
                "ws_host": "fixture.invalid",
                "id_token": token_with_reserved_chars,
                "outpost_id": "outpost",
            }
            kwargs = {
                "agent_mode": "smart",
                "thinking_effort": "",
                "attachments": [],
                "thread_id": "thread",
                "create_thread": True,
                "proxy": "direct",
                "locale": "zh-CN",
                "timezone": "Asia/Shanghai",
                "connection": holder,
                "strict_handshake": True,
                "handshake_timeout": 1,
            }
            with patch("quickapi.transport.HANDSHAKE_GAP", 0):
                try:
                    for prompt in ("first", "second"):
                        events = [
                            event
                            async for event in run_turn(
                                LocalDialer(), session, prompt=prompt, **kwargs
                            )
                        ]
                        self.assertEqual(
                            events,
                            [
                                ("text", "ok"),
                                ("usage", {"cache_read": 3, "cache_read_input_tokens": 3}),
                                ("done", None),
                            ],
                        )
                        kwargs["create_thread"] = False
                        self.assertTrue(connection_alive(holder))
                    stream = run_turn(LocalDialer(), session, prompt="interrupt", **kwargs)
                    self.assertEqual(await asyncio.wait_for(anext(stream), 1), ("text", "ok"))
                    await stream.aclose()
                    self.assertFalse(connection_alive(holder))
                finally:
                    await close_connection(holder)
        self.assertEqual(
            [f["type"] for f in received],
            [
                "session_connect",
                "federate_status",
                "session_create",
                "user_message",
                "user_message",
                "user_message",
            ],
        )
        self.assertEqual(len(connected), 1)
        self.assertEqual(received[0]["payload"]["actor_id"], "")
        self.assertEqual(connected[0]["token"], token_with_reserved_chars)
        self.assertEqual(received[2]["payload"]["session_id"], "thread")
        self.assertEqual(received[3]["payload"]["thread_id"], "thread")
