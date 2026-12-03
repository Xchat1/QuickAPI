import asyncio
import json
import unittest
from datetime import datetime, timedelta

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from quickapi.admin_metrics import AdminMetrics


class AdminMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.metrics = AdminMetrics()
        self.addAsyncCleanup(self.metrics.close)
        self.app = web.Application(middlewares=[self.metrics.middleware])
        self.app.on_response_prepare.append(self.metrics.response_prepared)

    async def start(self):
        client = TestClient(TestServer(self.app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_only_registered_api_routes_and_safe_fields(self):
        async def denied(request):
            await request.read()
            raise web.HTTPUnauthorized()

        async def limited(request):
            return web.Response(status=429)

        self.app.router.add_post("/v1/messages", denied)
        self.app.router.add_get("/v1/models", limited)
        self.app.router.add_get("/healthz", limited)
        self.app.router.add_get("/admin/api/state", limited)
        client = await self.start()
        secret = "fixture-metric-redaction"
        async with client.post(
            "/v1/messages?key=" + secret,
            headers={"Authorization": secret},
            json={"content": secret},
        ) as response:
            self.assertEqual(response.status, 401)
        async with client.get("/v1/models") as response:
            self.assertEqual(response.status, 429)
        for path in ["/v1/" + secret, "/healthz", "/admin/api/state"]:
            async with client.get(path):
                pass
        async with client.delete("/v1/messages") as response:
            self.assertEqual(response.status, 405)

        state = self.metrics.snapshot()
        self.assertNotIn(secret, json.dumps(state))
        self.assertEqual(state["requests_total"], 2)
        self.assertEqual(state["active_requests"], 0)
        self.assertGreaterEqual(state["uptime_seconds"], 0)
        self.assertEqual(
            [(row["method"], row["path"], row["status"]) for row in state["requests"]],
            [("GET", "/v1/models", 429), ("POST", "/v1/messages", 401)],
        )
        for row in state["requests"]:
            self.assertEqual(row.keys(), {"method", "path", "status", "ms", "time"})
            self.assertGreaterEqual(row["ms"], 0)
            self.assertEqual(datetime.fromisoformat(row["time"]).utcoffset(), timedelta(0))

    async def test_concurrent_requests_are_counted_until_each_finishes(self):
        entered = asyncio.Queue()
        done = [asyncio.Event(), asyncio.Event()]

        async def wait(request):
            idx = int(request.match_info["id"])
            entered.put_nowait(idx)
            await done[idx].wait()
            return web.Response(status=200 + idx)

        self.app.router.add_get("/v1/jobs/{id}", wait)
        client = await self.start()
        tasks = [asyncio.create_task(client.get(f"/v1/jobs/{i}")) for i in range(2)]
        try:
            for _ in tasks:
                await asyncio.wait_for(entered.get(), 2)
            state = self.metrics.snapshot()
            self.assertEqual(
                (state["requests_total"], state["active_requests"], state["requests"]), (2, 2, [])
            )
            done[0].set()
            (await tasks[0]).release()
            self.assertEqual(self.metrics.snapshot()["active_requests"], 1)
            done[1].set()
            (await tasks[1]).release()
        finally:
            for event in done:
                event.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        state = self.metrics.snapshot()
        self.assertEqual(state["active_requests"], 0)
        self.assertEqual([row["status"] for row in state["requests"]], [201, 200])
        self.assertEqual(state["requests"][0]["path"], "/v1/jobs/{id}")

    async def test_client_disconnect_before_and_after_sse_headers(self):
        entered = asyncio.Event()
        exited = asyncio.Event()

        async def stream(request):
            if request.query.get("sse"):
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                await response.write(b"data: first\n\n")
            entered.set()
            try:
                await asyncio.Future()
            finally:
                exited.set()

        self.app.router.add_get("/v1/messages", stream)
        client = await self.start()
        for suffix, expected in [("", 499), ("?sse=1", 200)]:
            entered.clear()
            exited.clear()
            reader, writer = await asyncio.open_connection(client.host, client.port)
            try:
                writer.write(
                    f"GET /v1/messages{suffix} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
                )
                await writer.drain()
                await asyncio.wait_for(entered.wait(), 2)
                if suffix:
                    headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
                    self.assertIn(b"200 OK", headers)
                self.assertEqual(self.metrics.snapshot()["active_requests"], 1)
            finally:
                writer.close()
                await writer.wait_closed()
            await asyncio.wait_for(exited.wait(), 2)
            state = self.metrics.snapshot()
            self.assertEqual(state["active_requests"], 0)
            self.assertEqual(state["requests"][0]["status"], expected)

    async def test_recent_history_has_a_fixed_limit_but_total_keeps_growing(self):
        async def ok(request):
            return web.Response()

        self.app.router.add_get("/v1/models", ok)
        client = await self.start()
        for _ in range(65):
            async with client.get("/v1/models"):
                pass
        state = self.metrics.snapshot()
        self.assertEqual((len(state["requests"]), state["requests_total"]), (60, 65))
        state["requests"][0]["path"] = "modified outside the collector"
        self.assertEqual(self.metrics.snapshot()["requests"][0]["path"], "/v1/models")
