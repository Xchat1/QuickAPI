import json
import unittest

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from quickapi.api import setup_routes
from quickapi.api_prompt import parse_tool_calls, render
from quickapi.api_responses import Anthropic, OpenAI
from quickapi.errors import UpstreamError
from quickapi.keys import BRIDGE, CONFIG


class RecordedTurn:
    def __init__(self):
        self.calls = []
        self.events = [
            ("text", "你"),
            ("text", "好"),
            (
                "usage",
                {
                    "input_tokens": 5,
                    "output_tokens": 2,
                    "cache_read_input_tokens": 3,
                    "cache_write_input_tokens": 1,
                    "resolved_model_id": "resolved",
                    "cost_usd": 0.01,
                },
            ),
            ("done", None),
        ]

    async def turn(self, **kwargs):
        self.calls.append(kwargs)
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            yield event


def sse_records(body):
    records = []
    for group in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in group.splitlines())
        data = fields["data"]
        parsed = data if data == "[DONE]" else json.loads(data)
        if "event" in fields and fields["event"] != parsed.get("type"):
            raise AssertionError("Anthropic event and data types differ")
        records.append(parsed)
    return records


class ApiTests(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        self.bridge = RecordedTurn()
        app[BRIDGE] = self.bridge
        app[CONFIG] = {"quick": {"agent_modes": {"quick": "smart"}, "models": ["extra"]}}
        setup_routes(app)
        return app

    async def test_chat_completion_and_multimodal_prompt(self):
        response = await self.client.post(
            "/v1/chat/completions",
            json={
                "conversation_id": "conversation",
                "reasoning_effort": "low",
                "messages": [
                    {"role": "developer", "content": "guide"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "read"},
                            {
                                "type": "file",
                                "file": {
                                    "file_data": "data:text/plain;base64,aGk=",
                                    "filename": "hello.txt",
                                },
                            },
                        ],
                    },
                ],
            },
        )
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(data["choices"][0]["message"]["content"], "你好")
        self.assertEqual(data["model"], "resolved")
        self.assertEqual(data["usage"]["total_tokens"], 11)
        call = self.bridge.calls[0]
        self.assertEqual(call["prompt"], "System: guide\n\nUser: read")
        self.assertEqual(call["final"], "User: read")
        self.assertEqual(
            call["attachments"], [{"name": "hello.txt", "mime_type": "text/plain", "data": b"hi"}]
        )
        self.assertEqual(call["conversation_id"], "conversation")
        self.assertEqual(call["thinking_effort"], "low")

    async def test_openai_stream_usage(self):
        response = await self.client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        events = sse_records(await response.text())
        self.assertEqual(events[0]["choices"][0]["delta"], {"role": "assistant"})
        self.assertEqual("".join(e["choices"][0]["delta"]["content"] for e in events[1:3]), "你好")
        self.assertEqual(events[-2]["choices"], [])
        self.assertEqual(events[-2]["usage"]["prompt_tokens"], 9)
        self.assertEqual(events[-1], "[DONE]")

    async def test_anthropic_tool_stream(self):
        self.bridge.events = [
            ("text", '{"type":"tool_use","name":"lookup","input":{"q":"tea"}}'),
            ("done", None),
        ]
        response = await self.client.post(
            "/v1/messages",
            headers={"X-Session-Id": "abc"},
            json={
                "stream": True,
                "system": "be terse",
                "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(self.bridge.calls[0]["conversation_id"], "abc")
        self.assertEqual(self.bridge.calls[0]["tail"], "User: hi")
        events = sse_records(await response.text())
        self.assertEqual(
            [e["type"] for e in events],
            [
                "message_start",
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
                "message_delta",
                "message_stop",
            ],
        )
        self.assertEqual(events[1]["content_block"]["type"], "tool_use")
        self.assertEqual(events[1]["content_block"]["input"], {})
        self.assertEqual(json.loads(events[2]["delta"]["partial_json"]), {"q": "tea"})
        self.assertEqual(events[-2]["delta"]["stop_reason"], "tool_use")

    async def test_count_and_models_without_turn(self):
        response = await self.client.post(
            "/v1/messages/count_tokens",
            json={
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "哈哈"},
                            {
                                "type": "image",
                                "source": {"type": "url", "url": "https://example.invalid/pic"},
                            },
                        ],
                    }
                ]
            },
        )
        self.assertEqual(await response.json(), {"input_tokens": len("User: 哈哈".encode()) // 4})
        models = await (await self.client.get("/v1/models")).json()
        self.assertEqual([item["id"] for item in models["data"]], ["extra", "quick"])
        self.assertEqual(self.bridge.calls, [])

    async def test_validation_and_local_attachment_rejection(self):
        for url in ("file:///tmp/file", "http://127.0.0.1/whatever", "http://[::1]/file"):
            response = await self.client.post(
                "/v1/messages",
                json={
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "document", "source": {"type": "url", "url": url}}
                            ],
                        }
                    ]
                },
            )
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"]["type"], "invalid_request_error")
        self.assertFalse(self.bridge.calls)

    async def test_invalid_unicode_and_tool_choice_none(self):
        response = await self.client.post(
            "/v1/chat/completions", json={"messages": [{"role": "user", "content": chr(0xD800)}]}
        )
        self.assertEqual(response.status, 400)
        self.assertFalse(self.bridge.calls)
        self.app[CONFIG]["tools"] = {"files": {"enabled": True}, "mode": "server"}
        for endpoint, choice in (
            ("/v1/messages", {"type": "none"}),
            ("/v1/chat/completions", "none"),
        ):
            response = await self.client.post(
                endpoint,
                json={"tool_choice": choice, "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(response.status, 200)
            self.assertEqual(self.bridge.calls[-1]["prompt"], "User: hi")

    async def test_upstream_errors_before_and_during_stream(self):
        req = {"stream": True, "messages": [{"role": "user", "content": "hi"}]}
        denied = UpstreamError("expired", 401, "token_expired")
        self.bridge.events = [denied]
        response = await self.client.post("/v1/chat/completions", json=req)
        self.assertEqual(response.status, 401)
        self.assertEqual((await response.json())["error"]["code"], "token_expired")
        self.bridge.events = [("text", "partial"), denied]
        response = await self.client.post("/v1/messages", json=req)
        events = sse_records(await response.text())
        self.assertEqual(events[-1]["error"]["type"], "authentication_error")
        self.assertNotIn("message_stop", [e["type"] for e in events])


class PromptTests(unittest.TestCase):
    def test_undeclared_tools_stay_text(self):
        text = '{"type":"tool_use","name":"another","input":{}}'
        self.assertEqual(parse_tool_calls(text, {"lookup"}), [])

    def test_anthropic_history_and_document(self):
        prompt = render(
            {
                "system": [{"type": "text", "text": "sys"}],
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": "lookup", "input": {}}],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "is_error": True,
                                "content": [{"type": "text", "text": "failed"}],
                            },
                            {
                                "type": "document",
                                "source": {
                                    "type": "base64",
                                    "data": "aGk=",
                                    "media_type": "text/plain",
                                },
                            },
                        ],
                    },
                ],
            },
            True,
        )
        self.assertEqual(
            prompt.text, "System: sys\n\nToolUse lookup({})\n\nToolResult (error): failed"
        )
        self.assertEqual(prompt.attachments[0].data, b"hi")

    def test_tool_results_preserve_their_call_ids(self):
        openai = render(
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c1", "function": {"name": "lookup", "arguments": "{}"}},
                            {"id": "c2", "function": {"name": "lookup", "arguments": "{}"}},
                        ],
                    },
                    {"role": "tool", "tool_call_id": "c2", "content": "second"},
                ]
            },
            False,
        )
        anthropic = render(
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "c2", "name": "lookup", "input": {}}
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "c2", "content": "second"}
                        ],
                    },
                ]
            },
            True,
        )
        for prompt in (openai, anthropic):
            self.assertEqual(prompt.text.count('[id="c2"]'), 2)
            self.assertIn('[id="c2"]: second', prompt.final)


class ResponseModelTests(unittest.TestCase):
    def test_only_model_fields_use_public_ids_in_json_and_streams(self):
        cases = (
            ("us.anthropic.claude-v1", "claude-v1"),
            ("us.anthropic.us.anthropic.claude-v1", "us.anthropic.claude-v1"),
            ("eu.anthropic.claude-v1", "eu.anthropic.claude-v1"),
            ("org/us.anthropic.claude-v1", "org/us.anthropic.claude-v1"),
        )
        for native, public in cases:
            with self.subTest(native=native):
                usage = {"resolved_model_id": native, "model": "smart", "input_tokens": 1}
                openai = OpenAI(native, "example", include_usage=True)
                anthropic = Anthropic(native, "example")
                self.assertEqual(openai.complete(native, [], {})["model"], public)
                self.assertEqual(anthropic.complete(native, [], {})["model"], public)
                reply = openai.complete(native, [], usage)
                self.assertEqual(reply["model"], public)
                self.assertEqual(reply["usage"]["quick_resolved_model_id"], public)
                self.assertEqual(reply["usage"]["quick_reported_mode"], "smart")
                self.assertEqual(reply["choices"][0]["message"]["content"], native)
                message = anthropic.complete(native, [], usage)
                self.assertEqual(message["model"], public)
                self.assertEqual(message["content"][0]["text"], native)

                start = next(openai.start(False))
                self.assertEqual(start["model"], public)
                delta = next(openai.text(native))
                self.assertEqual(delta["model"], public)
                self.assertEqual(delta["choices"][0]["delta"]["content"], native)
                stop, final_usage, done = openai.finish(False, "", [], usage)
                self.assertEqual(stop["model"], public)
                self.assertEqual(final_usage["model"], public)
                self.assertEqual(final_usage["usage"]["quick_resolved_model_id"], public)
                self.assertEqual(done, "[DONE]")
                self.assertEqual(next(anthropic.start(False))["message"]["model"], public)
                self.assertEqual(next(anthropic.text(native))["delta"]["text"], native)
                self.assertEqual(
                    list(anthropic.finish(False, "", [], usage))[-1]["type"], "message_stop"
                )
                self.assertEqual(usage["resolved_model_id"], native)

    def test_model_names_in_tool_arguments_remain_literal(self):
        native = "us.anthropic.claude-tool-argument"
        calls = [{"type": "tool_use", "id": "tool1", "name": "lookup", "input": {"query": native}}]
        usage = {"resolved_model_id": "us.anthropic.claude-selected"}
        reply = OpenAI("quick", "example").complete("", calls, usage)
        self.assertEqual(reply["model"], "claude-selected")
        arguments = reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(json.loads(arguments), {"query": native})
        message = Anthropic("quick", "example").complete("", calls, usage)
        self.assertEqual(message["model"], "claude-selected")
        self.assertEqual(message["content"][0]["input"], {"query": native})
