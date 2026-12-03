import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from quickapi.app import create_app
from quickapi.config import load_config
from quickapi.errors import UpstreamError
from quickapi.responses_state import ResponseHistory


class CodingBridge:
    def __init__(self):
        self.prompts = []
        self.reply = "completed"
        self.model = "us.anthropic.claude-sonnet-5"
        self.fail = False

    async def start(self):
        pass

    async def close(self):
        pass

    async def turn(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        yield "text", self.reply
        if self.fail:
            raise UpstreamError("fixture failure")
        yield (
            "usage",
            {"resolved_model_id": self.model, "input_tokens": 3, "output_tokens": 2},
        )
        yield "done", None


ADMIN = {"X-QuickAPI-Admin": "1"}
FUNCTION = {"type": "function", "name": "line_count", "parameters": {"type": "object"}}


class ResponsesHTTPTests(AioHTTPTestCase):
    async def get_application(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state = Path(temp.name)
        path = state / "config.yaml"
        path.write_text("tools:\n  mode: server\n  files:\n    enabled: true\n")
        self.bridge = CodingBridge()
        return create_app(
            load_config(str(path)), state, bridge=self.bridge, settings_path=path
        )

    async def send(self, payload, headers=None):
        return await self.client.post(
            "/v1/responses", json={"model": "quick", **payload}, headers=headers
        )

    async def test_coding_tool_loop_stream_and_continuation(self):
        self.bridge.reply = json.dumps(
            {"type": "tool_use", "id": "call_1", "name": "line_count", "input": {}}
        )
        first = await self.send(
            {
                "input": "Count the lines",
                "instructions": "first turn only",
                "tools": [FUNCTION],
                "stream": True,
            }
        )
        self.assertEqual(first.status, 200)
        self.assertEqual(first.content_type, "text/event-stream")
        events = [
            json.loads(line[6:])
            for line in (await first.text()).splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(events[0]["type"], "response.created")
        self.assertEqual(events[-1]["type"], "response.completed")
        saved = events[-1]["response"]
        (call,) = saved["output"]
        self.assertEqual((call["name"], call["call_id"]), ("line_count", "call_1"))
        self.assertEqual(saved["model"], "claude-sonnet-5")
        self.assertNotIn('"name":"Write"', self.bridge.prompts[0])
        self.bridge.reply = "There are two lines."
        followup = await self.send(
            {
                "model": "claude-sonnet-5",
                "previous_response_id": saved["id"],
                "store": False,
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": call["call_id"],
                        "output": "2 lines",
                    }
                ],
            }
        )
        self.assertEqual(followup.status, 200)
        reply = await followup.json()
        self.assertEqual(reply["output"][0]["content"][0]["text"], self.bridge.reply)
        self.assertEqual(reply["usage"]["total_tokens"], 5)
        self.assertIn("Count the lines", self.bridge.prompts[-1])
        self.assertIn("2 lines", self.bridge.prompts[-1])
        self.assertIn("call_1", self.bridge.prompts[-1])
        self.assertNotIn("first turn only", self.bridge.prompts[-1])
        missing = await self.send(
            {"previous_response_id": reply["id"], "input": "continue"}
        )
        self.assertEqual(missing.status, 404)
        stats = await (
            await self.client.get("/admin/api/usage?days=1", headers=ADMIN)
        ).json()
        self.assertEqual(stats["totals"]["success"], 2)
        self.assertEqual(stats["totals"]["failed"], 1)

    async def test_response_ids_are_unique_and_bound_to_client_key(self):
        async def key(name):
            res = await self.client.post(
                "/admin/api/keys", json={"name": name}, headers=ADMIN
            )
            return {
                "Authorization": "Bearer " + (await res.json())["secret"],
                "X-Request-Id": "same",
            }

        a, b = await key("editor A"), await key("editor B")
        self.assertEqual((await self.send({"input": "hello"})).status, 401)
        first = await (await self.send({"input": "first editor"}, a)).json()
        second = await (await self.send({"input": "second editor"}, a)).json()
        self.assertNotEqual(first["id"], second["id"])
        foreign = await self.send(
            {"previous_response_id": first["id"], "input": "more"}, b
        )
        self.assertEqual(foreign.status, 404)
        self.assertEqual(
            (await foreign.json())["error"]["code"], "previous_response_not_found"
        )
        self.assertEqual(len(self.bridge.prompts), 2)

    async def test_stream_failure_is_terminal_and_never_reusable(self):
        self.bridge.fail = True
        res = await self.send({"input": "fail", "stream": True})
        self.assertEqual(res.status, 200)
        body = await res.text()
        self.assertIn("event: response.failed", body)
        self.assertNotIn("event: response.completed", body)
        event = json.loads(
            next(line[6:] for line in body.splitlines() if line.startswith("data: "))
        )
        miss = await self.send(
            {"previous_response_id": event["response"]["id"], "input": "continue"}
        )
        self.assertEqual(miss.status, 404)

    async def test_exact_coding_model_rejects_mismatch_before_streaming_tool_calls(
        self,
    ):
        seed = await self.send({"input": "discover", "store": False})
        self.assertEqual(seed.status, 200)
        self.bridge.model = "us.anthropic.claude-haiku-5-5"
        self.bridge.reply = json.dumps(
            {"type": "tool_use", "name": "line_count", "input": {}}
        )
        res = await self.send(
            {
                "model": "claude-sonnet-5",
                "input": "Count the lines",
                "tools": [FUNCTION],
                "stream": True,
                "store": False,
            }
        )
        self.assertEqual(res.status, 409)
        self.assertEqual(res.content_type, "application/json")
        data = await res.json()
        self.assertEqual(data["error"]["code"], "model_mismatch")
        self.assertNotIn("output", data)


class HistoryBoundTests(unittest.TestCase):
    def test_cache_eviction_and_rejected_entry_preserve_existing_history(self):
        history = ResponseHistory(max_entries=2, max_bytes=128, max_chain_bytes=80)
        for name in ("first", "second", "third"):
            history.save(
                "owner", [{"role": "user", "content": name}], {"id": name, "output": []}
            )
        with self.assertRaises(UpstreamError):
            history.previous("owner", "first")
        with self.assertRaises(UpstreamError):
            history.save("owner", ["x" * 200], {"id": "large", "output": []})
        self.assertEqual(history.previous("owner", "second")[0]["content"], "second")
