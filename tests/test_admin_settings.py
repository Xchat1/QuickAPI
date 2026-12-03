import asyncio
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from quickapi.admin_settings import AdminSettings, SettingsError
from quickapi.config import load_config

SOURCE = """# admin fixture
server:
  listen: "127.0.0.1:8377"
  max_concurrency: 3   # server comment
quick:
  agent_modes:
    quick: smart
    old-alias: fast
  accounts:
    - name: "fixture"
      session_file: 'source/fixture.json'  # account comment
api:
  api_key: "example-private-key"
# end of fixture
"""


class AdminSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name) / "test-config.yaml"
        self.path.write_text(SOURCE, encoding="utf-8")
        self.config = load_config(str(self.path))
        self.settings = AdminSettings(self.config, self.path)

    def request(self, **changes):
        return {"revision": self.settings.view()["revision"], **changes}

    async def test_configured_model_names_use_short_ids_on_load_and_save(self):
        self.path.write_text(
            "quick:\n  agent_modes:\n    claude-one: fast\n    us.anthropic.claude-one: smart\n"
            "    us.anthropic.claude-two: balanced\n"
            "  models: [us.anthropic.claude-two, claude-two, eu.anthropic.claude-two]\n"
        )
        config = load_config(str(self.path))
        self.assertEqual(
            config["quick"]["models"], ["claude-two", "eu.anthropic.claude-two"]
        )
        settings = AdminSettings(config, self.path)
        self.assertEqual(
            settings.view()["agent_modes"],
            {
                "quick": "smart",
                "claude-one": "fast",
                "claude-two": "balanced",
            },
        )
        saved = await settings.update(
            {
                "revision": settings.view()["revision"],
                "agent_modes": {"us.anthropic.claude-three": "fast"},
            }
        )
        self.assertEqual(
            saved["agent_modes"], {"quick": "smart", "claude-three": "fast"}
        )
        self.assertEqual(
            load_config(str(self.path))["quick"]["agent_modes"], saved["agent_modes"]
        )

    async def test_rotating_and_clearing_keys(self):
        start = self.settings.view()
        self.assertTrue(start["api_key_set"])
        self.assertNotIn("example-private-key", json.dumps(start))
        self.assertNotIn("source/fixture", json.dumps(start))
        start["agent_modes"].clear()
        self.assertTrue(self.settings.view()["agent_modes"])
        saved = await self.settings.update(self.request(api_key="example-new-token"))
        self.assertNotEqual(saved["revision"], start["revision"])
        self.assertNotIn("example-new-token", json.dumps(saved))
        self.assertEqual(self.config["api"]["api_key"], "example-new-token")
        self.assertEqual(
            load_config(str(self.path))["api"]["api_key"], "example-new-token"
        )
        cleared = await self.settings.update(self.request(api_key=""))
        self.assertFalse(cleared["api_key_set"])
        self.assertFalse(load_config(str(self.path))["api"]["api_key"])
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)

    async def test_partial_update_preserves_comments_and_other_options(self):
        server, quick = self.config["server"], self.config["quick"]
        before = self.request(
            max_concurrency=9, turn_timeout_seconds=22, agent_modes={"on": "yes"}
        )
        saved = await self.settings.update(before)
        self.assertEqual(saved["agent_modes"], {"quick": "smart", "on": "yes"})
        self.assertEqual(saved["max_concurrency"], 9)
        self.assertEqual(saved["turn_timeout_seconds"], 22)
        self.assertEqual(quick["agent_modes"], saved["agent_modes"])
        self.assertEqual(server["max_concurrency"], 9)
        self.assertEqual(load_config(str(self.path)), self.config)
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# admin fixture\n"))
        self.assertTrue(text.endswith("# end of fixture\n"))
        self.assertIn("# server comment", text)
        self.assertIn("'source/fixture.json'  # account comment", text)
        self.assertIn('api_key: "example-private-key"', text)
        with self.assertRaises(SettingsError) as stale:
            await self.settings.update(before)
        self.assertEqual(stale.exception.status, 409)

    async def test_removing_last_alias_keeps_document_footer(self):
        self.path.write_text(
            "# heading\nquick:\n  agent_modes:\n    removed: previous\n# footer\n"
        )
        settings = AdminSettings(load_config(str(self.path)), self.path)
        await settings.update(
            {"revision": settings.view()["revision"], "agent_modes": {}}
        )
        self.assertTrue(self.path.read_text().endswith("# footer\n"))
        self.assertEqual(
            load_config(str(self.path))["quick"]["agent_modes"], {"quick": "smart"}
        )

    async def test_invalid_and_unauthorized_fields_are_rejected(self):
        invalid_keys = ("测试密钥", "internal space", "a" * 8001, "fixture\rline")
        cases = (
            {},
            self.request(quick={"outpost_token": "fixture-auth"}),
            self.request(api_key_set=False),
            *(self.request(api_key=value) for value in invalid_keys),
            self.request(agent_modes={"x": None}),
            self.request(max_concurrency=True),
            self.request(turn_timeout_seconds=-1),
        )
        for body in cases:
            with self.subTest(keys=list(body)):
                with self.assertRaises(SettingsError) as invalid:
                    await self.settings.update(body)
                self.assertEqual(invalid.exception.status, 400)
                self.assertNotIn("another-token", str(invalid.exception))
                self.assertNotIn("secret", str(invalid.exception))
        self.assertEqual(self.path.read_text(), SOURCE)

    async def test_external_modification_and_replace_failure(self):
        before = self.settings.view()
        attempted = self.request(max_concurrency=20, api_key="example-new-value")
        with patch(
            "quickapi.admin_settings.os.replace",
            side_effect=PermissionError("private"),
        ):
            with self.assertRaises(SettingsError) as failure:
                await self.settings.update(attempted)
            self.assertEqual(failure.exception.status, 500)
            self.assertNotIn("private", str(failure.exception))
        self.assertEqual(self.settings.view(), before)
        self.assertEqual(self.path.read_text(), SOURCE)
        for sibling in self.path.parent.iterdir():
            if sibling != self.path:
                self.assertNotIn(b"example-new-value", sibling.read_bytes())
        self.path.write_text(SOURCE + "# external edit\n")
        with self.assertRaises(SettingsError) as conflict:
            await self.settings.update(attempted)
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(self.path.read_text(), SOURCE + "# external edit\n")
        self.assertEqual(self.settings.view(), before)

    async def test_concurrent_updates_and_independent_service_conflict(self):
        second = AdminSettings(load_config(str(self.path)), self.path)
        first_change = self.request(max_concurrency=8)
        outcomes = await asyncio.gather(
            self.settings.update(first_change),
            self.settings.update({**first_change, "max_concurrency": 12}),
            return_exceptions=True,
        )
        errors = [outcome for outcome in outcomes if isinstance(outcome, SettingsError)]
        self.assertEqual([error.status for error in errors], [409])
        accepted = next(outcome for outcome in outcomes if isinstance(outcome, dict))
        self.assertEqual(self.settings.view(), accepted)
        with self.assertRaises(SettingsError) as conflict:
            await second.update(
                {"revision": second.view()["revision"], "max_concurrency": 40}
            )
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(
            load_config(str(self.path))["server"]["max_concurrency"],
            accepted["max_concurrency"],
        )

    async def test_client_cancellation_does_not_split_disk_and_live_settings(self):
        request = self.request(max_concurrency=27)
        entered, release = threading.Event(), threading.Event()
        replace = os.replace

        def pause(source, target):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("test timed out waiting to resume")
            replace(source, target)

        with patch("quickapi.admin_settings.os.replace", side_effect=pause):
            task = asyncio.create_task(self.settings.update(request))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            # The same revision is stale only after the first transaction finishes.
            with self.assertRaises(SettingsError) as conflict:
                await self.settings.update(request)
            self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(self.settings.view()["max_concurrency"], 27)
        self.assertEqual(load_config(str(self.path))["server"]["max_concurrency"], 27)

    async def test_create_missing_config_and_populate_empty_section(self):
        path = self.path.parent / "subdirectory" / "config.yaml"
        settings = AdminSettings(self.config, path)
        await settings.update(
            {"revision": settings.view()["revision"], "turn_timeout_seconds": 15}
        )
        self.assertTrue(path.is_file())
        self.assertEqual(load_config(str(path))["server"]["turn_timeout_seconds"], 15)
        self.assertNotIn("example-private-key", path.read_text())
        path.write_text("# note\napi:  # configure downstream authentication\n")
        settings = AdminSettings(load_config(str(path)), path)
        await settings.update(
            {"revision": settings.view()["revision"], "api_key": "test"}
        )
        self.assertIn("# configure downstream authentication", path.read_text())
        self.assertEqual(load_config(str(path))["api"]["api_key"], "test")
