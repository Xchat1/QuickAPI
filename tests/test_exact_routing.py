"""Verify exact-model discovery, dispatch and quarantine via the public HTTP routes."""

import json
import tempfile
from collections import deque
from pathlib import Path

import yaml
from aiohttp.test_utils import AioHTTPTestCase, TestClient, TestServer

from quickapi.app import create_app
from quickapi.config import load_config

MODEL = "claude-sonnet-5"
OTHER = "claude-opus-5-5"
UPSTREAM_MODEL = "us.anthropic." + MODEL
UPSTREAM_OTHER = "us.anthropic." + OTHER
ADMIN = {"X-QuickAPI-Admin": "1"}
ROUTES = ("/v1/chat/completions", "/v1/messages")


class SwitchingBridge:
    def __init__(self):
        self.calls = []
        self.replies = deque()
        self.discarded = []

    async def start(self):
        pass

    async def close(self):
        pass

    async def discard_conversation(self, conversation_id):
        self.discarded.append(conversation_id)

    async def turn(self, **kwargs):
        self.calls.append(kwargs)
        model, text = self.replies.popleft() if self.replies else (UPSTREAM_MODEL, "fixture reply")
        yield "thinking", "private fixture reasoning"
        yield "text", text
        if isinstance(model, list):
            for snapshot in model:
                yield "usage", snapshot
        else:
            usage = {"input_tokens": 5, "output_tokens": 2}
            if model is not None:
                usage["resolved_model_id"] = model
            yield "usage", usage
        yield "done", None


def body(model, stream=False):
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], "stream": stream}


class ExactRoutingTests(AioHTTPTestCase):
    async def get_application(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.path = self.state / "fixture.yaml"
        self.path.write_text(
            yaml.safe_dump(
                {"quick": {"default_agent_mode": "fast", "agent_modes": {"quick": "balanced"}}}
            ),
            encoding="utf-8",
        )
        self.config = load_config(str(self.path))
        self.bridge = SwitchingBridge()
        return create_app(self.config, self.state, bridge=self.bridge, settings_path=self.path)

    async def seed(self):
        resp = await self.client.post(ROUTES[0], json=body("quick"))
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["model"], MODEL)
        self.assertEqual(data["usage"]["quick_resolved_model_id"], MODEL)
        self.assertEqual(self.bridge.calls[-1]["agent_mode"], "balanced")

    async def test_discovery_is_shared_between_catalogs_and_survives_restart(self):
        initial = await self.client.get("/v1/models/" + MODEL)
        self.assertEqual(initial.status, 404)
        await self.seed()
        for path in ("/v1/models", "/admin/api/models"):
            response = await self.client.get(path, headers=ADMIN)
            self.assertEqual(response.status, 200)
            by_id = {row["id"]: row for row in (await response.json())["data"]}
            self.assertNotIn(UPSTREAM_MODEL, by_id)
            self.assertTrue(by_id[MODEL]["exact_model"])
            self.assertEqual(by_id[MODEL]["agent_mode"], "balanced")
            self.assertFalse(by_id["quick"].get("exact_model", False))
        await self.client.close()
        replacement = SwitchingBridge()
        restored = create_app(
            load_config(str(self.path)), self.state, bridge=replacement, settings_path=self.path
        )
        async with TestClient(TestServer(restored)) as restarted:
            for requested in (MODEL, UPSTREAM_MODEL):
                details = await restarted.get("/v1/models/" + requested)
                self.assertEqual(details.status, 200)
                detail = await details.json()
                self.assertEqual(detail["id"], MODEL)
                self.assertTrue(detail["exact_model"])
                verified = await restarted.post(ROUTES[0], json=body(requested))
                self.assertEqual(verified.status, 200)
                self.assertEqual((await verified.json())["model"], MODEL)
                self.assertEqual(replacement.calls[-1]["agent_mode"], "balanced")

    async def test_two_apis_preserve_their_json_and_sse_contracts(self):
        await self.seed()
        for route in ROUTES:
            for stream in (False, True):
                with self.subTest(route=route, stream=stream):
                    response = await self.client.post(route, json=body(UPSTREAM_MODEL, stream))
                    self.assertEqual(response.status, 200)
                    self.assertNotIn(UPSTREAM_MODEL, await response.text())
                    self.assertEqual(self.bridge.calls[-1]["agent_mode"], "balanced")
                    if not stream:
                        completion = await response.json()
                        self.assertEqual(completion["model"], MODEL)
                        if route == ROUTES[0]:
                            self.assertEqual(
                                completion["choices"][0]["message"]["content"], "fixture reply"
                            )
                        else:
                            self.assertEqual(
                                completion["content"], [{"type": "text", "text": "fixture reply"}]
                            )
                    else:
                        self.assertEqual(response.content_type, "text/event-stream")
                        data = [
                            line[6:]
                            for line in (await response.text()).splitlines()
                            if line.startswith("data: ")
                        ]
                        if route == ROUTES[0]:
                            self.assertEqual(data.pop(), "[DONE]")
                            chunks = [json.loads(raw) for raw in data]
                            self.assertTrue(all(chunk["model"] == MODEL for chunk in chunks))
                            text = "".join(
                                chunk["choices"][0]["delta"].get("content", "") for chunk in chunks
                            )
                        else:
                            events = [json.loads(raw) for raw in data]
                            self.assertEqual(events[0]["message"]["model"], MODEL)
                            self.assertEqual(events[-1]["type"], "message_stop")
                            text = "".join(
                                e["delta"]["text"]
                                for e in events
                                if e["type"] == "content_block_delta"
                            )
                        self.assertEqual(text, "fixture reply")

    async def test_mismatch_is_http_conflict_before_any_content_and_accounted_as_failure(self):
        await self.seed()
        for route in ROUTES:
            for stream in (False, True):
                self.bridge.replies.append((UPSTREAM_OTHER, "different model private answer"))
                response = await self.client.post(route, json=body(UPSTREAM_MODEL, stream))
                self.assertEqual(response.status, 409)
                self.assertNotIn("us.anthropic.", await response.text())
                self.assertEqual(response.content_type, "application/json")
                result = await response.json()
                if route == ROUTES[0]:
                    self.assertEqual(result["error"]["code"], "model_mismatch")
                else:
                    self.assertEqual(result["type"], "error")
                line = result["error"]["message"]
                self.assertIn(MODEL, line)
                self.assertIn(OTHER, line)
                self.assertNotIn("different model private answer", json.dumps(result))
                self.assertNotIn("private fixture reasoning", json.dumps(result))
        report = await self.client.get(
            "/admin/api/usage",
            headers=ADMIN,
            params={"days": "1", "model_id": MODEL, "resolved_model_id": OTHER},
        )
        data = await report.json()
        legacy = await self.client.get(
            "/admin/api/usage",
            headers=ADMIN,
            params={"days": "1", "model_id": UPSTREAM_MODEL, "resolved_model_id": UPSTREAM_OTHER},
        )
        self.assertEqual(await legacy.json(), data)
        self.assertNotIn("us.anthropic.", json.dumps(data))
        observed = await self.client.get("/admin/api/models/observed?days=1", headers=ADMIN)
        self.assertEqual(
            {row["resolved_model_id"] for row in (await observed.json())["data"]},
            {MODEL, OTHER},
        )
        self.assertEqual(data["totals"]["success"], 0)
        self.assertEqual(data["totals"]["failed"], 4)
        self.assertEqual(data["totals"]["input_tokens"], 20)
        self.assertEqual(data["totals"]["output_tokens"], 8)
        self.assertEqual(
            [(row["model_id"], row["resolved_model_id"]) for row in data["models"]],
            [(MODEL, OTHER)],
        )

    async def test_normalization_preserves_other_regions_and_embedded_or_uppercase_prefixes(self):
        for reported in (
            "eu.anthropic." + MODEL,
            "US.ANTHROPIC." + MODEL,
            "vendor.us.anthropic." + MODEL,
        ):
            with self.subTest(reported=reported):
                self.bridge.replies.append((reported, "fixture reply"))
                reply = await self.client.post(ROUTES[0], json=body("quick"))
                self.assertEqual(reply.status, 200)
                self.assertEqual((await reply.json())["model"], reported)
                details = await self.client.get("/v1/models/" + reported)
                self.assertEqual((await details.json())["id"], reported)
        await self.seed()
        self.bridge.replies.append(("eu.anthropic." + MODEL, "wrong region"))
        response = await self.client.post(ROUTES[0], json=body(MODEL))
        self.assertEqual(response.status, 409)
        self.assertNotIn("wrong region", await response.text())

    async def test_unseen_provider_id_is_rejected_before_the_bridge(self):
        for route in ROUTES:
            for spelling in ("claude-unobserved-fixture", "us.anthropic.claude-unobserved-fixture"):
                response = await self.client.post(route, json=body(spelling, True))
                self.assertEqual(response.status, 404)
                self.assertEqual(response.content_type, "application/json")
                self.assertNotIn("us.anthropic.", await response.text())
        self.assertEqual(self.bridge.calls, [])

    async def test_wrong_model_cannot_trigger_file_tool_on_a_later_round(self):
        await self.seed()
        workspace = self.state / "tools"
        workspace.mkdir()
        (workspace / "allowed.txt").write_text("safe context")
        self.config["tools"]["files"].update(enabled=True, root=str(workspace))
        read = {"type": "tool_use", "name": "Read", "input": {"file_path": "allowed.txt"}}
        write = {
            "type": "tool_use",
            "name": "Write",
            "input": {"file_path": "unauthorized.txt", "content": "wrong model text"},
        }
        self.bridge.replies.extend(
            ((UPSTREAM_MODEL, json.dumps(read)), (UPSTREAM_OTHER, json.dumps(write)))
        )
        response = await self.client.post(ROUTES[0], json=body(MODEL, True))
        self.assertEqual(response.status, 409)
        self.assertEqual(response.content_type, "application/json")
        self.assertNotIn("wrong model text", await response.text())
        self.assertFalse((workspace / "unauthorized.txt").exists())
        self.assertEqual(len(self.bridge.calls), 3)
        self.assertIn("safe context", self.bridge.calls[-1]["prompt"])
        self.assertEqual(len(self.bridge.discarded), 1)

    async def test_exact_tool_rounds_bill_sparse_usage_on_success_mismatch_and_missing_reports(
        self,
    ):
        await self.seed()
        self.config["tools"]["files"].update(enabled=True, root=str(self.state))
        tool = {"type": "tool_use", "name": "LS", "input": {"path": "."}}
        first = {
            "resolved_model_id": UPSTREAM_MODEL,
            "input_tokens": 4,
            "output_tokens": 2,
            "cache_read_input_tokens": 1,
            "cache_write_input_tokens": 3,
        }
        first_round = [first, first.copy(), {"output_tokens": 3}]
        for model, status, expected in (
            (MODEL, 200, (16, 7, 3, 4)),
            (OTHER, 409, (16, 7, 3, 4)),
            ("", 409, (8, 3, 1, 3)),
        ):
            with self.subTest(final_model=model):
                last_round = []
                if model:
                    second = {
                        "resolved_model_id": "us.anthropic." + model,
                        "input_tokens": 5,
                        "output_tokens": 2,
                        "cache_read_input_tokens": 2,
                        "cache_write_input_tokens": 1,
                    }
                    last_round = [second, {"output_tokens": 4}, {"output_tokens": 4}]
                self.bridge.replies.extend(((first_round, json.dumps(tool)), (last_round, "reply")))
                result = await self.client.post(ROUTES[0], json=body(MODEL))
                self.assertEqual(result.status, status)
                if status == 200:
                    usage = (await result.json())["usage"]
                    self.assertEqual(
                        (usage["prompt_tokens"], usage["completion_tokens"]), expected[:2]
                    )
                report = await self.client.get(
                    "/admin/api/usage", headers=ADMIN, params={"model_id": MODEL, "days": "1"}
                )
                rows = [
                    row
                    for row in (await report.json())["models"]
                    if row["resolved_model_id"] == model
                ]
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(
                    (row["calls"], row["success"], row["failed"]),
                    (1, int(status == 200), int(status != 200)),
                )
                self.assertEqual(
                    (
                        row["input_tokens"],
                        row["output_tokens"],
                        row["cache_read_input_tokens"],
                        row["cache_write_input_tokens"],
                    ),
                    expected,
                )
