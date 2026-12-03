import json
import tempfile
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from quickapi.app import create_app
from quickapi.config import load_config


class AdminHTTPTests(AioHTTPTestCase):
    async def get_application(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.yaml"
        self.path.write_text(
            "api:\n  api_key: original-test-key\nquick:\n  agent_path: ./missing-test-agent\n",
            encoding="utf-8",
        )
        self.headers = {"X-QuickAPI-Admin": "1", "Authorization": "Bearer original-test-key"}
        return create_app(load_config(str(self.path)), state=self.path.parent, settings_path=self.path)

    async def test_browser_entry_and_existing_api_index(self):
        page = await self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(page.status, 200)
        self.assertEqual(page.url.path, "/admin/")
        self.assertEqual(page.content_type, "text/html")
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertEqual((await self.client.get("/admin/admin.js")).status, 200)
        self.assertEqual((await self.client.get("/admin/admin.css")).status, 200)
        index = await self.client.get("/", headers={"Accept": "application/json"})
        self.assertEqual((await index.json())["service"], "quickapi")

    async def test_state_requires_local_admin_access(self):
        url = "/admin/api/status"
        self.assertEqual(
            (await self.client.get(url, headers={"X-QuickAPI-Admin": "1"})).status, 401
        )
        for extra in (
            {"Host": "external.invalid"},
            {"X-Forwarded-For": "127.0.0.1"},
            {"Origin": "https://other.invalid"},
            {"Sec-Fetch-Site": "cross-site"},
            {"X-QuickAPI-Admin": ""},
        ):
            response = await self.client.get(url, headers={**self.headers, **extra})
            self.assertEqual(response.status, 403)
        response = await self.client.get(url, headers=self.headers)
        self.assertEqual(response.status, 200)
        info = await response.json()
        self.assertIn("lanes_detail", info["bridge"])
        self.assertNotIn("original-test-key", json.dumps(info))
        await self.client.get("/v1/models?note=private-test-string", headers=self.headers)
        status = await self.client.get(url, headers=self.headers)
        data = await status.json()
        self.assertEqual(data["requests_total"], 1)
        self.assertEqual(data["requests"][0]["path"], "/v1/models")
        self.assertNotIn("private-test-string", json.dumps(data))
        refresh = await self.client.post("/admin/api/refresh", json={}, headers=self.headers)
        self.assertEqual((await refresh.json())["bridge"]["upstream_state"], "degraded")

    async def test_updates_authenticate_and_take_effect(self):
        url = "/admin/api/settings"
        before = await (await self.client.get(url, headers=self.headers)).json()
        self.assertTrue(before["api_key_set"])
        request = {
            "revision": before["revision"],
            "agent_modes": {"preview": "smart"},
            "api_key": "replacement-test-key",
        }
        foreign = {**self.headers, "Origin": "https://other.invalid"}
        self.assertEqual((await self.client.put(url, json=request, headers=foreign)).status, 403)
        result = await self.client.put(url, json=request, headers=self.headers)
        self.assertEqual(result.status, 200)
        self.assertNotIn("replacement-test-key", await result.text())
        self.assertEqual((await self.client.get("/v1/models", headers=self.headers)).status, 401)
        new_headers = {**self.headers, "Authorization": "Bearer replacement-test-key"}
        models = await (await self.client.get("/v1/models", headers=new_headers)).json()
        self.assertIn("preview", [model["id"] for model in models["data"]])
        self.assertEqual(
            (await self.client.put(url, json=request, headers=new_headers)).status, 409
        )
        self.assertEqual(load_config(str(self.path))["api"]["api_key"], "replacement-test-key")
