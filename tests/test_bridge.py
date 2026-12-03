import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import aclosing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from quickapi.bridge import Bridge
from quickapi.errors import UpstreamError
from quickapi.session import Outpost, _agent_path


async def collect(bridge, text="hi", **kwargs):
    return [event async for event in bridge.turn(prompt=text, agent_mode="smart", **kwargs)]


class AgentPathTests(unittest.TestCase):
    def test_macos_bundle_locations(self):
        relative = Path("Amazon Quick.app/Contents/Resources/agent/quickwork-agent")
        user_bundle = Path.home() / "Applications" / relative
        with patch("quickapi.session.sys.platform", "darwin"), patch("quickapi.session.os") as os:
            os.name = "posix"
            with patch.object(Path, "is_file", return_value=True):
                self.assertEqual(_agent_path(), Path("/Applications") / relative)
            with patch.object(Path, "is_file", lambda candidate: candidate == user_bundle):
                self.assertEqual(_agent_path(), user_bundle)
            with patch.object(Path, "is_file", return_value=False):
                self.assertEqual(
                    _agent_path(), Path.home() / ".local/share/quickwork/agent/quickwork-agent"
                )


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.keys = []
        for name in ("alice", "bob"):
            path = self.directory / f"{name}.json"
            path.write_text(
                json.dumps(
                    {
                        "id_token": f"private-{name}",
                        "outpost_id": name,
                        "actor_arn": name,
                        "ws_host": "example.invalid",
                    }
                )
            )
            self.keys.append({"name": name, "session_file": str(path)})

    async def bridge(self, multi=True, server=None, **config):
        quick = {
            "health_probe_seconds": 0,
            "accounts": self.keys if multi else self.keys[:1],
            **config,
        }
        bridge = Bridge({"server": server or {}, "quick": quick})
        self.addAsyncCleanup(bridge.close)
        await bridge.start()
        return bridge

    async def test_delta_respects_preamble_and_thread_affinity(self):
        bridge = await self.bridge()
        thread = str(uuid4())
        calls = []

        async def record(http, session, **opts):
            calls.append((session["outpost_id"], opts["prompt"], opts["thread_id"]))
            if opts["connection"] is not None:
                opts["connection"]["fake_alive"] = True
            yield "done", None

        with (
            patch("quickapi.bridge.run_turn", record),
            patch("quickapi.bridge.connection_alive", lambda state: bool(state.get("fake_alive"))),
        ):
            tail = "User: one"
            await collect(bridge, "System: A\n\n" + tail, tail=tail, conversation_id=thread)
            tail += "\n\nUser: two"
            await collect(
                bridge,
                "System: A\n\n" + tail,
                tail=tail,
                conversation_id=json.dumps({"session_id": thread}),
            )
            tail += "\n\nUser: three"
            await collect(bridge, "System: B\n\n" + tail, tail=tail, conversation_id=thread)
            await collect(bridge)
        self.assertEqual([call[0] for call in calls], ["alice", "alice", "alice", "bob"])
        self.assertEqual(calls[1], ("alice", "User: two", thread))
        self.assertTrue(calls[2][1].startswith("System: B\n\nUser: one"))
        self.assertIsNone(calls[3][2])

    async def test_refresh_rejected_token_and_do_not_expose_it_in_health(self):
        bridge = await self.bridge(multi=False)
        file = Path(self.keys[0]["session_file"])
        observed = []

        async def run(http, session, **kwargs):
            observed.append(session["id_token"])
            if len(observed) == 1:
                replacement = dict(session, id_token="fixture-fresh-session")
                file.write_text(json.dumps(replacement))
                error = UpstreamError("Handshake rejected", status=401, code="unauthenticated")
                error.before_turn = True
                raise error
            yield "done", None

        with patch("quickapi.bridge.run_turn", run):
            await collect(bridge)
        self.assertEqual(observed, ["private-alice", "fixture-fresh-session"])
        self.assertEqual(bridge.health()["upstream_state"], "ok")
        self.assertNotIn("fixture-fresh-session", json.dumps(bridge.health()))

    async def test_failover_before_accept_and_no_replay_after_write(self):
        bridge = await self.bridge()
        tried = []

        async def reject(http, session, **kwargs):
            tried.append(session["outpost_id"])
            if len(tried) == 1:
                err = UpstreamError("first secret", status=502)
                err.before_turn = True
                raise err
            yield "text", "partial"
            raise UpstreamError("second secret", status=502)

        with patch("quickapi.bridge.run_turn", reject):
            async with aclosing(bridge.turn(prompt="hi", agent_mode="smart")) as events:
                self.assertEqual(await anext(events), ("text", "partial"))
                with self.assertRaises(UpstreamError):
                    await anext(events)
        self.assertEqual(tried, ["alice", "bob"])
        health = bridge.health()
        self.assertEqual(health["upstream_state"], "degraded")
        self.assertEqual([lane["state"] for lane in health["lanes_detail"]], ["cooled", "cooled"])
        self.assertNotIn("secret", json.dumps(health))

    async def test_concurrency_rejection_and_release_after_cancellation(self):
        bridge = await self.bridge(multi=False, server={"max_concurrency": 1})
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def hold(http, session, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            yield "done", None

        with patch("quickapi.bridge.run_turn", hold):
            task = asyncio.create_task(collect(bridge))
            await asyncio.wait_for(started.wait(), timeout=2)
            with self.assertRaises(UpstreamError) as error:
                await collect(bridge)
            self.assertEqual(error.exception.status, 429)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(cancelled.is_set())
            self.assertEqual(bridge._active, 0)

    async def test_thread_serialization_and_capacity(self):
        bridge = await self.bridge(max_pooled_conns=1)
        calls, actors = [], []
        entered, release = asyncio.Event(), asyncio.Event()

        async def held(http, session, **opts):
            calls.append(opts["prompt"])
            actors.append(session["outpost_id"])
            if opts["prompt"] == "first":
                entered.set()
                await release.wait()
            yield "done", None

        with patch("quickapi.bridge.run_turn", held):
            thread = str(uuid4())
            first = asyncio.create_task(collect(bridge, "first", conversation_id=thread))
            await entered.wait()
            second = asyncio.create_task(collect(bridge, "second", conversation_id=thread))
            await asyncio.sleep(0)
            self.assertEqual(calls, ["first"])
            release.set()
            await asyncio.gather(first, second)
            self.assertEqual(calls, ["first", "second"])
            self.assertEqual(actors, ["alice", "alice"])
            await collect(bridge, "third", conversation_id=str(uuid4()))
            self.assertEqual(len(bridge.conversations), 1)
            self.assertNotIn(thread, bridge.conversations)

    async def test_attached_outpost_uses_bearer_and_registered_id(self):
        received = []

        async def outpost(request):
            received.append((request.path, request.headers.get("Authorization")))
            if request.path == "/auth/sncs-session":
                return web.json_response(
                    {
                        "id_token": "example-login",
                        "ws_host": "example.invalid",
                        "actor_arn": None,
                    }
                )
            return web.json_response({"outpost_id": "registered-device"})

        app = web.Application()
        app.router.add_get("/{path:.*}", outpost)
        async with TestServer(app) as server, aiohttp.ClientSession() as client:
            attachment = Outpost.attach(str(server.make_url("/")), "local-token")
            session = await attachment.fetch(client)
            await attachment.close()
            self.assertIsNone(attachment.process)
        self.assertEqual(
            received,
            [
                ("/auth/sncs-session", "Bearer local-token"),
                ("/local/list_tools", "Bearer local-token"),
            ],
        )
        self.assertEqual(session["outpost_id"], "registered-device")
        self.assertNotIn("local-token", str(session))

    async def test_private_child_reads_bootstrap_token_and_is_reaped(self):
        # Exercise process ownership on loopback with a stand-in executable.
        script = self.directory / "agent.py"
        script.write_text(
            """
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import sys

args = argparse.ArgumentParser()
args.add_argument('--outpost-only', action='store_true')
args.add_argument('--manifest')
args.add_argument('--port', type=int)
opts = args.parse_args()
assert opts.outpost_only and opts.manifest == 'desktop'
assert os.environ['QUICKWORK_BUILD_STAGE'] == 'prod'
token = sys.stdin.readline().strip()
assert re.fullmatch('[0-9a-f]{64}', token)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/health':
            result = {'status': 'ok'}
        elif self.headers.get('Authorization') != 'Bearer ' + token:
            self.send_error(401)
            return
        elif self.path == '/auth/sncs-session':
            result = {'id_token': 'test', 'actor_arn': 'test-actor', 'ws_host': 'example.invalid'}
        else:
            result = {'outpost_id': 'test-device'}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

HTTPServer(('127.0.0.1', opts.port), Handler).serve_forever()
""",
            encoding="utf-8",
        )
        create_process = asyncio.create_subprocess_exec

        async def python_agent(command, *args, **kwargs):
            return await create_process(sys.executable, command, *args, **kwargs)

        with patch("quickapi.session.asyncio.create_subprocess_exec", python_agent):
            async with aiohttp.ClientSession() as http:
                child = await Outpost.spawn(http, {"agent_path": str(script)})
                self.addAsyncCleanup(child.close)
                process = child.process
                self.assertIsNone(process.returncode)
                self.assertEqual((await child.fetch(http))["outpost_id"], "test-device")
                await child.close()
                self.assertIsNotNone(process.returncode)
