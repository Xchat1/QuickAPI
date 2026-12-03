import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from quickapi.admin_metrics import USAGE_KEY_ID, AdminMetrics, _model_id
from quickapi.api import chat
from quickapi.errors import UpstreamError
from quickapi.keys import BRIDGE, CONFIG
from quickapi.usage_store import UsageStore


class UsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_aliases_keep_exact_labels_but_unlisted_text_and_credentials_do_not(self):
        class Turn:
            async def turn(self, **kwargs):
                yield "usage", {"resolved_model_id": "actual"}
                yield "done", None

        primary = "模型 #1 — Smart"
        extra = "Custom #2"
        secret = "fixture-private-key"
        metrics = AdminMetrics()
        self.addAsyncCleanup(metrics.close)
        app = web.Application(middlewares=[metrics.middleware])
        app[CONFIG] = {"quick": {"agent_modes": {primary: "smart"}, "models": [extra, secret]}}
        app[BRIDGE] = Turn()
        app.router.add_post("/v1/messages", chat)
        body = {"messages": [{"role": "user", "content": "hello"}]}
        async with TestClient(TestServer(app)) as client:
            for name in (None, primary, extra, "unlisted message #2", secret):
                params = body if name is None else {**body, "model": name}
                async with client.post(
                    "/v1/messages", json=params, headers={"x-api-key": secret}
                ) as response:
                    self.assertEqual(response.status, 200)
                    await response.read()
            # A known alias still identifies a rejected request when validation fails before a turn.
            async with client.post(
                "/v1/messages", json={"model": extra, "messages": []}
            ) as response:
                self.assertEqual(response.status, 400)
        result = await metrics.usage(1)
        groups = {
            (row["model_id"], row["resolved_model_id"]): row["calls"] for row in result["models"]
        }
        self.assertEqual(
            groups,
            {(primary, "actual"): 2, (extra, "actual"): 1, (extra, ""): 1, ("", "actual"): 2},
        )
        self.assertNotIn(secret, json.dumps(result))

    def test_model_labels_exclude_urls_non_identifiers_and_credentials(self):
        secret = "fixture-private-key"
        self.assertEqual(_model_id("us.anthropic.abc", ("abc", "")), "")
        for value in (
            secret,
            "prefix/" + secret,
            "https://domain.test/path/secret",
            "user input",
            {"x": secret},
        ):
            self.assertEqual(_model_id(value, (secret, "")), "")
        self.assertEqual(_model_id("us.provider/model:v2", (secret, "")), "us.provider/model:v2")

    async def test_cancelled_queued_write_drains_on_close_without_blocking_the_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = UsageStore(state)
            await store.report(1)
            entry = {
                "day": datetime.now().astimezone().date().isoformat(),
                "model_id": "quick",
                "resolved_model_id": "real",
                "key_id": "key-1",
                "success": 1,
                "elapsed_ms": 12.5,
                "input_tokens": 1,
                "output_tokens": 2,
                "cache_read_input_tokens": 0,
                "cache_write_input_tokens": 0,
            }
            with closing(sqlite3.connect(state / "usage.sqlite3")) as lock:
                lock.execute("BEGIN IMMEDIATE")
                first = asyncio.create_task(store.record(**entry))
                second = asyncio.create_task(store.record(**entry))
                await asyncio.sleep(0)
                second.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await second
                closing_store = asyncio.create_task(store.close())
                await asyncio.sleep(0.01)
                self.assertFalse(first.done())
                self.assertFalse(closing_store.done())
                lock.rollback()
            await asyncio.gather(first, closing_store)
            metrics = AdminMetrics(state)
            try:
                self.assertEqual((await metrics.usage(1))["totals"]["calls"], 2)
            finally:
                await metrics.close()

    async def test_calendar_windows_concurrent_updates_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = UsageStore(state)
            today = datetime.now().astimezone().date()
            entry = {
                "model_id": "quick",
                "resolved_model_id": "real",
                "key_id": "key-1",
                "success": 1,
                "elapsed_ms": 25,
                "input_tokens": 10,
                "output_tokens": 4,
                "cache_read_input_tokens": 2,
                "cache_write_input_tokens": 1,
            }
            try:
                await asyncio.gather(
                    *(store.record(day=today.isoformat(), **entry) for _ in range(12))
                )
                for offset in (6, 29, 30):
                    await store.record(day=(today - timedelta(days=offset)).isoformat(), **entry)
            finally:
                await store.close()
            metrics = AdminMetrics(state)
            try:
                for window, expected in [(1, 12), (7, 13), (30, 14)]:
                    result = await metrics.usage(window)
                    self.assertEqual(result["days"], window)
                    self.assertTrue(result["timezone"])
                    self.assertEqual(result["totals"]["calls"], expected)
                    self.assertEqual(result["totals"]["avg_ms"], 25)
                    self.assertEqual(sum(day["calls"] for day in result["series"]), expected)
                    self.assertEqual(len(result["series"]), window)
                    self.assertEqual(result["series"][-1]["date"], today.isoformat())
                    if window > 1:
                        self.assertEqual(result["series"][-2]["calls"], 0)
                for invalid in (0, 2, 15, 31, True, "7"):
                    with self.assertRaises(ValueError):
                        await metrics.usage(invalid)
            finally:
                await metrics.close()

    async def test_usage_tracks_chat_results_and_stream_errors_without_sensitive_content(self):
        class Turns:
            fail = False

            async def turn(self, **kwargs):
                yield "text", "private-reply"
                for _ in range(2):
                    yield (
                        "usage",
                        {
                            "input_tokens": 5,
                            "cache_read_input_tokens": 3,
                            "cache_write_input_tokens": 2,
                            "output_tokens": 4,
                            "resolved_model_id": "actual-model",
                        },
                    )
                if self.fail:
                    raise UpstreamError("private-upstream-error")
                yield "done", None

        @web.middleware
        async def auth(request, handler):
            if "Authorization" not in request.headers:
                request[USAGE_KEY_ID] = "unauthenticated"
                return web.Response(status=401)
            request[USAGE_KEY_ID] = "admin" if request.path == "/admin/api/chat" else "client-id"
            return await handler(request)

        async def no_usage(request):
            return web.json_response({})

        with tempfile.TemporaryDirectory() as tmp:
            metrics = AdminMetrics(Path(tmp))
            turns = Turns()
            app = web.Application(middlewares=[metrics.middleware, auth])
            app[BRIDGE], app[CONFIG] = turns, {"quick": {"agent_modes": {"quick": "smart"}}}
            app.on_response_prepare.append(metrics.response_prepared)
            for route in (
                "/v1/chat/completions",
                "/v1/messages",
                "/v1/messages/count_tokens",
                "/admin/api/chat",
            ):
                app.router.add_post(route, chat)
            for route in ("/v1/models", "/admin/api/status"):
                app.router.add_get(route, no_usage)
            try:
                async with TestClient(TestServer(app)) as client:
                    headers = {"Authorization": "Bearer fixture-private-source-credential"}
                    body = {
                        "messages": [{"role": "user", "content": "private-prompt"}],
                        "model": "quick",
                    }
                    async with client.post("/v1/messages", json=body, headers=headers) as response:
                        self.assertEqual(response.status, 200)
                        await response.read()
                    async with client.post(
                        "/admin/api/chat", json=body, headers=headers
                    ) as response:
                        self.assertEqual(response.status, 200)
                        await response.read()
                    turns.fail = True
                    async with client.post(
                        "/v1/chat/completions", json=dict(body, stream=True), headers=headers
                    ) as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn("error", await response.text())
                    async with client.post("/v1/messages", json=body) as response:
                        self.assertEqual(response.status, 401)
                    async with client.post(
                        "/v1/messages/count_tokens", json=body, headers=headers
                    ) as response:
                        self.assertEqual(response.status, 200)
                    for route in ("/v1/models", "/admin/api/status"):
                        await (await client.get(route, headers=headers)).read()
                    snapshot = metrics.snapshot()
                    recent = [
                        row for row in snapshot["requests"] if row["path"] == "/v1/chat/completions"
                    ]
                    self.assertEqual(recent[0]["status"], 200)
                    result = await metrics.usage(7)
            finally:
                await metrics.close()
            totals = result["totals"]
            self.assertEqual((totals["calls"], totals["success"], totals["failed"]), (4, 2, 2))
            self.assertEqual((totals["input_tokens"], totals["output_tokens"]), (30, 12))
            self.assertEqual(
                (totals["cache_read_input_tokens"], totals["cache_write_input_tokens"]), (9, 6)
            )
            models = {(row["model_id"], row["resolved_model_id"]): row for row in result["models"]}
            self.assertEqual(models["quick", "actual-model"]["calls"], 3)
            by_key = {row["key_id"]: row["calls"] for row in result["keys"]}
            self.assertEqual(by_key, {"client-id": 2, "admin": 1, "unauthenticated": 1})
            self.assertNotIn("private-", json.dumps(result))
            self.assertNotIn(b"private-", (Path(tmp) / "usage.sqlite3").read_bytes())
