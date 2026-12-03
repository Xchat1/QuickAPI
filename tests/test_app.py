import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

from quickapi.app import create_app
from quickapi.config import ConfigError, listen_address, load_config
from quickapi.filetools import execute, serve_turn

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"


class ApplicationTests(AioHTTPTestCase):
    async def get_application(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config = load_config(str(EXAMPLE))
        config["quick"]["agent_path"] = str(root / "uninstalled-agent")
        config["api"]["api_key"] = "example-key"
        config["debug"]["enabled"] = True
        return create_app(config, root)

    async def test_health_auth_and_offline_count(self):
        health = await (await self.client.get("/healthz")).json()
        self.assertFalse(health["ok"])
        self.assertEqual(health["bridge"]["upstream_state"], "degraded")
        response = await self.client.get("/v1/models")
        self.assertEqual(response.status, 401)
        response = await self.client.get(
            "/v1/models", headers={"Authorization": "Bearer example-key"}
        )
        self.assertEqual(response.status, 200)
        body = {"messages": [{"role": "user", "content": "test-conversation-text"}]}
        headers = {"x-api-key": "example-key"}
        response = await self.client.post("/v1/messages/count_tokens", json=body, headers=headers)
        self.assertGreater((await response.json())["input_tokens"], 0)
        response = await self.client.post("/v1/messages", json=body, headers=headers)
        self.assertEqual(response.status, 503)
        self.assertEqual((await response.json())["type"], "error")
        logs = list((Path(self.temp.name) / "debug").glob("*.json"))
        self.assertEqual(len(logs), 4)
        for path in logs:
            record = path.read_text()
            self.assertNotIn("test-conversation-text", record)
            self.assertNotIn("example-key", record)


class ConfigurationTests(unittest.TestCase):
    def test_desktop_surface_depends_on_session_source(self):
        mac = "QUICK_WORK_DESKTOP_MAC"
        windows = "QUICK_WORK_DESKTOP_WINDOWS"
        cases = (
            ("darwin", "", mac),
            ("darwin", "quick:", mac),
            ("darwin", "quick:\n  surface_type: CUSTOM", "CUSTOM"),
            ("darwin", "quick:\n  session_file: session.json", windows),
            ("darwin", "quick:\n  accounts: [{name: existing}]", windows),
            (
                "darwin",
                "quick:\n  outpost_url: http://localhost:18781\n  outpost_token: example",
                windows,
            ),
            ("linux", "", windows),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            for platform, content, expected in cases:
                with self.subTest(platform=platform, content=content):
                    path.write_text(content)
                    with patch("quickapi.config.sys.platform", platform):
                        self.assertEqual(load_config(str(path))["quick"]["surface_type"], expected)

    def test_endpoint_and_source_validation(self):
        self.assertEqual(listen_address("[::1]:9876"), ("::1", 9876))
        with self.assertRaises(ConfigError):
            listen_address("not-a-listener")
        for text in (
            "quick:\n  outpost_token: abc",
            "server:\n  max_concurrency: false",
            "quick:\n  accounts: [abc]",
            "tools:\n  max_tool_rounds: -1",
            "quick:\n  outpost_port: 8780",
            "server:\n  unknown: 12",
        ):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.yaml"
                path.write_text(text)
                with self.assertRaises(ConfigError):
                    load_config(str(path))


class FileToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            root.mkdir()
            execute(root, "Write", {"file_path": "sample/data.txt", "content": "alpha\nbeta\n"})
            execute(
                root,
                "Edit",
                {"file_path": "sample/data.txt", "old_string": "beta", "new_string": "hello"},
            )
            self.assertEqual(
                execute(root, "Read", {"file_path": "sample/data.txt", "offset": 2}), "hello\n"
            )
            self.assertEqual(execute(root, "Glob", {"pattern": "*.txt"}), "sample/data.txt")
            self.assertIn("sample/data.txt:2:hello", execute(root, "Grep", {"pattern": "hello"}))
            with self.assertRaises(ValueError):
                execute(root, "Write", {"file_path": "../outside", "content": "no"})

    async def test_file_round_trip_and_release(self):
        class TwoTurnBridge:
            def __init__(self):
                self.prompts = []
                self.discarded = None

            async def turn(self, **kwargs):
                self.prompts.append(kwargs)
                if len(self.prompts) == 1:
                    yield (
                        "text",
                        json.dumps(
                            {
                                "type": "tool_use",
                                "name": "Read",
                                "id": "call-1",
                                "input": {"file_path": "document.txt"},
                            }
                        ),
                    )
                else:
                    yield "text", "finished"
                yield "usage", {"input_tokens": 2}
                yield "done", None

            async def discard_conversation(self, key):
                self.discarded = key

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "document.txt").write_text("sample text")
            bridge = TwoTurnBridge()
            settings = {
                "mode": "auto",
                "files": {"enabled": True, "root": tmp},
                "max_tool_rounds": 1,
            }
            replies = [
                event
                async for event in serve_turn(
                    bridge,
                    settings,
                    client_tools=False,
                    prompt="Read document.txt",
                    conversation_id=None,
                )
            ]
            self.assertIn("sample text", bridge.prompts[1]["prompt"])
            self.assertIn("call-1", bridge.prompts[1]["prompt"])
            self.assertEqual(bridge.discarded, bridge.prompts[0]["conversation_id"])
            self.assertEqual(bridge.discarded, bridge.prompts[1]["conversation_id"])
            self.assertEqual(
                replies, [("text", "finished"), ("usage", {"input_tokens": 4}), ("done", None)]
            )
